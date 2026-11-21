"""End-to-end verification tests for Grok-style Clip Bot in clip-machine.

Generates a real 2-speaker 16:9 test MP4 via ffmpeg (two skin-toned speaker silhouettes left & right,
alternating 145 Hz and 275 Hz voice tones), runs the full multi-bot pipeline, and verifies:
  - Deepgram Nova-3 parser + acoustic 2-speaker WAV diarization
  - 20-90s sentence-boundary single-idea highlight discovery & virality scoring
  - Smart 9:16 framing: `split_screen` (2-speaker podcast), `speaker_crop` (single speaker), and `quote_card`
  - Burned-in word-by-word animated captions + top quote header + playable 1080x1920 H.264/AAC MP4 + .srt/.vtt
  - Strict QA guardrails (verbatim transcript/speaker/timestamp grounding, draft-first, no auto-publish)
  - Draft review, live trim + re-render, Notion/Webhook handoff guardrails, and 24/7 Watchlist deduplication
  - ACP (`acp_agent.py` `mode: clipbot`), FastAPI (`api.py`), and MCP (`mcp_server.py`) end-to-end interfaces
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import acp
from fastapi import HTTPException
from PIL import Image, ImageDraw

import api
import mcp_server
from clipbot.asr import (
    extract_wav_16k,
    parse_deepgram_response,
    probe_media,
    transcribe_from_srt,
)
from clipbot.handoff import HandoffError
from clipbot.models import PipelineRunRequest, WatchlistRecord
from clipbot.moments import find_highlight_moments
from clipbot.pipeline import ClipBotPipeline
from clipbot.reframe import detect_skin_peaks, plan_framing
from clipbot.scout import ScoutItem, parse_feed_xml, scout_feed

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_two_speaker_podcast_mp4(dest: Path, duration_s: int = 32) -> Path:
    """Synthesize a real 1280x720 16:9 2-speaker video with left/right skin-tone faces & 2-pitch audio."""
    frame = Image.new("RGB", (1280, 720), (18, 22, 34))
    draw = ImageDraw.Draw(frame)
    # Left host skin-toned face oval + shoulders
    draw.ellipse([240, 140, 400, 340], fill=(218, 168, 138))
    draw.rectangle([210, 345, 430, 680], fill=(42, 65, 110))
    # Right guest skin-toned face oval + shoulders
    draw.ellipse([880, 140, 1040, 340], fill=(208, 156, 126))
    draw.rectangle([850, 345, 1070, 680], fill=(90, 48, 72))
    still = dest.parent / "studio_frame.png"
    frame.save(still)

    # First half: 145 Hz speaker 0; Second half: 275 Hz speaker 1
    half = duration_s / 2.0
    cmd = [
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
        str(dest),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=60)
    return dest


def _extract_png_frame(mp4_path: str | Path, timestamp_s: float) -> Image.Image:
    """Decode a single exact video frame from a rendered MP4 via ffmpeg."""
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-ss",
            f"{timestamp_s:.3f}",
            "-i",
            str(mp4_path),
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-c:v",
            "png",
            "-",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return Image.open(io.BytesIO(proc.stdout)).convert("RGB")


def _rgb_pixels(img: Image.Image) -> list[tuple[int, int, int]]:
    fn = getattr(img, "get_flattened_data", None) or img.getdata
    return list(fn())


SAMPLE_SRT = """1
00:00:00,400 --> 00:00:06,500
Why do 90 percent of founders fail on their very first product launch?

2
00:00:06,800 --> 00:00:14,500
Because they build in secret for six months instead of talking to ten real customers today.

3
00:00:15,200 --> 00:00:22,800
However, the truth is your fastest unfair advantage comes from shipping ugly prototypes every week!

