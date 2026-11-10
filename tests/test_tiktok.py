"""TikTok Content Posting API adapter (UPS-683, slice 1). Every request goes through httpx.MockTransport: no network."""

import json

import httpx
import pytest

from video_studio import publisher
from video_studio import tiktok as tt
from video_studio.publisher import Publisher, PublishError
from video_studio.tiktok import CHUNK_BYTES, TikTokPublisher

TOKEN = "act.tt-SECRET-token-value-1234567890"
UPLOAD_URL = "https://open-upload.tiktokapis.com/video/?upload_id=abc123&X-Amz=1"
PUBLISH_ID = "v_pub_url~v2.1234567890"
MIB = 1024 * 1024


def _video(tmp_path, size: int):
    path = tmp_path / "video.mp4"
    pattern = bytes(range(251))
    path.write_bytes((pattern * (size // len(pattern) + 1))[:size])
    return path


class FakeTikTok:
    """Routes the three TikTok endpoints. Each test sets the responses it needs; every call is recorded."""

    def __init__(self, *, init=None, chunk_statuses=None, status=None):
        self.calls: list[httpx.Request] = []
        self.chunks: list[bytes] = []
        self.init_response = init or (
            200,
            {
                "data": {"publish_id": PUBLISH_ID, "upload_url": UPLOAD_URL},
                "error": {"code": "ok", "message": "", "log_id": "l1"},
            },
        )
        self.chunk_statuses = list(chunk_statuses or [])
        self.status_response = status or (
            200,
            {"data": {"status": "PUBLISH_COMPLETE"}, "error": {"code": "ok", "message": "", "log_id": "l2"}},
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        url = str(request.url)
        if url == "https://open.tiktokapis.com/v2/post/publish/video/init/":
            code, body = self.init_response
            return httpx.Response(code, json=body)
        if url == UPLOAD_URL:
            self.chunks.append(request.content)
            if self.chunk_statuses:
                code, body = self.chunk_statuses.pop(0)
                return httpx.Response(code, json=body) if body is not None else httpx.Response(code)
            last = request.headers["Content-Range"].split("/")[0].split(" ")[1].split("-")[1]
            total = int(request.headers["Content-Range"].split("/")[1])
            return httpx.Response(201 if int(last) + 1 == total else 206)
        if url == "https://open.tiktokapis.com/v2/post/publish/status/fetch/":
            code, body = self.status_response
            return httpx.Response(code, json=body)
        raise AssertionError(f"unexpected request to {url}")

    def transport(self):
        return httpx.MockTransport(self)

    def init_body(self) -> dict:
        init = next(c for c in self.calls if str(c.url).endswith("/video/init/"))
        return json.loads(init.content)


def _err(code: str, message: str = "") -> dict:
    return {"error": {"code": code, "message": message, "log_id": "log"}}


def _no_sleep(_seconds: float) -> None:
    return None


def _publisher(fake: FakeTikTok, sleeps: list | None = None) -> TikTokPublisher:
    return TikTokPublisher(
        TOKEN,
        transport=fake.transport(),
        sleep=(sleeps.append if sleeps is not None else _no_sleep),
    )


def assert_chunk_rules(source_info: dict) -> None:
    """TikTok's FILE_UPLOAD rules: one chunk up to 64 MiB; otherwise 5-64 MiB chunks, floor-divided count (at most
    1000), and the final chunk absorbs the remainder (at most 128 MiB)."""
    size, chunk, count = source_info["video_size"], source_info["chunk_size"], source_info["total_chunk_count"]
    assert 1 <= count <= 1000
    if count == 1:
        assert chunk == size
        assert size <= 64 * MIB
    else:
        assert 5 * MIB <= chunk <= 64 * MIB
        assert count == size // chunk
        assert size - (count - 1) * chunk <= 128 * MIB


def test_tiktok_satisfies_the_common_publisher_protocol():
    pub = TikTokPublisher(TOKEN)
    assert isinstance(pub, Publisher)
    assert pub.platform == "tiktok"
    assert "tiktok" in publisher.PLATFORMS
    assert isinstance(publisher.publisher_for("tiktok", TOKEN), TikTokPublisher)
    with pytest.raises(PublishError) as exc:
        publisher.publisher_for("myspace", TOKEN)
    assert exc.value.kind == "unsupported_platform"


def test_the_publisher_protocol_requires_close():
    class NoClose:
        platform = "bare"

        def publish(self, video_path, *, title, privacy, on_progress=None):
            return PUBLISH_ID

        def status(self, publish_id):
            raise NotImplementedError

    assert not isinstance(NoClose(), Publisher)


def test_publisher_is_a_context_manager_that_closes_its_client():
    with TikTokPublisher(TOKEN, transport=httpx.MockTransport(lambda r: httpx.Response(500))) as pub:
        assert isinstance(pub, Publisher)
        client = pub._http
        assert not client.is_closed
    assert client.is_closed


# --- chunk plan ----------------------------------------------------------------------------------------------------


def test_a_video_up_to_64_mib_is_sent_in_one_chunk():
    assert tt.plan_chunks(12 * MIB) == (12 * MIB, 1)
    assert tt.plan_chunks(22 * MIB + 3) == (22 * MIB + 3, 1)
    assert tt.plan_chunks(64 * MIB) == (64 * MIB, 1)


@pytest.mark.parametrize("size", [1, 5 * MIB, 12 * MIB, 64 * MIB, 64 * MIB + 1, 75 * MIB, 22 * MIB + 3])
def test_every_chunk_plan_obeys_tiktok_rules(size):
    chunk, count = tt.plan_chunks(size)
    assert_chunk_rules({"video_size": size, "chunk_size": chunk, "total_chunk_count": count})


def test_a_video_over_64_mib_is_floor_divided_with_the_remainder_in_the_last_chunk():
    assert tt.plan_chunks(75 * MIB) == (CHUNK_BYTES, 7)


def test_a_video_too_large_for_1000_chunks_is_refused_locally():
    with pytest.raises(PublishError) as exc:
        tt.plan_chunks(70_000 * MIB)
    assert exc.value.kind == "rejected"


# --- happy path ----------------------------------------------------------------------------------------------------


def test_single_chunk_direct_post_happy_path(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok()

    publish_id = _publisher(fake).publish(video, title="Quiet morning #shorts", privacy="SELF_ONLY")

    assert publish_id == PUBLISH_ID
    init = fake.init_body()
    assert init["post_info"] == {
        "title": "Quiet morning #shorts",
        "privacy_level": "SELF_ONLY",
        "disable_duet": False,
        "disable_comment": False,
        "disable_stitch": False,
    }
    assert init["source_info"] == {
        "source": "FILE_UPLOAD",
        "video_size": 1 * MIB,
        "chunk_size": 1 * MIB,
        "total_chunk_count": 1,
    }
    assert_chunk_rules(init["source_info"])
    init_request = fake.calls[0]
    assert init_request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert fake.chunks == [video.read_bytes()]
    upload = fake.calls[1]
    assert upload.method == "PUT"
    assert upload.headers["Content-Type"] == "video/mp4"
    assert upload.headers["Content-Range"] == f"bytes 0-{MIB - 1}/{MIB}"
    assert "authorization" not in {k.lower() for k in upload.headers}


def test_large_video_uploads_in_ordered_chunks(tmp_path):
    size = 75 * MIB
    video = _video(tmp_path, size)
    fake = FakeTikTok()
    progress: list[float] = []

    publish_id = _publisher(fake).publish(video, title="Long", privacy="SELF_ONLY", on_progress=progress.append)

    assert publish_id == PUBLISH_ID
    source = fake.init_body()["source_info"]
    assert source["total_chunk_count"] == 7
    assert source["chunk_size"] == CHUNK_BYTES
    assert_chunk_rules(source)
    ranges = [c.headers["Content-Range"] for c in fake.calls[1:]]
    expected = [f"bytes {i * CHUNK_BYTES}-{i * CHUNK_BYTES + CHUNK_BYTES - 1}/{size}" for i in range(6)]
    expected.append(f"bytes {6 * CHUNK_BYTES}-{size - 1}/{size}")
    assert ranges == expected
    assert b"".join(fake.chunks) == video.read_bytes()
    assert progress[-1] == 1.0


def test_status_reports_published_and_failed(tmp_path):
    fake = FakeTikTok(status=(200, {"data": {"status": "PUBLISH_COMPLETE"}, "error": {"code": "ok"}}))
    assert _publisher(fake).status(PUBLISH_ID).state == "published"

    failed = FakeTikTok(
        status=(200, {"data": {"status": "FAILED", "fail_reason": "video_duration_too_short"}, "error": {"code": "ok"}})
    )
    result = _publisher(failed).status(PUBLISH_ID)
    assert result.state == "failed" and result.reason == "video_duration_too_short"

    processing = FakeTikTok(status=(200, {"data": {"status": "PROCESSING_UPLOAD"}, "error": {"code": "ok"}}))
    assert _publisher(processing).status(PUBLISH_ID).state == "processing"


def test_a_failure_reason_with_digits_is_kept(tmp_path):
    failed = FakeTikTok(
        status=(200, {"data": {"status": "FAILED", "fail_reason": "codec_h264"}, "error": {"code": "ok"}})
    )
    assert _publisher(failed).status(PUBLISH_ID).reason == "codec_h264"


# --- expired or revoked token --------------------------------------------------------------------------------------


def test_expired_token_is_a_clear_non_retryable_auth_error(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(init=(401, _err("access_token_invalid", f"token {TOKEN} expired")))

    with pytest.raises(PublishError) as exc:
        _publisher(fake).publish(video, title="t", privacy="SELF_ONLY")

    assert exc.value.kind == "auth"
    assert exc.value.retryable is False
    assert exc.value.outcome_unknown is False
    assert "reconnect TikTok" in str(exc.value)
    assert TOKEN not in str(exc.value)
    assert len(fake.calls) == 1  # no upload was attempted with a dead token


def test_token_rejected_inside_a_200_envelope_is_still_auth(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(init=(200, _err("access_token_invalid")))
    with pytest.raises(PublishError) as exc:
        _publisher(fake).publish(video, title="t", privacy="SELF_ONLY")
    assert exc.value.kind == "auth" and not exc.value.retryable


def test_missing_publish_video_scope_is_refused_as_auth(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(init=(403, _err("scope_not_authorized")))
    with pytest.raises(PublishError) as exc:
        _publisher(fake).publish(video, title="t", privacy="SELF_ONLY")
    assert exc.value.kind == "auth" and not exc.value.retryable
    assert "video.publish" in str(exc.value)


def test_scope_not_authorized_on_http_401_names_the_missing_permission(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(init=(401, _err("scope_not_authorized")))
    with pytest.raises(PublishError) as exc:
        _publisher(fake).publish(video, title="t", privacy="SELF_ONLY")
    assert exc.value.kind == "auth" and not exc.value.retryable
    assert "video.publish" in str(exc.value)
    assert "expired" not in str(exc.value)


# --- upstream failures ---------------------------------------------------------------------------------------------


def test_upstream_5xx_on_init_is_retryable_and_names_no_body(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(init=(503, {"error": {"code": "internal", "message": f"upstream echoed {TOKEN}"}}))

    with pytest.raises(PublishError) as exc:
        _publisher(fake).publish(video, title="t", privacy="SELF_ONLY")

    assert exc.value.kind == "network"
    assert exc.value.retryable is True
    assert exc.value.outcome_unknown is False  # nothing was created yet
    assert TOKEN not in str(exc.value)
    assert "upstream echoed" not in str(exc.value)


def test_internal_error_inside_a_200_envelope_is_retryable(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(init=(200, _err("internal_error")))
    with pytest.raises(PublishError) as exc:
        _publisher(fake).publish(video, title="t", privacy="SELF_ONLY")
    assert exc.value.kind == "network" and exc.value.retryable is True
    assert exc.value.outcome_unknown is False


def test_an_error_code_with_digits_inside_a_200_envelope_is_a_permanent_rejection(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(init=(200, {"error": {"code": "invalid_param_1", "message": "", "log_id": "x"}}))
    with pytest.raises(PublishError) as exc:
        _publisher(fake).publish(video, title="t", privacy="SELF_ONLY")
    assert exc.value.kind == "rejected" and exc.value.retryable is False
    assert "invalid_param_1" in str(exc.value)


def test_a_transient_chunk_failure_is_retried_in_process(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(chunk_statuses=[(500, None), (502, None)])
    sleeps: list[float] = []

    assert _publisher(fake, sleeps).publish(video, title="t", privacy="SELF_ONLY") == PUBLISH_ID

    # Two failed PUTs, then the same bytes went through: no second init, so no duplicate post.
    assert len([c for c in fake.calls if str(c.url).endswith("/video/init/")]) == 1
    assert len(fake.chunks) == 3
    assert all(c == video.read_bytes() for c in fake.chunks)
    assert sleeps == [1, 2]


def test_a_request_timeout_on_a_chunk_is_retried(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(chunk_statuses=[(408, None)])
    sleeps: list[float] = []
    assert _publisher(fake, sleeps).publish(video, title="t", privacy="SELF_ONLY") == PUBLISH_ID
    assert len(fake.chunks) == 2
    assert sleeps == [1]


def test_persistent_chunk_failure_is_retryable_with_unknown_outcome(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(chunk_statuses=[(500, None)] * 10)

    with pytest.raises(PublishError) as exc:
        _publisher(fake, []).publish(video, title="t", privacy="SELF_ONLY")

    assert exc.value.kind == "network"
    assert exc.value.retryable is True
    assert exc.value.outcome_unknown is True  # the last chunk may have landed before the connection failed


def test_a_persistent_failure_on_a_non_final_chunk_leaves_no_unknown_outcome(tmp_path):
    video = _video(tmp_path, 75 * MIB)
    fake = FakeTikTok(chunk_statuses=[(500, None)] * 10)

    with pytest.raises(PublishError) as exc:
        _publisher(fake, []).publish(video, title="t", privacy="SELF_ONLY")

    # The first chunk never landed, so the final chunk was never sent: a fresh init cannot duplicate a post.
    assert exc.value.kind == "network" and exc.value.retryable is True
    assert exc.value.outcome_unknown is False
    assert len(fake.chunks) == 4  # first attempt plus three retries, all on chunk 0


def test_a_persistent_failure_on_the_final_chunk_keeps_unknown_outcome(tmp_path):
    video = _video(tmp_path, 75 * MIB)
    fake = FakeTikTok(chunk_statuses=[(206, None)] * 6 + [(500, None)] * 10)

    with pytest.raises(PublishError) as exc:
        _publisher(fake, []).publish(video, title="t", privacy="SELF_ONLY")

    assert exc.value.kind == "network" and exc.value.retryable is True
    assert exc.value.outcome_unknown is True


def test_rate_limit_is_retryable(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(init=(429, _err("rate_limit_exceeded")))
    with pytest.raises(PublishError) as exc:
        _publisher(fake).publish(video, title="t", privacy="SELF_ONLY")
    assert exc.value.kind == "rate_limited" and exc.value.retryable


def test_a_persistent_rate_limit_on_a_chunk_is_rate_limited_not_unknown(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(chunk_statuses=[(429, None)] * 10)
    with pytest.raises(PublishError) as exc:
        _publisher(fake, []).publish(video, title="t", privacy="SELF_ONLY")
    assert exc.value.kind == "rate_limited"
    assert exc.value.retryable is True
    assert exc.value.outcome_unknown is False


def test_a_client_error_on_the_upload_is_a_permanent_rejection(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(chunk_statuses=[(400, _err("invalid_file_upload"))])
    with pytest.raises(PublishError) as exc:
        _publisher(fake).publish(video, title="t", privacy="SELF_ONLY")
    assert exc.value.kind == "rejected" and exc.value.retryable is False
    assert "invalid_file_upload" in str(exc.value)


def test_connection_failures_are_retryable_network_errors(tmp_path):
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    video = _video(tmp_path, 1 * MIB)
    pub = TikTokPublisher(TOKEN, transport=httpx.MockTransport(refuse), sleep=_no_sleep)
    with pytest.raises(PublishError) as exc:
        pub.publish(video, title="t", privacy="SELF_ONLY")
    assert exc.value.kind == "network" and exc.value.retryable is True
    assert exc.value.outcome_unknown is False

    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(PublishError) as status_exc:
        TikTokPublisher(TOKEN, transport=httpx.MockTransport(slow)).status(PUBLISH_ID)
    assert status_exc.value.kind == "network" and status_exc.value.retryable is True


def test_a_dropped_connection_on_a_chunk_is_retried_with_the_same_bytes(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok()
    dropped = {"once": False}

    def flaky(request):
        if str(request.url) == UPLOAD_URL and not dropped["once"]:
            dropped["once"] = True
            raise httpx.ConnectError("reset", request=request)
        return fake(request)

    pub = TikTokPublisher(TOKEN, transport=httpx.MockTransport(flaky), sleep=_no_sleep)
    assert pub.publish(video, title="t", privacy="SELF_ONLY") == PUBLISH_ID
    assert fake.chunks == [video.read_bytes()]


def test_upload_url_off_tiktok_is_refused_before_any_bytes_are_sent(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(
        init=(
            200,
            {"data": {"publish_id": PUBLISH_ID, "upload_url": "https://evil.example.com/up"}, "error": {"code": "ok"}},
        )
    )
    with pytest.raises(PublishError) as exc:
        _publisher(fake).publish(video, title="t", privacy="SELF_ONLY")
    assert exc.value.kind == "bad_response"
    assert fake.chunks == []


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://open-upload.tiktokapis.com/video/?upload_id=x",
        "https://evil-tiktokapis.com/up",
        "https://open-upload.tiktokapis.com.evil.example.com/up",
        "https://user@open-upload.tiktokapis.com/up",
        "https://open-upload.tiktokapis.com:8443/up",
        "https://open-upload.tiktokapis.com/up\n",
        "https://open-upload.tiktokapis.com/up with space",
    ],
)
def test_upload_urls_that_are_not_clean_tiktok_https_are_refused(tmp_path, bad_url):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(init=(200, {"data": {"publish_id": PUBLISH_ID, "upload_url": bad_url}, "error": {"code": "ok"}}))
    with pytest.raises(PublishError) as exc:
        _publisher(fake).publish(video, title="t", privacy="SELF_ONLY")
    assert exc.value.kind == "bad_response"
    assert fake.chunks == []


def test_unparseable_init_answer_is_bad_response(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok(init=(200, {"error": {"code": "ok"}}))
    with pytest.raises(PublishError) as exc:
        _publisher(fake).publish(video, title="t", privacy="SELF_ONLY")
    assert exc.value.kind == "bad_response"


# --- inputs refused locally -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("token", ["", "   ", "act.tok\n", "act tok", "act\ttok"])
def test_a_missing_or_malformed_token_is_refused_before_the_network(token):
    with pytest.raises(PublishError) as exc:
        TikTokPublisher(token)
    assert exc.value.kind == "auth"
    assert "reconnect" in str(exc.value) or "connect TikTok" in str(exc.value)


def test_an_empty_file_is_missing(tmp_path):
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    fake = FakeTikTok()
    with pytest.raises(PublishError) as exc:
        _publisher(fake).publish(empty, title="t", privacy="SELF_ONLY")
    assert exc.value.kind == "missing_file"
    assert fake.calls == []


def test_the_caption_limit_counts_utf16_units(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok()
    pub = _publisher(fake)
    # Each rocket is one code point but two UTF-16 units: 1100 of them is exactly the 2200-unit limit.
    assert pub.publish(video, title="\U0001f680" * 1100, privacy="SELF_ONLY") == PUBLISH_ID
    calls_before = len(fake.calls)
    with pytest.raises(PublishError) as exc:
        pub.publish(video, title="\U0001f680" * 1101, privacy="SELF_ONLY")
    assert exc.value.kind == "rejected"
    assert len(fake.calls) == calls_before


def test_bad_inputs_never_reach_the_network(tmp_path):
    fake = FakeTikTok()
    pub = _publisher(fake)
    with pytest.raises(PublishError) as missing:
        pub.publish(tmp_path / "nope.mp4", title="t", privacy="SELF_ONLY")
    assert missing.value.kind == "missing_file"

    video = _video(tmp_path, 1 * MIB)
    with pytest.raises(PublishError) as empty_title:
        pub.publish(video, title="", privacy="SELF_ONLY")
    assert empty_title.value.kind == "rejected"

    with pytest.raises(PublishError) as blank_title:
        pub.publish(video, title="   ", privacy="SELF_ONLY")
    assert blank_title.value.kind == "rejected"

    with pytest.raises(PublishError) as long_title:
        pub.publish(video, title="x" * 2201, privacy="SELF_ONLY")
    assert long_title.value.kind == "rejected"

    with pytest.raises(PublishError) as bad_privacy:
        pub.publish(video, title="t", privacy="PUBLIC_ON_MARS")
    assert bad_privacy.value.kind == "rejected"

    with pytest.raises(PublishError) as bad_id:
        pub.status("../../etc")
    assert bad_id.value.kind == "rejected"

    assert fake.calls == []


def test_default_privacy_is_self_only(tmp_path):
    video = _video(tmp_path, 1 * MIB)
    fake = FakeTikTok()
    _publisher(fake).publish(video, title="t")
    assert fake.init_body()["post_info"]["privacy_level"] == "SELF_ONLY"
