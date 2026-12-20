"""Unit tests for the official X API v2 (x_publisher.py) and LinkedIn Community Management API (linkedin.py)
adapters (VS-09-001). Every HTTP call is stubbed via httpx.MockTransport: no live third-party requests are ever made.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from urllib.parse import quote

import httpx
import pytest

from video_studio import linkedin, publisher, x_publisher
from video_studio.linkedin import LinkedInPublisher
from video_studio.publisher import PublishError, PublishStatus
from video_studio.x_publisher import XPublisher

X_TOKEN = "x-oauth2-secret-token-value"
X_HANDLE = "studio_test"
X_MEDIA_ID = "1890000000000000001"
X_TWEET_ID = "1890000000000000999"

LI_TOKEN = "li-oauth2-secret-token-value"
LI_PERSON_URN = "urn:li:person:AbCdEf1234"
LI_ORG_URN = "urn:li:organization:987654321"
LI_VIDEO_URN = "urn:li:video:D5605AQHtest123"
LI_POST_URN = "urn:li:share:7290000000000000001"
LI_UPLOAD_URL_1 = "https://www.linkedin.com/dms-uploads/sp/v2/part1?sig=abc"
LI_UPLOAD_URL_2 = "https://www.linkedin.com/dms-uploads/sp/v2/part2?sig=def"


@pytest.fixture
def video(tmp_path):
    p = tmp_path / "final.mp4"
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x01\x02\x03\x04" * 1024)
    return p


@pytest.fixture
def real_mp4(tmp_path):
    """A real 9:16 H.264 + AAC playable MP4 verified with ffprobe (skipped if ffmpeg is unavailable)."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not installed")
    out = tmp_path / "vertical_real.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=1080x1920:r=30:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(out),
        ],
        check=True,
        capture_output=True,
    )
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(out)],
        check=True,
        capture_output=True,
        text=True,
    )
    streams = json.loads(probe.stdout)["streams"]
    v = next(s for s in streams if s["codec_type"] == "video")
    a = next(s for s in streams if s["codec_type"] == "audio")
    assert (v["width"], v["height"], v["codec_name"]) == (1080, 1920, "h264")
    assert a["codec_name"] == "aac"
    return out


# ====================================================================================================================
# X API v2 adapter tests
# ====================================================================================================================


