"""Behavioural tests for video_studio.youtube: OAuth token load/refresh/save, upload retry and
resumable-chunk handling, Shorts vs regular metadata, validation errors, and quota/HTTP error mapping.

Every Google client module (googleapiclient, google-auth, google_auth_oauthlib) is replaced with an
offline fake installed into sys.modules, so nothing here imports or contacts real Google services.
The database fixtures are not used at all: youtube.py has no storage dependencies.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import types

import pytest

from video_studio import youtube as yt
from video_studio.youtube import (
    PublishError,
    VideoMeta,
    build_metadata,
    classify,
    load_credentials,
    upload,
)

# ---------------------------------------------------------------------------
# Fakes for googleapiclient-style request/service objects
# ---------------------------------------------------------------------------


class FakeStatus:
    def __init__(self, fraction: float):
        self._fraction = fraction

    def progress(self) -> float:
        return self._fraction


class FakeResp:
    def __init__(self, status: int, reason: str):
        self.status = status
        self.reason = reason


class JsonHttpError(Exception):
    """googleapiclient-style HttpError carrying a JSON error envelope body."""

    def __init__(self, status: int, reason: str):
        super().__init__(f"HttpError {status}: {reason}")
        self.resp = FakeResp(status, reason)
        self.content = json.dumps({"error": {"errors": [{"reason": reason}]}}).encode()


class RawHttpError(Exception):
    """HttpError whose body exists but is not a usable JSON error envelope."""

    def __init__(self, status: int, reason: str, content: bytes):
        super().__init__(f"HttpError {status}: {reason}")
        self.resp = FakeResp(status, reason)
        self.content = content


class BodylessHttpError(Exception):
    """Transport error exposing only `resp`, without any response body."""

    def __init__(self, status: int, reason: str):
        super().__init__(f"HttpError {status}: {reason}")
        self.resp = FakeResp(status, reason)


class ChunkScript:
    """Resumable upload request whose next_chunk() replays scripted steps.

    Each step is either a (response, status) tuple or an exception instance to raise,
    which is exactly the interface upload() relies on.
    """

    def __init__(self, steps):
        self.steps = list(steps)
        self.calls = 0

    def next_chunk(self):
        self.calls += 1
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class FakeYouTube:
    """Minimal youtube service: videos().insert(**kwargs) records kwargs, returns the request."""

    def __init__(self, request):
        self._request = request
        self.insert_kwargs: dict = {}

    def videos(self):
        return self

    def insert(self, **kwargs):
        self.insert_kwargs = kwargs
        return self._request


# ---------------------------------------------------------------------------
# Fakes for google-auth / google_auth_oauthlib objects
# ---------------------------------------------------------------------------


class FakeAuthTransport:
    """Stand-in for google.auth.transport.requests.Request."""


class FakeCredentials:
    """Stand-in for google.oauth2.credentials.Credentials.

    State is loaded from the token file, so tests steer validity/expiry via JSON:
    {"valid": bool, "expired": bool, "refresh_token": str|null, "refresh_error": str|null}
    """

    def __init__(self, *, valid=False, expired=False, refresh_token=None, refresh_error=None, scopes=None):
        self.valid = valid
        self.expired = expired
        self.refresh_token = refresh_token
        self.scopes = scopes
        self.token = "stale-access-token"
        self.refresh_requests: list = []
        self._refresh_error = RuntimeError(refresh_error) if refresh_error else None

    @classmethod
    def from_authorized_user_file(cls, filename, scopes=None):
        with open(filename, encoding="utf-8") as fh:
            info = json.load(fh)  # corrupt files raise ValueError, like the real loader
        return cls(
            valid=info.get("valid", False),
            expired=info.get("expired", False),
            refresh_token=info.get("refresh_token"),
            refresh_error=info.get("refresh_error"),
            scopes=scopes,
        )

    def refresh(self, request):
        if self._refresh_error is not None:
            raise self._refresh_error
        self.refresh_requests.append(request)
        self.valid = True
        self.expired = False
        self.token = "refreshed-access-token"

    def to_json(self) -> str:
        return json.dumps({"token": self.token, "refresh_token": self.refresh_token, "scopes": self.scopes})


def _install(monkeypatch, name: str, **attrs):
    """Install a throwaway module under `name` in sys.modules (restored after the test)."""
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, name, module)
    return module


@pytest.fixture
def fake_google_auth(monkeypatch):
    """Replace google.oauth2.credentials and google.auth.transport.requests with offline fakes."""
    creds_mod = _install(monkeypatch, "google.oauth2.credentials", Credentials=FakeCredentials)
    transport_mod = _install(monkeypatch, "google.auth.transport.requests", Request=FakeAuthTransport)
    return types.SimpleNamespace(credentials=creds_mod, transport=transport_mod)


@pytest.fixture
def fake_google_api(monkeypatch):
    """Replace googleapiclient.http.MediaFileUpload; discovery.build is wired per-test."""
    created_media: list = []

    class FakeMediaFileUpload:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            created_media.append(self)

    http_mod = _install(monkeypatch, "googleapiclient.http", MediaFileUpload=FakeMediaFileUpload)
    discovery_mod = _install(monkeypatch, "googleapiclient.discovery")
    return types.SimpleNamespace(http=http_mod, discovery=discovery_mod, media=created_media)


@pytest.fixture
def fake_oauth_flow(monkeypatch):
    """Replace google_auth_oauthlib.flow.InstalledAppFlow with a recording fake."""
    calls: list = []

    class FakeCreds:
        def to_json(self) -> str:
            return json.dumps({"token": "oauth-token", "refresh_token": "rot"})

    class FakeInstalledAppFlow:
        @classmethod
        def from_client_secrets_file(cls, path, scopes):
            calls.append(("from_client_secrets_file", path, scopes))
            return cls()

        def run_local_server(self, port=0, open_browser=True):
            calls.append(("run_local_server", port, open_browser))
            return FakeCreds()

    _install(monkeypatch, "google_auth_oauthlib.flow", InstalledAppFlow=FakeInstalledAppFlow)
    return types.SimpleNamespace(calls=calls)


def _video(tmp_path, size: int = 64):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"\0" * size)
    return path


# ---------------------------------------------------------------------------
# classify boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        (VideoMeta(1080, 1920, 180_000), "short"),  # exactly at the 3 minute limit
        (VideoMeta(1080, 1920, 180_001), "video"),  # one millisecond past the limit
        (VideoMeta(720, 1280, 1), "short"),  # minimal portrait clip
        (VideoMeta(1920, 1080, 180_000), "video"),  # landscape never counts as a Short
    ],
)
def test_classify_duration_and_orientation_boundaries(meta, expected):
    assert classify(meta) == expected


# ---------------------------------------------------------------------------
# _utf8_truncate / description handling
# ---------------------------------------------------------------------------


def test_utf8_truncate_never_splits_multibyte_characters():
    assert yt._utf8_truncate("aé", 2) == "a"  # 2 available bytes would split the 2-byte 'é'
    assert yt._utf8_truncate("🌟", 3) == ""  # 3 bytes cannot hold the 4-byte emoji
    assert yt._utf8_truncate("日本", 3) == "日"  # boundary lands exactly after a character


def test_utf8_truncate_handles_empty_inputs():
    assert yt._utf8_truncate("", 100) == ""
    assert yt._utf8_truncate("abc", 0) == ""


def test_metadata_description_truncated_on_utf8_boundary():
    description = "x" + "🌟" * 3000  # byte 5000 lands in the middle of an emoji
    body = build_metadata("video", "title", description)
    result = body["snippet"]["description"]
    assert result == "x" + "🌟" * 1249
    assert len(result.encode("utf-8")) == 4997


# ---------------------------------------------------------------------------
# build_metadata: Shorts vs regular, validation, tags
# ---------------------------------------------------------------------------


def test_metadata_privacy_validation_is_case_sensitive():
    with pytest.raises(ValueError, match="invalid privacyStatus"):
        build_metadata("video", "t", "d", [], "Public")


def test_metadata_defaults_missing_description_and_tags_to_empty():
    body = build_metadata("video", "title", None, None, "private")
    assert body["snippet"]["description"] == ""
    assert body["snippet"]["tags"] == []


def test_shorts_suffix_added_when_title_exactly_fits():
    body = build_metadata("short", "x" * 92, "desc")
    assert body["snippet"]["title"] == "x" * 92 + " #Shorts"
    assert len(body["snippet"]["title"]) == 100


def test_shorts_suffix_skipped_when_description_already_tagged():
    body = build_metadata("short", "x" * 100, "  #SHORTS existing")
    assert body["snippet"]["title"] == "x" * 100
    assert body["snippet"]["description"] == "  #SHORTS existing"


def test_shorts_whitespace_only_title_is_stripped_to_hashtag():
    body = build_metadata("short", "   ", "desc")
    assert body["snippet"]["title"] == "#Shorts"
    assert body["snippet"]["description"] == "desc"


def test_shorts_angle_brackets_removed_before_tagging():
    body = build_metadata("short", "a<b>c", "d")
    assert body["snippet"]["title"] == "abc #Shorts"


def test_shorts_tag_detection_is_case_insensitive():
    body = build_metadata("short", "clip #shorts!", "d")
    assert body["snippet"]["title"] == "clip #shorts!"
    assert body["snippet"]["description"] == "d"


def test_metadata_tag_budget_boundary_and_overflow():
    exact_fit = ["a" * 30] * 16 + ["b" * 20]  # 16 * 30 + 20 == 500 bytes: everything fits
    body = build_metadata("video", "t", "d", exact_fit)
    assert body["snippet"]["tags"] == exact_fit

    overflowing = ["a" * 30] * 17  # the 17th tag would push the budget to 510
    body = build_metadata("video", "t", "d", overflowing)
    assert body["snippet"]["tags"] == ["a" * 30] * 16


def test_metadata_custom_category_and_made_for_kids():
    body = build_metadata("video", "t", "d", ["vlog"], "public", category_id="27", made_for_kids=True)
    assert body["snippet"]["categoryId"] == "27"
    assert body["snippet"]["tags"] == ["vlog"]
    assert body["status"]["privacyStatus"] == "public"
    assert body["status"]["selfDeclaredMadeForKids"] is True


# ---------------------------------------------------------------------------
# _api_reason
# ---------------------------------------------------------------------------


def test_api_reason_prefers_the_json_error_envelope():
    assert yt._api_reason(JsonHttpError(500, "backendError")) == "backendError"


def test_api_reason_falls_back_to_resp_reason_or_str():
    for content in (
        b"",  # falsy body: payload ignored entirely
        b"\xff\xfe not utf-8",  # undecodable body
        b"<html>blocked</html>",  # non-JSON body
        b'{"error": {"message": "no list"}}',  # envelope without errors list
        b'{"error": {"errors": [{}]}}',  # envelope entry without a reason
    ):
        error = RawHttpError(500, "Service Unavailable", content)
        assert yt._api_reason(error) == "Service Unavailable"
    assert yt._api_reason(BodylessHttpError(500, "No Body")) == "No Body"
    assert yt._api_reason(RuntimeError("plain failure")) == "plain failure"


# ---------------------------------------------------------------------------
# credential persistence and login
# ---------------------------------------------------------------------------


def test_save_credentials_creates_parents_and_replaces_atomically(tmp_path):
    class StaticCreds:
        def __init__(self, token: str):
            self._token = token

        def to_json(self) -> str:
            return json.dumps({"token": self._token})

    token = tmp_path / "deep" / "nested" / "token.json"
    yt._save_credentials(StaticCreds("one"), token)
    assert token.read_text() == json.dumps({"token": "one"}) + "\n"
    assert not token.with_name("token.json.tmp").exists()

    yt._save_credentials(StaticCreds("two"), token)  # overwriting must replace, not append
    assert json.loads(token.read_text())["token"] == "two"
    assert not token.with_name("token.json.tmp").exists()

    if os.name == "posix":
        assert stat.S_IMODE(token.stat().st_mode) == 0o600


def test_login_persists_token_with_default_browser_prompt(tmp_path, fake_oauth_flow):
    secrets = tmp_path / "client_secret.json"
    secrets.write_text("{}")
    token = tmp_path / "fresh" / "token.json"

    yt.login(str(secrets), token)

    assert fake_oauth_flow.calls == [
        ("from_client_secrets_file", str(secrets), yt.SCOPES),
        ("run_local_server", 0, True),  # open_browser defaults to True
    ]
    assert json.loads(token.read_text())["token"] == "oauth-token"
    assert not token.with_name("token.json.tmp").exists()
    if os.name == "posix":
        assert stat.S_IMODE(token.stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
# load_credentials: token validation and refresh
# ---------------------------------------------------------------------------


def test_load_credentials_missing_token_file(tmp_path, fake_google_auth):
    with pytest.raises(PublishError) as excinfo:
        load_credentials(tmp_path / "absent.json")
    assert "not logged in" in str(excinfo.value)
    assert excinfo.value.retryable is False


def test_load_credentials_corrupt_token_file(tmp_path, fake_google_auth):
    token = tmp_path / "token.json"
    token.write_text("{ this is not json")
    with pytest.raises(PublishError) as excinfo:
        load_credentials(str(token))  # str paths must be accepted
    assert "not logged in" in str(excinfo.value)


def test_load_credentials_valid_token_returned_without_refresh(tmp_path, fake_google_auth):
    token = tmp_path / "token.json"
    payload = {"valid": True, "expired": False, "refresh_token": "rt"}
    token.write_text(json.dumps(payload))
    creds = load_credentials(token)
    assert isinstance(creds, FakeCredentials)
    assert creds.scopes == yt.SCOPES
    assert creds.refresh_requests == []  # a still-valid token is never refreshed
    assert json.loads(token.read_text()) == payload  # ...and the file is not rewritten


def test_load_credentials_expired_token_is_refreshed_and_persisted(tmp_path, fake_google_auth):
    token = tmp_path / "token.json"
    token.write_text(json.dumps({"valid": False, "expired": True, "refresh_token": "rt"}))
    creds = load_credentials(token)
    assert creds.valid is True and creds.expired is False
    assert [type(request) for request in creds.refresh_requests] == [FakeAuthTransport]
    saved = json.loads(token.read_text())
    assert saved["token"] == "refreshed-access-token"  # refreshed credentials are persisted
    assert saved["refresh_token"] == "rt"
    assert not token.with_name("token.json.tmp").exists()


def test_load_credentials_expired_without_refresh_token(tmp_path, fake_google_auth):
    token = tmp_path / "token.json"
    payload = {"valid": False, "expired": True, "refresh_token": None}
    token.write_text(json.dumps(payload))
    with pytest.raises(PublishError) as excinfo:
        load_credentials(token)
    assert "not logged in" in str(excinfo.value)
    assert json.loads(token.read_text()) == payload  # failed load rewrites nothing


def test_load_credentials_invalid_but_not_expired(tmp_path, fake_google_auth):
    token = tmp_path / "token.json"
    token.write_text(json.dumps({"valid": False, "expired": False, "refresh_token": "rt"}))
    with pytest.raises(PublishError) as excinfo:
        load_credentials(token)
    assert "not logged in" in str(excinfo.value)


def test_load_credentials_refresh_failure_is_swallowed(tmp_path, fake_google_auth):
    token = tmp_path / "token.json"
    payload = {"valid": False, "expired": True, "refresh_token": "rt", "refresh_error": "invalid_grant"}
    token.write_text(json.dumps(payload))
    with pytest.raises(PublishError) as excinfo:
        load_credentials(token)
    assert "not logged in" in str(excinfo.value)
    assert "invalid_grant" not in str(excinfo.value)  # the low-level error does not leak
    assert json.loads(token.read_text()) == payload  # nothing is persisted on failure


# ---------------------------------------------------------------------------
# upload: validation, chunking, retries and error mapping
# ---------------------------------------------------------------------------


def test_upload_rejects_empty_video_file(tmp_path, fake_google_api):
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    factories: list = []
    with pytest.raises(PublishError) as excinfo:
        upload(
            object(),
            empty,
            {"snippet": {}, "status": {}},
            service_factory=lambda creds: factories.append(creds),
        )
    assert "missing or empty" in str(excinfo.value)
    assert excinfo.value.retryable is False
    assert factories == []  # the API client was never constructed
    assert fake_google_api.media == []  # and no media object was opened


def test_upload_reports_progress_across_resumable_chunks(tmp_path, fake_google_api):
    script = ChunkScript(
        [
            (None, FakeStatus(0.0)),
            (None, FakeStatus(0.25)),
            (None, FakeStatus(0.5)),
            (None, FakeStatus(0.75)),
            ({"id": "chunked-1"}, None),
        ]
    )
    progress_log: list = []
    video_id = upload(
        object(),
        _video(tmp_path),
        {"snippet": {}, "status": {}},
        service_factory=lambda creds: FakeYouTube(script),
        progress=progress_log.append,
    )
    assert video_id == "chunked-1"
    assert progress_log == [0.0, 0.25, 0.5, 0.75, 1.0]
    assert script.calls == 5


def test_upload_resumes_the_same_request_after_mid_stream_error(tmp_path, fake_google_api):
    script = ChunkScript(
        [
            (None, FakeStatus(0.4)),
            JsonHttpError(502, "backendError"),
            ({"id": "resumed"}, None),
        ]
    )
    naps: list = []
    progress_log: list = []
    video_id = upload(
        object(),
        _video(tmp_path),
        {"snippet": {}, "status": {}},
        service_factory=lambda creds: FakeYouTube(script),
        progress=progress_log.append,
        sleep=naps.append,
    )
    assert video_id == "resumed"
    assert naps == [1.0]
    assert progress_log == [0.4, 1.0]
    assert script.calls == 3  # the resumable request is reused, not restarted


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_upload_retries_transient_server_errors(tmp_path, fake_google_api, status):
    script = ChunkScript([JsonHttpError(status, "backendError"), ({"id": "ok"}, None)])
    naps: list = []
    video_id = upload(
        object(),
        _video(tmp_path),
        {"snippet": {}, "status": {}},
        service_factory=lambda creds: FakeYouTube(script),
        sleep=naps.append,
    )
    assert video_id == "ok"
    assert naps == [1.0]


def test_upload_non_retryable_http_status_fails_fast(tmp_path, fake_google_api):
    script = ChunkScript([JsonHttpError(404, "videoNotFound")])
    naps: list = []
    with pytest.raises(PublishError) as excinfo:
        upload(
            object(),
            _video(tmp_path),
            {"snippet": {}, "status": {}},
            service_factory=lambda creds: FakeYouTube(script),
            sleep=naps.append,
        )
    assert excinfo.value.retryable is False
    assert "videoNotFound" in str(excinfo.value)
    assert naps == []
    assert script.calls == 1


def test_upload_forbidden_403_other_than_quota_is_fatal(tmp_path, fake_google_api):
    script = ChunkScript([JsonHttpError(403, "forbidden")])
    naps: list = []
    with pytest.raises(PublishError) as excinfo:
        upload(
            object(),
            _video(tmp_path),
            {"snippet": {}, "status": {}},
            service_factory=lambda creds: FakeYouTube(script),
            sleep=naps.append,
        )
    assert excinfo.value.retryable is False
    assert "YouTube API error: forbidden" in str(excinfo.value)
    assert naps == []


def test_upload_quota_exceeded_maps_to_retryable_publish_error(tmp_path, fake_google_api):
    script = ChunkScript([JsonHttpError(403, "quotaExceeded")])
    naps: list = []
    with pytest.raises(PublishError) as excinfo:
        upload(
            object(),
            _video(tmp_path),
            {"snippet": {}, "status": {}},
            service_factory=lambda creds: FakeYouTube(script),
            sleep=naps.append,
        )
    assert str(excinfo.value) == "YouTube quota exceeded"
    assert excinfo.value.retryable is True
    assert naps == []  # quota errors are surfaced, never retried in-process


@pytest.mark.parametrize(
    "error",
    [
        RawHttpError(403, "forbidden", b"<html>blocked</html>"),
        RawHttpError(403, "uploadLimitExceeded", b'{"error": {"message": "no errors list"}}'),
        BodylessHttpError(403, "accountSuspended"),
    ],
    ids=lambda error: error.resp.reason,
)
def test_upload_403_reason_falls_back_when_body_is_unusable(tmp_path, fake_google_api, error):
    script = ChunkScript([error])
    naps: list = []
    with pytest.raises(PublishError) as excinfo:
        upload(
            object(),
            _video(tmp_path),
            {"snippet": {}, "status": {}},
            service_factory=lambda creds: FakeYouTube(script),
            sleep=naps.append,
        )
    assert excinfo.value.retryable is False
    assert error.resp.reason in str(excinfo.value)
    assert naps == []


def test_upload_retries_connection_errors_without_http_status(tmp_path, fake_google_api):
    script = ChunkScript([ConnectionError("socket reset"), ({"id": "plain-ok"}, None)])
    naps: list = []
    video_id = upload(
        object(),
        _video(tmp_path),
        {"snippet": {}, "status": {}},
        service_factory=lambda creds: FakeYouTube(script),
        sleep=naps.append,
    )
    assert video_id == "plain-ok"
    assert naps == [1.0]


def test_upload_gives_up_after_max_retries(tmp_path, fake_google_api):
    script = ChunkScript([JsonHttpError(503, "backendError") for _ in range(yt._MAX_RETRIES + 1)])
    naps: list = []
    with pytest.raises(PublishError) as excinfo:
        upload(
            object(),
            _video(tmp_path),
            {"snippet": {}, "status": {}},
            service_factory=lambda creds: FakeYouTube(script),
            sleep=naps.append,
        )
    assert excinfo.value.retryable is True
    assert f"failed after {yt._MAX_RETRIES} retries" in str(excinfo.value)
    assert "backendError" in str(excinfo.value)
    assert naps == [1.0, 2.0, 4.0, 8.0, 16.0]  # full exponential backoff ladder
    assert script.calls == yt._MAX_RETRIES + 1


def test_upload_default_service_factory_wires_the_google_client(tmp_path, fake_google_api):
    script = ChunkScript([({"id": "wired"}, None)])
    service = FakeYouTube(script)
    build_calls: list = []

    def fake_build(service_name, version, credentials=None, cache_discovery=True, **kwargs):
        build_calls.append((service_name, version, credentials, cache_discovery, kwargs))
        return service

    fake_google_api.discovery.build = fake_build

    credentials = object()
    video = _video(tmp_path, size=32)
    body = build_metadata("short", "wired", "desc")

    video_id = upload(credentials, str(video), body, chunk_size=1024)  # service_factory=None default

    assert video_id == "wired"
    assert build_calls == [("youtube", "v3", credentials, False, {})]
    (media,) = fake_google_api.media
    assert media.args == (str(video),)
    assert media.kwargs == {"mimetype": "video/mp4", "chunksize": 1024, "resumable": True}
    assert service.insert_kwargs == {"part": "snippet,status", "body": body, "media_body": media}


def test_upload_hands_the_same_credentials_to_the_service_factory(tmp_path, fake_google_api):
    script = ChunkScript([({"id": "creds-ok"}, None)])
    credentials = object()
    received: list = []

    def factory(creds):
        received.append(creds)
        return FakeYouTube(script)

    # progress callback omitted on purpose: the default no-op must be safe
    video_id = upload(
        credentials,
        _video(tmp_path),
        {"snippet": {}, "status": {}},
        service_factory=factory,
    )
    assert video_id == "creds-ok"
    assert received == [credentials]


@pytest.mark.xfail(strict=True, reason="BUG: build_metadata strips < and > from the title but not the description")
def test_metadata_description_has_angle_brackets_removed():
    # YouTube Data API: snippet.description may contain any UTF-8 character except < and >.
    body = build_metadata("video", "t", "use <b>bold</b> text")
    assert "<" not in body["snippet"]["description"] and ">" not in body["snippet"]["description"]
