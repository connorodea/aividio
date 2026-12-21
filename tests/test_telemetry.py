import sys

import pytest
from fastapi import HTTPException

from video_studio import telemetry
from video_studio.telemetry import init_telemetry, scrub


def _event():
    return {
        "request": {
            "headers": {
                "Authorization": "Bearer vs_abcdefghijklmnopqrstu",
                "Cookie": "vs_key=x",
                "X-Api-Key": "k",
                "Stripe-Signature": "t=1",
                "User-Agent": "curl",
            },
            "cookies": {"vs_key": "secret"},
            "data": {"topic": "private"},
        },
        "extra": {"nested": ["key vs_0123456789abcdefXYZ here", {"k": "sk_test_abc123"}]},
        "message": "auth Bearer abc.def failed",
    }


def test_scrub_strips_sensitive_request_data_and_redacts_tokens():
    out = scrub(_event(), {})
    assert out["request"]["headers"] == {"User-Agent": "curl"}
    assert "cookies" not in out["request"] and "data" not in out["request"]
    assert out["extra"]["nested"][0] == "key [redacted] here"
    assert out["extra"]["nested"][1]["k"] == "[redacted]"
    assert out["message"] == "auth [redacted] failed"


def _hint(exc):
    return {"exc_info": (type(exc), exc, None)}


def test_scrub_drops_client_errors_and_keeps_server_errors():
    assert scrub(_event(), _hint(HTTPException(404, "nope"))) is None
    assert scrub(_event(), _hint(HTTPException(503, "down"))) is not None
    assert scrub(_event(), _hint(RuntimeError("boom"))) is not None


@pytest.mark.parametrize("event", [{"request": "not a dict"}, {"request": {"headers": ["x"]}}, {}])
def test_scrub_tolerates_odd_events(event):
    scrub(event, None)


def test_scrub_never_raises(monkeypatch):
    monkeypatch.setattr(telemetry, "_redact", lambda _v: 1 / 0)
    assert scrub(_event(), {}) is None


class _Settings:
    sentry_dsn = "https://k@example.invalid/1"
    sentry_environment = "staging"
    sentry_traces_sample_rate = 0.2


def test_init_without_dsn_is_a_no_op():
    class NoDsn:
        sentry_dsn = ""

    assert init_telemetry("api", NoDsn()) is False
    assert init_telemetry("api", None) is False


@pytest.mark.parametrize(("component", "expected"), [("api", "FastApiIntegration"), ("worker", "CeleryIntegration")])
def test_init_passes_privacy_settings(monkeypatch, component, expected):
    import sentry_sdk

    captured = {}
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: captured.update(kw))
    assert init_telemetry(component, _Settings()) is True
    assert captured["dsn"] == _Settings.sentry_dsn
    assert captured["environment"] == "staging" and captured["traces_sample_rate"] == 0.2
    assert captured["send_default_pii"] is False and captured["server_name"] == component
    assert captured["before_send"] is scrub and captured["release"].startswith("video-studio@")
    assert expected in {type(i).__name__ for i in captured["integrations"]}


def test_set_job_context_hashes_tenant(monkeypatch):
    import sentry_sdk

    tags = {}
    monkeypatch.setattr(sentry_sdk, "is_initialized", lambda: True)
    monkeypatch.setattr(sentry_sdk, "set_tag", lambda k, v: tags.update({k: v}))
    telemetry.set_job_context("job-1", "tenant-uuid")
    assert tags["job_id"] == "job-1"
    assert tags["tenant"] != "tenant-uuid" and len(tags["tenant"]) == 12
    assert "sentry_sdk" in sys.modules


def test_scrub_masks_signed_media_tokens():
    event = {
        "request": {"url": "https://studio.example/v1/media/eyJ0IjoxfQ.c2lnbmF0dXJl"},
        "transaction": "GET /v1/media/eyJ0IjoxfQ.c2lnbmF0dXJl",
    }
    out = scrub(event, {})
    assert out["request"]["url"] == "https://studio.example/v1/media/[redacted]"
    assert out["transaction"] == "GET /v1/media/[redacted]"


def test_share_slug_and_tickets_are_scrubbed_from_both_telemetry_and_application_logs():
    from video_studio.observability import _redact_log_value

    slug, ticket = "a" * 32, "abc.signature"
    fields = {"path_params": {"slug": slug, "publishedProjectSlug": slug}, "query": {"ticket": ticket}}
    for cleaned in (_redact_log_value(fields), scrub(fields)):
        assert slug not in str(cleaned) and ticket not in str(cleaned)
    for path in (
        f"/v1/studio/shared/{slug}",
        f"/v1/studio/shared/{slug}/media/{ticket}?captions=true",
        f"/v1/studio/published/{slug}/media/{ticket}",
        f"/v1/descript/published_projects/{slug}",
        f"/published/{slug}/media?ticket={ticket}",
        f"/login?publication={slug}",
    ):
        for value in (path, "https://studio.test" + path):
            logged = _redact_log_value(value)
            tracked = scrub({"request": {"url": value}})["request"]["url"]
            assert all(slug not in s and ticket not in s for s in (logged, tracked))