def _x_api(
    calls: list,
    *,
    fail_at: str | None = None,
    proc_seq=("pending", "succeeded"),
    tweet_body=None,
    chunk_failures: int = 0,
    status_resp=None,
):
    states = list(proc_seq)
    append_attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), dict(request.headers), request.content))
        assert request.url.host == "api.x.com", f"unexpected non-v2 X host: {request.url.host}"
        path = request.url.path
        if request.method == "POST" and path == "/2/media/upload/initialize":
            if fail_at == "init_401":
                return httpx.Response(401, json={"title": "Unauthorized", "detail": f"bad token {X_TOKEN}"})
            if fail_at == "init_429":
                return httpx.Response(429, json={"title": "Too Many Requests"})
            if fail_at == "init_500":
                return httpx.Response(503, json={"title": "Service Unavailable"})
            if fail_at == "init_bad_id":
                return httpx.Response(200, json={"data": {"id": "not-numeric"}})
            return httpx.Response(200, json={"data": {"id": X_MEDIA_ID, "media_key": "7_" + X_MEDIA_ID}})
        if request.method == "POST" and path == f"/2/media/upload/{X_MEDIA_ID}/append":
            append_attempts["count"] += 1
            if fail_at == "append_401":
                return httpx.Response(401, json={"title": "Unauthorized"})
            if fail_at == "append_400":
                return httpx.Response(400, json={"title": "BadRequest"})
            if fail_at == "append_500_always":
                return httpx.Response(500, json={"title": "Error"})
            if fail_at == "append_429_always":
                return httpx.Response(429, json={"title": "TooManyRequests"})
            if append_attempts["count"] <= chunk_failures:
                return httpx.Response(503, json={"title": "Temporary"})
            return httpx.Response(204)
        if request.method == "POST" and path == f"/2/media/upload/{X_MEDIA_ID}/finalize":
            if fail_at == "finalize_failed":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "id": X_MEDIA_ID,
                            "processing_info": {
                                "state": "failed",
                                "error": {"code": 1, "name": "InvalidMedia", "message": "corrupt"},
                            },
                        }
                    },
                )
            first_state = states.pop(0) if len(states) > 1 else (states[0] if states else "succeeded")
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": X_MEDIA_ID,
                        "processing_info": {"state": first_state, "check_after_secs": 1},
                    }
                },
            )
        if request.method == "GET" and path == "/2/media/upload":
            assert request.url.params.get("command") == "STATUS"
            assert request.url.params.get("media_id") == X_MEDIA_ID
            cur = states.pop(0) if len(states) > 1 else (states[0] if states else "succeeded")
            if cur == "failed":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "id": X_MEDIA_ID,
                            "processing_info": {"state": "failed", "error": {"name": "UnsupportedCodec"}},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={"data": {"id": X_MEDIA_ID, "processing_info": {"state": cur, "check_after_secs": 1}}},
            )
        if request.method == "POST" and path == "/2/tweets":
            if fail_at == "tweet_500":
                return httpx.Response(500, json={"title": "InternalError"})
            if fail_at == "tweet_403":
                return httpx.Response(403, json={"title": "Forbidden", "detail": f"token {X_TOKEN}"})
            if tweet_body is not None:
                return httpx.Response(201, json=tweet_body)
            return httpx.Response(201, json={"data": {"id": X_TWEET_ID, "text": "ok"}})
        if request.method == "GET" and path == f"/2/tweets/{X_TWEET_ID}":
            if status_resp is not None:
                return status_resp
            return httpx.Response(200, json={"data": {"id": X_TWEET_ID, "author_id": "42"}})
        return httpx.Response(404, json={"title": "Not Found"})

    return handler


def _x_pub(handler, **kw):
    return XPublisher(
        X_TOKEN,
        handle=kw.pop("handle", X_HANDLE),
        transport=httpx.MockTransport(handler),
        sleep=lambda s: None,
        **kw,
    )


def test_x_publish_runs_official_v2_flow_in_order_and_returns_tweet_id(video):
    calls: list = []
    progress: list[float] = []
    with _x_pub(_x_api(calls, proc_seq=("pending", "in_progress", "succeeded")), chunk_bytes=1500) as pub:
        tweet_id = pub.publish(video, title="Tides in 60 seconds", privacy="public", on_progress=progress.append)
    assert tweet_id == X_TWEET_ID
    assert progress[-1] == 1.0 and len(progress) >= 3  # multi-chunk upload verified
    paths = [(m, u.split("api.x.com")[-1]) for m, u, _, _ in calls]
    assert paths[0] == ("POST", "/2/media/upload/initialize")
    append_calls = [p for p in paths if p[1].endswith("/append")]
    assert len(append_calls) == len(progress)
    assert ("POST", f"/2/media/upload/{X_MEDIA_ID}/finalize") in paths
    assert ("GET", f"/2/media/upload?command=STATUS&media_id={X_MEDIA_ID}") in paths
    assert paths[-1] == ("POST", "/2/tweets")
    assert all(h["authorization"] == f"Bearer {X_TOKEN}" for _, _, h, _ in calls)
    tweet_payload = json.loads(calls[-1][3])
    assert tweet_payload == {"text": "Tides in 60 seconds", "media": {"media_ids": [X_MEDIA_ID]}}


def test_x_publish_real_ffprobe_mp4(real_mp4):
    calls: list = []
    with _x_pub(_x_api(calls, proc_seq=("succeeded",))) as pub:
        assert pub.publish(real_mp4, title="Real 9:16 MP4 test", privacy="public") == X_TWEET_ID
    init_body = json.loads(calls[0][3])
    assert init_body == {
        "total_bytes": real_mp4.stat().st_size,
        "media_type": "video/mp4",
        "media_category": "tweet_video",
    }


