from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from video_studio.creator.postiz import (
    MediaNotReady,
    PostizClient,
    PostizUnavailable,
    PublicationRejected,
    PublicationUncertain,
)

MEDIA = {"id": "media-1", "path": "https://uploads.postiz.com/clip.mp4", "status": "ready"}
TIKTOK_SETTINGS = {
    "privacy_level": "PUBLIC_TO_EVERYONE",
    "duet": False,
    "stitch": False,
    "comment": True,
    "autoAddMusic": "no",
    "brand_content_toggle": False,
    "brand_organic_toggle": False,
    "content_posting_method": "DIRECT_POST",
}
START = datetime(2026, 11, 17, tzinfo=UTC)
END = START + timedelta(days=30)


def client(handler):
    return PostizClient(
        "https://api.postiz.com/public/v1", "test-api-key", httpx.Client(transport=httpx.MockTransport(handler))
    )


def create(publisher, **changes):
    args = {
        "integration_id": "channel-1",
        "provider": "youtube",
        "media": MEDIA,
        "title": "What attention teaches us about AI",
        "content": "An original conversation about AI and attention.",
        "settings": {},
    }
    args.update(changes)
    return publisher.create_post(**args)


def receipt(_request):
    return httpx.Response(200, json=[{"postId": "post-1", "integration": "channel-1"}])


@pytest.mark.parametrize(
    "base",
    [
        "http://example.com",
        "ftp://localhost",
        "https://user:pass@example.com",
        "https://example.com/?key=x",
        "https://example.com/#secret",
        "https://example.com/\n",
    ],
)
def test_refuses_insecure_or_credentialed_base_urls(base):
    with pytest.raises(ValueError):
        PostizClient(base, "test-api-key")


@pytest.mark.parametrize(
    "base",
    ["http://localhost:4200/api/public/v1", "http://127.0.0.1:4200/api/public/v1", "http://[::1]:4200/api/public/v1"],
)
def test_permits_local_development_http(base):
    with httpx.Client(transport=httpx.MockTransport(receipt)) as http:
        with PostizClient(base, "test-api-key", http) as publisher:
            assert publisher.base_url == base


@pytest.mark.parametrize("key", ["", "Bearer token", "secret\nsecond-header", "clé"])
def test_rejects_invalid_api_key(key):
    with pytest.raises(ValueError):
        PostizClient("https://api.postiz.com/public/v1", key)


def test_lists_account_identity_with_raw_key_and_no_credentials_in_output():
    def handler(request):
        assert request.url.path == "/public/v1/integrations"
        assert request.headers["Authorization"] == "test-api-key"
        return httpx.Response(
            200,
            json=[
                {
                    "id": "channel-1",
                    "identifier": "youtube",
                    "disabled": False,
                    "name": "Connor",
                    "profile": "connor",
                    "access_token": "do-not-return",
                }
            ],
        )

    integrations = client(handler).list_integrations()
    assert integrations == [
        {
            "id": "channel-1",
            "provider": "youtube",
            "identifier": "youtube",
            "disabled": False,
            "name": "Connor",
            "profile": "connor",
        }
    ]
    assert "do-not-return" not in str(integrations)


def test_missing_channel_enabled_flag_fails_closed():
    publisher = client(lambda _: httpx.Response(200, json=[{"id": "channel-1", "identifier": "youtube"}]))
    assert publisher.list_integrations()[0]["disabled"]


def test_youtube_upload_receipt_means_submitted_not_published():
    requests = []

    def handler(request):
        requests.append(request)
        body = json.loads(request.content)
        post = body["posts"][0]
        assert body["type"] == "now"
        assert body["shortLink"] is False
        assert body["tags"] == []
        assert post["integration"] == {"id": "channel-1"}
        assert post["value"][0]["image"] == [{"id": MEDIA["id"], "path": MEDIA["path"]}]
        assert post["settings"]["__type"] == "youtube"
        assert post["settings"]["type"] == "public"
        assert post["settings"]["selfDeclaredMadeForKids"] == "no"
        assert request.headers["Authorization"] == "test-api-key"
        return receipt(request)

    result = create(client(handler))
    assert result["state"] == "submitted"
    assert result["post_id"] == "post-1"
    assert result["requested_visibility"] == "public"
    assert "url" not in result
    assert len(requests) == 1


