"""Parametrized `--json` stdout purity sweep across EVERY Video Studio CLI command,
plus targeted regressions for `make --voiceover --json`, `caption --json`, `demo --json`,
`keys rotate --json`, `publish --json`, `youtube login --json`, and `record import --json`.

Contract verified for every command:
- When invoked with `--json` (with a mocked HTTP Client / local fixture),
  stdout MUST contain **exactly one** valid JSON document and nothing else
  (no Rich tables, no progress bars, no status lines, no ANSI escape codes).
- Any progress/status text MUST go to stderr.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from video_studio import cli
from video_studio.client import Client, ClientConfig

# Commands that require an interactive terminal, local database, FFmpeg/LLM subprocesses,
# or direct external Fish Audio SDK calls rather than the Video Studio HTTP Client.
# Every other leaf command in `build_parser()` MUST appear in `SWEEP_COMMANDS`.
EXEMPT_NON_HTTP_COMMANDS: frozenset[str] = frozenset(
    {
        # Interactive / TUI / external desktop capture
        "menu",
        # Server-side DB admin commands (require local Postgres, not HTTP Client)
        "create-tenant",
        "create-key",
        "revoke-key",
        "agent-costs",
        "agent-reconcile",
        "pilot-register",
        # Local media/LLM/FFmpeg/SSH commands (no HTTP Client)
        "render",
        "pilot",
        "chart",
        "scenes",
        "scout",
        "repurpose",
        "desktop proxy",
        "anim brief",
        "anim research",
        "anim cast",
        "anim script",
        "anim shotplan",
        "anim voice",
        "anim timing",
        "anim bind",
        "anim validate",
        "production motion-cuts",
        "production import-mpt",
        "production plan",
        "production costs",
        "production capture",
        "production analyze-audio",
        "creative compositions",
        "creative batch",
        "creative render",
        "creative still",
        "audio spectrogram",
        "enhance",
        # Direct Fish Audio external SDK commands (non-HTTP-client; covered in test_cli_backfill_fish_agent.py)
        "fish-agent setup",
        "fish-agent status",
        "fish-agent bind-whatsapp",
        # Local YouTube OAuth / FFmpeg commands (tested explicitly below with dedicated mocks)
        "youtube login",
        "publish",
        "demo",
    }
)


def assert_single_json_doc(stdout: str) -> Any:
    """Assert stdout contains exactly one JSON document and no stray text or ANSI escapes."""
    assert "\x1b[" not in stdout, f"ANSI escape leaked to stdout: {stdout!r}"
    text = stdout.strip()
    assert text, "expected one JSON document on stdout, got empty output"
    decoder = json.JSONDecoder()
    try:
        doc, end = decoder.raw_decode(text)
    except json.JSONDecodeError as exc:
        pytest.fail(f"stdout is not valid JSON ({exc}):\n{stdout!r}")
    trailing = text[end:].strip()
    assert not trailing, f"stdout contained trailing non-JSON or multiple JSON documents: {trailing!r}\nfull={stdout!r}"
    return doc


def _install_http(monkeypatch, handler):
    real_init = Client.__init__
    transport = httpx.MockTransport(handler)

    def _patched_init(self, cfg, http=None, **kwargs):
        if http is None:
            http = httpx.Client(
                base_url=cfg.url,
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                transport=transport,
            )
        real_init(self, cfg, http=http, **kwargs)

    monkeypatch.setattr(Client, "__init__", _patched_init)

    import contextlib

    @contextlib.contextmanager
    def _patched_stream(method: str, url: str, **kwargs):
        with httpx.Client(transport=transport) as c, c.stream(method, url, **kwargs) as resp:
            yield resp

    monkeypatch.setattr(httpx, "stream", _patched_stream)
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **kwargs: httpx.Client(transport=transport).get(url, **kwargs),
    )


def _sweep_http_handler(req: httpx.Request) -> httpx.Response:
    """Universal mock HTTP API handler returning valid payloads for every Video Studio route."""
    path = req.url.path
    method = req.method

    job_obj = {
        "id": "11111111-1111-4111-8111-111111111111",
        "status": "succeeded",
        "progress": 1.0,
        "topic": "Ocean tides",
        "template": "bold",
        "created_at": "2026-12-10T00:00:00Z",
        "purged_at": "2026-12-10T00:05:00Z",
        "result": {"duration_ms": 15000, "captions": 2},
    }
    upload_obj = {
        "id": "22222222-2222-4222-8222-222222222222",
        "kind": "audio",
        "filename": "voice.wav",
        "status": "ready",
        "content_type": "audio/wav",
        "size_bytes": 44,
        "received_bytes": 44,
        "chunk_size": 1048576,
        "duration_ms": 5200,
        "width": 1080,
        "height": 1920,
        "created_at": "2026-12-10T00:00:00Z",
    }
    pub_obj = {
        "id": "33333333-3333-4333-8333-333333333333",
        "state": "awaiting_review",
        "metadata_version": 1,
        "artifact_sha256": "a" * 64,
        "metadata": {"title": "Tides", "privacy": "private"},
        "publish_at_local": None,
        "external_video_id": None,
        "last_error": None,
    }
    exp_obj = {
        "id": "44444444-4444-4444-8444-444444444444",
        "topic": "Tides",
        "variants": [{"key": "A", "template": "bold", "job_id": job_obj["id"], "status": "succeeded"}],
        "results": {"winner": "A", "reason": "better", "variants": {"A": {"impressions": 100, "views": 50}}},
    }
    ch_obj = {
        "id": "55555555-5555-4555-8555-555555555555",
        "slug": "tides",
        "name": "Tides",
        "version": 1,
        "youtube_channel_id": "UC123",
        "credential": {"connected": True},
    }
    draft_obj = {
        "id": "66666666-6666-4666-8666-666666666666",
        "topic": "Tides",
        "title": "Ocean Tides",
        "style": "story",
        "provider": "deterministic",
        "script": "The moon pulls the sea.",
        "job_id": None,
        "created_at": "2026-12-10T00:00:00Z",
        "updated_at": "2026-12-10T00:00:00Z",
    }
    preset_obj = {
        "id": "77777777-7777-4777-8777-777777777777",
        "kind": "preset",
        "name": "Default",
        "config": {"template": "bold"},
        "created_at": "2026-12-10T00:00:00Z",
    }
    batch_obj = {
        "id": "88888888-8888-4888-8888-888888888888",
        "name": "Batch 1",
        "template": "bold",
        "progress": 1.0,
        "status": "completed",
        "counts": {"succeeded": 1, "queued": 0, "running": 0, "failed": 0, "cancelled": 0},
        "jobs": [job_obj],
    }
    studio_proj = {
        "id": "99999999-9999-4999-8999-999999999999",
        "name": "Interview",
        "folder": "/",
        "status": "ready",
        "duration_ms": 10000,
    }
    workflow_obj = {
        "project_id": studio_proj["id"],
        "revision": 1,
        "brief": "Initial brief",
        "stages": [],
    }
    commission_obj = {
        "commission_id": "comm-1",
        "topic_key": "tides",
        "status": "ready_for_review",
        "revision": {"revision": 1, "content_hash": "h" * 64},
    }

    # Signed direct PUT upload URL
    if method == "PUT" and "/signed-put" in path:
        return httpx.Response(204)

    # Health & Account
    if path == "/health":
        return httpx.Response(200, json={"status": "ok"})
    if path == "/ready":
        return httpx.Response(200, json={"status": "ok"})
    if path == "/v1/account/spend":
        return httpx.Response(
            200,
            json={
                "tenant_id": "t1",
                "plan": "pro",
                "month": "2026-12",
                "period_start": "2026-12-01T00:00:00+00:00",
                "period_end": "2027-01-01T00:00:00+00:00",
                "enforcement_mode": "warn",
                "cap": {
                    "monthly_usd": None,
                    "reason": "not configured",
                    "provider_cap_usd": None,
                    "agent_cap_usd": None,
                },
                "totals": {
                    "settled_usd": 0.12,
                    "reserved_usd": 0.0,
                    "uncertain_usd": 0.0,
                    "charged_usd": 0.12,
                    "remaining_usd": None,
                    "utilization_pct": None,
                    "over_cap": False,
                    "blocked": False,
                },
                "sources": {
                    "provider": {
                        "settled_usd": 0.1,
                        "reserved_usd": 0.0,
                        "uncertain_usd": 0.0,
                        "charged_usd": 0.1,
                        "entries": 1,
                        "unresolved": 0,
                    },
                    "agent": {
                        "settled_usd": 0.02,
                        "reserved_usd": 0.0,
                        "uncertain_usd": 0.0,
                        "charged_usd": 0.02,
                        "entries": 1,
                        "unresolved": 0,
                    },
                    "studio": {
                        "settled_usd": 0.0,
                        "reserved_usd": 0.0,
                        "uncertain_usd": 0.0,
                        "charged_usd": 0.0,
                        "entries": 0,
                        "unresolved": 0,
                        "usage": {},
                        "unpriced_kinds": [],
                    },
                },
                "compute_quota": {"max_concurrent_cpu_ops": 2, "active_cpu_ops": 0},
            },
        )
    if path == "/v1/account":
        return httpx.Response(
            200,
            json={
                "tenant_id": "t1",
                "name": "Acme",
                "plan": "pro",
                "limits": {"monthly_render_seconds": 3600, "max_concurrent_jobs": 3},
                "usage": {"render_seconds_used": 60, "jobs_running": 0},
            },
        )

    # Media downloads (signed /v1/media/{token}; tenant library items live under /v1/media/items/)
    if path.startswith("/v1/media/") and not path.startswith("/v1/media/items/"):
        return httpx.Response(200, content=b"fake-media-bytes", headers={"content-type": "application/octet-stream"})

    # Jobs & Batches & Exports & Estimates & Scripts
    if path == "/v1/jobs/estimate":
        return httpx.Response(
            200,
            json={
                "resolved": {"template": "bold", "visuals": "stock"},
                "duration": {"expected_seconds": 20.0, "scenes": 4},
                "quota": {"allowed": True, "plan": "pro", "render_seconds_used": 0, "render_seconds_remaining": 3600},
                "cost": {"estimated_usd": 0.0, "max_usd": 0.0, "reason": None, "breakdown": {}},
            },
        )
    if path == "/v1/jobs":
        return httpx.Response(200, json=[job_obj] if method == "GET" else job_obj)
    if path.startswith("/v1/jobs/"):
        if path.endswith("/events"):
            ev = {
                "event": "job.succeeded",
                "job_id": job_obj["id"],
                "status": "succeeded",
                "stage": "render",
                "progress": 1.0,
            }
            body = f"id: 1-0\nevent: job.succeeded\ndata: {json.dumps(ev)}\n\n".encode()
            return httpx.Response(200, content=body, headers={"Content-Type": "text/event-stream"})
        if path.endswith("/files"):
            return httpx.Response(200, json={"files": {"output.mp4": "https://api.example/v1/media/out"}})
        if path.endswith("/webhook"):
            return httpx.Response(200, json={"url": "https://hook.example", "status": "delivered", "attempts": 1})
        if path.endswith("/scenes"):
            if method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "job_id": job_obj["id"],
                        "duration_ms": 6000,
                        "width": 1080,
                        "height": 1920,
                        "fps": 30,
                        "scenes": [],
                    },
                )
            return httpx.Response(202, json=job_obj)
        if path.endswith("/versions"):
            return httpx.Response(
                200,
                json={
                    "job_id": job_obj["id"],
                    "root_job_id": job_obj["id"],
                    "hash_chain_verified": True,
                    "versions": [],
                },
            )
        if path.endswith(("/cancel", "/purge", "/edits", "/exports", "/translate")):
            return httpx.Response(200, json=job_obj)
        return httpx.Response(200, json=job_obj)
    if path == "/v1/exports/capabilities":
        return httpx.Response(
            200,
            json={
                "plan": "business",
                "max_export_resolution": "2160p",
                "allowed_resolutions": ["1080p", "1440p", "2160p"],
                "allowed_fps": [30, 60],
                "max_video_seconds": 1800,
                "max_upload_seconds": 2400,
                "monthly_render_seconds": 60000,
                "presets": {},
            },
        )
    if path == "/v1/batches":
        return httpx.Response(201, json=batch_obj)
    if path.startswith("/v1/batches/"):
        return httpx.Response(200, json=batch_obj)
    if path == "/v1/scripts":
        return httpx.Response(200, json={"title": "Tides", "provider": "deterministic", "sentences": ["Line 1."]})

    # Uploads
    if path == "/v1/uploads":
        return httpx.Response(200, json=[upload_obj] if method == "GET" else upload_obj)
    if path.startswith("/v1/uploads/"):
        if method == "PATCH":
            return httpx.Response(200, json={**upload_obj, "received_bytes": len(req.content)})
        if method == "DELETE":
            return httpx.Response(200, json={"id": upload_obj["id"], "deleted": True})
        return httpx.Response(200, json=upload_obj)

    # Keys
    if path == "/v1/keys":
        if method == "GET":
            return httpx.Response(
                200,
                json=[{"id": "k1", "created_at": "2026-12-10T00:00:00Z", "revoked_at": None, "current": True}],
            )
        return httpx.Response(201, json={"id": "k2", "api_key": "vs_new_secret_key"})
    if path.startswith("/v1/keys/"):
        return httpx.Response(200, json={"id": "k1", "revoked_at": "2026-12-10T00:01:00Z", "api_key": "vs_rot"})

    # Webhooks
    if path == "/v1/webhooks/secret":
        if method == "GET":
            return httpx.Response(200, json={"configured": True, "created_at": "2026-12-10T00:00:00Z"})
        return httpx.Response(201, json={"secret": "whsec_new", "created_at": "2026-12-10T00:00:00Z"})

    # Experiments, Analytics, Recommendation, Templates, Transitions, Voices, Caption Styles, Visuals
    if path.startswith("/v1/experiments/") and path.endswith("/publications"):
        if method == "POST":
            return httpx.Response(
                201,
                json={
                    "publication_id": "33333333-3333-4333-8333-333333333333",
                    "experiment_id": "44444444-4444-4444-8444-444444444444",
                    "variant_key": "A",
                    "platform": "youtube",
                    "external_post_id": "yt_abc123",
                    "post_url": None,
                    "job_id": job_obj["id"],
                    "title": "Tides A",
                    "state": "published",
                    "last_synced_at": None,
                    "last_sync_error": None,
                },
            )
        return httpx.Response(
            200,
            json={
                "experiment_id": "44444444-4444-4444-8444-444444444444",
                "publications": [],
                "synced_post_totals": {
                    "views": 0,
                    "watch_seconds": 0.0,
                    "avg_watch_s": None,
                    "likes": 0,
                    "comments": 0,
                    "shares": 0,
                    "impressions": None,
                    "ctr": None,
                    "engagement_rate": None,
                    "by_variant": {},
                },
            },
        )
    if path.startswith("/v1/experiments/") and path.endswith("/sync-analytics"):
        return httpx.Response(
            200,
            json={
                "experiment_id": "44444444-4444-4444-8444-444444444444",
                "dry_run": True,
                "start_date": "2026-11-13",
                "end_date": "2026-12-13",
                "targeted_count": 0,
                "synced_count": 0,
                "failed_count": 0,
                "targets": [],
                "outcomes": [],
                "experiment": exp_obj,
            },
        )
    if path == "/v1/experiments" or path.startswith("/v1/experiments/"):
        return httpx.Response(200, json=exp_obj)
    if path == "/v1/analytics/youtube/ingest":
        return httpx.Response(
            200,
            json={
                "dry_run": True,
                "period_start": "2026-11-15",
                "period_end": "2026-12-13",
                "retrieved_at": "2026-12-13T12:00:00+00:00",
                "targeted_count": 0,
                "ingested_count": 0,
                "failed_count": 0,
                "targets": [],
                "outcomes": [],
                "records": [],
                "summary": {
                    "tenant_id": "11111111-1111-4111-8111-111111111111",
                    "shorts": {
                        "video_format": "short",
                        "video_count": 0,
                        "total_views": 0,
                        "total_watch_time_minutes": 0.0,
                        "weighted_avg_view_duration_seconds": 0.0,
                        "total_subscribers_gained": 0,
                        "total_subscribers_lost": 0,
                        "net_subscribers_gained": 0,
                        "videos_with_retention": 0,
                        "total_impressions": None,
                        "weighted_impressions_ctr": None,
                    },
                    "long_form": {
                        "video_format": "long_form",
                        "video_count": 0,
                        "total_views": 0,
                        "total_watch_time_minutes": 0.0,
                        "weighted_avg_view_duration_seconds": 0.0,
                        "total_subscribers_gained": 0,
                        "total_subscribers_lost": 0,
                        "net_subscribers_gained": 0,
                        "videos_with_retention": 0,
                        "total_impressions": None,
                        "weighted_impressions_ctr": None,
                    },
                    "schema_version": "youtube_analytics.v1",
                    "metric_definitions": {},
                },
                "schema_version": "youtube_analytics.v1",
                "metric_definitions": {},
            },
        )
    if path == "/v1/analytics/youtube/definitions":
        return httpx.Response(200, json={"schema_version": "youtube_analytics.v1", "metric_definitions": {}})
    if path == "/v1/analytics/youtube/summary":
        return httpx.Response(
            200,
            json={
                "tenant_id": "11111111-1111-4111-8111-111111111111",
                "shorts": {"video_format": "short", "video_count": 0, "total_views": 0},
                "long_form": {"video_format": "long_form", "video_count": 0, "total_views": 0},
                "schema_version": "youtube_analytics.v1",
                "metric_definitions": {},
            },
        )
    if path.startswith("/v1/analytics/youtube/jobs/"):
        return httpx.Response(
            200,
            json={
                "job_id": "11111111-1111-4111-8111-111111111111",
                "count": 0,
                "records": [],
                "summary": {"shorts": {}, "long_form": {}},
                "schema_version": "youtube_analytics.v1",
                "metric_definitions": {},
            },
        )
    if path.startswith("/v1/analytics/youtube/records/"):
        return httpx.Response(
            200,
            json={
                "record_id": "33333333-3333-4333-8333-333333333333",
                "tenant_id": "11111111-1111-4111-8111-111111111111",
                "external_video_id": "yt_abc123",
                "publication_id": None,
                "job_id": job_obj["id"],
                "channel_profile_id": None,
                "video_format": "long_form",
                "period_start": "2026-11-15",
                "period_end": "2026-12-13",
                "retrieved_at": "2026-12-13T12:00:00+00:00",
                "views": 100,
                "watch_time_minutes": 25.0,
                "avg_view_duration_seconds": 15.0,
                "avg_view_percentage": 50.0,
                "subscribers_gained": 3,
                "subscribers_lost": 0,
                "net_subscribers_gained": 3,
                "likes": 10,
                "comments": 2,
                "shares": 1,
                "impressions": 500,
                "impressions_ctr": 6.0,
                "retention_available": False,
                "retention_curve": None,
                "schema_version": "youtube_analytics.v1",
                "metric_definitions": {},
            },
        )
    if path == "/v1/analytics/youtube":
        return httpx.Response(
            200,
            json={
                "count": 0,
                "records": [],
                "summary": {"shorts": {}, "long_form": {}},
                "schema_version": "youtube_analytics.v1",
                "metric_definitions": {},
            },
        )
    if path == "/v1/analytics/retention/definitions":
        return httpx.Response(
            200,
            json={
                "schema_version": "retention_timeline.v1",
                "format_spec_schema_version": "retention_format_spec.v1",
                "metric_definitions": {},
            },
        )
    if path == "/v1/analytics/retention/format-specs":
        return httpx.Response(
            200,
            json={"count": 0, "format_specs": [], "spec_version": "retention_format_spec.v1"},
        )
    if path.startswith("/v1/analytics/retention/format-specs/"):
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={
                "id": "55555555-5555-4555-8555-555555555555",
                "tenant_id": "99999999-9999-4999-8999-999999999999",
                "format_key": path.rsplit("/", 1)[-1],
                "hook_window_s": 3.0,
                "opening_segment_window_s": 10.0,
                "description": "",
                "spec_metadata": {},
                "spec_version": "retention_format_spec.v1",
                "created_at": "2026-12-13T18:00:00+00:00",
                "updated_at": "2026-12-13T18:00:00+00:00",
            },
        )
    if path == "/v1/analytics/retention/timeline/map":
        return httpx.Response(
            200,
            json={
                "snapshot_id": "44444444-4444-4444-8444-444444444444",
                "tenant_id": "99999999-9999-4999-8999-999999999999",
                "external_video_id": "yt_short_01",
                "publication_id": None,
                "job_id": "11111111-1111-4111-8111-111111111111",
                "youtube_analytics_record_id": None,
                "format_key": "short",
                "format_spec": {"format_key": "short", "hook_window_s": 3.0},
                "video_duration_ms": 30_000,
                "video_duration_s": 30.0,
                "configured_hook_window_s": 3.0,
                "effective_hook_window_s": 3.0,
                "opening_segment_window_s": 10.0,
                "retention_status": "unavailable",
                "retention_available": False,
                "source": "authorized_fixture",
                "retrieved_at": "2026-12-13T18:00:00+00:00",
                "period_start": None,
                "period_end": None,
                "point_count": 0,
                "hook_retention_ratio": None,
                "opening_segment_retention_ratio": None,
                "hook_summary": None,
                "opening_segment_summary": None,
                "timeline_events": [],
                "event_summaries": [],
                "mapped_points": [],
                "schema_version": "retention_timeline.v1",
                "metric_definitions": {},
            },
        )
    if path.startswith("/v1/analytics/retention/timeline/jobs/"):
        return httpx.Response(
            200,
            json={
                "job_id": path.rsplit("/", 1)[-1],
                "count": 0,
                "snapshots": [],
                "schema_version": "retention_timeline.v1",
                "metric_definitions": {},
            },
        )
    if path.startswith("/v1/analytics/retention/timeline/"):
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={
                "snapshot_id": path.rsplit("/", 1)[-1],
                "tenant_id": "99999999-9999-4999-8999-999999999999",
                "external_video_id": "yt_short_01",
                "publication_id": None,
                "job_id": None,
                "youtube_analytics_record_id": None,
                "format_key": "short",
                "format_spec": {"format_key": "short", "hook_window_s": 3.0},
                "video_duration_ms": 30_000,
                "video_duration_s": 30.0,
                "configured_hook_window_s": 3.0,
                "effective_hook_window_s": 3.0,
                "opening_segment_window_s": 10.0,
                "retention_status": "unavailable",
                "retention_available": False,
                "source": "authorized_fixture",
                "retrieved_at": "2026-12-13T18:00:00+00:00",
                "period_start": None,
                "period_end": None,
                "point_count": 0,
                "hook_retention_ratio": None,
                "opening_segment_retention_ratio": None,
                "hook_summary": None,
                "opening_segment_summary": None,
                "timeline_events": [],
                "event_summaries": [],
                "mapped_points": [],
                "schema_version": "retention_timeline.v1",
                "metric_definitions": {},
            },
        )
    if path == "/v1/analytics/retention/timeline":
        return httpx.Response(
            200,
            json={
                "count": 0,
                "snapshots": [],
                "schema_version": "retention_timeline.v1",
                "metric_definitions": {},
            },
        )
    if path == "/v1/analytics/posts/sync":
        return httpx.Response(
            200,
            json={
                "dry_run": True,
                "start_date": "2026-11-13",
                "end_date": "2026-12-13",
                "targeted_count": 0,
                "synced_count": 0,
                "failed_count": 0,
                "targets": [],
                "outcomes": [],
            },
        )
    if path.startswith("/v1/analytics/posts/"):
        return httpx.Response(
            200,
            json={
                "window_days": 30,
                "publication_id": "33333333-3333-4333-8333-333333333333",
                "platform": "youtube",
                "external_post_id": "yt_abc123",
                "post_url": None,
                "job_id": job_obj["id"],
                "experiment_id": None,
                "variant_key": None,
                "title": "Tides A",
                "state": "published",
                "last_synced_at": None,
                "last_sync_error": None,
                "totals": {
                    "views": 100,
                    "watch_seconds": 450.0,
                    "avg_watch_s": 4.5,
                    "likes": 10,
                    "comments": 2,
                    "shares": 1,
                    "impressions": 500,
                    "ctr": 0.2,
                    "engagement_rate": 0.13,
                },
                "daily": [],
            },
        )
    if path == "/v1/analytics/posts":
        return httpx.Response(
            200,
            json={
                "window_days": 30,
                "platform": None,
                "posts": [],
                "totals": {
                    "views": 0,
                    "watch_seconds": 0.0,
                    "avg_watch_s": None,
                    "likes": 0,
                    "comments": 0,
                    "shares": 0,
                    "impressions": None,
                    "ctr": None,
                    "engagement_rate": None,
                },
                "by_platform": {},
                "daily": [],
            },
        )
    if path == "/v1/analytics":
        return httpx.Response(
            200,
            json={
                "window_days": 30,
                "jobs_total": 1,
                "success_rate": 1.0,
                "rendered_seconds": 15,
                "median_turnaround_s": 5,
                "p95_turnaround_s": 8,
                "retries": 0,
                "edits": 0,
                "batch_jobs": 0,
                "daily": [{"date": "2026-12-10", "created": 1}],
                "by_template": {"bold": {"jobs": 1, "succeeded": 1, "rendered_seconds": 15}},
            },
        )
    if path == "/v1/recommendations/template":
        return httpx.Response(
            200,
            json={"template": "bold", "confidence": "high", "reason": "wins", "scores": {}},
        )
    if path == "/v1/templates/from-url":
        style_row = {
            "id": "11111111-1111-4111-8111-111111111111",
            "job_id": "22222222-2222-4222-8222-222222222222",
            "source_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "platform": "youtube",
            "status": "succeeded",
            "completeness": "full",
            "current_stage": "preview",
            "progress": 1.0,
            "stages": {},
            "template_draft": {"id": "from-url-draft", "name": "From URL Draft"},
            "saved_template_id": None,
        }
        return httpx.Response(200 if method == "GET" else 202, json=[style_row] if method == "GET" else style_row)
    if path.startswith("/v1/templates/from-url/"):
        if path.endswith("/preview.png"):
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n", headers={"content-type": "image/png"})
        if path.endswith("/sample.mp4"):
            return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42", headers={"content-type": "video/mp4"})
        if path.endswith("/events"):
            return httpx.Response(
                200,
                json={"id": "11111111-1111-4111-8111-111111111111", "status": "succeeded", "events": []},
            )
        if path.endswith("/report"):
            return httpx.Response(
                200,
                json={
                    "id": "11111111-1111-4111-8111-111111111111",
                    "completeness": "full",
                    "report_markdown": "# Style Report\n",
                    "field_citations": [],
                },
            )
        if path.endswith("/save"):
            return httpx.Response(
                201,
                json={
                    "style_job_id": "11111111-1111-4111-8111-111111111111",
                    "saved_template_id": "my-look",
                    "template": {"id": "my-look"},
                },
            )
        return httpx.Response(
            202 if path.endswith("/rerun") else 200,
            json={
                "id": "11111111-1111-4111-8111-111111111111",
                "job_id": "22222222-2222-4222-8222-222222222222",
                "status": "succeeded",
                "completeness": "full",
                "template_draft": {"id": "from-url-draft", "name": "From URL Draft"},
            },
        )
    if path == "/v1/templates":
        tpl = {
            "id": "bold",
            "origin": "builtin",
            "name": "Bold",
            "description": "Bold look",
            "caption_style": {"font_size": 68, "text_color": "#FFFFFF"},
            "voice": None,
            "preview_url": "/v1/templates/bold/preview.png",
            "preview_sha256": "0" * 64,
            "preview_dimensions": [540, 960],
        }
        return httpx.Response(200 if method == "GET" else 201, json=[tpl] if method == "GET" else tpl)
    if path.startswith("/v1/templates/"):
        if path.endswith("/preview.png"):
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n", headers={"content-type": "image/png"})
        tpl = {
            "id": "solaris",
            "origin": "tenant",
            "name": "Solaris",
            "description": "Custom look",
            "caption_style": {"font_size": 76, "text_color": "#FFD166"},
            "voice": "af_heart",
            "transition": "wipeleft",
            "preview_url": "/v1/templates/solaris/preview.png",
            "preview_sha256": "1" * 64,
            "preview_dimensions": [540, 960],
        }
        return httpx.Response(200, json=tpl)
    if path == "/v1/transitions":
        return httpx.Response(200, json=[{"id": "fade", "kind": "xfade", "name": "Fade"}])
    if path == "/v1/voices":
        return httpx.Response(
            200, json=[{"id": "af_heart", "name": "Heart", "language_name": "English", "gender": "F"}]
        )
    if path.startswith("/v1/voices/"):
        return httpx.Response(200, content=b"RIFF....WAVE")
    if path == "/v1/caption-styles":
        return httpx.Response(
            200,
            json=[
                {
                    "id": "pop",
                    "name": "Pop",
                    "animation": "pop",
                    "position": "bottom",
                    "box": False,
                    "emoji": True,
                    "description": "Pop captions",
                }
            ],
        )
    if path.startswith("/v1/caption-styles/"):
        return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n")
    if path == "/v1/visuals":
        return httpx.Response(
            200,
            json={
                "default": "stock",
                "options": [{"id": "stock", "name": "Stock", "available": True, "cost_note": "Free"}],
            },
        )

    # Fonts
    if path == "/v1/caption-fonts":
        font = {
            "id": "f1",
            "name": "Inter",
            "family": "Inter",
            "filename": "inter.ttf",
            "format": "ttf",
            "size_bytes": 100,
            "sha256": "0" * 64,
            "license_attestation": "OFL",
            "created_at": "2026-12-10T00:00:00Z",
        }
        return httpx.Response(200, json=[font] if method == "GET" else font)
    if path.startswith("/v1/caption-fonts/"):
        return httpx.Response(
            200,
            json={
                "id": "f1",
                "name": "Inter",
                "family": "Inter",
                "filename": "inter.ttf",
                "format": "ttf",
                "size_bytes": 100,
                "sha256": "0" * 64,
                "license_attestation": "OFL",
                "created_at": "2026-12-10T00:00:00Z",
            },
        )

    # Channels & Publications
    if path.startswith("/v1/channels/") and "/platforms" in path:
        acct = {
            "channel_id": ch_obj["id"], "platform": "tiktok", "account_name": "creator", "account_id": None,
            "connected": True, "created_at": "2026-11-06T10:00:00", "updated_at": "2026-11-06T10:00:00",
        }  # fmt: skip
        if method == "DELETE":
            return httpx.Response(200, json={"channel_id": ch_obj["id"], "platform": "tiktok", "disconnected": True})
        if path.endswith("/platforms"):
            return httpx.Response(200, json=[acct])
        return httpx.Response(200, json=acct)
    if path == "/v1/channels":
        return httpx.Response(200, json=[ch_obj] if method == "GET" else ch_obj)
    if path.startswith("/v1/channels/"):
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=ch_obj)
    if path == "/v1/publications":
        return httpx.Response(200, json=[pub_obj] if method == "GET" else pub_obj)
    if path.startswith("/v1/publications/"):
        if path.endswith("/cancel"):
            return httpx.Response(200, json={"publication": {**pub_obj, "state": "canceled"}, "note": "canceled"})
        return httpx.Response(200, json=pub_obj)

    # Assets & Drafts & Presets & Voicebox & Billing
    if path == "/v1/assets":
        asset = {"name": "clip.mp4", "size_bytes": 123, "tags": ["ocean"], "license": "CC0", "author": "Me"}
        return httpx.Response(200, json=[asset] if method == "GET" else asset)
    if path.startswith("/v1/assets/"):
        return httpx.Response(200, json={"deleted": "clip.mp4"})
    if path == "/v1/drafts":
        return httpx.Response(200, json=[draft_obj] if method == "GET" else draft_obj)
    if path.startswith("/v1/drafts/"):
        if path.endswith("/render"):
            return httpx.Response(202, json=job_obj)
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=draft_obj)
    dialogue_obj = {
        "id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
        "mode": "dialogue",
        "topic": "Ocean tides",
        "title": "Ocean tides",
        "speakers": [
            {"id": "host", "name": "Host", "voice": "en-us+f3", "speed": 1.0, "role": "host", "accent_color": None},
            {"id": "guest", "name": "Guest", "voice": "en-gb+m3", "speed": 1.0, "role": "guest", "accent_color": None},
        ],
        "turns": [
            {
                "speaker": "host",
                "text": "Welcome to the podcast.",
                "visual_note": None,
                "pause_ms": 0,
                "source_ids": [],
            },
            {"speaker": "guest", "text": "Glad to be here.", "visual_note": None, "pause_ms": 0, "source_ids": []},
        ],
        "sources": [],
        "description": "Ocean tides\n",
        "provider": "dialogue_deterministic",
        "job_id": None,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    if path == "/v1/dialogues/voices":
        return httpx.Response(
            200,
            json={
                "tts_provider": "espeak",
                "default_dialogue_speakers": dialogue_obj["speakers"],
                "default_news_speakers": dialogue_obj["speakers"],
                "voices": [
                    {
                        "id": "en-us+f3",
                        "name": "US Female",
                        "language": "en-us",
                        "language_name": "American English",
                        "gender": "female",
                    },
                    {
                        "id": "en-gb+m3",
                        "name": "UK Male",
                        "language": "en-gb",
                        "language_name": "British English",
                        "gender": "male",
                    },
                ],
                "consent_required_prefixes": ["voicebox:"],
            },
        )
    if path == "/v1/dialogues":
        return httpx.Response(
            201 if method == "POST" else 200, json=dialogue_obj if method == "POST" else [dialogue_obj]
        )
    if path.startswith("/v1/dialogues/"):
        if path.endswith("/render"):
            return httpx.Response(202, json=job_obj)
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=dialogue_obj)
    if path == "/v1/presets":
        return httpx.Response(200, json=[preset_obj] if method == "GET" else preset_obj)
    if path.startswith("/v1/presets/"):
        return httpx.Response(200, json=preset_obj)
    if path.startswith("/v1/jobs/") and path.endswith("/preset"):
        return httpx.Response(201, json=preset_obj)
    if path == "/v1/voicebox":
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"configured": True, "base_url": "https://vb.example", "token_set": True})
    if path == "/v1/voicebox/test":
        return httpx.Response(200, json={"ok": True, "host": "vb.example", "profiles": 2})
    if path in ("/v1/billing/checkout", "/v1/billing/portal"):
        return httpx.Response(200, json={"url": "https://billing.example/session"})

    # Agent API
    if path == "/v1/agent/status":
        return httpx.Response(200, json={"available": True, "reason": None, "model": "haiku", "tenant_month_usd": 0.0})
    if path == "/v1/agent/tools":
        return httpx.Response(200, json=[{"name": "list_jobs", "description": "List jobs"}])
    if path == "/v1/agent/costs":
        return httpx.Response(200, json={"month": "2026-12", "model": "haiku", "claude": {}, "provider": {}})
    if path == "/v1/agent/conversations":
        if method == "GET":
            return httpx.Response(200, json=[{"id": "c1", "title": "Hi", "created_at": "2026-12-10T00:00:00Z"}])
        return httpx.Response(201, json={"id": "c1", "title": "Hi"})
    if path.startswith("/v1/agent/conversations/"):
        if path.endswith("/messages"):
            return httpx.Response(202, json={"run": {"id": "r1", "status": "succeeded"}, "reply": "Done!"})
        if path.endswith("/events"):
            return httpx.Response(
                200,
                json=[
                    {
                        "seq": 1,
                        "run_id": "r1",
                        "kind": "run_finished",
                        "data": {"status": "succeeded", "stop_reason": "end_turn", "reply": "Done!"},
                    }
                ],
            )
        if path.endswith("/runs"):
            return httpx.Response(200, json=[{"id": "r1", "status": "succeeded"}])
        if path.endswith(("/actions", "/trace", "/outcomes")):
            return httpx.Response(200, json=[])
        if path.endswith("/grants"):
            return httpx.Response(200, json={"tools": ["list_jobs"]})
        if path.endswith("/tool-modes"):
            return httpx.Response(200, json={"modes": {"create_job": "ask"}})
        if path.endswith("/answer"):
            return httpx.Response(200, json={"run": {"id": "r1", "status": "succeeded"}, "reply": "Approved"})
        return httpx.Response(200, json={"id": "c1", "status": "succeeded", "messages": [], "grants": []})
    if path == "/v1/agent/memory":
        return httpx.Response(
            200, json=[{"id": "n1", "text": "note"}] if method == "GET" else {"id": "n1", "text": "note"}
        )
    if path.startswith("/v1/agent/memory/"):
        return httpx.Response(200, json={"id": "n1", "deleted": True})
    if path == "/v1/agent/schedules":
        sched = {"id": "s1", "name": "Daily", "status": "active", "mode": "cron"}
        return httpx.Response(200, json=[sched] if method == "GET" else sched)
    if path.startswith("/v1/agent/schedules/"):
        if path.endswith("/occurrences"):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"id": "s1", "name": "Daily", "status": "paused"})
    if path == "/v1/agent/alerts":
        return httpx.Response(200, json=[{"id": "a1", "reason": "ok"}])
    if path.startswith("/v1/agent/alerts/"):
        return httpx.Response(200, json={"id": "a1", "read_at": "2026-12-10T00:00:00Z"})

    # Commissioning
    if path == "/v1/commissioning/runs":
        return httpx.Response(201, json={"run_id": "run-1", "commissions": [commission_obj]})
    if path == "/v1/commissioning/commissions":
        return httpx.Response(200, json=[commission_obj])
    if path.startswith("/v1/commissioning/"):
        return httpx.Response(200, json=commission_obj)

    # Catalog, Research, Clips suggest, GraphQL, Fish Agent API
    if path == "/v1/catalog/models":
        return httpx.Response(
            200, json=[{"id": "m1", "name": "M1", "vendor": "V", "kind": "ai", "wired": True, "strengths": "fast"}]
        )
    if path == "/v1/catalog/types":
        return httpx.Response(
            200,
            json=[{"id": "t1", "name": "T1", "default_template": "bold", "templates": ["bold"], "description": "desc"}],
        )
    if path.startswith("/v1/catalog/types/"):
        if path.endswith("/make-like"):
            return httpx.Response(200, json={"type": "t1", "template": "bold", "prompt": "Make a video"})
        return httpx.Response(
            200,
            json={
                "id": "t1",
                "name": "T1",
                "description": "desc",
                "default_template": "bold",
                "templates": [{"id": "bold", "name": "Bold"}],
                "references": [],
                "more_like_this": [],
            },
        )
    if path == "/v1/research":
        return httpx.Response(200, json={"topic": "tides", "mode_used": "general", "title": "Tides", "summary": "ok"})
    if path == "/v1/clips/suggest":
        return httpx.Response(200, json={"clips": [{"start_ms": 0, "end_ms": 25000, "score": 0.9, "title": "Hook"}]})
    if path == "/v1/clips":
        sample_clip = {
            "job_id": "11111111-1111-4111-8111-111111111111",
            "batch_id": "22222222-2222-4222-8222-222222222222",
            "upload_id": "33333333-3333-4333-8333-333333333333",
            "clip_index": 1,
            "status": "queued",
            "progress": 0.0,
            "stage": None,
            "error": None,
            "start_ms": 0,
            "end_ms": 21000,
            "duration_ms": 21000,
            "render_seconds": 21,
            "score": 12.5,
            "reasons": ["hook:question"],
            "title": "Why do 90% of creators fail?",
            "virality": {
                "total": 90,
                "shareability": 85,
                "hook_strength": 95,
                "story_quality": 90,
                "emotional_impact": 80,
            },
            "hook_preview": "Why do 90% of creators fail?",
            "transcript_text": "Why do 90% of creators fail?",
            "caption_style": None,
            "created_at": "2026-12-13T00:00:00Z",
            "finished_at": None,
            "result": None,
        }
        if method == "POST":
            return httpx.Response(
                202,
                json={
                    "batch_id": "22222222-2222-4222-8222-222222222222",
                    "upload_id": "33333333-3333-4333-8333-333333333333",
                    "name": "Magic Clips: talk.mp4",
                    "source_duration_ms": 75000,
                    "planned_render_seconds": 21,
                    "clip_count": 1,
                    "counts": {"queued": 1, "running": 0, "succeeded": 0, "failed": 0, "cancelled": 0},
                    "progress": 0.0,
                    "created_at": "2026-12-13T00:00:00Z",
                    "clips": [sample_clip],
                },
            )
        return httpx.Response(200, json={"clips": [sample_clip], "total": 1})
    if path.startswith("/v1/clips/"):
        return httpx.Response(
            200,
            json={
                "batch_id": "22222222-2222-4222-8222-222222222222",
                "upload_id": "33333333-3333-4333-8333-333333333333",
                "name": "Magic Clips: talk.mp4",
                "source_duration_ms": 75000,
                "planned_render_seconds": 21,
                "clip_count": 1,
                "counts": {"queued": 1, "running": 0, "succeeded": 0, "failed": 0, "cancelled": 0},
                "progress": 0.0,
                "created_at": "2026-12-13T00:00:00Z",
                "clips": [],
            },
        )
    if path == "/v1/graphql":
        return httpx.Response(200, json={"data": {"health": "ok"}})
    if path == "/v1/fish-agent/status":
        return httpx.Response(200, json={"configured": True, "agent_id": "fa1", "actions": []})
    if path in ("/v1/fish-agent/session", "/fish-agent/preview/session"):
        return httpx.Response(200, json={"session_id": "sess_1", "token": "eyJhbGciOiJIUzI1NiJ9.secret.1234"})
    if path == "/v1/fish-agent/action":
        return httpx.Response(200, json={"ok": True, "action": "list_jobs", "result": {"jobs": []}})
    if path == "/v1/fish-agent/webhooks/inbound":
        return httpx.Response(200, json={"dynamic_variables": {"channel": "whatsapp"}})
    if path == "/v1/fish-agent/webhooks/events":
        return httpx.Response(200, json={"received": True})
    if path == "/fish-agent/preview":
        return httpx.Response(200, text="<html>preview</html>", headers={"content-type": "text/html"})
    if path == "/fish-agent/preview/feed":
        return httpx.Response(200, json={"mode": "override", "jobs": [], "drafts": []})

    # Creative remote
    if path.startswith("/v1/creative/"):
        if path == "/v1/creative/renders/benchmark":
            return httpx.Response(
                200,
                json={
                    "width": 1080,
                    "height": 1920,
                    "fps": 30,
                    "frames": 300,
                    "duration_s": 10.0,
                    "chunk_frames": 90,
                    "chunk_count": 4,
                    "concurrency": 4,
                    "serial_elapsed_s": 4.0,
                    "parallel_elapsed_s": 1.5,
                    "concat_elapsed_s": 0.02,
                    "speedup": 2.667,
                    "frame_count_match": True,
                    "frame_hashes_identical": True,
                    "seam_frames": [90, 180, 270],
                    "seam_hashes_identical": True,
                },
            )
        if path == "/v1/creative/elements":
            return httpx.Response(200, json={"items": [], "total": 0})
        if path == "/v1/creative/batches":
            return httpx.Response(200, json={"items": [], "next_before": None})
        return httpx.Response(200, json={"id": "cr-1", "status": "queued", "items": []})

    # Studio
    if path == "/v1/studio/capabilities":
        return httpx.Response(200, json={"transcription": {"available": True}})
    if path == "/v1/studio/usage":
        return httpx.Response(200, json={"days": 30, "since": "2026-11-10", "totals": {}})
    if path == "/v1/studio/audio-effects":
        return httpx.Response(200, json={"music": [], "sfx": []})
    if path == "/v1/studio/folders":
        return httpx.Response(200, json=[{"folder": "/", "projects": 1}])
    if path.startswith("/v1/studio/project-folders/"):
        return httpx.Response(200, json={"id": "f1", "path": "/", "folders": [], "projects": []})
    if path == "/v1/studio/media" or path == "/v1/studio/projects":
        return httpx.Response(200, json=[studio_proj] if method == "GET" else studio_proj)
    if path in ("/v1/studio/media/import", "/v1/studio/animations"):
        return httpx.Response(202, json=job_obj)
    if path.startswith("/v1/studio/projects/"):
        if path.endswith("/transcript"):
            return httpx.Response(200, json={"words": []})
        if path.endswith("/timeline"):
            return httpx.Response(200, text='{"OTIO_SCHEMA": "Timeline.1"}')
        if path.endswith("/edits"):
            return httpx.Response(
                200,
                json=[{"id": "e1", "seq": 1, "undone": True, "ops": [{"op": "remove_fillers"}]}]
                if method == "GET"
                else {"edit": {"id": "e1"}, "diff": {}},
            )
        if path.endswith(("/edits/undo", "/edits/redo")):
            return httpx.Response(200, json={"edit": {"id": "e1"}})
        if path.endswith("/markers"):
            return httpx.Response(200, json={"revision": 1, "markers": []})
        if path.endswith("/editing-workflow"):
            return httpx.Response(200, json=workflow_obj)
        if "/editing-workflow/previews/" in path:
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n")
        if "/editing-workflow/stages" in path and path.endswith("/approve"):
            return httpx.Response(200, json=workflow_obj)
        if path.endswith("/editing-workflow/stages"):
            return httpx.Response(202, json=job_obj)
        if path.endswith("/instructions"):
            return httpx.Response(200, json={"status": "ok", "reply": "Done", "edits": [], "jobs": []})
        if path.endswith("/private-publications"):
            return httpx.Response(200, json={"status": "private"})
        if path.endswith(("/transcribe", "/render", "/clips", "/cleanup", "/revoice", "/compositions")):
            return httpx.Response(202, json=job_obj)
        if "/sources/" in path:
            return httpx.Response(200, json={"asset_id": "a1", "name": "clip.mp4", "type": "video", "duration": 10.0})
        return httpx.Response(200, json=studio_proj)

    # Descript adapter
    if path == "/v1/descript/status":
        return httpx.Response(200, json={"drive_id": "d1", "drive_name": "Acme", "api_version": "1"})
    if path == "/v1/descript/projects":
        return httpx.Response(200, json={"projects": [], "next_cursor": None})
    if path.startswith("/v1/descript/projects/"):
        return httpx.Response(200, json={"id": "p1", "name": "Demo", "compositions": []})
    if path == "/v1/descript/search":
        return httpx.Response(200, json={"results": []})
    if path == "/v1/descript/jobs":
        return httpx.Response(200, json={"jobs": [], "next_cursor": None})
    if path.startswith("/v1/descript/jobs/import/") or path in (
        "/v1/descript/jobs/agent",
        "/v1/descript/jobs/publish",
    ):
        return httpx.Response(201, json={"job_id": "dj1", "project_id": "p1", "job_state": "queued"})
    if path.startswith("/v1/descript/jobs/"):
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"job_id": "dj1", "job_state": "completed", "result": {"status": "ok"}})
    if path == "/v1/descript/agent/models":
        return httpx.Response(200, json={"models": []})
    if path == "/v1/descript/export/transcript":
        return httpx.Response(
            200, content=b"Hello world", headers={"content-type": "text/plain", "x-composition-id": "c1"}
        )
    if path.startswith("/v1/descript/published_projects/"):
        return httpx.Response(200, json={"slug": "s1", "title": "Demo", "access_level": "unlisted"})
    if path.startswith("/v1/descript/edit_in_descript/") or path.startswith("/v1/studio/partner-handoffs/"):
        return httpx.Response(200, json={"nonce": "n1", "url": "https://studio.example/handoff/n1"})
    if (
        "/drive/" in path
        or "/drive-media/" in path
        or "/shared/" in path
        or "/publications/" in path
        or "/playback" in path
    ):
        if path.endswith(("/download", "/media", "/playback")) or "media?" in str(req.url):
            return httpx.Response(200, content=b"media-bytes", headers={"content-type": "video/mp4"})
        return httpx.Response(200, json={"id": "x1", "items": [], "assets": []})

    # Dead-letter queue (dlq)
    if path == "/v1/jobs/dead-letter":
        return httpx.Response(200, json=[{**job_obj, "quarantined": True, "quarantine": {"reason": "worker_lost"}}])
    if path.startswith("/v1/jobs/dead-letter/"):
        return httpx.Response(200, json={**job_obj, "quarantined": True, "quarantine": {"reason": "worker_lost"}})
    if path.endswith("/requeue"):
        return httpx.Response(200, json={**job_obj, "status": "queued", "quarantined": False})

    # Style bibles
    if path == "/v1/style-bibles":
        row = {"id": "sb1", "name": "Night Desk", "version": 1, "style_id": "pixel_art", "active": True, "config": {}}
        return httpx.Response(200, json=[row] if method == "GET" else row)
    if path.startswith("/v1/style-bibles/"):
        row = {"id": "sb1", "name": "Night Desk", "version": 1, "style_id": "pixel_art", "active": True, "config": {}}
        return httpx.Response(200, json=row)

    # Films & shot gates
    if path == "/v1/films/styles":
        return httpx.Response(
            200,
            json=[{"id": "pixel_art", "name": "Pixel Art", "renderer": "graphics.render", "description": "Retro"}],
        )
    if path in ("/v1/films/style-test", "/v1/films/ideas", "/v1/films/shots/preview"):
        return httpx.Response(202, json=job_obj)
    if path.startswith("/v1/films/shots/"):
        if path.endswith("/render"):
            return httpx.Response(202, json=job_obj)
        return httpx.Response(200, json={"id": "gate1", "shot_id": "s1", "status": "approved"})
    if path == "/v1/films":
        return httpx.Response(200, json=[{"id": "f1", "title": "Streak", "status": "approved", "style_id": "ink_wash"}])
    if path == "/v1/films/plan":
        return httpx.Response(202, json={"film": {"id": "f1", "status": "awaiting_approval"}, "job": job_obj})
    if path.startswith("/v1/films/"):
        if path.endswith(("/revise", "/render", "/fix", "/export", "/thumbnails", "/titles")):
            return httpx.Response(202, json={"film": {"id": "f1", "status": "approved"}, "job": job_obj})
        return httpx.Response(200, json={"id": "f1", "title": "Streak", "status": "approved", "style_id": "ink_wash"})

    # Media tools
    if path == "/v1/tools":
        return httpx.Response(
            200,
            json=[
                {
                    "name": "video-trim",
                    "category": "video",
                    "summary": "Trim a clip",
                    "inputs": {"video": "mp4"},
                    "params_schema": {},
                    "available": True,
                }
            ],
        )
    if path.startswith("/v1/tools/") and path.endswith("/runs"):
        return httpx.Response(202, json=job_obj)
    if path.startswith("/v1/tools/"):
        return httpx.Response(
            200,
            json={
                "name": "video-trim",
                "category": "video",
                "summary": "Trim a clip",
                "inputs": {"video": "mp4"},
                "params_schema": {},
                "available": True,
            },
        )

    # 3D modeling (Sculta)
    if path == "/v1/model3d/status":
        return httpx.Response(
            200,
            json={"sculta": {"available": True, "detail": "ok"}, "shot_renderer": {"available": True, "detail": "ok"}},
        )
    if path == "/v1/model3d/eval":
        return httpx.Response(
            200,
            json={
                "ok": True,
                "runner": "sculta",
                "artifacts": {},
                "sizes": {},
                "sha256": {},
                "inspect": {},
                "lint": {},
            },
        )
    if path == "/v1/model3d/shot":
        import base64

        return httpx.Response(
            200,
            json={
                "ok": True,
                "mp4_b64": base64.b64encode(b"\x00\x00\x00\x18ftypmp42").decode("ascii"),
                "move": "turntable",
                "lighting": "studio",
                "width": 1080,
                "height": 1080,
                "fps": 30,
                "frames": 180,
                "duration_s": 6.0,
                "size_bytes": 12,
                "sha256": "abc",
            },
        )

    # Illustrated explainer (VS-15-002)
    if path == "/v1/illustrated/styles":
        return httpx.Response(
            200,
            json={
                "template_id": "illustrated-explainer",
                "canvas": [1920, 1080],
                "styles": [{"id": "editorial-ink", "name": "Editorial Ink", "camera_pattern": ["push_in"]}],
            },
        )
    if path.startswith("/v1/illustrated/styles/"):
        return httpx.Response(200, json={"id": "editorial-ink", "name": "Editorial Ink"})
    if path == "/v1/illustrated/plan":
        return httpx.Response(
            201,
            json={"episode_id": "ep_1", "plan": {"title": "Demo"}, "plan_check": {"passed": True}},
        )
    if path == "/v1/illustrated/validate":
        return httpx.Response(200, json={"passed": True, "errors": [], "warnings": []})
    if path == "/v1/illustrated/character-check":
        return httpx.Response(200, json={"passed": True, "vision_check": {"passed": True}})
    if path == "/v1/illustrated/contact-sheet":
        return httpx.Response(201, json={"episode_id": "ep_1", "contact_sheet": {"shot_count": 2}})
    if path == "/v1/illustrated/render":
        return httpx.Response(201, json={"episode_id": "ep_1", "receipt": {"output_mp4": "out/output.mp4"}})
    if path == "/v1/illustrated/episodes":
        return httpx.Response(
            200,
            json=[
                {
                    "episode_id": "ep_1",
                    "title": "Demo",
                    "style_profile_id": "editorial-ink",
                    "beat_count": 2,
                    "status": "rendered",
                }
            ],
        )
    if path.startswith("/v1/illustrated/episodes/"):
        return httpx.Response(200, json={"episode_id": "ep_1", "metadata": {"chapters": []}})

    # Motion-graphics scenes (VS-10-009)
    if path == "/v1/motion-graphics/templates":
        return httpx.Response(
            200,
            json={
                "count": 1,
                "templates": [{"id": "kinetic_text", "category": "typography", "variants": [], "summary": "Text"}],
            },
        )
    if path.startswith("/v1/motion-graphics/templates/"):
        return httpx.Response(200, json={"id": "kinetic_text", "category": "typography"})
    if path == "/v1/motion-graphics/validate":
        return httpx.Response(200, json={"valid": True, "template": "kinetic_text", "errors": []})
    if path == "/v1/motion-graphics/scenes" and method == "POST":
        return httpx.Response(
            201,
            json={
                "id": "11111111-1111-4111-8111-111111111111",
                "name": "Intro",
                "template": "kinetic_text",
                "version": 1,
            },
        )
    if path == "/v1/motion-graphics/scenes" and method == "GET":
        return httpx.Response(
            200,
            json=[
                {
                    "id": "11111111-1111-4111-8111-111111111111",
                    "name": "Intro",
                    "template": "kinetic_text",
                    "version": 1,
                    "updated_at": "2026-12-13T00:00:00Z",
                }
            ],
        )
    if path.startswith("/v1/motion-graphics/scenes/") and "/artifacts/" in path:
        return httpx.Response(200, content=b"mock-artifact")
    if path.startswith("/v1/motion-graphics/scenes/") and path.endswith("/preview"):
        return httpx.Response(
            200,
            json={
                "scene_id": "11111111-1111-4111-8111-111111111111",
                "width": 1080,
                "height": 1920,
                "t_s": 0.5,
                "filename": "preview.png",
            },
        )
    if path.startswith("/v1/motion-graphics/scenes/") and path.endswith("/render"):
        return httpx.Response(
            200,
            json={
                "scene_id": "11111111-1111-4111-8111-111111111111",
                "version": 1,
                "filename": "output.mp4",
                "receipt": {"width": 1080, "height": 1920, "duration_ms": 2000, "renderer_used": "pillow"},
            },
        )
    if path.startswith("/v1/motion-graphics/scenes/"):
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={
                "id": "11111111-1111-4111-8111-111111111111",
                "name": "Intro",
                "template": "kinetic_text",
                "version": 2,
            },
        )

    # Localization, glossaries, subtitles, dubbing
    if path == "/v1/localize/languages":
        return httpx.Response(200, json=[{"code": "es", "name": "Spanish", "script": "Latin", "rtl": False}])
    if path.startswith("/v1/glossaries"):
        return httpx.Response(200, json={"terms": [{"src": "K8s", "tgt": "K8s", "note": ""}]})
    if path == "/v1/subtitles/validate" or path.endswith("/subtitles/validate"):
        return httpx.Response(200, json={"ok": True, "issues": [], "stats": {"cue_count": 1}})
    if path.endswith("/subtitles/optimize"):
        return httpx.Response(200, json={"format": "srt", "content": "1\n00:00:00,000 --> 00:00:02,000\nHi\n"})
    if path.endswith("/subtitles"):
        return httpx.Response(200, json={"format": "srt", "content": "1\n00:00:00,000 --> 00:00:02,000\nHi\n"})
    if path.endswith("/dub"):
        return httpx.Response(202, json=job_obj)

    # Auto B-roll compositor (VS-08-003)
    if path == "/v1/broll/layouts":
        return httpx.Response(
            200, json=[{"id": "full", "aliases": ["cover"], "description": "Full-frame cover cutaway."}]
        )
    if path == "/v1/broll/plan":
        return httpx.Response(
            200,
            json={
                "upload_id": "11111111-2222-4333-8444-555555555555",
                "duration_ms": 9000,
                "frequency": 40,
                "default_layout": "full",
                "insert_count": 0,
                "coverage_ms": 0,
                "coverage_pct": 0.0,
                "planned": [],
            },
        )
    if path == "/v1/broll/jobs":
        return httpx.Response(202, json=job_obj)
    if path.startswith("/v1/broll/jobs/") and path.endswith("/manifest"):
        return httpx.Response(
            200,
            json={
                "job_id": "22222222-3333-4444-8555-666666666666",
                "source_upload_id": "11111111-2222-4333-8444-555555555555",
                "frequency": 40,
                "duration_ms": 9000,
                "insert_count": 0,
                "inserts": [],
            },
        )

    # Declarative timeline renders
    if path == "/v1/schemas/render-spec/1":
        return httpx.Response(200, json={"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"})
    if path == "/v1/renders/validate":
        return httpx.Response(200, json={"valid": True, "schema_version": "1", "errors": [], "warnings": []})
    if path == "/v1/renders/estimate":
        return httpx.Response(
            200,
            json={
                "duration_ms": 3000,
                "frame_count": 90,
                "quota": {"fits": True, "remaining_seconds": 600},
                "provider_cost_usd": 0.0,
            },
        )
    if path == "/v1/renders":
        return httpx.Response(202, json={**job_obj, "id": "r1", "status": "queued"})
    if path.startswith("/v1/renders/") and path.endswith("/frame"):
        return httpx.Response(
            200,
            content=b"\x89PNG\r\n\x1a\n",
            headers={"content-type": "image/png", "x-frame-timestamp": "0.0"},
        )
    if path.startswith("/v1/renders/"):
        return httpx.Response(200, json={**job_obj, "id": "r1", "status": "succeeded", "files": {}})

    # Provider budget & recovery
    if path == "/v1/budget/summary":
        return httpx.Response(
            200,
            json={
                "month": "2026-12",
                "job_id": None,
                "tenant_cap_usd": 100.0,
                "settled_usd": 1.0,
                "reserved_usd": 0.0,
                "uncertain_usd": 0.0,
                "charged_usd": 1.0,
                "remaining_tenant_usd": 99.0,
                "reservations": 1,
                "settled_count": 1,
                "reserved_count": 0,
                "uncertain_count": 0,
                "released_count": 0,
                "unresolved_count": 0,
                "to_reconcile": [],
            },
        )
    if path == "/v1/budget/reservations":
        return httpx.Response(
            200,
            json=[{"id": "res1", "state": "settled", "provider": "replicate", "operation": "img", "charged_usd": 0.01}],
        )
    if path.startswith("/v1/budget/reservations/"):
        return httpx.Response(
            200,
            json={"id": "res1", "state": "settled", "provider": "replicate", "operation": "img", "charged_usd": 0.01},
        )

    # Self-serve auth & billing plans/status
    if path in ("/v1/auth/signup", "/v1/auth/login"):
        return httpx.Response(
            200,
            json={
                "ok": True,
                "email": "user@example.com",
                "plan": "pro",
                "status": "active",
                "active": True,
                "api_key": "vs_minted_key",
            },
        )
    if path == "/v1/auth/logout":
        return httpx.Response(200, json={"ok": True})
    if path == "/v1/auth/me":
        return httpx.Response(
            200,
            json={"tenant_id": "t1", "email": "user@example.com", "plan": "pro", "status": "active", "active": True},
        )
    if path == "/v1/auth/verify-email":
        return httpx.Response(200, json={"verified": True, "email": "user@example.com"})
    if path in ("/v1/auth/password-reset/request", "/v1/auth/password-reset/confirm"):
        return httpx.Response(200, json={"ok": True})
    if path == "/v1/billing/plans":
        return httpx.Response(
            200,
            json=[
                {
                    "id": "pro",
                    "kind": "subscription",
                    "name": "Pro",
                    "price_display": "$79",
                    "interval": "month",
                    "limits": {},
                }
            ],
        )
    if path == "/v1/billing/status":
        return httpx.Response(200, json={"tenant_id": "t1", "plan": "pro", "status": "active", "active": True})
    if path == "/v1/billing/usage":
        return httpx.Response(
            200,
            json={
                "tenant_id": "t1",
                "name": "Acme",
                "plan": "pro",
                "billing_status": "active",
                "active": True,
                "month": "2026-12",
                "render": {
                    "used_seconds": 60,
                    "plan_limit_seconds": 12000,
                    "topup_bonus_seconds": 0,
                    "effective_limit_seconds": 12000,
                    "remaining_seconds": 11940,
                    "unlimited": False,
                    "jobs_running": 0,
                    "max_concurrent_jobs": 3,
                },
                "ai_credits": {
                    "plan_included_credits": 1300,
                    "topup_credits_balance": 0,
                    "effective_limit_credits": 1300,
                    "used_credits": 10,
                    "used_usd": 0.1,
                    "remaining_credits": 1290,
                    "byok": False,
                },
                "topups": {
                    "active_credits": 0,
                    "active_usd": 0.0,
                    "active_bonus_render_seconds": 0,
                    "entries_count": 0,
                    "ledger": [],
                },
            },
        )
    if path == "/v1/billing/topup":
        return httpx.Response(
            200,
            json={
                "url": "https://sandbox.polar.sh/checkout/topup_1",
                "checkout_id": "chk_topup_1",
                "provider": "polar",
                "pack": "topup_s",
                "credits": 400,
                "bonus_render_seconds": 1800,
            },
        )

    # Ingest transforms, Serve assets, and tenant destinations
    if path == "/v1/ingest/transforms":
        return httpx.Response(
            201,
            json={
                "source": {"upload_id": "u1", "filename": "clip.mp4", "size_bytes": 1000},
                "assets": [{"id": "sa1", "kind": "cfr_proxy", "filename": "clip_proxy.mp4", "size_bytes": 500}],
            },
        )
    if path == "/v1/serve/assets":
        return httpx.Response(
            200,
            json=[{"id": "sa1", "kind": "render", "filename": "output.mp4", "size_bytes": 1000}],
        )
    if path.startswith("/v1/serve/assets/"):
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={"id": "sa1", "kind": "render", "filename": "output.mp4", "size_bytes": 1000},
        )
    if path.startswith("/v1/serve/renders/"):
        return httpx.Response(
            200,
            json={"render_id": "r1", "job_status": "succeeded", "assets": [], "deliveries": []},
        )
    if path == "/v1/destinations":
        if method == "POST":
            return httpx.Response(
                201,
                json={"id": "d1", "name": "prod-s3", "kind": "s3", "config": {"bucket": "b"}, "enabled": True},
            )
        return httpx.Response(
            200,
            json=[{"id": "d1", "name": "prod-s3", "kind": "s3", "config": {"bucket": "b"}, "enabled": True}],
        )
    if path.startswith("/v1/destinations/deliveries/"):
        return httpx.Response(
            200,
            json={"id": "dl1", "destination_id": "d1", "job_id": "j1", "status": "delivered", "attempts": 1},
        )
    if path.startswith("/v1/destinations/") and path.endswith("/deliveries"):
        return httpx.Response(
            200,
            json=[{"id": "dl1", "destination_id": "d1", "job_id": "j1", "status": "delivered", "attempts": 1}],
        )
    if path.startswith("/v1/destinations/"):
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={"id": "d1", "name": "prod-s3", "kind": "s3", "config": {"bucket": "b"}, "enabled": True},
        )

    if path == "/v1/characters/rigs":
        return httpx.Response(
            200,
            json=[
                {
                    "rig_id": "bobbin",
                    "version": 1,
                    "parts": ["body", "head", "arm_l"],
                    "mouth_shapes": ["A", "B", "X"],
                    "rights_basis": "original",
                    "rights_record_id": "rig-spike-vs-14-002-bobbin",
                    "pose_sheet_sha256": "a" * 64,
                }
            ],
        )
    if path == "/v1/characters" or path.startswith("/v1/characters/"):
        char = {
            "id": "11111111-1111-4111-8111-111111111111",
            "name": "Captain Bobbin",
            "slug": "captain-bobbin",
            "kind": "rig",
            "description": None,
            "appearance_notes": None,
            "rig_id": "bobbin",
            "doodle_sheet": None,
            "default_voice": None,
            "depicts_real_person": False,
            "consent_attestation": None,
            "rights_basis": "original",
            "training_status": "ready",
            "training_version": 1,
            "identity_hash": "a" * 64,
            "pose_sheet_sha256": "b" * 64,
            "pose_sheet_size_bytes": 1024,
            "references": [],
            "reference_count": 0,
            "jobs_used_count": 0,
            "recent_job_ids": [],
            "storage_bytes": 2048,
            "trained_at": "2026-12-13T00:00:00Z",
            "created_at": "2026-12-13T00:00:00Z",
            "updated_at": "2026-12-13T00:00:00Z",
        }
        if path == "/v1/characters":
            return httpx.Response(200 if method == "GET" else 201, json=[char] if method == "GET" else char)
        if path.endswith("/pose-sheet"):
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nFAKEPNG", headers={"content-type": "image/png"})
        if path.endswith("/train"):
            return httpx.Response(200, json={"character": char, "retrained": True})
        if method == "DELETE":
            return httpx.Response(200, json={"deleted": True, "id": char["id"]})
        return httpx.Response(200, json=char)

    if path == "/v1/photo-effects/presets":
        return httpx.Response(
            200,
            json=[
                {
                    "id": "ken_burns_zoom_in",
                    "label": "Ken Burns Zoom In",
                    "description": "Smooth zoom-in",
                    "motion": "zoom_in",
                    "look": "natural",
                    "vignette": 0.0,
                }
            ],
        )
    if path in ("/v1/photo-effects", "/v1/photo-effects/upload") or path.startswith("/v1/photo-effects/"):
        clip = {
            "id": "22222222-2222-4222-8222-222222222222",
            "effect": "ken_burns_zoom_in",
            "motion": "zoom_in",
            "aspect": "vertical",
            "width": 1080,
            "height": 1920,
            "fps": 30,
            "duration_ms": 3000,
            "caption_text": None,
            "character_id": "11111111-1111-4111-8111-111111111111",
            "source_media_id": None,
            "source_sha256": "c" * 64,
            "output_sha256": "d" * 64,
            "output_size_bytes": 4096,
            "depicts_real_person": False,
            "consent_attestation": None,
            "rights_basis": "original",
            "verify": {"width": 1080, "height": 1920},
            "provenance": {"generator": "video-studio:photo-effects"},
            "created_at": "2026-12-13T00:00:00Z",
        }
        if path == "/v1/photo-effects":
            return httpx.Response(200 if method == "GET" else 201, json=[clip] if method == "GET" else clip)
        if path == "/v1/photo-effects/upload":
            return httpx.Response(201, json=clip)
        if "/files/" in path:
            return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42", headers={"content-type": "video/mp4"})
        if method == "DELETE":
            return httpx.Response(200, json={"deleted": True, "id": clip["id"]})
        return httpx.Response(200, json=clip)

    if path.startswith("/v1/channel-studio/"):
        ch = {
            "id": "11111111-1111-4111-8111-111111111111",
            "slug": "animal-facts",
            "name": "Animal Facts",
            "niche": "animal facts",
            "narrator_voice": "af_bella",
            "aspect": "vertical",
        }
        ep = {
            "id": "22222222-2222-4222-8222-222222222222",
            "channel_id": ch["id"],
            "episode_number": 1,
            "topic": "Axolotl",
            "title": "Axolotl",
            "status": "awaiting_approval",
            "approval_status": "pending",
            "publish_authorized": False,
        }
        bat = {
            "id": "33333333-3333-4333-8333-333333333333",
            "channel_id": ch["id"],
            "name": "Batch 1",
            "topics": ["Axolotl"],
            "episode_ids": [ep["id"]],
            "episode_count": 1,
            "status": "completed",
        }
        if path == "/v1/channel-studio/wizard/research-niches":
            return httpx.Response(200, json={"recommended_niche": "animal facts", "candidates": []})
        if path == "/v1/channel-studio/wizard/style-frame":
            return httpx.Response(201, json={"style_frame_id": "44444444-4444-4444-8444-444444444444"})
        if path == "/v1/channel-studio/wizard/voice-samples":
            return httpx.Response(201, json={"niche": "animal facts", "samples": []})
        if path == "/v1/channel-studio/channels":
            return httpx.Response(200 if method == "GET" else 201, json=[ch] if method == "GET" else ch)
        if path.endswith("/art"):
            return httpx.Response(
                201, json={"channel_id": ch["id"], "profile": {"width": 800}, "banner": {"width": 2560}}
            )
        if path.endswith("/episodes") and method == "POST":
            return httpx.Response(201, json=ep)
        if path == "/v1/channel-studio/episodes":
            return httpx.Response(200, json=[ep])
        if "/files/" in path:
            return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42", headers={"content-type": "video/mp4"})
        if path.endswith("/approve") or path.endswith("/reject"):
            return httpx.Response(200, json=ep)
        if path.endswith("/packaging"):
            return httpx.Response(201, json={"recommended_thumbnail_index": 0, "thumbnails": []})
        if path.endswith("/edit-region"):
            return httpx.Response(200, json={"episode_id": ep["id"], "edit": {"outside_untouched": True}})
        if path == "/v1/channel-studio/thumbnails/legibility":
            return httpx.Response(200, json={"overall_score": 82.0, "passed": True})
        if path.endswith("/batches") and method == "POST":
            return httpx.Response(201, json={**bat, "episodes": [ep]})
        if path == "/v1/channel-studio/batches":
            return httpx.Response(200, json=[bat])
        if path.startswith("/v1/channel-studio/batches/"):
            return httpx.Response(200, json=bat)
        if path.startswith("/v1/channel-studio/episodes/"):
            return httpx.Response(200, json=ep)
        if method == "DELETE":
            return httpx.Response(200, json={"id": ch["id"], "deleted": True})
        return httpx.Response(200, json=ch)

    if path.startswith("/v1/colab/"):
        cjob = {
            "id": "55555555-5555-4555-8555-555555555555",
            "kind": "comfyui_image",
            "model_id": "flux.1-schnell",
            "model_license": "Apache-2.0",
            "gpu_tier": "L4",
            "session_id": "colab-l4-abc123",
            "status": "succeeded",
            "runtime_disconnected": True,
            "compute_units_used": 0.016,
        }
        if path == "/v1/colab/status":
            return httpx.Response(200, json={"enabled": True, "intended_use": "owner_internal_rd_only"})
        if path == "/v1/colab/models":
            return httpx.Response(200, json={"models": [{"id": "flux.1-schnell", "spdx_license": "Apache-2.0"}]})
        if path == "/v1/colab/usage":
            return httpx.Response(200, json={"total_jobs": 1, "total_compute_units": 0.016})
        if path == "/v1/colab/jobs":
            return httpx.Response(200, json=[cjob])
        if path.endswith("/disconnect"):
            return httpx.Response(200, json={"session_id": "colab-l4-abc123", "disconnected": True})
        return httpx.Response(201 if method == "POST" else 200, json=cjob)

    if path == "/v1/director/runs" or path.startswith("/v1/director/runs/"):
        run_id = "11111111-1111-4111-8111-111111111111"
        run = {
            "id": run_id,
            "brief": "Why the U.S. House has been frozen at 435 seats since 1929",
            "format": "16:9",
            "target_duration_s": 300,
            "channel_id": None,
            "model": "anthropic/claude-opus-5.5",
            "budget_usd": 10.0,
            "spent_usd": 0.15,
            "status": "awaiting_approval",
            "stage": "approval",
            "progress": 0.95,
            "task_list": [],
            "style_frame": {"name": "Editorial Engraving"},
            "artifact_manifest": {"SOURCES.md": f"/v1/director/runs/{run_id}/files/SOURCES.md"},
            "approval_note": None,
            "approved_at": None,
            "error": None,
            "created_at": "2026-12-13T00:00:00Z",
            "started_at": "2026-12-13T00:00:01Z",
            "finished_at": None,
            "updated_at": "2026-12-13T00:05:00Z",
        }
        if path == "/v1/director/runs":
            return httpx.Response(200 if method == "GET" else 201, json=[run] if method == "GET" else run)
        if path.endswith("/events"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "run_id": run_id,
                        "event_type": "director.started",
                        "stage": "plan",
                        "payload": {},
                        "created_at": "2026-12-13T00:00:01Z",
                    }
                ],
            )
        if path.endswith("/log"):
            return httpx.Response(200, json={"run_id": run_id, "cost_log": [], "not_verified": []})
        if path.endswith("/approve"):
            return httpx.Response(200, json={**run, "status": "approved"})
        if "/files/" in path:
            return httpx.Response(200, content=b"# Sources\n", headers={"content-type": "text/markdown"})
        return httpx.Response(200, json=run)

    if path == "/v1/brand-kits":
        bk = {
            "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "name": "Acme Brand",
            "slug": "acme-brand",
            "is_default": True,
            "logo": None,
            "colors": {
                "primary_text_color": "#FFFFFF",
                "stroke_color": "#000000",
                "box_color": "#000000A0",
                "highlight_color": "#FFE14D",
                "font_size": None,
                "stroke_width": None,
                "y_ratio": None,
            },
            "font": None,
            "intro_clip": None,
            "outro_clip": None,
            "created_at": "2026-12-10T00:00:00Z",
            "updated_at": "2026-12-10T00:00:00Z",
        }
        return httpx.Response(200 if method == "GET" else 201, json=[bk] if method == "GET" else bk)
    if path.startswith("/v1/brand-kits/"):
        if method == "DELETE":
            return httpx.Response(200, json={"deleted": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"})
        return httpx.Response(
            200,
            json={
                "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                "name": "Acme Brand",
                "slug": "acme-brand",
                "is_default": True,
                "logo": None,
                "colors": {
                    "primary_text_color": "#FFFFFF",
                    "stroke_color": "#000000",
                    "box_color": "#000000A0",
                    "highlight_color": "#FFE14D",
                    "font_size": None,
                    "stroke_width": None,
                    "y_ratio": None,
                },
                "font": None,
                "intro_clip": None,
                "outro_clip": None,
                "created_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
            },
        )
    if path == "/v1/music/models":
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "id": "procedural-music-v1",
                        "name": "Procedural Synth v1",
                        "provider": "procedural",
                        "upstream_model": "video-studio/procedural-music-v1",
                        "commercial_use_permitted": True,
                        "license_id": "video-studio-original-commercial-royalty-free",
                        "license_summary": "Original commercial synth",
                        "license_doc": "docs/licenses/AI_MUSIC_MODELS.md",
                        "paid": False,
                        "unit": "free",
                        "unit_price_usd": 0.0,
                        "price_env_var": None,
                        "price_reason": None,
                        "configured": True,
                        "config_reason": None,
                        "min_duration_s": 5,
                        "max_duration_s": 300,
                        "instrumental_only": True,
                        "supports_seed": True,
                        "supports_bpm": True,
                        "description": "Deterministic synth",
                    }
                ],
                "blocked_non_commercial_models": ["facebook/musicgen"],
                "license_doc": "docs/licenses/AI_MUSIC_MODELS.md",
                "copyright_policy": "original-only-no-copyrighted-lyrics",
                "plan": "free",
                "max_duration_s": 30,
                "monthly_tracks_used": 0,
                "monthly_tracks_limit": 10,
                "remaining_tracks": 10,
            },
        )
    if path == "/v1/music/estimate":
        return httpx.Response(
            200,
            json={
                "model_id": "procedural-music-v1",
                "provider": "procedural",
                "upstream_model": "video-studio/procedural-music-v1",
                "commercial_use_permitted": True,
                "license_id": "video-studio-original-commercial-royalty-free",
                "license_summary": "Original commercial synth",
                "license_doc": "docs/licenses/AI_MUSIC_MODELS.md",
                "prompt": "uplifting synthwave",
                "mood": "upbeat",
                "genre": "electronic",
                "bpm": 122,
                "duration_s": 15,
                "instrumental": True,
                "paid": False,
                "requires_approval": False,
                "configured": True,
                "config_reason": None,
                "unit_price_usd": 0.0,
                "estimated_usd": 0.0,
                "price_reason": None,
                "max_usd_per_track": 0.5,
                "plan": "free",
                "monthly_tracks_used": 0,
                "monthly_tracks_limit": 10,
                "remaining_tracks": 10,
            },
        )
    _music_track = {
        "id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        "tenant_id": "11111111-1111-4111-8111-111111111111",
        "title": "Synth Pulse",
        "prompt": "uplifting synthwave",
        "model_id": "procedural-music-v1",
        "provider": "procedural",
        "upstream_model": "video-studio/procedural-music-v1",
        "mood": "upbeat",
        "genre": "electronic",
        "bpm": 122,
        "seed": 42,
        "instrumental": True,
        "duration_ms": 15000,
        "sample_rate": 44100,
        "channels": 2,
        "audio_codec": "pcm_s16le",
        "content_type": "audio/wav",
        "size_bytes": 128,
        "sha256": "a" * 64,
        "object_key": (
            "tenants/11111111-1111-4111-8111-111111111111/music/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb/track.wav"
        ),
        "commercial_use_permitted": True,
        "license_id": "video-studio-original-commercial-royalty-free",
        "license_summary": "Original commercial synth",
        "provenance": {"commercial_use_permitted": True},
        "cost_usd": 0.0,
        "reservation_id": None,
        "media_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
        "created_at": "2026-12-13T00:00:00+00:00",
    }
    if path == "/v1/music/tracks":
        return httpx.Response(200 if method == "GET" else 201, json=[_music_track] if method == "GET" else _music_track)
    if path.startswith("/v1/music/tracks/"):
        if path.endswith("/audio"):
            return httpx.Response(200, content=b"RIFF\x00\x00\x00\x00WAVEfmt ", headers={"Content-Type": "audio/wav"})
        if path.endswith("/save-to-library"):
            return httpx.Response(
                200,
                json={"track": _music_track, "media_item": {"media_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc"}},
            )
        if path.endswith("/render"):
            return httpx.Response(
                202,
                json={
                    "id": "11111111-1111-4111-8111-111111111111",
                    "topic": "Ocean tides",
                    "template": "bold",
                    "status": "queued",
                },
            )
        if method == "DELETE":
            return httpx.Response(200, json={"deleted": True, "track_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"})
        return httpx.Response(200, json=_music_track)

    # Public tools (VS-09-005)
    if path == "/v1/public-tools":
        return httpx.Response(
            200,
            json={
                "auth_required": False,
                "offline_fallback_enabled": True,
                "platform_video_downloaders_allowed": False,
                "tools": [
                    {
                        "slug": "script-generator",
                        "tool_kind": "script",
                        "page_path": "/tools/script-generator",
                        "api_path": "/v1/public-tools/script",
                        "rate_limit": {"capacity": 15, "refill_per_s": 0.25, "scope": "per_ip"},
                    }
                ],
            },
        )
    if path == "/v1/public-tools/script":
        return httpx.Response(
            200,
            json={
                "tool": "script_generator",
                "mode": "offline_fallback",
                "fallback_used": False,
                "fallback_reason": None,
                "topic": "Ocean tides",
                "template": "bold",
                "target_duration_s": 45,
                "estimated_duration_s": 38.0,
                "word_count": 90,
                "scenes": [
                    {
                        "scene_index": 0,
                        "role": "hook",
                        "spoken_text": "Look closely.",
                        "visual_cue": "[visual: ocean]",
                        "word_count": 2,
                        "duration_s": 2.0,
                    }
                ],
                "formatted_script": "[visual: ocean]\nLook closely.",
                "caption_cue_count": 1,
            },
        )
    if path == "/v1/public-tools/hooks":
        return httpx.Response(
            200,
            json={
                "tool": "hook_generator",
                "mode": "offline_fallback",
                "fallback_used": False,
                "fallback_reason": None,
                "topic": "Ocean tides",
                "count": 1,
                "hooks": [
                    {
                        "index": 1,
                        "angle": "curiosity_gap",
                        "hook_text": "Nobody notices how tides work.",
                        "word_count": 5,
                        "char_count": 30,
                        "estimated_spoken_s": 1.82,
                        "visual_suggestion": "Close-up ocean wave",
                    }
                ],
            },
        )
    if path == "/v1/public-tools/safe-zone/check":
        return httpx.Response(
            200,
            json={
                "tool": "safe_zone_checker",
                "canvas": {"width": 1080, "height": 1920, "aspect_ratio": "9:16"},
                "all_platforms_safe": True,
                "universal_safe_rect": {"x": 48, "y": 220, "width": 852, "height": 1260},
                "platforms": {
                    "tiktok": {
                        "platform": "tiktok",
                        "safe": True,
                        "occluded_ratio": 0.0,
                        "image_danger_energy_ratio": 0.0,
                        "encroached_zones": [],
                    }
                },
            },
        )
    if path == "/v1/public-tools/safe-zone/guide.png":
        return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n", headers={"content-type": "image/png"})
    if path == "/v1/public-tools/subtitles/convert":
        return httpx.Response(
            200,
            json={
                "tool": "subtitle_converter",
                "source_format": "srt",
                "target_format": "vtt",
                "cue_count": 1,
                "duration_ms": 2000,
                "content": "WEBVTT\n\n1\n00:00:00.000 --> 00:00:02.000\nHello.\n",
            },
        )
    if path == "/v1/public-tools/artifacts":
        art = {
            "artifact_id": "pta_1234567890abcdef",
            "tenant_id": "t1",
            "tool_kind": "script",
            "title": "Saved Script",
            "payload": {"formatted_script": "Hi"},
            "created_at": "2026-12-10T00:00:00Z",
        }
        return httpx.Response(200 if method == "GET" else 201, json=[art] if method == "GET" else art)
    if path.startswith("/v1/public-tools/artifacts/"):
        if method == "DELETE":
            return httpx.Response(200, json={"artifact_id": "pta_1234567890abcdef", "deleted": True})
        return httpx.Response(
            200,
            json={
                "artifact_id": "pta_1234567890abcdef",
                "tenant_id": "t1",
                "tool_kind": "script",
                "title": "Saved Script",
                "payload": {"formatted_script": "Hi"},
                "created_at": "2026-12-10T00:00:00Z",
            },
        )

    # Google Drive folder automation (VS-09-004)
    if path == "/v1/gdrive/oauth/authorize-url":
        return httpx.Response(
            200,
            json={
                "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth?scope=drive.file",
                "scopes": ["https://www.googleapis.com/auth/drive.file"],
            },
        )
    if path == "/v1/gdrive/connections":
        gconn = {
            "connection_id": "gconn_1234567890abcdef",
            "tenant_id": "11111111-1111-4111-8111-111111111111",
            "account_email": "ops@example.com",
            "granted_scopes": ["https://www.googleapis.com/auth/drive.file"],
            "has_refresh_token": False,
            "created_at": "2026-12-13T00:00:00Z",
            "updated_at": "2026-12-13T00:00:00Z",
        }
        return httpx.Response(200 if method == "GET" else 201, json=[gconn] if method == "GET" else gconn)
    if path.startswith("/v1/gdrive/connections/"):
        if method == "DELETE":
            return httpx.Response(200, json={"deleted": True, "connection_id": "gconn_1234567890abcdef"})
        return httpx.Response(
            200,
            json={
                "connection_id": "gconn_1234567890abcdef",
                "tenant_id": "11111111-1111-4111-8111-111111111111",
                "account_email": "ops@example.com",
                "granted_scopes": ["https://www.googleapis.com/auth/drive.file"],
                "has_refresh_token": False,
                "created_at": "2026-12-13T00:00:00Z",
                "updated_at": "2026-12-13T00:00:00Z",
            },
        )
    if path == "/v1/gdrive/watches":
        gwatch = {
            "watch_id": "gwatch_1234567890abcdef",
            "tenant_id": "11111111-1111-4111-8111-111111111111",
            "connection_id": "gconn_1234567890abcdef",
            "name": "Daily Intake",
            "input_folder_id": "folder_in_001",
            "output_folder_id": "folder_out_002",
            "template": "bold",
            "voice": None,
            "clips_count": 3,
            "plan_name": "pro",
            "paused": False,
            "last_polled_at": None,
            "created_at": "2026-12-13T00:00:00Z",
            "updated_at": "2026-12-13T00:00:00Z",
        }
        return httpx.Response(200 if method == "GET" else 201, json=[gwatch] if method == "GET" else gwatch)
    if path.startswith("/v1/gdrive/watches/") and path.endswith("/sync"):
        return httpx.Response(
            200,
            json={
                "watch_id": "gwatch_1234567890abcdef",
                "skipped_paused": False,
                "discovered_count": 1,
                "downloaded_count": 1,
                "jobs_created_count": 1,
                "duplicates_skipped": 0,
                "failed_count": 0,
                "created_job_ids": ["j1"],
            },
        )
    if path.startswith("/v1/gdrive/watches/"):
        if method == "DELETE":
            return httpx.Response(200, json={"deleted": True, "watch_id": "gwatch_1234567890abcdef"})
        return httpx.Response(
            200,
            json={
                "watch_id": "gwatch_1234567890abcdef",
                "tenant_id": "11111111-1111-4111-8111-111111111111",
                "connection_id": "gconn_1234567890abcdef",
                "name": "Daily Intake",
                "input_folder_id": "folder_in_001",
                "output_folder_id": "folder_out_002",
                "template": "bold",
                "voice": None,
                "clips_count": 3,
                "plan_name": "pro",
                "paused": True,
                "last_polled_at": None,
                "created_at": "2026-12-13T00:00:00Z",
                "updated_at": "2026-12-13T00:00:00Z",
            },
        )
    if path == "/v1/gdrive/items":
        return httpx.Response(
            200,
            json=[
                {
                    "item_id": "gitem_1234567890abcdef",
                    "tenant_id": "11111111-1111-4111-8111-111111111111",
                    "watch_id": "gwatch_1234567890abcdef",
                    "drive_file_id": "drv_src_001",
                    "drive_file_name": "clip.mp4",
                    "mime_type": "video/mp4",
                    "content_fingerprint": "md5:abc",
                    "source_size_bytes": 4096,
                    "source_md5": "abc",
                    "source_sha256": "a" * 64,
                    "state": "job_created",
                    "job_id": "j1",
                    "output_drive_file_id": None,
                    "caption_drive_file_id": None,
                    "manifest_drive_file_id": None,
                    "output_sha256": None,
                    "error_message": None,
                    "created_at": "2026-12-13T00:00:00Z",
                    "updated_at": "2026-12-13T00:00:00Z",
                }
            ],
        )
    if path.startswith("/v1/gdrive/items/") and path.endswith("/writeback"):
        return httpx.Response(
            200,
            json={
                "item_id": "gitem_1234567890abcdef",
                "watch_id": "gwatch_1234567890abcdef",
                "job_id": "j1",
                "output_drive_file_id": "drv_out_001",
                "caption_drive_file_id": None,
                "manifest_drive_file_id": None,
                "output_sha256": "b" * 64,
                "web_view_link": "https://drive.google.com/file/d/drv_out_001/view",
            },
        )
    if path.startswith("/v1/gdrive/items/"):
        return httpx.Response(
            200,
            json={
                "item_id": "gitem_1234567890abcdef",
                "tenant_id": "11111111-1111-4111-8111-111111111111",
                "watch_id": "gwatch_1234567890abcdef",
                "drive_file_id": "drv_src_001",
                "drive_file_name": "clip.mp4",
                "mime_type": "video/mp4",
                "content_fingerprint": "md5:abc",
                "source_size_bytes": 4096,
                "source_md5": "abc",
                "source_sha256": "a" * 64,
                "state": "job_created",
                "job_id": "j1",
                "output_drive_file_id": None,
                "caption_drive_file_id": None,
                "manifest_drive_file_id": None,
                "output_sha256": None,
                "error_message": None,
                "created_at": "2026-12-13T00:00:00Z",
                "updated_at": "2026-12-13T00:00:00Z",
            },
        )

    # Parameterized render templates
    if path == "/v1/render-templates":
        tpl = {
            "id": "tpl1",
            "name": "Promo Short",
            "description": "Promo blueprint",
            "version": 1,
            "spec_template": {"schema_version": "2", "tracks": []},
            "variables": [{"name": "title", "type": "string", "required": True}],
            "created_at": "2026-12-10T00:00:00Z",
            "updated_at": "2026-12-10T00:00:00Z",
        }
        return httpx.Response(200 if method == "GET" else 201, json=[tpl] if method == "GET" else tpl)
    if path.startswith("/v1/render-templates/"):
        if path.endswith("/preview"):
            return httpx.Response(
                200,
                json={
                    "template_id": "tpl1",
                    "template_version": 1,
                    "spec": {"schema_version": "2", "tracks": []},
                    "validation": {"valid": True, "errors": []},
                },
            )
        if path.endswith("/render"):
            return httpx.Response(202, json=job_obj)
        if path.endswith("/batch"):
            return httpx.Response(
                202,
                json={
                    "id": "rtb1",
                    "template_id": "tpl1",
                    "name": "Promo Batch",
                    "queued_count": 1,
                    "rejected_count": 0,
                    "rows": [{"row": 0, "status": "queued", "job_id": job_obj["id"], "error": None}],
                },
            )
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={
                "id": "tpl1",
                "name": "Promo Short",
                "description": "Promo blueprint",
                "version": 2 if method == "PATCH" else 1,
                "spec_template": {"schema_version": "2", "tracks": []},
                "variables": [{"name": "title", "type": "string", "required": True}],
                "created_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
            },
        )

    # Audio polish (VS-08-010)
    if path == "/v1/music-videos/capabilities":
        return httpx.Response(
            200,
            json={
                "beat_detection": {"engine": "librosa", "license": "ISC", "available": True, "version": "1.0.1"},
                "lyric_asr": {"engine": "faster-whisper", "available": True, "model": "base"},
                "audio_sources": ["media_library", "licensed_track"],
                "licensed_tracks": [],
                "caption_styles": ["sweep", "pop"],
                "default_caption_style": "sweep",
                "transitions": ["none", "fade"],
                "default_fps": 30,
            },
        )
    if path == "/v1/music-videos" or path.startswith("/v1/music-videos/"):
        mv_obj = {
            "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "title": "Neon Pulse",
            "audio_source_kind": "media_library",
            "audio_media_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            "licensed_track_id": None,
            "audio_provenance": {"source": "tenant-media-library", "license": "customer-owned"},
            "beat_analysis": {
                "engine": "librosa",
                "license": "ISC",
                "librosa_version": "1.0.1",
                "duration_s": 4.0,
                "sample_rate": 22050,
                "tempo_bpm": 120.0,
                "beat_count": 4,
                "beat_times": [0.5, 1.0, 1.5, 2.0],
                "onset_strength_mean": 0.25,
                "onset_strength_max": 1.0,
                "sections": [],
            },
            "beat_cuts": [
                {
                    "index": 0,
                    "start_frame": 0,
                    "end_frame": 15,
                    "start_ms": 0,
                    "end_ms": 500,
                    "duration_ms": 500,
                    "beat_time_s": None,
                    "beat_delta_frames": None,
                    "beat_delta_ms": None,
                    "scene_media_id": None,
                    "motion": "zoom_in",
                    "transition": "none",
                }
            ],
            "alignment": {
                "fps": 30,
                "frame_duration_ms": 33.333,
                "beat_count": 4,
                "cut_count": 1,
                "interior_cut_count": 0,
                "max_error_frames": 0.0,
                "max_error_ms": 0.0,
                "within_one_frame": True,
            },
            "lyrics": {
                "synced": True,
                "timing_source": "asr",
                "language": "en",
                "word_count": 2,
                "cue_count": 1,
                "words": [
                    {"text": "Rise", "start_ms": 100, "end_ms": 300},
                    {"text": "up", "start_ms": 310, "end_ms": 500},
                ],
                "cues": [
                    {
                        "index": 0,
                        "text": "Rise up",
                        "start_ms": 100,
                        "end_ms": 500,
                        "duration_ms": 400,
                        "words": [
                            {"text": "Rise", "start_ms": 100, "end_ms": 300},
                            {"text": "up", "start_ms": 310, "end_ms": 500},
                        ],
                    }
                ],
            },
            "options": {"fps": 30, "caption_style": "sweep"},
            "job_id": None,
            "created_at": "2026-12-13T00:00:00Z",
            "updated_at": "2026-12-13T00:00:00Z",
        }
        if path == "/v1/music-videos":
            return httpx.Response(200 if method == "GET" else 201, json=[mv_obj] if method == "GET" else mv_obj)
        if path.endswith("/beats"):
            return httpx.Response(
                200,
                json={
                    "music_video_id": mv_obj["id"],
                    "beat_analysis": mv_obj["beat_analysis"],
                    "beat_cuts": mv_obj["beat_cuts"],
                    "alignment": mv_obj["alignment"],
                },
            )
        if path.endswith("/lyrics"):
            fmt = req.url.params.get("format", "json")
            if fmt == "srt":
                return httpx.Response(200, text="1\n00:00:00,100 --> 00:00:00,500\nRise up\n")
            if fmt == "vtt":
                return httpx.Response(200, text="WEBVTT\n\n00:00:00.100 --> 00:00:00.500\nRise up\n")
            return httpx.Response(200, json=mv_obj["lyrics"])
        if path.endswith("/render"):
            return httpx.Response(202, json=job_obj)
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=mv_obj)

    if path == "/v1/audio-polish/capabilities":
        return httpx.Response(
            200,
            json={
                "ffmpeg": True,
                "ffprobe": True,
                "loudnorm": {"available": True, "default_target_lufs": -14.0, "default_tolerance_lu": 1.0},
                "denoise_backends": {"fft": {"available": True, "license": "LGPL-2.1-or-later"}},
            },
        )
    if path == "/v1/audio-polish/measure":
        return httpx.Response(
            200,
            json={
                "source_kind": "upload",
                "source_id": "11111111-1111-4111-8111-111111111111",
                "filename": "voice.wav",
                "loudness": {"input_i_lufs": -14.1, "within_tolerance": True},
            },
        )
    if path in ("/v1/audio-polish/normalize", "/v1/audio-polish/denoise", "/v1/audio-polish/waveform"):
        return httpx.Response(202, json=job_obj)
    if path.startswith("/v1/audio-polish/jobs/") and path.endswith("/verify"):
        return httpx.Response(
            200,
            json={"loudnorm": {"target_lufs": -14.0, "measured_output_i_lufs": -14.02, "within_tolerance": True}},
        )
    if path.startswith("/v1/audio-polish/jobs/") and "/files/" in path:
        return httpx.Response(200, content=b"RIFF-audio")

    # Tenant media library
    if path == "/v1/media":
        media_doc = {
            "media_id": "m1",
            "tenant_id": "t1",
            "category": "image",
            "filename": "hero.png",
            "object_key": "tenants/t1/media/m1/source",
            "content_type": "image/png",
            "canonical_ext": ".png",
            "container": "png",
            "size_bytes": 128,
            "sha256": "a" * 64,
            "width": 1080,
            "height": 1920,
            "duration_ms": None,
            "has_alpha": False,
            "video_codec": None,
            "audio_codec": None,
            "sample_rate": None,
            "channels": None,
            "tags": ["brand"],
            "attestation": {
                "rights_attested": True,
                "attested_by": "Jane Doe",
                "attested_at": "2026-12-13T00:00:00+00:00",
                "license_basis": "customer-owned",
                "attribution": None,
            },
            "provenance": {"source": "tenant-media-library", "upload_id": "m1"},
            "created_at": "2026-12-13T00:00:00+00:00",
        }
        return httpx.Response(200 if method == "GET" else 201, json=[media_doc] if method == "GET" else media_doc)
    if path.startswith("/v1/media/items/"):
        if path.endswith("/content"):
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n", headers={"Content-Type": "image/png"})
        if method == "DELETE":
            return httpx.Response(200, json={"deleted": True, "media_id": "m1"})
        return httpx.Response(
            200,
            json={
                "media_id": "m1",
                "tenant_id": "t1",
                "category": "image",
                "filename": "hero.png",
                "object_key": "tenants/t1/media/m1/source",
                "content_type": "image/png",
                "canonical_ext": ".png",
                "container": "png",
                "size_bytes": 128,
                "sha256": "a" * 64,
                "tags": ["brand"],
                "attestation": {"rights_attested": True, "license_basis": "customer-owned"},
                "provenance": {"source": "tenant-media-library", "upload_id": "m1"},
                "created_at": "2026-12-13T00:00:00+00:00",
            },
        )
    if path == "/v1/integrations/connectors":
        return httpx.Response(
            200,
            json={
                "base_url": "https://api.example",
                "connectors": [
                    {
                        "name": "zapier",
                        "display_name": "Zapier Platform App",
                        "package_name": "video-studio",
                        "license": "MIT",
                        "pricing": "free",
                        "auth": "bearer_api_key",
                        "actions": ["create_job"],
                        "triggers": ["job_finished"],
                        "marketplace_published": False,
                    }
                ],
                "supported_events": ["job.succeeded", "job.failed", "job.canceled"],
                "signature_header": "X-VS-Signature",
                "delivery_header": "X-VS-Delivery",
                "event_header": "X-VS-Event",
                "valid": True,
                "template_count": 7,
                "voice_count": 6,
            },
        )
    if path == "/v1/integrations/connectors/validate":
        return httpx.Response(
            200,
            json={
                "valid": True,
                "base_url": "https://api.example",
                "connectors": ["n8n", "make", "zapier"],
                "template_ids": ["bold"],
                "voice_ids": ["af_bella"],
                "events": ["job.succeeded", "job.failed", "job.canceled"],
            },
        )
    if path.startswith("/v1/integrations/connectors/"):
        conn = path.rsplit("/", 1)[-1]
        return httpx.Response(
            200,
            json={"connector": conn, "base_url": "https://api.example", "valid": True, "descriptor": {"name": conn}},
        )
    if path == "/v1/integrations/webhooks/verify":
        return httpx.Response(
            200,
            json={"valid": True, "timestamp": 1765645000, "delivery_id": "deliv-1", "event": "job.succeeded"},
        )
    if path == "/v1/webhooks/subscriptions":
        sub_doc = {
            "id": "sub_1",
            "tenant_id": "t1",
            "connector": "zapier",
            "target_url": "https://hooks.zapier.com/hooks/catch/1/2",
            "events": ["job.succeeded"],
            "active": True,
            "created_at": "2026-12-13T00:00:00+00:00",
        }
        return httpx.Response(200 if method == "GET" else 201, json=[sub_doc] if method == "GET" else sub_doc)
    if path.startswith("/v1/webhooks/subscriptions/"):
        if path.endswith("/deliveries"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "dlv_1",
                        "subscription_id": "sub_1",
                        "connector": "zapier",
                        "delivery_id": "deliv-1",
                        "event": "job.succeeded",
                        "status": "delivered",
                        "status_code": 200,
                        "error": None,
                        "target_url": "https://hooks.zapier.com/hooks/catch/1/2",
                        "created_at": "2026-12-13T00:00:00+00:00",
                    }
                ],
            )
        if path.endswith("/test"):
            return httpx.Response(
                200,
                json={
                    "id": "dlv_test",
                    "subscription_id": "sub_1",
                    "connector": "zapier",
                    "delivery_id": "deliv-test",
                    "event": "job.succeeded",
                    "status": "delivered",
                    "status_code": 200,
                    "error": None,
                    "target_url": "https://hooks.zapier.com/hooks/catch/1/2",
                    "created_at": "2026-12-13T00:00:00+00:00",
                },
            )
        if method == "DELETE":
            return httpx.Response(200, json={"id": "sub_1", "unsubscribed": True})
        return httpx.Response(
            200,
            json={
                "id": "sub_1",
                "tenant_id": "t1",
                "connector": "zapier",
                "target_url": "https://hooks.zapier.com/hooks/catch/1/2",
                "events": ["job.succeeded"],
                "active": True,
                "created_at": "2026-12-13T00:00:00+00:00",
            },
        )

    # Auto-reframe (VS-07-004)
    if path == "/v1/reframe/status":
        return httpx.Response(
            200,
            json={
                "available": True,
                "ffmpeg": True,
                "ffprobe": True,
                "default_detector": "builtin_skin_speaker",
                "default_output_resolution": [1080, 1920],
                "default_fps": 30,
                "detectors": {
                    "mediapipe": {"available": False, "license": "Apache-2.0", "detail": "not installed"},
                    "builtin": {"available": True, "license": "internal", "detail": "built-in"},
                },
            },
        )
    if path == "/v1/reframe":
        return httpx.Response(202 if method == "POST" else 200, json=job_obj if method == "POST" else [job_obj])
    if path.startswith("/v1/reframe/"):
        if path.endswith("/verify"):
            return httpx.Response(200, json={"reframe": {"mode": "face_tracked", "fallback_center_crop": False}})
        if "/files/" in path:
            return httpx.Response(200, content=b"reframed-mp4-bytes")
        return httpx.Response(
            200,
            json={
                **job_obj,
                "reframe": {"mode": "face_tracked", "fallback_center_crop": False},
                "verify": {"reframe": {"mode": "face_tracked", "fallback_center_crop": False}},
                "files": {"output.mp4": "http://test/v1/media/tok"},
            },
        )

    # Transcript cuts & configurable per-language fillers (VS-08-001, VS-08-002)
    if path == "/v1/transcript-cuts/fillers":
        return httpx.Response(
            200,
            json={"languages": ["en", "es"], "fillers": {"en": {"words": ["um"], "phrases": ["you know"]}}},
        )
    if path.startswith("/v1/jobs/") and path.endswith("/transcript"):
        return httpx.Response(
            200,
            json={
                "job_id": job_obj["id"],
                "language": "en",
                "before_duration_ms": 6000,
                "after_duration_ms": 4000,
                "removed_duration_ms": 2000,
                "words": [{"index": 0, "text": "hello", "start_ms": 100, "end_ms": 500, "kept": True}],
            },
        )
    if path.startswith("/v1/jobs/") and path.endswith("/transcript/cuts/preview"):
        return httpx.Response(
            200,
            json={
                "job_id": job_obj["id"],
                "language": "en",
                "before_duration_ms": 6000,
                "after_duration_ms": 4000,
                "removed_duration_ms": 2000,
                "max_boundary_drift_ms": 0.0,
                "cut_list": {"segments": [], "removals": []},
                "kept_words": [],
                "captions": [],
            },
        )
    if path.startswith("/v1/jobs/") and path.endswith("/transcript/cuts"):
        return httpx.Response(202, json={**job_obj, "kind": "transcript_cut", "source_job_id": job_obj["id"]})

    # Visual style presets & model quality tiers (VS-08-012)
    if path == "/v1/visual-styles":
        style_row = {
            "id": "vs1",
            "slug": "studio-noir",
            "name": "Studio Noir",
            "description": "High-contrast noir ink",
            "prompt_suffix": "chiaroscuro noir ink illustration",
            "negative_prompt": "pastel",
            "default_quality_tier": "high",
            "origin": "tenant",
            "created_at": "2026-12-13T00:00:00Z",
            "updated_at": "2026-12-13T00:00:00Z",
        }
        if method == "POST":
            return httpx.Response(201, json=style_row)
        return httpx.Response(
            200,
            json={
                "default_quality_tier": "standard",
                "fal_max_usd_per_job": 0.25,
                "styles": [style_row],
                "tiers": [
                    {
                        "id": "standard",
                        "name": "Standard",
                        "description": "Fast models",
                        "image_model": "fal-ai/flux/schnell",
                        "video_model": "fal-ai/ltx-video",
                        "image_price_per_megapixel_usd": 0.003,
                        "video_price_usd": 0.02,
                        "max_usd_per_job": 0.25,
                        "allowed_on_plan": True,
                    }
                ],
            },
        )
    if path.startswith("/v1/visual-styles/"):
        return httpx.Response(
            200,
            json={
                "id": "vs1",
                "slug": "studio-noir",
                "name": "Studio Noir",
                "description": "High-contrast noir ink",
                "prompt_suffix": "chiaroscuro noir ink illustration",
                "negative_prompt": "pastel",
                "default_quality_tier": "high",
                "origin": "tenant",
                "created_at": "2026-12-13T00:00:00Z",
                "updated_at": "2026-12-13T00:00:00Z",
            },
        )
    if path == "/v1/team/workspace":
        return httpx.Response(
            200,
            json={
                "tenant_id": "t1",
                "name": "Acme",
                "plan": "business",
                "billing_status": "active",
                "role": "owner",
                "member_count": 2,
                "pending_invite_count": 1,
                "active_session_count": 1,
                "oidc_configured": True,
                "oidc_enabled": True,
                "oidc_slug": "acme",
            },
        )
    if path == "/v1/auth/workspaces":
        return httpx.Response(
            200,
            json=[
                {
                    "tenant_id": "t1",
                    "name": "Acme",
                    "plan": "business",
                    "billing_status": "active",
                    "role": "owner",
                    "current": True,
                }
            ],
        )
    if path.startswith("/v1/team/members"):
        member = {
            "id": "m1",
            "user_id": "u1",
            "email": "owner@acme.com",
            "display_name": "Owner",
            "role": "owner",
            "email_verified": True,
            "created_at": "2026-12-10T00:00:00Z",
            "updated_at": "2026-12-10T00:00:00Z",
        }
        return httpx.Response(200, json=[member] if path == "/v1/team/members" else member)
    if path.startswith("/v1/team/invites"):
        invite = {
            "id": "inv1",
            "tenant_id": "t1",
            "email": "dev@acme.com",
            "role": "editor",
            "status": "pending",
            "invited_by_user_id": "u1",
            "created_at": "2026-12-10T00:00:00Z",
            "expires_at": "2026-12-17T00:00:00Z",
            "accepted_at": None,
            "revoked_at": None,
        }
        if method == "POST":
            return httpx.Response(
                201,
                json={
                    **invite,
                    "invite_token": "vsi_tok_1234567890123456",
                    "invite_url": "https://studio.aividio.com/invites/accept?token=vsi_tok_1234567890123456",
                },
            )
        return httpx.Response(200, json=[invite] if path == "/v1/team/invites" else invite)
    if path == "/v1/auth/invites/accept":
        return httpx.Response(
            200,
            json={
                "tenant_id": "t1",
                "name": "Acme",
                "plan": "business",
                "status": "active",
                "billing_status": "active",
                "active": True,
                "pricing_url": "https://studio.aividio.com/pricing",
                "auth_method": "session",
                "role": "editor",
                "user_id": "u2",
                "email": "dev@acme.com",
                "email_verified": True,
            },
        )
    if path == "/v1/auth/sessions/revoke-all":
        return httpx.Response(200, json={"ok": True, "revoked": 1})
    if path.startswith("/v1/auth/sessions"):
        sess = {
            "id": "s1",
            "tenant_id": "t1",
            "user_id": "u1",
            "email": "owner@acme.com",
            "role": "owner",
            "auth_method": "api_key",
            "user_agent": "pytest",
            "ip_address": "127.0.0.1",
            "created_at": "2026-12-10T00:00:00Z",
            "last_seen_at": "2026-12-10T00:00:00Z",
            "expires_at": "2026-12-17T00:00:00Z",
            "revoked_at": None,
            "active": True,
            "current": True,
        }
        if method == "POST":
            return httpx.Response(201, json=sess)
        return httpx.Response(200, json=[sess] if path == "/v1/auth/sessions" else sess)
    if path == "/v1/team/sso/oidc":
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={
                "id": "oidc1",
                "tenant_id": "t1",
                "slug": "acme",
                "issuer": "https://idp.acme.com",
                "client_id": "vs-client",
                "has_client_secret": True,
                "authorization_endpoint": None,
                "token_endpoint": None,
                "jwks_uri": None,
                "userinfo_endpoint": None,
                "scopes": "openid email profile",
                "allowed_domains": ["acme.com"],
                "default_role": "viewer",
                "auto_provision": True,
                "enabled": True,
                "callback_url": "https://studio.aividio.com/auth/oidc/acme/callback",
                "created_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
            },
        )
    if path.startswith("/v1/auth/oidc/") and path.endswith("/start"):
        return httpx.Response(
            200,
            json={
                "authorization_url": "https://idp.acme.com/authorize?state=st1",
                "state": "st1",
                "expires_at": "2026-12-10T00:10:00Z",
                "slug": "acme",
            },
        )
    # General research sources & originality (VS-12-005)
    research_src = {
        "id": "11111111-2222-4333-8444-555555555555",
        "source_id": "web:sweep-1",
        "channel_profile_id": None,
        "kind": "web_page",
        "url": "https://reuters.com/article",
        "title": "Sweep Article",
        "content_sha256": "a" * 64,
        "fetched_at": "2026-12-13T00:00:00Z",
        "published_at": None,
        "body_length": 20,
        "created_at": "2026-12-13T00:00:00Z",
    }
    if path == "/v1/research/sources/fetch":
        return httpx.Response(201, json={"kind": "web_page", "count": 1, "sources": [research_src]})
    if path == "/v1/research/sources":
        return httpx.Response(200, json=[research_src])
    if path.startswith("/v1/research/sources/"):
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={**research_src, "body": "Sweep article body."})
    if path == "/v1/research/claims/verify":
        return httpx.Response(
            200,
            json={
                "passed": True,
                "verified_count": 1,
                "rejected_count": 0,
                "verified_links": [
                    {
                        "claim_text": "Fact",
                        "source_id": "web:sweep-1",
                        "url": "https://reuters.com/article",
                        "excerpt": "Sweep article body.",
                        "content_sha256": "a" * 64,
                        "retrieved_at": "2026-12-13T00:00:00Z",
                    }
                ],
                "rejected_claims": [],
            },
        )
    if path == "/v1/research/originality/check":
        return httpx.Response(
            200,
            json={
                "passed": True,
                "max_script_similarity": 0.0,
                "max_title_similarity": 0.0,
                "max_hook_similarity": 0.0,
                "max_source_containment": 0.0,
                "overlapping_claims": [],
                "matched_video_ids": [],
                "reasons": [],
                "history_checked_count": 0,
                "sources_checked_count": 0,
            },
        )
    # Repeatable Playwright demo capture (VS-12-006)
    if path == "/v1/demo-captures/fixture":
        return httpx.Response(
            200,
            json={
                "seed": 42,
                "workspace_name": "Northstar Studio",
                "operator_email": "demo@synthetic.invalid",
                "projects": [],
                "ui_elements": [],
            },
        )
    if path == "/v1/demo-captures/script":
        return httpx.Response(200, json={"script": "// demo.mjs\n", "script_sha256": "a" * 64})
    if path == "/v1/demo-captures/plan-crop":
        return httpx.Response(
            200,
            json={
                "all_controls_in_frame": True,
                "crop_windows": [
                    {"crop_x": 0, "crop_y": 0, "scaled_w": 1080, "scaled_h": 1920, "control_in_frame_ratio": 1.0}
                ],
            },
        )
    if path == "/v1/demo-captures/runs" and method == "POST":
        return httpx.Response(
            200,
            json={"run_id": "demo_run_1", "status": "succeeded", "seed": 42, "title": "Sweep Demo", "artifacts": []},
        )
    if path == "/v1/demo-captures/runs" and method == "GET":
        return httpx.Response(
            200,
            json=[
                {
                    "run_id": "demo_run_1",
                    "status": "succeeded",
                    "seed": 42,
                    "title": "Sweep Demo",
                    "has_vertical_mp4": True,
                    "has_landscape_mp4": True,
                }
            ],
        )
    if path == "/v1/demo-captures/runs/demo_run_1":
        return httpx.Response(
            200,
            json={
                "run_id": "demo_run_1",
                "status": "succeeded",
                "seed": 42,
                "title": "Sweep Demo",
                "artifacts": ["demo_vertical_1080x1920.mp4"],
            },
        )
    if path == "/v1/demo-captures/runs/demo_run_1/timeline":
        return httpx.Response(
            200, json={"width": 1080, "height": 1920, "fps": 30, "duration_ms": 4000, "assets": [], "items": []}
        )
    if path == "/v1/demo-captures/runs/demo_run_1/verify":
        return httpx.Response(
            200, json={"ok": True, "run_id": "demo_run_1", "vertical": {"width": 1080, "height": 1920}}
        )
    if path.startswith("/v1/demo-captures/runs/demo_run_1/artifacts/"):
        return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 16)
    # First-party example gallery and remixable sample projects
    if path.startswith("/v1/gallery/"):
        gallery_sample = {
            "sample_id": "stem-thermohaline-conveyor",
            "title": "Deep Ocean Conveyor Belt",
            "category": "stem_explainer",
            "topic": "How deep ocean currents regulate planetary heat transport",
            "summary": "Three-scene science explainer.",
            "template_id": "cinematic",
            "voice_id": "am_michael",
            "duration_target_s": 8,
            "scene_count": 3,
            "palette": ["#081C34", "#0F4C75", "#38BDF8"],
            "provenance": {
                "source": "video-studio-gallery",
                "license": "CC0-1.0-first-party",
                "author": "Video Studio Editorial",
            },
            "poster_url": "/v1/gallery/samples/stem-thermohaline-conveyor/poster.png",
            "video_url": "/v1/gallery/samples/stem-thermohaline-conveyor/video",
            "prefill_url": "/v1/gallery/samples/stem-thermohaline-conveyor/prefill",
            "scenes": [],
            "script": "[visual: waves]\nOcean currents move heat.",
            "caption_style": {},
        }
        gallery_remix = {
            "remix_id": "rmx_0123456789abcdef",
            "source_sample_id": "stem-thermohaline-conveyor",
            "title": "Ocean Remix",
            "topic": "How deep ocean currents regulate planetary heat transport",
            "template": "cinematic",
            "voice": "am_michael",
            "script": "[visual: waves]\nOcean currents move heat.",
            "scenes": [],
            "status": "rendered",
            "has_video": True,
            "video_url": "/v1/gallery/remixes/rmx_0123456789abcdef/video",
            "verify_url": "/v1/gallery/remixes/rmx_0123456789abcdef/verify",
            "provenance": gallery_sample["provenance"],
            "verification": {"ok": True, "width": 1080, "height": 1920, "provenance": {"verified": True}},
            "created_at": "2026-12-13T00:00:00+00:00",
            "updated_at": "2026-12-13T00:00:00+00:00",
        }
        if path == "/v1/gallery/samples":
            return httpx.Response(200, json=[gallery_sample])
        if path.endswith("/poster.png"):
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\n", headers={"Content-Type": "image/png"})
        if path.endswith("/video"):
            return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42", headers={"Content-Type": "video/mp4"})
        if path.endswith("/prefill"):
            return httpx.Response(
                200,
                json={
                    "source_sample_id": "stem-thermohaline-conveyor",
                    "category": "stem_explainer",
                    "title": "Deep Ocean Conveyor Belt",
                    "topic": "How deep ocean currents regulate planetary heat transport",
                    "script": "[visual: waves]\nOcean currents move heat.",
                    "scenes": [],
                    "template": "cinematic",
                    "voice": "am_michael",
                    "caption_style": {},
                    "duration_target_s": 8,
                    "provenance_summary": gallery_sample["provenance"],
                },
            )
        if path.startswith("/v1/gallery/samples/"):
            return httpx.Response(200, json=gallery_sample)
        if path == "/v1/gallery/remixes":
            return httpx.Response(
                200 if method == "GET" else 201, json=[gallery_remix] if method == "GET" else gallery_remix
            )
        if path.endswith("/verify"):
            return httpx.Response(200, json=gallery_remix["verification"])
        if method == "DELETE":
            return httpx.Response(200, json={"remix_id": "rmx_0123456789abcdef", "deleted": True})
        return httpx.Response(200, json=gallery_remix)

    # Trend & idea research / Intel (VS-09-008)
    if path.startswith("/v1/intel/"):
        intel_report = {
            "id": "11111111-1111-4111-8111-111111111111",
            "source_provider": "youtube_data_api_v3",
            "source_license": "official_api",
            "queries": ["woodworking tips"],
            "quota_units_used": 100,
            "suggestions": [],
            "candidates": [],
            "created_at": "2026-11-11T00:00:00Z",
        }
        if path == "/v1/intel/trends":
            return httpx.Response(
                201 if method == "POST" else 200, json=intel_report if method == "POST" else [intel_report]
            )
        if path.startswith("/v1/intel/trends/"):
            return httpx.Response(204) if method == "DELETE" else httpx.Response(200, json=intel_report)
        if path == "/v1/intel/outliers":
            return httpx.Response(
                201 if method == "POST" else 200, json=intel_report if method == "POST" else [intel_report]
            )
        if path.startswith("/v1/intel/outliers/"):
            return httpx.Response(204) if method == "DELETE" else httpx.Response(200, json=intel_report)
        if path == "/v1/intel/reference":
            return httpx.Response(
                200,
                json={
                    "video_id": "dQw4w9WgXcQ",
                    "title": "Sample Reference",
                    "channel_title": "Workshop",
                    "views": 120000,
                    "duration_s": 180,
                    "quota_units_used": 1,
                    "chapters": [],
                },
            )
        if path == "/v1/intel/quota":
            return httpx.Response(
                200,
                json={
                    "utc_day": "2026-11-11",
                    "key_source": "tenant",
                    "units_used": 10,
                    "units_reserved": 0,
                    "units_left": 990,
                    "daily_limit": 1000,
                },
            )
        if path == "/v1/intel/youtube-key":
            return httpx.Response(204)
        profile_out = {
            "id": "11111111-1111-4111-8111-111111111111",
            "provenance": "reference-analysis-only",
            "profile": {
                "duration_s": 6.0,
                "width": 160,
                "height": 90,
                "fps": 10.0,
                "word_count": 18,
                "wpm": 180.0,
                "chapter_count": 2,
                "chapter_lengths_s": [3.0, 3.0],
                "cut_times_s": [2.0, 4.0],
                "cuts_per_min": 20.0,
                "shot_lengths": {"median": 2.0, "mean": 2.0, "p10": 2.0, "p90": 2.0, "count": 3},
                "scene_threshold": 0.3,
            },
        }
        format_out = {
            "id": "11111111-1111-4111-8111-111111111111",
            "reference_profile_id": "11111111-1111-4111-8111-111111111111",
            "created_at": "2026-11-11T00:00:00Z",
            "provenance": "reference-analysis-only",
            "profile": {
                "hook_pattern": "Direct question",
                "section_beats": [{"beat": "Body", "runtime_pct": 100.0}],
                "retention_devices": [],
                "tone_voice_notes": "Calm",
                "cta": None,
                "wpm_target": 180.0,
                "visual_recipe": {
                    "palette_hexes": [],
                    "character_description": None,
                    "scene_types": [],
                    "on_screen_text_density": None,
                },
            },
        }
        if path == "/v1/intel/reference-profiles":
            if method == "POST":
                return httpx.Response(
                    202,
                    json={
                        "id": "11111111-1111-4111-8111-111111111111",
                        "status": "queued",
                        "kind": "reference_profile",
                    },
                )
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "11111111-1111-4111-8111-111111111111",
                        "created_at": "2026-11-11T00:00:00Z",
                        "media_ms": 6000,
                        "wpm": 180.0,
                        "cuts_per_min": 20.0,
                    }
                ],
            )
        if path.startswith("/v1/intel/reference-profiles/"):
            return httpx.Response(204) if method == "DELETE" else httpx.Response(200, json=profile_out)
        if path == "/v1/intel/format-profiles":
            if method == "POST":
                return httpx.Response(201, json=format_out)
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "11111111-1111-4111-8111-111111111111",
                        "reference_profile_id": "11111111-1111-4111-8111-111111111111",
                        "created_at": "2026-11-11T00:00:00Z",
                        "hook_pattern": "Direct question",
                    }
                ],
            )
        if path.startswith("/v1/intel/format-profiles/"):
            return httpx.Response(200, json=format_out)
        if path == "/v1/intel/topic-demand":
            return httpx.Response(
                200,
                json=[
                    {
                        "topic": "joinery",
                        "demand": 65.0,
                        "slope": 0.2,
                        "buckets": 12,
                        "granularity": "weekly",
                        "stale": False,
                    }
                ],
            )
        if path == "/v1/intel/niche":
            return httpx.Response(200, json=[{"topic": "hand tool joinery", "score": 80.0}])

    # Talking AI avatar presenters (VS-10-004)
    if path == "/v1/avatars/stock":
        return httpx.Response(
            200,
            json=[
                {
                    "id": "aria-studio",
                    "kind": "stock",
                    "name": "Aria",
                    "role": "Tech & Product Presenter",
                    "default_voice": "af_bella",
                    "license": "Apache-2.0",
                    "commercial_output_allowed": True,
                }
            ],
        )
    if path.startswith("/v1/avatars/stock/"):
        return httpx.Response(
            200,
            json={
                "id": "aria-studio",
                "kind": "stock",
                "name": "Aria",
                "role": "Tech & Product Presenter",
                "default_voice": "af_bella",
                "license": "Apache-2.0",
                "commercial_output_allowed": True,
            },
        )
    if path == "/v1/avatars/providers":
        return httpx.Response(
            200,
            json=[
                {
                    "id": "native_lipsync",
                    "license": "Apache-2.0",
                    "commercial_output_allowed": True,
                    "configured": True,
                    "approved_for_live_calls": True,
                }
            ],
        )
    if path.startswith("/v1/avatars/providers/"):
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={
                "id": "musetalk_http",
                "license": "MIT",
                "commercial_output_allowed": True,
                "configured": True,
                "approved_for_live_calls": True,
            },
        )
    if path == "/v1/avatars/custom":
        if method == "POST":
            return httpx.Response(
                201,
                json={"id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "name": "Alex", "style_preset": "studio_neutral"},
            )
        return httpx.Response(
            200,
            json=[{"id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "name": "Alex", "style_preset": "studio_neutral"}],
        )
    if path.startswith("/v1/avatars/custom/"):
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={"id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "name": "Alex", "style_preset": "studio_neutral"},
        )
    if path == "/v1/avatars/scenes":
        if method == "POST":
            return httpx.Response(
                201,
                json={
                    "id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                    "avatar_id": "aria-studio",
                    "title": "Launch",
                    "lipsync_provider": "native_lipsync",
                    "status": "draft",
                },
            )
        return httpx.Response(
            200,
            json=[
                {
                    "id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                    "avatar_id": "aria-studio",
                    "title": "Launch",
                    "lipsync_provider": "native_lipsync",
                    "status": "draft",
                }
            ],
        )
    if path.endswith("/disclosure") and path.startswith("/v1/avatars/scenes/"):
        return httpx.Response(
            200,
            json={
                "scene_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                "ai_generated": True,
                "disclosure": {"ai_generated": True},
                "provenance": {"provenance_sha256": "a" * 64},
            },
        )
    if path.endswith("/render") and path.startswith("/v1/avatars/scenes/"):
        return httpx.Response(
            200,
            json={
                "scene": {"id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "status": "rendered"},
                "job_id": None,
                "probe": {"width": 1080, "height": 1920},
                "artifacts": ["output.mp4"],
            },
        )
    if "/artifacts/" in path and path.startswith("/v1/avatars/scenes/"):
        return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 16)
    if path.startswith("/v1/avatars/scenes/"):
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={
                "id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                "avatar_id": "aria-studio",
                "title": "Launch",
                "lipsync_provider": "native_lipsync",
                "status": "draft",
            },
        )

    if path == "/v1/link-imports" or path.startswith("/v1/link-imports/"):
        li_item = {
            "id": "11111111-1111-4111-8111-111111111111",
            "job_id": "22222222-2222-4222-8222-222222222222",
            "upload_id": "33333333-3333-4333-8333-333333333333",
            "project_id": None,
            "platform": "youtube",
            "source_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "external_video_id": "dQw4w9WgXcQ",
            "source_title": "Owner Demo",
            "source_author": "Creator",
            "filename": "youtube_dQw4w9WgXcQ.mp4",
            "downloader": "yt-dlp",
            "rights_attested": True,
            "rights_statement": "I own the copyright to this video and authorize Video Studio to import it.",
            "license_basis": "owner",
            "attested_by": "creator@example.com",
            "attested_at": "2026-12-13T00:00:00Z",
            "attribution": None,
            "provenance": {"source": "link_import:youtube", "rights_attested": True},
            "status": "succeeded",
            "error": None,
            "size_bytes": 12345,
            "duration_ms": 4000,
            "width": 1080,
            "height": 1920,
            "sha256": "a" * 64,
            "created_at": "2026-12-13T00:00:00Z",
            "completed_at": "2026-12-13T00:00:05Z",
        }
        if path == "/v1/link-imports/platforms":
            return httpx.Response(
                200,
                json={
                    "platforms": [
                        {
                            "id": "youtube",
                            "label": "YouTube",
                            "hosts": ["youtube.com"],
                            "downloader": "yt-dlp",
                            "requires_rights_attestation": True,
                            "drm_circumvention_allowed": False,
                            "notes": "ok",
                        }
                    ],
                    "license_bases": ["owner", "authorized-license", "public-domain", "creative-commons"],
                    "rights_attestation_required": True,
                    "drm_circumvention_allowed": False,
                    "ssrf_guard_enabled": True,
                    "limits": {"plan": "pro", "max_video_bytes": 536870912, "max_video_seconds": 600},
                },
            )
        if path == "/v1/link-imports/inspect":
            return httpx.Response(
                200,
                json={
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "platform": "youtube",
                    "downloader": "yt-dlp",
                    "external_video_id": "dQw4w9WgXcQ",
                    "ssrf_checked": True,
                    "rights_attestation_required": True,
                    "drm_circumvention_allowed": False,
                    "limits": {"plan": "pro", "max_video_bytes": 536870912, "max_video_seconds": 600},
                },
            )
        if path == "/v1/link-imports":
            return httpx.Response(202 if method == "POST" else 200, json=li_item if method == "POST" else [li_item])
        if path.endswith("/provenance"):
            return httpx.Response(
                200,
                json={
                    "link_import_id": li_item["id"],
                    "upload_id": li_item["upload_id"],
                    "platform": "youtube",
                    "source_url": li_item["source_url"],
                    "external_video_id": "dQw4w9WgXcQ",
                    "source_title": "Owner Demo",
                    "source_author": "Creator",
                    "downloader": "yt-dlp",
                    "drm_checked": True,
                    "rights_attested": True,
                    "rights_statement": li_item["rights_statement"],
                    "license_basis": "owner",
                    "attested_by": "creator@example.com",
                    "attested_at": "2026-12-13T00:00:00Z",
                    "attribution": None,
                    "sha256": "a" * 64,
                    "size_bytes": 12345,
                    "duration_ms": 4000,
                    "provenance": li_item["provenance"],
                },
            )
        if path.endswith("/caption"):
            return httpx.Response(
                202,
                json={
                    "id": "44444444-4444-4444-8444-444444444444",
                    "topic": "Uploaded video",
                    "template": "bold",
                    "status": "queued",
                    "progress": 0.0,
                    "source_upload_id": li_item["upload_id"],
                },
            )
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=li_item)

    if path == "/v1/schemas/storyboard/1":
        return httpx.Response(
            200, json={"$schema": "https://json-schema.org/draft/2020-12/schema", "schema_version": "1"}
        )

    if path == "/v1/storyboards" or path.startswith("/v1/storyboards/"):
        sb_id = "11111111-1111-4111-8111-111111111111"
        sb_obj = {
            "id": sb_id,
            "title": "Solis Mini Launch",
            "schema_version": "1",
            "status": "approved",
            "revision": 1,
            "content_hash": "a" * 64,
            "approved": True,
            "approved_content_hash": "a" * 64,
            "approved_at": "2026-12-13T00:00:00Z",
            "approved_by": "tenant",
            "approval_notes": "ok",
            "latest_render_job_id": None,
            "storyboard": {
                "schema_version": "1",
                "title": "Solis Mini Launch",
                "canvas": [1080, 1920],
                "fps": 30,
                "target_duration_ms": 4000,
                "scenes": [],
            },
            "compiled_render_spec": None,
            "created_at": "2026-12-13T00:00:00Z",
            "updated_at": "2026-12-13T00:00:00Z",
        }
        if path == "/v1/storyboards":
            return httpx.Response(201 if method == "POST" else 200, json=sb_obj if method == "POST" else [sb_obj])
        if path in ("/v1/storyboards/draft", "/v1/storyboards/import"):
            return httpx.Response(201, json=sb_obj)
        if path == "/v1/storyboards/validate" or path.endswith("/validate"):
            return httpx.Response(200, json={"valid": True, "schema_version": "1", "errors": [], "warnings": []})
        if path.endswith("/approve"):
            return httpx.Response(200, json=sb_obj)
        if path.endswith("/compile"):
            return httpx.Response(
                200,
                json={
                    "storyboard_id": sb_id,
                    "revision": 1,
                    "content_hash": "a" * 64,
                    "render_spec": {"schema_version": "1", "tracks": []},
                    "render_spec_valid": True,
                    "warnings": [],
                },
            )
        if path.endswith("/render"):
            return httpx.Response(
                202,
                json={"storyboard_id": sb_id, "revision": 1, "content_hash": "a" * 64, "render_job": job_obj},
            )
        if path.endswith("/export"):
            return httpx.Response(200, text="# Solis Mini Launch\n\n| Scene ID | Timecode |\n| --- | --- |\n")
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=sb_obj)

    # Researched script mode (VS-15-004)
    if path.startswith("/v1/researched-scripts"):
        run_id = "11111111-1111-4111-8111-111111111111"
        run_item = {
            "id": run_id,
            "topic": "Why loss aversion shapes choices",
            "domain": "general",
            "status": "passed",
            "title": "Loss Aversion Explained",
            "error": None,
            "claims_count": 3,
            "sources_count": 2,
            "rubric_score": 9.2,
            "job_id": None,
            "created_at": "2026-12-13T00:00:00Z",
            "updated_at": "2026-12-13T00:00:00Z",
            "outline": None,
            "fact_sheet": {"domain": "general", "claims": [], "sources": {}},
            "script": {"title": "Loss Aversion Explained", "sentences": []},
            "verification": {"passed": True},
            "citations": [],
            "rubric": {
                "passed": True,
                "overall_score": 9.2,
                "threshold": 7.0,
                "dimensions": {"named_study_placement": 9.5},
                "chapters": [],
                "problems": [],
                "feedback": "",
                "judge_used": False,
            },
        }
        if path == "/v1/researched-scripts/generate":
            return httpx.Response(201, json=run_item)
        if path == "/v1/researched-scripts/rubric":
            return httpx.Response(200, json=run_item["rubric"])
        if path == "/v1/researched-scripts" and method == "GET":
            return httpx.Response(200, json=[run_item])
        if path.endswith("/render") and method == "POST":
            return httpx.Response(202, json={"id": job_obj["id"], "status": "queued", "template": "bold"})
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=run_item)
        envelope = {
            "format": "illustrated-explainer",
            "programmatic_min_usd": 5.0,
            "programmatic_max_usd": 25.0,
            "generative_min_usd": 40.0,
            "generative_max_usd": 120.0,
            "preferred_mode": "programmatic",
            "max_budget_usd": 100.0,
            "updated_at": "2026-11-11T00:00:00Z",
        }
        opp_report = {
            "id": "11111111-1111-4111-8111-111111111111",
            "created_at": "2026-11-11T00:00:00Z",
            "generated_at": "2026-11-11T00:00:00Z",
            "channel_id": None,
            "provider": "offline",
            "input_hash": "a" * 64,
            "ranked": [],
            "unranked": [],
        }
        opp_summary = {
            "id": "11111111-1111-4111-8111-111111111111",
            "created_at": "2026-11-11T00:00:00Z",
            "channel_id": None,
            "provider": "offline",
            "input_hash": "a" * 64,
            "ranked_count": 0,
            "unranked_count": 0,
        }
        if path == "/v1/intel/format-envelopes":
            return httpx.Response(200, json=[envelope])
        if path.startswith("/v1/intel/format-envelopes/"):
            return httpx.Response(204) if method == "DELETE" else httpx.Response(200, json=envelope)
        if path == "/v1/intel/opportunities/rank":
            return httpx.Response(201, json=opp_report)
        if path == "/v1/intel/opportunities":
            return httpx.Response(200, json=[opp_summary])
        if path.startswith("/v1/intel/opportunities/"):
            return httpx.Response(204) if method == "DELETE" else httpx.Response(200, json=opp_report)

    # Fallback for any other JSON route
    # Voice Studio (VS-10-006)
    vs_voice = {
        "id": "11111111-1111-4111-8111-111111111111",
        "voice_id": "custom:11111111-1111-4111-8111-111111111111",
        "kind": "designed",
        "name": "Warm Narrator",
        "description": "Warm calm narrator",
        "language": "en-us",
        "model_id": "kokoro-design",
        "model_license": "Apache-2.0",
        "commercial_use_permitted": True,
        "tenant_private": True,
        "watermark_id": "wm_0123456789abcdef01234567",
        "preview_url": "/v1/voice-studio/voices/11111111-1111-4111-8111-111111111111/preview",
        "provenance": {"ai_generated": True},
        "created_at": "2026-12-13T00:00:00Z",
        "updated_at": "2026-12-13T00:00:00Z",
    }
    vs_change = {
        "id": "44444444-4444-4444-8444-444444444444",
        "source_upload_id": "22222222-2222-4222-8222-222222222222",
        "target_voice_id": "custom:11111111-1111-4111-8111-111111111111",
        "model_id": "openvoice-v2",
        "model_license": "MIT",
        "source_kind": "audio",
        "output_format": "wav",
        "output_sha256": "b" * 64,
        "duration_ms": 1500,
        "watermark_id": "wm_fedcba9876543210fedcba98",
        "output_url": "/v1/voice-studio/changes/44444444-4444-4444-8444-444444444444/output",
        "consent_attestation": {"attested": True},
        "provenance": {"ai_generated": True},
        "created_at": "2026-12-13T00:00:00Z",
    }
    if path == "/v1/voice-studio/models":
        return httpx.Response(200, json={"models": [], "blocked_non_commercial_models": {"xtts-v2": "CPML"}})
    if path == "/v1/voice-studio/consent-phrase":
        return httpx.Response(
            200,
            json={
                "phrase_id": "vc-consent-0123456789abcdef",
                "phrase_text": "I authorize Video Studio to clone my voice.",
                "speaker_name": "Alex",
                "policy": "Self-only",
                "min_recording_ms": 1000,
                "max_recording_ms": 60000,
            },
        )
    if path == "/v1/voice-studio/voices":
        return httpx.Response(200, json=[vs_voice])
    if path in ("/v1/voice-studio/voices/clone", "/v1/voice-studio/voices/design"):
        return httpx.Response(201, json=vs_voice)
    if path.startswith("/v1/voice-studio/voices/") and path.endswith("/preview"):
        return httpx.Response(200, content=b"RIFF\x24\x00\x00\x00WAVEfmt ", headers={"content-type": "audio/wav"})
    if path.startswith("/v1/voice-studio/voices/") and path.endswith("/synthesize"):
        return httpx.Response(
            200,
            json={
                "voice_id": vs_voice["voice_id"],
                "duration_ms": 1200,
                "size_bytes": 12,
                "sha256": "a" * 64,
                "watermark_id": vs_voice["watermark_id"],
                "model_id": "kokoro-design",
                "model_license": "Apache-2.0",
                "ai_generated": True,
                "provenance": {"ai_generated": True},
                "audio_base64": "UklGRiQAAABXQVZFZm10IA==",
            },
        )
    if path.startswith("/v1/voice-studio/voices/"):
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=vs_voice)
    if path == "/v1/voice-studio/change":
        return httpx.Response(201, json=vs_change)
    if path == "/v1/voice-studio/changes":
        return httpx.Response(200, json=[vs_change])
    if path.startswith("/v1/voice-studio/changes/") and path.endswith("/output"):
        return httpx.Response(200, content=b"RIFF\x24\x00\x00\x00WAVEfmt ", headers={"content-type": "audio/wav"})
    if path.startswith("/v1/voice-studio/changes/"):
        if method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json=vs_change)
    # Long-form 16:9 jobs (VS-15-003)
    lf_job = {
        "id": "11111111-1111-4111-8111-111111111111",
        "topic": "Distributed worker queues explained",
        "template": "landscape-explainer",
        "kind": "longform",
        "status": "succeeded",
        "stage": None,
        "progress": 1.0,
        "detail": None,
        "attempts": 1,
        "error": None,
        "result": None,
        "orientation": "landscape",
        "aspect_ratio": "16:9",
        "canvas": [1920, 1080],
        "mode": "pipeline",
        "effective_max_duration_s": 600,
        "target_duration_s": 240,
        "decision_ref": "docs/DECISIONS.md",
    }
    if path == "/v1/longform/policy":
        return httpx.Response(
            200,
            json={
                "plan": "pro",
                "longform_allowed": True,
                "max_video_seconds": 600,
                "shorts_max_seconds": 180,
                "monthly_render_seconds": 6000,
                "render_seconds_used": 120,
                "render_seconds_remaining": 5880,
                "max_concurrent_jobs": 3,
                "jobs_running": 0,
                "supported_orientations": ["9:16", "16:9"],
                "decision_ref": "docs/DECISIONS.md",
            },
        )
    if path == "/v1/longform/templates":
        return httpx.Response(
            200,
            json=[
                {
                    "id": "landscape-explainer",
                    "name": "Landscape Explainer (16:9)",
                    "origin": "longform_builtin",
                    "aspect_ratio": "16:9",
                    "canvas": [1920, 1080],
                    "effective_max_duration_s": 600,
                    "allowed_on_plan": True,
                }
            ],
        )
    if path == "/v1/longform/validate":
        return httpx.Response(
            200,
            json={
                "valid": True,
                "allowed": True,
                "template": "landscape-explainer",
                "orientation": "landscape",
                "aspect_ratio": "16:9",
                "canvas": [1920, 1080],
                "effective_max_duration_s": 600,
                "estimated_duration_s": 240,
                "quota": {"allowed": True},
                "errors": [],
            },
        )
    if path == "/v1/longform/jobs":
        return httpx.Response(202 if method == "POST" else 200, json=lf_job if method == "POST" else [lf_job])
    if path.startswith("/v1/longform/jobs/"):
        if path.endswith("/cancel"):
            return httpx.Response(200, json={**lf_job, "status": "cancelled"})
        if path.endswith("/verify"):
            return httpx.Response(
                200,
                json={"ok": True, "width": 1920, "height": 1080, "orientation": "landscape", "aspect_ratio": "16:9"},
            )
        if "/files/" in path:
            return httpx.Response(200, content=b"FAKE_MP4_BYTES", headers={"content-type": "video/mp4"})
        return httpx.Response(200, json=lf_job)
    # Custom self-avatars (VS-10-005)
    sa_obj = {
        "id": "11111111-1111-4111-8111-111111111111",
        "name": "Alex Studio Self",
        "description": "Account holder avatar",
        "account_holder_name": "Alex Rivera",
        "source_video_sha256": "a" * 64,
        "source_video_duration_ms": 3200,
        "source_video_width": 640,
        "source_video_height": 640,
        "portrait_sha256": "b" * 64,
        "consent_recording_sha256": "c" * 64,
        "consent_recording_duration_ms": 2400,
        "consent_method": "recorded_audio_statement",
        "consent_recorded": True,
        "default_voice": "af_bella",
        "voice_consent_recorded": False,
        "style_preset": "studio_clean",
        "watermark_text": "AI-GENERATED SELF-AVATAR",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    sa_render = {
        "id": "22222222-2222-4222-8222-222222222222",
        "avatar_id": sa_obj["id"],
        "title": "Weekly Update",
        "script": "Hello from my custom self avatar.",
        "voice": "af_bella",
        "voice_consent_recorded": False,
        "speed": 1.0,
        "lipsync_provider": "native_self_lipsync",
        "lipsync_license": "Apache-2.0",
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "background_color": "#111827",
        "caption_style": "clean",
        "watermark_text": "AI-GENERATED SELF-AVATAR",
        "status": "succeeded",
        "output_sha256": "d" * 64,
        "duration_ms": 2500,
        "disclosure": {"ai_generated": True},
        "provenance": {"schema_version": "1.0", "lipsync_license": "Apache-2.0"},
        "artifacts": {
            "output.mp4": (
                f"/v1/self-avatars/{sa_obj['id']}/renders/22222222-2222-4222-8222-222222222222/artifacts/output.mp4"
            ),
        },
        "error": None,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    if path == "/v1/self-avatars/consent-template":
        return httpx.Response(200, json={"self_only": True, "deletion_on_request": True})
    if path == "/v1/self-avatars":
        return httpx.Response(201 if method == "POST" else 200, json=sa_obj if method == "POST" else [sa_obj])
    if path.startswith("/v1/self-avatars/"):
        if path.endswith("/consent"):
            return httpx.Response(200, json={"avatar_id": sa_obj["id"], "consent_method": "recorded_audio_statement"})
        if "/media/" in path:
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nfake", headers={"content-type": "image/png"})
        if "/artifacts/" in path:
            return httpx.Response(200, content=b"FAKE_MP4_BYTES", headers={"content-type": "video/mp4"})
        if path.endswith("/provenance"):
            return httpx.Response(
                200, json={"render_id": sa_render["id"], "avatar_id": sa_obj["id"], "ai_generated": True}
            )
        if path.endswith("/renders"):
            return httpx.Response(201 if method == "POST" else 200, json=sa_render if method == "POST" else [sa_render])
        if "/renders/" in path:
            if method == "DELETE":
                return httpx.Response(
                    200, json={"deleted": True, "avatar_id": sa_obj["id"], "render_id": sa_render["id"]}
                )
            return httpx.Response(200, json=sa_render)
        if method == "DELETE":
            return httpx.Response(200, json={"deleted": True, "avatar_id": sa_obj["id"]})
        return httpx.Response(200, json=sa_obj)
    return httpx.Response(200, json={"ok": True, "path": path})


def _collect_leaf_commands(parser: argparse.ArgumentParser) -> set[str]:
    out: set[str] = set()
    seen_ids: set[int] = set()

    def walk(p: argparse.ArgumentParser, prefix: tuple[str, ...]) -> None:
        subs = [a for a in p._actions if isinstance(a, argparse._SubParsersAction)]
        if not subs:
            if prefix:
                out.add(" ".join(prefix))
            return
        for s in subs:
            for choice, subp in s.choices.items():
                if id(subp) in seen_ids:
                    continue
                seen_ids.add(id(subp))
                walk(subp, (*prefix, choice))

    walk(parser, ())
    return out


# (command_key, argv_builder(fixtures_dict))
# Every argv runs with `--json` and must emit EXACTLY ONE JSON document on stdout.
CH_ID = "55555555-5555-4555-8555-555555555555"
SWEEP_COMMANDS: list[tuple[str, Any]] = [
    ("login", lambda f: ["login", "--url", "https://api.example", "--key", "vs_test", "--json"]),
    ("make", lambda f: ["make", "How tides work", "--no-wait", "--json"]),
    ("caption", lambda f: ["caption", str(f["mp4"]), "--out", str(f["out"]), "--json"]),
    ("batch", lambda f: ["batch", str(f["topics"]), "--no-wait", "--json"]),
    ("clips", lambda f: ["clips", str(f["srt"]), "--json"]),
    ("export", lambda f: ["export", "j1", "--preset", "landscape", "--no-wait", "--json"]),
    ("exports capabilities", lambda f: ["exports", "capabilities", "--json"]),
    (
        "exports create",
        lambda f: ["exports", "create", "j1", "--preset", "portrait45", "--fps", "60", "--gif", "--no-wait", "--json"],
    ),
    ("exports files", lambda f: ["exports", "files", "j1", "--json"]),
    ("experiment create", lambda f: ["experiment", "create", "Tides", "--templates", "bold,minimal", "--json"]),
    (
        "experiment record",
        lambda f: [
            "experiment",
            "record",
            "e1",
            "--variant",
            "A",
            "--impressions",
            "100",
            "--views",
            "50",
            "--likes",
            "5",
            "--watch-seconds",
            "120",
            "--json",
        ],
    ),
    ("experiment show", lambda f: ["experiment", "show", "e1", "--json"]),
    ("stats", lambda f: ["stats", "--json"]),
    ("recommend", lambda f: ["recommend", "--json"]),
    ("templates", lambda f: ["templates", "--json"]),
    (
        "templates from-url",
        lambda f: ["templates", "from-url", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "--json"],
    ),
    ("templates from-url-list", lambda f: ["templates", "from-url-list", "--json"]),
    (
        "templates from-url-status",
        lambda f: ["templates", "from-url-status", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "templates from-url-report",
        lambda f: ["templates", "from-url-report", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "templates from-url-edit",
        lambda f: ["templates", "from-url-edit", "11111111-1111-4111-8111-111111111111", "--name", "New", "--json"],
    ),
    (
        "templates from-url-save",
        lambda f: ["templates", "from-url-save", "11111111-1111-4111-8111-111111111111", "--id", "my-look", "--json"],
    ),
    (
        "templates from-url-rerun",
        lambda f: ["templates", "from-url-rerun", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "templates from-url-preview",
        lambda f: [
            "templates",
            "from-url-preview",
            "11111111-1111-4111-8111-111111111111",
            "--out",
            str(f["out"] / "style-preview.png"),
            "--json",
        ],
    ),
    (
        "templates from-url-delete",
        lambda f: ["templates", "from-url-delete", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    ("custom-templates list", lambda f: ["custom-templates", "list", "--json"]),
    ("custom-templates show", lambda f: ["custom-templates", "show", "solaris", "--json"]),
    (
        "custom-templates create",
        lambda f: ["custom-templates", "create", "solaris", "--name", "Solaris", "--description", "Custom", "--json"],
    ),
    ("custom-templates update", lambda f: ["custom-templates", "update", "solaris", "--name", "Solaris2", "--json"]),
    ("custom-templates delete", lambda f: ["custom-templates", "delete", "solaris", "--yes", "--json"]),
    (
        "custom-templates preview",
        lambda f: ["custom-templates", "preview", "solaris", "--out", str(f["out"] / "tpl.png"), "--json"],
    ),
    ("transitions", lambda f: ["transitions", "--json"]),
    ("voices", lambda f: ["voices", "--json"]),
    ("caption-styles", lambda f: ["caption-styles", "--json"]),
    ("fonts list", lambda f: ["fonts", "list", "--json"]),
    ("fonts upload", lambda f: ["fonts", "upload", str(f["ttf"]), "--license", "OFL", "--json"]),
    ("fonts delete", lambda f: ["fonts", "delete", "f1", "--json"]),
    ("fonts show", lambda f: ["fonts", "show", "f1", "--json"]),
    ("channels list", lambda f: ["channels", "list", "--json"]),
    ("channels show", lambda f: ["channels", "show", "c1", "--json"]),
    ("channels create", lambda f: ["channels", "create", "tides", "--json"]),
    ("channels edit", lambda f: ["channels", "edit", "c1", "--name", "Tides2", "--json"]),
    ("channels version", lambda f: ["channels", "version", "c1", "1", "--json"]),
    ("channels credential set", lambda f: ["channels", "credential", "set", "c1", "--file", str(f["cred"]), "--json"]),
    ("channels credential remove", lambda f: ["channels", "credential", "remove", "c1", "--yes", "--json"]),
    ("publications list", lambda f: ["publications", "list", "--json"]),
    ("publications create", lambda f: ["publications", "create", "j1", "--json"]),
    ("publications edit", lambda f: ["publications", "edit", "p1", "--title", "New", "--json"]),
    ("publications show", lambda f: ["publications", "show", "p1", "--json"]),
    ("publications submit", lambda f: ["publications", "submit", "p1", "--json"]),
    ("publications reconcile", lambda f: ["publications", "reconcile", "p1", "--json"]),
    ("publications approve", lambda f: ["publications", "approve", "p1", "--yes", "--json"]),
    ("publications cancel", lambda f: ["publications", "cancel", "p1", "--json"]),
    ("publications resolve", lambda f: ["publications", "resolve", "p1", "--confirmed-absent", "--json"]),
    ("social accounts list", lambda f: ["social", "accounts", "list", "--channel", CH_ID, "--json"]),
    (
        "social accounts show",
        lambda f: ["social", "accounts", "show", "--channel", CH_ID, "--platform", "tiktok", "--json"],
    ),
    (
        "social accounts connect",
        lambda f: [
            "social",
            "accounts",
            "connect",
            "--channel",
            CH_ID,
            "--platform",
            "tiktok",
            "--name",
            "creator",
            "--token-file",
            str(f["token"]),
            "--json",
        ],  # fmt: skip
    ),
    (
        "social accounts disconnect",
        lambda f: ["social", "accounts", "disconnect", "--channel", CH_ID, "--platform", "tiktok", "--yes", "--json"],
    ),
    ("social post create", lambda f: ["social", "post", "create", "j1", "--platform", "tiktok", "--json"]),
    ("social post list", lambda f: ["social", "post", "list", "--platform", "tiktok", "--json"]),
    ("social post show", lambda f: ["social", "post", "show", "p1", "--json"]),
    ("social post submit", lambda f: ["social", "post", "submit", "p1", "--json"]),
    ("social post approve", lambda f: ["social", "post", "approve", "p1", "--yes", "--json"]),
    ("social post cancel", lambda f: ["social", "post", "cancel", "p1", "--yes", "--json"]),
    (
        "social post schedule",
        lambda f: ["social", "post", "schedule", "p1", "--at", "2026-11-02T09:00:00-07:00", "--json"],
    ),
    ("post-analytics stats", lambda f: ["post-analytics", "stats", "--days", "14", "--json"]),
    (
        "post-analytics show",
        lambda f: ["post-analytics", "show", "33333333-3333-4333-8333-333333333333", "--json"],
    ),
    ("post-analytics sync", lambda f: ["post-analytics", "sync", "--dry-run", "--json"]),
    (
        "post-analytics bind",
        lambda f: [
            "post-analytics",
            "bind",
            "44444444-4444-4444-8444-444444444444",
            "--publication",
            "33333333-3333-4333-8333-333333333333",
            "--variant",
            "A",
            "--json",
        ],
    ),
    (
        "post-analytics list-experiment",
        lambda f: ["post-analytics", "list-experiment", "44444444-4444-4444-8444-444444444444", "--json"],
    ),
    (
        "post-analytics sync-experiment",
        lambda f: ["post-analytics", "sync-experiment", "44444444-4444-4444-8444-444444444444", "--dry-run", "--json"],
    ),
    ("youtube-analytics list", lambda f: ["youtube-analytics", "list", "--json"]),
    ("youtube-analytics summary", lambda f: ["youtube-analytics", "summary", "--json"]),
    (
        "youtube-analytics job",
        lambda f: ["youtube-analytics", "job", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "youtube-analytics show",
        lambda f: ["youtube-analytics", "show", "33333333-3333-4333-8333-333333333333", "--json"],
    ),
    ("youtube-analytics ingest", lambda f: ["youtube-analytics", "ingest", "--dry-run", "--json"]),
    ("youtube-analytics definitions", lambda f: ["youtube-analytics", "definitions", "--json"]),
    ("retention-timeline definitions", lambda f: ["retention-timeline", "definitions", "--json"]),
    ("retention-timeline format-specs list", lambda f: ["retention-timeline", "format-specs", "list", "--json"]),
    (
        "retention-timeline format-specs show",
        lambda f: ["retention-timeline", "format-specs", "show", "short", "--json"],
    ),
    (
        "retention-timeline format-specs set",
        lambda f: ["retention-timeline", "format-specs", "set", "short", "--hook-window-s", "3.0", "--json"],
    ),
    (
        "retention-timeline format-specs delete",
        lambda f: ["retention-timeline", "format-specs", "delete", "short", "--yes", "--json"],
    ),
    (
        "retention-timeline map",
        lambda f: [
            "retention-timeline",
            "map",
            "--external-video-id",
            "yt_short_01",
            "--format-key",
            "short",
            "--retention-unavailable",
            "--json",
        ],
    ),
    ("retention-timeline list", lambda f: ["retention-timeline", "list", "--json"]),
    (
        "retention-timeline show",
        lambda f: ["retention-timeline", "show", "44444444-4444-4444-8444-444444444444", "--json"],
    ),
    (
        "retention-timeline job",
        lambda f: ["retention-timeline", "job", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "retention-timeline delete",
        lambda f: ["retention-timeline", "delete", "44444444-4444-4444-8444-444444444444", "--yes", "--json"],
    ),
    ("watch", lambda f: ["watch", "j1", "--json"]),
    ("show", lambda f: ["show", "j1", "--out", str(f["out"]), "--json"]),
    ("jobs list", lambda f: ["jobs", "list", "--json"]),
    ("jobs show", lambda f: ["jobs", "show", "j1", "--json"]),
    ("jobs edit", lambda f: ["jobs", "edit", "j1", "--caption", "0=Updated", "--json"]),
    ("jobs translate", lambda f: ["jobs", "translate", "j1", "-l", "es", "--json"]),
    ("jobs events", lambda f: ["jobs", "events", "j1", "--json"]),
    ("purge", lambda f: ["purge", "j1", "--yes", "--json"]),
    ("cancel", lambda f: ["cancel", "j1", "--json"]),
    ("keys list", lambda f: ["keys", "list", "--json"]),
    ("keys create", lambda f: ["keys", "create", "--json"]),
    ("keys revoke", lambda f: ["keys", "revoke", "k1", "--yes", "--json"]),
    ("keys rotate", lambda f: ["keys", "rotate", "--yes", "--json"]),
    ("visuals", lambda f: ["visuals", "--json"]),
    ("fish-agent api-status", lambda f: ["fish-agent", "api-status", "--json"]),
    ("fish-agent session", lambda f: ["fish-agent", "session", "--json"]),
    ("fish-agent action", lambda f: ["fish-agent", "action", "list_jobs", "--json"]),
    ("fish-agent webhook-inbound", lambda f: ["fish-agent", "webhook-inbound", "--channel", "whatsapp", "--json"]),
    ("fish-agent webhook-events", lambda f: ["fish-agent", "webhook-events", "--event-type", "call.ended", "--json"]),
    ("fish-agent preview-page", lambda f: ["fish-agent", "preview-page", "--json"]),
    ("fish-agent preview-session", lambda f: ["fish-agent", "preview-session", "--json"]),
    ("fish-agent preview-feed", lambda f: ["fish-agent", "preview-feed", "--json"]),
    ("assets list", lambda f: ["assets", "list", "--json"]),
    ("assets upload", lambda f: ["assets", "upload", str(f["mp4"]), "--json"]),
    ("assets delete", lambda f: ["assets", "delete", "clip.mp4", "--yes", "--json"]),
    ("drafts create", lambda f: ["drafts", "create", "Ocean tides", "--json"]),
    ("drafts list", lambda f: ["drafts", "list", "--json"]),
    ("drafts show", lambda f: ["drafts", "show", "d1", "--json"]),
    ("drafts edit", lambda f: ["drafts", "edit", "d1", "--title", "New Title", "--json"]),
    ("drafts delete", lambda f: ["drafts", "delete", "d1", "--yes", "--json"]),
    ("drafts render", lambda f: ["drafts", "render", "d1", "--json"]),
    ("dialogues voices", lambda f: ["dialogues", "voices", "--json"]),
    ("dialogues create", lambda f: ["dialogues", "create", "Ocean tides", "--json"]),
    ("dialogues list", lambda f: ["dialogues", "list", "--json"]),
    ("dialogues show", lambda f: ["dialogues", "show", "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "--json"]),
    (
        "dialogues edit",
        lambda f: ["dialogues", "edit", "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "--title", "New Title", "--json"],
    ),
    ("dialogues delete", lambda f: ["dialogues", "delete", "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "--yes", "--json"]),
    (
        "dialogues render",
        lambda f: ["dialogues", "render", "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "--no-wait", "--json"],
    ),
    ("uploads list", lambda f: ["uploads", "list", "--json"]),
    ("uploads show", lambda f: ["uploads", "show", "u1", "--json"]),
    ("uploads add", lambda f: ["uploads", "add", str(f["wav"]), "--json"]),
    ("uploads put", lambda f: ["uploads", "put", "https://api.example/signed-put", str(f["wav"]), "--json"]),
    ("uploads delete", lambda f: ["uploads", "delete", "u1", "--yes", "--json"]),
    ("webhooks secret create", lambda f: ["webhooks", "secret", "create", "--yes", "--json"]),
    ("webhooks secret show", lambda f: ["webhooks", "secret", "show", "--json"]),
    ("webhooks status", lambda f: ["webhooks", "status", "j1", "--json"]),
    ("account", lambda f: ["account", "--json"]),
    ("account spend", lambda f: ["account", "spend", "--json"]),
    ("doctor", lambda f: ["doctor", "--json"]),
    ("ask", lambda f: ["ask", "--once", "--json", "say hi"]),
    ("agent status", lambda f: ["agent", "status", "--json"]),
    ("agent tools", lambda f: ["agent", "tools", "--json"]),
    ("agent costs", lambda f: ["agent", "costs", "--json"]),
    ("agent conversations list", lambda f: ["agent", "conversations", "list", "--json"]),
    ("agent conversations create", lambda f: ["agent", "conversations", "create", "--json"]),
    ("agent conversations show", lambda f: ["agent", "conversations", "show", "c1", "--json"]),
    ("agent send", lambda f: ["agent", "send", "c1", "hello", "--no-wait", "--json"]),
    ("agent events", lambda f: ["agent", "events", "c1", "--json"]),
    ("agent actions", lambda f: ["agent", "actions", "c1", "--json"]),
    ("agent trace", lambda f: ["agent", "trace", "c1", "--json"]),
    ("agent runs list", lambda f: ["agent", "runs", "list", "c1", "--json"]),
    ("agent runs show", lambda f: ["agent", "runs", "show", "c1", "r1", "--json"]),
    ("agent runs cancel", lambda f: ["agent", "runs", "cancel", "c1", "r1", "--json"]),
    ("agent interrupt", lambda f: ["agent", "interrupt", "c1", "r1", "--json"]),
    ("agent steer", lambda f: ["agent", "steer", "c1", "r1", "shorter", "--json"]),
    ("agent answer", lambda f: ["agent", "answer", "c1", "r1", "--approve", "--no-wait", "--json"]),
    ("agent outcomes list", lambda f: ["agent", "outcomes", "list", "c1", "--json"]),
    ("agent outcomes cancel", lambda f: ["agent", "outcomes", "cancel", "c1", "o1", "--json"]),
    ("agent grants list", lambda f: ["agent", "grants", "list", "c1", "--json"]),
    ("agent grants set", lambda f: ["agent", "grants", "set", "c1", "list_jobs", "--json"]),
    ("agent tool-modes list", lambda f: ["agent", "tool-modes", "list", "c1", "--json"]),
    ("agent tool-modes set", lambda f: ["agent", "tool-modes", "set", "c1", "create_job=ask", "--json"]),
    ("agent memory list", lambda f: ["agent", "memory", "list", "--json"]),
    ("agent memory add", lambda f: ["agent", "memory", "add", "prefer calm", "--json"]),
    ("agent memory delete", lambda f: ["agent", "memory", "delete", "n1", "--yes", "--json"]),
    ("agent schedules list", lambda f: ["agent", "schedules", "list", "--json"]),
    ("agent schedules show", lambda f: ["agent", "schedules", "show", "s1", "--json"]),
    (
        "agent schedules create",
        lambda f: [
            "agent",
            "schedules",
            "create",
            "--name",
            "Daily",
            "--prompt",
            "Make video",
            "--cron",
            "0 9 * * *",
            "--json",
        ],
    ),
    ("agent schedules pause", lambda f: ["agent", "schedules", "pause", "s1", "--json"]),
    ("agent schedules resume", lambda f: ["agent", "schedules", "resume", "s1", "--json"]),
    ("agent schedules delete", lambda f: ["agent", "schedules", "delete", "s1", "--yes", "--json"]),
    ("agent schedules occurrences", lambda f: ["agent", "schedules", "occurrences", "s1", "--json"]),
    ("agent alerts list", lambda f: ["agent", "alerts", "list", "--json"]),
    ("agent alerts read", lambda f: ["agent", "alerts", "read", "a1", "--json"]),
    ("commissioning run", lambda f: ["commissioning", "run", "--channel", "c1", "--json"]),
    ("commissioning list", lambda f: ["commissioning", "list", "--json"]),
    ("commissioning show", lambda f: ["commissioning", "show", "comm-1", "--json"]),
    (
        "commissioning revise",
        lambda f: [
            "commissioning",
            "revise",
            "comm-1",
            "--revision",
            "1",
            "--hash",
            "h" * 64,
            "--title",
            "New",
            "--json",
        ],
    ),
    ("commissioning submit", lambda f: ["commissioning", "submit", "comm-1", "--revision", "1", "--json"]),
    (
        "commissioning decide",
        lambda f: ["commissioning", "decide", "approve", "comm-1", "--revision", "1", "--hash", "h" * 64, "--json"],
    ),
    (
        "commissioning approve",
        lambda f: ["commissioning", "approve", "comm-1", "--revision", "1", "--hash", "h" * 64, "--json"],
    ),
    (
        "commissioning reject",
        lambda f: ["commissioning", "reject", "comm-1", "--revision", "1", "--hash", "h" * 64, "--json"],
    ),
    ("commissioning brief", lambda f: ["commissioning", "brief", "comm-1", "--json"]),
    (
        "commissioning dispatch",
        lambda f: [
            "commissioning",
            "dispatch",
            "comm-1",
            "--brief-hash",
            "h" * 64,
            "--idempotency-key",
            "ik1",
            "--json",
        ],
    ),
    ("commissioning receipt", lambda f: ["commissioning", "receipt", "rcpt-1", "--json"]),
    ("styles show", lambda f: ["styles", "show", "t1", "--json"]),
    ("styles make-like", lambda f: ["styles", "make-like", "t1", "--topic", "tides", "--json"]),
    ("record import", lambda f: ["record", "import", str(f["mp4"]), "--json"]),
    ("production styles", lambda f: ["production", "styles", "--json"]),
    (
        "creative remote render",
        lambda f: ["creative", "remote", "render", str(f["json_obj"]), "--idempotency-key", "ik1", "--json"],
    ),
    (
        "creative remote batch",
        lambda f: ["creative", "remote", "batch", str(f["json_obj"]), "--idempotency-key", "ik2", "--json"],
    ),
    ("creative remote estimate", lambda f: ["creative", "remote", "estimate", str(f["json_obj"]), "--json"]),
    ("creative remote upload", lambda f: ["creative", "remote", "upload", str(f["json_obj"]), "--json"]),
    (
        "creative remote resolve",
        lambda f: ["creative", "remote", "resolve", "lib1", "des1", "1", "--sha256", "a" * 64, "--json"],
    ),
    ("creative remote elements", lambda f: ["creative", "remote", "elements", "--json"]),
    ("creative remote element", lambda f: ["creative", "remote", "element", "lib1", "des1", "1", "--json"]),
    ("creative remote batches", lambda f: ["creative", "remote", "batches", "--json"]),
    ("creative remote status", lambda f: ["creative", "remote", "status", "b1", "--json"]),
    ("creative remote cancel", lambda f: ["creative", "remote", "cancel", "b1", "--json"]),
    ("studio projects list", lambda f: ["studio", "projects", "list", "--json"]),
    (
        "studio projects create",
        lambda f: ["studio", "projects", "create", "--upload-id", "u1", "--name", "Demo", "--json"],
    ),
    ("studio projects show", lambda f: ["studio", "projects", "show", "p1", "--json"]),
    ("studio projects update", lambda f: ["studio", "projects", "update", "p1", "--name", "Demo2", "--json"]),
    ("studio projects delete", lambda f: ["studio", "projects", "delete", "p1", "--yes", "--json"]),
    ("studio folders list", lambda f: ["studio", "folders", "list", "--json"]),
    ("studio folders show", lambda f: ["studio", "folders", "show", "f1", "--json"]),
    ("studio media add", lambda f: ["studio", "media", "add", str(f["mp4"]), "--json"]),
    ("studio media import", lambda f: ["studio", "media", "import", "https://cdn.example/a.mp4", "--json"]),
    ("studio media list", lambda f: ["studio", "media", "list", "--json"]),
    ("studio media source", lambda f: ["studio", "media", "source", "p1", "a1", "--json"]),
    ("studio transcribe", lambda f: ["studio", "transcribe", "p1", "--json"]),
    ("studio transcript show", lambda f: ["studio", "transcript", "show", "p1", "--json"]),
    ("studio transcript export", lambda f: ["studio", "transcript", "export", "p1", "--json"]),
    ("studio edits apply", lambda f: ["studio", "edits", "apply", "p1", "--remove-fillers", "--json"]),
    ("studio edits list", lambda f: ["studio", "edits", "list", "p1", "--json"]),
    ("studio edits undo", lambda f: ["studio", "edits", "undo", "p1", "--json"]),
    ("studio edits redo", lambda f: ["studio", "edits", "redo", "p1", "--json"]),
    ("studio render start", lambda f: ["studio", "render", "start", "p1", "--json"]),
    ("studio render status", lambda f: ["studio", "render", "status", "j1", "--json"]),
    ("studio render download", lambda f: ["studio", "render", "download", "j1", "--out", str(f["out"]), "--json"]),
    ("studio clips", lambda f: ["studio", "clips", "p1", "--json"]),
    ("studio cleanup audio", lambda f: ["studio", "cleanup", "audio", "p1", "--json"]),
    ("studio cleanup fillers", lambda f: ["studio", "cleanup", "fillers", "p1", "--json"]),
    ("studio cleanup silence", lambda f: ["studio", "cleanup", "silence", "p1", "--json"]),
    ("studio cleanup all", lambda f: ["studio", "cleanup", "all", "p1", "--json"]),
    (
        "studio revoice",
        lambda f: ["studio", "revoice", "p1", "--from-word", "0", "--to-word", "2", "--text", "hello", "--json"],
    ),
    ("studio timeline show", lambda f: ["studio", "timeline", "show", "p1", "--json"]),
    ("studio timeline export", lambda f: ["studio", "timeline", "export", "p1", "--json"]),
    ("studio instructions", lambda f: ["studio", "instructions", "p1", "tighten", "intro", "--json"]),
    ("studio markers list", lambda f: ["studio", "markers", "list", "p1", "--json"]),
    ("studio markers set", lambda f: ["studio", "markers", "set", "p1", "--markers-json", "[]", "--json"]),
    ("studio markers add", lambda f: ["studio", "markers", "add", "p1", "--ms", "1000", "--label", "intro", "--json"]),
    ("studio markers clear", lambda f: ["studio", "markers", "clear", "p1", "--json"]),
    (
        "studio compositions create",
        lambda f: ["studio", "compositions", "create", "p1", "--name", "Cut", "--clip", "a1", "--json"],
    ),
    ("studio compositions render", lambda f: ["studio", "compositions", "render", "p1", "c1", "--json"]),
    ("studio audio-effects", lambda f: ["studio", "audio-effects", "--json"]),
    ("studio animate", lambda f: ["studio", "animate", "Why we dream", "--json"]),
    ("studio usage", lambda f: ["studio", "usage", "--json"]),
    ("studio capabilities", lambda f: ["studio", "capabilities", "--json"]),
    ("studio workflow start", lambda f: ["studio", "workflow", "start", "p1", "--brief", "Cut tightly", "--json"]),
    ("studio workflow status", lambda f: ["studio", "workflow", "status", "p1", "--json"]),
    (
        "studio workflow run",
        lambda f: [
            "studio",
            "workflow",
            "run",
            "p1",
            "--stage",
            "cut",
            "--expected-revision",
            "1",
            "--render-job-id",
            "j1",
            "--json",
        ],
    ),
    (
        "studio workflow approve",
        lambda f: [
            "studio",
            "workflow",
            "approve",
            "p1",
            "look",
            "--expected-revision",
            "1",
            "--artifact-sha256",
            "a" * 64,
            "--json",
        ],
    ),
    ("studio workflow reject", lambda f: ["studio", "workflow", "reject", "p1", "--reason", "too fast", "--json"]),
    (
        "studio workflow preview",
        lambda f: ["studio", "workflow", "preview", "p1", "h1", "frame.png", "--output", str(f["preview"]), "--json"],
    ),
    ("publish-adapter status", lambda f: ["publish-adapter", "status", "--json"]),
    ("publish-adapter projects list", lambda f: ["publish-adapter", "projects", "list", "--json"]),
    ("publish-adapter projects show", lambda f: ["publish-adapter", "projects", "show", "p1", "--json"]),
    ("publish-adapter search", lambda f: ["publish-adapter", "search", "tides", "--json"]),
    ("publish-adapter jobs list", lambda f: ["publish-adapter", "jobs", "list", "--json"]),
    ("publish-adapter jobs show", lambda f: ["publish-adapter", "jobs", "show", "dj1", "--json"]),
    ("publish-adapter jobs cancel", lambda f: ["publish-adapter", "jobs", "cancel", "dj1", "--json"]),
    (
        "publish-adapter import project",
        lambda f: [
            "publish-adapter",
            "import",
            "project",
            "--project-name",
            "Demo",
            "--url",
            "a.mp4=https://cdn.example/a.mp4",
            "--json",
        ],
    ),
    (
        "publish-adapter import drive",
        lambda f: [
            "publish-adapter",
            "import",
            "drive",
            "--rights",
            "customer-owned",
            "--url",
            "a.mp4=https://cdn.example/a.mp4",
            "--json",
        ],
    ),
    ("publish-adapter drive folder", lambda f: ["publish-adapter", "drive", "folder", "f1", "--json"]),
    ("publish-adapter drive import-assets", lambda f: ["publish-adapter", "drive", "import-assets", "dj1", "--json"]),
    ("publish-adapter drive asset", lambda f: ["publish-adapter", "drive", "asset", "a1", "--json"]),
    (
        "publish-adapter drive download",
        lambda f: ["publish-adapter", "drive", "download", "a1", "--out", str(f["dl"]), "--json"],
    ),
    ("publish-adapter agent models", lambda f: ["publish-adapter", "agent", "models", "--json"]),
    (
        "publish-adapter agent run",
        lambda f: ["publish-adapter", "agent", "run", "--project-id", "p1", "--prompt", "tighten", "--json"],
    ),
    (
        "publish-adapter export transcript",
        lambda f: ["publish-adapter", "export", "transcript", "p1", "--format", "txt", "--json"],
    ),
    ("publish-adapter publish create", lambda f: ["publish-adapter", "publish", "create", "p1", "--json"]),
    (
        "publish-adapter publish private",
        lambda f: ["publish-adapter", "publish", "private", "p1", "--render-job-id", "j1", "--json"],
    ),
    ("publish-adapter publish show", lambda f: ["publish-adapter", "publish", "show", "slug1", "--json"]),
    ("publish-adapter publish shared", lambda f: ["publish-adapter", "publish", "shared", "slug1", "--json"]),
    (
        "publish-adapter publish download",
        lambda f: [
            "publish-adapter",
            "publish",
            "download",
            "slug1",
            "--token",
            "tok1",
            "--out",
            str(f["dl"]),
            "--json",
        ],
    ),
    (
        "publish-adapter publish playback",
        lambda f: ["publish-adapter", "publish", "playback", "slug1", "1", "--out", str(f["dl"]), "--json"],
    ),
    (
        "publish-adapter handoff issue",
        lambda f: [
            "publish-adapter",
            "handoff",
            "issue",
            "--partner-drive-id",
            "d1",
            "--uri",
            "https://cdn.example/a.mp4",
            "--json",
        ],
    ),
    ("publish-adapter handoff preview", lambda f: ["publish-adapter", "handoff", "preview", "n1", "--json"]),
    (
        "publish-adapter handoff redeem",
        lambda f: ["publish-adapter", "handoff", "redeem", "n1", "--drive-id", "d1", "--json"],
    ),
    ("version", lambda f: ["version", "--json"]),
    ("completion", lambda f: ["completion", "bash", "--json"]),
    ("commands", lambda f: ["commands", "--json"]),
    ("presets list", lambda f: ["presets", "list", "--json"]),
    ("presets show", lambda f: ["presets", "show", "pr1", "--json"]),
    ("presets create", lambda f: ["presets", "create", "Bold", "--template", "bold", "--json"]),
    ("presets update", lambda f: ["presets", "update", "pr1", "--name", "Bold2", "--json"]),
    ("presets delete", lambda f: ["presets", "delete", "pr1", "--yes", "--json"]),
    ("presets save-from-job", lambda f: ["presets", "save-from-job", "j1", "Saved From Job", "--json"]),
    ("scripts create", lambda f: ["scripts", "create", "Ocean tides", "--json"]),
    ("batches show", lambda f: ["batches", "show", "b1", "--json"]),
    ("voicebox show", lambda f: ["voicebox", "show", "--json"]),
    ("voicebox set", lambda f: ["voicebox", "set", "https://vb.example", "--json"]),
    ("voicebox delete", lambda f: ["voicebox", "delete", "--yes", "--json"]),
    ("voicebox test", lambda f: ["voicebox", "test", "--json"]),
    ("billing checkout", lambda f: ["billing", "checkout", "pro", "--json"]),
    ("billing portal", lambda f: ["billing", "portal", "--json"]),
    ("estimate", lambda f: ["estimate", "Ocean tides", "--json"]),
    ("research", lambda f: ["research", "Ocean tides", "--json"]),
    ("catalog models", lambda f: ["catalog", "models", "--json"]),
    ("catalog types", lambda f: ["catalog", "types", "--json"]),
    ("catalog show", lambda f: ["catalog", "show", "t1", "--json"]),
    ("catalog make-like", lambda f: ["catalog", "make-like", "t1", "--topic", "tides", "--json"]),
    (
        "clip-suggest",
        lambda f: ["clip-suggest", "--srt-text", "1\n00:00:00,000 --> 00:00:25,000\nHello world\n", "--json"],
    ),
    ("graphql", lambda f: ["graphql", "{ health }", "--json"]),
    # Dead-letter queue (dlq)
    ("dlq list", lambda f: ["dlq", "list", "--json"]),
    ("dlq show", lambda f: ["dlq", "show", "j1", "--json"]),
    ("dlq requeue", lambda f: ["dlq", "requeue", "j1", "--yes", "--json"]),
    # Style bibles
    ("style-bible create", lambda f: ["style-bible", "create", "Night Desk", "--style", "pixel_art", "--json"]),
    ("style-bible list", lambda f: ["style-bible", "list", "--json"]),
    ("style-bible show", lambda f: ["style-bible", "show", "sb1", "--json"]),
    ("style-bible edit", lambda f: ["style-bible", "edit", "sb1", "--notes", "Sharper pacing", "--json"]),
    ("style-bible use", lambda f: ["style-bible", "use", "sb1", "--json"]),
    ("style-bible delete", lambda f: ["style-bible", "delete", "sb1", "--yes", "--json"]),
    # Film director
    ("film styles", lambda f: ["film", "styles", "--json"]),
    ("film style-test", lambda f: ["film", "style-test", "pixel_art", "--json"]),
    ("film ideas", lambda f: ["film", "ideas", "--topic", "habits", "--json"]),
    ("film list", lambda f: ["film", "list", "--json"]),
    ("film show", lambda f: ["film", "show", "f1", "--json"]),
    ("film plan", lambda f: ["film", "plan", "A runner builds a streak", "--style", "ink_wash", "--json"]),
    ("film approve", lambda f: ["film", "approve", "f1", "--json"]),
    ("film revise", lambda f: ["film", "revise", "f1", "Faster montage", "--json"]),
    ("film render", lambda f: ["film", "render", "f1", "--json"]),
    ("film fix", lambda f: ["film", "fix", "f1", "Punchier title", "--json"]),
    ("film export", lambda f: ["film", "export", "f1", "--json"]),
    ("film thumbnails", lambda f: ["film", "thumbnails", "f1", "--json"]),
    ("film titles", lambda f: ["film", "titles", "f1", "--json"]),
    ("film shot preview", lambda f: ["film", "shot", "preview", "--film", "f1", "--shot-id", "s1", "--json"]),
    ("film shot show", lambda f: ["film", "shot", "show", "gate1", "--json"]),
    ("film shot approve", lambda f: ["film", "shot", "approve", "gate1", "--json"]),
    ("film shot reject", lambda f: ["film", "shot", "reject", "gate1", "--notes", "Too dark", "--json"]),
    ("film shot render", lambda f: ["film", "shot", "render", "gate1", "--json"]),
    # Media tools
    ("tools list", lambda f: ["tools", "list", "--json"]),
    ("tools show", lambda f: ["tools", "show", "video-trim", "--json"]),
    ("tools run", lambda f: ["tools", "run", "video-trim", "--in", f"video={f['mp4']}", "--json"]),
    # 3D modeling
    ("model3d status", lambda f: ["model3d", "status", "--json"]),
    ("model3d eval", lambda f: ["model3d", "eval", str(f["pipe"]), "--json"]),
    ("model3d shot", lambda f: ["model3d", "shot", str(f["glb"]), "-o", str(f["shot_mp4"]), "--yes", "--json"]),
    # Localization, subtitles, dubbing
    ("translate languages", lambda f: ["translate", "languages", "--json"]),
    ("translate job", lambda f: ["translate", "job", "j1", "--lang", "es", "--json"]),
    ("translate glossary list", lambda f: ["translate", "glossary", "list", "--json"]),
    ("translate glossary add", lambda f: ["translate", "glossary", "add", "--src", "K8s", "--tgt", "K8s", "--json"]),
    ("translate glossary set", lambda f: ["translate", "glossary", "set", str(f["glossary"]), "--yes", "--json"]),
    ("translate glossary remove", lambda f: ["translate", "glossary", "remove", "K8s", "--yes", "--json"]),
    ("subtitles validate", lambda f: ["subtitles", "validate", "j1", "--json"]),
    ("subtitles export", lambda f: ["subtitles", "export", "j1", "--json"]),
    ("subtitles optimize", lambda f: ["subtitles", "optimize", "j1", "--json"]),
    ("dub languages", lambda f: ["dub", "languages", "--json"]),
    ("dub create", lambda f: ["dub", "create", "j1", "--lang", "es", "--json"]),
    ("dub status", lambda f: ["dub", "status", "j1", "--json"]),
    # Declarative timeline renders
    ("renders init", lambda f: ["renders", "init", "--preset", "vertical", "--json"]),
    ("renders schema", lambda f: ["renders", "schema", "--json"]),
    ("renders validate", lambda f: ["renders", "validate", str(f["render_spec"]), "--json"]),
    ("renders estimate", lambda f: ["renders", "estimate", str(f["render_spec"]), "--json"]),
    ("renders create", lambda f: ["renders", "create", str(f["render_spec"]), "--json"]),
    ("renders show", lambda f: ["renders", "show", "r1", "--json"]),
    ("renders frame", lambda f: ["renders", "frame", "r1", "-o", str(f["frame_png"]), "--json"]),
    ("renders benchmark", lambda f: ["renders", "benchmark", "--json"]),
    # Provider budget & recovery
    ("budget summary", lambda f: ["budget", "summary", "--json"]),
    ("budget list", lambda f: ["budget", "list", "--json"]),
    ("budget show", lambda f: ["budget", "show", "res1", "--json"]),
    (
        "budget reconcile",
        lambda f: ["budget", "reconcile", "res1", "--usd", "0.01", "--note", "confirmed", "--yes", "--json"],
    ),
    # Quality scorecard and publish gate (VS-15-007)
    ("scorecard show", lambda f: ["scorecard", "show", "j1", "--json"]),
    ("scorecard run", lambda f: ["scorecard", "run", "j1", "--json"]),
    ("scorecard verdict", lambda f: ["scorecard", "verdict", "j1", "reject", "--yes", "--json"]),
    # Self-serve auth & billing status/plans
    (
        "signup",
        lambda f: [
            "signup",
            "--url",
            "https://api.example",
            "--email",
            "user@example.com",
            "--password",
            "s3cretpass!",
            "--yes",
            "--json",
        ],
    ),
    ("logout", lambda f: ["logout", "--yes", "--json"]),
    ("auth me", lambda f: ["auth", "me", "--json"]),
    ("auth verify-email", lambda f: ["auth", "verify-email", "--token", "tok1234567890abcdef", "--json"]),
    ("auth reset-request", lambda f: ["auth", "reset-request", "--email", "user@example.com", "--json"]),
    (
        "auth reset-confirm",
        lambda f: [
            "auth",
            "reset-confirm",
            "--token",
            "tok1234567890abcdef",
            "--password",
            "n3wsecretpass!",
            "--yes",
            "--json",
        ],
    ),
    ("billing status", lambda f: ["billing", "status", "--json"]),
    ("billing plans", lambda f: ["billing", "plans", "--json"]),
    ("billing usage", lambda f: ["billing", "usage", "--json"]),
    ("billing topup", lambda f: ["billing", "topup", "topup_s", "--yes", "--json"]),
    # Ingest transforms, Serve asset registry, and tenant destinations
    ("ingest transform", lambda f: ["ingest", "transform", "--upload-id", "u1", "--cfr-proxy", "--json"]),
    ("serve list", lambda f: ["serve", "list", "--json"]),
    ("serve show", lambda f: ["serve", "show", "sa1", "--json"]),
    ("serve render", lambda f: ["serve", "render", "r1", "--json"]),
    ("serve delete", lambda f: ["serve", "delete", "sa1", "--yes", "--json"]),
    ("destinations list", lambda f: ["destinations", "list", "--json"]),
    (
        "destinations create",
        lambda f: [
            "destinations",
            "create",
            "prod-s3",
            "--kind",
            "s3",
            "--bucket",
            "b",
            "--credentials",
            '{"access_key_id":"a","secret_access_key":"b"}',
            "--json",
        ],
    ),
    ("destinations show", lambda f: ["destinations", "show", "d1", "--json"]),
    ("destinations update", lambda f: ["destinations", "update", "d1", "--no-enabled", "--json"]),
    ("destinations delete", lambda f: ["destinations", "delete", "d1", "--yes", "--json"]),
    ("destinations deliveries", lambda f: ["destinations", "deliveries", "d1", "--json"]),
    ("destinations delivery", lambda f: ["destinations", "delivery", "dl1", "--json"]),
    ("destinations retry", lambda f: ["destinations", "retry", "dl1", "--json"]),
    # Parameterized render templates
    ("render-templates list", lambda f: ["render-templates", "list", "--json"]),
    (
        "render-templates create",
        lambda f: ["render-templates", "create", str(f["render_spec"]), "--name", "Promo Short", "--json"],
    ),
    ("render-templates show", lambda f: ["render-templates", "show", "tpl1", "--json"]),
    (
        "render-templates update",
        lambda f: ["render-templates", "update", "tpl1", "--name", "Promo Updated", "--json"],
    ),
    ("render-templates delete", lambda f: ["render-templates", "delete", "tpl1", "--yes", "--json"]),
    ("render-templates preview", lambda f: ["render-templates", "preview", "tpl1", "--var", "title=Hi", "--json"]),
    ("render-templates render", lambda f: ["render-templates", "render", "tpl1", "--var", "title=Hi", "--json"]),
    ("render-templates batch", lambda f: ["render-templates", "batch", "tpl1", str(f["template_rows"]), "--json"]),
    # Illustrated explainer
    ("illustrated styles", lambda f: ["illustrated", "styles", "--json"]),
    ("illustrated style", lambda f: ["illustrated", "style", "editorial-ink", "--json"]),
    ("illustrated plan", lambda f: ["illustrated", "plan", str(f["json_obj"]), "--json"]),
    ("illustrated validate", lambda f: ["illustrated", "validate", str(f["json_obj"]), "--json"]),
    ("illustrated character-check", lambda f: ["illustrated", "character-check", str(f["json_obj"]), "--json"]),
    ("illustrated contact-sheet", lambda f: ["illustrated", "contact-sheet", str(f["json_obj"]), "--json"]),
    ("illustrated render", lambda f: ["illustrated", "render", str(f["json_obj"]), "--json"]),
    ("illustrated list", lambda f: ["illustrated", "list", "--json"]),
    ("illustrated show", lambda f: ["illustrated", "show", "ep_1", "--json"]),
    # Audio polish (VS-08-010)
    ("audio capabilities", lambda f: ["audio", "capabilities", "--json"]),
    ("audio measure", lambda f: ["audio", "measure", "--upload-id", "11111111-1111-4111-8111-111111111111", "--json"]),
    (
        "audio normalize",
        lambda f: ["audio", "normalize", "--upload-id", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    ("audio denoise", lambda f: ["audio", "denoise", "--upload-id", "11111111-1111-4111-8111-111111111111", "--json"]),
    ("audio waveform", lambda f: ["audio", "waveform", "11111111-1111-4111-8111-111111111111", "--json"]),
    ("audio verify", lambda f: ["audio", "verify", "22222222-2222-4222-8222-222222222222", "--json"]),
    (
        "audio download",
        lambda f: [
            "audio",
            "download",
            "22222222-2222-4222-8222-222222222222",
            "output.wav",
            "-o",
            str(f["dl"]),
            "--yes",
            "--json",
        ],
    ),
    # Team workspaces, invites, server-side sessions, OIDC SSO
    ("team workspace", lambda f: ["team", "workspace", "--json"]),
    ("team workspaces", lambda f: ["team", "workspaces", "--json"]),
    ("team members list", lambda f: ["team", "members", "list", "--json"]),
    ("team members show", lambda f: ["team", "members", "show", "u1", "--json"]),
    ("team members set-role", lambda f: ["team", "members", "set-role", "u1", "--role", "editor", "--json"]),
    ("team members remove", lambda f: ["team", "members", "remove", "u1", "--yes", "--json"]),
    (
        "team invites create",
        lambda f: ["team", "invites", "create", "--email", "dev@acme.com", "--role", "editor", "--json"],
    ),
    ("team invites list", lambda f: ["team", "invites", "list", "--json"]),
    ("team invites show", lambda f: ["team", "invites", "show", "inv1", "--json"]),
    ("team invites revoke", lambda f: ["team", "invites", "revoke", "inv1", "--yes", "--json"]),
    (
        "team invites accept",
        lambda f: [
            "team",
            "invites",
            "accept",
            "--token",
            "vsi_tok_1234567890123456",
            "--password",
            "secret-pass-123",
            "--yes",
            "--json",
        ],
    ),
    # Tenant media library
    ("media list", lambda f: ["media", "list", "--json"]),
    (
        "media upload",
        lambda f: ["media", "upload", str(f["mp4"]), "--category", "clip", "--rights-attested", "--json"],
    ),
    ("media show", lambda f: ["media", "show", "m1", "--json"]),
    ("media download", lambda f: ["media", "download", "m1", "-o", str(f["dl"]), "--json"]),
    ("media delete", lambda f: ["media", "delete", "m1", "--yes", "--json"]),
    ("media render", lambda f: ["media", "render", "Ocean Tides", "--scene-media", "m1", "--json"]),
    # Magic Clips
    (
        "magic-clips create",
        lambda f: [
            "magic-clips",
            "create",
            "33333333-3333-4333-8333-333333333333",
            "--srt-file",
            str(f["srt"]),
            "--json",
        ],
    ),
    ("magic-clips list", lambda f: ["magic-clips", "list", "--json"]),
    ("magic-clips show", lambda f: ["magic-clips", "show", "22222222-2222-4222-8222-222222222222", "--json"]),
    # Auto-reframe (VS-07-004)
    ("reframe status", lambda f: ["reframe", "status", "--json"]),
    ("reframe create", lambda f: ["reframe", "create", "--upload-id", "u1", "--json"]),
    ("reframe list", lambda f: ["reframe", "list", "--json"]),
    ("reframe show", lambda f: ["reframe", "show", "j1", "--json"]),
    ("reframe verify", lambda f: ["reframe", "verify", "j1", "--json"]),
    (
        "reframe download",
        lambda f: ["reframe", "download", "j1", "-o", str(f["tmp"] / "rf.mp4"), "--yes", "--json"],
    ),
    # Multimodal sources (VS-08-011)
    ("sources url", lambda f: ["sources", "url", "https://example.com/article", "--json"]),
    ("sources pdf", lambda f: ["sources", "pdf", "--upload-id", "u1", "--json"]),
    ("sources social", lambda f: ["sources", "social", "1/2 Ship fast.", "--json"]),
    ("sources audio", lambda f: ["sources", "audio", "--upload-id", "u1", "--json"]),
    # Transcript cuts & filler removal (VS-08-001, VS-08-002)
    ("transcript-cuts fillers", lambda f: ["transcript-cuts", "fillers", "--json"]),
    ("transcript-cuts show", lambda f: ["transcript-cuts", "show", "j1", "--json"]),
    ("transcript-cuts preview", lambda f: ["transcript-cuts", "preview", "j1", "--delete-words", "1,2", "--json"]),
    ("transcript-cuts apply", lambda f: ["transcript-cuts", "apply", "j1", "--delete-words", "1,2", "--yes", "--json"]),
    # Brand kits (VS-08-007)
    ("brand-kits list", lambda f: ["brand-kits", "list", "--json"]),
    ("brand-kits default", lambda f: ["brand-kits", "default", "--json"]),
    ("brand-kits show", lambda f: ["brand-kits", "show", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "--json"]),
    ("brand-kits create", lambda f: ["brand-kits", "create", "Acme Brand", "--default", "--json"]),
    (
        "brand-kits update",
        lambda f: ["brand-kits", "update", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "--name", "Acme v2", "--json"],
    ),
    (
        "brand-kits set-logo",
        lambda f: ["brand-kits", "set-logo", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", str(f["logo_png"]), "--json"],
    ),
    (
        "brand-kits set-font",
        lambda f: ["brand-kits", "set-font", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", str(f["ttf"]), "--json"],
    ),
    (
        "brand-kits set-intro",
        lambda f: ["brand-kits", "set-intro", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", str(f["mp4"]), "--json"],
    ),
    (
        "brand-kits set-outro",
        lambda f: ["brand-kits", "set-outro", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", str(f["mp4"]), "--json"],
    ),
    (
        "brand-kits delete",
        lambda f: ["brand-kits", "delete", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "--yes", "--json"],
    ),
    # Per-job visual style presets & quality tiers (VS-08-012)
    ("visual-styles list", lambda f: ["visual-styles", "list", "--json"]),
    ("visual-styles tiers", lambda f: ["visual-styles", "tiers", "--json"]),
    ("visual-styles show", lambda f: ["visual-styles", "show", "studio-noir", "--json"]),
    (
        "visual-styles create",
        lambda f: [
            "visual-styles",
            "create",
            "studio-noir",
            "--name",
            "Studio Noir",
            "--prompt-suffix",
            "chiaroscuro noir ink",
            "--json",
        ],
    ),
    # Motion-graphics scenes (VS-10-009)
    ("motion-graphics templates", lambda f: ["motion-graphics", "templates", "--json"]),
    ("motion-graphics template", lambda f: ["motion-graphics", "template", "kinetic_text", "--json"]),
    ("motion-graphics validate", lambda f: ["motion-graphics", "validate", str(f["json_obj"]), "--json"]),
    (
        "motion-graphics create",
        lambda f: ["motion-graphics", "create", "--name", "Intro", "--spec", str(f["json_obj"]), "--json"],
    ),
    ("motion-graphics list", lambda f: ["motion-graphics", "list", "--json"]),
    (
        "motion-graphics show",
        lambda f: ["motion-graphics", "show", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "motion-graphics update",
        lambda f: ["motion-graphics", "update", "11111111-1111-4111-8111-111111111111", "--name", "Intro v2", "--json"],
    ),
    (
        "motion-graphics delete",
        lambda f: ["motion-graphics", "delete", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    (
        "motion-graphics preview",
        lambda f: ["motion-graphics", "preview", "11111111-1111-4111-8111-111111111111", "--t", "0.5", "--json"],
    ),
    (
        "motion-graphics render",
        lambda f: [
            "motion-graphics",
            "render",
            "11111111-1111-4111-8111-111111111111",
            "--renderer",
            "pillow",
            "--json",
        ],
    ),
    (
        "sources fetch",
        lambda f: ["sources", "fetch", "https://reuters.com/article", "--allow-domain", "reuters.com", "--json"],
    ),
    ("sources list", lambda f: ["sources", "list", "--json"]),
    ("sources show", lambda f: ["sources", "show", "web:sweep-1", "--json"]),
    ("sources delete", lambda f: ["sources", "delete", "web:sweep-1", "--yes", "--json"]),
    (
        "sources verify-claims",
        lambda f: [
            "sources",
            "verify-claims",
            "--claims-json",
            '[{"claim_text":"Fact","source_id":"web:sweep-1","excerpt":"Sweep article body."}]',
            "--json",
        ],
    ),
    (
        "visual-styles update",
        lambda f: ["visual-styles", "update", "studio-noir", "--name", "Noir Updated", "--json"],
    ),
    ("visual-styles delete", lambda f: ["visual-styles", "delete", "studio-noir", "--yes", "--json"]),
    # Auto B-roll compositor (VS-08-003)
    ("broll layouts", lambda f: ["broll", "layouts", "--json"]),
    ("broll plan", lambda f: ["broll", "plan", "11111111-2222-4333-8444-555555555555", "--json"]),
    ("broll compose", lambda f: ["broll", "compose", "11111111-2222-4333-8444-555555555555", "--json"]),
    ("broll manifest", lambda f: ["broll", "manifest", "22222222-3333-4444-8555-666666666666", "--json"]),
    # Scene editor (VS-08-004)
    ("scene-editor list", lambda f: ["scene-editor", "list", "j1", "--json"]),
    ("scene-editor reorder", lambda f: ["scene-editor", "reorder", "j1", "--order", "1,0", "--yes", "--json"]),
    (
        "scene-editor replace",
        lambda f: ["scene-editor", "replace", "j1", "--scene", "0", "--upload-id", "u1", "--yes", "--json"],
    ),
    (
        "scene-editor regenerate",
        lambda f: ["scene-editor", "regenerate", "j1", "--scene", "0", "--prompt", "Sunset waves", "--yes", "--json"],
    ),
    (
        "scene-editor edit",
        lambda f: ["scene-editor", "edit", "j1", "--ops", '[{"op":"reorder","order":[1,0]}]', "--yes", "--json"],
    ),
    ("scene-editor versions", lambda f: ["scene-editor", "versions", "j1", "--json"]),
    ("team sessions create", lambda f: ["team", "sessions", "create", "--json"]),
    ("team sessions list", lambda f: ["team", "sessions", "list", "--json"]),
    ("team sessions revoke", lambda f: ["team", "sessions", "revoke", "s1", "--yes", "--json"]),
    ("team sessions revoke-all", lambda f: ["team", "sessions", "revoke-all", "--yes", "--json"]),
    ("team sso show", lambda f: ["team", "sso", "show", "--json"]),
    (
        "team sso set",
        lambda f: [
            "team",
            "sso",
            "set",
            "--slug",
            "acme",
            "--issuer",
            "https://idp.acme.com",
            "--client-id",
            "vs-client",
            "--allowed-domain",
            "acme.com",
            "--json",
        ],
    ),
    ("team sso delete", lambda f: ["team", "sso", "delete", "--yes", "--json"]),
    ("team sso start", lambda f: ["team", "sso", "start", "--slug", "acme", "--json"]),
    (
        "sources check-originality",
        lambda f: ["sources", "check-originality", "--title", "Fresh", "--script", "Original text.", "--json"],
    ),
    # Repeatable Playwright demo capture (VS-12-006)
    ("demo-capture fixture", lambda f: ["demo-capture", "fixture", "--seed", "42", "--json"]),
    ("demo-capture script", lambda f: ["demo-capture", "script", "--seed", "42", "--json"]),
    ("demo-capture plan-crop", lambda f: ["demo-capture", "plan-crop", "--boxes-file", str(f["demo_boxes"]), "--json"]),
    ("demo-capture run", lambda f: ["demo-capture", "run", "--seed", "42", "--json"]),
    ("demo-capture list", lambda f: ["demo-capture", "list", "--json"]),
    ("demo-capture show", lambda f: ["demo-capture", "show", "demo_run_1", "--json"]),
    ("demo-capture timeline", lambda f: ["demo-capture", "timeline", "demo_run_1", "--json"]),
    ("demo-capture verify", lambda f: ["demo-capture", "verify", "demo_run_1", "--json"]),
    (
        "demo-capture download",
        lambda f: [
            "demo-capture",
            "download",
            "demo_run_1",
            "demo_vertical_1080x1920.mp4",
            "-o",
            str(f["dl"]),
            "--yes",
            "--json",
        ],
    ),
    (
        "motion-graphics download",
        lambda f: [
            "motion-graphics",
            "download",
            "11111111-1111-4111-8111-111111111111",
            "output.mp4",
            "-o",
            str(f["dl"]),
            "--yes",
            "--json",
        ],
    ),
    # First-party example gallery and remixable sample projects
    ("gallery list", lambda f: ["gallery", "list", "--json"]),
    ("gallery show", lambda f: ["gallery", "show", "stem-thermohaline-conveyor", "--json"]),
    ("gallery poster", lambda f: ["gallery", "poster", "stem-thermohaline-conveyor", "-o", str(f["dl"]), "--json"]),
    ("gallery video", lambda f: ["gallery", "video", "stem-thermohaline-conveyor", "-o", str(f["dl"]), "--json"]),
    ("gallery use", lambda f: ["gallery", "use", "stem-thermohaline-conveyor", "--json"]),
    ("gallery remix list", lambda f: ["gallery", "remix", "list", "--json"]),
    ("gallery remix create", lambda f: ["gallery", "remix", "create", "stem-thermohaline-conveyor", "--json"]),
    ("gallery remix show", lambda f: ["gallery", "remix", "show", "rmx_0123456789abcdef", "--json"]),
    (
        "gallery remix update",
        lambda f: ["gallery", "remix", "update", "rmx_0123456789abcdef", "--title", "New", "--json"],
    ),
    ("gallery remix render", lambda f: ["gallery", "remix", "render", "rmx_0123456789abcdef", "--json"]),
    (
        "gallery remix download",
        lambda f: ["gallery", "remix", "download", "rmx_0123456789abcdef", "-o", str(f["dl"]), "--json"],
    ),
    ("gallery remix verify", lambda f: ["gallery", "remix", "verify", "rmx_0123456789abcdef", "--json"]),
    ("gallery remix delete", lambda f: ["gallery", "remix", "delete", "rmx_0123456789abcdef", "--yes", "--json"]),
    # Automation integrations (VS-09-003)
    ("integrations connectors", lambda _f: ["integrations", "connectors", "--json"]),
    ("integrations export", lambda _f: ["integrations", "export", "zapier", "--json"]),
    ("integrations validate", lambda _f: ["integrations", "validate", "--json"]),
    (
        "integrations verify-webhook",
        lambda _f: [
            "integrations",
            "verify-webhook",
            "--signature",
            "t=1,v1=abc",
            "--body",
            '{"id":"d1","event":"job.succeeded"}',
            "--json",
        ],
    ),
    ("integrations subscriptions list", lambda _f: ["integrations", "subscriptions", "list", "--json"]),
    (
        "integrations subscriptions create",
        lambda _f: [
            "integrations",
            "subscriptions",
            "create",
            "--connector",
            "zapier",
            "--target-url",
            "https://hooks.zapier.com/hooks/catch/1/2",
            "--json",
        ],
    ),
    ("integrations subscriptions show", lambda _f: ["integrations", "subscriptions", "show", "sub_1", "--json"]),
    (
        "integrations subscriptions delete",
        lambda _f: ["integrations", "subscriptions", "delete", "sub_1", "--yes", "--json"],
    ),
    (
        "integrations subscriptions deliveries",
        lambda _f: ["integrations", "subscriptions", "deliveries", "sub_1", "--json"],
    ),
    (
        "integrations subscriptions test",
        lambda _f: ["integrations", "subscriptions", "test", "sub_1", "--yes", "--json"],
    ),
    # Trend & idea research / Intel (VS-09-008)
    ("intel trends suggest", lambda _f: ["intel", "trends", "suggest", "woodworking tips", "--json"]),
    ("intel trends list", lambda _f: ["intel", "trends", "list", "--json"]),
    (
        "intel trends show",
        lambda _f: ["intel", "trends", "show", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "intel trends delete",
        lambda _f: ["intel", "trends", "delete", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    ("intel outliers discover", lambda _f: ["intel", "outliers", "discover", "woodworking tips", "--json"]),
    ("intel outliers list", lambda _f: ["intel", "outliers", "list", "--json"]),
    (
        "intel outliers show",
        lambda _f: ["intel", "outliers", "show", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "intel outliers delete",
        lambda _f: ["intel", "outliers", "delete", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    ("intel reference", lambda _f: ["intel", "reference", "dQw4w9WgXcQ", "--json"]),
    ("intel quota", lambda _f: ["intel", "quota", "--json"]),
    ("intel youtube-key set", lambda f: ["intel", "youtube-key", "set", "--key-file", str(f["token"]), "--json"]),
    ("intel youtube-key clear", lambda _f: ["intel", "youtube-key", "clear", "--yes", "--json"]),
    # Free public tools (VS-09-005)
    ("public-tools catalog", lambda f: ["public-tools", "catalog", "--json"]),
    ("public-tools script", lambda f: ["public-tools", "script", "How ocean tides work", "--json"]),
    ("public-tools hooks", lambda f: ["public-tools", "hooks", "How ocean tides work", "--count", "3", "--json"]),
    (
        "public-tools safe-zone",
        lambda f: ["public-tools", "safe-zone", "--box", "caption:96:980:760:180", "--json"],
    ),
    (
        "public-tools safe-zone-guide",
        lambda f: ["public-tools", "safe-zone-guide", "-o", str(f["tmp"] / "guide.png"), "--json"],
    ),
    ("public-tools subtitles", lambda f: ["public-tools", "subtitles", str(f["srt"]), "--to", "vtt", "--json"]),
    ("public-tools artifacts list", lambda f: ["public-tools", "artifacts", "list", "--json"]),
    (
        "public-tools artifacts show",
        lambda f: ["public-tools", "artifacts", "show", "pta_1234567890abcdef", "--json"],
    ),
    (
        "public-tools artifacts save",
        lambda f: [
            "public-tools",
            "artifacts",
            "save",
            "--kind",
            "script",
            "--title",
            "Saved Script",
            "--payload-file",
            str(f["json_obj"]),
            "--json",
        ],
    ),
    (
        "public-tools artifacts delete",
        lambda f: ["public-tools", "artifacts", "delete", "pta_1234567890abcdef", "--yes", "--json"],
    ),
    # Music videos with beat & lyric sync (VS-10-010)
    ("music-videos capabilities", lambda f: ["music-videos", "capabilities", "--json"]),
    ("music-videos list", lambda f: ["music-videos", "list", "--json"]),
    (
        "music-videos create",
        lambda f: [
            "music-videos",
            "create",
            "Neon Pulse",
            "--audio-media-id",
            "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            "--json",
        ],
    ),
    ("music-videos show", lambda f: ["music-videos", "show", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "--json"]),
    (
        "music-videos update",
        lambda f: [
            "music-videos",
            "update",
            "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "--cut-every-n-beats",
            "2",
            "--json",
        ],
    ),
    ("music-videos analyze", lambda f: ["music-videos", "analyze", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "--json"]),
    (
        "music-videos sync-lyrics",
        lambda f: ["music-videos", "sync-lyrics", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "--json"],
    ),
    ("music-videos beats", lambda f: ["music-videos", "beats", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "--json"]),
    ("music-videos lyrics", lambda f: ["music-videos", "lyrics", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "--json"]),
    (
        "music-videos render",
        lambda f: ["music-videos", "render", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "--no-wait", "--json"],
    ),
    (
        "music-videos delete",
        lambda f: ["music-videos", "delete", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "--yes", "--json"],
    ),
    # Google Drive folder automation (VS-09-004)
    (
        "gdrive authorize-url",
        lambda f: [
            "gdrive",
            "authorize-url",
            "--client-id",
            "cid-1",
            "--redirect-uri",
            "https://studio.example.com/cb",
            "--state",
            "csrf-1234",
            "--code-challenge",
            "challenge-1234",
            "--json",
        ],
    ),
    ("gdrive connections list", lambda f: ["gdrive", "connections", "list", "--json"]),
    ("gdrive connections show", lambda f: ["gdrive", "connections", "show", "gconn_1234567890abcdef", "--json"]),
    (
        "gdrive connections create",
        lambda f: ["gdrive", "connections", "create", "--token-file", str(f["token"]), "--json"],
    ),
    (
        "gdrive connections update",
        lambda f: [
            "gdrive",
            "connections",
            "update",
            "gconn_1234567890abcdef",
            "--token-file",
            str(f["token"]),
            "--json",
        ],
    ),
    (
        "gdrive connections delete",
        lambda f: ["gdrive", "connections", "delete", "gconn_1234567890abcdef", "--yes", "--json"],
    ),
    ("gdrive watches list", lambda f: ["gdrive", "watches", "list", "--json"]),
    ("gdrive watches show", lambda f: ["gdrive", "watches", "show", "gwatch_1234567890abcdef", "--json"]),
    (
        "gdrive watches create",
        lambda f: [
            "gdrive",
            "watches",
            "create",
            "--connection-id",
            "gconn_1234567890abcdef",
            "--input-folder",
            "folder_in_001",
            "--output-folder",
            "folder_out_002",
            "--json",
        ],
    ),
    (
        "gdrive watches update",
        lambda f: ["gdrive", "watches", "update", "gwatch_1234567890abcdef", "--pause", "--json"],
    ),
    (
        "gdrive watches delete",
        lambda f: ["gdrive", "watches", "delete", "gwatch_1234567890abcdef", "--yes", "--json"],
    ),
    ("gdrive watches sync", lambda f: ["gdrive", "watches", "sync", "gwatch_1234567890abcdef", "--json"]),
    ("gdrive items list", lambda f: ["gdrive", "items", "list", "--json"]),
    ("gdrive items show", lambda f: ["gdrive", "items", "show", "gitem_1234567890abcdef", "--json"]),
    (
        "gdrive items writeback",
        lambda f: ["gdrive", "items", "writeback", "gitem_1234567890abcdef", "--approve", "--json"],
    ),
    # Consistent characters & photo-to-effect clips (VS-10-008)
    ("characters rigs", lambda f: ["characters", "rigs", "--json"]),
    ("characters list", lambda f: ["characters", "list", "--json"]),
    ("characters show", lambda f: ["characters", "show", "11111111-1111-4111-8111-111111111111", "--json"]),
    ("characters create", lambda f: ["characters", "create", "Captain Bobbin", "--kind", "rig", "--json"]),
    (
        "characters update",
        lambda f: ["characters", "update", "11111111-1111-4111-8111-111111111111", "--name", "Bobbin v2", "--json"],
    ),
    (
        "characters add-reference",
        lambda f: [
            "characters",
            "add-reference",
            "11111111-1111-4111-8111-111111111111",
            str(f["logo_png"]),
            "--json",
        ],
    ),
    (
        "characters set-rig",
        lambda f: [
            "characters",
            "set-rig",
            "11111111-1111-4111-8111-111111111111",
            "--svg",
            str(f["svg_file"]),
            "--manifest",
            str(f["json_obj"]),
            "--json",
        ],
    ),
    ("characters train", lambda f: ["characters", "train", "11111111-1111-4111-8111-111111111111", "--json"]),
    (
        "characters pose-sheet",
        lambda f: [
            "characters",
            "pose-sheet",
            "11111111-1111-4111-8111-111111111111",
            "-o",
            str(f["tmp"] / "pose_sheet.png"),
            "--json",
        ],
    ),
    (
        "characters render-job",
        lambda f: ["characters", "render-job", "11111111-1111-4111-8111-111111111111", "How clouds form", "--json"],
    ),
    (
        "characters delete",
        lambda f: ["characters", "delete", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    ("photo-effects presets", lambda f: ["photo-effects", "presets", "--json"]),
    (
        "photo-effects create",
        lambda f: [
            "photo-effects",
            "create",
            "--character-id",
            "11111111-1111-4111-8111-111111111111",
            "--effect",
            "ken_burns_zoom_in",
            "--json",
        ],
    ),
    ("photo-effects list", lambda f: ["photo-effects", "list", "--json"]),
    ("photo-effects show", lambda f: ["photo-effects", "show", "22222222-2222-4222-8222-222222222222", "--json"]),
    (
        "photo-effects download",
        lambda f: [
            "photo-effects",
            "download",
            "22222222-2222-4222-8222-222222222222",
            "-o",
            str(f["tmp"] / "pe.mp4"),
            "--json",
        ],
    ),
    (
        "photo-effects delete",
        lambda f: ["photo-effects", "delete", "22222222-2222-4222-8222-222222222222", "--yes", "--json"],
    ),
    (
        "intel profile",
        lambda _f: ["intel", "profile", "https://cdn.example.test/ref.mp4", "--no-wait", "--json"],
    ),
    ("intel profiles list", lambda _f: ["intel", "profiles", "list", "--json"]),
    (
        "intel profiles show",
        lambda _f: ["intel", "profiles", "show", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "intel profiles delete",
        lambda _f: ["intel", "profiles", "delete", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    (
        "intel format-profiles analyze",
        lambda _f: ["intel", "format-profiles", "analyze", "--transcript", "hello world", "--json"],
    ),
    ("intel format-profiles list", lambda _f: ["intel", "format-profiles", "list", "--json"]),
    (
        "intel format-profiles show",
        lambda _f: ["intel", "format-profiles", "show", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    ("intel topic-demand", lambda _f: ["intel", "topic-demand", "joinery", "--json"]),
    ("intel niche", lambda _f: ["intel", "niche", "woodworking", "--seed", "joinery", "--json"]),
    # Talking AI avatar presenters (VS-10-004)
    ("avatars stock", lambda _f: ["avatars", "stock", "--json"]),
    ("avatars stock-show", lambda _f: ["avatars", "stock-show", "aria-studio", "--json"]),
    ("avatars providers", lambda _f: ["avatars", "providers", "--json"]),
    (
        "avatars provider-set",
        lambda _f: [
            "avatars",
            "provider-set",
            "musetalk_http",
            "--base-url",
            "https://lipsync.example.com",
            "--approve-live",
            "--json",
        ],
    ),
    ("avatars provider-delete", lambda _f: ["avatars", "provider-delete", "musetalk_http", "--yes", "--json"]),
    (
        "avatars custom-create",
        lambda f: [
            "avatars",
            "custom-create",
            "--name",
            "Alex",
            "--image",
            str(f["logo_png"]),
            "--license-attestation",
            "Owned commercial portrait",
            "--subject-name",
            "Alex Rivera",
            "--attested-by",
            "Alex Rivera",
            "--attested-at",
            "2026-12-13T12:00:00Z",
            "--consent-scope",
            "Recorded consent for commercial AI avatar videos",
            "--json",
        ],
    ),
    ("avatars custom-list", lambda _f: ["avatars", "custom-list", "--json"]),
    ("avatars custom-show", lambda _f: ["avatars", "custom-show", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "--json"]),
    (
        "avatars custom-delete",
        lambda _f: ["avatars", "custom-delete", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "--yes", "--json"],
    ),
    (
        "avatars create",
        lambda _f: [
            "avatars",
            "create",
            "--avatar",
            "aria-studio",
            "--title",
            "Launch",
            "--script",
            "Welcome to our launch briefing.",
            "--json",
        ],
    ),
    ("avatars list", lambda _f: ["avatars", "list", "--json"]),
    ("avatars show", lambda _f: ["avatars", "show", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "--json"]),
    (
        "avatars update",
        lambda _f: ["avatars", "update", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "--title", "Updated", "--json"],
    ),
    (
        "avatars delete",
        lambda _f: ["avatars", "delete", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "--yes", "--json"],
    ),
    ("avatars render", lambda _f: ["avatars", "render", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "--json"]),
    ("avatars disclosure", lambda _f: ["avatars", "disclosure", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "--json"]),
    (
        "avatars download",
        lambda f: [
            "avatars",
            "download",
            "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            "--file",
            "output.mp4",
            "-o",
            str(f["dl"]),
            "--json",
        ],
    ),
    # Voice Studio: cloning, design, and voice changer (VS-10-006)
    ("voice-studio models", lambda f: ["voice-studio", "models", "--json"]),
    ("voice-studio consent-phrase", lambda f: ["voice-studio", "consent-phrase", "--speaker-name", "Alex", "--json"]),
    ("voice-studio list", lambda f: ["voice-studio", "list", "--json"]),
    ("voice-studio show", lambda f: ["voice-studio", "show", "11111111-1111-4111-8111-111111111111", "--json"]),
    (
        "voice-studio clone",
        lambda f: [
            "voice-studio",
            "clone",
            "My Voice",
            "--sample-upload-id",
            "22222222-2222-4222-8222-222222222222",
            "--consent-upload-id",
            "33333333-3333-4333-8333-333333333333",
            "--consent-phrase-id",
            "vc-consent-0123456789abcdef",
            "--speaker-name",
            "Alex",
            "--rights-holder",
            "Alex",
            "--recorded-transcript",
            "I, Alex, am the account holder and I authorize Video Studio to clone my voice for my private workspace.",
            "--statement",
            "I am the account holder and authorize cloning my own voice.",
            "--account-holder",
            "--json",
        ],
    ),
    (
        "voice-studio design",
        lambda f: [
            "voice-studio",
            "design",
            "Warm Narrator",
            "--description",
            "Warm calm British female documentary narrator",
            "--json",
        ],
    ),
    (
        "voice-studio update",
        lambda f: ["voice-studio", "update", "11111111-1111-4111-8111-111111111111", "--name", "Updated", "--json"],
    ),
    (
        "voice-studio delete",
        lambda f: ["voice-studio", "delete", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    (
        "voice-studio preview",
        lambda f: [
            "voice-studio",
            "preview",
            "11111111-1111-4111-8111-111111111111",
            "-o",
            str(f["dl"]),
            "--json",
        ],
    ),
    (
        "voice-studio synthesize",
        lambda f: [
            "voice-studio",
            "synthesize",
            "11111111-1111-4111-8111-111111111111",
            "--text",
            "Hello world",
            "--json",
        ],
    ),
    (
        "voice-studio change",
        lambda f: [
            "voice-studio",
            "change",
            "--source-upload-id",
            "22222222-2222-4222-8222-222222222222",
            "--target-voice",
            "custom:11111111-1111-4111-8111-111111111111",
            "--speaker-name",
            "Alex",
            "--rights-holder",
            "Alex",
            "--statement",
            "I consent to voice conversion for this audio.",
            "--json",
        ],
    ),
    ("voice-studio changes", lambda f: ["voice-studio", "changes", "--json"]),
    (
        "voice-studio change-show",
        lambda f: ["voice-studio", "change-show", "44444444-4444-4444-8444-444444444444", "--json"],
    ),
    (
        "voice-studio change-download",
        lambda f: [
            "voice-studio",
            "change-download",
            "44444444-4444-4444-8444-444444444444",
            "-o",
            str(f["dl"]),
            "--json",
        ],
    ),
    (
        "voice-studio change-delete",
        lambda f: ["voice-studio", "change-delete", "44444444-4444-4444-8444-444444444444", "--yes", "--json"],
    ),
    # Long-form 16:9 jobs (VS-15-003)
    ("longform policy", lambda _f: ["longform", "policy", "--json"]),
    ("longform templates", lambda _f: ["longform", "templates", "--json"]),
    (
        "longform validate",
        lambda _f: [
            "longform",
            "validate",
            "--template",
            "landscape-explainer",
            "--orientation",
            "16:9",
            "--duration",
            "240",
            "--json",
        ],
    ),
    (
        "longform create",
        lambda _f: [
            "longform",
            "create",
            "--template",
            "landscape-explainer",
            "--topic",
            "Distributed queues",
            "--duration",
            "240",
            "--json",
        ],
    ),
    ("longform list", lambda _f: ["longform", "list", "--json"]),
    ("longform show", lambda _f: ["longform", "show", "11111111-1111-4111-8111-111111111111", "--json"]),
    ("longform cancel", lambda _f: ["longform", "cancel", "11111111-1111-4111-8111-111111111111", "--yes", "--json"]),
    ("longform verify", lambda _f: ["longform", "verify", "11111111-1111-4111-8111-111111111111", "--json"]),
    (
        "longform download",
        lambda f: [
            "longform",
            "download",
            "11111111-1111-4111-8111-111111111111",
            "--file",
            "output.mp4",
            "-o",
            str(f["dl"]),
            "--yes",
            "--json",
        ],
    ),
    # Custom self-avatars (VS-10-005)
    ("self-avatars consent-template", lambda _f: ["self-avatars", "consent-template", "--json"]),
    (
        "self-avatars create",
        lambda f: [
            "self-avatars",
            "create",
            "--name",
            "Alex Studio Self",
            "--account-holder",
            "Alex Rivera",
            "--video",
            str(f["mp4"]),
            "--consent-recording",
            str(f["wav"]),
            "--confirm-self",
            "--spoken-statement",
            "I, Alex Rivera, consent to creating an AI avatar of myself.",
            "--rights-confirmation",
            "I own this recording and my likeness.",
            "--json",
        ],
    ),
    ("self-avatars list", lambda _f: ["self-avatars", "list", "--json"]),
    ("self-avatars show", lambda _f: ["self-avatars", "show", "11111111-1111-4111-8111-111111111111", "--json"]),
    (
        "self-avatars update",
        lambda _f: ["self-avatars", "update", "11111111-1111-4111-8111-111111111111", "--name", "Renamed", "--json"],
    ),
    (
        "self-avatars delete",
        lambda _f: ["self-avatars", "delete", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    ("self-avatars consent", lambda _f: ["self-avatars", "consent", "11111111-1111-4111-8111-111111111111", "--json"]),
    (
        "self-avatars media",
        lambda f: [
            "self-avatars",
            "media",
            "11111111-1111-4111-8111-111111111111",
            "portrait.png",
            "-o",
            str(f["preview"]),
            "--yes",
            "--json",
        ],
    ),
    (
        "self-avatars render",
        lambda _f: [
            "self-avatars",
            "render",
            "11111111-1111-4111-8111-111111111111",
            "--title",
            "Weekly Update",
            "--script",
            "Hello from my custom self avatar.",
            "--yes",
            "--json",
        ],
    ),
    ("self-avatars renders", lambda _f: ["self-avatars", "renders", "11111111-1111-4111-8111-111111111111", "--json"]),
    (
        "self-avatars render-show",
        lambda _f: [
            "self-avatars",
            "render-show",
            "11111111-1111-4111-8111-111111111111",
            "22222222-2222-4222-8222-222222222222",
            "--json",
        ],
    ),
    (
        "self-avatars provenance",
        lambda _f: [
            "self-avatars",
            "provenance",
            "11111111-1111-4111-8111-111111111111",
            "22222222-2222-4222-8222-222222222222",
            "--json",
        ],
    ),
    (
        "self-avatars download",
        lambda f: [
            "self-avatars",
            "download",
            "11111111-1111-4111-8111-111111111111",
            "22222222-2222-4222-8222-222222222222",
            "output.mp4",
            "-o",
            str(f["dl"]),
            "--yes",
            "--json",
        ],
    ),
    (
        "self-avatars render-delete",
        lambda _f: [
            "self-avatars",
            "render-delete",
            "11111111-1111-4111-8111-111111111111",
            "22222222-2222-4222-8222-222222222222",
            "--yes",
            "--json",
        ],
    ),
    ("music models", lambda f: ["music", "models", "--json"]),
    ("music estimate", lambda f: ["music", "estimate", "uplifting synthwave", "--json"]),
    ("music generate", lambda f: ["music", "generate", "uplifting synthwave", "--json"]),
    ("music list", lambda f: ["music", "list", "--json"]),
    ("music show", lambda f: ["music", "show", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "--json"]),
    (
        "music download",
        lambda f: ["music", "download", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "-o", str(f["dl"]), "--json"],
    ),
    (
        "music save-to-library",
        lambda f: ["music", "save-to-library", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "--json"],
    ),
    (
        "music render",
        lambda f: ["music", "render", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "Ocean tides", "--json"],
    ),
    (
        "music delete",
        lambda f: ["music", "delete", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "--yes", "--json"],
    ),
    ("link-imports platforms", lambda _f: ["link-imports", "platforms", "--json"]),
    (
        "link-imports inspect",
        lambda _f: ["link-imports", "inspect", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "--json"],
    ),
    (
        "link-imports create",
        lambda _f: [
            "link-imports",
            "create",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "--rights-attested",
            "--rights-statement",
            "I own the copyright to this video and authorize Video Studio to import it.",
            "--attested-by",
            "creator@example.com",
            "--json",
        ],
    ),
    ("link-imports list", lambda _f: ["link-imports", "list", "--json"]),
    (
        "link-imports show",
        lambda _f: ["link-imports", "show", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "link-imports provenance",
        lambda _f: ["link-imports", "provenance", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "link-imports caption",
        lambda _f: ["link-imports", "caption", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "link-imports delete",
        lambda _f: ["link-imports", "delete", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    ("storyboard create", lambda f: ["storyboard", "create", str(f["json_obj"]), "--json"]),
    (
        "storyboard draft",
        lambda _f: [
            "storyboard",
            "draft",
            "--title",
            "Solis Mini",
            "--brief",
            "Compact solar lantern launch.",
            "--json",
        ],
    ),
    ("storyboard import", lambda f: ["storyboard", "import", str(f["topics"]), "--json"]),
    ("storyboard list", lambda _f: ["storyboard", "list", "--json"]),
    ("storyboard show", lambda _f: ["storyboard", "show", "11111111-1111-4111-8111-111111111111", "--json"]),
    ("storyboard validate", lambda _f: ["storyboard", "validate", "11111111-1111-4111-8111-111111111111", "--json"]),
    (
        "storyboard approve",
        lambda _f: ["storyboard", "approve", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    ("storyboard compile", lambda _f: ["storyboard", "compile", "11111111-1111-4111-8111-111111111111", "--json"]),
    (
        "storyboard render",
        lambda _f: ["storyboard", "render", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    ("storyboard export", lambda _f: ["storyboard", "export", "11111111-1111-4111-8111-111111111111", "--json"]),
    (
        "storyboard delete",
        lambda _f: ["storyboard", "delete", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    ("storyboard schema", lambda _f: ["storyboard", "schema", "--json"]),
    (
        "channel-studio wizard research",
        lambda f: ["channel-studio", "wizard", "research", "animal facts", "--json"],
    ),
    (
        "channel-studio wizard style-frame",
        lambda f: [
            "channel-studio",
            "wizard",
            "style-frame",
            "--niche",
            "animal facts",
            "--look",
            "3d animated",
            "--json",
        ],
    ),
    (
        "channel-studio wizard voice-samples",
        lambda f: ["channel-studio", "wizard", "voice-samples", "--niche", "animal facts", "--json"],
    ),
    ("channel-studio list", lambda f: ["channel-studio", "list", "--json"]),
    (
        "channel-studio create",
        lambda f: [
            "channel-studio",
            "create",
            "--slug",
            "animal-facts",
            "--name",
            "Animal Facts",
            "--niche",
            "animal facts",
            "--json",
        ],
    ),
    (
        "channel-studio show",
        lambda f: ["channel-studio", "show", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "channel-studio update",
        lambda f: ["channel-studio", "update", "11111111-1111-4111-8111-111111111111", "--name", "Animals", "--json"],
    ),
    (
        "channel-studio delete",
        lambda f: ["channel-studio", "delete", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    (
        "channel-studio art",
        lambda f: ["channel-studio", "art", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "channel-studio episode create",
        lambda f: [
            "channel-studio",
            "episode",
            "create",
            "11111111-1111-4111-8111-111111111111",
            "--topic",
            "Axolotl",
            "--no-render",
            "--json",
        ],
    ),
    ("channel-studio episode list", lambda f: ["channel-studio", "episode", "list", "--json"]),
    (
        "channel-studio episode show",
        lambda f: ["channel-studio", "episode", "show", "22222222-2222-4222-8222-222222222222", "--json"],
    ),
    (
        "channel-studio episode approve",
        lambda f: ["channel-studio", "episode", "approve", "22222222-2222-4222-8222-222222222222", "--json"],
    ),
    (
        "channel-studio episode reject",
        lambda f: ["channel-studio", "episode", "reject", "22222222-2222-4222-8222-222222222222", "--json"],
    ),
    (
        "channel-studio episode download",
        lambda f: [
            "channel-studio",
            "episode",
            "download",
            "22222222-2222-4222-8222-222222222222",
            "output.mp4",
            "-o",
            str(f["tmp"] / "cs_ep.mp4"),
            "--json",
        ],
    ),
    (
        "channel-studio batch create",
        lambda f: [
            "channel-studio",
            "batch",
            "create",
            "11111111-1111-4111-8111-111111111111",
            "--topics",
            "Axolotl",
            "--json",
        ],
    ),
    ("channel-studio batch list", lambda f: ["channel-studio", "batch", "list", "--json"]),
    (
        "channel-studio batch show",
        lambda f: ["channel-studio", "batch", "show", "33333333-3333-4333-8333-333333333333", "--json"],
    ),
    (
        "channel-studio packaging generate",
        lambda f: ["channel-studio", "packaging", "generate", "22222222-2222-4222-8222-222222222222", "--json"],
    ),
    (
        "channel-studio packaging legibility",
        lambda f: ["channel-studio", "packaging", "legibility", str(f["logo_png"]), "--json"],
    ),
    (
        "channel-studio packaging edit-region",
        lambda f: [
            "channel-studio",
            "packaging",
            "edit-region",
            "22222222-2222-4222-8222-222222222222",
            "--instruction",
            "brighten leg",
            "--json",
        ],
    ),
    ("colab status", lambda f: ["colab", "status", "--json"]),
    ("colab models", lambda f: ["colab", "models", "--json"]),
    ("colab usage", lambda f: ["colab", "usage", "--json"]),
    ("colab jobs list", lambda f: ["colab", "jobs", "list", "--json"]),
    (
        "colab jobs show",
        lambda f: ["colab", "jobs", "show", "55555555-5555-4555-8555-555555555555", "--json"],
    ),
    (
        "colab comfyui-image",
        lambda f: ["colab", "comfyui-image", "--prompt", "curious axolotl", "--json"],
    ),
    (
        "colab comfyui-video",
        lambda f: ["colab", "comfyui-video", "--prompt", "orbit", "--json"],
    ),
    (
        "colab blender-render",
        lambda f: ["colab", "blender-render", "--script", str(f["pipe"]), "--json"],
    ),
    ("colab disconnect", lambda f: ["colab", "disconnect", "colab-l4-abc123", "--json"]),
    # Researched script mode (VS-15-004)
    (
        "researched-scripts generate",
        lambda _f: ["researched-scripts", "generate", "Why loss aversion shapes choices", "--json"],
    ),
    (
        "researched-scripts rubric",
        lambda _f: ["researched-scripts", "rubric", "--run-id", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    ("researched-scripts list", lambda _f: ["researched-scripts", "list", "--json"]),
    (
        "researched-scripts show",
        lambda _f: ["researched-scripts", "show", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "researched-scripts render",
        lambda _f: ["researched-scripts", "render", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "researched-scripts delete",
        lambda _f: ["researched-scripts", "delete", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    # Opportunity ranker & format cost envelopes (VS-15-008)
    (
        "opportunities envelopes set",
        lambda _f: [
            "opportunities",
            "envelopes",
            "set",
            "illustrated-explainer",
            "--prog-min",
            "5",
            "--prog-max",
            "25",
            "--gen-min",
            "40",
            "--gen-max",
            "120",
            "--json",
        ],
    ),
    ("opportunities envelopes list", lambda _f: ["opportunities", "envelopes", "list", "--json"]),
    (
        "opportunities envelopes show",
        lambda _f: ["opportunities", "envelopes", "show", "illustrated-explainer", "--json"],
    ),
    (
        "opportunities envelopes delete",
        lambda _f: ["opportunities", "envelopes", "delete", "illustrated-explainer", "--yes", "--json"],
    ),
    (
        "opportunities rank",
        lambda f: ["opportunities", "rank", "--input", str(f["opportunity_input"]), "--use-offline-provider", "--json"],
    ),
    ("opportunities list", lambda _f: ["opportunities", "list", "--json"]),
    (
        "opportunities show",
        lambda _f: ["opportunities", "show", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "opportunities delete",
        lambda _f: ["opportunities", "delete", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    (
        "director run",
        lambda f: ["director", "run", "Why the House is frozen at 435 seats", "--format", "16:9", "--json"],
    ),
    ("director list", lambda f: ["director", "list", "--json"]),
    (
        "director status",
        lambda f: ["director", "status", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "director log",
        lambda f: ["director", "log", "11111111-1111-4111-8111-111111111111", "--json"],
    ),
    (
        "director approve",
        lambda f: ["director", "approve", "11111111-1111-4111-8111-111111111111", "--yes", "--json"],
    ),
    (
        "director download",
        lambda f: [
            "director",
            "download",
            "11111111-1111-4111-8111-111111111111",
            "SOURCES.md",
            "-o",
            str(f["dl"]),
            "--json",
        ],
    ),
]


@pytest.fixture
def sweep_env(monkeypatch, tmp_path):
    monkeypatch.setenv("VS_API_URL", "https://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_test_key")
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", cfg_path)
    # keys rotate refuses when VS_API_KEY is set; save config and keep a helper
    cfg_path.write_text(json.dumps({"url": "https://api.example", "api_key": "vs_test_key"}), encoding="utf-8")
    _install_http(monkeypatch, _sweep_http_handler)
    monkeypatch.setattr(
        "video_studio.cli._client_for",
        lambda url, key: Client(
            ClientConfig(url, key),
            http=httpx.Client(
                base_url=url,
                headers={"Authorization": f"Bearer {key}"},
                transport=httpx.MockTransport(_sweep_http_handler),
            ),
        ),
    )
    # Stub doctor's local ffmpeg check so doctor returns 0 deterministically in offline sweep
    from video_studio.menu.logic import Check

    monkeypatch.setattr(
        "video_studio.menu.logic.run_doctor",
        lambda _client: [Check("API health", True, "ok")],
    )

    wav = tmp_path / "voice.wav"
    wav.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 28)
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 16)
    ttf = tmp_path / "font.ttf"
    ttf.write_bytes(b"\x00\x01\x00\x00" + b"\x00" * 16)
    topics = tmp_path / "topics.txt"
    topics.write_text("Ocean tides\n", encoding="utf-8")
    srt = tmp_path / "sub.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:25,000\nOcean tides move every six hours.\n", encoding="utf-8")
    cred = tmp_path / "cred.json"
    cred.write_text(
        json.dumps({"client_id": "cid", "client_secret": "csec", "refresh_token": "rtok"}),
        encoding="utf-8",
    )
    cred.chmod(0o600)
    token = tmp_path / "social-token.txt"
    token.write_text("tt-access-token-sweep\n", encoding="utf-8")
    token.chmod(0o600)
    json_obj = tmp_path / "req.json"
    json_obj.write_text(json.dumps({"design_id": "d1"}), encoding="utf-8")
    pipe_file = tmp_path / "part.pipe"
    pipe_file.write_text("box 1 1 1\n", encoding="utf-8")
    glb_file = tmp_path / "mesh.glb"
    glb_file.write_bytes(b"glTF\x02\x00\x00\x00" + b"\x00" * 24)
    glossary_file = tmp_path / "glossary.json"
    glossary_file.write_text(json.dumps([{"src": "K8s", "tgt": "K8s"}]), encoding="utf-8")
    render_spec_file = tmp_path / "render-spec.json"
    render_spec_file.write_text(json.dumps({"schema_version": "1", "tracks": []}), encoding="utf-8")
    template_rows_file = tmp_path / "template-rows.json"
    template_rows_file.write_text(json.dumps([{"title": "Hi"}]), encoding="utf-8")
    logo_png = tmp_path / "logo.png"
    logo_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    svg_file = tmp_path / "character.svg"
    svg_file.write_text('<svg viewBox="0 0 100 100"/>', encoding="utf-8")
    demo_boxes = tmp_path / "demo-boxes.json"
    demo_boxes.write_text(json.dumps([{"x": 100, "y": 100, "width": 200, "height": 48}]), encoding="utf-8")
    opportunity_input = tmp_path / "opportunity-input.json"
    opportunity_input.write_text(
        json.dumps(
            {
                "candidates": [
                    {
                        "topic": "Canal lock physics",
                        "audience": "STEM learners",
                        "original_angle": "Cutaway animation",
                        "format": "illustrated-explainer",
                        "views": 250000,
                        "age_days": 14,
                        "channel_subscribers": 200000,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    return {
        "tmp": tmp_path,
        "wav": wav,
        "mp4": mp4,
        "ttf": ttf,
        "logo_png": logo_png,
        "svg_file": svg_file,
        "topics": topics,
        "srt": srt,
        "cred": cred,
        "json_obj": json_obj,
        "pipe": pipe_file,
        "glb": glb_file,
        "shot_mp4": tmp_path / "shot.mp4",
        "glossary": glossary_file,
        "render_spec": render_spec_file,
        "template_rows": template_rows_file,
        "frame_png": tmp_path / "frame.png",
        "out": out_dir,
        "preview": tmp_path / "preview.png",
        "dl": tmp_path / "downloaded.bin",
        "token": token,
        "demo_boxes": demo_boxes,
        "opportunity_input": opportunity_input,
    }


def test_json_sweep_covers_every_http_cli_command():
    """Fail if a new CLI command is registered without being added to SWEEP_COMMANDS (or EXEMPT_NON_HTTP_COMMANDS)."""
    all_cmds = _collect_leaf_commands(cli.build_parser())
    covered = {name for name, _ in SWEEP_COMMANDS}
    missing = sorted(all_cmds - covered - EXEMPT_NON_HTTP_COMMANDS)
    assert not missing, f"CLI commands missing from --json sweep: {missing}"


@pytest.mark.parametrize(("cmd_name", "argv_fn"), SWEEP_COMMANDS, ids=[name for name, _ in SWEEP_COMMANDS])
def test_every_command_json_emits_exactly_one_json_document(cmd_name, argv_fn, sweep_env, monkeypatch, capsys):
    if cmd_name == "keys rotate":
        monkeypatch.delenv("VS_API_KEY", raising=False)
    rc = cli.main(argv_fn(sweep_env))
    captured = capsys.readouterr()
    assert rc == 0, f"{cmd_name} exited {rc}; stderr={captured.err!r} stdout={captured.out!r}"
    assert_single_json_doc(captured.out)


def test_make_json_with_voiceover_writes_status_to_stderr_not_stdout(sweep_env, capsys):
    """P1 regression: `make --voiceover FILE --json` must write voiceover status to stderr, never stdout."""
    # --no-wait path
    rc = cli.main(["make", "Ocean tides", "--voiceover", str(sweep_env["wav"]), "--no-wait", "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    doc = assert_single_json_doc(captured.out)
    assert doc["id"] == "11111111-1111-4111-8111-111111111111"
    assert "voiceover" in captured.err
    assert "ready:" in captured.err

    # --wait (default) path
    rc = cli.main(
        ["make", "Ocean tides", "--voiceover", str(sweep_env["wav"]), "--out", str(sweep_env["out"]), "--json"]
    )
    captured = capsys.readouterr()
    assert rc == 0
    doc = assert_single_json_doc(captured.out)
    assert doc["status"] == "succeeded"
    assert "files" in doc
    assert "voiceover" in captured.err


def test_caption_json_writes_status_to_stderr_not_stdout(sweep_env, capsys):
    rc = cli.main(["caption", str(sweep_env["mp4"]), "--out", str(sweep_env["out"]), "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    doc = assert_single_json_doc(captured.out)
    assert doc["status"] == "succeeded"
    assert doc["upload"]["id"] == "22222222-2222-4222-8222-222222222222"
    assert "upload" in captured.err


def test_youtube_login_and_publish_json_emit_single_json_document(sweep_env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "YT_DIR", sweep_env["tmp"])
    monkeypatch.setattr("video_studio.youtube.login", lambda *a, **kw: None)
    secrets_file = sweep_env["tmp"] / "client_secret.json"
    secrets_file.write_text("{}", encoding="utf-8")

    rc = cli.main(["youtube", "login", "--client-secrets", str(secrets_file), "--no-browser", "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    doc = assert_single_json_doc(captured.out)
    assert doc["connected"] is True

    monkeypatch.setattr("video_studio.youtube.load_credentials", lambda _p: object())
    monkeypatch.setattr(
        "video_studio.render.probe",
        lambda _p: {"streams": [{"codec_type": "video", "width": 1080, "height": 1920}]},
    )
    monkeypatch.setattr("video_studio.youtube.upload", lambda _c, _v, _b, progress=None: "yt_vid_1")

    rc = cli.main(["publish", "11111111-1111-4111-8111-111111111111", "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    doc = assert_single_json_doc(captured.out)
    assert doc["video_id"] == "yt_vid_1"


def test_demo_json_emits_single_json_document(sweep_env, monkeypatch, capsys):
    monkeypatch.setattr(
        "video_studio.render.probe",
        lambda _p: {
            "streams": [
                {"codec_type": "video", "width": 1080, "height": 1920, "codec_name": "h264"},
                {"codec_type": "audio", "codec_name": "aac"},
            ],
            "format": {"duration": "15.0"},
        },
    )
    monkeypatch.setattr(
        "video_studio.cli._download_files",
        lambda _c, job, out_root: _write_demo_files(out_root),
    )
    rc = cli.main(["demo", "--out", str(sweep_env["out"]), "--json"])
    captured = capsys.readouterr()
    assert rc in (0, 1)
    doc = assert_single_json_doc(captured.out)
    assert "passed" in doc and isinstance(doc["checks"], list)


def _write_demo_files(out_root: Path) -> dict[str, Path]:
    from video_studio.timeline import Timeline

    out_root.mkdir(parents=True, exist_ok=True)
    mp4 = out_root / "output.mp4"
    mp4.write_bytes(b"mp4")
    srt = out_root / "captions.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nOne\n\n2\n00:00:01,000 --> 00:00:02,000\nTwo\n", encoding="utf-8")
    tl = out_root / "timeline.json"
    tl.write_text(Timeline(duration_ms=15000, assets=[], items=[]).model_dump_json(), encoding="utf-8")
    return {"output.mp4": mp4, "captions.srt": srt, "timeline.json": tl}


def test_styles_root_command_json_emits_single_json_document(sweep_env, capsys):
    rc = cli.main(["styles", "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    doc = assert_single_json_doc(captured.out)
    assert "types" in doc and "models" in doc


def test_local_audio_spectrogram_and_enhance_json_success_and_error(tmp_path, capsys):
    """Finding 14: local media commands emit valid single-doc JSON on success and structured JSON errors."""
    import subprocess

    clip = tmp_path / "sample.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x1e293b:s=360x640:r=24:d=2.0",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=2.0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(clip),
        ],
        check=True,
        capture_output=True,
    )

    # 1. `audio spectrogram --json` success on real local file
    spec_png = tmp_path / "spec.png"
    rc = cli.main(
        ["audio", "spectrogram", str(clip), "-o", str(spec_png), "--width", "320", "--height", "160", "--json"]
    )
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    doc = assert_single_json_doc(cap.out)
    assert doc["output"] == str(spec_png) and doc["bytes"] > 0 and spec_png.is_file()

    # 2. `audio spectrogram --json` structured JSON error on missing file
    rc_err = cli.main(
        ["audio", "spectrogram", str(tmp_path / "missing.wav"), "-o", str(tmp_path / "bad.png"), "--json"]
    )
    cap_err = capsys.readouterr()
    assert rc_err != 0
    err_doc = assert_single_json_doc(cap_err.err or cap_err.out)
    assert "error" in err_doc

    # 3. `enhance --json` success with default style (no --style flag) on real local file
    ts_file = tmp_path / "words.json"
    ts_file.write_text(
        json.dumps(
            [{"text": "money", "start_ms": 200, "end_ms": 600}, {"text": "fast", "start_ms": 700, "end_ms": 1100}]
        ),
        encoding="utf-8",
    )
    out_mp4 = tmp_path / "enhanced.mp4"
    rc_enh = cli.main(["enhance", str(clip), "-o", str(out_mp4), "--timestamps", str(ts_file), "--json"])
    cap_enh = capsys.readouterr()
    assert rc_enh == 0, cap_enh.err
    enh_doc = assert_single_json_doc(cap_enh.out)
    assert enh_doc["output"] == str(out_mp4) and out_mp4.is_file()

    # 4. `enhance --json` option validation error emits structured JSON (no traceback)
    rc_bad = cli.main(["enhance", str(clip), "-o", str(tmp_path / "bad.mp4"), "--max-emojis", "-1", "--json"])
    cap_bad = capsys.readouterr()
    assert rc_bad != 0
    assert "Traceback" not in cap_bad.err and "Traceback" not in cap_bad.out
    bad_doc = assert_single_json_doc(cap_bad.err or cap_bad.out)
    assert "error" in bad_doc