def test_x_chunk_upload_retries_transient_503_and_succeeds(video):
    calls: list = []
    with _x_pub(_x_api(calls, proc_seq=("succeeded",), chunk_failures=2)) as pub:
        assert pub.publish(video, title="Retry test", privacy="public") == X_TWEET_ID
    appends = [c for c in calls if c[1].endswith("/append")]
    assert len(appends) == 3


def test_x_status_returns_handle_url_or_web_fallback():
    with _x_pub(_x_api([])) as pub:
        assert pub.status(X_TWEET_ID) == PublishStatus(
            "published", post_id=X_TWEET_ID, post_url=f"https://x.com/{X_HANDLE}/status/{X_TWEET_ID}"
        )
    with _x_pub(_x_api([]), handle=None) as pub:
        assert pub.status(X_TWEET_ID) == PublishStatus(
            "published", post_id=X_TWEET_ID, post_url=f"https://x.com/i/web/status/{X_TWEET_ID}"
        )


def test_x_status_reports_failed_on_404_or_v2_errors():
    with _x_pub(_x_api([], status_resp=httpx.Response(404))) as pub:
        assert pub.status(X_TWEET_ID) == PublishStatus("failed", reason="not_found")
    with _x_pub(_x_api([], status_resp=httpx.Response(200, json={"errors": [{"title": "Not Found Error"}]}))) as pub:
        assert pub.status(X_TWEET_ID) == PublishStatus("failed", reason="not_found")


def test_x_validation_errors_before_any_http_call(video, tmp_path):
    with pytest.raises(PublishError, match="no usable X access token"):
        XPublisher("has space")
    with pytest.raises(PublishError, match="X handle"):
        XPublisher(X_TOKEN, handle="bad handle!")
    with pytest.raises(PublishError, match="chunk size"):
        XPublisher(X_TOKEN, chunk_bytes=0)
    calls: list = []
    with _x_pub(_x_api(calls)) as pub:
        with pytest.raises(PublishError) as exc:
            pub.publish(video, title="Hi", privacy="private")
        assert exc.value.kind == "rejected"
        with pytest.raises(PublishError, match="empty"):
            pub.publish(video, title="   ", privacy="public")
        with pytest.raises(PublishError, match="280"):
            pub.publish(video, title="x" * 281, privacy="public")
        with pytest.raises(PublishError) as exc:
            pub.publish(tmp_path / "missing.mp4", title="Hi", privacy="public")
        assert exc.value.kind == "missing_file"
        with pytest.raises(PublishError, match="not an X post id"):
            pub.status("../etc")
    assert calls == []


def test_x_auth_error_never_echoes_token(video):
    with _x_pub(_x_api([], fail_at="init_401")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="public")
    assert exc.value.kind == "auth" and not exc.value.retryable and X_TOKEN not in str(exc.value)
    with _x_pub(_x_api([], fail_at="tweet_403")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="public")
    assert exc.value.kind == "auth" and X_TOKEN not in str(exc.value)


def test_x_rate_limit_and_5xx_before_post_are_retryable_not_unknown(video):
    with _x_pub(_x_api([], fail_at="init_429")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="public")
    assert exc.value.kind == "rate_limited" and exc.value.retryable and not exc.value.outcome_unknown
    with _x_pub(_x_api([], fail_at="init_500")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="public")
    assert exc.value.kind == "network" and exc.value.retryable and not exc.value.outcome_unknown


def test_x_chunk_failures_classify_auth_rejected_rate_limited_and_network(video):
    with _x_pub(_x_api([], fail_at="append_401")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="public")
    assert exc.value.kind == "auth"
    with _x_pub(_x_api([], fail_at="append_400")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="public")
    assert exc.value.kind == "rejected"
    with _x_pub(_x_api([], fail_at="append_429_always")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="public")
    assert exc.value.kind == "rate_limited" and exc.value.retryable and not exc.value.outcome_unknown
    with _x_pub(_x_api([], fail_at="append_500_always")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="public")
    assert exc.value.kind == "network" and exc.value.retryable and not exc.value.outcome_unknown


