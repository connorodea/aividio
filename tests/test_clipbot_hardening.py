"""Regression and edge-case tests for Clip Bot store, netguard/SSRF, path safety, ASR, moments, framing, captions, QA, and audio-only podcasts."""

from __future__ import annotations

import array
import http.server
import importlib.util
import json
import sqlite3
import struct
import subprocess
import sys
import threading
import types
import wave
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

import api
import clipmaker
import mcp_server
from clipbot import asr, captions, handoff, moments, netguard, qa, reframe, scout
from clipbot.handoff import HandoffError
from clipbot.models import (
    ClipDraftRecord,
    MomentCandidate,
    PipelineRunRequest,
    TranscriptResult,
    ViralityScore,
    WatchlistRecord,
    WordToken,
)
from clipbot.pipeline import ClipBotPipeline
from clipbot.store import ClipBotStore


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    out_dir = tmp_path / "isolated_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLIPBOT_OUTPUT_DIR", str(out_dir))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("VS_OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("CLIPBOT_API_TOKEN", raising=False)
    monkeypatch.delenv("CLIPBOT_MEDIA_ROOT", raising=False)
    monkeypatch.delenv("CLIPBOT_ALLOW_LOCAL_WEBHOOK", raising=False)
    api._reset_runtime_state()
    return out_dir


def _make_video_and_srt(root: Path, duration_s: int = 28) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    frame = Image.new("RGB", (1280, 720), (16, 20, 32))
    d = ImageDraw.Draw(frame)
    d.ellipse([240, 140, 400, 340], fill=(218, 168, 138))
    d.ellipse([880, 140, 1040, 340], fill=(208, 156, 126))
    still = root / "studio.png"
    frame.save(still)
    mp4 = root / "sample.mp4"
    half = duration_s / 2.0
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-loop",
            "1",
            "-t",
            str(duration_s),
            "-i",
            str(still),
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=145:duration={half}:sample_rate=16000",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=275:duration={half}:sample_rate=16000",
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
    srt = root / "sample.srt"
    srt.write_text(
        """1
00:00:00,400 --> 00:00:07,000
Why do 90 percent of builders miss the simplest signal?

2
00:00:07,300 --> 00:00:14,500
Because shipping real prototypes beats endless internal meetings every single week.

3
00:00:15,000 --> 00:00:26,500
When you listen closely to paying customers, retention compounds fast!
""",
        encoding="utf-8",
    )
    return mp4, srt


def _make_audio_only_mp3(dest: Path, duration_s: int = 26) -> Path:
    half = duration_s / 2.0
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=150:duration={half}:sample_rate=16000",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=280:duration={half}:sample_rate=16000",
            "-filter_complex",
            "[0:a][1:a]concat=n=2:v=0:a=1,volume=0.4[aout]",
            "-map",
            "[aout]",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "96k",
            str(dest),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return dest


# ---------- 1. SQLite Store, Migrations & Concurrency ----------


def test_store_pragmas_wal_busy_timeout_foreign_keys(tmp_path: Path) -> None:
    db_path = tmp_path / "store.db"
    store = ClipBotStore(db_path)
    with store._connect() as conn:
        jm = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        bt = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        uv = conn.execute("PRAGMA user_version;").fetchone()[0]
    assert str(jm).lower() == "wal"
    assert int(bt) == 5000
    assert int(fk) == 1
    assert int(uv) >= 1


def test_store_migrates_legacy_v0_schema_without_data_loss(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v0.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE clip_drafts (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            source TEXT NOT NULL,
            source_title TEXT NOT NULL,
            clip_index INTEGER NOT NULL,
            status TEXT NOT NULL,
            title TEXT NOT NULL,
            quote_text TEXT NOT NULL,
            hashtags TEXT NOT NULL,
            start_ms INTEGER NOT NULL,
            end_ms INTEGER NOT NULL,
            duration_ms INTEGER NOT NULL,
            speakers_json TEXT NOT NULL,
            asr_provider TEXT NOT NULL,
            layout_used TEXT NOT NULL,
            caption_style TEXT NOT NULL,
            virality_json TEXT NOT NULL,
            qa_json TEXT NOT NULL,
            mp4_path TEXT NOT NULL,
            srt_path TEXT NOT NULL,
            vtt_path TEXT NOT NULL,
            words_json TEXT NOT NULL,
            handoff_json TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE watchlists (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            source_type TEXT NOT NULL,
            feed_url TEXT NOT NULL,
            interval_minutes INTEGER NOT NULL,
            min_seconds INTEGER NOT NULL,
            max_seconds INTEGER NOT NULL,
            max_clips INTEGER NOT NULL,
            asr_provider TEXT NOT NULL,
            layout TEXT NOT NULL,
            caption_style TEXT NOT NULL,
            status TEXT NOT NULL,
            seen_ids_json TEXT NOT NULL,
            last_checked_at TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL
        );
        INSERT INTO watchlists VALUES (
            'wl_old', 'Legacy Pod', 'podcast_rss', 'https://example.com/rss.xml',
            60, 20, 90, 3, 'auto', 'auto', 'pop', 'active',
            '["ep-1", "ep-2"]', NULL, NULL, '2026-01-01T00:00:00Z'
        );
        INSERT INTO clip_drafts VALUES (
            'dr_old', 'run_1', 'source.mp4', 'Source', 1, 'draft', 'Old Title', 'Hello world.',
            '#Clips', 0, 25000, 25000, '[0]', 'srt', 'speaker_crop', 'pop',
            '{"total":70}', '{"passed":true}', '/tmp/a.mp4', '/tmp/a.srt', '/tmp/a.vtt',
            '[]', NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
        );
        PRAGMA user_version = 0;
        """
    )
    conn.commit()
    conn.close()

    store = ClipBotStore(db_path)
    wl = store.get_watchlist("wl_old")
    dr = store.get_draft("dr_old")
    assert wl is not None
    assert wl.seen_ids == ["ep-1", "ep-2"]
    assert dr is not None
    assert dr.title == "Old Title"
    assert dr.watchlist_id is None
    with store._connect() as c:
        assert int(c.execute("PRAGMA user_version;").fetchone()[0]) >= 1
        assert c.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_store_check_constraints_and_fk_enforced(tmp_path: Path) -> None:
    store = ClipBotStore(tmp_path / "checks.db")
    with store._connect(write=True) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO watchlists (
                id, name, source_type, feed_url, interval_minutes, min_seconds, max_seconds,
                max_clips, asr_provider, layout, caption_style, status, seen_ids_json, created_at
            ) VALUES ('w1', 'Bad', 'podcast_rss', 'https://x.com/f', 0, 20, 90, 3, 'auto', 'auto', 'pop', 'active', '[]', '2026-01-01')
            """
        )
    with store._connect(write=True) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO clip_drafts (
                id, run_id, source, source_title, clip_index, status, title, quote_text, hashtags,
                start_ms, end_ms, duration_ms, speakers_json, asr_provider, layout_used, caption_style,
                virality_json, qa_json, mp4_path, srt_path, vtt_path, words_json, created_at, updated_at, watchlist_id
            ) VALUES (
                'd1', 'r1', 's.mp4', 's', 1, 'bad_status', 'T', 'Q.', '#C', 1000, 500, 500,
                '[0]', 'srt', 'pop', 'pop', '{}', '{}', 'a.mp4', 'a.srt', 'a.vtt', '[]', '2026-01-01', '2026-01-01', 'missing_wl'
            )
            """
        )


def test_watchlist_id_persisted_and_survives_watchlist_deletion(tmp_path: Path) -> None:
    mp4, srt = _make_video_and_srt(tmp_path / "media")
    pipe = ClipBotPipeline(tmp_path / "out")
    wl = pipe.store.save_watchlist(
        WatchlistRecord(
            id="wl_keep",
            name="Keep Drafts",
            source_type="podcast_rss",
            feed_url="https://example.com/rss.xml",
            min_seconds=20,
            max_seconds=28,
            max_clips=1,
        )
    )
    fake_tr = asr.transcribe_from_srt(srt.read_text(encoding="utf-8"))
    pipe._transcriber = lambda *_a, **_k: fake_tr
    drafts = pipe.poll_watchlist(
        wl.id,
        scout_fn=lambda _u, _t, limit=3: [scout.ScoutItem("ep-keep", "Keep Ep", str(mp4))],
    )
    assert len(drafts) == 1
    assert drafts[0].watchlist_id == "wl_keep"

    assert pipe.store.delete_watchlist("wl_keep") is True
    surviving = pipe.store.get_draft(drafts[0].id)
    assert surviving is not None
    assert surviving.watchlist_id is None


def test_seen_ids_unbounded_and_crash_resilient(tmp_path: Path) -> None:
    mp4, srt = _make_video_and_srt(tmp_path / "media")
    pipe = ClipBotPipeline(tmp_path / "out")
    wl = WatchlistRecord(
        id="wl_many",
        name="Many Seen",
        source_type="podcast_rss",
        feed_url="https://example.com/rss.xml",
        min_seconds=20,
        max_seconds=28,
        max_clips=1,
        seen_ids=[f"ep-{i}" for i in range(620)],
    )
    pipe.store.save_watchlist(wl)
    loaded = pipe.store.get_watchlist("wl_many")
    assert loaded is not None
    assert len(loaded.seen_ids) == 620
    assert loaded.seen_ids[0] == "ep-0"
    assert loaded.seen_ids[-1] == "ep-619"

    fake_tr = asr.transcribe_from_srt(srt.read_text(encoding="utf-8"))
    calls: list[str] = []

    def flaky_run(req: PipelineRunRequest, *, allowed_roots=None):
        calls.append(req.source)
        if "boom" in req.source:
            raise RuntimeError("transient item failure")
        return ClipBotPipeline.run(pipe, req, allowed_roots=allowed_roots)

    pipe._transcriber = lambda *_a, **_k: fake_tr
    with patch.object(pipe, "run", side_effect=flaky_run), pytest.raises(RuntimeError):
        pipe.poll_watchlist(
            wl.id,
            scout_fn=lambda _u, _t, limit=3: [
                scout.ScoutItem("ep-ok", "OK", str(mp4)),
                scout.ScoutItem("ep-boom", "Boom", "/nonexistent/boom.mp4"),
            ],
        )
    assert pipe.store.is_watchlist_item_seen(wl.id, "ep-ok") is True
    assert pipe.store.is_watchlist_item_seen(wl.id, "ep-boom") is False


def test_concurrent_trim_and_review_no_clobber_or_partial_leak(tmp_path: Path) -> None:
    mp4, srt = _make_video_and_srt(tmp_path / "media")
    pipe = ClipBotPipeline(tmp_path / "out")
    draft = pipe.run(
        PipelineRunRequest(
            source=str(mp4),
            srt_path=str(srt),
            min_seconds=20,
            max_seconds=28,
            max_clips=1,
            layout="speaker_crop",
        )
    )[0]

    with ThreadPoolExecutor(max_workers=3) as pool:
        f1 = pool.submit(pipe.trim_draft, draft.id, 0, 15_000, "Trimmed A", "speaker_crop", "pop")
        f2 = pool.submit(pipe.trim_draft, draft.id, 0, 26_500, "Trimmed B", "quote_card", "boxed")
        f3 = pool.submit(pipe.review_draft, draft.id, "rejected", None)
        res = [f1.result(), f2.result(), f3.result()]

    assert len(res) == 3
    partials = list(Path(draft.mp4_path).parent.glob("*.partial.*"))
    assert partials == []
    final = pipe.store.get_draft(draft.id)
    assert final is not None
    assert Path(final.mp4_path).is_file()
    assert final.qa["passed"] is True


def test_concurrent_poll_watchlist_no_duplicate_clips(tmp_path: Path) -> None:
    mp4, srt = _make_video_and_srt(tmp_path / "media")
    pipe = ClipBotPipeline(tmp_path / "out")
    wl = pipe.store.save_watchlist(
        WatchlistRecord(
            id="wl_conc",
            name="Concurrent",
            source_type="podcast_rss",
            feed_url="https://example.com/rss.xml",
            min_seconds=20,
            max_seconds=28,
            max_clips=1,
        )
    )
    fake_tr = asr.transcribe_from_srt(srt.read_text(encoding="utf-8"))
    pipe._transcriber = lambda *_a, **_k: fake_tr
    def fake_scout(_u, _t, limit=3):
        return [scout.ScoutItem("ep-single", "Ep", str(mp4))]

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1 = pool.submit(pipe.poll_watchlist, wl.id, fake_scout)
        r2 = pool.submit(pipe.poll_watchlist, wl.id, fake_scout)
        c1, c2 = r1.result(), r2.result()

    assert len(c1) + len(c2) == 1
    assert len(pipe.store.list_drafts()) == 1


# ---------- 2. Path Containment & Error Sanitization ----------


def test_path_containment_blocks_etc_passwd_traversal_and_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    media_root = tmp_path / "allowed_media"
    media_root.mkdir()
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"secret")
    symlink = media_root / "escape.mp4"
    symlink.symlink_to(outside)

    client = TestClient(api.app)
    r_passwd = client.post("/v1/clipbot/runs", json={"source": "/etc/passwd"})
    assert r_passwd.status_code == 403
    assert "/etc/passwd" not in r_passwd.json()["detail"]

    r_bad_srt = client.post("/v1/clipbot/runs", json={"source": str(outside), "srt_path": str(tmp_path / "out.db")})
    assert r_bad_srt.status_code in (403, 422)

    monkeypatch.setenv("CLIPBOT_MEDIA_ROOT", str(media_root))
    r_sym = client.post("/v1/clipbot/runs", json={"source": str(symlink)})
    assert r_sym.status_code == 403
    assert str(outside) not in r_sym.json()["detail"]

    with pytest.raises(PermissionError):
        mcp_server.clipbot_run(source=str(symlink))


def test_sidecar_srt_symlink_escape_blocked_in_asr_and_http_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    media_root = tmp_path / "allowed"
    outside = tmp_path / "outside"
    media_root.mkdir()
    outside.mkdir()
    mp3 = _make_audio_only_mp3(media_root / "episode.mp3", duration_s=26)
    secret_srt = outside / "secret.srt"
    secret_srt.write_text(
        "1\n00:00:00,200 --> 00:00:24,000\nConfidential outside data leaked through sidecar symlink?\n",
        encoding="utf-8",
    )
    sidecar = media_root / "episode.srt"
    sidecar.symlink_to(secret_srt)

    with pytest.raises(PermissionError):
        asr.transcribe_media(
            mp3, tmp_path / "work", provider="srt", srt_path=None, allowed_roots=[media_root]
        )

    monkeypatch.setenv("CLIPBOT_MEDIA_ROOT", str(media_root))
    client = TestClient(api.app)
    resp = client.post(
        "/v1/clipbot/runs?sync=true",
        json={
            "source": str(mp3),
            "asr_provider": "srt",
            "min_seconds": 20,
            "max_seconds": 26,
            "max_clips": 1,
        },
    )
    assert resp.status_code == 403
    assert str(outside) not in resp.json()["detail"]


# ---------- 3. Netguard SSRF, DNS Pinning, Redirects, Bounded Reads, Retries & Scout ----------


def test_netguard_blocks_private_loopback_metadata_userinfo_and_dns_rebinding() -> None:
    bad_urls = [
        "file:///etc/passwd",
        "ftp://example.com/a.mp4",
        "http://127.0.0.1/hook",
        "http://0177.0.0.1/secret",
        "http://0177.0.0.01/secret",
        "http://127.1/secret",
        "http://2130706433/secret",
        "http://0x7f.0.0.1/secret",
        "http://127.0.0.1./secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://[::1]/hook",
        "https://user:pass@example.com/feed.xml",
        "http://localhost.evil.com/hook",
        "--exec=id",
    ]
    for url in bad_urls:
        with pytest.raises(netguard.SSRFError):
            netguard.validate_and_pin_url(url, allow_http=True, allow_loopback=False)

    client = TestClient(api.app)
    assert client.post("/v1/clipbot/runs", json={"source": "http://0177.0.0.1/secret"}).status_code == 422
    assert (
        client.post(
            "/clips",
            json={"url": "http://0177.0.0.1/secret", "start": "0:01", "end": "0:05", "hashtags": "#a", "quote": "hi"},
        ).status_code
        == 422
    )

    with (
        patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("169.254.169.254", 443))]),
        pytest.raises(netguard.SSRFError),
    ):
        netguard.validate_and_pin_url("https://rebind.example.com/feed.xml", allow_http=False, allow_loopback=False)

    with (
        patch("socket.getaddrinfo", return_value=[(10, 1, 6, "", ("::ffff:127.0.0.1", 443, 0, 0))]),
        pytest.raises(netguard.SSRFError),
    ):
        netguard.validate_and_pin_url("https://v4mapped.example.com/feed.xml", allow_http=False, allow_loopback=False)


def test_netguard_rejects_non_canonical_ipv4_08_09_idna_and_allows_numeric_dns() -> None:
    non_canonical_hosts = [
        "08.0.0.1",
        "09.0.0.1",
        "8.8.8.08",
        "8.08.8.8",
        "008.008.008.008",
        "0177.0.0.1",
        "0x7f000001",
        "2130706433",
        "127.1",
        "8.8.8.8.",
        "\uff10\uff11\uff17\uff17.\uff10.\uff10.\uff11",
    ]
    with patch("socket.getaddrinfo", side_effect=AssertionError("must reject non-canonical IPv4 before getaddrinfo")):
        for host in non_canonical_hosts:
            with pytest.raises(netguard.SSRFError):
                netguard.validate_and_pin_url(f"https://{host}/feed.xml", allow_http=False, allow_loopback=False)

    legit_hosts = [
        "01.example.com",
        "99designs.com",
        "0177.example.com",
        "feeds.example.com",
    ]
    with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]) as mock_gai:
        for host in legit_hosts:
            pinned = netguard.validate_and_pin_url(f"https://{host}/feed.xml", allow_http=False, allow_loopback=False)
            assert pinned.host == host
            assert pinned.sockaddr == ("93.184.216.34", 443)
        assert mock_gai.call_count == len(legit_hosts)


def test_netguard_blocks_redirects_and_oversized_body() -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"x" * 2048)

        def log_message(self, *args) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        with pytest.raises(netguard.SSRFError, match="redirect"):
            netguard.request_bytes(f"{base}/redirect", allow_http=True, allow_loopback=True, max_bytes=4096)
        with pytest.raises(netguard.SSRFError, match="exceeded maximum"):
            netguard.request_bytes(f"{base}/big", allow_http=True, allow_loopback=True, max_bytes=512)
    finally:
        srv.shutdown()
        srv.server_close()


def test_netguard_retries_429_and_503_but_fails_fast_on_401() -> None:
    attempts = {"retry": 0, "auth": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/flaky":
                attempts["retry"] += 1
                if attempts["retry"] == 1:
                    self.send_response(429)
                    self.send_header("Retry-After", "0")
                    self.end_headers()
                elif attempts["retry"] == 2:
                    self.send_response(503)
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"ok":true}')
            else:
                attempts["auth"] += 1
                self.send_response(401)
                self.end_headers()

        def log_message(self, *args) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        res = netguard.request_bytes(f"{base}/flaky", allow_http=True, allow_loopback=True, max_retries=2)
        assert res.status == 200
        assert attempts["retry"] == 3

        res_401 = netguard.request_bytes(f"{base}/unauth", allow_http=True, allow_loopback=True, max_retries=2)
        assert res_401.status == 401
        assert attempts["auth"] == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_scout_feed_playlist_failure_raises_without_xml_fallback() -> None:
    fake_proc = subprocess.CompletedProcess(args=["yt-dlp"], returncode=1, stdout="", stderr="network err")
    with (
        patch("clipbot.netguard.validate_and_pin_url", return_value=None),
        patch("subprocess.run", return_value=fake_proc),
        patch("clipbot.scout.request_bytes", side_effect=AssertionError("must not fall back to XML")),
        pytest.raises(RuntimeError, match="playlist scout failed"),
    ):
        scout.scout_feed("https://www.youtube.com/playlist?list=PL123", source_type="playlist")

    with pytest.raises(ValueError, match="youtube_channel ID"):
        scout.scout_feed("UCbad&inject=1", source_type="youtube_channel")

    mrss = """<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel>
      <item><guid>m1</guid><title>Ep Media</title><media:content url="https://cdn.example.com/a.mp3"/></item>
      <item><guid>m2</guid><title>Bad Scheme</title><enclosure url="file:///etc/passwd"/></item>
    </channel></rss>"""
    parsed = scout.parse_feed_xml(mrss)
    assert [i.item_id for i in parsed] == ["m1"]


def test_yt_dlp_subprocesses_include_double_dash_and_reject_flag_urls(tmp_path: Path) -> None:
    with patch("subprocess.run", side_effect=AssertionError("must not invoke subprocess")):
        with pytest.raises(netguard.SSRFError):
            asr.download_source_media("--exec=id", tmp_path)
        with pytest.raises(netguard.SSRFError):
            clipmaker.download_clip("--exec=id", "0:01", "0:05", tmp_path / "x.mp4")

    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        seen_cmds.append(list(cmd))
        (tmp_path / "source.mp4").write_bytes(b"mp4bytes")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"title": "Test"}', stderr="")

    with patch("clipbot.asr.validate_and_pin_url"), patch("subprocess.run", side_effect=fake_run):
        path, _ = asr.download_source_media("https://example.com/watch?v=1", tmp_path)
        assert path.name == "source.mp4"
    for cmd in seen_cmds:
        assert "--" in cmd
        assert cmd[cmd.index("--") + 1] == "https://example.com/watch?v=1"


def test_real_yt_dlp_binary_download_source_and_clipmaker_no_invalid_flags(tmp_path: Path) -> None:
    mp3 = _make_audio_only_mp3(tmp_path / "host.mp3", duration_s=3)
    payload = mp3.read_bytes()

    class MediaHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), MediaHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        orig_pin = netguard.validate_and_pin_url
        with patch(
            "clipbot.asr.validate_and_pin_url",
            side_effect=lambda u, **_k: orig_pin(u, allow_http=True, allow_loopback=True),
        ):
            dl_path, _title = asr.download_source_media(f"http://127.0.0.1:{srv.server_port}/host.mp3", tmp_path / "dl")
        assert dl_path.is_file() and dl_path.stat().st_size == len(payload)

        # Verify clipmaker.download_clip invokes real yt-dlp cleanly (including /ba/b fallback)
        with patch(
            "clipmaker.validate_and_pin_url",
            side_effect=lambda u, **_k: orig_pin(u, allow_http=True, allow_loopback=True),
        ):
            clipmaker.download_clip(f"http://127.0.0.1:{srv.server_port}/host.mp3", "0:00", "0:02", tmp_path / "out.mp4")
        assert any(p.is_file() and p.stat().st_size > 0 for p in tmp_path.glob("out.*"))
    finally:
        srv.shutdown()
        srv.server_close()

    probe_proc = subprocess.run(
        ["yt-dlp", "--no-playlist", "--dump-single-json", "--", "https://example.invalid/"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert "no such option" not in probe_proc.stderr.lower()


def test_handoff_webhook_local_policy_and_prefix_bypass_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    draft = ClipDraftRecord(
        id="d1",
        run_id="r1",
        source="s.mp4",
        source_title="s",
        clip_index=1,
        status="approved",
        title="Valid",
        quote_text="Hello world.",
        hashtags="#Clips",
        start_ms=0,
        end_ms=22000,
        duration_ms=22000,
        speakers=[0],
        asr_provider="srt",
        layout_used="speaker_crop",
        caption_style="pop",
        virality={"total": 70},
        qa={"passed": True},
        mp4_path="a.mp4",
        srt_path="a.srt",
        vtt_path="a.vtt",
    )
    for bad in ("http://localhost.evil.com/hook", "http://127.0.0.1.nip.io/hook"):
        with pytest.raises(HandoffError) as exc_info:
            handoff.handoff_to_webhook(draft, webhook_url=bad)
        assert exc_info.value.status_code == 422

    monkeypatch.setenv("CLIPBOT_API_TOKEN", "secret-tok")
    with pytest.raises(HandoffError) as exc_info2:
        handoff.handoff_to_webhook(draft, webhook_url="http://127.0.0.1:9999/hook")
    assert exc_info2.value.status_code == 422

    monkeypatch.delenv("CLIPBOT_API_TOKEN", raising=False)
    monkeypatch.setenv("CLIPBOT_ALLOW_LOCAL_WEBHOOK", "0")
    with pytest.raises(HandoffError) as exc_info3:
        handoff.handoff_to_webhook(draft, webhook_url="http://127.0.0.1:9999/hook")
    assert exc_info3.value.status_code == 422


def test_poll_due_watchlists_naive_and_z_iso_timestamps(tmp_path: Path) -> None:
    pipe = ClipBotPipeline(tmp_path / "out")
    pipe.store.save_watchlist(
        WatchlistRecord(
            id="wl_naive",
            name="Naive Due",
            source_type="podcast_rss",
            feed_url="https://example.com/a.xml",
            interval_minutes=60,
            last_checked_at="2020-01-01T00:00:00",
        )
    )
    pipe.store.save_watchlist(
        WatchlistRecord(
            id="wl_future",
            name="Future Z",
            source_type="podcast_rss",
            feed_url="https://example.com/b.xml",
            interval_minutes=60,
            last_checked_at="2099-01-01T00:00:00Z",
        )
    )
    summary = pipe.poll_due_watchlists(scout_fn=lambda _u, _t, limit=3: [])
    assert summary["polled"] == 1


# ---------- 4. Audio-Only Podcast RSS Fallback ----------


def test_audio_only_podcast_mp3_pipeline_and_trim(tmp_path: Path) -> None:
    mp3 = _make_audio_only_mp3(tmp_path / "podcast.mp3", duration_s=26)
    srt = tmp_path / "podcast.srt"
    srt.write_text(
        """1
00:00:00,400 --> 00:00:11,000
Why do great audio podcasts outperform scripted studio shows every single time?

2
00:00:11,400 --> 00:00:24,500
Because unscripted conversation exposes real conviction that audiences immediately trust!
""",
        encoding="utf-8",
    )
    pipe = ClipBotPipeline(tmp_path / "out")
    drafts = pipe.run(
        PipelineRunRequest(
            source=str(mp3),
            srt_path=str(srt),
            min_seconds=20,
            max_seconds=26,
            max_clips=1,
            layout="auto",
        )
    )
    assert len(drafts) == 1
    d = drafts[0]
    assert d.layout_used == "quote_card"
    assert d.qa["passed"] is True
    info = asr.probe_media(d.mp4_path)
    assert (info["width"], info["height"]) == (1080, 1920)
    assert info["has_video"] is True and info["has_audio"] is True

    trimmed = pipe.trim_draft(d.id, start_ms=0, end_ms=12_000, layout="speaker_crop")
    assert trimmed.layout_used == "quote_card"
    assert trimmed.qa["passed"] is True


def test_audio_mp3_with_attached_pic_png_cover_art_falls_back_to_quote_card(tmp_path: Path) -> None:
    audio_raw = _make_audio_only_mp3(tmp_path / "raw.mp3", duration_s=26)
    cover_png = tmp_path / "cover.png"
    Image.new("RGB", (400, 400), (40, 80, 140)).save(cover_png)
    mp3_cover = tmp_path / "podcast_cover.mp3"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-i",
            str(audio_raw),
            "-i",
            str(cover_png),
            "-map",
            "0:a",
            "-map",
            "1:v",
            "-c:a",
            "copy",
            "-c:v",
            "png",
            "-disposition:v:0",
            "attached_pic",
            str(mp3_cover),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )

    probed = asr.probe_media(mp3_cover)
    assert probed["has_video"] is False
    assert probed["has_audio"] is True

    srt = tmp_path / "podcast_cover.srt"
    srt.write_text(
        """1
00:00:00,400 --> 00:00:11,000
Why do embedded album art streams break naive video detection?

2
00:00:11,400 --> 00:00:24,500
Because attached pictures are still images rather than motion video streams!
""",
        encoding="utf-8",
    )
    pipe = ClipBotPipeline(tmp_path / "out")
    drafts = pipe.run(
        PipelineRunRequest(
            source=str(mp3_cover),
            srt_path=str(srt),
            min_seconds=20,
            max_seconds=26,
            max_clips=1,
            layout="auto",
        )
    )
    assert len(drafts) == 1
    assert drafts[0].layout_used == "quote_card"
    assert drafts[0].qa["passed"] is True
    out_probe = asr.probe_media(drafts[0].mp4_path)
    assert (out_probe["width"], out_probe["height"]) == (1080, 1920)
    assert out_probe["has_video"] is True and out_probe["has_audio"] is True


# ---------- 5. R3 ASR, Moments, Reframing, Captions & QA Edge Cases ----------


def test_deepgram_retries_streaming_401_402_not_masked_and_monotonicity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wav = tmp_path / "test.wav"
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x01" * 1600)

    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-test-key")

    for code in (401, 402):
        resp = netguard.HTTPResponseData(status=code, headers={}, body=b'{"err":"auth"}')
        with patch("clipbot.asr.request_bytes", return_value=resp):
            with pytest.raises(asr.ASRError) as exc_info:
                asr.transcribe_media(wav, tmp_path / f"work_{code}", provider="auto")
            assert exc_info.value.status_code == code

    tr = asr.parse_deepgram_response(
        {
            "results": {
                "channels": [
                    {
                        "detected_language": "en",
                        "alternatives": [
                            {
                                "words": [
                                    {"word": "one", "start": 1.2, "end": 1.5, "speaker": 2},
                                    {"word": "two", "start": 1.1, "end": 1.3, "speaker": 2},
                                    {"word": "three.", "start": 1.25, "end": 1.26, "speaker": 5},
                                ]
                            }
                        ],
                    }
                ]
            }
        }
    )
    for i in range(len(tr.words)):
        assert tr.words[i].start_ms < tr.words[i].end_ms
        if i > 0:
            assert tr.words[i - 1].start_ms <= tr.words[i].start_ms
            assert tr.words[i - 1].end_ms <= tr.words[i].end_ms

    tr_null = asr.parse_deepgram_response(
        {
            "results": {
                "channels": [
                    {
                        "detected_language": "en",
                        "alternatives": [
                            {
                                "words": [
                                    {"word": "hi", "start": None, "end": None, "speaker": None},
                                    {"word": "there.", "start": 1.0, "end": None, "speaker": 0},
                                ]
                            }
                        ],
                    }
                ]
            }
        }
    )
    assert [w.text for w in tr_null.words] == ["hi", "there."]
    assert tr_null.words[0].start_ms < tr_null.words[0].end_ms <= tr_null.words[1].start_ms < tr_null.words[1].end_ms


def test_faster_whisper_caching_monotonicity_and_short_wav_diarize(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asr._WHISPER_MODEL_CACHE.clear()
    wav = tmp_path / "short.wav"
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 320)  # 20ms

    assert asr.diarize_wav_16k(wav, [WordToken("hi", 0, 15, 0)]) == [0]

    init_count = {"n": 0}

    class FakeWord:
        def __init__(self, word: str, start: float, end: float) -> None:
            self.word, self.start, self.end = word, start, end

    class FakeModel:
        def __init__(self, *args, **kwargs) -> None:
            init_count["n"] += 1

        def transcribe(self, *_args, **_kwargs):
            seg = types.SimpleNamespace(words=[FakeWord(" Hello", 1.0, 1.3), FakeWord("   ", 1.3, 1.4), FakeWord("world.", 0.9, 1.1)])
            return [seg], types.SimpleNamespace(language="en")

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel))
    tr1 = asr.transcribe_faster_whisper(wav, model_size="tiny-test")
    tr2 = asr.transcribe_faster_whisper(wav, model_size="tiny-test")
    assert init_count["n"] == 1
    assert [w.text for w in tr1.words] == ["Hello", "world."]
    assert tr1.words[0].start_ms <= tr1.words[1].start_ms
    assert tr1.words[0].end_ms <= tr1.words[1].end_ms
    assert len(tr2.words) == 2


def _make_stub_numpy():
    class _StubNdarray:
        def __init__(self, data: list[float], shape: tuple[int, ...], dtype: object) -> None:
            self._data = data
            self.shape = shape
            self.dtype = dtype

        @property
        def size(self) -> int:
            return len(self._data)

        def astype(self, dtype: object) -> _StubNdarray:
            return _StubNdarray([float(x) for x in self._data], self.shape, dtype)

        def __truediv__(self, denom: float) -> _StubNdarray:
            return _StubNdarray([x / denom for x in self._data], self.shape, self.dtype)

        def reshape(self, rows: int, cols: int) -> _StubNdarray:
            actual_rows = (len(self._data) // cols) if rows == -1 else rows
            return _StubNdarray(list(self._data), (actual_rows, cols), self.dtype)

        def mean(self, axis: int = 1) -> _StubNdarray:
            if axis != 1 or len(self.shape) != 2:
                raise NotImplementedError
            rows, cols = self.shape
            averaged = [sum(self._data[r * cols : (r + 1) * cols]) / cols for r in range(rows)]
            return _StubNdarray(averaged, (rows,), self.dtype)

        def __len__(self) -> int:
            return self.shape[0]

        def __iter__(self):
            return iter(self._data)

    def _frombuffer(raw: bytes, dtype: str = "<i2") -> _StubNdarray:
        assert dtype == "<i2"
        samples = array.array("h")
        samples.frombytes(raw)
        if sys.byteorder != "little":
            samples.byteswap()
        return _StubNdarray([float(x) for x in samples], (len(samples),), dtype)

    def _linspace(start: float, stop: float, num: int) -> list[float]:
        if num <= 1:
            return [float(start)]
        step = (stop - start) / (num - 1)
        return [float(start) + step * idx for idx in range(num)]

    def _arange(stop: int) -> list[int]:
        return list(range(stop))

    def _interp(x_vals: list[float], xp: list[int], fp: _StubNdarray) -> _StubNdarray:
        fp_vals = fp._data
        last = len(xp) - 1
        out: list[float] = []
        for xv in x_vals:
            if xv <= xp[0]:
                out.append(fp_vals[0])
            elif xv >= xp[last]:
                out.append(fp_vals[last])
            else:
                lo = int(xv)
                hi = min(last, lo + 1)
                frac = xv - lo
                out.append(fp_vals[lo] * (1.0 - frac) + fp_vals[hi] * frac)
        return _StubNdarray(out, (len(out),), "float64")

    return types.SimpleNamespace(
        ndarray=_StubNdarray,
        float32="float32",
        frombuffer=_frombuffer,
        linspace=_linspace,
        arange=_arange,
        interp=_interp,
    )


def test_faster_whisper_decodes_wav_to_float32_ndarray_and_handles_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asr._WHISPER_MODEL_CACHE.clear()
    seen_audio: list[object] = []

    class FakeWord:
        def __init__(self, word: str, start: float, end: float) -> None:
            self.word, self.start, self.end = word, start, end

    class FakeModel:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def transcribe(self, audio, **_kwargs):
            seen_audio.append(audio)
            return [types.SimpleNamespace(words=[FakeWord("Clip", 0.1, 0.4)])], types.SimpleNamespace(language="en")

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel))

    # 1. 48 kHz stereo 16-bit PCM WAV -> 16 kHz mono float32 ndarray (1.0s -> 16000 samples)
    wav_48k_stereo = tmp_path / "stereo_48k.wav"
    frames = bytearray()
    for i in range(48_000):
        left = 12000 if (i % 100) < 50 else -12000
        right = 4000 if (i % 100) < 50 else -4000
        frames.extend(struct.pack("<hh", left, right))
    with wave.open(str(wav_48k_stereo), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(48_000)
        wf.writeframes(bytes(frames))

    if importlib.util.find_spec("numpy") is not None:
        import numpy as np  # type: ignore[import-not-found]
    else:
        np = _make_stub_numpy()
        monkeypatch.setitem(sys.modules, "numpy", np)

    decoded = asr._load_wav_16k(wav_48k_stereo)
    assert isinstance(decoded, np.ndarray)
    assert decoded.dtype == np.float32
    assert len(decoded) == 16_000
    assert all(-1.0 <= float(s) <= 1.0 for s in decoded)

    # Also verify transcribe_faster_whisper normalizes 48 kHz stereo -> 16 kHz mono for both Whisper & diarizer
    diarize_inputs: list[tuple[int, int, int]] = []
    orig_diarize = asr.diarize_wav_16k

    def _capture_diarize(path: Path, words, max_speakers: int = 4):
        with wave.open(str(path), "rb") as wf:
            diarize_inputs.append((wf.getnchannels(), wf.getsampwidth(), wf.getframerate()))
        return orig_diarize(path, words, max_speakers=max_speakers)

    monkeypatch.setattr(asr, "diarize_wav_16k", _capture_diarize)
    tr_stereo = asr.transcribe_faster_whisper(wav_48k_stereo, model_size="tiny-decode")
    assert [w.text for w in tr_stereo.words] == ["Clip"]
    assert diarize_inputs == [(1, 2, 16_000)]

    # 2. 24-bit PCM WAV (pcm_s24le) falls back through extract_wav_16k without passing str/Path
    wav_24bit = tmp_path / "pcm24.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-i",
            str(wav_48k_stereo),
            "-t",
            "0.5",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s24le",
            str(wav_24bit),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    with pytest.raises(ValueError, match="expected 16-bit PCM"):
        asr._load_wav_16k(wav_24bit)
    tr_24 = asr.transcribe_faster_whisper(wav_24bit, model_size="tiny-decode")
    assert [w.text for w in tr_24.words] == ["Clip"]

    assert len(seen_audio) == 2
    for arg in seen_audio:
        assert not isinstance(arg, (str, Path))
        assert isinstance(arg, np.ndarray)
        assert arg.dtype == np.float32

    # 3. Missing, empty 0-byte, and corrupt non-WAV inputs raise ASRError
    with pytest.raises(asr.ASRError, match="not found"):
        asr.transcribe_faster_whisper(tmp_path / "does_not_exist.wav", model_size="tiny-decode")

    empty_wav = tmp_path / "empty.wav"
    empty_wav.write_bytes(b"")
    with pytest.raises(asr.ASRError, match="empty"):
        asr.transcribe_faster_whisper(empty_wav, model_size="tiny-decode")

    corrupt_wav = tmp_path / "corrupt.wav"
    corrupt_wav.write_bytes(b"not-a-valid-wav-or-media-file" * 4)
    with pytest.raises(asr.ASRError):
        asr.transcribe_faster_whisper(corrupt_wav, model_size="tiny-decode")

    # 4. Stdlib array('f') fallback when numpy is absent
    monkeypatch.setitem(sys.modules, "numpy", None)
    fallback_decoded = asr._load_wav_16k(wav_48k_stereo)
    assert isinstance(fallback_decoded, array.array)
    assert fallback_decoded.typecode == "f"
    assert len(fallback_decoded) == 16_000
    tr_fallback = asr.transcribe_faster_whisper(wav_48k_stereo, model_size="tiny-decode")
    assert [w.text for w in tr_fallback.words] == ["Clip"]


def test_diarize_wav_16k_splits_sentence_boundaries_when_whisper_pads_pause(tmp_path: Path) -> None:
    # Speaker 0 (170 Hz) for 2s followed immediately (gap 200ms <= 550ms) by Speaker 1 (110 Hz) for 2s
    import math

    wav = tmp_path / "two_spk_tight_gap.wav"
    pcm = bytearray()
    for i in range(16_000 * 4):
        freq = 170.0 if i < 16_000 * 2 else 110.0
        val = int(12000 * math.sin(2.0 * math.pi * freq * (i / 16_000.0)))
        pcm.extend(struct.pack("<h", val))
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16_000)
        wf.writeframes(bytes(pcm))

    words = [
        WordToken("First", 0, 500, 0),
        WordToken("speaker", 520, 1100, 0),
        WordToken("done.", 1120, 1900, 0),
        WordToken("Second", 2100, 2600, 0),  # 200ms gap <= 550ms
        WordToken("speaker", 2620, 3200, 0),
        WordToken("here.", 3220, 3900, 0),
    ]
    labels = asr.diarize_wav_16k(wav, words)
    assert labels == [0, 0, 0, 1, 1, 1]


def test_srt_short_cue_clamping_tags_and_monotonicity() -> None:
    srt = """1
00:00:01,000 --> 00:00:01,002
<i>One</i> two three four five six.

2
00:00:01,001 --> 00:00:02,000
[Music]

3
00:00:01,200 --> 00:00:02,200
[Speaker 1]: [Music]

4
00:00:01,300 --> 00:00:02,300
SPEAKER_0: [MUSIC PLAYING]

5
00:00:01,350 --> 00:00:02,350
(Applause)

6
00:00:01,500 --> 00:00:03,000
{\\an8}<font color="#fff">[Speaker 2]: Final word!</font>
"""
    tr = asr.transcribe_from_srt(srt)
    texts = [w.text for w in tr.words]
    assert texts == ["One", "two", "three", "four", "five", "six.", "Final", "word!"]
    for i, w in enumerate(tr.words):
        assert w.start_ms < w.end_ms
        if i > 0:
            assert tr.words[i - 1].start_ms <= w.start_ms
            assert tr.words[i - 1].end_ms <= w.end_ms


def test_moments_abbreviations_no_punctuation_and_llm_rerank(monkeypatch: pytest.MonkeyPatch) -> None:
    words = [
        WordToken("Dr.", 0, 400, 0),
        WordToken("Smith", 420, 800, 0),
        WordToken("visited", 820, 1200, 0),
        WordToken("the", 1220, 1400, 0),
        WordToken("U.S.", 1420, 1900, 0),
        WordToken("market,", 1920, 2400, 0),
        WordToken("e.g.", 2420, 2900, 0),
        WordToken("SaaS.", 2920, 24_000, 0),
    ]
    spans = moments.split_into_sentences(words)
    assert len(spans) == 1
    title, _ = moments.derive_title_and_highlight(" ".join(w.text for w in words))
    assert not title.startswith("Dr") or len(title) > 5

    no_punct = TranscriptResult(
        words=(WordToken("hello", 0, 10_000, 0), WordToken("world", 10_000, 25_000, 0)),
        language="en",
        provider="srt",
        speaker_count=1,
    )
    assert moments.find_highlight_moments(no_punct, min_seconds=20, max_seconds=30) == []

    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test")
    cands = [
        MomentCandidate(0, 21000, "A", "A.", (WordToken("A.", 0, 21000),), (0,), 10.0, (), ViralityScore(50, 50, 50, 50, 50)),
        MomentCandidate(22000, 44000, "B", "B.", (WordToken("B.", 22000, 44000),), (0,), 9.0, (), ViralityScore(45, 45, 45, 45, 45)),
    ]
    bad_resp = netguard.HTTPResponseData(
        status=200,
        headers={},
        body=json.dumps({"choices": [{"message": {"content": '{"picks": [true, 99, 1]}'}}]}).encode("utf-8"),
    )
    with patch("clipbot.moments.request_bytes", return_value=bad_resp):
        picked = moments._optional_llm_rerank(cands, 2)
    assert picked == [cands[1]]


def test_reframe_crop_box_and_portrait_fallback(tmp_path: Path) -> None:
    for (sw, sh, cx) in [(1280, 720, 0.0), (1279, 719, 1.0), (720, 1280, -2.0), (500, 500, float("nan"))]:
        w, h, x, y = reframe.crop_box(sw, sh, 1080, 1920, cx)
        assert w >= 2 and h >= 2 and w % 2 == 0 and h % 2 == 0
        assert 0 <= x and 0 <= y and x + w <= sw and y + h <= sh

    with pytest.raises(ValueError):
        reframe.crop_box(1, 720, 1080, 1920, 0.5)

    with patch("subprocess.run", side_effect=AssertionError("must skip ffmpeg probes for audio-only")):
        plan = reframe.plan_framing(tmp_path / "a.mp3", 0, 5000, 0, 0, requested="auto", has_video=False)
    assert plan.mode == "quote_card" and plan.has_video is False


def test_reframe_plan_framing_handles_decompression_bomb_error(tmp_path: Path) -> None:
    def _png_chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    bomb_png = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 100_000, 100_000, 8, 2, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(b"\x00"))
        + _png_chunk(b"IEND", b"")
    )
    with patch(
        "clipbot.reframe.subprocess.run",
        return_value=subprocess.CompletedProcess(["ffmpeg"], 0, stdout=bomb_png, stderr=b""),
    ):
        plan = reframe.plan_framing(
            tmp_path / "bomb.mp4",
            0,
            5000,
            1920,
            1080,
            requested="speaker_crop",
            samples=1,
        )
    assert plan == reframe.FramingPlan(mode="speaker_crop", primary_center_x=0.5, secondary_center_x=None, has_video=True)


def test_captions_all_styles_linux_font_long_word_drift_and_partial_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(captions, "FONT_CANDIDATES", ("/nonexistent/font.ttf",))
    fnt = captions._load_font(64)
    assert fnt is not None

    long_words = [
        WordToken("SUPERCALIFRAGILISTICEXPIALIDOCIOUSTESTWORD", 0, 600, 0),
        WordToken("works!", 620, 1200, 0),
    ]
    for style in ("pop", "highlight", "boxed", "sweep"):
        img = captions._draw_caption_frame(long_words, 0, style, "speaker_crop")  # type: ignore[arg-type]
        assert img.size == (1080, 1920)

    rapid_words = [WordToken(f"w{i}", i * 10, i * 10 + 5, 0) for i in range(40)]
    concat_path = captions.build_caption_concat_track(
        captions.group_caption_pages(rapid_words, words_per_page=3),
        duration_ms=1000,
        work_dir=tmp_path / "caps",
        style_name="pop",
        framing_mode="speaker_crop",
    )
    total_dur = sum(
        float(line.split()[1])
        for line in concat_path.read_text(encoding="utf-8").splitlines()
        if line.startswith("duration ")
    )
    assert total_dur <= 1.005

    mp4, _ = _make_video_and_srt(tmp_path / "media", duration_s=4)
    out_mp4 = tmp_path / "out" / "clip.mp4"
    with (
        patch("subprocess.run", return_value=subprocess.CompletedProcess(["ffmpeg"], 1, stdout="", stderr="boom")),
        pytest.raises(RuntimeError, match="ffmpeg clip render failed"),
    ):
        captions.render_clip_mp4(
            mp4, 0, 2000, 1280, 720, long_words, reframe.FramingPlan("speaker_crop"), "pop", out_mp4, tmp_path / "w"
        )
    assert list(out_mp4.parent.glob("*.partial.*")) == []
    assert list(out_mp4.parent.glob(".*.partial.*")) == []


def test_quote_card_header_60char_unbroken_tokens_fit_within_margins_all_styles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    words = [WordToken("W" * 60, 0, 500, 0), WordToken("works!", 500, 1000, 0)]
    hdr = ("#Podcast " + "#LongTag" * 10, f"{'W' * 60} works!", "works")
    for use_fallback in (False, True):
        if use_fallback:
            monkeypatch.setattr(captions, "FONT_CANDIDATES", ("/nonexistent/font.ttf",))
        for style in ("pop", "highlight", "boxed", "sweep"):
            img = captions._draw_caption_frame(
                words,
                0,
                style,  # type: ignore[arg-type]
                "quote_card",
                quote_header=hdr,
            )
            px = img.load()
            for y in range(501):
                for x in (*range(30), *range(1050, 1080)):
                    assert px[x, y][:3] == (0, 0, 0), f"Header clipped at ({x},{y}) style={style} fallback={use_fallback}"
            for y in range(501, 1920):
                for x in (*range(30), *range(1050, 1080)):
                    assert px[x, y][3] == 0, f"Caption clipped at ({x},{y}) style={style} fallback={use_fallback}"


def test_failed_trim_preserves_original_srt_vtt_and_mp4(tmp_path: Path) -> None:
    mp4, srt = _make_video_and_srt(tmp_path / "media")
    pipe = ClipBotPipeline(tmp_path / "out")
    draft = pipe.run(
        PipelineRunRequest(
            source=str(mp4),
            srt_path=str(srt),
            min_seconds=20,
            max_seconds=28,
            max_clips=1,
            layout="speaker_crop",
        )
    )[0]
    orig_mp4 = Path(draft.mp4_path).read_bytes()
    orig_srt = Path(draft.srt_path).read_bytes()
    orig_vtt = Path(draft.vtt_path).read_bytes()

    with (
        patch("clipbot.captions.subprocess.run", return_value=subprocess.CompletedProcess(["ffmpeg"], 1, stdout="", stderr="boom")),
        pytest.raises(RuntimeError, match="ffmpeg clip render failed"),
    ):
        pipe.trim_draft(draft.id, start_ms=0, end_ms=14_000)

    assert Path(draft.mp4_path).read_bytes() == orig_mp4
    assert Path(draft.srt_path).read_bytes() == orig_srt
    assert Path(draft.vtt_path).read_bytes() == orig_vtt
    assert list(Path(draft.mp4_path).parent.glob("*partial*")) == []


def test_qa_word_speaker_slice_sub1s_trim_approval_and_publish_mode_guardrails(tmp_path: Path) -> None:
    mp4, srt = _make_video_and_srt(tmp_path / "media")
    pipe = ClipBotPipeline(tmp_path / "out")
    draft = pipe.run(
        PipelineRunRequest(
            source=str(mp4),
            srt_path=str(srt),
            min_seconds=20,
            max_seconds=28,
            max_clips=1,
            layout="speaker_crop",
        )
    )[0]

    # Mutate word speaker & check QA fails
    tr = asr.transcribe_from_srt(srt.read_text(encoding="utf-8"))
    bad_words = (WordToken(tr.words[0].text, tr.words[0].start_ms, tr.words[0].end_ms, 99),) + tr.words[1:]
    bad_cand = MomentCandidate(
        start_ms=tr.words[0].start_ms,
        end_ms=tr.words[-1].end_ms,
        title="Bad",
        quote_text=" ".join(w.text for w in tr.words),
        words=bad_words,
        speakers=(0,),
        score=10.0,
        reasons=(),
        virality=ViralityScore(50, 50, 50, 50, 50),
    )
    rep = qa.verify_clip_qa(bad_cand, tr, Path(draft.mp4_path), 20, 28)
    assert rep.passed is False and rep.verbatim_grounded is False

    # Sub-1s trim blocked
    with pytest.raises(ValueError, match="1 second"):
        pipe.trim_draft(draft.id, start_ms=0, end_ms=1100)

    # Failed-QA draft cannot be approved or handed off, but can be rejected
    bad_draft = pipe.store.get_draft(draft.id)
    assert bad_draft is not None
    bad_draft.qa = {**bad_draft.qa, "passed": False}
    pipe.store.save_draft(bad_draft)
    with pytest.raises(ValueError, match="failed QA"):
        pipe.review_draft(draft.id, "approved")
    assert pipe.review_draft(draft.id, "rejected").status == "rejected"

    bad_draft.status = "approved"
    pipe.store.save_draft(bad_draft)
    with pytest.raises(HandoffError, match="failed QA"):
        pipe.handoff_draft(draft.id, target="webhook", webhook_url="http://127.0.0.1:9999/hook")

    # publish_mode guardrail rejects invalid value
    with pytest.raises(HandoffError) as exc_info:
        pipe.handoff_draft(draft.id, target="webhook", webhook_url="http://127.0.0.1:9999/hook", publish_mode="publish_now")
    assert exc_info.value.status_code == 422


def test_handoff_cleared_on_trim_and_review_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mp4, srt = _make_video_and_srt(tmp_path / "media")
    pipe = ClipBotPipeline(tmp_path / "out")
    draft = pipe.run(
        PipelineRunRequest(
            source=str(mp4),
            srt_path=str(srt),
            min_seconds=20,
            max_seconds=28,
            max_clips=1,
            layout="speaker_crop",
        )
    )[0]

    class HookHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            ln = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(ln)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, *args) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), HookHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    monkeypatch.setenv("CLIPBOT_ALLOW_LOCAL_WEBHOOK", "1")
    try:
        hook_url = f"http://127.0.0.1:{srv.server_port}/hook"

        # 1. handoff -> trim_draft clears draft.handoff in return value & SQLite
        pipe.review_draft(draft.id, "approved")
        pipe.handoff_draft(draft.id, target="webhook", webhook_url=hook_url)
        handed = pipe.store.get_draft(draft.id)
        assert handed is not None and handed.status == "handed_off" and handed.handoff is not None

        trimmed = pipe.trim_draft(draft.id, start_ms=0, end_ms=14_500, layout="speaker_crop")
        assert trimmed.status == "draft"
        assert trimmed.handoff is None
        reloaded_after_trim = pipe.store.get_draft(draft.id)
        assert reloaded_after_trim is not None
        assert reloaded_after_trim.status == "draft"
        assert reloaded_after_trim.handoff is None

        # 2. handoff -> review_draft("draft") clears draft.handoff in return value & SQLite
        pipe.review_draft(draft.id, "approved")
        pipe.handoff_draft(draft.id, target="webhook", webhook_url=hook_url)
        assert pipe.store.get_draft(draft.id).handoff is not None  # type: ignore[union-attr]

        rev_draft = pipe.review_draft(draft.id, "draft")
        assert rev_draft.status == "draft"
        assert rev_draft.handoff is None
        reloaded_after_draft = pipe.store.get_draft(draft.id)
        assert reloaded_after_draft is not None
        assert reloaded_after_draft.status == "draft"
        assert reloaded_after_draft.handoff is None

        # 3. handoff -> review_draft("rejected") clears draft.handoff in return value & SQLite
        pipe.review_draft(draft.id, "approved")
        pipe.handoff_draft(draft.id, target="webhook", webhook_url=hook_url)
        assert pipe.store.get_draft(draft.id).handoff is not None  # type: ignore[union-attr]

        rev_rejected = pipe.review_draft(draft.id, "rejected")
        assert rev_rejected.status == "rejected"
        assert rev_rejected.handoff is None
        reloaded_after_rejected = pipe.store.get_draft(draft.id)
        assert reloaded_after_rejected is not None
        assert reloaded_after_rejected.status == "rejected"
        assert reloaded_after_rejected.handoff is None

        # 4. Direct store.update_trimmed_draft_atomic also clears handoff_json & status='draft'
        pipe.review_draft(draft.id, "approved")
        pipe.handoff_draft(draft.id, target="webhook", webhook_url=hook_url)
        stale = pipe.store.get_draft(draft.id)
        assert stale is not None and stale.status == "handed_off" and stale.handoff is not None
        direct_updated = pipe.store.update_trimmed_draft_atomic(stale)
        assert direct_updated.status == "draft"
        assert direct_updated.handoff is None
        assert pipe.store.get_draft(draft.id).handoff is None  # type: ignore[union-attr]
    finally:
        srv.shutdown()
        srv.server_close()