4
00:00:23,100 --> 00:00:29,500
When you listen closely to paying users, retention compounds and growth becomes unstoppable.
"""


class _CapturingACPClient(acp.Client):
    """Minimal ACP client capturing streamed agent session updates during e2e prompts."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    async def session_update(self, session_id, update, **kwargs):
        content = getattr(update, "content", None)
        text = getattr(content, "text", None)
        if text:
            self.messages.append(text)

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        raise NotImplementedError

    async def write_text_file(self, session_id, path, content, **kwargs):
        return None

    async def read_text_file(self, session_id, path, line=None, limit=None, **kwargs):
        raise NotImplementedError

    async def create_terminal(self, session_id, command, args=None, env=None, cwd=None, output_byte_limit=None, **kwargs):
        raise NotImplementedError

    async def terminal_output(self, session_id, terminal_id, **kwargs):
        raise NotImplementedError

    async def release_terminal(self, session_id, terminal_id, **kwargs):
        return None

    async def wait_for_terminal_exit(self, session_id, terminal_id, **kwargs):
        raise NotImplementedError

    async def kill_terminal(self, session_id, terminal_id, **kwargs):
        return None

    async def create_elicitation(self, message, mode, **kwargs):
        raise NotImplementedError

    async def complete_elicitation(self, elicitation_id, **kwargs):
        return None

    async def ext_method(self, method, params):
        return {}

    async def ext_notification(self, method, params):
        return None