def test_x_processing_failure_and_timeout_stop_before_creating_tweet(video, monkeypatch):
    calls: list = []
    with _x_pub(_x_api(calls, fail_at="finalize_failed")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="public")
    assert exc.value.kind == "rejected" and "InvalidMedia" in str(exc.value)
    assert not any(c[1].endswith("/2/tweets") for c in calls)

    monkeypatch.setattr(x_publisher, "PROCESSING_POLL_LIMIT", 3)
    calls2: list = []
    with _x_pub(_x_api(calls2, proc_seq=("in_progress",))) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="public")
    assert exc.value.retryable and "nothing was posted" in str(exc.value)
    assert not any(c[1].endswith("/2/tweets") for c in calls2)


def test_x_create_tweet_ambiguous_failures_are_outcome_unknown(video):
    with _x_pub(_x_api([], fail_at="tweet_500")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="public")
    assert exc.value.outcome_unknown is True and exc.value.retryable is True

    with _x_pub(_x_api([], tweet_body={"data": {}})) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="public")
    assert exc.value.outcome_unknown is True and exc.value.kind == "bad_response"

    def drop_on_tweet(request):
        if request.url.path == "/2/tweets":
            raise httpx.ConnectError("reset", request=request)
        return _x_api([], proc_seq=("succeeded",))(request)

    with _x_pub(drop_on_tweet) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="public")
    assert exc.value.outcome_unknown is True


def test_registry_builds_x_adapter():
    assert "x" in publisher.PLATFORMS
    built = publisher.publisher_for("x", X_TOKEN, handle=X_HANDLE, transport=httpx.MockTransport(_x_api([])))
    assert isinstance(built, XPublisher)
    built.close()


# ====================================================================================================================
# LinkedIn Community Management API adapter tests
# ====================================================================================================================


def _li_api(
    calls: list,
    size: int,
    *,
    fail_at: str | None = None,
    video_seq=("PROCESSING", "AVAILABLE"),
    post_headers: dict | None = None,
    upload_urls: tuple[str, ...] | None = None,
    multipart: bool = True,
    part_failures: int = 0,
    post_status_resp=None,
):
    states = list(video_seq)
    put_attempts = {"count": 0}
    encoded_video = quote(LI_VIDEO_URN, safe="")
    encoded_post = quote(LI_POST_URN, safe="")

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), dict(request.headers), request.content))
        path = request.url.path
        raw_path = request.url.raw_path.decode("ascii").split("?", 1)[0]
        if request.method == "PUT":
            put_attempts["count"] += 1
            if fail_at == "part_missing_etag":
                return httpx.Response(200)
            if fail_at == "part_403":
                return httpx.Response(403)
            if fail_at == "part_400":
                return httpx.Response(400)
            if fail_at == "part_429_always":
                return httpx.Response(429)
            if fail_at == "part_500_always":
                return httpx.Response(503)
            if put_attempts["count"] <= part_failures:
                return httpx.Response(503)
            etag = '"etag-1"' if "part1" in str(request.url) else '"etag-2"'
            return httpx.Response(200, headers={"ETag": etag})
        assert request.url.host == "api.linkedin.com", f"unexpected LinkedIn host: {request.url.host}"
        assert request.headers.get("x-restli-protocol-version") == "2.0.0"
        assert request.headers.get("linkedin-version") == linkedin.API_VERSION
        if (
            request.method == "POST"
            and path == "/rest/videos"
            and request.url.params.get("action") == "initializeUpload"
        ):
            if fail_at == "init_401":
                return httpx.Response(401, json={"serviceErrorCode": 65600, "message": f"bad token {LI_TOKEN}"})
            if fail_at == "init_429":
                return httpx.Response(429, json={"code": "THROTTLED"})
            if fail_at == "init_500":
                return httpx.Response(500, json={"message": "boom"})
            if fail_at == "init_bad_range":
                return httpx.Response(
                    200,
                    json={
                        "value": {
                            "video": LI_VIDEO_URN,
                            "uploadToken": "tok-1",
                            "uploadInstructions": [{"uploadUrl": LI_UPLOAD_URL_1, "firstByte": 0, "lastByte": size}],
                        }
                    },
                )
            urls = upload_urls or ((LI_UPLOAD_URL_1, LI_UPLOAD_URL_2) if multipart else (LI_UPLOAD_URL_1,))
            if len(urls) == 2:
                mid = size // 2
                instructions = [
                    {"uploadUrl": urls[0], "firstByte": 0, "lastByte": mid - 1},
                    {"uploadUrl": urls[1], "firstByte": mid, "lastByte": size - 1},
                ]
            else:
                instructions = [{"uploadUrl": urls[0], "firstByte": 0, "lastByte": size - 1}]
            return httpx.Response(
                200,
                json={"value": {"video": LI_VIDEO_URN, "uploadToken": "tok-1", "uploadInstructions": instructions}},
            )
        if request.method == "POST" and path == "/rest/videos" and request.url.params.get("action") == "finalizeUpload":
            return httpx.Response(200)
        if request.method == "GET" and raw_path == f"/rest/videos/{encoded_video}":
            cur = states.pop(0) if len(states) > 1 else (states[0] if states else "AVAILABLE")
            return httpx.Response(200, json={"id": LI_VIDEO_URN, "status": cur})
        if request.method == "POST" and path == "/rest/posts":
            if fail_at == "post_500":
                return httpx.Response(500, json={"message": "err"})
            if fail_at == "post_403":
                return httpx.Response(403, json={"serviceErrorCode": 100, "message": f"denied {LI_TOKEN}"})
            hdrs = post_headers if post_headers is not None else {"x-restli-id": LI_POST_URN}
            return httpx.Response(201, headers=hdrs)
        if request.method == "GET" and raw_path == f"/rest/posts/{encoded_post}":
            if post_status_resp is not None:
                return post_status_resp
            return httpx.Response(200, json={"id": LI_POST_URN, "lifecycleState": "PUBLISHED"})
        return httpx.Response(404, json={"message": "not found"})

    return handler


