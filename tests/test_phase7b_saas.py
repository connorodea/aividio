"""Phase 7b SaaS-ification (`CM-P7b`) tests: multi-tenant `cb_` keys, quotas, Stripe HMAC webhook, `/landing`, & Docker pack."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

import api
from clipbot import asr, scout
from clipbot.billing import (
    MAX_STRIPE_WEBHOOK_BYTES,
    PLAN_QUOTAS_SECONDS,
    QuotaExceededError,
    evaluate_tenant_quota,
    sign_stripe_payload,
)
from clipbot.models import WatchlistRecord
from clipbot.pipeline import ClipBotPipeline
from clipbot.store import SCHEMA_VERSION, ClipBotStore
from clipbot.tenants import hash_api_key, verify_key_digest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _isolate_phase7b_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    out_dir = tmp_path / "saas_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLIPBOT_OUTPUT_DIR", str(out_dir))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "")
    monkeypatch.delenv("CLIPBOT_API_TOKEN", raising=False)
    monkeypatch.delenv("CLIPBOT_STRIPE_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("CLIPBOT_MEDIA_ROOT", raising=False)
    monkeypatch.delenv("CLIPBOT_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setenv("CLIPBOT_RATE_LIMIT_MUTATE", "200")
    monkeypatch.setenv("CLIPBOT_RATE_LIMIT_READ", "500")
    api._reset_runtime_state()
    return out_dir


def _make_media_and_srt(root: Path) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    frame = Image.new("RGB", (1280, 720), (14, 18, 30))
    draw = ImageDraw.Draw(frame)
    draw.ellipse([260, 150, 410, 340], fill=(215, 165, 135))
    draw.ellipse([870, 150, 1020, 340], fill=(205, 155, 125))
    still = root / "episode_still.png"
    frame.save(still)
    mp4 = root / "episode.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-loop",
            "1",
            "-t",
            "26",
            "-i",
            str(still),
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=160:duration=13:sample_rate=16000",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=280:duration=13:sample_rate=16000",
            "-filter_complex",
            "[1:a][2:a]concat=n=2:v=0:a=1,volume=0.3[aout]",
            "-map",
            "0:v",
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-r",
            "30",
            "-c:a",
            "aac",
            "-shortest",
            str(mp4),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    srt = root / "episode.srt"
    srt.write_text(
        """1
00:00:00,400 --> 00:00:06,800
Why do 90 percent of SaaS founders ship their best ideas too late?

2
00:00:07,200 --> 00:00:13,400
Because they build in isolation instead of testing with paying users today.

3
00:00:13,900 --> 00:00:19,800
However, the fastest builders validate demand in forty eight hours!