def test_schedule_is_utc_and_future_and_thumbnail_is_media_object():
    future = datetime.now(UTC) + timedelta(days=2)

    def handler(request):
        body = json.loads(request.content)
        assert body["type"] == "schedule"
        assert body["date"].endswith("Z")
        assert datetime.fromisoformat(body["date"]) > datetime.now(UTC)
        assert body["posts"][0]["settings"]["thumbnail"] == {
            "id": "thumb-1",
            "path": "https://uploads.postiz.com/thumbnail.jpg",
        }
        return receipt(request)

    create(
        client(handler),
        mode="schedule",
        publish_at=future,
        thumbnail={"id": "thumb-1", "path": "https://uploads.postiz.com/thumbnail.jpg"},
    )


def test_draft_receipt_is_not_submission():
    assert create(client(receipt), mode="draft")["state"] == "draft"


@pytest.mark.parametrize(
    "changes",
    [
        {"provider": "unsupported"},
        {"title": "x"},
        {"title": "x" * 101},
        {"content": "x" * 5001},
        {"title": "Bad <title>"},
        {"content": "Bad <description>"},
        {"settings": {"__type": "facebook"}},
        {"settings": {"title": "Different title"}},
        {"settings": {"type": "invalid"}},
        {"settings": {"selfDeclaredMadeForKids": False}},
        {"settings": {"tags": ["wrong-format"]}},
        {"mode": "schedule"},
        {"mode": "schedule", "publish_at": START},
        {"mode": "schedule", "publish_at": datetime(2099, 1, 1)},
        {"mode": "now", "publish_at": datetime(2099, 1, 1, tzinfo=UTC)},
        {"mode": "invalid"},
        {"integration_id": "https://evil.example"},
        {"media": {**MEDIA, "status": "processing"}},
        {"media": {"id": "media-1", "path": "https://user:secret@example.com/video.mp4"}},
    ],
)
def test_validation_refuses_before_any_network_call(changes):
    def unexpected(_request):
        pytest.fail("Invalid post must not reach the network")

    with pytest.raises(PublicationRejected):
        create(client(unexpected), **changes)


@pytest.mark.parametrize(
    "provider,expected",
    [
        ("instagram", {"__type": "instagram", "post_type": "post"}),
        ("instagram-standalone", {"__type": "instagram-standalone", "post_type": "post"}),
        ("facebook", {"__type": "facebook", "post_type": "post", "title": "A real conversation"}),
        ("linkedin", {"__type": "linkedin"}),
        ("linkedin-page", {"__type": "linkedin-page"}),
        ("x", {"__type": "x", "who_can_reply_post": "everyone"}),
        ("threads", {"__type": "threads"}),
    ],
)
def test_provider_settings_use_actual_contract(provider, expected):
    def handler(request):
        assert json.loads(request.content)["posts"][0]["settings"] == expected
        return receipt(request)

    create(client(handler), provider=provider, title="A real conversation")


def test_tiktok_requires_explicit_settings_and_counts_utf16():
    with pytest.raises(PublicationRejected, match="explicit"):
        create(client(receipt), provider="tiktok")
    with pytest.raises(PublicationRejected, match="90"):
        create(client(receipt), provider="tiktok", title="😀" * 46, settings=TIKTOK_SETTINGS)
    with pytest.raises(PublicationRejected, match="2200"):
        create(client(receipt), provider="tiktok", content="😀" * 1101, settings=TIKTOK_SETTINGS)


def test_x_validation_does_not_undercount_non_latin_characters_or_short_urls():
    with pytest.raises(PublicationRejected, match="280"):
        create(client(receipt), provider="x", content="漢" * 141)
    with pytest.raises(PublicationRejected, match="280"):
        create(client(receipt), provider="x", content="x" * 262 + " https://x.co")


