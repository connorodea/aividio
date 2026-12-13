"""Instagram Reels adapter (VS-07-010) and the TikTok post id: HTTP is stubbed, nothing goes to Meta or TikTok."""

import json

import httpx
import pytest

from video_studio import instagram, publisher, tiktok
from video_studio.instagram import InstagramPublisher
from video_studio.publisher import PublishError, PublishStatus
from video_studio.tiktok import TikTokPublisher

TOKEN = "IGQVJ-secret-token-value"
ACCOUNT = "17841400000000001"
CONTAINER = "18000000000000001"
MEDIA = "17900000000000002"
PERMALINK = "https://www.instagram.com/reel/C1abcDEF/"


@pytest.fixture
def video(tmp_path):
    p = tmp_path / "final.mp4"
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x01" * 4096)
    return p


def _graph(calls: list, *, fail_at: str | None = None, status_seq=("FINISHED",), publish=None, upload_status=200):
    """A Graph API stand-in: records each request and answers the Reels flow. ``fail_at`` names one step to break."""
    statuses = list(status_seq)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), dict(request.headers)))
        url = str(request.url)
        if request.url.host == "rupload.facebook.com":
            if fail_at == "upload":
                return httpx.Response(upload_status, json={"error": {"message": "bad"}})
            return httpx.Response(200, json={"success": True})
        if request.method == "POST" and url.endswith(f"/{ACCOUNT}/media"):
            if fail_at == "create":
                return httpx.Response(500, json={"error": {"message": "down"}})
            if fail_at == "create_token":
                return httpx.Response(401, json={"error": {"code": 190, "message": f"token {TOKEN} expired"}})
            if fail_at == "create_rate":
                return httpx.Response(400, json={"error": {"code": 4, "message": "throttled"}})
            return httpx.Response(200, json={"id": CONTAINER, "uri": "https://rupload.facebook.com/x"})
        if request.method == "GET" and url.split("?")[0].endswith(f"/{CONTAINER}"):
            return httpx.Response(200, json={"status_code": statuses.pop(0) if len(statuses) > 1 else statuses[0]})
        if request.method == "POST" and url.endswith(f"/{ACCOUNT}/media_publish"):
            if fail_at == "publish_500":
                return httpx.Response(500, json={"error": {"message": "x"}})
            if publish is not None:
                return httpx.Response(200, json=publish)
            return httpx.Response(200, json={"id": MEDIA})
        if request.method == "GET" and url.split("?")[0].endswith(f"/{MEDIA}"):
            return httpx.Response(200, json={"id": MEDIA, "permalink": PERMALINK})
        return httpx.Response(404, json={"error": {"code": 100}})

    return handler


def _publisher(handler, **kw):
    return InstagramPublisher(
        TOKEN, account_id=ACCOUNT, transport=httpx.MockTransport(handler), sleep=lambda s: None, **kw
    )


def test_publish_runs_the_reels_flow_in_order_and_returns_the_media_id(video):
    calls: list = []
    with _publisher(_graph(calls)) as pub:
        assert pub.publish(video, title="Tides in one minute", privacy="public") == MEDIA
    steps = [(method, url.split("/v23.0")[-1].split("?")[0]) for method, url, _ in calls]
    assert steps == [
        ("POST", f"/{ACCOUNT}/media"),
        ("POST", f"/{CONTAINER}"),
        ("GET", f"/{CONTAINER}"),
        ("POST", f"/{ACCOUNT}/media_publish"),
    ]


def test_upload_is_authorised_with_oauth_and_sends_offset_and_size(video):
    calls: list = []
    with _publisher(_graph(calls)) as pub:
        pub.publish(video, title="Tides", privacy="public")
    upload = next(c for c in calls if c[1].startswith("https://rupload.facebook.com/"))
    assert upload[2]["authorization"] == f"OAuth {TOKEN}"
    assert upload[2]["offset"] == "0" and upload[2]["file_size"] == str(video.stat().st_size)
    graph = [c for c in calls if c[1].startswith("https://graph.facebook.com/")]
    assert all(c[2]["authorization"] == f"Bearer {TOKEN}" for c in graph)


def test_container_creation_asks_for_reels_resumable_upload(video):
    seen: list = []

    def handler(request):
        seen.append(request.content.decode())
        return _graph([])(request)

    with _publisher(handler) as pub:
        pub.publish(video, title="Tides", privacy="public")
    assert "media_type=REELS" in seen[0] and "upload_type=resumable" in seen[0]


def test_status_reports_published_with_the_permalink():
    with _publisher(_graph([])) as pub:
        status = pub.status(MEDIA)
    assert status == PublishStatus("published", post_id=MEDIA, post_url=PERMALINK)


def test_status_rejects_a_non_numeric_media_id():
    with _publisher(_graph([])) as pub, pytest.raises(PublishError) as exc:
        pub.status("../etc")
    assert exc.value.kind == "rejected"


def test_privacy_other_than_public_is_refused_before_any_call(video):
    calls: list = []
    with _publisher(_graph(calls)) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Tides", privacy="private")
    assert exc.value.kind == "rejected" and calls == []