4
00:00:20,200 --> 00:00:25,400
When you listen closely to customers, retention compounds every week.
""",
        encoding="utf-8",
    )
    return mp4, srt


# ---------- 1. SQLite Schema v3 Migration (`v2 -> v3`) & Default Workspace Seeding ----------


def test_schema_v2_to_v3_idempotent_migration_and_default_workspace_seed(tmp_path: Path) -> None:
    assert SCHEMA_VERSION == 3

    v2_db = tmp_path / "v2_upgrade.db"
    fw_sample = json.dumps(
        {
            "draft_id": "d_v2",
            "status": "draft",
            "draft_only": True,
            "auto_published": False,
            "generated_at": "2026-11-21T00:00:00+00:00",
            "cards": [
                {
                    "slide_index": 1,
                    "slide_count": 1,
                    "format": "1080x1350",
                    "width": 1080,
                    "height": 1350,
                    "quote_text": "Ship fast.",
                    "speaker_label": "Speaker 1",
                    "timestamp_pill": "[00:00–00:05]",
                    "filename": "card_4x5_01.png",
                    "path": "/tmp/card_4x5_01.png",
                }
            ],
            "blog": {
                "draft_id": "d_v2",
                "title": "V2 Flywheel",
                "filename": "blog_draft.md",
                "path": "/tmp/blog_draft.md",
                "markdown": "# V2 Flywheel\n\nShip fast.\n",
                "pull_quote": "Ship fast.",
                "section_count": 1,
                "start_ms": 0,
                "end_ms": 5000,
                "speakers": [0],
            },
        }
    )
    with sqlite3.connect(str(v2_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE watchlists (
                id TEXT PRIMARY KEY, name TEXT NOT NULL,
                source_type TEXT NOT NULL CHECK (source_type IN ('youtube_channel', 'podcast_rss', 'playlist')),
                feed_url TEXT NOT NULL, interval_minutes INTEGER NOT NULL CHECK (interval_minutes > 0),
                min_seconds INTEGER NOT NULL, max_seconds INTEGER NOT NULL,
                max_clips INTEGER NOT NULL CHECK (max_clips >= 1),
                asr_provider TEXT NOT NULL, layout TEXT NOT NULL, caption_style TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('active', 'paused')),
                seen_ids_json TEXT NOT NULL, last_checked_at TEXT, last_error TEXT, created_at TEXT NOT NULL,
                poll_locked_until TEXT, poll_lock_owner TEXT,
                CHECK (min_seconds >= 5 AND max_seconds <= 300 AND min_seconds <= max_seconds)
            );
            CREATE TABLE watchlist_seen_items (
                watchlist_id TEXT NOT NULL REFERENCES watchlists(id) ON DELETE CASCADE,
                item_id TEXT NOT NULL, seen_at TEXT NOT NULL, PRIMARY KEY (watchlist_id, item_id)
            );
            CREATE TABLE clip_drafts (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL, source TEXT NOT NULL, source_title TEXT NOT NULL,
                clip_index INTEGER NOT NULL CHECK (clip_index >= 1),
                status TEXT NOT NULL CHECK (status IN ('draft', 'approved', 'rejected', 'handed_off')),
                title TEXT NOT NULL, quote_text TEXT NOT NULL, hashtags TEXT NOT NULL,
                start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
                duration_ms INTEGER NOT NULL CHECK (duration_ms > 0),
                speakers_json TEXT NOT NULL, asr_provider TEXT NOT NULL, layout_used TEXT NOT NULL,
                caption_style TEXT NOT NULL, virality_json TEXT NOT NULL, qa_json TEXT NOT NULL,
                mp4_path TEXT NOT NULL, srt_path TEXT NOT NULL, vtt_path TEXT NOT NULL,
                words_json TEXT NOT NULL, handoff_json TEXT, flywheel_json TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                watchlist_id TEXT REFERENCES watchlists(id) ON DELETE SET NULL,
                CHECK (start_ms >= 0 AND start_ms < end_ms)
            );
            INSERT INTO watchlists VALUES (
                'wl_v2', 'V2 Show', 'podcast_rss', 'https://example.com/v2.xml',
                60, 20, 90, 3, 'auto', 'auto', 'pop', 'active', '[]', NULL, NULL,
                '2026-11-21T00:00:00+00:00', NULL, NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO clip_drafts VALUES (
                'd_v2', 'r_v2', 'ep.mp4', 'Ep', 1, 'draft', 'V2 Clip', 'Ship fast.', '#SaaS',
                0, 5000, 5000, '[0]', 'srt', 'speaker_crop', 'pop', '{"total":84}', '{"passed":true}',
                '/tmp/v2.mp4', '/tmp/v2.srt', '/tmp/v2.vtt',
                '[{"text":"Ship","start_ms":0,"end_ms":2000,"speaker":0},{"text":"fast.","start_ms":2100,"end_ms":5000,"speaker":0}]',
                NULL, ?, '2026-11-21T00:00:00+00:00', '2026-11-21T00:00:00+00:00', 'wl_v2'
            )
            """,
            (fw_sample,),
        )
        conn.execute("PRAGMA user_version = 2;")
        conn.commit()

    # Re-open twice to prove idempotency
    store = ClipBotStore(v2_db)
    store_again = ClipBotStore(v2_db)

    default_ws = store_again.get_tenant("default")
    assert default_ws is not None
    assert default_ws.tenant_id == "default"
    assert default_ws.monthly_clip_seconds_used == 0

    d_v2 = store_again.get_draft("d_v2")
    assert d_v2 is not None
    assert d_v2.tenant_id == "default"
    assert d_v2.title == "V2 Clip"

    wl_v2 = store_again.get_watchlist("wl_v2")
    assert wl_v2 is not None and wl_v2.tenant_id == "default"

    with store._connect() as c:
        assert int(c.execute("PRAGMA user_version").fetchone()[0]) == 3
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

        tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for required_tbl in (
            "tenants",
            "tenant_api_keys",
            "stripe_events",
            "clip_drafts",
            "watchlists",
            "quote_cards",
            "blog_drafts",
        ):
            assert required_tbl in tables

        for scoped_tbl in ("clip_drafts", "watchlists", "quote_cards", "blog_drafts"):
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({scoped_tbl})").fetchall()}
            assert "tenant_id" in cols

        # Backfilled flywheel rows exist in normalized v3 tables with tenant_id='default'
        qc_row = c.execute("SELECT tenant_id, status FROM quote_cards WHERE draft_id = 'd_v2'").fetchone()
        bd_row = c.execute("SELECT tenant_id, status FROM blog_drafts WHERE draft_id = 'd_v2'").fetchone()
        assert qc_row is not None and qc_row["tenant_id"] == "default" and qc_row["status"] == "draft"
        assert bd_row is not None and bd_row["tenant_id"] == "default" and bd_row["status"] == "draft"