def _li_pub(handler, *, author_urn: str = LI_PERSON_URN, **kw):
    return LinkedInPublisher(
        LI_TOKEN,
        author_urn=author_urn,
        transport=httpx.MockTransport(handler),
        sleep=lambda s: None,
        **kw,
    )


def test_linkedin_publish_runs_community_management_flow_and_returns_post_urn(video):
    calls: list = []
    progress: list[float] = []
    size = video.stat().st_size
    with _li_pub(_li_api(calls, size), author_urn=LI_ORG_URN) as pub:
        urn = pub.publish(video, title="Quarterly Update\n\nFull recap.", privacy="PUBLIC", on_progress=progress.append)
    assert urn == LI_POST_URN
    assert progress[-1] == 1.0 and len(progress) == 2

    # Verify exact official Community Management API endpoints and headers
    rest_calls = [c for c in calls if "api.linkedin.com" in c[1]]
    assert [c[1].split("api.linkedin.com")[-1] for c in rest_calls] == [
        "/rest/videos?action=initializeUpload",
        "/rest/videos?action=finalizeUpload",
        f"/rest/videos/{quote(LI_VIDEO_URN, safe='')}",
        f"/rest/videos/{quote(LI_VIDEO_URN, safe='')}",
        "/rest/posts",
    ]
    assert all(c[2]["authorization"] == f"Bearer {LI_TOKEN}" for c in rest_calls)

    # Verify PUT part uploads never send Bearer token and reassemble exact video bytes
    put_calls = [c for c in calls if c[0] == "PUT"]
    assert len(put_calls) == 2
    assert all("authorization" not in c[2] for c in put_calls)
    assert b"".join(c[3] for c in put_calls) == video.read_bytes()

    # Verify finalize received collected ETags in exact order
    finalize_body = json.loads(rest_calls[1][3])
    assert finalize_body["finalizeUploadRequest"]["uploadedPartIds"] == ['"etag-1"', '"etag-2"']

    # Verify /rest/posts payload
    post_body = json.loads(rest_calls[-1][3])
    assert post_body["author"] == LI_ORG_URN
    assert post_body["visibility"] == "PUBLIC"
    assert post_body["lifecycleState"] == "PUBLISHED"
    assert post_body["content"]["media"] == {"id": LI_VIDEO_URN, "title": "Quarterly Update"}


