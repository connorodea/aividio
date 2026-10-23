from __future__ import annotations

import json

import pytest

from video_studio import youtube as yt
from video_studio.youtube import PublishError, VideoMeta, build_metadata, classify, upload


class FakeStatus:
    def __init__(self, progress):
        self._progress = progress

    def progress(self):
        return self._progress


class FakeResp:
    def __init__(self, status, reason):
        self.status = status
        self.reason = reason


class FakeHttpError(Exception):
    def __init__(self, status, reason):
        super().__init__(f"HTTP {status}: {reason}")
        self.resp = FakeResp(status, reason)
        self.content = json.dumps(
            {"error": {"errors": [{"reason": reason}]}}
        ).encode()


class FakeRequest:
    def __init__(self, steps):
        self.steps = list(steps)

    def next_chunk(self):
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class FakeService:
    def __init__(self, request):
        self._request = request

    def videos(self):
        return self

    def insert(self, **kwargs):
        return self._request


def _video(tmp_path):
    p = tmp_path / "v.mp4"
    p.write_bytes(b"\0" * 16)
    return p


def test_classify():
    assert classify(VideoMeta(1080, 1920, 60_000)) == "short"
    assert classify(VideoMeta(1080, 1920, 200_000)) == "video"
    assert classify(VideoMeta(1920, 1080, 30_000)) == "video"
    assert classify(VideoMeta(1080, 1080, 30_000)) == "video"


def test_metadata_limits():
    title = "t" * 60 + "<bad>" + "t" * 60
    tags = ["a" * 40, "b" * 480]
    body = build_metadata("video", title, "d" * 6000, tags, "unlisted")
    snippet = body["snippet"]
    assert len(snippet["title"]) == 100
    assert "<" not in snippet["title"] and ">" not in snippet["title"]
    assert snippet["tags"] == ["a" * 30, "b" * 30]  # each tag is cut to 30 chars, both fit in 500
    assert len(snippet["description"].encode("utf-8")) <= 5000
    assert body["status"]["privacyStatus"] == "unlisted"
    assert body["status"]["selfDeclaredMadeForKids"] is False


def test_shorts_hashtag_in_title():
    body = build_metadata("short", "My clip", "desc", ["a"], "public")
    assert body["snippet"]["title"] == "My clip #Shorts"
    assert not body["snippet"]["description"].startswith("#Shorts")


def test_shorts_hashtag_falls_back_to_description():
    body = build_metadata("short", "x" * 98, "desc", [], "public")
    assert len(body["snippet"]["title"]) == 98
    assert body["snippet"]["description"].startswith("#Shorts")


def test_shorts_hashtag_already_present():
    body = build_metadata("short", "Fun #Shorts", "desc", [], "public")
    assert body["snippet"]["title"] == "Fun #Shorts"


def test_invalid_privacy():
    with pytest.raises(ValueError):
        build_metadata("video", "t", "d", [], "friends")


def test_upload_happy_path(tmp_path):
    req = FakeRequest([(None, FakeStatus(0.5)), ({"id": "abc"}, None)])
    seen = []
    vid = upload(
        object(),
        _video(tmp_path),
        build_metadata("short", "t", "d", [], "private"),
        progress=seen.append,
        service_factory=lambda c: FakeService(req),
    )
    assert vid == "abc"
    assert seen == [0.5, 1.0]


def test_upload_retries_on_503(tmp_path):
    steps = [
        FakeHttpError(503, "backendError"),
        FakeHttpError(503, "backendError"),
        ({"id": "ok"}, None),
    ]
    req = FakeRequest(steps)
    slept = []
    vid = upload(
        object(),
        _video(tmp_path),
        {"snippet": {}, "status": {}},
        service_factory=lambda c: FakeService(req),
        sleep=slept.append,
    )
    assert vid == "ok"
    assert slept == [1.0, 2.0]


def test_upload_quota_exceeded(tmp_path):
    req = FakeRequest([FakeHttpError(403, "quotaExceeded")])
    with pytest.raises(PublishError) as exc:
        upload(
            object(),
            _video(tmp_path),
            {"snippet": {}, "status": {}},
            service_factory=lambda c: FakeService(req),
            sleep=lambda s: None,
        )
    assert exc.value.retryable is True
    assert "quota" in str(exc.value).lower()


def test_upload_client_error_not_retryable(tmp_path):
    req = FakeRequest([FakeHttpError(400, "badRequest")])
    with pytest.raises(PublishError) as exc:
        upload(
            object(),
            _video(tmp_path),
            {"snippet": {}, "status": {}},
            service_factory=lambda c: FakeService(req),
            sleep=lambda s: None,
        )
    assert exc.value.retryable is False
    assert "badRequest" in str(exc.value)


def test_upload_missing_file(tmp_path):
    req = FakeRequest([({"id": "x"}, None)])
    with pytest.raises(PublishError):
        upload(
            object(),
            tmp_path / "nope.mp4",
            {"snippet": {}, "status": {}},
            service_factory=lambda c: FakeService(req),
        )
    assert req.steps == [({"id": "x"}, None)]  # the upload request was never started


def test_login_wiring(monkeypatch, tmp_path):
    pytest.importorskip("google_auth_oauthlib")
    import google_auth_oauthlib.flow as flowmod

    class FakeCreds:
        def to_json(self):
            return json.dumps({"token": "tok"})

    class FakeFlow:
        @classmethod
        def from_client_secrets_file(cls, path, scopes):
            assert scopes == yt.SCOPES
            return cls()

        def run_local_server(self, port, open_browser):
            assert port == 0 and open_browser is False
            return FakeCreds()

    monkeypatch.setattr(flowmod, "InstalledAppFlow", FakeFlow)
    secrets = tmp_path / "client.json"
    secrets.write_text("{}")
    token = tmp_path / "token.json"
    yt.login(secrets, token, open_browser=False)
    assert json.loads(token.read_text())["token"] == "tok"


def test_api_reason_falls_back_when_errors_list_is_empty():
    from types import SimpleNamespace

    from video_studio.youtube import _api_reason

    exc = SimpleNamespace(content=b'{"error": {"errors": []}}', resp=SimpleNamespace(reason="Forbidden"))
    assert _api_reason(exc) == "Forbidden"