# ---------- 2. Multi-Tenant `cb_` Keys, Revocation & Strict Cross-Tenant 404 Isolation ----------


def test_multi_tenant_cb_keys_revocation_admin_override_and_cross_tenant_404_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLIPBOT_API_TOKEN", "super-admin-token-777")
    mp4, srt = _make_media_and_srt(tmp_path / "media")
    client = TestClient(api.app)
    admin_hdr = {"Authorization": "Bearer super-admin-token-777"}

    # 1. Admin creates Tenant A (free) and Tenant B (pro)
    r_ta = client.post(
        "/v1/clipbot/tenants",
        headers=admin_hdr,
        json={"tenant_id": "acme-pod", "name": "Acme Podcast", "plan": "free", "key_label": "ci-a"},
    )
    assert r_ta.status_code == 200, r_ta.text
    ta_data = r_ta.json()
    key_a = ta_data["api_key"]
    key_a_id = ta_data["key"]["key_id"]
    assert key_a.startswith("cb_") and len(key_a) > 32
    assert ta_data["tenant"]["monthly_clip_seconds_quota"] == 600
    assert "key_sha256" not in ta_data["key"]

    # Duplicate tenant_id rejected with 409
    assert (
        client.post(
            "/v1/clipbot/tenants",
            headers=admin_hdr,
            json={"tenant_id": "acme-pod", "name": "Duplicate", "plan": "free"},
        ).status_code
        == 409
    )

    r_tb = client.post(
        "/v1/clipbot/tenants",
        headers=admin_hdr,
        json={"tenant_id": "globex-show", "name": "Globex Show", "plan": "pro"},
    )
    assert r_tb.status_code == 200, r_tb.text
    key_b = r_tb.json()["api_key"]

    hdr_a = {"Authorization": f"Bearer {key_a}"}
    hdr_b = {"X-API-Key": key_b}

    # Verify SQLite stores SHA-256 digest only (never plaintext)
    store = api.get_pipeline().store
    with store._connect() as conn:
        raw_row = conn.execute(
            "SELECT prefix, key_sha256 FROM tenant_api_keys WHERE key_id = ?",
            (key_a_id,),
        ).fetchone()
        assert raw_row is not None
        assert raw_row["key_sha256"] == hash_api_key(key_a)
        assert key_a not in str(dict(raw_row))
        assert verify_key_digest(key_a, raw_row["key_sha256"]) is True

    # Non-admin cb_ key cannot create tenants or spoof X-Tenant-ID
    assert (
        client.post(
            "/v1/clipbot/tenants",
            headers=hdr_a,
            json={"name": "Rogue Workspace", "plan": "studio"},
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/v1/clipbot/account",
            headers={**hdr_a, "X-Tenant-ID": "globex-show"},
        ).status_code
        == 403
    )

    # 2. Tenant A runs pipeline, generates flywheel, and creates watchlist
    r_run_a = client.post(
        "/v1/clipbot/runs?sync=true",
        headers=hdr_a,
        json={
            "source": str(mp4),
            "srt_path": str(srt),
            "min_seconds": 20,
            "max_seconds": 26,
            "max_clips": 1,
        },
    )
    assert r_run_a.status_code == 200, r_run_a.text
    job_a = r_run_a.json()["job_id"]
    draft_a = r_run_a.json()["draft_ids"][0]

    r_fw_a = client.post(
        f"/v1/clipbot/drafts/{draft_a}/flywheel",
        headers=hdr_a,
        json={"formats": ["1080x1350"]},
    )
    assert r_fw_a.status_code == 200, r_fw_a.text
    card_fname = r_fw_a.json()["cards"][0]["filename"]
    assert r_fw_a.json()["status"] == "draft"
    assert r_fw_a.json()["draft_only"] is True
    assert r_fw_a.json()["auto_published"] is False

    r_wl_a = client.post(
        "/v1/clipbot/watchlists",
        headers=hdr_a,
        json={"name": "Acme Feed", "source_type": "podcast_rss", "feed_url": "https://example.com/acme.xml"},
    )
    assert r_wl_a.status_code == 200
    wl_a = r_wl_a.json()["id"]

    # Check Tenant A account reflects clip seconds consumed
    acc_a = client.get("/v1/clipbot/account", headers=hdr_a).json()
    assert acc_a["tenant_id"] == "acme-pod"
    assert acc_a["plan"] == "free"
    assert 20 <= acc_a["monthly_clip_seconds_used"] <= 26
    assert acc_a["remaining_clip_seconds"] == 600 - acc_a["monthly_clip_seconds_used"]

    # 3. Strict Cross-Tenant Isolation: Tenant B gets 404 / empty across EVERY Tenant A resource
    assert client.get("/v1/clipbot/drafts", headers=hdr_b).json()["drafts"] == []
    assert client.get("/v1/clipbot/watchlists", headers=hdr_b).json()["watchlists"] == []
    assert client.get(f"/v1/clipbot/runs/{job_a}", headers=hdr_b).status_code == 404
    assert client.get(f"/v1/clipbot/drafts/{draft_a}", headers=hdr_b).status_code == 404
    assert client.get(f"/v1/clipbot/drafts/{draft_a}/video", headers=hdr_b).status_code == 404
    assert client.get(f"/v1/clipbot/drafts/{draft_a}/srt", headers=hdr_b).status_code == 404
    assert (
        client.post(
            f"/v1/clipbot/drafts/{draft_a}/review",
            headers=hdr_b,
            json={"decision": "approved"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/v1/clipbot/drafts/{draft_a}/trim",
            headers=hdr_b,
            json={"start_ms": 0, "end_ms": 14000},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/v1/clipbot/drafts/{draft_a}/handoff",
            headers=hdr_b,
            json={"target": "webhook", "webhook_url": "https://example.com/hook"},
        ).status_code
        == 404
    )
    assert client.post(f"/v1/clipbot/drafts/{draft_a}/flywheel", headers=hdr_b).status_code == 404
    assert client.get(f"/v1/clipbot/drafts/{draft_a}/flywheel", headers=hdr_b).status_code == 404
    assert (
        client.get(
            f"/v1/clipbot/drafts/{draft_a}/flywheel/cards/{card_fname}",
            headers=hdr_b,
        ).status_code
        == 404
    )
    assert client.post(f"/v1/clipbot/watchlists/{wl_a}/poll", headers=hdr_b).status_code == 404
    assert client.delete(f"/v1/clipbot/watchlists/{wl_a}", headers=hdr_b).status_code == 404
    assert client.delete(f"/v1/clipbot/keys/{key_a_id}", headers=hdr_b).status_code == 404

    # 4. Admin can inspect Tenant A via X-Tenant-ID override (while default admin sees 'default' workspace)
    assert client.get("/v1/clipbot/drafts", headers=admin_hdr).json()["drafts"] == []
    admin_scoped = client.get(
        "/v1/clipbot/drafts",
        headers={**admin_hdr, "X-Tenant-ID": "acme-pod"},
    )
    assert admin_scoped.status_code == 200
    assert [d["id"] for d in admin_scoped.json()["drafts"]] == [draft_a]

    # 5. Key rotation & revocation (`POST /v1/clipbot/keys` & `DELETE /v1/clipbot/keys/{key_id}`)
    r_k2 = client.post("/v1/clipbot/keys", headers=hdr_a, json={"label": "laptop-key"})
    assert r_k2.status_code == 200
    key_a2 = r_k2.json()["api_key"]
    key_a2_id = r_k2.json()["key"]["key_id"]
    assert client.get("/v1/clipbot/account", headers={"Authorization": f"Bearer {key_a2}"}).status_code == 200

    # Path traversal on key_id blocked with 403
    assert client.delete("/v1/clipbot/keys/..%2fbad", headers=hdr_a).status_code == 403

    r_rev = client.delete(f"/v1/clipbot/keys/{key_a2_id}", headers=hdr_a)
    assert r_rev.status_code == 200
    assert r_rev.json()["revoked"] == key_a2_id
    # Revoked key immediately rejected with 401; second delete returns 404
    assert client.get("/v1/clipbot/account", headers={"Authorization": f"Bearer {key_a2}"}).status_code == 401
    assert client.delete(f"/v1/clipbot/keys/{key_a2_id}", headers=hdr_a).status_code == 404


# ---------- 3. Plan Tier Quotas (`429`) & Admin Bypass ----------


def test_plan_quotas_429_when_exceeded_and_admin_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert PLAN_QUOTAS_SECONDS == {"free": 600, "pro": 7200, "studio": 36000}

    with pytest.raises(QuotaExceededError) as q_exc:
        evaluate_tenant_quota(
            tenant_id="t1",
            plan="free",
            used_seconds=590,
            requested_seconds=20,
            is_admin=False,
        )
    assert q_exc.value.status_code == 429

    monkeypatch.setenv("CLIPBOT_API_TOKEN", "admin-quota-tok")
    mp4, srt = _make_media_and_srt(tmp_path / "media_q")
    client = TestClient(api.app)
    admin_hdr = {"Authorization": "Bearer admin-quota-tok"}

    res = client.post(
        "/v1/clipbot/tenants",
        headers=admin_hdr,
        json={"tenant_id": "tight-free", "name": "Tight Free", "plan": "free"},
    ).json()
    cb_hdr = {"Authorization": f"Bearer {res['api_key']}"}

    # Record 590s of prior monthly usage (10s remaining on 600s/mo free plan)
    api.get_pipeline().store.record_clip_seconds("tight-free", 590)

    # Non-admin tenant requesting a 20s..26s clip run exceeds 600s -> HTTP 429
    r_over = client.post(
        "/v1/clipbot/runs?sync=true",
        headers=cb_hdr,
        json={"source": str(mp4), "srt_path": str(srt), "min_seconds": 20, "max_seconds": 26, "max_clips": 1},
    )
    assert r_over.status_code == 429
    assert "quota exceeded" in r_over.json()["detail"].lower()

    # Admin scoped via X-Tenant-ID bypasses plan cap cleanly
    r_admin = client.post(
        "/v1/clipbot/runs?sync=true",
        headers={**admin_hdr, "X-Tenant-ID": "tight-free"},
        json={"source": str(mp4), "srt_path": str(srt), "min_seconds": 20, "max_seconds": 26, "max_clips": 1},
    )
    assert r_admin.status_code == 200, r_admin.text


# ---------- 4. Stripe HMAC-SHA256 Billing Webhook & Replay Idempotency ----------


def test_stripe_webhook_hmac_verification_replay_window_body_cap_and_idempotent_upgrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLIPBOT_API_TOKEN", "admin-stripe-tok")
    client = TestClient(api.app)
    admin_hdr = {"Authorization": "Bearer admin-stripe-tok"}

    created = client.post(
        "/v1/clipbot/tenants",
        headers=admin_hdr,
        json={"tenant_id": "billing-ws", "name": "Billing WS", "plan": "free"},
    ).json()
    ws_hdr = {"Authorization": f"Bearer {created['api_key']}"}

    evt_checkout = {
        "id": "evt_test_checkout_001",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_test_001",
                "customer": "cus_test_abc",
                "subscription": "sub_test_xyz",
                "metadata": {"tenant_id": "billing-ws", "plan": "pro"},
            }
        },
    }
    raw_checkout = json.dumps(evt_checkout).encode("utf-8")

    # 1. Fails closed (503) when CLIPBOT_STRIPE_WEBHOOK_SECRET is unset
    assert (
        client.post(
            "/v1/clipbot/billing/webhook",
            content=raw_checkout,
            headers={"Stripe-Signature": "t=1700000000,v1=" + ("a" * 64)},
        ).status_code
        == 503
    )

    secret = "whsec_unit_test_secret_998877"
    monkeypatch.setenv("CLIPBOT_STRIPE_WEBHOOK_SECRET", secret)

    # 2. Missing, tampered, and expired (>300s) signatures rejected with 400
    assert client.post("/v1/clipbot/billing/webhook", content=raw_checkout).status_code == 400

    now_ts = int(time.time())
    tampered_sig = f"t={now_ts},v1=" + ("0" * 64)
    assert (
        client.post(
            "/v1/clipbot/billing/webhook",
            content=raw_checkout,
            headers={"Stripe-Signature": tampered_sig},
        ).status_code
        == 400
    )

    expired_sig = sign_stripe_payload(raw_checkout, secret, timestamp=now_ts - 305)
    assert (
        client.post(
            "/v1/clipbot/billing/webhook",
            content=raw_checkout,
            headers={"Stripe-Signature": expired_sig},
        ).status_code
        == 400
    )

    # 3. > 1 MiB body rejected with 413
    oversized = b'{"id":"evt_big","type":"noop","pad":"' + (b"x" * (MAX_STRIPE_WEBHOOK_BYTES + 64)) + b'"}'
    assert (
        client.post(
            "/v1/clipbot/billing/webhook",
            content=oversized,
            headers={"Stripe-Signature": f"t={now_ts},v1=" + ("b" * 64)},
        ).status_code
        == 413
    )

    # 4. Valid `checkout.session.completed` upgrades `billing-ws` to `pro` (7200s)
    valid_sig = sign_stripe_payload(raw_checkout, secret, timestamp=now_ts)
    r_ok = client.post(
        "/v1/clipbot/billing/webhook",
        content=raw_checkout,
        headers={"Stripe-Signature": valid_sig},
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json() == {
        "received": True,
        "duplicate": False,
        "event_id": "evt_test_checkout_001",
        "event_type": "checkout.session.completed",
        "tenant_id": "billing-ws",
        "plan": "pro",
    }
    acc_pro = client.get("/v1/clipbot/account", headers=ws_hdr).json()
    assert acc_pro["plan"] == "pro"
    assert acc_pro["monthly_clip_seconds_quota"] == 7200
    assert acc_pro["stripe_customer_id"] == "cus_test_abc"
    assert acc_pro["stripe_subscription_id"] == "sub_test_xyz"

    # 5. Valid `customer.subscription.updated` (with rotated multi-v1 header) upgrades to `studio` (36000s)
    evt_sub_update = {
        "id": "evt_test_sub_upd_002",
        "type": "customer.subscription.updated",
        "data": {
            "object": {
                "id": "sub_test_xyz",
                "customer": "cus_test_abc",
                "status": "active",
                "items": {"data": [{"price": {"lookup_key": "clipbot_studio_monthly"}}]},
            }
        },
    }
    raw_upd = json.dumps(evt_sub_update).encode("utf-8")
    real_digest = hmac.new(secret.encode("utf-8"), f"{now_ts}.".encode("ascii") + raw_upd, hashlib.sha256).hexdigest()
    rotated_hdr = f"t={now_ts},v1={'f' * 64},v1={real_digest}"
    r_upd = client.post(
        "/v1/clipbot/billing/webhook",
        content=raw_upd,
        headers={"Stripe-Signature": rotated_hdr},
    )
    assert r_upd.status_code == 200
    assert r_upd.json()["plan"] == "studio"
    assert client.get("/v1/clipbot/account", headers=ws_hdr).json()["monthly_clip_seconds_quota"] == 36000

    # 6. Replaying earlier `evt_test_checkout_001` is deduplicated via `stripe_events` and does NOT revert `studio` -> `pro`!
    r_dup = client.post(
        "/v1/clipbot/billing/webhook",
        content=raw_checkout,
        headers={"Stripe-Signature": valid_sig},
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["duplicate"] is True
    assert client.get("/v1/clipbot/account", headers=ws_hdr).json()["plan"] == "studio"

    # 7. `customer.subscription.deleted` downgrades back to `free` (600s) and clears subscription ID
    evt_sub_del = {
        "id": "evt_test_sub_del_003",
        "type": "customer.subscription.deleted",
        "data": {"object": {"id": "sub_test_xyz", "customer": "cus_test_abc"}},
    }
    raw_del = json.dumps(evt_sub_del).encode("utf-8")
    r_del = client.post(
        "/v1/clipbot/billing/webhook",
        content=raw_del,
        headers={"Stripe-Signature": sign_stripe_payload(raw_del, secret, timestamp=now_ts)},
    )
    assert r_del.status_code == 200
    assert r_del.json()["plan"] == "free"
    acc_free = client.get("/v1/clipbot/account", headers=ws_hdr).json()
    assert acc_free["plan"] == "free"
    assert acc_free["monthly_clip_seconds_quota"] == 600
    assert acc_free["stripe_subscription_id"] is None


# ---------- 5. Public `/landing` Page & Self-Host Deployment Pack Validation ----------


def test_public_landing_page_exempt_from_bearer_gate_and_clean_html(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLIPBOT_API_TOKEN", "strict-prod-token")
    client = TestClient(api.app)

    # Protected API routes require bearer auth
    assert client.get("/v1/clipbot/drafts", headers={"X-Forwarded-For": "203.0.113.10"}).status_code == 401
    assert client.get("/v1/clipbot/account", headers={"X-Forwarded-For": "203.0.113.10"}).status_code == 401

    # Public /landing responds 200 without auth even behind reverse proxy
    r_land = client.get("/landing", headers={"X-Forwarded-For": "203.0.113.10"})
    assert r_land.status_code == 200
    assert "text/html" in r_land.headers["content-type"]
    assert r_land.headers.get("x-content-type-options") == "nosniff"
    html = r_land.text
    for expected in (
        "Clip Bot Studio",
        "9:16 Split-Screen",
        "1080×1350",
        "Free",
        "Pro",
        "Studio",
        "600 clip seconds",
        "7,200 clip seconds",
        "36,000 clip seconds",
        'href="/"',
        "clipbot_cli.py",
        "cb_",
    ):
        assert expected in html
    # Zero inline event handlers
    assert re.search(r"\bon[a-z]+\s*=", html, re.IGNORECASE) is None


def test_dockerfile_compose_env_example_and_roadmap_sync() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim" in dockerfile
    assert "ffmpeg" in dockerfile
    assert "USER clipbot:clipbot" in dockerfile
    assert "HEALTHCHECK" in dockerfile and "/healthz" in dockerfile

    compose = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "127.0.0.1:8090:8000" in compose
    assert "clipbot_data:/data" in compose
    assert "read_only: true" in compose
    assert "cap_drop:" in compose and "ALL" in compose
    assert "no-new-privileges:true" in compose

    env_ex = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "CLIPBOT_API_TOKEN=" in env_ex
    assert "CLIPBOT_STRIPE_WEBHOOK_SECRET=" in env_ex
    assert "CLIPBOT_OUTPUT_DIR=" in env_ex

    roadmap = (REPO_ROOT / "ROADMAP.md").read_text(encoding="utf-8")
    assert "[x] Phase 9 — FOSS survey" in roadmap
    assert "[x] Phase 8 — Content flywheel" in roadmap
    assert "[x] Phase 7 — SaaS-ification" in roadmap


# ---------- 6. Multi-Tenant `poll_due_watchlists` & Atomic Quota Reservation / Refund ----------


def test_poll_due_watchlists_polls_all_saas_tenants_and_enforces_tenant_quotas(
    tmp_path: Path,
) -> None:
    mp4, srt = _make_media_and_srt(tmp_path / "media_sched")
    fake_tr = asr.transcribe_from_srt(srt.read_text(encoding="utf-8"))
    pipe = ClipBotPipeline(tmp_path / "out_sched", transcriber_fn=lambda *_a, **_k: fake_tr)

    # Create two non-default SaaS workspaces: `over-free` (at 595/600s) and `active-pro` (0/7200s)
    pipe.store.create_tenant("over-free", "Over Free WS", plan="free", create_initial_key=False)
    pipe.store.record_clip_seconds("over-free", 595)
    pipe.store.create_tenant("active-pro", "Active Pro WS", plan="pro", create_initial_key=False)

    pipe.store.save_watchlist(
        WatchlistRecord(
            id="wl_over_free",
            name="Over Free Feed",
            source_type="podcast_rss",
            feed_url="https://example.com/free.xml",
            min_seconds=20,
            max_seconds=26,
            max_clips=1,
            tenant_id="over-free",
        ),
        tenant_id="over-free",
    )
    pipe.store.save_watchlist(
        WatchlistRecord(
            id="wl_active_pro",
            name="Active Pro Feed",
            source_type="podcast_rss",
            feed_url="https://example.com/pro.xml",
            min_seconds=20,
            max_seconds=26,
            max_clips=1,
            tenant_id="active-pro",
        ),
        tenant_id="active-pro",
    )

    def _fake_scout(feed_url: str, _stype: str, limit: int = 3):
        return [scout.ScoutItem(f"item-{feed_url}", "Episode", str(mp4))]

    summary = pipe.poll_due_watchlists(scout_fn=_fake_scout)
    assert summary["polled"] == 2
    assert summary["drafts_created"] == 1

    # `over-free` hit QuotaExceededError (recorded on last_error, usage stayed 595 <= 600, 0 drafts)
    wl_free_after = pipe.store.get_watchlist("wl_over_free", tenant_id="over-free")
    assert wl_free_after is not None
    assert wl_free_after.last_error is not None and "quota exceeded" in wl_free_after.last_error.lower()
    assert pipe.store.list_drafts(tenant_id="over-free") == []
    assert pipe.store.get_tenant("over-free").monthly_clip_seconds_used == 595  # type: ignore[union-attr]

    # `active-pro` succeeded, created 1 draft isolated to `active-pro`, and recorded clip seconds
    pro_drafts = pipe.store.list_drafts(tenant_id="active-pro")
    assert len(pro_drafts) == 1
    assert pro_drafts[0].tenant_id == "active-pro"
    assert 20 <= pipe.store.get_tenant("active-pro").monthly_clip_seconds_used <= 26  # type: ignore[union-attr]


def test_atomic_reserve_and_refund_clip_seconds_prevents_concurrent_toctou_overrun(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ClipBotStore(tmp_path / "toctou.db")
    store.create_tenant("race-free", "Race Free", plan="free", create_initial_key=False)
    store.record_clip_seconds("race-free", 575)  # 25s remaining out of 600s

    # 8 concurrent workers each try to reserve 20s: only 1 can fit within 600s!
    def _try_reserve(_idx: int) -> bool:
        try:
            store.reserve_clip_seconds("race-free", 20, is_admin=False)
            return True
        except QuotaExceededError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_try_reserve, range(8)))

    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 7
    assert store.get_tenant("race-free").monthly_clip_seconds_used == 595  # type: ignore[union-attr]

    # Refund restores capacity cleanly and clamps at 0
    store.refund_clip_seconds("race-free", 20)
    assert store.get_tenant("race-free").monthly_clip_seconds_used == 575  # type: ignore[union-attr]

    # End-to-end HTTP run failure refunds pre-reserved seconds so failed renders never burn tenant quota
    monkeypatch.setenv("CLIPBOT_API_TOKEN", "admin-refund-tok")
    mp4, srt = _make_media_and_srt(tmp_path / "media_refund")
    client = TestClient(api.app)
    created = client.post(
        "/v1/clipbot/tenants",
        headers={"Authorization": "Bearer admin-refund-tok"},
        json={"tenant_id": "refund-ws", "name": "Refund WS", "plan": "free"},
    ).json()
    ws_hdr = {"Authorization": f"Bearer {created['api_key']}"}
    api.get_pipeline().store.record_clip_seconds("refund-ws", 500)

    with patch("clipbot.pipeline.render_clip_mp4", side_effect=RuntimeError("synthetic ffmpeg crash")):
        r_fail = client.post(
            "/v1/clipbot/runs?sync=true",
            headers=ws_hdr,
            json={"source": str(mp4), "srt_path": str(srt), "min_seconds": 20, "max_seconds": 26, "max_clips": 1},
        )
        assert r_fail.status_code == 422

    # Usage must be refunded right back to 500s after failed render!
    acc = client.get("/v1/clipbot/account", headers=ws_hdr).json()
    assert acc["monthly_clip_seconds_used"] == 500
    assert acc["remaining_clip_seconds"] == 100
