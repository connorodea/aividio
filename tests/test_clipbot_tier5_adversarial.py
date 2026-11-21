"""Phase 2 Tier 5 adversarial regression tests for all 10 gap_report.md findings."""

from __future__ import annotations

import array
import asyncio
import http.client
import http.server
import json
import math
import os
import random
import shutil
import socket
import subprocess
import threading
import time
import warnings
import wave
import xml.etree.ElementTree as ET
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
from clipbot import asr, captions, handoff, moments, netguard, qa, reframe, scout
from clipbot.models import (
    ClipDraftRecord,
    MomentCandidate,
    PipelineRunRequest,
    TranscriptResult,
    ViralityScore,
    WordToken,
)
from clipbot.pipeline import ClipBotPipeline


@pytest.fixture(autouse=True)
def _isolate_tier5_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    out_dir = tmp_path / "tier5_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLIPBOT_OUTPUT_DIR", str(out_dir))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("VS_OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    monkeypatch.delenv("VS_DEEPGRAM_API_KEY", raising=False)
    monkeypatch.delenv("CLIPBOT_API_TOKEN", raising=False)
    monkeypatch.delenv("CLIPBOT_MEDIA_ROOT", raising=False)
    monkeypatch.delenv("CLIPBOT_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("CLIPBOT_ALLOW_LOCAL_WEBHOOK", raising=False)
    api._reset_runtime_state()
    return out_dir


def _make_sample_mp4(dest: Path, duration_s: int = 24) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    frame = Image.new("RGB", (1280, 720), (20, 24, 36))
    d = ImageDraw.Draw(frame)
    d.ellipse([540, 140, 740, 360], fill=(216, 166, 136))
    still = dest.parent / "still.png"
    frame.save(still)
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
            f"sine=frequency=160:duration={duration_s}:sample_rate=16000",
            "-map",
            "0:v",
            "-map",
            "1:a",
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
            str(dest),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return dest


# ---------- 1. Atom <link rel="self"> before <link rel="alternate"> ----------


def test_t5_atom_link_prefers_alternate_over_self_without_deprecation_warning() -> None:
    atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
      <entry>
        <id>yt:video:real123</id>
        <yt:videoId>real123</yt:videoId>
        <title>Real Episode</title>
        <published>2026-11-20T00:00:00Z</published>
        <link rel="self" href="https://api.example.com/wrong-self-link"/>
        <link rel="alternate" href="https://www.youtube.com/watch?v=real123"/>
      </entry>
    </feed>"""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("error", DeprecationWarning)
        items = scout.parse_feed_xml(atom_xml)
    assert caught == []
    assert len(items) == 1
    assert items[0].url == "https://www.youtube.com/watch?v=real123"


# ---------- 2. Malformed XML & IncompleteRead poll handling ----------


def test_t5_watchlist_poll_handles_malformed_xml_and_incomplete_read_safely(tmp_path: Path) -> None:
    class FlakyFeedHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/bad.xml":
                body = b"<html><body>not xml <unclosed></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", "500")
            self.end_headers()
            self.wfile.write(b"<rss><channel>")
            self.wfile.flush()

        def log_message(self, *args) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), FlakyFeedHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        orig_pin = netguard.validate_and_pin_url
        orig_req = netguard.request_bytes

        def _allow_loopback_pin(url: str, *, allow_http: bool = False, allow_loopback: bool = False):
            return orig_pin(url, allow_http=True, allow_loopback=url.startswith("http://127.0.0.1:"))

        def _allow_loopback_req(url: str, **kw):
            if url.startswith("http://127.0.0.1:"):
                kw["allow_loopback"] = True
                kw["max_retries"] = 0
            return orig_req(url, **kw)

        client = TestClient(api.app)
        wl_bad = client.post(
            "/v1/clipbot/watchlists",
            json={"name": "BadXML", "source_type": "podcast_rss", "feed_url": f"http://127.0.0.1:{srv.server_port}/bad.xml"},
        ).json()
        wl_drop = client.post(
            "/v1/clipbot/watchlists",
            json={"name": "DropStream", "source_type": "podcast_rss", "feed_url": f"http://127.0.0.1:{srv.server_port}/drop.xml"},
        ).json()

        with (
            patch("clipbot.scout.validate_and_pin_url", side_effect=_allow_loopback_pin),
            patch("clipbot.scout.request_bytes", side_effect=_allow_loopback_req),
        ):
            r_bad = client.post(f"/v1/clipbot/watchlists/{wl_bad['id']}/poll")
            assert r_bad.status_code == 422, r_bad.text
            assert "malformed" in r_bad.json()["detail"].lower()

            r_drop = client.post(f"/v1/clipbot/watchlists/{wl_drop['id']}/poll")
            assert r_drop.status_code == 502, r_drop.text

            # CLI must exit 1 cleanly without unhandled exception
            out_dir = Path(api._output_dir())
            assert clipbot_cli.main(["--output-dir", str(out_dir), "watchlists", "poll", "--id", wl_bad["id"]]) == 1
            assert clipbot_cli.main(["--output-dir", str(out_dir), "watchlists", "poll", "--id", wl_drop["id"]]) == 1

        # Defense-in-depth: direct ET.ParseError / HTTPException raised by scout_fn also map to 422 / 502
        with patch.object(ClipBotPipeline, "poll_watchlist", side_effect=ET.ParseError("raw parse error")):
            assert client.post(f"/v1/clipbot/watchlists/{wl_bad['id']}/poll").status_code == 422
        with patch.object(ClipBotPipeline, "poll_watchlist", side_effect=http.client.IncompleteRead(b"part", 10)):
            assert client.post(f"/v1/clipbot/watchlists/{wl_drop['id']}/poll").status_code == 502

        # Locks must be released and last_error recorded after failures
        pipe = api.get_pipeline()
        for wl_id in (wl_bad["id"], wl_drop["id"]):
            rec = pipe.store.get_watchlist(wl_id)
            assert rec is not None and rec.last_error
            with pipe.store._connect() as conn:
                row = conn.execute(
                    "SELECT poll_locked_until, poll_lock_owner FROM watchlists WHERE id = ?",
                    (wl_id,),
                ).fetchone()
            assert row is not None
            assert row["poll_locked_until"] is None
            assert row["poll_lock_owner"] is None
    finally:
        srv.shutdown()
        srv.server_close()


# ---------- 3 & 4. netguard :0 port, empty userinfo, and IDN punycode ----------


def test_t5_netguard_rejects_port_zero_empty_userinfo_and_normalizes_idn_punycode() -> None:
    for bad in (
        "https://example.com:0/feed.xml",
        "http://example.com:0/feed.xml",
        "https://@example.com/feed.xml",
        "https://:@example.com/feed.xml",
    ):
        with pytest.raises(netguard.SSRFError):
            netguard.validate_and_pin_url(bad, allow_http=True, allow_loopback=False)

    client = TestClient(api.app)
    for bad_clip in ("https://example.com:0/v.mp4", "https://@example.com/v.mp4", "https://:@example.com/v.mp4"):
        r = client.post(
            "/clips",
            json={"url": bad_clip, "start": "0:01", "end": "0:05", "hashtags": "#a", "quote": "q"},
        )
        assert r.status_code == 422, (bad_clip, r.status_code, r.text)

    with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        pinned_jp = netguard.validate_and_pin_url("https://例え.jp/feed.xml")
        assert pinned_jp.host == "xn--r8jz45g.jp"
        assert pinned_jp.host_header == "xn--r8jz45g.jp"

        pinned_de = netguard.validate_and_pin_url("https://münchen.de:8443/feed.xml")
        assert pinned_de.host == "xn--mnchen-3ya.de"
        assert pinned_de.host_header == "xn--mnchen-3ya.de:8443"

    seen_hosts: list[str | None] = []

    class HostCaptureHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_hosts.append(self.headers.get("Host"))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), HostCaptureHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        with (
            patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", srv.server_port))]),
            patch("clipbot.netguard._is_forbidden_ip", return_value=False),
        ):
            r1 = netguard.request_bytes(f"http://例え.jp:{srv.server_port}/x", allow_http=True, allow_loopback=True)
            r2 = netguard.request_bytes(f"http://münchen.de:{srv.server_port}/x", allow_http=True, allow_loopback=True)
        assert r1.status == 200 and r1.body == b"ok"
        assert r2.status == 200 and r2.body == b"ok"
        assert seen_hosts == [f"xn--r8jz45g.jp:{srv.server_port}", f"xn--mnchen-3ya.de:{srv.server_port}"]
    finally:
        srv.shutdown()
        srv.server_close()


# ---------- 5. Acoustic diarizer unvoiced midpoint stress test ----------


def test_t5_acoustic_diarizer_separates_speakers_despite_unvoiced_midpoint(tmp_path: Path) -> None:
    sr = 16_000
    rng = random.Random(42)
    samples = array.array("h")

    def _append_tone(freq: float, dur_s: float) -> None:
        n = int(sr * dur_s)
        for i in range(n):
            samples.append(int(12000 * math.sin(2.0 * math.pi * freq * (i / sr))))

    def _append_noise(dur_s: float, amp: int = 250) -> None:
        n = int(sr * dur_s)
        for _ in range(n):
            samples.append(rng.randint(-amp, amp))  # rms ~ 144 (> 120, uncorrelated)

    def _append_silence(dur_s: float) -> None:
        samples.extend([0] * int(sr * dur_s))

    # Turn 0 (0..3.0s): 115 Hz [0..1.2s], unvoiced noise midpoint [1.2..1.8s], 115 Hz [1.8..3.0s]
    _append_tone(115.0, 1.2)
    _append_noise(0.6, amp=250)
    _append_tone(115.0, 1.2)
    # Pause [3.0..3.6s]
    _append_silence(0.6)
    # Turn 1 (3.6..6.6s): 270 Hz [3.6..4.8s], unvoiced noise midpoint [4.8..5.4s], 270 Hz [5.4..6.6s]
    _append_tone(270.0, 1.2)
    _append_noise(0.6, amp=250)
    _append_tone(270.0, 1.2)

    wav_path = tmp_path / "unvoiced_mid.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(samples.tobytes())

    words = [
        WordToken("First", 50, 900, 0),
        WordToken("speaker", 950, 1900, 0),
        WordToken("here.", 1950, 2900, 0),
        WordToken("Second", 3650, 4500, 0),
        WordToken("speaker", 4550, 5500, 0),
        WordToken("now.", 5550, 6500, 0),
    ]
    labels = asr.diarize_wav_16k(wav_path, words)
    assert labels == [0, 0, 0, 1, 1, 1]


# ---------- 6. qa.py clean_start enforcement ----------


def test_t5_qa_enforces_clean_start_sentence_boundary(tmp_path: Path) -> None:
    src_mp4 = _make_sample_mp4(tmp_path / "qa_src.mp4", duration_s=25)
    words = (
        WordToken("Because", 0, 900, 0),
        WordToken("they", 950, 1900, 0),
        WordToken("shipped", 3300, 8000, 0),
        WordToken("ugly", 8050, 14_000, 0),
        WordToken("prototypes", 14_050, 19_000, 0),
        WordToken("today.", 19_050, 24_000, 0),
    )
    tr = TranscriptResult(words=words, language="en", provider="srt", speaker_count=1)
    clip_words = words[2:]
    out_mp4 = tmp_path / "mid_start.mp4"
    captions.render_clip_mp4(
        src_mp4,
        3300,
        24_000,
        1280,
        720,
        clip_words,
        reframe.FramingPlan("quote_card"),
        "pop",
        out_mp4,
        tmp_path / "work_mid",
        ("#Clips", "shipped ugly prototypes today.", None),
    )
    mid_cand = MomentCandidate(
        start_ms=3300,
        end_ms=24_000,
        title="Mid",
        quote_text="shipped ugly prototypes today.",
        words=clip_words,
        speakers=(0,),
        score=50.0,
        reasons=(),
        virality=ViralityScore(50, 50, 50, 50, 50),
    )
    rep_mid = qa.verify_clip_qa(mid_cand, tr, out_mp4, 20, 30, is_draft=True)
    assert rep_mid.sentence_bounds_ok is False
    assert rep_mid.passed is False

    # Also verify first_idx == 0 starting lowercase is rejected
    tr_lower = TranscriptResult(words=clip_words, language="en", provider="srt", speaker_count=1)
    rep_lower = qa.verify_clip_qa(mid_cand, tr_lower, out_mp4, 20, 30, is_draft=True)
    assert rep_lower.sentence_bounds_ok is False
    assert rep_lower.passed is False

    # And after terminal punctuation, clean_start passes
    good_tr = TranscriptResult(
        words=(WordToken("Done.", 0, 1900, 0), *clip_words),
        language="en",
        provider="srt",
        speaker_count=1,
    )
    rep_good = qa.verify_clip_qa(mid_cand, good_tr, out_mp4, 20, 30, is_draft=True)
    assert rep_good.sentence_bounds_ok is True
    assert rep_good.passed is True


# ---------- 7. clipmaker.py generic HTTP MP4 with real yt-dlp ----------


def test_t5_clipmaker_download_clip_generic_http_mp4_with_real_yt_dlp(tmp_path: Path) -> None:
    mp4 = _make_sample_mp4(tmp_path / "sample.mp4", duration_s=5)
    payload = mp4.read_bytes()

    class Mp4Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Mp4Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        orig_pin = netguard.validate_and_pin_url
        out_clip = tmp_path / "trimmed_dl.mp4"
        with patch(
            "clipmaker.validate_and_pin_url",
            side_effect=lambda u, **_k: orig_pin(u, allow_http=True, allow_loopback=True),
        ):
            clipmaker.download_clip(f"http://127.0.0.1:{srv.server_port}/sample.mp4", "0:00", "0:03", out_clip)
        assert out_clip.is_file() and out_clip.stat().st_size > 0
        info = asr.probe_media(out_clip)
        assert info["has_video"] is True
        assert info["has_audio"] is True
    finally:
        srv.shutdown()
        srv.server_close()


# ---------- 8. WatchlistIn.feed_url stripping + dynamic CORS OPTIONS preflight ----------


def test_t5_watchlist_feed_url_stripped_and_dynamic_cors_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(api.app)

    r_pre_disallowed = client.options(
        "/v1/clipbot/watchlists",
        headers={"Origin": "https://studio.example", "Access-Control-Request-Method": "POST"},
    )
    assert r_pre_disallowed.status_code == 400
    assert "access-control-allow-origin" not in r_pre_disallowed.headers

    monkeypatch.setenv("CLIPBOT_ALLOWED_ORIGINS", "https://studio.example")
    r_pre_allowed = client.options(
        "/v1/clipbot/watchlists",
        headers={"Origin": "https://studio.example", "Access-Control-Request-Method": "POST"},
    )
    assert r_pre_allowed.status_code == 200
    assert r_pre_allowed.headers.get("access-control-allow-origin") == "https://studio.example"

    r_wl = client.post(
        "/v1/clipbot/watchlists",
        headers={"Origin": "https://studio.example"},
        json={
            "name": "  TrimMe  ",
            "source_type": "podcast_rss",
            "feed_url": "  https://example.com/feed.xml  ",
        },
    )
    assert r_wl.status_code == 200, r_wl.text
    wl = r_wl.json()
    assert wl["name"] == "TrimMe"
    assert wl["feed_url"] == "https://example.com/feed.xml"
    stored = api.get_pipeline().store.get_watchlist(wl["id"])
    assert stored is not None and stored.feed_url == "https://example.com/feed.xml"


# ---------- 9. Surface parity: ACP language/hashtags, MCP language/hashtags, CLI watchlists delete ----------


def test_t5_surface_parity_acp_mcp_and_cli_watchlists_delete(tmp_path: Path) -> None:
    mp4 = _make_sample_mp4(tmp_path / "parity.mp4", duration_s=24)
    srt = tmp_path / "parity.srt"
    srt.write_text(
        """1
00:00:00,400 --> 00:00:11,000
Why do builders ship early prototypes?

2
00:00:11,400 --> 00:00:23,000
Because customer feedback beats internal guesses every single time!
""",
        encoding="utf-8",
    )

    # ACP parse_prompt + render_clip preserve language and hashtags
    fields = acp_agent.parse_prompt(
        [
            acp.text_block(
                "mode: clipbot\n"
                f"source: {mp4}\n"
                f"srt_path: {srt}\n"
                "language: es\n"
                "hashtags: #CustomAcp\n"
                "min_seconds: 20\n"
                "max_seconds: 25\n"
                "max_clips: 1\n"
            )
        ]
    )
    assert fields["language"] == "es"
    assert fields["hashtags"] == "#CustomAcp"
    summary = acp_agent.render_clip(fields)
    assert "Created 1 draft clip(s)" in summary
    acp_drafts = ClipBotPipeline(api._output_dir()).store.list_drafts()
    assert len(acp_drafts) == 1
    assert "#CustomAcp" in acp_drafts[0].hashtags
    tr_json = json.loads((Path(acp_drafts[0].mp4_path).parent / "transcript.json").read_text(encoding="utf-8"))
    assert tr_json["language"] == "es"

    # MCP clipbot_run accepts language & hashtags
    mcp_res = mcp_server.clipbot_run(
        source=str(mp4),
        srt_path=str(srt),
        min_seconds=20,
        max_seconds=25,
        max_clips=1,
        language="fr",
        hashtags="#CustomMcp",
    )
    assert mcp_res["count"] == 1
    mcp_draft = mcp_res["drafts"][0]
    assert "#CustomMcp" in mcp_draft["hashtags"]
    mcp_tr = json.loads((Path(mcp_draft["mp4_path"]).parent / "transcript.json").read_text(encoding="utf-8"))
    assert mcp_tr["language"] == "fr"

    # CLI watchlists add + delete (both --id and positional) + missing returns 1
    cli_out = tmp_path / "cli_wl"
    assert (
        clipbot_cli.main(
            [
                "--output-dir",
                str(cli_out),
                "watchlists",
                "add",
                "--name",
                "CLI One",
                "--url",
                "https://example.com/1.xml",
            ]
        )
        == 0
    )
    assert (
        clipbot_cli.main(
            [
                "--output-dir",
                str(cli_out),
                "watchlists",
                "add",
                "--name",
                "CLI Two",
                "--url",
                "https://example.com/2.xml",
            ]
        )
        == 0
    )
    store = ClipBotPipeline(cli_out).store
    wls = store.list_watchlists()
    assert len(wls) == 2
    assert clipbot_cli.main(["--output-dir", str(cli_out), "watchlists", "delete", "--id", wls[0].id]) == 0
    assert clipbot_cli.main(["--output-dir", str(cli_out), "watchlists", "delete", wls[1].id]) == 0
    assert store.list_watchlists() == []
    assert clipbot_cli.main(["--output-dir", str(cli_out), "watchlists", "delete", "--id", "nonexistent"]) == 1


# ---------- 10. Iteration 2 Tier-5 adversarial tests ----------


def test_t5_r2_cli_watchlists_poll_closed_port_and_playlist_timeout(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Bind and immediately close an ephemeral TCP socket to guarantee ConnectionRefusedError
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    closed_port = sock.getsockname()[1]
    sock.close()

    client = TestClient(api.app)
    wl_closed = client.post(
        "/v1/clipbot/watchlists",
        json={
            "name": "ClosedPort",
            "source_type": "podcast_rss",
            "feed_url": f"http://127.0.0.1:{closed_port}/feed.xml",
        },
    ).json()

    orig_pin = netguard.validate_and_pin_url
    orig_req = netguard.request_bytes

    def _allow_loopback_pin(url: str, *, allow_http: bool = False, allow_loopback: bool = False):
        return orig_pin(url, allow_http=True, allow_loopback=url.startswith("http://127.0.0.1:"))

    def _allow_loopback_req(url: str, **kw):
        if url.startswith("http://127.0.0.1:"):
            kw["allow_loopback"] = True
            kw["max_retries"] = 0
        return orig_req(url, **kw)

    out_dir = Path(api._output_dir())
    with (
        patch("clipbot.scout.validate_and_pin_url", side_effect=_allow_loopback_pin),
        patch("clipbot.scout.request_bytes", side_effect=_allow_loopback_req),
    ):
        rc_cli = clipbot_cli.main(["--output-dir", str(out_dir), "watchlists", "poll", "--id", wl_closed["id"]])
        assert rc_cli == 1
        err_cli = capsys.readouterr().err
        assert "error:" in err_cli
        assert "Traceback" not in err_cli

        r_closed = client.post(f"/v1/clipbot/watchlists/{wl_closed['id']}/poll")
        assert r_closed.status_code == 502, r_closed.text

    wl_pl = client.post(
        "/v1/clipbot/watchlists",
        json={
            "name": "PlaylistTimeout",
            "source_type": "playlist",
            "feed_url": "https://www.youtube.com/playlist?list=PLtier5timeout",
        },
    ).json()

    dummy_pin = netguard.PinnedTarget(
        url="https://www.youtube.com/playlist?list=PLtier5timeout",
        scheme="https",
        host="www.youtube.com",
        port=443,
        host_header="www.youtube.com",
        path_and_query="/playlist?list=PLtier5timeout",
        family=socket.AF_INET,
        sockaddr=("93.184.216.34", 443),
        is_loopback=False,
    )
    with (
        patch("clipbot.scout.validate_and_pin_url", return_value=dummy_pin),
        patch("clipbot.scout.subprocess.run", side_effect=subprocess.TimeoutExpired(["yt-dlp"], 60)),
    ):
        with pytest.raises(RuntimeError, match="playlist scout timed out"):
            scout.scout_feed("https://www.youtube.com/playlist?list=PLtier5timeout", source_type="playlist")

        r_pl = client.post(f"/v1/clipbot/watchlists/{wl_pl['id']}/poll")
        assert r_pl.status_code == 502, r_pl.text

        rc_pl = clipbot_cli.main(["--output-dir", str(out_dir), "watchlists", "poll", "--id", wl_pl["id"]])
        assert rc_pl == 1
        err_pl = capsys.readouterr().err
        assert "error:" in err_pl
        assert "Traceback" not in err_pl

    # Missing yt-dlp binary (OSError) also raises RuntimeError cleanly
    with (
        patch("clipbot.scout.validate_and_pin_url", return_value=dummy_pin),
        patch("clipbot.scout.subprocess.run", side_effect=FileNotFoundError("yt-dlp")),
        pytest.raises(RuntimeError, match="playlist scout failed"),
    ):
        scout.scout_feed("https://www.youtube.com/playlist?list=PLtier5timeout", source_type="playlist")

    # Defense-in-depth: direct TimeoutExpired from poll_watchlist -> 502 and CLI exit 1
    with patch.object(ClipBotPipeline, "poll_watchlist", side_effect=subprocess.TimeoutExpired(["yt-dlp"], 60)):
        assert client.post(f"/v1/clipbot/watchlists/{wl_pl['id']}/poll").status_code == 502
        assert clipbot_cli.main(["--output-dir", str(out_dir), "watchlists", "poll", "--id", wl_pl["id"]]) == 1
        _ = capsys.readouterr()

    # Poll locks must be released and last_error recorded for both watchlists
    pipe = api.get_pipeline()
    for wl_id in (wl_closed["id"], wl_pl["id"]):
        rec = pipe.store.get_watchlist(wl_id)
        assert rec is not None and rec.last_error
        with pipe.store._connect() as conn:
            row = conn.execute(
                "SELECT poll_locked_until, poll_lock_owner FROM watchlists WHERE id = ?",
                (wl_id,),
            ).fetchone()
        assert row is not None
        assert row["poll_locked_until"] is None
        assert row["poll_lock_owner"] is None


def test_t5_r2_netguard_non_ascii_path_query_and_no_double_encoding() -> None:
    seen_paths: list[str] = []

    class PathCaptureHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_paths.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), PathCaptureHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        r1 = netguard.request_bytes(
            f"http://127.0.0.1:{srv.server_port}/café?q=日本語",
            allow_http=True,
            allow_loopback=True,
        )
        assert r1.status == 200 and r1.body == b"ok"
        assert seen_paths[-1] == "/caf%C3%A9?q=%E6%97%A5%E6%9C%AC%E8%AA%9E"

        r2 = netguard.request_bytes(
            f"http://127.0.0.1:{srv.server_port}/hello%20world/café?q=a%20b&lang=日本語",
            allow_http=True,
            allow_loopback=True,
        )
        assert r2.status == 200 and r2.body == b"ok"
        assert seen_paths[-1] == "/hello%20world/caf%C3%A9?q=a%20b&lang=%E6%97%A5%E6%9C%AC%E8%AA%9E"

        ascii_url = f"http://127.0.0.1:{srv.server_port}/v1/feed.xml?a=1%202&b=x"
        pinned = netguard.validate_and_pin_url(ascii_url, allow_http=True, allow_loopback=True)
        assert pinned.url == ascii_url
        assert pinned.path_and_query == "/v1/feed.xml?a=1%202&b=x"
    finally:
        srv.shutdown()
        srv.server_close()


def test_t5_r2_dynamic_cors_case_insensitive_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLIPBOT_ALLOWED_ORIGINS", "HTTPS://Studio.Example")
    client = TestClient(api.app)

    for origin in ("https://studio.example", "HTTPS://Studio.Example"):
        r_opt = client.options(
            "/v1/clipbot/watchlists",
            headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
        )
        assert r_opt.status_code == 200, (origin, r_opt.status_code, r_opt.text)
        assert r_opt.headers.get("access-control-allow-origin") == origin

        r_post = client.post(
            "/v1/clipbot/watchlists",
            headers={"Origin": origin},
            json={"name": f"WL-{origin}", "source_type": "podcast_rss", "feed_url": "https://example.com/feed.xml"},
        )
        assert r_post.status_code == 200, (origin, r_post.status_code, r_post.text)
        assert r_post.headers.get("access-control-allow-origin") == origin

    for bad_origin in ("https://evil.example", "https://studio.example.evil.com"):
        r_opt_bad = client.options(
            "/v1/clipbot/watchlists",
            headers={"Origin": bad_origin, "Access-Control-Request-Method": "POST"},
        )
        assert r_opt_bad.status_code == 400
        assert "access-control-allow-origin" not in r_opt_bad.headers

        r_post_bad = client.post(
            "/v1/clipbot/watchlists",
            headers={"Origin": bad_origin},
            json={"name": "Bad", "source_type": "podcast_rss", "feed_url": "https://example.com/feed.xml"},
        )
        assert r_post_bad.status_code == 403


def test_t5_r2_moments_and_qa_clean_start_parity_leading_quote(tmp_path: Path) -> None:
    src_mp4 = _make_sample_mp4(tmp_path / "quote_parity.mp4", duration_s=24)

    lower_words = (
        WordToken('"hello', 0, 5000, 0),
        WordToken("builder", 5100, 11_000, 0),
        WordToken("world", 11_100, 17_000, 0),
        WordToken('today."', 17_100, 23_000, 0),
    )
    tr_lower = TranscriptResult(words=lower_words, language="en", provider="srt", speaker_count=1)
    cands_lower = moments.find_highlight_moments(tr_lower, min_seconds=20, max_seconds=30, max_clips=3)
    assert len(cands_lower) == 1
    assert "bounds:sentence-aligned" not in cands_lower[0].reasons

    out_mp4 = tmp_path / "quote_parity_out.mp4"
    captions.render_clip_mp4(
        src_mp4,
        0,
        23_000,
        1280,
        720,
        lower_words,
        reframe.FramingPlan("quote_card"),
        "pop",
        out_mp4,
        tmp_path / "work_lower",
        ("#Clips", cands_lower[0].quote_text, None),
    )
    rep_lower = qa.verify_clip_qa(cands_lower[0], tr_lower, out_mp4, 20, 30, is_draft=True)
    assert rep_lower.sentence_bounds_ok is False
    assert rep_lower.passed is False

    upper_words = (
        WordToken('"Hello', 0, 5000, 0),
        WordToken("builder", 5100, 11_000, 0),
        WordToken("world", 11_100, 17_000, 0),
        WordToken('today."', 17_100, 23_000, 0),
    )
    tr_upper = TranscriptResult(words=upper_words, language="en", provider="srt", speaker_count=1)
    cands_upper = moments.find_highlight_moments(tr_upper, min_seconds=20, max_seconds=30, max_clips=3)
    assert len(cands_upper) == 1
    assert "bounds:sentence-aligned" in cands_upper[0].reasons

    out_mp4_upper = tmp_path / "quote_parity_upper_out.mp4"
    captions.render_clip_mp4(
        src_mp4,
        0,
        23_000,
        1280,
        720,
        upper_words,
        reframe.FramingPlan("quote_card"),
        "pop",
        out_mp4_upper,
        tmp_path / "work_upper",
        ("#Clips", cands_upper[0].quote_text, None),
    )
    rep_upper = qa.verify_clip_qa(cands_upper[0], tr_upper, out_mp4_upper, 20, 30, is_draft=True)
    assert rep_upper.sentence_bounds_ok is True
    assert rep_upper.passed is True


# ---------- 11. Iteration 3 Tier-5 adversarial tests ----------


def test_t5_r3_clipmaker_build_video_no_audio_and_av_mp4_completes_promptly(tmp_path: Path) -> None:
    noaudio_mp4 = tmp_path / "noaudio.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=1280x720:r=30:d=5",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(noaudio_mp4),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    out_noaudio = tmp_path / "out_noaudio.mp4"
    t0 = time.monotonic()
    clipmaker.build_video(noaudio_mp4, "#Test", "No audio video still builds.", "audio", out_noaudio)
    elapsed = time.monotonic() - t0
    assert elapsed < 30.0
    assert out_noaudio.is_file() and out_noaudio.stat().st_size > 0
    info_noaudio = asr.probe_media(out_noaudio)
    assert info_noaudio["has_video"] is True
    assert info_noaudio["has_audio"] is False
    assert (info_noaudio["width"], info_noaudio["height"]) == (1080, 1920)
    assert 4000 <= int(info_noaudio["duration_ms"]) <= 6500

    av_mp4 = _make_sample_mp4(tmp_path / "av.mp4", duration_s=5)
    out_av = tmp_path / "out_av.mp4"
    clipmaker.build_video(av_mp4, "#Test", "Audio video still builds.", "Audio", out_av)
    assert out_av.is_file() and out_av.stat().st_size > 0
    info_av = asr.probe_media(out_av)
    assert info_av["has_video"] is True
    assert info_av["has_audio"] is True
    assert (info_av["width"], info_av["height"]) == (1080, 1920)


def test_t5_r3_scout_playlist_null_entries_and_invalid_json_shapes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dummy_pin = netguard.PinnedTarget(
        url="https://www.youtube.com/playlist?list=PLtier5null",
        scheme="https",
        host="www.youtube.com",
        port=443,
        host_header="www.youtube.com",
        path_and_query="/playlist?list=PLtier5null",
        family=socket.AF_INET,
        sockaddr=("93.184.216.34", 443),
        is_loopback=False,
    )

    payload_with_nulls = json.dumps(
        {
            "entries": [
                None,
                {"id": "", "url": ""},
                "not-a-dict",
                {"id": "vid1", "title": "Ok One"},
                None,
                {"id": "vid2", "title": "Ok Two"},
                {"id": "vid3", "title": "Ok Three"},
            ]
        }
    )
    with (
        patch("clipbot.scout.validate_and_pin_url", return_value=dummy_pin),
        patch(
            "clipbot.scout.subprocess.run",
            return_value=subprocess.CompletedProcess(["yt-dlp"], 0, stdout=payload_with_nulls, stderr=""),
        ),
    ):
        items = scout.scout_feed(
            "https://www.youtube.com/playlist?list=PLtier5null",
            source_type="playlist",
            limit=2,
        )
    assert [i.item_id for i in items] == ["vid1", "vid2"]
    assert [i.title for i in items] == ["Ok One", "Ok Two"]

    client = TestClient(api.app, raise_server_exceptions=False)
    wl_null_entries = client.post(
        "/v1/clipbot/watchlists",
        json={
            "name": "PlaylistNullEntries",
            "source_type": "playlist",
            "feed_url": "https://www.youtube.com/playlist?list=PLtier5null",
        },
    ).json()

    mp4 = _make_sample_mp4(tmp_path / "pl_vid.mp4", duration_s=24)
    srt = tmp_path / "pl_vid.srt"
    srt.write_text(
        """1
00:00:00,400 --> 00:00:11,000
Why do builders test null playlist entries?

2
00:00:11,400 --> 00:00:23,000
Because real playlists contain unavailable items every single week!
""",
        encoding="utf-8",
    )
    fake_tr = asr.transcribe_from_srt(srt.read_text(encoding="utf-8"))

    one_null_payload = json.dumps({"entries": [None, {"id": "vid1", "title": "Ok", "url": str(mp4)}]})
    with (
        patch("clipbot.scout.validate_and_pin_url", return_value=dummy_pin),
        patch(
            "clipbot.scout.subprocess.run",
            return_value=subprocess.CompletedProcess(["yt-dlp"], 0, stdout=one_null_payload, stderr=""),
        ),
        patch("clipbot.pipeline.ClipBotPipeline.run", return_value=[]),
    ):
        r_ok = client.post(f"/v1/clipbot/watchlists/{wl_null_entries['id']}/poll")
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json() == {"created": 0, "draft_ids": []}

    # CLI poll with None entry succeeds cleanly when watchlist has fresh item
    wl_cli = client.post(
        "/v1/clipbot/watchlists",
        json={
            "name": "PlaylistCliNull",
            "source_type": "playlist",
            "feed_url": "https://www.youtube.com/playlist?list=PLtier5null",
        },
    ).json()
    out_dir = Path(api._output_dir())
    with (
        patch("clipbot.scout.validate_and_pin_url", return_value=dummy_pin),
        patch(
            "clipbot.scout.subprocess.run",
            return_value=subprocess.CompletedProcess(["yt-dlp"], 0, stdout=one_null_payload, stderr=""),
        ),
        patch("clipbot.pipeline.ClipBotPipeline.run", return_value=[]),
    ):
        assert clipbot_cli.main(["--output-dir", str(out_dir), "watchlists", "poll", "--id", wl_cli["id"]]) == 0
        _ = capsys.readouterr()

    # Non-dict JSON ("null", "[]") raises cleanly -> HTTP 502/422 (never 500) and CLI exit 1 (no traceback)
    for bad_stdout in ("null", "[]"):
        with (
            patch("clipbot.scout.validate_and_pin_url", return_value=dummy_pin),
            patch(
                "clipbot.scout.subprocess.run",
                return_value=subprocess.CompletedProcess(["yt-dlp"], 0, stdout=bad_stdout, stderr=""),
            ),
        ):
            with pytest.raises(RuntimeError, match="invalid metadata"):
                scout.scout_feed("https://www.youtube.com/playlist?list=PLtier5null", source_type="playlist")

            r_bad = client.post(f"/v1/clipbot/watchlists/{wl_null_entries['id']}/poll")
            assert r_bad.status_code in (422, 502), (bad_stdout, r_bad.status_code, r_bad.text)

            rc_bad = clipbot_cli.main(["--output-dir", str(out_dir), "watchlists", "poll", "--id", wl_cli["id"]])
            assert rc_bad == 1
            err_txt = capsys.readouterr().err
            assert "error:" in err_txt
            assert "Traceback" not in err_txt
    assert fake_tr.words  # keep local fixture sanity


def test_t5_r3_concurrent_delete_watchlist_during_poll_no_integrity_error(tmp_path: Path) -> None:
    mp4 = _make_sample_mp4(tmp_path / "race.mp4", duration_s=24)
    srt = tmp_path / "race.srt"
    srt.write_text(
        """1
00:00:00,400 --> 00:00:11,000
Why do concurrent deletes race with background polling?

2
00:00:11,400 --> 00:00:23,000
Because foreign keys fail if the watchlist vanishes mid-flight!
""",
        encoding="utf-8",
    )
    fake_tr = asr.transcribe_from_srt(srt.read_text(encoding="utf-8"))
    client = TestClient(api.app, raise_server_exceptions=False)

    # Case 1: Delete arrives while scout_feed is in-flight -> poll exits cleanly with 200 and zero drafts
    wl1 = client.post(
        "/v1/clipbot/watchlists",
        json={"name": "RaceScout", "source_type": "podcast_rss", "feed_url": "https://example.com/r1.xml"},
    ).json()
    in_scout = threading.Event()
    proceed_scout = threading.Event()

    def slow_scout(_url: str, _stype: str, limit: int = 3):
        in_scout.set()
        proceed_scout.wait(timeout=10.0)
        return [scout.ScoutItem("ep-race-1", "Ep Race 1", str(mp4))]

    poll_result: dict[str, object] = {}

    def _poll_worker(wl_id: str) -> None:
        resp = client.post(f"/v1/clipbot/watchlists/{wl_id}/poll")
        poll_result["status"] = resp.status_code
        poll_result["body"] = resp.text

    orig_poll = ClipBotPipeline.poll_watchlist
    with patch.object(
        ClipBotPipeline,
        "poll_watchlist",
        lambda self_pipe, wl_id, scout_fn=slow_scout: orig_poll(self_pipe, wl_id, scout_fn=scout_fn),
    ):
        t = threading.Thread(target=_poll_worker, args=(wl1["id"],))
        t.start()
        assert in_scout.wait(timeout=5.0)
        r_del1 = client.delete(f"/v1/clipbot/watchlists/{wl1['id']}")
        assert r_del1.status_code == 200
        proceed_scout.set()
        t.join(timeout=15.0)
    assert poll_result["status"] == 200, poll_result
    assert api.get_pipeline().store.get_watchlist(wl1["id"]) is None

    # Case 2: Delete arrives while pipeline.run is already rendering/saving -> save_draft sets watchlist_id=None,
    # mark_watchlist_item_seen does not raise IntegrityError, and remaining items are skipped.
    wl2 = client.post(
        "/v1/clipbot/watchlists",
        json={"name": "RaceRun", "source_type": "podcast_rss", "feed_url": "https://example.com/r2.xml"},
    ).json()
    in_run = threading.Event()
    proceed_run = threading.Event()
    orig_run = ClipBotPipeline.run

    def slow_run(self_pipe: ClipBotPipeline, req: PipelineRunRequest, *, allowed_roots=None):
        in_run.set()
        proceed_run.wait(timeout=10.0)
        return orig_run(self_pipe, req, allowed_roots=allowed_roots)

    run_calls = 0

    def counting_run(self_pipe: ClipBotPipeline, req: PipelineRunRequest, *, allowed_roots=None):
        nonlocal run_calls
        run_calls += 1
        return slow_run(self_pipe, req, allowed_roots=allowed_roots)

    poll_result2: dict[str, object] = {}

    def _poll_worker2(wl_id: str) -> None:
        resp = client.post(f"/v1/clipbot/watchlists/{wl_id}/poll")
        poll_result2["status"] = resp.status_code
        poll_result2["body"] = resp.text

    two_items = [
        scout.ScoutItem("ep-race-2a", "Ep 2a", str(mp4)),
        scout.ScoutItem("ep-race-2b", "Ep 2b", str(mp4)),
    ]
    with (
        patch.object(
            ClipBotPipeline,
            "poll_watchlist",
            lambda self_pipe, wl_id, scout_fn=lambda _u, _t, limit=3: two_items: orig_poll(
                self_pipe, wl_id, scout_fn=scout_fn
            ),
        ),
        patch.object(ClipBotPipeline, "run", autospec=True, side_effect=counting_run),
        patch.object(
            api,
            "get_pipeline",
            return_value=ClipBotPipeline(api._output_dir(), transcriber_fn=lambda *_a, **_k: fake_tr),
        ),
    ):
        t2 = threading.Thread(target=_poll_worker2, args=(wl2["id"],))
        t2.start()
        assert in_run.wait(timeout=5.0)
        r_del2 = client.delete(f"/v1/clipbot/watchlists/{wl2['id']}")
        assert r_del2.status_code == 200
        proceed_run.set()
        t2.join(timeout=30.0)

    assert poll_result2["status"] == 200, poll_result2
    assert run_calls == 1
    drafts_after = api.get_pipeline().store.list_drafts()
    assert len(drafts_after) >= 1
    assert all(d.watchlist_id is None for d in drafts_after)


def test_t5_r3_cors_allowlisted_cross_site_and_wildcard_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(api.app)

    # 1. Wildcard "*" must NOT advertise Access-Control-Allow-Origin: * and must reject cross-origin POST (403)
    monkeypatch.setenv("CLIPBOT_ALLOWED_ORIGINS", "*")
    r_opt_star = client.options(
        "/v1/clipbot/watchlists",
        headers={"Origin": "https://studio.example", "Access-Control-Request-Method": "POST"},
    )
    assert r_opt_star.status_code == 400
    assert "access-control-allow-origin" not in r_opt_star.headers

    r_post_star = client.post(
        "/v1/clipbot/watchlists",
        headers={"Origin": "https://studio.example"},
        json={"name": "StarBlocked", "source_type": "podcast_rss", "feed_url": "https://example.com/f.xml"},
    )
    assert r_post_star.status_code == 403

    # 2. Explicit allowlist succeeds on OPTIONS + POST even with browser Sec-Fetch-Site: cross-site
    monkeypatch.setenv("CLIPBOT_ALLOWED_ORIGINS", "*, https://studio.example")
    r_opt_ok = client.options(
        "/v1/clipbot/watchlists",
        headers={"Origin": "https://studio.example", "Access-Control-Request-Method": "POST"},
    )
    assert r_opt_ok.status_code == 200
    assert r_opt_ok.headers.get("access-control-allow-origin") == "https://studio.example"

    r_post_ok = client.post(
        "/v1/clipbot/watchlists",
        headers={"Origin": "https://studio.example", "Sec-Fetch-Site": "cross-site"},
        json={"name": "AllowCrossSite", "source_type": "podcast_rss", "feed_url": "https://example.com/f.xml"},
    )
    assert r_post_ok.status_code == 200, r_post_ok.text
    assert r_post_ok.headers.get("access-control-allow-origin") == "https://studio.example"

    # Referer-only allowlisted cross-site also succeeds; non-allowlisted cross-site returns 403
    r_ref_ok = client.post(
        "/v1/clipbot/watchlists",
        headers={"Referer": "https://studio.example/dashboard", "Sec-Fetch-Site": "cross-site"},
        json={"name": "AllowCrossSiteRef", "source_type": "podcast_rss", "feed_url": "https://example.com/f.xml"},
    )
    assert r_ref_ok.status_code == 200, r_ref_ok.text

    assert (
        client.post(
            "/v1/clipbot/watchlists",
            headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
            json={"name": "EvilOrigin", "source_type": "podcast_rss", "feed_url": "https://example.com/f.xml"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/v1/clipbot/watchlists",
            headers={"Sec-Fetch-Site": "cross-site"},
            json={"name": "NoOriginCrossSite", "source_type": "podcast_rss", "feed_url": "https://example.com/f.xml"},
        ).status_code
        == 403
    )


# ---------- 12. Iteration 4 Tier-5 adversarial tests ----------


def test_t5_r4_download_source_media_non_dict_ytdlp_json_falls_back_to_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sample_mp4 = _make_sample_mp4(tmp_path / "source_fixture.mp4", duration_s=24)
    ep_url = "https://cdn.example.com/episodes/ep-null-meta.mp4"
    dummy_pin = netguard.PinnedTarget(
        url=ep_url,
        scheme="https",
        host="cdn.example.com",
        port=443,
        host_header="cdn.example.com",
        path_and_query="/episodes/ep-null-meta.mp4",
        family=socket.AF_INET,
        sockaddr=("93.184.216.34", 443),
        is_loopback=False,
    )

    for non_dict_stdout in ("null\n", "[]\n", "123\n", '"just-a-string"\n'):
        dl_dir = tmp_path / f"dl_{len(non_dict_stdout)}"

        def _fake_ytdlp(cmd, *, _meta_stdout=non_dict_stdout, **_kwargs):
            if "--dump-single-json" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=_meta_stdout, stderr="")
            out_idx = cmd.index("-o") + 1
            dest_template = Path(cmd[out_idx])
            dest_template.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sample_mp4, dest_template.parent / "source.mp4")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with (
            patch("clipbot.asr.validate_and_pin_url", return_value=dummy_pin),
            patch("clipbot.asr.subprocess.run", side_effect=_fake_ytdlp),
        ):
            media_path, title = asr.download_source_media(ep_url, dl_dir)
        assert media_path.is_file()
        assert title == ep_url

    # Also verify HTTP /watchlists/{id}/poll & CLI poll do not crash with HTTP 500 / traceback
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Feed</title>
      <item>
        <guid>ep-null-json-1</guid>
        <title>Null Meta Ep</title>
        <enclosure url="{ep_url}" type="video/mp4" length="1024"/>
      </item>
    </channel></rss>""".encode()

    class RssHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml")
            self.send_header("Content-Length", str(len(rss_xml)))
            self.end_headers()
            self.wfile.write(rss_xml)

        def log_message(self, *args) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), RssHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-test-key")
        orig_pin = netguard.validate_and_pin_url
        orig_req = netguard.request_bytes

        def _pin_feed_and_ep(url: str, *, allow_http: bool = False, allow_loopback: bool = False):
            if url.startswith("http://127.0.0.1:"):
                return orig_pin(url, allow_http=True, allow_loopback=True)
            return dummy_pin

        def _req_feed(url: str, **kw):
            if url.startswith("http://127.0.0.1:"):
                kw["allow_loopback"] = True
                kw["max_retries"] = 0
            return orig_req(url, **kw)

        orig_subprocess_run = subprocess.run

        def _ytdlp_null_meta(cmd, **kwargs):
            if cmd and cmd[0] == "yt-dlp":
                if "--dump-single-json" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="null\n", stderr="")
                out_idx = cmd.index("-o") + 1
                dest_template = Path(cmd[out_idx])
                dest_template.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sample_mp4, dest_template.parent / "source.mp4")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_subprocess_run(cmd, **kwargs)

        dg_ok_body = json.dumps(
            {
                "results": {
                    "channels": [
                        {
                            "detected_language": "en",
                            "alternatives": [
                                {
                                    "words": [
                                        {"word": "Why", "punctuated_word": "Why", "start": 0.4, "end": 4.0, "speaker": 0},
                                        {"word": "builders", "punctuated_word": "builders", "start": 4.2, "end": 9.0, "speaker": 0},
                                        {"word": "ship", "punctuated_word": "ship", "start": 9.2, "end": 14.0, "speaker": 0},
                                        {"word": "real", "punctuated_word": "real", "start": 14.2, "end": 18.5, "speaker": 0},
                                        {"word": "fixes", "punctuated_word": "fixes", "start": 18.7, "end": 21.0, "speaker": 0},
                                        {"word": "fast?", "punctuated_word": "fast?", "start": 21.2, "end": 23.0, "speaker": 0},
                                    ]
                                }
                            ],
                        }
                    ]
                }
            }
        ).encode("utf-8")
        dg_ok_resp = netguard.HTTPResponseData(status=200, headers={}, body=dg_ok_body)

        client = TestClient(api.app, raise_server_exceptions=False)
        wl = client.post(
            "/v1/clipbot/watchlists",
            json={
                "name": "NullMetaPoll",
                "source_type": "podcast_rss",
                "feed_url": f"http://127.0.0.1:{srv.server_port}/feed.xml",
                "asr_provider": "deepgram",
            },
        ).json()
        with (
            patch("clipbot.scout.validate_and_pin_url", side_effect=_pin_feed_and_ep),
            patch("clipbot.scout.request_bytes", side_effect=_req_feed),
            patch("clipbot.asr.validate_and_pin_url", side_effect=_pin_feed_and_ep),
            patch("clipbot.asr.subprocess.run", side_effect=_ytdlp_null_meta),
            patch("clipbot.asr.request_bytes", return_value=dg_ok_resp),
        ):
            r_poll = client.post(f"/v1/clipbot/watchlists/{wl['id']}/poll")
        assert r_poll.status_code == 200, r_poll.text
        assert r_poll.json()["created"] == 1

        wl_cli = client.post(
            "/v1/clipbot/watchlists",
            json={
                "name": "NullMetaCliPoll",
                "source_type": "podcast_rss",
                "feed_url": f"http://127.0.0.1:{srv.server_port}/feed.xml",
                "asr_provider": "deepgram",
            },
        ).json()
        out_dir = Path(api._output_dir())
        with (
            patch("clipbot.scout.validate_and_pin_url", side_effect=_pin_feed_and_ep),
            patch("clipbot.scout.request_bytes", side_effect=_req_feed),
            patch("clipbot.asr.validate_and_pin_url", side_effect=_pin_feed_and_ep),
            patch("clipbot.asr.subprocess.run", side_effect=_ytdlp_null_meta),
            patch("clipbot.asr.request_bytes", return_value=dg_ok_resp),
        ):
            rc = clipbot_cli.main(["--output-dir", str(out_dir), "watchlists", "poll", "--id", wl_cli["id"]])
        assert rc == 0
        _ = capsys.readouterr()
    finally:
        srv.shutdown()
        srv.server_close()