def test_linkedin_publish_real_ffprobe_mp4(real_mp4):
    calls: list = []
    with _li_pub(_li_api(calls, real_mp4.stat().st_size, video_seq=("AVAILABLE",), multipart=False)) as pub:
        assert pub.publish(real_mp4, title="Real 9:16 MP4 on LinkedIn", privacy="public") == LI_POST_URN
    init_body = json.loads(calls[0][3])
    assert init_body["initializeUploadRequest"]["fileSizeBytes"] == real_mp4.stat().st_size
    assert init_body["initializeUploadRequest"]["owner"] == LI_PERSON_URN


def test_linkedin_part_upload_retries_transient_503_and_succeeds(video):
    calls: list = []
    with _li_pub(_li_api(calls, video.stat().st_size, multipart=False, part_failures=2)) as pub:
        assert pub.publish(video, title="Retry part", privacy="PUBLIC") == LI_POST_URN
    assert len([c for c in calls if c[0] == "PUT"]) == 3


def test_linkedin_status_states():
    with _li_pub(_li_api([], 10)) as pub:
        assert pub.status(LI_POST_URN) == PublishStatus(
            "published",
            post_id=LI_POST_URN,
            post_url=f"https://www.linkedin.com/feed/update/{LI_POST_URN}/",
        )
    with _li_pub(
        _li_api([], 10, post_status_resp=httpx.Response(200, json={"id": LI_POST_URN, "lifecycleState": "PROCESSING"}))
    ) as pub:
        assert pub.status(LI_POST_URN) == PublishStatus("processing")
    with _li_pub(
        _li_api(
            [], 10, post_status_resp=httpx.Response(200, json={"id": LI_POST_URN, "lifecycleState": "PUBLISH_FAILED"})
        )
    ) as pub:
        assert pub.status(LI_POST_URN) == PublishStatus("failed", reason="publish_failed")
    with _li_pub(_li_api([], 10, post_status_resp=httpx.Response(404))) as pub:
        assert pub.status(LI_POST_URN) == PublishStatus("failed", reason="not_found")


def test_linkedin_validation_errors_before_any_http_call(video, tmp_path):
    with pytest.raises(PublishError, match="no usable LinkedIn access token"):
        LinkedInPublisher("has space", author_urn=LI_PERSON_URN)
    with pytest.raises(PublishError, match="author URN"):
        LinkedInPublisher(LI_TOKEN, author_urn="urn:li:company:123")
    with pytest.raises(PublishError, match="YYYYMM"):
        LinkedInPublisher(LI_TOKEN, author_urn=LI_PERSON_URN, api_version="bad")
    calls: list = []
    with _li_pub(_li_api(calls, video.stat().st_size)) as pub:
        with pytest.raises(PublishError) as exc:
            pub.publish(video, title="Hi", privacy="private")
        assert exc.value.kind == "rejected"
        with pytest.raises(PublishError, match="empty"):
            pub.publish(video, title="  ", privacy="PUBLIC")
        with pytest.raises(PublishError, match="3000"):
            pub.publish(video, title="x" * 3001, privacy="PUBLIC")
        with pytest.raises(PublishError) as exc:
            pub.publish(tmp_path / "missing.mp4", title="Hi", privacy="PUBLIC")
        assert exc.value.kind == "missing_file"
        with pytest.raises(PublishError, match="not a LinkedIn post URN"):
            pub.status("../etc")
    assert calls == []


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://evil.example/upload",
        "http://www.linkedin.com/dms-uploads/insecure",
        "https://169.254.169.254/latest/meta-data",
        "https://linkedin.com@evil.example/upload",
        "https://www.linkedin.com:8443/dms-uploads/port",
    ],
)
def test_linkedin_rejects_non_linkedin_upload_urls_without_sending_bytes(video, bad_url):
    calls: list = []
    with (
        _li_pub(_li_api(calls, video.stat().st_size, upload_urls=(bad_url,))) as pub,
        pytest.raises(PublishError, match="not a LinkedIn address") as exc,
    ):
        pub.publish(video, title="SSRF check", privacy="PUBLIC")
    assert exc.value.kind == "bad_response"
    assert not any(c[0] == "PUT" for c in calls)