class ClipBotTests(unittest.TestCase):
    _fixture_tmp: tempfile.TemporaryDirectory[str]
    mp4_src: Path
    srt_file: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._fixture_tmp = tempfile.TemporaryDirectory(prefix="clipbot-fixture-")
        fixture_root = Path(cls._fixture_tmp.name)
        cls.mp4_src = _make_two_speaker_podcast_mp4(fixture_root / "podcast.mp4", duration_s=31)
        cls.srt_file = fixture_root / "podcast.srt"
        cls.srt_file.write_text(SAMPLE_SRT, encoding="utf-8")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._fixture_tmp.cleanup()

    def test_deepgram_nova3_parser_and_speaker_remap(self) -> None:
        payload = {
            "results": {
                "channels": [
                    {
                        "detected_language": "en",
                        "alternatives": [
                            {
                                "words": [
                                    {"word": "why", "punctuated_word": "Why", "start": 0.2, "end": 0.5, "speaker": 4},
                                    {"word": "now", "punctuated_word": "now?", "start": 0.52, "end": 0.9, "speaker": 4},
                                    {"word": "because", "punctuated_word": "Because", "start": 1.2, "end": 1.6, "speaker": 9},
                                    {"word": "speed", "punctuated_word": "speed.", "start": 1.65, "end": 2.1, "speaker": 9},
                                ]
                            }
                        ],
                    }
                ]
            }
        }
        tr = parse_deepgram_response(payload)
        self.assertEqual(tr.provider, "deepgram:nova-3")
        self.assertEqual(tr.speaker_count, 2)
        self.assertEqual([w.speaker for w in tr.words], [0, 0, 1, 1])
        self.assertEqual([w.text for w in tr.words], ["Why", "now?", "Because", "speed."])

    def test_skin_peaks_detect_single_and_dual_podcast_speakers(self) -> None:
        two_shot = Image.new("RGB", (640, 360), (15, 15, 22))
        d = ImageDraw.Draw(two_shot)
        d.ellipse([110, 70, 200, 180], fill=(215, 165, 135))
        d.ellipse([440, 70, 530, 180], fill=(215, 165, 135))
        peaks = detect_skin_peaks(two_shot)
        self.assertEqual(len(peaks), 2)
        self.assertLess(peaks[0], 0.35)
        self.assertGreater(peaks[1], 0.65)

        solo = Image.new("RGB", (640, 360), (15, 15, 22))
        d2 = ImageDraw.Draw(solo)
        d2.ellipse([390, 70, 490, 185], fill=(215, 165, 135))
        solo_peaks = detect_skin_peaks(solo)
        self.assertEqual(len(solo_peaks), 1)
        self.assertGreater(solo_peaks[0], 0.60)

    def test_scout_xml_dtd_and_scheme_guardrails(self) -> None:
        xxe_xml = """<?xml version="1.0"?>
        <!DOCTYPE lolz [<!ENTITY lol "boom">]>
        <rss version="2.0"><channel><title>&lol;</title></channel></rss>"""
        with self.assertRaises(ValueError):
            parse_feed_xml(xxe_xml)
        with self.assertRaises(ValueError):
            scout_feed("file:///etc/passwd", source_type="podcast_rss")

    def test_full_pipeline_renders_verified_9x16_mp4_trim_approval_handoff_and_watchlist(self) -> None:
        with tempfile.TemporaryDirectory(prefix="clipbot-e2e-") as td:
            root = Path(td)
            mp4_src = self.mp4_src
            srt_file = self.srt_file

            # Verify acoustic diarization separates the 145 Hz and 275 Hz halves
            wav = extract_wav_16k(mp4_src, root / "test16k.wav")
            parsed_tr = transcribe_from_srt(SAMPLE_SRT, wav_path=wav)
            self.assertGreaterEqual(parsed_tr.speaker_count, 2)
            moments = find_highlight_moments(parsed_tr, min_seconds=20, max_seconds=31, max_clips=2)
            self.assertEqual(len(moments), 1)
            self.assertGreater(moments[0].virality.total, 40)

            # Auto framing on 2-speaker studio video picks split_screen
            framing = plan_framing(mp4_src, 0, 29_000, 1280, 720, requested="auto", speaker_count=2)
            self.assertEqual(framing.mode, "split_screen")

            # Full pipeline run -> draft clip rendered to 1080x1920 MP4
            pipe = ClipBotPipeline(root / "out")
            drafts = pipe.run(
                PipelineRunRequest(
                    source=str(mp4_src),
                    srt_path=str(srt_file),
                    min_seconds=20,
                    max_seconds=31,
                    max_clips=2,
                    layout="auto",
                    caption_style="pop",
                )
            )
            self.assertEqual(len(drafts), 1)
            draft = drafts[0]
            self.assertEqual(draft.status, "draft")
            self.assertEqual(draft.layout_used, "split_screen")
            self.assertTrue(draft.qa["passed"], f"QA failed: {draft.qa}")
            self.assertTrue(draft.qa["verbatim_grounded"])
            self.assertTrue(draft.qa["draft_only"])

            rendered_info = probe_media(draft.mp4_path)
            self.assertEqual(rendered_info["width"], 1080)
            self.assertEqual(rendered_info["height"], 1920)
            self.assertTrue(rendered_info["has_audio"])
            self.assertTrue(Path(draft.srt_path).is_file())

            # Guardrail: unapproved draft MUST fail handoff
            with self.assertRaises(HandoffError):
                pipe.handoff_draft(draft.id, target="webhook", webhook_url="http://127.0.0.1:9999/hook")

            # Live trim + re-render in speaker_crop mode
            trimmed = pipe.trim_draft(draft.id, start_ms=0, end_ms=23_000, layout="speaker_crop", caption_style="boxed")
            self.assertEqual(trimmed.layout_used, "speaker_crop")
            self.assertEqual(trimmed.caption_style, "boxed")
            self.assertTrue(trimmed.qa["passed"], f"Trimmed QA failed: {trimmed.qa}")

            # Approve draft, then verify HMAC-signed webhook handoff succeeds
            approved = pipe.review_draft(draft.id, "approved", title="Why 90% of Founders Fail")
            self.assertEqual(approved.status, "approved")

            received: dict = {}

            class HookHandler(http.server.BaseHTTPRequestHandler):
                def do_POST(self) -> None:
                    ln = int(self.headers.get("Content-Length", "0"))
                    received["body"] = self.rfile.read(ln)
                    received["sig"] = self.headers.get("X-ClipBot-Signature")
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"ok":true}')

                def log_message(self, *args) -> None:
                    pass

            srv = http.server.HTTPServer(("127.0.0.1", 0), HookHandler)
            port = srv.server_port
            th = threading.Thread(target=srv.handle_request, daemon=True)
            th.start()
            os.environ["CLIPBOT_WEBHOOK_SECRET"] = "unit-test-secret"
            try:
                receipt = pipe.handoff_draft(
                    draft.id, target="webhook", webhook_url=f"http://127.0.0.1:{port}/hook", publish_mode="draft"
                )
            finally:
                os.environ.pop("CLIPBOT_WEBHOOK_SECRET", None)
                srv.server_close()

            self.assertTrue(receipt.ok)
            expected_sig = "sha256=" + hmac.new(b"unit-test-secret", received["body"], hashlib.sha256).hexdigest()
            self.assertEqual(received["sig"], expected_sig)
            body_json = json.loads(received["body"].decode("utf-8"))
            self.assertFalse(body_json["auto_publish"])
            self.assertEqual(body_json["publish_mode"], "draft")

            # Scout XML parser + 24/7 Watchlist deduplication
            rss_xml = """<?xml version="1.0"?>
            <rss version="2.0"><channel><title>Founder Cast</title>
              <item><guid>ep-101</guid><title>Ep 101</title><enclosure url="https://cdn.example.com/ep101.mp4"/></item>
            </channel></rss>"""
            items = parse_feed_xml(rss_xml)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].item_id, "ep-101")

            wl = pipe.store.save_watchlist(
                WatchlistRecord(
                    id="wl1",
                    name="Test Routine",
                    source_type="podcast_rss",
                    feed_url="https://example.com/feed.xml",
                    min_seconds=20,
                    max_seconds=31,
                    max_clips=1,
                )
            )
            # Poll once -> creates 1 draft; Poll second time -> deduplicates seen item!
            def fake_scout(_u, _t, limit=3):
                return [ScoutItem("ep-local", "Local Ep", str(mp4_src))]
            pipe._transcriber = lambda *_a, **_k: parsed_tr
            first_poll = pipe.poll_watchlist(wl.id, scout_fn=fake_scout)
            second_poll = pipe.poll_watchlist(wl.id, scout_fn=fake_scout)
            self.assertEqual(len(first_poll), 1)
            self.assertEqual(len(second_poll), 0)

    def test_quote_card_layout_renders_1080x1920_mp4_with_header_and_word_captions(self) -> None:
        with tempfile.TemporaryDirectory(prefix="clipbot-quotecard-") as td:
            out_dir = Path(td) / "out"
            pipe = ClipBotPipeline(out_dir)
            drafts = pipe.run(
                PipelineRunRequest(
                    source=str(self.mp4_src),
                    srt_path=str(self.srt_file),
                    min_seconds=20,
                    max_seconds=31,
                    max_clips=1,
                    layout="quote_card",
                    caption_style="highlight",
                )
            )
            self.assertEqual(len(drafts), 1)
            draft = drafts[0]
            self.assertEqual(draft.layout_used, "quote_card")
            self.assertEqual(draft.status, "draft")
            self.assertTrue(draft.qa["passed"], f"quote_card QA failed: {draft.qa}")

            info = probe_media(draft.mp4_path)
            self.assertEqual(info["width"], 1080)
            self.assertEqual(info["height"], 1920)
            self.assertTrue(info["has_video"])
            self.assertTrue(info["has_audio"])

            # Decode two distinct speech moments to verify top quote header + scaled video + animated word captions
            f_early = _extract_png_frame(draft.mp4_path, 0.5)
            f_later = _extract_png_frame(draft.mp4_path, 2.2)
            self.assertEqual(f_early.size, (1080, 1920))

            # 1) Top quote header: Twitter-blue hashtags (y=30..90) + bright white/yellow quote text (y=115..380)
            hashtag_band = _rgb_pixels(f_early.crop((80, 30, 1000, 90)))
            blue_hashtag_pixels = sum(1 for r, g, b in hashtag_band if b > 150 and b > r + 40)
            self.assertGreater(blue_hashtag_pixels, 150, "Expected blue hashtag text rendered in top quote card")

            quote_band = _rgb_pixels(f_early.crop((60, 115, 1020, 380)))
            bright_quote_pixels = sum(1 for r, g, b in quote_band if r > 180 and g > 170)
            self.assertGreater(bright_quote_pixels, 400, "Expected bright quote text rendered in top quote card")

            # 2) Middle video region (y=540..1100): scaled 16:9 studio frame centered below header
            video_band = _rgb_pixels(f_early.crop((100, 560, 980, 1080)))
            non_black_video_pixels = sum(1 for r, g, b in video_band if (r + g + b) > 35)
            self.assertGreater(non_black_video_pixels, 50_000, "Expected scaled source video below quote card header")

            # 3) Bottom word-by-word captions (y=1380..1620): bright caption glyphs that animate across words
            cap_early = _rgb_pixels(f_early.crop((80, 1380, 1000, 1620)))
            cap_later = _rgb_pixels(f_later.crop((80, 1380, 1000, 1620)))
            bright_caps = sum(1 for r, g, b in cap_early if max(r, g, b) > 180)
            self.assertGreater(bright_caps, 300, "Expected burned-in word-by-word captions in lower canvas")
            self.assertNotEqual(cap_early, cap_later, "Expected word-by-word caption highlight state to advance over time")

    def test_acp_agent_clipbot_mode_end_to_end_produces_draft_clips(self) -> None:
        with tempfile.TemporaryDirectory(prefix="clipbot-acp-") as td:
            out_dir = Path(td) / "acp_out"

            async def _run_acp_clipbot() -> tuple[object, list[str]]:
                client = _CapturingACPClient()
                async with acp.spawn_agent_process(
                    client,
                    sys.executable,
                    "acp_agent.py",
                    env={**os.environ, "CLIPBOT_OUTPUT_DIR": str(out_dir)},
                    cwd=REPO_ROOT,
                ) as (conn, proc):
                    init = await conn.initialize(protocol_version=acp.PROTOCOL_VERSION)
                    self.assertEqual(init.agentInfo.name, "clip-machine")
                    session = await conn.new_session(cwd=str(REPO_ROOT))
                    prompt_text = (
                        "mode: clipbot\n"
                        f"source: {self.mp4_src}\n"
                        f"srt_path: {self.srt_file}\n"
                        "layout: speaker_crop\n"
                        "caption_style: sweep\n"
                        "min_seconds: 20\n"
                        "max_seconds: 31\n"
                        "max_clips: 1\n"
                    )
                    resp = await conn.prompt(
                        session_id=session.sessionId,
                        prompt=[acp.text_block(prompt_text)],
                    )
                    proc.terminate()
                    await proc.wait()
                    return resp, client.messages

            resp, messages = asyncio.run(_run_acp_clipbot())

            self.assertEqual(resp.stopReason, "end_turn")
            joined = "\n".join(messages)
            self.assertIn("Running Clip Bot pipeline...", joined)
            self.assertIn("Created 1 draft clip(s) (review required before publishing):", joined)

            saved = ClipBotPipeline(out_dir).store.list_drafts()
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].status, "draft")
            self.assertEqual(saved[0].layout_used, "speaker_crop")
            self.assertEqual(saved[0].caption_style, "sweep")
            self.assertTrue(saved[0].qa["passed"])
            probe = probe_media(saved[0].mp4_path)
            self.assertEqual((probe["width"], probe["height"]), (1080, 1920))

    def test_fastapi_route_handlers_and_handoff_409_guardrail(self) -> None:
        with tempfile.TemporaryDirectory(prefix="clipbot-api-") as td:
            out_dir = Path(td) / "api_out"
            with patch.dict(os.environ, {"CLIPBOT_OUTPUT_DIR": str(out_dir)}):
                html_resp = api.dashboard()
                self.assertEqual(html_resp.status_code, 200)
                self.assertIn("Clip Bot Studio", html_resp.body.decode("utf-8"))

                run_res = api.start_clipbot_run(
                    api.ClipBotRunIn(
                        source=str(self.mp4_src),
                        srt_path=str(self.srt_file),
                        min_seconds=20,
                        max_seconds=31,
                        max_clips=1,
                        layout="speaker_crop",
                        caption_style="pop",
                    ),
                    sync=True,
                )
                self.assertEqual(run_res["status"], "done")
                self.assertEqual(run_res["count"], 1)
                draft_id = run_res["draft_ids"][0]

                # Exercise default Annotated Query parameters on direct Python invocation
                listed = api.list_clipbot_drafts()
                self.assertEqual(len(listed["drafts"]), 1)
                self.assertEqual(listed["drafts"][0]["id"], draft_id)
                self.assertEqual(listed["drafts"][0]["status"], "draft")

                # Unapproved draft handoff MUST raise HTTP 409 Conflict
                with self.assertRaises(HTTPException) as ctx:
                    api.handoff_draft(
                        draft_id,
                        api.HandoffIn(target="webhook", webhook_url="http://127.0.0.1:9999/hook"),
                    )
                self.assertEqual(ctx.exception.status_code, 409)

                reviewed = api.review_draft(
                    draft_id,
                    api.ReviewIn(decision="approved", title="Approved via FastAPI"),
                )
                self.assertEqual(reviewed["status"], "approved")
                self.assertEqual(reviewed["title"], "Approved via FastAPI")

                wl = api.create_watchlist(
                    api.WatchlistIn(
                        name="Founder Cast Routine",
                        source_type="podcast_rss",
                        feed_url="https://example.com/podcast.xml",
                        interval_minutes=45,
                    )
                )
                self.assertEqual(wl["name"], "Founder Cast Routine")
                self.assertEqual(len(api.list_watchlists()["watchlists"]), 1)
                self.assertEqual(api.delete_watchlist(wl["id"]), {"deleted": wl["id"]})

    def test_mcp_server_tools_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory(prefix="clipbot-mcp-") as td:
            out_dir = Path(td) / "mcp_out"
            with patch.dict(os.environ, {"CLIPBOT_OUTPUT_DIR": str(out_dir)}):
                res = mcp_server.clipbot_run(
                    source=str(self.mp4_src),
                    min_seconds=20,
                    max_seconds=31,
                    max_clips=1,
                    layout="speaker_crop",
                    caption_style="boxed",
                    srt_path=str(self.srt_file),
                )
                self.assertEqual(res["count"], 1)
                draft = res["drafts"][0]
                draft_id = draft["id"]
                self.assertEqual(draft["status"], "draft")
                self.assertTrue(draft["qa"]["passed"])

                drafts_list = mcp_server.clipbot_list_drafts(status="draft")
                self.assertEqual(len(drafts_list["drafts"]), 1)

                approved = mcp_server.clipbot_review_draft(
                    draft_id=draft_id,
                    decision="approved",
                    title="MCP Approved Highlight",
                )
                self.assertEqual(approved["status"], "approved")
                self.assertEqual(approved["title"], "MCP Approved Highlight")
                self.assertEqual(len(mcp_server.clipbot_list_drafts(status="approved")["drafts"]), 1)

                added_wl = mcp_server.clipbot_manage_watchlist(
                    action="add",
                    name="MCP Podcast Scout",
                    source_type="podcast_rss",
                    feed_url="https://example.com/feed.xml",
                    interval_minutes=30,
                )
                self.assertEqual(added_wl["name"], "MCP Podcast Scout")
                listed_wl = mcp_server.clipbot_manage_watchlist(action="list")
                self.assertEqual(len(listed_wl["watchlists"]), 1)
                deleted_wl = mcp_server.clipbot_manage_watchlist(action="delete", watchlist_id=added_wl["id"])
                self.assertEqual(deleted_wl, {"deleted": True})
                self.assertEqual(len(mcp_server.clipbot_manage_watchlist(action="list")["watchlists"]), 0)


if __name__ == "__main__":
    unittest.main()