def test_t5_r4_parse_deepgram_response_malformed_shapes_raise_asr_error_and_502(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bad_payloads: list[object] = [
        None,
        [],
        123,
        "bad",
        {"results": None},
        {"results": []},
        {"results": {"channels": None}},
        {"results": {"channels": "bad"}},
        {"results": {"channels": [None]}},
        {"results": {"channels": [{"alternatives": "bad"}]}},
        {"results": {"channels": [{"alternatives": [None]}]}},
        {"results": {"channels": [{"alternatives": [{"words": "bad"}]}]}},
        {"results": {"channels": [{"alternatives": [{"words": [None]}]}]}},
        {"results": {"channels": [{"alternatives": [{"words": [{"word": "hi", "start": float("inf")}]}]}]}},
        {"results": {"channels": [{"alternatives": [{"words": [{"word": "hi", "speaker": "bad"}]}]}]}},
    ]
    for payload in bad_payloads:
        with pytest.raises(asr.ASRError):
            asr.parse_deepgram_response(payload)

    sample_mp4 = _make_sample_mp4(tmp_path / "dg_bad.mp4", duration_s=5)
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>DG Feed</title>
      <item>
        <guid>dg-null-1</guid>
        <title>DG Null</title>
        <enclosure url="https://cdn.example.com/dg.mp4" type="video/mp4" length="1024"/>
      </item>
    </channel></rss>"""

    class DgFeedHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml")
            self.send_header("Content-Length", str(len(rss_xml)))
            self.end_headers()
            self.wfile.write(rss_xml)

        def log_message(self, *args) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), DgFeedHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-test-key")
        orig_pin = netguard.validate_and_pin_url
        orig_req = netguard.request_bytes
        dummy_ep_pin = netguard.PinnedTarget(
            url="https://cdn.example.com/dg.mp4",
            scheme="https",
            host="cdn.example.com",
            port=443,
            host_header="cdn.example.com",
            path_and_query="/dg.mp4",
            family=socket.AF_INET,
            sockaddr=("93.184.216.34", 443),
            is_loopback=False,
        )

        def _pin(url: str, *, allow_http: bool = False, allow_loopback: bool = False):
            if url.startswith("http://127.0.0.1:"):
                return orig_pin(url, allow_http=True, allow_loopback=True)
            return dummy_ep_pin

        def _req(url: str, **kw):
            if url.startswith("http://127.0.0.1:"):
                kw["allow_loopback"] = True
                kw["max_retries"] = 0
            return orig_req(url, **kw)

        orig_subprocess_run = subprocess.run

        def _ytdlp_ok(cmd, **kwargs):
            if cmd and cmd[0] == "yt-dlp":
                if "--dump-single-json" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"title": "DG Null"}), stderr="")
                out_idx = cmd.index("-o") + 1
                dest_template = Path(cmd[out_idx])
                dest_template.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sample_mp4, dest_template.parent / "source.mp4")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return orig_subprocess_run(cmd, **kwargs)

        client = TestClient(api.app, raise_server_exceptions=False)
        wl = client.post(
            "/v1/clipbot/watchlists",
            json={
                "name": "DgNullPoll",
                "source_type": "podcast_rss",
                "feed_url": f"http://127.0.0.1:{srv.server_port}/feed.xml",
                "asr_provider": "deepgram",
            },
        ).json()

        dg_resp = netguard.HTTPResponseData(status=200, headers={}, body=b'{"results": null}')
        out_dir = Path(api._output_dir())
        with (
            patch("clipbot.scout.validate_and_pin_url", side_effect=_pin),
            patch("clipbot.scout.request_bytes", side_effect=_req),
            patch("clipbot.asr.validate_and_pin_url", side_effect=_pin),
            patch("clipbot.asr.subprocess.run", side_effect=_ytdlp_ok),
            patch("clipbot.asr.request_bytes", return_value=dg_resp),
        ):
            r_poll = client.post(f"/v1/clipbot/watchlists/{wl['id']}/poll")
            assert r_poll.status_code == 502, r_poll.text

            rc = clipbot_cli.main(["--output-dir", str(out_dir), "watchlists", "poll", "--id", wl["id"]])
            assert rc == 1
            err_txt = capsys.readouterr().err
            assert "error:" in err_txt
            assert "Traceback" not in err_txt

        rec = api.get_pipeline().store.get_watchlist(wl["id"])
        assert rec is not None and rec.last_error
    finally:
        srv.shutdown()
        srv.server_close()


def test_t5_r4_enametoolong_paths_return_422_and_value_error(tmp_path: Path) -> None:
    out_dir = Path(api._output_dir())
    ok_mp4 = _make_sample_mp4(out_dir / "ok_len.mp4", duration_s=5)
    long_mp4 = out_dir / ("a" * 300 + ".mp4")
    long_srt = out_dir / ("b" * 300 + ".srt")
    outside_long_mp4 = tmp_path / "outside" / ("c" * 300 + ".mp4")

    # Direct netguard validation: inside allowed root -> ValueError; outside -> PermissionError or ValueError (never OSError)
    with pytest.raises(ValueError, match="invalid source path"):
        netguard.validate_local_media_path(str(long_mp4), allowed_roots=[out_dir], kind="source")
    with pytest.raises(ValueError, match="invalid srt path"):
        netguard.validate_local_media_path(str(long_srt), allowed_roots=[out_dir], kind="srt")
    with pytest.raises((PermissionError, ValueError)):
        netguard.validate_local_media_path(str(outside_long_mp4), allowed_roots=[out_dir], kind="source")

    # 255-byte media filename whose .srt sidecar is 257 bytes (triggers ENAMETOOLONG on sidecar.exists())
    edge_mp4 = out_dir / ("d" * 253 + ".m")
    shutil.copy2(ok_mp4, edge_mp4)

    with pytest.raises(ValueError, match="invalid srt path"):
        asr.transcribe_media(edge_mp4, tmp_path / "asr_work", provider="srt", allowed_roots=[out_dir])
    with pytest.raises(ValueError, match="invalid srt path"):
        asr.transcribe_media(ok_mp4, tmp_path / "asr_work2", srt_path=long_srt, allowed_roots=[out_dir])

    client = TestClient(api.app, raise_server_exceptions=False)
    r_src = client.post("/v1/clipbot/runs", json={"source": str(long_mp4)})
    assert r_src.status_code == 422, r_src.text

    r_srt = client.post("/v1/clipbot/runs", json={"source": str(ok_mp4), "srt_path": str(long_srt)})
    assert r_srt.status_code == 422, r_srt.text

    r_sidecar = client.post(
        "/v1/clipbot/runs",
        json={"source": str(edge_mp4), "asr_provider": "srt"},
    )
    assert r_sidecar.status_code == 422, r_sidecar.text


def test_t5_r4_cli_serve_propagates_output_dir_to_api_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initial_dir = tmp_path / "initial_out"
    custom_dir = tmp_path / "custom_serve_out"
    monkeypatch.setenv("CLIPBOT_OUTPUT_DIR", str(initial_dir))

    observed: dict[str, object] = {}

    def _fake_uvicorn_run(app_target: str, *, host: str, port: int, reload: bool) -> None:
        observed["app_target"] = app_target
        observed["host"] = host
        observed["port"] = port
        observed["reload"] = reload
        observed["env_output_dir"] = os.environ.get("CLIPBOT_OUTPUT_DIR")
        observed["api_output_dir"] = api._output_dir()

    with patch("uvicorn.run", side_effect=_fake_uvicorn_run):
        rc = clipbot_cli.main(["--output-dir", str(custom_dir), "serve", "--host", "127.0.0.1", "--port", "8099"])

    assert rc == 0
    assert observed["app_target"] == "api:app"
    assert observed["host"] == "127.0.0.1"
    assert observed["port"] == 8099
    assert observed["reload"] is False
    assert observed["env_output_dir"] == str(custom_dir.resolve())
    assert observed["api_output_dir"] == custom_dir.resolve()


def test_t5_r4_cli_trim_rejects_non_finite_start_end_cleanly(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_dir = Path(api._output_dir())
    cases = (
        ["--start", "0", "--end", "inf"],
        ["--start", "nan", "--end", "10"],
        ["--start", "0", "--end=-inf"],
        ["--start", "inf", "--end", "inf"],
    )
    for flags in cases:
        rc = clipbot_cli.main(["--output-dir", str(out_dir), "trim", "nonexistent-draft", *flags])
        assert rc == 1
        err_txt = capsys.readouterr().err
        assert "error:" in err_txt
        assert "finite" in err_txt
        assert "Traceback" not in err_txt

    args = clipbot_cli.build_parser().parse_args(
        ["--output-dir", str(tmp_path), "trim", "d1", "--start", "0", "--end", "inf"]
    )
    with pytest.raises(ValueError, match="finite"):
        clipbot_cli.cmd_trim(args)


# ---------- 13. Iteration 5 Tier-5 adversarial tests ----------


def test_t5_r5_pipeline_mcp_acp_cli_enametoolong_sidecar_raises_sanitized_value_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_dir = Path(api._output_dir())
    ok_mp4 = _make_sample_mp4(out_dir / "ok_sidecar.mp4", duration_s=5)
    edge_mp4 = out_dir / ("e" * 253 + ".m")
    shutil.copy2(ok_mp4, edge_mp4)

    with pytest.raises(ValueError, match="^invalid srt path$"):
        ClipBotPipeline(out_dir).run(
            PipelineRunRequest(source=str(edge_mp4), asr_provider="srt"),
            allowed_roots=[out_dir],
        )

    with pytest.raises(ValueError, match="^invalid srt path$"):
        mcp_server.clipbot_run(source=str(edge_mp4), asr_provider="srt")

    with pytest.raises(ValueError, match="^invalid srt path$"):
        acp_agent.render_clip({"mode": "clipbot", "source": str(edge_mp4), "asr": "srt"})

    rc = clipbot_cli.main(["--output-dir", str(out_dir), "run", str(edge_mp4), "--asr", "srt"])
    assert rc == 1
    err_txt = capsys.readouterr().err
    assert "error: invalid srt path" in err_txt
    assert "File name too long" not in err_txt
    assert str(tmp_path) not in err_txt


def test_t5_r5_netguard_unknown_tilde_user_returns_value_error_and_422(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_dir = Path(api._output_dir())
    ok_mp4 = _make_sample_mp4(out_dir / "ok_tilde.mp4", duration_s=5)
    unknown_src = "~definitely_nonexistent_user_xyz_999/foo.mp4"
    unknown_srt = "~definitely_nonexistent_user_xyz_999/sub.srt"

    with pytest.raises(ValueError, match="^invalid source path$"):
        netguard.validate_local_media_path(unknown_src, allowed_roots=[out_dir], kind="source")
    with pytest.raises(ValueError, match="^invalid srt path$"):
        netguard.validate_local_media_path(unknown_srt, allowed_roots=[out_dir], kind="srt")
    with pytest.raises(ValueError, match="invalid allowed media root"):
        netguard.validate_local_media_path(
            str(ok_mp4),
            allowed_roots=[Path("~definitely_nonexistent_user_xyz_999/root")],
            kind="source",
        )

    monkeypatch.setenv("CLIPBOT_MEDIA_ROOT", "~definitely_nonexistent_user_xyz_999/root")
    with pytest.raises(ValueError, match="invalid allowed media root"):
        netguard.resolve_allowed_media_roots(out_dir, tmp_path)
    monkeypatch.delenv("CLIPBOT_MEDIA_ROOT", raising=False)

    client = TestClient(api.app, raise_server_exceptions=False)
    r_src = client.post("/v1/clipbot/runs", json={"source": unknown_src})
    assert r_src.status_code == 422, r_src.text
    assert "invalid source path" in r_src.json()["detail"]

    r_srt = client.post("/v1/clipbot/runs", json={"source": str(ok_mp4), "srt_path": unknown_srt})
    assert r_srt.status_code == 422, r_srt.text
    assert "invalid srt path" in r_srt.json()["detail"]


def test_t5_r5_cli_trim_rejects_finite_float_ms_overflow_cleanly(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_dir = Path(api._output_dir())
    for flags in (
        ["--start", "0", "--end", "1e306"],
        ["--start", "1e306", "--end", "1e307"],
    ):
        rc = clipbot_cli.main(["--output-dir", str(out_dir), "trim", "nonexistent-draft", *flags])
        assert rc == 1
        err_txt = capsys.readouterr().err
        assert "error:" in err_txt
        assert "finite" in err_txt
        assert "Traceback" not in err_txt

        args = clipbot_cli.build_parser().parse_args(
            ["--output-dir", str(tmp_path), "trim", "d1", *flags]
        )
        with pytest.raises(ValueError, match="finite"):
            clipbot_cli.cmd_trim(args)

    with patch.object(ClipBotPipeline, "trim_draft", side_effect=OverflowError("int too large")):
        rc_ov = clipbot_cli.main(["--output-dir", str(out_dir), "trim", "d1", "--start", "0", "--end", "5"])
    assert rc_ov == 1
    err_ov = capsys.readouterr().err
    assert "error: int too large" in err_ov
    assert "Traceback" not in err_ov


def test_t5_r5_notion_handoff_non_dict_json_returns_502_and_cli_exit_1(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_dir = Path(api._output_dir())
    pipe = api.get_pipeline()
    draft = ClipDraftRecord(
        id="draft_notion_badjson",
        run_id="run_notion_badjson",
        source="interview.mp4",
        source_title="Interview",
        clip_index=1,
        status="approved",
        title="Notion Non-Dict Test",
        quote_text="Ship genuine tests on every boundary.",
        hashtags="#ClipBot",
        start_ms=0,
        end_ms=22_000,
        duration_ms=22_000,
        speakers=[0],
        asr_provider="srt",
        layout_used="quote_card",
        caption_style="pop",
        virality={"total": 85},
        qa={"passed": True},
        mp4_path=str(out_dir / "clip.mp4"),
        srt_path=str(out_dir / "clip.srt"),
        vtt_path=str(out_dir / "clip.vtt"),
        words=[],
    )
    pipe.store.save_draft(draft)

    monkeypatch.setenv("NOTION_API_KEY", "secret_notion_test_token")
    monkeypatch.setenv("NOTION_DATABASE_ID", "db_test_123")

    client = TestClient(api.app, raise_server_exceptions=False)
    for bad_body in (b"null", b"[]", b"123", b'"string"'):
        fake_resp = netguard.HTTPResponseData(status=200, headers={}, body=bad_body)
        with patch("clipbot.handoff.request_bytes", return_value=fake_resp):
            with pytest.raises(handoff.HandoffError, match="invalid JSON response") as exc_info:
                handoff.handoff_to_notion(draft, publish_mode="draft")
            assert exc_info.value.status_code == 502

            r_api = client.post(f"/v1/clipbot/drafts/{draft.id}/handoff", json={"target": "notion"})
            assert r_api.status_code == 502, (bad_body, r_api.status_code, r_api.text)
            assert "invalid JSON response" in r_api.json()["detail"]

            rc_cli = clipbot_cli.main(["--output-dir", str(out_dir), "handoff", draft.id, "--target", "notion"])
            assert rc_cli == 1
            err_cli = capsys.readouterr().err
            assert "error:" in err_cli
            assert "invalid JSON response" in err_cli
            assert "Traceback" not in err_cli


# ---------- 14. Iteration 6 Tier-5 adversarial tests ----------


def test_t5_r6_parse_time_overflow_raises_value_error_and_acp_mcp_clean(tmp_path: Path) -> None:
    huge_mm_ss = "9" * 400 + ":00"
    huge_hh_mm_ss = "9" * 400 + ":00:00"
    huge_sec = "9" * 400
    huge_sec_frac = "9" * 400 + ".5"

    for bad in (huge_mm_ss, huge_hh_mm_ss, huge_sec, huge_sec_frac):
        with pytest.raises(ValueError, match="finite"):
            clipmaker.parse_time(bad)

    with patch("mcp_server.validate_and_pin_url"), patch("mcp_server.download_clip") as dl_mock:
        with pytest.raises(ValueError, match="finite"):
            mcp_server.create_clip("https://example.com/v.mp4", huge_mm_ss, "0:10", "#a", "hi")
        with pytest.raises(ValueError, match="finite"):
            mcp_server.create_clip("https://example.com/v.mp4", "0:00", huge_hh_mm_ss, "#a", "hi")
        dl_mock.assert_not_called()

    class _FakeConn:
        def __init__(self) -> None:
            self.messages: list[str] = []

        async def session_update(self, session_id: str, update: object) -> None:
            content = getattr(update, "content", None)
            text = getattr(content, "text", str(update))
            self.messages.append(text)

    async def _run_acp() -> None:
        agent = acp_agent.ClipMachineAgent()
        conn = _FakeConn()
        agent.on_connect(conn)  # type: ignore[arg-type]
        sess = await agent.new_session(cwd=str(tmp_path))

        for bad_start in (huge_mm_ss, huge_hh_mm_ss):
            resp = await agent.prompt(
                sess.session_id,
                [
                    acp.text_block(
                        f"url: https://example.com/v.mp4\n"
                        f"start: {bad_start}\n"
                        f"end: 0:10\n"
                        f"hashtags: #a\n"
                        f"quote: hi"
                    )
                ],
            )
            assert resp.stop_reason == "end_turn"
            assert conn.messages[-1].startswith("error:")
            assert "finite" in conn.messages[-1]

        with patch("acp_agent.parse_prompt", side_effect=OverflowError("simulated overflow")):
            resp_ov = await agent.prompt(sess.session_id, [acp.text_block("url: https://example.com/v.mp4")])
        assert resp_ov.stop_reason == "end_turn"
        assert conn.messages[-1] == "error: simulated overflow"

    asyncio.run(_run_acp())


def test_t5_r6_scout_atom_whitespace_tags_fallback_cleanly() -> None:
    atom_no_link = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
      <entry>
        <id>yt:video:real999</id>
        <yt:videoId>   </yt:videoId>
        <title>   </title>
        <published>   </published>
      </entry>
    </feed>"""
    assert scout.parse_feed_xml(atom_no_link) == []

    atom_with_link = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
      <entry>
        <id>  yt:video:real999  </id>
        <yt:videoId>   </yt:videoId>
        <title>   </title>
        <published>   </published>
        <link rel="alternate" href="https://www.youtube.com/watch?v=real999"/>
      </entry>
    </feed>"""
    items_link = scout.parse_feed_xml(atom_with_link)
    assert len(items_link) == 1
    assert items_link[0].item_id == "yt:video:real999"
    assert items_link[0].title == "https://www.youtube.com/watch?v=real999"
    assert items_link[0].url == "https://www.youtube.com/watch?v=real999"
    assert items_link[0].published_at == ""

    atom_all_blank_ids = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
      <entry>
        <id>   </id>
        <yt:videoId>   </yt:videoId>
        <title>   </title>
        <link rel="alternate" href="https://www.youtube.com/watch?v=real888"/>
      </entry>
    </feed>"""
    items_blank = scout.parse_feed_xml(atom_all_blank_ids)
    assert len(items_blank) == 1
    assert items_blank[0].item_id == "https://www.youtube.com/watch?v=real888"
    assert items_blank[0].title == "https://www.youtube.com/watch?v=real888"
    assert items_blank[0].url == "https://www.youtube.com/watch?v=real888"

    rss_whitespace = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item>
          <guid>   </guid>
          <title>   </title>
          <pubDate>   </pubDate>
          <enclosure url="https://cdn.example.com/ep.mp3" type="audio/mpeg"/>
        </item>
      </channel>
    </rss>"""
    items_rss = scout.parse_feed_xml(rss_whitespace)
    assert len(items_rss) == 1
    assert items_rss[0].item_id == "https://cdn.example.com/ep.mp3"
    assert items_rss[0].title == "https://cdn.example.com/ep.mp3"
    assert items_rss[0].url == "https://cdn.example.com/ep.mp3"
    assert items_rss[0].published_at == ""


# ---------- 15. Iteration 7 Tier-5 adversarial tests ----------


def test_t5_r7_scout_playlist_whitespace_id_and_title_fallbacks() -> None:
    payload = {
        "entries": [
            {"id": "   ", "url": "vid_only_123", "title": "   "},
            {"id": "abc999", "url": "", "title": "   "},
            {"id": "def888", "url": "https://www.youtube.com/watch?v=def888", "title": "  Padded Title  "},
            {"id": "   ", "url": "   ", "title": "   "},
            {"id": None, "url": None, "title": None},
            {"id": "  ghi777  ", "url": "  https://www.youtube.com/watch?v=ghi777  ", "title": None},
        ]
    }
    fake_proc = subprocess.CompletedProcess(["yt-dlp"], 0, stdout=json.dumps(payload), stderr="")
    with (
        patch("clipbot.scout.validate_and_pin_url"),
        patch("clipbot.scout.subprocess.run", return_value=fake_proc),
    ):
        items = scout.scout_feed("https://www.youtube.com/playlist?list=PL123", source_type="playlist", limit=5)

    assert items == [
        scout.ScoutItem(
            item_id="vid_only_123",
            title="https://www.youtube.com/watch?v=vid_only_123",
            url="https://www.youtube.com/watch?v=vid_only_123",
        ),
        scout.ScoutItem(
            item_id="abc999",
            title="https://www.youtube.com/watch?v=abc999",
            url="https://www.youtube.com/watch?v=abc999",
        ),
        scout.ScoutItem(
            item_id="def888",
            title="Padded Title",
            url="https://www.youtube.com/watch?v=def888",
        ),
        scout.ScoutItem(
            item_id="ghi777",
            title="https://www.youtube.com/watch?v=ghi777",
            url="https://www.youtube.com/watch?v=ghi777",
        ),
    ]


# ---------- 16. Iteration 8 Tier-5 adversarial tests ----------


def test_t5_r8_qa_and_pipeline_handle_same_ms_boundary_words_from_asr(tmp_path: Path) -> None:
    src_mp4 = _make_sample_mp4(tmp_path / "same_ms_bounds.mp4", duration_s=24)
    payload = {
        "results": {
            "channels": [
                {
                    "detected_language": "en",
                    "alternatives": [
                        {
                            "words": [
                                {"word": "Intro", "punctuated_word": "Intro", "start": 0.1, "end": 0.5, "speaker": 0},
                                {"word": "done.", "punctuated_word": "done.", "start": 1.000, "end": 1.000, "speaker": 0},
                                {"word": "Why", "punctuated_word": "Why", "start": 1.000, "end": 1.500, "speaker": 0},
                                {"word": "builders", "punctuated_word": "builders", "start": 5.0, "end": 10.0, "speaker": 0},
                                {"word": "ship", "punctuated_word": "ship", "start": 10.5, "end": 16.0, "speaker": 0},
                                {"word": "fast?", "punctuated_word": "fast?", "start": 16.5, "end": 22.002, "speaker": 0},
                                {"word": "Next", "punctuated_word": "Next", "start": 22.000, "end": 22.000, "speaker": 0},
                            ]
                        }
                    ],
                }
            ]
        }
    }
    tr = asr.parse_deepgram_response(payload)
    assert [(w.text, w.start_ms, w.end_ms) for w in tr.words] == [
        ("Intro", 100, 500),
        ("done.", 1000, 1001),
        ("Why", 1000, 1500),
        ("builders", 5000, 10000),
        ("ship", 10500, 16000),
        ("fast?", 16500, 22002),
        ("Next", 22000, 22002),
    ]

    pipe = ClipBotPipeline(Path(api._output_dir()), transcriber_fn=lambda *_a, **_k: tr)
    drafts = pipe.run(PipelineRunRequest(source=str(src_mp4), min_seconds=20, max_seconds=25, max_clips=1))
    assert len(drafts) == 1
    draft = drafts[0]
    assert draft.quote_text == "Why builders ship fast?"
    assert draft.qa["verbatim_grounded"] is True
    assert draft.qa["sentence_bounds_ok"] is True
    assert draft.qa["passed"] is True
    assert pipe.review_draft(draft.id, "approved").status == "approved"

    # Negative guardrails must continue to fail verify_clip_qa
    mp4_path = Path(draft.mp4_path)
    valid_words = tr.words[2:6]

    mid_words = tr.words[3:6]
    mid_cand = MomentCandidate(
        start_ms=mid_words[0].start_ms,
        end_ms=mid_words[-1].end_ms,
        title="Mid",
        quote_text=" ".join(w.text for w in mid_words),
        words=mid_words,
        speakers=(0,),
        score=50.0,
        reasons=(),
        virality=ViralityScore(50, 50, 50, 50, 50),
    )
    rep_mid = qa.verify_clip_qa(mid_cand, tr, mp4_path, 15, 25, is_draft=True)
    assert rep_mid.sentence_bounds_ok is False
    assert rep_mid.passed is False

    mut_word_cand = MomentCandidate(
        start_ms=valid_words[0].start_ms,
        end_ms=valid_words[-1].end_ms,
        title="MutWord",
        quote_text="Why founders ship fast?",
        words=(
            valid_words[0],
            WordToken("founders", valid_words[1].start_ms, valid_words[1].end_ms, 0),
            *valid_words[2:],
        ),
        speakers=(0,),
        score=50.0,
        reasons=(),
        virality=ViralityScore(50, 50, 50, 50, 50),
    )
    rep_mut_word = qa.verify_clip_qa(mut_word_cand, tr, mp4_path, 20, 25, is_draft=True)
    assert rep_mut_word.verbatim_grounded is False
    assert rep_mut_word.passed is False

    mut_spk_cand = MomentCandidate(
        start_ms=valid_words[0].start_ms,
        end_ms=valid_words[-1].end_ms,
        title="MutSpk",
        quote_text="Why builders ship fast?",
        words=(
            valid_words[0],
            WordToken(valid_words[1].text, valid_words[1].start_ms, valid_words[1].end_ms, 1),
            *valid_words[2:],
        ),
        speakers=(0,),
        score=50.0,
        reasons=(),
        virality=ViralityScore(50, 50, 50, 50, 50),
    )
    rep_mut_spk = qa.verify_clip_qa(mut_spk_cand, tr, mp4_path, 20, 25, is_draft=True)
    assert rep_mut_spk.verbatim_grounded is False
    assert rep_mut_spk.speakers_grounded is False
    assert rep_mut_spk.passed is False

    mut_ts_cand = MomentCandidate(
        start_ms=valid_words[0].start_ms,
        end_ms=valid_words[-1].end_ms,
        title="MutTs",
        quote_text="Why builders ship fast?",
        words=(
            valid_words[0],
            WordToken(valid_words[1].text, valid_words[1].start_ms + 10, valid_words[1].end_ms, 0),
            *valid_words[2:],
        ),
        speakers=(0,),
        score=50.0,
        reasons=(),
        virality=ViralityScore(50, 50, 50, 50, 50),
    )
    rep_mut_ts = qa.verify_clip_qa(mut_ts_cand, tr, mp4_path, 20, 25, is_draft=True)
    assert rep_mut_ts.verbatim_grounded is False
    assert rep_mut_ts.passed is False

    tampered_start_cand = MomentCandidate(
        start_ms=valid_words[0].start_ms + 1,
        end_ms=valid_words[-1].end_ms,
        title="TamperedStart",
        quote_text="Why builders ship fast?",
        words=valid_words,
        speakers=(0,),
        score=50.0,
        reasons=(),
        virality=ViralityScore(50, 50, 50, 50, 50),
    )
    rep_tampered_start = qa.verify_clip_qa(tampered_start_cand, tr, mp4_path, 20, 25, is_draft=True)
    assert rep_tampered_start.verbatim_grounded is False
    assert rep_tampered_start.passed is False

    tampered_end_cand = MomentCandidate(
        start_ms=valid_words[0].start_ms,
        end_ms=valid_words[-1].end_ms - 1,
        title="TamperedEnd",
        quote_text="Why builders ship fast?",
        words=valid_words,
        speakers=(0,),
        score=50.0,
        reasons=(),
        virality=ViralityScore(50, 50, 50, 50, 50),
    )
    rep_tampered_end = qa.verify_clip_qa(tampered_end_cand, tr, mp4_path, 20, 25, is_draft=True)
    assert rep_tampered_end.verbatim_grounded is False
    assert rep_tampered_end.passed is False