def test_linkedin_bad_byte_range_and_missing_etag_fail_cleanly(video):
    with (
        _li_pub(_li_api([], video.stat().st_size, fail_at="init_bad_range")) as pub,
        pytest.raises(PublishError, match="invalid upload byte range") as exc,
    ):
        pub.publish(video, title="Hi", privacy="PUBLIC")
    assert exc.value.kind == "bad_response"

    with (
        _li_pub(_li_api([], video.stat().st_size, fail_at="part_missing_etag")) as pub,
        pytest.raises(PublishError, match="ETag") as exc,
    ):
        pub.publish(video, title="Hi", privacy="PUBLIC")
    assert exc.value.kind == "bad_response"


def test_linkedin_auth_rate_limit_and_5xx_never_echo_token(video):
    with _li_pub(_li_api([], video.stat().st_size, fail_at="init_401")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="PUBLIC")
    assert exc.value.kind == "auth" and not exc.value.retryable and LI_TOKEN not in str(exc.value)

    with _li_pub(_li_api([], video.stat().st_size, fail_at="post_403")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="PUBLIC")
    assert exc.value.kind == "auth" and LI_TOKEN not in str(exc.value)

    with _li_pub(_li_api([], video.stat().st_size, fail_at="init_429")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="PUBLIC")
    assert exc.value.kind == "rate_limited" and exc.value.retryable

    with _li_pub(_li_api([], video.stat().st_size, fail_at="init_500")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="PUBLIC")
    assert exc.value.kind == "network" and exc.value.retryable and not exc.value.outcome_unknown


def test_linkedin_video_processing_failure_and_timeout_stop_before_creating_post(video, monkeypatch):
    calls: list = []
    with (
        _li_pub(_li_api(calls, video.stat().st_size, video_seq=("PROCESSING_FAILED",))) as pub,
        pytest.raises(PublishError) as exc,
    ):
        pub.publish(video, title="Hi", privacy="PUBLIC")
    assert exc.value.kind == "rejected"
    assert not any(c[1].endswith("/rest/posts") for c in calls)

    monkeypatch.setattr(linkedin, "VIDEO_POLL_LIMIT", 3)
    calls2: list = []
    with (
        _li_pub(_li_api(calls2, video.stat().st_size, video_seq=("PROCESSING",))) as pub,
        pytest.raises(PublishError) as exc,
    ):
        pub.publish(video, title="Hi", privacy="PUBLIC")
    assert exc.value.retryable and "nothing was published" in str(exc.value)
    assert not any(c[1].endswith("/rest/posts") for c in calls2)


def test_linkedin_create_post_ambiguous_failures_are_outcome_unknown(video):
    with _li_pub(_li_api([], video.stat().st_size, fail_at="post_500")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="PUBLIC")
    assert exc.value.outcome_unknown is True and exc.value.retryable is True

    with _li_pub(_li_api([], video.stat().st_size, post_headers={})) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="PUBLIC")
    assert exc.value.outcome_unknown is True and exc.value.kind == "bad_response"

    def drop_on_post(request):
        if request.url.path == "/rest/posts":
            raise httpx.ConnectError("reset", request=request)
        return _li_api([], video.stat().st_size, video_seq=("AVAILABLE",), multipart=False)(request)

    with _li_pub(drop_on_post) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Hi", privacy="PUBLIC")
    assert exc.value.outcome_unknown is True


def test_registry_builds_linkedin_adapter():
    assert "linkedin" in publisher.PLATFORMS
    built = publisher.publisher_for(
        "linkedin", LI_TOKEN, author_urn=LI_PERSON_URN, transport=httpx.MockTransport(_li_api([], 10))
    )
    assert isinstance(built, LinkedInPublisher)
    built.close()