def test_tiktok_does_not_invent_disclosures_or_privacy():
    def handler(request):
        settings = json.loads(request.content)["posts"][0]["settings"]
        assert settings == {**TIKTOK_SETTINGS, "__type": "tiktok", "title": "A real conversation"}
        assert "video_made_with_ai" not in settings
        return receipt(request)

    result = create(client(handler), provider="tiktok", title="A real conversation", settings=TIKTOK_SETTINGS)
    assert result["posting_method"] == "DIRECT_POST"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 413, 429])
def test_known_refusals_are_sanitized_and_not_retried(status):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, headers={"Retry-After": "120"}, json={"error": "token=private-key-do-not-log"})

    with pytest.raises(PublicationRejected) as error:
        create(client(handler))
    assert error.value.status_code == status
    assert error.value.retry_after == 120
    assert error.value.retryable == (status == 429)
    assert not error.value.outcome_unknown
    assert "private-key" not in str(error.value)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="secret-server-error"),
        httpx.Response(503),
        httpx.Response(408),
        httpx.Response(302, headers={"Location": "https://untrusted.example/steal"}),
        httpx.Response(200, text="invalid JSON secret"),
        httpx.Response(200, json={}),
        httpx.Response(200, json=[{"postId": "post-1", "integration": "other-account"}]),
        httpx.Response(200, json=[{"postId": "", "integration": "channel-1"}]),
    ],
)
def test_uncertain_post_outcomes_never_retry_or_follow_redirect(response):
    calls = []

    def handler(request):
        calls.append(request)
        assert request.url.host == "api.postiz.com"
        return response

    with pytest.raises(PublicationUncertain) as error:
        create(client(handler))
    assert error.value.outcome_unknown
    assert not error.value.retryable
    assert "secret" not in str(error.value)
    assert len(calls) == 1


def test_timeout_after_submission_is_not_retried():
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("secret request details", request=request)

    with pytest.raises(PublicationUncertain) as error:
        create(client(handler))
    assert "secret" not in str(error.value)
    assert len(calls) == 1


def test_upload_uses_local_bytes_without_downloading_the_returned_url(tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"synthetic-test-media")
    calls = []

    def handler(request):
        calls.append(request)
        assert request.url.path == "/public/v1/upload"
        assert request.headers["Authorization"] == "test-api-key"
        assert b"synthetic-test-media" in request.content
        assert b'name="adjust"\r\n\r\nfalse' in request.content
        return httpx.Response(200, json=MEDIA)

    assert client(handler).upload(path) == MEDIA
    assert len(calls) == 1


def test_pending_media_is_not_reported_as_ready(tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"test-media")
    with pytest.raises(MediaNotReady) as error:
        client(lambda _: httpx.Response(200, json={**MEDIA, "status": "processing"})).upload(path)
    assert error.value.media["id"] == MEDIA["id"]


@pytest.mark.parametrize("status", ["ready", "processing"])
def test_media_status_checks_exact_upload_identity_without_reupload(status):
    calls = []

    def handler(request):
        calls.append(request)
        assert request.method == "GET"
        assert request.url.path == "/public/v1/media/media-1/status"
        assert request.headers["Authorization"] == "test-api-key"
        return httpx.Response(200, json={**MEDIA, "status": status})

    assert client(handler).media_status("media-1")["status"] == status
    assert len(calls) == 1


@pytest.mark.parametrize(
    "body",
    [
        {**MEDIA, "id": "other-media"},
        {**MEDIA, "status": "unknown"},
        {**MEDIA, "warning": "private token in upstream error"},
    ],
)
def test_media_status_rejects_mismatched_or_warning_receipts_without_leaking_error(body):
    with pytest.raises(PostizUnavailable) as error:
        client(lambda _: httpx.Response(200, json=body)).media_status("media-1")
    assert "private token" not in str(error.value)


def test_media_status_failed_is_a_known_rejection():
    with pytest.raises(PublicationRejected):
        client(lambda _: httpx.Response(200, json={**MEDIA, "status": "failed"})).media_status("media-1")


