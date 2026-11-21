"""Surface-layer tests for HTTP API (auth, CORS/Origin/CSRF, rate limiting, bounded jobs, lifecycle, errors), Dashboard XSS, CLI, MCP, ACP, and clipmaker."""

from __future__ import annotations

import asyncio
import http.server
import json
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import acp
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

import acp_agent
import api
import clipbot_cli
import clipmaker
import mcp_server

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _isolate_surface_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    out_dir = tmp_path / "surface_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLIPBOT_OUTPUT_DIR", str(out_dir))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("VS_OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("CLIPBOT_API_TOKEN", raising=False)
    monkeypatch.delenv("CLIPBOT_MEDIA_ROOT", raising=False)
    monkeypatch.delenv("CLIPBOT_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("CLIPBOT_RATE_LIMIT_MUTATE", raising=False)
    monkeypatch.delenv("CLIPBOT_RATE_LIMIT_READ", raising=False)
    monkeypatch.delenv("CLIPBOT_MAX_JOBS", raising=False)
    monkeypatch.delenv("CLIPBOT_MAX_PENDING_JOBS", raising=False)
    monkeypatch.delenv("CLIPBOT_ALLOW_LOCAL_WEBHOOK", raising=False)
    api._reset_runtime_state()
    return out_dir


def _make_fixture(root: Path) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    frame = Image.new("RGB", (1280, 720), (16, 20, 32))
    d = ImageDraw.Draw(frame)
    d.ellipse([240, 140, 400, 340], fill=(218, 168, 138))
    d.ellipse([880, 140, 1040, 340], fill=(208, 156, 126))
    still = root / "studio.png"
    frame.save(still)
    mp4 = root / "surface.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-loop",
            "1",
            "-t",
            "24",
            "-i",
            str(still),
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=150:duration=12:sample_rate=16000",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=270:duration=12:sample_rate=16000",
            "-filter_complex",
            "[1:a][2:a]concat=n=2:v=0:a=1,volume=0.35[aout]",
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
    srt = root / "surface.srt"
    srt.write_text(
        """1
00:00:00,400 --> 00:00:11,000
Why do 90 percent of teams ship too late?

2
00:00:11,400 --> 00:00:23,000
Because they optimize polish before verifying user demand!
""",
        encoding="utf-8",
    )
    return mp4, srt


# ---------- 1. Auth, Loopback & CORS / Origin / CSRF ----------


def test_auth_token_required_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLIPBOT_API_TOKEN", "super-secret-token")
    client = TestClient(api.app)

    assert client.get("/healthz").status_code == 200
    assert client.get("/").status_code == 200
    assert client.get("/v1/clipbot/drafts").status_code == 401
    assert client.get("/v1/clipbot/drafts", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/v1/clipbot/drafts", headers={"Authorization": "Bearer super-secret-token"}).status_code == 200
    assert client.get("/v1/clipbot/drafts", headers={"X-API-Key": "super-secret-token"}).status_code == 200


def test_unset_token_allows_loopback_blocks_forwarded_remote() -> None:
    client = TestClient(api.app)
    assert client.get("/v1/clipbot/drafts").status_code == 200
    assert client.get("/v1/clipbot/drafts", headers={"X-Forwarded-For": "203.0.113.9"}).status_code == 401
    assert client.get("/v1/clipbot/drafts", headers={"Forwarded": "for=203.0.113.9"}).status_code == 401
    assert client.get("/v1/clipbot/drafts", headers={"X-Real-IP": "203.0.113.9"}).status_code == 401
    assert client.get("/v1/clipbot/drafts", headers={"CF-Connecting-IP": "203.0.113.9"}).status_code == 401
    assert client.get("/v1/clipbot/drafts", headers={"True-Client-IP": "203.0.113.9"}).status_code == 401


def test_mutating_endpoints_reject_cross_origin_and_cross_site(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(api.app)
    wl = client.post(
        "/v1/clipbot/watchlists",
        json={"name": "WL", "source_type": "podcast_rss", "feed_url": "https://example.com/feed.xml"},
    ).json()

    assert client.post(
        f"/v1/clipbot/watchlists/{wl['id']}/poll",
        headers={"Origin": "https://evil.example"},
    ).status_code == 403
    assert client.post(
        f"/v1/clipbot/watchlists/{wl['id']}/poll",
        headers={"Referer": "https://evil.example/attack.html"},
    ).status_code == 403
    assert client.post(
        f"/v1/clipbot/watchlists/{wl['id']}/poll",
        headers={"Sec-Fetch-Site": "cross-site"},
    ).status_code == 403
    assert client.delete(
        f"/v1/clipbot/watchlists/{wl['id']}",
        headers={"Origin": "https://evil.example"},
    ).status_code == 403

    monkeypatch.setenv("CLIPBOT_ALLOWED_ORIGINS", "https://studio.example")
    r_allowed = client.post(
        "/v1/clipbot/watchlists",
        headers={"Origin": "https://studio.example"},
        json={"name": "WL2", "source_type": "podcast_rss", "feed_url": "https://example.com/feed.xml"},
    )
    assert r_allowed.status_code == 200


def test_mutating_endpoints_reject_malformed_origin_and_referer_with_403() -> None:
    client = TestClient(api.app, raise_server_exceptions=True)
    for bad_hdr in (
        {"Origin": "http://[::1"},
        {"Referer": "http://[::1"},
        {"Origin": "https://[invalid"},
        {"Referer": "https://[invalid/path"},
    ):
        r_wl = client.post(
            "/v1/clipbot/watchlists",
            json={"name": "WL", "source_type": "podcast_rss", "feed_url": "https://example.com/feed.xml"},
            headers=bad_hdr,
        )
        assert r_wl.status_code == 403, (bad_hdr, r_wl.status_code, r_wl.text)

        r_run = client.post(
            "/v1/clipbot/runs",
            json={"source": "https://example.com/video.mp4"},
            headers=bad_hdr,
        )
        assert r_run.status_code == 403, (bad_hdr, r_run.status_code, r_run.text)

        r_clip = client.post(
            "/clips",
            json={"url": "https://example.com/v.mp4", "start": "0:01", "end": "0:25", "hashtags": "#a", "quote": "q"},
            headers=bad_hdr,
        )
        assert r_clip.status_code == 403, (bad_hdr, r_clip.status_code, r_clip.text)


# ---------- 2. Rate Limiting & Bounded Job Store ----------


def test_rate_limiter_returns_429_with_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLIPBOT_RATE_LIMIT_MUTATE", "2")
    client = TestClient(api.app)
    for _ in range(2):
        r = client.post(
            "/v1/clipbot/watchlists",
            json={"name": "W", "source_type": "podcast_rss", "feed_url": "https://example.com/f.xml"},
        )
        assert r.status_code == 200
    r3 = client.post(
        "/v1/clipbot/watchlists",
        json={"name": "W3", "source_type": "podcast_rss", "feed_url": "https://example.com/f.xml"},
    )
    assert r3.status_code == 429
    assert int(r3.headers["Retry-After"]) >= 1
    assert client.get("/healthz").status_code == 200


def test_job_store_bounded_eviction_and_thread_safety(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLIPBOT_MAX_JOBS", "3")
    monkeypatch.setenv("CLIPBOT_MAX_PENDING_JOBS", "2")
    store = api._BoundedJobStore()
    store.create("j1", {"status": "done"})
    store.create("j2", {"status": "failed"})
    store.create("j3", {"status": "queued"})
    store.create("j4", {"status": "queued"})
    assert len(store) == 3
    assert store.get("j1") is None

    with pytest.raises(api.HTTPException) as exc_info:
        store.create("j5", {"status": "queued"})
    assert exc_info.value.status_code == 429

    def worker(idx: int) -> None:
        store.update("j4", tick=idx)
        _ = store.get("j4")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, range(40)))


# ---------- 3. Full HTTP Lifecycle, Validation & Error Mapping ----------


def test_http_clipbot_run_video_srt_trim_review_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mp4, srt = _make_fixture(tmp_path / "fix")
    client = TestClient(api.app)

    r_run = client.post(
        "/v1/clipbot/runs?sync=true",
        json={
            "source": str(mp4),
            "srt_path": str(srt),
            "min_seconds": 20,
            "max_seconds": 25,
            "max_clips": 1,
            "layout": "speaker_crop",
        },
    )
    assert r_run.status_code == 200, r_run.text
    draft_id = r_run.json()["draft_ids"][0]

    assert client.get(f"/v1/clipbot/drafts/{draft_id}/video").headers["content-type"].startswith("video/mp4")
    assert client.get(f"/v1/clipbot/drafts/{draft_id}/srt").status_code == 200

    # Handoff before approval -> 409
    assert client.post(
        f"/v1/clipbot/drafts/{draft_id}/handoff",
        json={"target": "webhook", "webhook_url": "http://127.0.0.1:9999/hook"},
    ).status_code == 409

    # RuntimeError during trim -> 502 (not unhandled 500)
    with patch("clipbot.pipeline.render_clip_mp4", side_effect=RuntimeError("ffmpeg failed /Users/secret/x.mp4")):
        r_trim_err = client.post(
            f"/v1/clipbot/drafts/{draft_id}/trim",
            json={"start_ms": 0, "end_ms": 23_000},
        )
        assert r_trim_err.status_code == 502
        assert "/Users/secret" not in r_trim_err.json()["detail"]

    # Approve -> handoff status mappings (422 bad config, 502 upstream HTTP 500, 200 OK)
    assert client.post(f"/v1/clipbot/drafts/{draft_id}/review", json={"decision": "approved"}).status_code == 200
    assert client.post(
        f"/v1/clipbot/drafts/{draft_id}/handoff",
        json={"target": "webhook", "webhook_url": "http://localhost.evil.com/hook"},
    ).status_code == 422

    class HookHandler(http.server.BaseHTTPRequestHandler):
        mode = 500

        def do_POST(self) -> None:
            ln = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(ln)
            self.send_response(HookHandler.mode)
            self.end_headers()

        def log_message(self, *args) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), HookHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        hook_url = f"http://127.0.0.1:{srv.server_port}/hook"
        monkeypatch.setenv("CLIPBOT_ALLOW_LOCAL_WEBHOOK", "1")
        assert client.post(
            f"/v1/clipbot/drafts/{draft_id}/handoff",
            json={"target": "webhook", "webhook_url": hook_url},
        ).status_code == 502
        HookHandler.mode = 200
        assert client.post(
            f"/v1/clipbot/drafts/{draft_id}/handoff",
            json={"target": "webhook", "webhook_url": hook_url, "publish_mode": "draft"},
        ).status_code == 200

        # Reviewing back to draft or trimming clears handoff metadata in API JSON
        r_reset = client.post(f"/v1/clipbot/drafts/{draft_id}/review", json={"decision": "draft"})
        assert r_reset.status_code == 200
        assert r_reset.json()["status"] == "draft"
        assert r_reset.json()["handoff"] is None

        assert client.post(f"/v1/clipbot/drafts/{draft_id}/review", json={"decision": "approved"}).status_code == 200
        r_ho2 = client.post(
            f"/v1/clipbot/drafts/{draft_id}/handoff",
            json={"target": "webhook", "webhook_url": hook_url, "publish_mode": "draft"},
        )
        assert r_ho2.status_code == 200

        r_trim_reset = client.post(
            f"/v1/clipbot/drafts/{draft_id}/trim",
            json={"start_ms": 0, "end_ms": 11_500},
        )
        assert r_trim_reset.status_code == 200
        assert r_trim_reset.json()["status"] == "draft"
        assert r_trim_reset.json()["handoff"] is None
    finally:
        srv.shutdown()
        srv.server_close()


def test_http_watchlist_blank_name_rejected_422_and_trimmed() -> None:
    client = TestClient(api.app)
    for bad_name in ("   ", "\t\n "):
        r_bad = client.post(
            "/v1/clipbot/watchlists",
            json={"name": bad_name, "source_type": "podcast_rss", "feed_url": "https://example.com/feed.xml"},
        )
        assert r_bad.status_code == 422, (bad_name, r_bad.status_code, r_bad.text)

    r_ok = client.post(
        "/v1/clipbot/watchlists",
        json={"name": "  Founder Podcast  ", "source_type": "podcast_rss", "feed_url": "https://example.com/feed.xml"},
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["name"] == "Founder Podcast"


def test_http_async_run_polling_and_validation_422(tmp_path: Path) -> None:
    mp4, srt = _make_fixture(tmp_path / "fix")
    client = TestClient(api.app)

    assert client.post("/v1/clipbot/runs", json={"source": str(mp4), "min_seconds": 80, "max_seconds": 20}).status_code == 422
    assert client.get("/v1/clipbot/drafts?status=bogus").status_code == 422
    assert client.post("/clips", json={"url": "file:///etc/passwd", "start": "0:01", "end": "0:05", "hashtags": "#a", "quote": "q"}).status_code == 422

    r_async = client.post(
        "/v1/clipbot/runs",
        json={"source": str(mp4), "srt_path": str(srt), "min_seconds": 20, "max_seconds": 25, "max_clips": 1},
    )
    assert r_async.status_code == 200
    job_id = r_async.json()["job_id"]
    deadline = time.monotonic() + 45.0
    state = {}
    while time.monotonic() < deadline:
        state = client.get(f"/v1/clipbot/runs/{job_id}").json()
        if state["status"] in ("done", "failed"):
            break
        time.sleep(0.25)
    assert state["status"] == "done" and len(state["draft_ids"]) == 1


# ---------- 4. Dashboard XSS & Token Support ----------


def test_dashboard_html_escapes_all_fields_and_has_no_inline_onclick() -> None:
    client = TestClient(api.app)
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    assert re.search(r"\bonclick\s*=", html, re.IGNORECASE) is None
    assert 'id="apiToken"' in html
    assert "Authorization" in html
    assert "encodeURIComponent(" in html
    for field in ("d.id", "d.layout_used", "w.id", "w.source_type", "w.interval_minutes"):
        assert f"escapeHtml({field})" in html or f"encodeURIComponent({field})" in html
    assert "STATUS_META" in html
    assert "Object.hasOwn(STATUS_META" in html
    assert "data-action" in html


# ---------- 5. CLI (`clipbot_cli.py`) ----------


def test_cli_end_to_end_and_early_bounds_validation(tmp_path: Path) -> None:
    mp4, srt = _make_fixture(tmp_path / "fix")
    out_dir = tmp_path / "cli_out"

    proc_bad = subprocess.run(
        [sys.executable, "clipbot_cli.py", "--output-dir", str(out_dir), "run", str(mp4), "--min-seconds", "100", "--max-seconds", "10"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode == 1
    assert "error:" in proc_bad.stderr

    assert clipbot_cli.main(["--output-dir", str(out_dir), "drafts", "--limit", "0"]) == 1
    assert clipbot_cli.main(["--output-dir", str(out_dir), "watchlists", "add", "--name", "W", "--url", "https://example.com/r.xml", "--interval", "0"]) == 1
    assert clipbot_cli.main(["--output-dir", str(out_dir), "watchlists", "daemon", "--tick-seconds", "0"]) == 1
    assert clipbot_cli.main(["--output-dir", str(out_dir), "serve", "--host", "0.0.0.0", "--port", "8099"]) == 1
    with patch.object(clipbot_cli.ClipBotPipeline, "run", side_effect=RuntimeError("ffmpeg /Users/secret/x.mp4 failed")):
        assert clipbot_cli.main(["--output-dir", str(out_dir), "run", str(mp4)]) == 1

    proc_run = subprocess.run(
        [
            sys.executable,
            "clipbot_cli.py",
            "--output-dir",
            str(out_dir),
            "run",
            str(mp4),
            "--srt",
            str(srt),
            "--min-seconds",
            "20",
            "--max-seconds",
            "25",
            "--max-clips",
            "1",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc_run.stdout)
    assert data["count"] == 1


# ---------- 6. MCP (`mcp_server.py`) & ACP (`acp_agent.py`) ----------


def test_mcp_bounds_and_publish_mode_validation() -> None:
    with pytest.raises(ValueError):
        mcp_server.clipbot_list_drafts(limit=0)
    with pytest.raises(ValueError):
        mcp_server.clipbot_list_drafts(status="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        mcp_server.clipbot_run(source="x.mp4", min_seconds=90, max_seconds=10)
    with pytest.raises(ValueError):
        mcp_server.clipbot_trim_draft("d1", start_ms=5000, end_ms=5500)
    with pytest.raises(ValueError):
        mcp_server.clipbot_handoff_draft("d1", publish_mode="publish_now")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        mcp_server.clipbot_manage_watchlist(action="add", name="W", feed_url="https://example.com/f.xml", interval_minutes=0)
    with pytest.raises(ValueError):
        mcp_server.create_clip(url="file:///etc/passwd", start="0:01", end="0:05", hashtags="#a", quote="q")


def test_acp_parse_prompt_early_validation_and_error_sanitization(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="missing required field"):
        acp_agent.parse_prompt([acp.text_block("url: https://example.com\nstart: 0:00")])
    with pytest.raises(ValueError):
        acp_agent.parse_prompt([acp.text_block("mode: clipbot\nsource: a.mp4\nmin_seconds: nope")])
    with pytest.raises(ValueError):
        acp_agent.parse_prompt([acp.text_block("mode: clipbot\nsource: a.mp4\nasr: invalid_asr")])
    with pytest.raises(ValueError):
        acp_agent.parse_prompt([acp.text_block("url: file:///etc/passwd\nstart: 0:01\nend: 0:05\nhashtags: #a\nquote: hi")])

    class CapturingConn:
        def __init__(self) -> None:
            self.msgs: list[str] = []

        async def session_update(self, session_id, update, **kwargs):
            self.msgs.append(update.content.text)

    agent = acp_agent.ClipMachineAgent()
    conn = CapturingConn()
    agent.on_connect(conn)  # type: ignore[arg-type]

    async def _exercise():
        sess = await agent.new_session(cwd=str(REPO_ROOT))
        await agent.prompt(sess.sessionId, [acp.text_block("mode: clipbot\nsource: /etc/passwd")])

    asyncio.run(_exercise())
    assert any("/etc/passwd" not in m and "error:" in m for m in conn.msgs)


# ---------- 7. clipmaker.py ----------


def test_clipmaker_parse_time_ytdlp_double_dash_and_linux_font_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert clipmaker.parse_time("0:12") == 12.0
    assert clipmaker.parse_time("1:02:03.5") == 3723.5
    for bad in ("-0:10", "0:99", "1:2:3:4", "nan", "inf", ""):
        with pytest.raises(ValueError):
            clipmaker.parse_time(bad)

    monkeypatch.setattr(clipmaker, "FONT_CANDIDATES", ("/nonexistent/font.ttf",))
    overlay = tmp_path / "overlay.png"
    clipmaker.build_overlay("#Podcast", "Shipping fast beats perfection.", "fast", overlay)
    assert overlay.is_file()
    with Image.open(overlay) as im:
        assert im.size == (1080, 1920)
