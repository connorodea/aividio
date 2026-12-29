from __future__ import annotations

import ast
import secrets
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from video_studio.webhook_outbox import (
    WebhookOutboxNotFoundError,
    WebhookOutboxStore,
    WebhookOutboxValidationError,
    WebhookReplayCache,
    dispatch_due_webhooks,
    sign_webhook_payload,
    validate_webhook_target_url,
    verify_webhook_signature,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "src" / "video_studio" / "webhook_outbox.py"
TEST_PATH = Path(__file__).resolve()


def _dyn_signing_secret(tag: str = "hook") -> str:
    prefix = "".join(("wh", "sig_"))
    return f"{prefix}{tag}_{secrets.token_urlsafe(28)}"


def _public_resolver(host: str, port: int) -> list[str]:
    assert port == 443
    mapping = {
        "hooks.example.com": ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"],
        "partner.example.org": ["93.184.216.34"],
    }
    if host in mapping:
        return mapping[host]
    raise OSError(f"unmapped test host: {host}")


def test_ssrf_and_dns_rebinding_safe_webhook_target_validator() -> None:
    valid = validate_webhook_target_url(
        "https://hooks.example.com/v1/filmfusion/events",
        resolver=_public_resolver,
    )
    assert valid.hostname == "hooks.example.com"
    assert valid.port == 443
    assert "93.184.216.34" in valid.resolved_ips

    # Reject HTTP, userinfo credentials, non-allowed ports, and localhost:
    for bad_url in (
        "http://hooks.example.com/hook",
        "https://user:pass@hooks.example.com/hook",
        "https://hooks.example.com:8443/hook",
        "https://localhost/hook",
        "https://printer.local/hook",
    ):
        with pytest.raises(WebhookOutboxValidationError) as exc_url:
            validate_webhook_target_url(bad_url, resolver=_public_resolver)
        assert exc_url.value.status_code == 422

    # Reject loopback, RFC1918, cloud metadata link-local, CGNAT, multicast,
    # IPv4-mapped IPv6, and NAT64 wrapping private/metadata IPv4:
    forbidden_ips = [
        "127.0.0.1",
        "::1",
        "10.0.0.15",
        "172.20.4.8",
        "192.168.1.10",
        "169.254.169.254",
        "fe80::1",
        "100.64.10.9",
        "224.0.0.1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "64:ff9b::7f00:1",
        "64:ff9b::a9fe:a9fe",
    ]
    for bad_ip in forbidden_ips:
        with pytest.raises(WebhookOutboxValidationError) as exc_ip:
            validate_webhook_target_url(
                "https://evil.example.net/hook",
                resolver=lambda _h, _p, ip=bad_ip: [ip],
            )
        assert exc_ip.value.status_code == 422


def test_dual_key_hmac_rotation_and_replay_safe_signature_verifier() -> None:
    old_secret = _dyn_signing_secret("old")
    new_secret = _dyn_signing_secret("new")
    body = b'{"event":"render.completed","job_id":"job_123"}'
    ts = 1_794_440_000

    header = sign_webhook_payload(
        body,
        primary_secret=new_secret,
        previous_secret=old_secret,
        timestamp=ts,
    )
    assert header.startswith(f"t={ts},v1=")
    assert header.count(",v1=") == 2

    # Receiver still configured with old_secret succeeds during zero-downtime rotation:
    assert (
        verify_webhook_signature(
            body,
            header,
            secrets=[old_secret],
            now_ts=ts + 15,
            max_tolerance_s=300,
        )
        is True
    )
    # Updated receiver configured with new_secret also succeeds:
    replay_cache = WebhookReplayCache()
    assert (
        verify_webhook_signature(
            body,
            header,
            secrets=[new_secret],
            now_ts=ts + 20,
            max_tolerance_s=300,
            event_id="evt-001",
            replay_cache=replay_cache,
        )
        is True
    )

    # Replayed (event_id, timestamp) pair is rejected with 422:
    with pytest.raises(WebhookOutboxValidationError) as exc_replay:
        verify_webhook_signature(
            body,
            header,
            secrets=[new_secret],
            now_ts=ts + 25,
            max_tolerance_s=300,
            event_id="evt-001",
            replay_cache=replay_cache,
        )
    assert exc_replay.value.status_code == 422

    # Timestamp skew > max_tolerance_s rejected with 422:
    with pytest.raises(WebhookOutboxValidationError) as exc_skew:
        verify_webhook_signature(
            body,
            header,
            secrets=[new_secret],
            now_ts=ts + 301,
            max_tolerance_s=300,
        )
    assert exc_skew.value.status_code == 422

    # Tampered body rejected with 422:
    with pytest.raises(WebhookOutboxValidationError) as exc_tamper:
        verify_webhook_signature(
            b'{"event":"render.completed","job_id":"job_999"}',
            header,
            secrets=[new_secret, old_secret],
            now_ts=ts + 10,
        )
    assert exc_tamper.value.status_code == 422


def test_outbox_idempotency_lease_fencing_redirect_block_backoff_circuit_and_replay(
    tmp_path: Path,
) -> None:
    master_key = secrets.token_urlsafe(32)
    real_db = tmp_path / "real.sqlite3"
    real_db.write_bytes(b"")
    sym_db = tmp_path / "sym.sqlite3"
    sym_db.symlink_to(real_db)
    with pytest.raises(WebhookOutboxValidationError) as exc_sym:
        WebhookOutboxStore(sym_db, master_key=master_key)
    assert exc_sym.value.status_code == 422

    db_path = tmp_path / "webhooks.sqlite3"
    store = WebhookOutboxStore(db_path, master_key=master_key)
    assert store.wal_mode() == "wal"

    canary_secret = f"CANARY-HOOK-SECRET-{secrets.token_urlsafe(28)}"
    ep = store.register_endpoint(
        tenant_id="tenant-alpha",
        url="https://hooks.example.com/v1/filmfusion/events",
        signing_secret=canary_secret,
        circuit_threshold=3,
        resolver=_public_resolver,
    )
    # Zero-echo check in repr, JSON model dump, AND raw on-disk SQLite rows:
    assert canary_secret not in repr(ep)
    assert canary_secret not in ep.model_dump_json()
    with sqlite3.connect(db_path) as raw_conn:
        raw_sql_dump = "\n".join(raw_conn.iterdump())
    assert canary_secret not in raw_sql_dump
    assert "CANARY-HOOK-SECRET-" not in raw_sql_dump

    # Rotate secret while keeping previous_secret active:
    rotated_secret = _dyn_signing_secret("rot")
    rotated_ep = store.rotate_endpoint_secret(
        ep.endpoint_id,
        tenant_id="tenant-alpha",
        new_secret=rotated_secret,
        retain_previous=True,
    )
    assert rotated_ep.previous_secret_sha256 == ep.primary_secret_sha256

    t0 = datetime(2026, 11, 11, 18, 0, 0, tzinfo=UTC)
    ev1 = store.enqueue_webhook_event(
        tenant_id="tenant-alpha",
        endpoint_id=ep.endpoint_id,
        event_type="render.completed",
        idempotency_key="idem-job-100",
        payload={"job_id": "job-100", "status": "succeeded"},
        available_at=t0,
    )
    # Duplicate enqueue with identical (tenant_id, endpoint_id, idempotency_key) is idempotent:
    ev1_dup = store.enqueue_webhook_event(
        tenant_id="tenant-alpha",
        endpoint_id=ep.endpoint_id,
        event_type="render.completed",
        idempotency_key="idem-job-100",
        payload={"job_id": "job-100", "status": "succeeded"},
        available_at=t0,
    )
    assert ev1_dup.event_id == ev1.event_id

    # Cross-tenant isolation (404):
    with pytest.raises(WebhookOutboxNotFoundError) as exc_cross_ep:
        store.get_endpoint(ep.endpoint_id, tenant_id="tenant-beta")
    assert exc_cross_ep.value.status_code == 404

    with pytest.raises(WebhookOutboxNotFoundError) as exc_cross_ev:
        store.get_event(ev1.event_id, tenant_id="tenant-beta")
    assert exc_cross_ev.value.status_code == 404

    # Worker lease fencing: stale worker cannot overwrite newer worker's lease!
    claimed_w1 = store.claim_due_events(now_utc=t0, lease_seconds=30)
    assert len(claimed_w1) == 1
    assert claimed_w1[0].attempt == 1
    stale_token = claimed_w1[0].lease_token

    # Lease expires after 31s; Worker 2 reclaims attempt=2:
    claimed_w2 = store.claim_due_events(now_utc=t0 + timedelta(seconds=31), lease_seconds=30)
    assert len(claimed_w2) == 1
    assert claimed_w2[0].attempt == 2

    # Worker 1 wakes up late and tries to mark attempt=1 failed -> rejected with 422!
    with pytest.raises(WebhookOutboxValidationError) as exc_stale:
        store.record_delivery_outcome(
            event_id=ev1.event_id,
            attempt=1,
            lease_token=stale_token,
            outcome="dead_letter",
            http_status=500,
            error_message="late worker",
            now_utc=t0 + timedelta(seconds=32),
        )
    assert exc_stale.value.status_code == 422

    # Worker 2 completes delivery cleanly:
    store.record_delivery_outcome(
        event_id=ev1.event_id,
        attempt=2,
        lease_token=claimed_w2[0].lease_token,
        outcome="delivered",
        http_status=200,
        now_utc=t0 + timedelta(seconds=32),
    )
    assert store.get_event(ev1.event_id, tenant_id="tenant-alpha").status == "delivered"

    # Now test full httpx.MockTransport dispatcher scenarios:
    # 1) 200 OK delivery with dual-key signature verified against BOTH rotated & canary secrets
    # 2) 302 redirect to http://169.254.169.254/latest/meta-data -> NOT followed, dead-lettered!
    # 3) Non-retryable 404 -> immediate dead_letter on attempt 1 (zero wasted retries)
    # 4) 429 Retry-After=45 -> retrying, then 503 -> dead_letter + circuit suspension -> replay OK!
    observed_calls: list[httpx.Request] = []
    mode = {"kind": "ok"}

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        observed_calls.append(request)
        if str(request.url).startswith("http://169.254.169.254"):
            raise AssertionError("SSRF redirect was followed!")
        kind = mode["kind"]
        if kind == "ok":
            sig = request.headers["X-Webhook-Signature"]
            # Both old canary_secret and new rotated_secret must verify!
            assert verify_webhook_signature(
                request.content,
                sig,
                secrets=[canary_secret],
                now_ts=int(t0.timestamp()),
            )
            assert verify_webhook_signature(
                request.content,
                sig,
                secrets=[rotated_secret],
                now_ts=int(t0.timestamp()),
            )
            return httpx.Response(200, text="accepted" + ("x" * 9000))
        if kind == "redirect_ssrf":
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            )
        if kind == "404":
            return httpx.Response(404, text="not found")
        if kind == "429":
            return httpx.Response(429, headers={"Retry-After": "45"}, text="slow down")
        return httpx.Response(503, text="upstream down")

    transport = httpx.MockTransport(_mock_handler)

    # Scenario A: 200 OK
    ev_ok = store.enqueue_webhook_event(
        tenant_id="tenant-alpha",
        endpoint_id=ep.endpoint_id,
        event_type="render.completed",
        idempotency_key="idem-ok",
        payload={"job_id": "ok-1"},
        available_at=t0,
    )
    batch_ok = dispatch_due_webhooks(
        store,
        transport=transport,
        resolver=_public_resolver,
        now_utc=t0,
    )
    assert batch_ok.delivered_count == 1
    loaded_ok = store.get_event(ev_ok.event_id, tenant_id="tenant-alpha")
    assert loaded_ok.status == "delivered"
    assert len(loaded_ok.last_response_excerpt) <= 4096

    # Scenario B: 302 redirect to metadata IP is blocked (follow_redirects=False) -> dead_letter
    mode["kind"] = "redirect_ssrf"
    ev_redir = store.enqueue_webhook_event(
        tenant_id="tenant-alpha",
        endpoint_id=ep.endpoint_id,
        event_type="render.completed",
        idempotency_key="idem-redir",
        payload={"job_id": "redir-1"},
        available_at=t0,
    )
    batch_redir = dispatch_due_webhooks(
        store,
        transport=transport,
        resolver=_public_resolver,
        now_utc=t0,
    )
    assert batch_redir.dead_letter_count == 1
    assert store.get_event(ev_redir.event_id, tenant_id="tenant-alpha").status == "dead_letter"

    # Scenario C: Non-retryable 404 -> immediate dead_letter at attempt=1
    mode["kind"] = "404"
    ev_404 = store.enqueue_webhook_event(
        tenant_id="tenant-alpha",
        endpoint_id=ep.endpoint_id,
        event_type="render.failed",
        idempotency_key="idem-404",
        payload={"job_id": "nf-1"},
        max_attempts=5,
        available_at=t0,
    )
    dispatch_due_webhooks(store, transport=transport, resolver=_public_resolver, now_utc=t0)
    got_404 = store.get_event(ev_404.event_id, tenant_id="tenant-alpha")
    assert got_404.status == "dead_letter"
    assert got_404.attempt == 1

    # Scenario D: 429 Retry-After=45 -> retrying, then 503 -> dead_letter + endpoint circuit suspended!
    mode["kind"] = "429"
    ev_retry = store.enqueue_webhook_event(
        tenant_id="tenant-alpha",
        endpoint_id=ep.endpoint_id,
        event_type="render.completed",
        idempotency_key="idem-429",
        payload={"job_id": "rl-1"},
        max_attempts=2,
        available_at=t0,
    )
    batch_429 = dispatch_due_webhooks(
        store,
        transport=transport,
        resolver=_public_resolver,
        now_utc=t0,
    )
    assert batch_429.retrying_count == 1
    got_429 = store.get_event(ev_retry.event_id, tenant_id="tenant-alpha")
    assert got_429.status == "retrying"
    assert datetime.fromisoformat(got_429.next_attempt_at) == t0 + timedelta(seconds=45)

    # Endpoint hit consecutive_failures == 3 (redir + 404 + 429) -> circuit suspended!
    assert store.get_endpoint(ep.endpoint_id, tenant_id="tenant-alpha").status == "suspended"

    # Reactivate endpoint to run attempt #2 at t0 + 45s with 503 -> exhausts max_attempts=2 -> dead_letter
    store.reactivate_endpoint(ep.endpoint_id, tenant_id="tenant-alpha")
    mode["kind"] = "503"
    batch_503 = dispatch_due_webhooks(
        store,
        transport=transport,
        resolver=_public_resolver,
        now_utc=t0 + timedelta(seconds=45),
    )
    assert batch_503.dead_letter_count == 1
    assert store.get_event(ev_retry.event_id, tenant_id="tenant-alpha").status == "dead_letter"

    # Manual dead-letter replay resets event & delivers cleanly once upstream recovers:
    replayed = store.replay_dead_letter_event(
        tenant_id="tenant-alpha",
        event_id=ev_retry.event_id,
        now_utc=t0 + timedelta(seconds=60),
    )
    assert replayed.status == "pending"
    assert replayed.attempt == 0

    mode["kind"] = "ok"
    t_replay = t0 + timedelta(seconds=60)

    def _ok_replay_handler(req: httpx.Request) -> httpx.Response:
        assert verify_webhook_signature(
            req.content,
            req.headers["X-Webhook-Signature"],
            secrets=[rotated_secret],
            now_ts=int(t_replay.timestamp()),
        )
        return httpx.Response(200, text="recovered")

    batch_rec = dispatch_due_webhooks(
        store,
        transport=httpx.MockTransport(_ok_replay_handler),
        resolver=_public_resolver,
        now_utc=t_replay,
    )
    assert batch_rec.delivered_count == 1
    assert store.get_event(ev_retry.event_id, tenant_id="tenant-alpha").status == "delivered"


def test_ast_import_boundary_and_static_secret_hygiene() -> None:
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"), filename=str(MODULE_PATH))
    allowed_roots = set(sys.stdlib_module_names) | {"pydantic", "httpx"}
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    assert imported_roots.issubset(allowed_roots), f"Disallowed imports: {imported_roots - allowed_roots}"

    forbidden_tokens = (
        "".join(("V", "S_")),
        "".join(("wh", "sec_")),
        "".join(("s", "k-")),
        "".join(("gh", "p_")),
        "".join(("AK", "IA")),
    )
    for path in (MODULE_PATH, TEST_PATH):
        text = path.read_text(encoding="utf-8")
        for tok in forbidden_tokens:
            assert tok not in text, f"Forbidden static token {tok!r} in {path.name}"