def test_upload_error_cannot_be_mistaken_for_a_created_post(tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"test-media")
    with pytest.raises(PostizUnavailable) as error:
        client(lambda _: httpx.Response(503)).upload(path)
    assert not error.value.outcome_unknown


def row(state, provider="youtube", url="https://www.youtube.com/watch?v=test", method=None):
    return {
        "id": "post-1",
        "state": state,
        "releaseURL": url,
        "publishDate": START.isoformat(),
        "integration": {"id": "channel-1", "providerIdentifier": provider},
        "settings": {"content_posting_method": method},
        "error": None,
    }


def with_rows(rows):
    def handler(request):
        assert request.method == "GET"
        assert request.url.params["startDate"] == "2026-11-17T00:00:00.000Z"
        assert request.url.params["endDate"].endswith("Z")
        return httpx.Response(200, json={"posts": rows})

    return client(handler)


@pytest.mark.parametrize(
    "provider_state,expected",
    [
        ("QUEUE", "submitted"),
        ("DRAFT", "draft"),
        ("ERROR", "failed"),
        ("FAILED", "failed"),
        ("PUBLISHED", "published"),
        ("unexpected", "submitted"),
    ],
)
def test_reconcile_distinguishes_acceptance_from_publication(provider_state, expected):
    result = with_rows([row(provider_state)]).reconcile("post-1", START, END)
    assert result["state"] == expected
    assert bool(result["url"]) == (expected == "published")


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "http://youtube.com/watch?v=test",
        "https://youtube.com.evil.example/watch",
        "https://user:secret@youtube.com/watch",
        "javascript:alert(1)",
    ],
)
def test_published_requires_a_valid_platform_url(url):
    result = with_rows([row("PUBLISHED", url=url)]).reconcile("post-1", START, END)
    assert result["state"] == "submitted"
    assert result["url"] is None


def test_tiktok_inbox_upload_is_never_called_published():
    publisher = with_rows([row("PUBLISHED", "tiktok", "https://www.tiktok.com/@connor/video/1", "UPLOAD")])
    result = publisher.reconcile("post-1", START, END)
    assert result["state"] == "needs_action"
    assert result["url"] is None


def test_tiktok_persisted_mode_survives_missing_provider_settings():
    publisher = with_rows([row("PUBLISHED", "tiktok", "https://www.tiktok.com/@connor/video/1")])
    assert publisher.reconcile("post-1", START, END, posting_method="UPLOAD")["state"] == "needs_action"
    assert publisher.reconcile("post-1", START, END)["state"] == "submitted"
    assert publisher.reconcile("post-1", START, END, posting_method="DIRECT_POST")["state"] == "published"


def test_caller_cannot_override_a_tiktok_inbox_receipt_to_published():
    publisher = with_rows([row("PUBLISHED", "tiktok", "https://www.tiktok.com/@connor/video/1", "UPLOAD")])
    assert publisher.reconcile("post-1", START, END, posting_method="DIRECT_POST")["state"] == "needs_action"


def test_missing_receipt_remains_missing_not_failed_or_ready_to_resend():
    result = with_rows([]).reconcile("post-1", START, END)
    assert result["state"] == "missing"
    assert result["reason"] == "not_in_lookup_window"


def test_list_posts_does_not_leak_provider_error_text():
    raw = {**row("ERROR"), "error": "Authorization: credential-never-log", "token": "secret"}
    result = with_rows([raw]).list_posts(START, END)
    assert result[0]["has_error"]
    assert "credential-never-log" not in str(result)
    assert "secret" not in str(result)


def test_success_state_with_error_requires_reconciliation():
    raw = {**row("PUBLISHED"), "error": "Provider reports an inconsistent outcome"}
    result = with_rows([raw]).reconcile("post-1", START, END)
    assert result["state"] == "submitted"
    assert result["url"] is None
    assert result["reason"] == "provider_result_inconsistent"


def test_borrowed_http_client_remains_open():
    http = httpx.Client(transport=httpx.MockTransport(receipt))
    with PostizClient("https://api.postiz.com/public/v1", "test-api-key", http):
        pass
    assert not http.is_closed
    http.close()