def test_empty_caption_and_missing_file_are_refused(video, tmp_path):
    with _publisher(_graph([])) as pub:
        with pytest.raises(PublishError, match="caption is empty"):
            pub.publish(video, title="  ", privacy="public")
        with pytest.raises(PublishError) as exc:
            pub.publish(tmp_path / "missing.mp4", title="Tides", privacy="public")
    assert exc.value.kind == "missing_file"


def test_caption_longer_than_the_limit_is_refused(video):
    with _publisher(_graph([])) as pub, pytest.raises(PublishError, match="longer than 2200"):
        pub.publish(video, title="x" * 2201, privacy="public")


def test_account_id_and_token_are_checked_at_construction():
    with pytest.raises(PublishError, match="numeric business account id"):
        InstagramPublisher(TOKEN, account_id="not-a-number")
    with pytest.raises(PublishError, match="no usable Instagram access token"):
        InstagramPublisher("has space", account_id=ACCOUNT)


def test_invalid_token_is_an_auth_error_that_never_echoes_the_token(video):
    with _publisher(_graph([], fail_at="create_token")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Tides", privacy="public")
    assert exc.value.kind == "auth" and exc.value.retryable is False
    assert TOKEN not in str(exc.value)


def test_throttling_is_retryable_rate_limited(video):
    with _publisher(_graph([], fail_at="create_rate")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Tides", privacy="public")
    assert exc.value.kind == "rate_limited" and exc.value.retryable is True


def test_graph_server_error_before_publish_is_retryable_and_not_unknown(video):
    with _publisher(_graph([], fail_at="create")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Tides", privacy="public")
    assert exc.value.kind == "network" and exc.value.retryable and not exc.value.outcome_unknown


def test_a_refused_upload_is_rejected(video):
    with _publisher(_graph([], fail_at="upload", upload_status=400)) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Tides", privacy="public")
    assert exc.value.kind == "rejected"


def test_container_error_stops_before_publishing(video):
    calls: list = []
    with _publisher(_graph(calls, status_seq=("ERROR",))) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Tides", privacy="public")
    assert exc.value.kind == "rejected"
    assert not any(c[1].endswith("media_publish") for c in calls)


def test_container_that_never_finishes_is_retryable_and_publishes_nothing(video, monkeypatch):
    monkeypatch.setattr(instagram, "CONTAINER_POLL_LIMIT", 3)
    calls: list = []
    with _publisher(_graph(calls, status_seq=("IN_PROGRESS",))) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Tides", privacy="public")
    assert exc.value.retryable and "nothing was published" in str(exc.value)
    assert not any(c[1].endswith("media_publish") for c in calls)


def test_publish_server_error_is_outcome_unknown(video):
    with _publisher(_graph([], fail_at="publish_500")) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Tides", privacy="public")
    assert exc.value.outcome_unknown is True and exc.value.retryable is True


def test_publish_transport_failure_is_outcome_unknown(video):
    def handler(request):
        if request.url.path.endswith("/media_publish"):
            raise httpx.ConnectError("reset", request=request)
        return _graph([])(request)

    with _publisher(handler) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Tides", privacy="public")
    assert exc.value.outcome_unknown is True


def test_publish_answer_without_a_media_id_is_outcome_unknown(video):
    with _publisher(_graph([], publish={"ok": True})) as pub, pytest.raises(PublishError) as exc:
        pub.publish(video, title="Tides", privacy="public")
    assert exc.value.outcome_unknown is True and exc.value.kind == "bad_response"


def test_registry_builds_the_instagram_adapter():
    assert "instagram" in publisher.PLATFORMS
    built = publisher.publisher_for("instagram", TOKEN, account_id=ACCOUNT, transport=httpx.MockTransport(_graph([])))
    assert isinstance(built, InstagramPublisher)
    built.close()


# --- TikTok: the status answer now carries the public post id ----------------------------------------------------


def _tiktok(payload):
    def handler(request):
        return httpx.Response(200, json={"data": payload, "error": {"code": "ok", "message": ""}})

    return TikTokPublisher("tt-token-value", transport=httpx.MockTransport(handler), sleep=lambda s: None)


def test_tiktok_completed_status_reports_the_public_post_id():
    with _tiktok({"status": "PUBLISH_COMPLETE", "publicaly_available_post_id": [7301234567]}) as pub:
        assert pub.status("v_pub_file~1") == PublishStatus("published", post_id="7301234567")


def test_tiktok_completed_status_without_an_id_has_no_post_id():
    with _tiktok({"status": "PUBLISH_COMPLETE"}) as pub:
        assert pub.status("v_pub_file~1") == PublishStatus("published", post_id=None)


def test_tiktok_post_id_that_is_not_digits_is_ignored():
    with _tiktok({"status": "PUBLISH_COMPLETE", "publicaly_available_post_id": ["../x"]}) as pub:
        assert pub.status("v_pub_file~1").post_id is None
    assert tiktok._public_post_id({"publicaly_available_post_id": "123"}) is None


def test_status_payload_is_json_serialisable():
    assert json.dumps(PublishStatus("published", post_id="1", post_url=PERMALINK).__dict__)
