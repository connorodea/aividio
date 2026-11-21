"""Opaque-box 4-tier E2E test suite for clip-machine (Features #1-#11 & #13).

Dual-runner compatible (`unittest` and `pytest`) using stdlib `unittest.TestCase`,
`tempfile`, `urllib.request`, `http.server`, `socket`, `subprocess`, and `sqlite3`.

Isolation guarantees:
  - Every test creates a dedicated `tempfile.TemporaryDirectory()` for `CLIPBOT_OUTPUT_DIR`
    and passes `--output-dir <tmp_dir>` to `clipbot_cli.py`.
  - Never touches `:8090` or `/Users/connorodea/developer/clip-machine/outputs/clipbot.db`.
  - Clears `OPENROUTER_API_KEY`, `VS_OPENROUTER_API_KEY`, `DEEPGRAM_API_KEY`, and
    `VS_DEEPGRAM_API_KEY` cleanly around every test.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import http.server
import importlib.util
import io
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import wave
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import uvicorn
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import api
import clipmaker
from clipbot import asr as clipbot_asr
from clipbot import handoff as clipbot_handoff
from clipbot import netguard as clipbot_netguard
from clipbot import pipeline as clipbot_pipeline
from clipbot import scout as clipbot_scout
from clipbot.captions import (
    _draw_caption_frame,
    _wrap_quote_header,
    build_caption_concat_track,
    build_srt,
    build_vtt,
    group_caption_pages,
    render_clip_mp4,
    shift_words,
)
from clipbot.handoff import HandoffError, handoff_to_notion, handoff_to_webhook
from clipbot.models import (
    ClipDraftRecord,
    MomentCandidate,
    PipelineRunRequest,
    TranscriptResult,
    ViralityScore,
    WatchlistRecord,
    WordToken,
)
from clipbot.moments import (
    derive_hashtags,
    derive_title_and_highlight,
    find_highlight_moments,
    score_virality,
    split_into_sentences,
)
from clipbot.netguard import SSRFError
from clipbot.pipeline import ClipBotPipeline
from clipbot.qa import verify_clip_qa
from clipbot.reframe import crop_box, detect_skin_peaks, plan_framing
from clipbot.scout import ScoutItem, parse_feed_xml, scout_feed
from clipbot.store import SCHEMA_VERSION, ClipBotStore

try:
    import acp

    HAS_ACP = True
except ImportError:
    acp = None  # type: ignore[assignment]
    HAS_ACP = False

CM_PYTHON = REPO_ROOT / ".venv" / "bin" / "python3"
FF_PYTHON = Path("/Volumes/GDriveODEA/worktrees/FilmFusion/feat-clip-bot-longform/.venv/bin/python")
LIVE_DB_PATH = (REPO_ROOT / "outputs" / "clipbot.db").resolve()

ISOLATED_ENV_KEYS = (
    "OPENROUTER_API_KEY",
    "VS_OPENROUTER_API_KEY",
    "DEEPGRAM_API_KEY",
    "VS_DEEPGRAM_API_KEY",
    "NOTION_API_KEY",
    "NOTION_DATABASE_ID",
    "CLIPBOT_WEBHOOK_URL",
    "CLIPBOT_WEBHOOK_SECRET",
    "CLIPBOT_OUTPUT_DIR",
    "CLIPBOT_API_TOKEN",
    "CLIPBOT_ALLOW_LOCAL_WEBHOOK",
    "CLIPBOT_ALLOWED_ORIGINS",
    "CLIPBOT_MEDIA_ROOT",
    "CLIPBOT_RATE_LIMIT_MUTATE",
    "CLIPBOT_RATE_LIMIT_READ",
    "CLIPBOT_RATE_LIMIT_WINDOW_S",
    "CLIPBOT_MAX_JOBS",
    "CLIPBOT_MAX_PENDING_JOBS",
    "CLIPBOT_MAX_WORKERS",
    "CLIPBOT_WHISPER_MODEL",
)


def _active_cm_python() -> str:
    if HAS_ACP:
        return sys.executable
    if CM_PYTHON.is_file():
        return str(CM_PYTHON)
    return sys.executable


def _active_mcp_python() -> str:
    try:
        import mcp.server

        if hasattr(mcp.server, "MCPServer"):
            return sys.executable
    except (ImportError, AttributeError):
        return str(CM_PYTHON) if CM_PYTHON.is_file() else sys.executable
    if CM_PYTHON.is_file():
        return str(CM_PYTHON)
    return sys.executable


def _extract_png_frame(mp4_path: str | Path, timestamp_s: float) -> Image.Image:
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


def _ffprobe_json(path: Path) -> dict:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return json.loads(proc.stdout)


def _assert_valid_9x16_mp4(testcase: unittest.TestCase, mp4_path: Path, expected_ms: int | None = None) -> dict:
    testcase.assertTrue(mp4_path.is_file(), f"MP4 missing: {mp4_path}")
    info = _ffprobe_json(mp4_path)
    streams = info.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    testcase.assertIsNotNone(v_stream, "Missing video stream")
    testcase.assertIsNotNone(a_stream, "Missing audio stream")
    assert v_stream is not None and a_stream is not None
    testcase.assertEqual(v_stream["codec_name"], "h264")
    testcase.assertEqual(int(v_stream["width"]), 1080)
    testcase.assertEqual(int(v_stream["height"]), 1920)
    testcase.assertEqual(v_stream["pix_fmt"], "yuv420p")
    testcase.assertEqual(a_stream["codec_name"], "aac")
    testcase.assertGreaterEqual(int(a_stream["sample_rate"]), 44100)
    dur_ms = round(float(info["format"]["duration"]) * 1000)
    if expected_ms is not None:
        testcase.assertLessEqual(abs(dur_ms - expected_ms), 1200)
    return info


def _assert_valid_sidecars(testcase: unittest.TestCase, srt_path: Path, vtt_path: Path, quote_text: str) -> None:
    testcase.assertTrue(srt_path.is_file(), f"SRT missing: {srt_path}")
    testcase.assertTrue(vtt_path.is_file(), f"VTT missing: {vtt_path}")
    srt = srt_path.read_text(encoding="utf-8")
    vtt = vtt_path.read_text(encoding="utf-8")
    testcase.assertRegex(
        srt,
        re.compile(r"^\d+\s*\r?\n\d{2}:\d{2}:\d{2},\d{3}\s*-->\s*\d{2}:\d{2}:\d{2},\d{3}", re.MULTILINE),
    )
    testcase.assertTrue(vtt.startswith("WEBVTT"))
    testcase.assertRegex(
        vtt,
        re.compile(r"^\d{2}:\d{2}:\d{2}\.\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}\.\d{3}", re.MULTILINE),
    )
    quote_tokens = [re.sub(r"\W+", "", w.lower()) for w in quote_text.split()]
    srt_text_lines = [
        ln.strip()
        for ln in srt.splitlines()
        if ln.strip() and not ln.strip().isdigit() and "-->" not in ln
    ]
    srt_tokens = [re.sub(r"\W+", "", w.lower()) for ln in srt_text_lines for w in ln.split()]
    testcase.assertTrue(srt_tokens, "Expected non-empty SRT caption words")
    for tok in srt_tokens:
        testcase.assertIn(tok, quote_tokens, f"Unexpected caption token {tok!r} not in quote")


def _synthesize_say_turns_wav(
    turns: list[tuple[str, str]],
    out_wav: Path,
    rate: int = 165,
    gap_s: float = 0.8,
) -> tuple[float, list[tuple[int, int, str]]]:
    spans: list[tuple[int, int, str]] = []
    gap_ms = round(gap_s * 1000)
    cursor_ms = 0
    with tempfile.TemporaryDirectory(prefix="cm-say-") as td:
        tmp = Path(td)
        sil = tmp / "sil.wav"
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-y", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", str(gap_s), "-c:a", "pcm_s16le", str(sil)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        concat_lines: list[str] = []
        for idx, (voice, text) in enumerate(turns):
            aiff = tmp / f"turn_{idx}.aiff"
            wav = tmp / f"turn_{idx}.wav"
            subprocess.run(["/usr/bin/say", "-v", voice, "-r", str(rate), "-o", str(aiff), text], check=True, timeout=60)
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-y", "-i", str(aiff), "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)],
                check=True,
                capture_output=True,
                timeout=30,
            )
            with wave.open(str(wav), "rb") as twf:
                dur_ms = round(twf.getnframes() * 1000 / float(twf.getframerate()))
            spans.append((cursor_ms, cursor_ms + dur_ms, text))
            cursor_ms += dur_ms
            concat_lines.append(f"file '{wav}'")
            if idx < len(turns) - 1:
                concat_lines.append(f"file '{sil}'")
                cursor_ms += gap_ms
        list_file = tmp / "concat.txt"
        list_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file), "-c", "copy", str(out_wav)],
            check=True,
            capture_output=True,
            timeout=60,
        )
    with wave.open(str(out_wav), "rb") as wf:
        return wf.getnframes() / float(wf.getframerate()), spans


def _spans_to_srt(spans: list[tuple[int, int, str]], speakers: list[int] | None = None) -> str:
    def _fmt(ms: int) -> str:
        h, rem = divmod(max(0, ms), 3_600_000)
        m, rem = divmod(rem, 60_000)
        s, millis = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{millis:03d}"

    blocks: list[str] = []
    for idx, (s_ms, e_ms, text) in enumerate(spans):
        prefix = f"[Speaker {speakers[idx]}]: " if speakers is not None else ""
        blocks.append(f"{idx + 1}\n{_fmt(s_ms)} --> {_fmt(e_ms)}\n{prefix}{text}\n")
    return "\n".join(blocks)


def _whisper_transcribe_via_float32_srt(wav_path: Path, model_size: str = "tiny.en") -> str:
    """Run real offline faster-whisper (via float32 PCM) and return a verbatim SRT string."""
    py_exe = sys.executable if importlib.util.find_spec("faster_whisper") else str(FF_PYTHON)
    script = """
import json, sys, wave
import numpy as np
from faster_whisper import WhisperModel

wav_path, model_size = sys.argv[1], sys.argv[2]
with wave.open(wav_path, "rb") as wf:
    pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0

model = WhisperModel(model_size, device="cpu", compute_type="int8", local_files_only=True)
segs, _ = model.transcribe(pcm, language="en", word_timestamps=True, vad_filter=True)

def fmt_ts(sec):
    ms = max(0, int(round(sec * 1000)))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, rem = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{rem:03d}"

blocks = []
for i, seg in enumerate(segs, 1):
    txt = (seg.text or "").strip()
    if txt:
        blocks.append(f"{i}\\n{fmt_ts(seg.start)} --> {fmt_ts(seg.end)}\\n{txt}\\n")
print("\\n".join(blocks))
"""
    env = {**os.environ, "HF_HUB_OFFLINE": "1"}
    proc = subprocess.run(
        [py_exe, "-c", script, str(wav_path), model_size],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    return proc.stdout


def _run_clipbot_faster_whisper(wav_path: Path, model_size: str = "tiny.en") -> dict:
    """Invoke clipbot.asr.transcribe_faster_whisper in-process or via FilmFusion venv."""
    if importlib.util.find_spec("faster_whisper") is not None:
        tr = clipbot_asr.transcribe_faster_whisper(wav_path, model_size=model_size)
        return tr.as_dict()
    if not FF_PYTHON.is_file():
        raise unittest.SkipTest("faster-whisper not available in active or FilmFusion venv")
    code = (
        "import json, sys; "
        "from pathlib import Path; "
        "from clipbot.asr import transcribe_faster_whisper; "
        "tr = transcribe_faster_whisper(Path(sys.argv[1]), model_size=sys.argv[2]); "
        "print(json.dumps(tr.as_dict()))"
    )
    env = _subprocess_isolated_env(
        Path(os.environ.get("CLIPBOT_OUTPUT_DIR", tempfile.gettempdir())),
        {"PYTHONPATH": str(REPO_ROOT), "HF_HUB_OFFLINE": "1"},
    )
    proc = subprocess.run(
        [str(FF_PYTHON), "-c", code, str(wav_path), model_size],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"clipbot.asr.transcribe_faster_whisper failed:\n{proc.stderr.strip()}")
    return json.loads(proc.stdout)


def _make_video_from_wav(
    wav_path: Path,
    out_mp4: Path,
    *,
    width: int = 1280,
    height: int = 720,
    boxes: list[tuple[int, int, int, int]] | None = None,
) -> Path:
    vf_parts = []
    for x, y, w, h in (boxes or []):
        vf_parts.append(f"drawbox=x={x}:y={y}:w={w}:h={h}:color=0xd2a082:t=fill")
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=0x101828:s={width}x{height}:r=24",
        "-i",
        str(wav_path),
    ]
    if vf_parts:
        cmd.extend(["-vf", ",".join(vf_parts)])
    cmd.extend(["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-shortest", str(out_mp4)])
    subprocess.run(cmd, check=True, capture_output=True, timeout=120)
    return out_mp4


def _make_silent_video(out_mp4: Path, duration_s: int = 24) -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=0x101828:s=1280x720:r=24:d={duration_s}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(out_mp4),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return out_mp4


def _make_two_pitch_wav(out_wav: Path, half_s: float = 12.0) -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=145:duration={half_s}:sample_rate=16000",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=16000:cl=mono:d=0.8",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=275:duration={half_s}:sample_rate=16000",
            "-filter_complex",
            "[0:a][1:a][2:a]concat=n=3:v=0:a=1,volume=0.35[aout]",
            "-map",
            "[aout]",
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return out_wav


def _make_words_from_sentences(sentences: list[tuple[str, int, int, int]]) -> TranscriptResult:
    """Build deterministic verbatim TranscriptResult from `(sentence_text, start_ms, end_ms, speaker)` tuples."""
    tokens: list[WordToken] = []
    speakers: set[int] = set()
    for text, s_ms, e_ms, spk in sentences:
        speakers.add(spk)
        parts = text.split()
        span = max(len(parts) * 50, e_ms - s_ms)
        step = span // max(1, len(parts))
        for idx, word in enumerate(parts):
            ws = s_ms + idx * step
            we = min(e_ms, ws + max(40, step - 10))
            if idx == len(parts) - 1:
                we = max(ws + 40, e_ms)
            tokens.append(WordToken(text=word, start_ms=ws, end_ms=we, speaker=spk))
    return TranscriptResult(words=tuple(tokens), language="en", provider="srt", speaker_count=len(speakers))


def _words_to_srt(words: tuple[WordToken, ...] | list[WordToken]) -> str:
    def _fmt(ms: int) -> str:
        h, rem = divmod(ms, 3_600_000)
        m, rem = divmod(rem, 60_000)
        s, millis = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{millis:03d}"

    # Group into 6-word cues preserving speaker breaks
    cues: list[list[WordToken]] = []
    cur: list[WordToken] = []
    for w in words:
        if cur and (w.speaker != cur[-1].speaker or len(cur) >= 6):
            cues.append(cur)
            cur = []
        cur.append(w)
    if cur:
        cues.append(cur)
    blocks = []
    for i, cue in enumerate(cues, 1):
        blocks.append(f"{i}\n{_fmt(cue[0].start_ms)} --> {_fmt(cue[-1].end_ms)}\n{' '.join(w.text for w in cue)}\n")
    return "\n".join(blocks)


class _CapturingACPClient:
    """Minimal ACP client (no base inheritance needed when HAS_ACP is False)."""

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


if HAS_ACP:
    class _ACPTestClient(_CapturingACPClient, acp.Client):  # type: ignore[misc]
        pass
else:
    _ACPTestClient = _CapturingACPClient  # type: ignore[misc, assignment]


def _subprocess_isolated_env(out_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for k in ISOLATED_ENV_KEYS:
        env.pop(k, None)
    env["CLIPBOT_OUTPUT_DIR"] = str(out_dir)
    if extra:
        env.update(extra)
    return env


@contextmanager
def _isolated_env(out_dir: Path, extra: dict[str, str] | None = None):
    saved = {k: os.environ.get(k) for k in set(ISOLATED_ENV_KEYS) | set(extra or {})}
    try:
        for k in ISOLATED_ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["CLIPBOT_OUTPUT_DIR"] = str(out_dir)
        if extra:
            os.environ.update(extra)
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextmanager
def _ephemeral_api_server(out_dir: Path, extra_env: dict[str, str] | None = None):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(api.app, host="127.0.0.1", port=port, log_level="error"))
    with _isolated_env(out_dir, extra_env):
        api._reset_runtime_state()
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{base_url}/healthz", timeout=1.0) as resp:
                    if resp.status == 200:
                        break
            except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError):
                time.sleep(0.05)
        else:
            server.should_exit = True
            thread.join(timeout=3)
            sock.close()
            api._reset_runtime_state()
            raise RuntimeError("ephemeral uvicorn server failed to become ready")
        try:
            yield base_url
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            sock.close()
            api._reset_runtime_state()


def _http_json_ex(
    url: str,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict, dict[str, str]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if body is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8")), {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"detail": raw}
        return exc.code, parsed, {k.lower(): v for k, v in exc.headers.items()}


def _http_json(
    url: str,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    st, payload, _ = _http_json_ex(url, method=method, body=body, headers=headers)
    return st, payload


def _http_bytes(url: str, headers: dict[str, str] | None = None) -> tuple[int, bytes, dict[str, str]]:
    req = urllib.request.Request(url, method="GET", headers=dict(headers or {}))
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), {k.lower(): v for k, v in exc.headers.items()}


@contextmanager
def _local_http_server(handler_cls: type[http.server.BaseHTTPRequestHandler]):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}", srv
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3)


class _Fixtures:
    tmp: tempfile.TemporaryDirectory[str] | None = None
    root: Path
    speech_2spk_wav: Path
    two_speaker_mp4: Path
    two_speaker_srt: Path
    two_speaker_whisper_srt: Path
    two_spk_trim_end_ms: int
    speech_solo_wav: Path
    solo_offcenter_mp4: Path
    solo_srt: Path
    solo_trim_end_ms: int
    long_multi_wav: Path
    long_multi_mp4: Path
    long_multi_srt: Path
    portrait_mp4: Path
    portrait_srt: Path
    silent_mp4: Path
    podcast_mp3: Path

    @classmethod
    def ensure_ready(cls) -> None:
        if cls.tmp is not None:
            return
        cls.tmp = tempfile.TemporaryDirectory(prefix="cm-e2e-fixtures-")
        cls.root = Path(cls.tmp.name)

        turns_2spk = [
            ("Samantha", "Why do ninety percent of founders fail on their very first product launch?"),
            ("Reed", "Because they build in secret for six months instead of talking to ten real customers today."),
            ("Samantha", "However, the truth is your fastest unfair advantage comes from shipping ugly prototypes every single week!"),
            ("Reed", "When you listen closely to paying users, retention compounds and growth becomes unstoppable."),
        ]
        cls.speech_2spk_wav = cls.root / "speech_2spk.wav"
        _, spans_2spk = _synthesize_say_turns_wav(turns_2spk, cls.speech_2spk_wav, rate=155, gap_s=0.8)
        cls.two_spk_trim_end_ms = spans_2spk[-2][1] + 50
        cls.two_speaker_mp4 = _make_video_from_wav(
            cls.speech_2spk_wav,
            cls.root / "two_speaker.mp4",
            width=1280,
            height=720,
            boxes=[(220, 140, 180, 240), (880, 140, 180, 240)],
        )
        cls.two_speaker_srt = cls.root / "two_speaker.srt"
        cls.two_speaker_srt.write_text(_spans_to_srt(spans_2spk, speakers=[0, 1, 0, 1]), encoding="utf-8")
        cls.two_speaker_whisper_srt = cls.root / "two_speaker_whisper.srt"
        cls.two_speaker_whisper_srt.write_text(
            _whisper_transcribe_via_float32_srt(cls.speech_2spk_wav, "tiny.en"),
            encoding="utf-8",
        )

        turns_solo = [
            ("Samantha", "How do great product teams ship reliable software faster than huge competitors?"),
            ("Samantha", "They keep every customer interview grounded in real behavior rather than vague opinions."),
            ("Samantha", "You must measure retention every week instead of celebrating vanity launch metrics."),
            ("Samantha", "Small focused engineering teams iterate twice as fast with clear weekly feedback."),
            ("Samantha", "Discipline in small iterations creates compounding trust across every release!"),
        ]
        cls.speech_solo_wav = cls.root / "speech_solo.wav"
        _, spans_solo = _synthesize_say_turns_wav(turns_solo, cls.speech_solo_wav, rate=155, gap_s=0.45)
        cls.solo_trim_end_ms = spans_solo[-2][1] + 50
        cls.solo_offcenter_mp4 = _make_video_from_wav(
            cls.speech_solo_wav,
            cls.root / "solo_offcenter.mp4",
            width=1280,
            height=720,
            boxes=[(280, 140, 200, 240)],
        )
        cls.solo_srt = cls.root / "solo_offcenter.srt"
        cls.solo_srt.write_text(_spans_to_srt(spans_solo), encoding="utf-8")

        turns_long = turns_2spk + [
            ("Samantha", "What is the biggest mistake teams make right after finding initial product traction?"),
            ("Reed", "They hire too fast and bury their best engineers inside endless status meetings."),
            ("Samantha", "Actually, small autonomous teams outship giant departments because feedback loops stay tiny."),
            ("Reed", "Protect maker focus every morning and your product quality will speak for itself!"),
        ]
        cls.long_multi_wav = cls.root / "long_multi.wav"
        _, spans_long = _synthesize_say_turns_wav(turns_long, cls.long_multi_wav, rate=150, gap_s=0.8)
        cls.long_multi_mp4 = _make_video_from_wav(
            cls.long_multi_wav,
            cls.root / "long_multi.mp4",
            width=1280,
            height=720,
            boxes=[(220, 140, 180, 240), (880, 140, 180, 240)],
        )
        cls.long_multi_srt = cls.root / "long_multi.srt"
        cls.long_multi_srt.write_text(_spans_to_srt(spans_long, speakers=[0, 1, 0, 1, 0, 1, 0, 1]), encoding="utf-8")

        cls.portrait_mp4 = _make_video_from_wav(
            cls.speech_solo_wav,
            cls.root / "portrait.mp4",
            width=720,
            height=1280,
            boxes=[(260, 220, 200, 260)],
        )
        cls.portrait_srt = cls.root / "portrait.srt"
        cls.portrait_srt.write_text(cls.solo_srt.read_text(encoding="utf-8"), encoding="utf-8")

        cls.silent_mp4 = _make_silent_video(cls.root / "silent.mp4", duration_s=24)

        cls.podcast_mp3 = cls.root / "podcast_audio.mp3"
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-y", "-i", str(cls.speech_2spk_wav), "-c:a", "libmp3lame", "-b:a", "128k", str(cls.podcast_mp3)],
            check=True,
            capture_output=True,
            timeout=60,
        )

    @classmethod
    def cleanup(cls) -> None:
        if cls.tmp is not None:
            cls.tmp.cleanup()
            cls.tmp = None


def setUpModule() -> None:
    _Fixtures.ensure_ready()


def tearDownModule() -> None:
    _Fixtures.cleanup()


class _BaseE2ETest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cm-e2e-test-")
        self.tmp_dir = Path(self._tmp.name)
        self.out_dir = self.tmp_dir / "out"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._env_ctx = _isolated_env(self.out_dir)
        self._env_ctx.__enter__()

    def tearDown(self) -> None:
        self._env_ctx.__exit__(None, None, None)
        self._tmp.cleanup()


# ==============================================================================
# TIER 1: ISOLATED HAPPY-PATH FEATURE COVERAGE (>=5 per area, >=60 total)
# ==============================================================================


class TestTier1Feature01ScoutXml(_BaseE2ETest):
    def test_t1_f01_parse_podcast_rss_20_enclosures(self) -> None:
        rss = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>Founder Show</title>
          <item><guid>ep-1</guid><title>Episode One</title><pubDate>Mon, 01 Jan 2026 00:00:00 GMT</pubDate><enclosure url="https://cdn.example.com/ep1.mp4" type="video/mp4"/></item>
          <item><guid>ep-2</guid><title>Episode Two</title><enclosure url="https://cdn.example.com/ep2.mp3" type="audio/mpeg"/></item>
        </channel></rss>"""
        items = parse_feed_xml(rss)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0], ScoutItem("ep-1", "Episode One", "https://cdn.example.com/ep1.mp4", "Mon, 01 Jan 2026 00:00:00 GMT"))
        self.assertEqual(items[1].url, "https://cdn.example.com/ep2.mp3")

    def test_t1_f01_parse_youtube_atom_feed(self) -> None:
        atom = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <id>yt:video:abc123</id>
            <yt:videoId>abc123</yt:videoId>
            <title>Building Fast</title>
            <link rel="alternate" href="https://www.youtube.com/watch?v=abc123"/>
            <published>2026-01-02T12:00:00+00:00</published>
          </entry>
        </feed>"""
        items = parse_feed_xml(atom)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].item_id, "abc123")
        self.assertEqual(items[0].title, "Building Fast")
        self.assertEqual(items[0].url, "https://www.youtube.com/watch?v=abc123")

    def test_t1_f01_parse_media_rss_content(self) -> None:
        media_rss = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
          <channel><title>Media Feed</title>
            <item>
              <guid>mrss-1</guid>
              <title>MRSS Episode</title>
              <media:content url="https://cdn.example.com/mrss1.mp4" type="video/mp4"/>
            </item>
          </channel>
        </rss>"""
        items = parse_feed_xml(media_rss)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].item_id, "mrss-1")
        self.assertEqual(items[0].url, "https://cdn.example.com/mrss1.mp4")

    def test_t1_f01_scout_feed_http_rss_bom_and_limit(self) -> None:
        rss_bytes = (
            "\ufeff<?xml version='1.0'?><rss version='2.0'><channel><title>Local</title>"
            + "".join(
                f"<item><guid>g{i}</guid><title>Ep {i}</title><enclosure url='https://cdn.example.com/{i}.mp4'/></item>"
                for i in range(5)
            )
            + "</channel></rss>"
        ).encode("utf-8")

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.end_headers()
                self.wfile.write(rss_bytes)

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(Handler) as (base_url, _):
            real_validate = clipbot_scout.validate_and_pin_url
            real_req = clipbot_scout.request_bytes

            def _allow_local_validate(url, *, allow_http=False, allow_loopback=False):
                return real_validate(url, allow_http=True, allow_loopback=url.startswith("http://127.0.0.1:"))

            def _allow_local_req(url, **kw):
                if url.startswith("http://127.0.0.1:"):
                    kw["allow_loopback"] = True
                return real_req(url, **kw)

            with patch.object(clipbot_scout, "validate_and_pin_url", side_effect=_allow_local_validate), patch.object(
                clipbot_scout, "request_bytes", side_effect=_allow_local_req
            ):
                items = scout_feed(f"{base_url}/feed.xml", source_type="podcast_rss", limit=2)
        self.assertEqual([it.item_id for it in items], ["g0", "g1"])

    def test_t1_f01_scout_feed_uc_channel_expansion(self) -> None:
        from clipbot.netguard import HTTPResponseData, PinnedTarget

        seen_urls: list[str] = []
        atom = b"""<?xml version="1.0"?><feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom"><entry><yt:videoId>v99</yt:videoId><title>Chan</title><link rel="alternate" href="https://www.youtube.com/watch?v=v99"/></entry></feed>"""

        def fake_validate(url, **_kw):
            seen_urls.append(url)
            return PinnedTarget(url, "https", "www.youtube.com", 443, "www.youtube.com", "/feeds/videos.xml", 2, ("93.184.216.34", 443), False)

        def fake_req(url, **_kw):
            return HTTPResponseData(status=200, headers={}, body=atom)

        with patch.object(clipbot_scout, "validate_and_pin_url", side_effect=fake_validate), patch.object(
            clipbot_scout, "request_bytes", side_effect=fake_req
        ):
            items = scout_feed("UC1234567890abcdef123456", source_type="youtube_channel", limit=3)
        self.assertEqual(seen_urls, ["https://www.youtube.com/feeds/videos.xml?channel_id=UC1234567890abcdef123456"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].item_id, "v99")


class TestTier1Feature02Watchlists(_BaseE2ETest):
    def test_t1_f02_watchlist_crud_lifecycle(self) -> None:
        store = ClipBotStore(self.out_dir / "clipbot.db")
        wl = WatchlistRecord(id="wl_crud", name="Daily Founders", source_type="podcast_rss", feed_url="https://example.com/rss.xml")
        saved = store.save_watchlist(wl)
        self.assertEqual(saved.status, "active")
        self.assertEqual(store.get_watchlist("wl_crud").name, "Daily Founders")
        self.assertEqual(len(store.list_watchlists()), 1)
        self.assertTrue(store.delete_watchlist("wl_crud"))
        self.assertIsNone(store.get_watchlist("wl_crud"))

    def test_t1_f02_poll_watchlist_creates_drafts_and_records_seen_ids(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        wl = pipe.store.save_watchlist(
            WatchlistRecord(
                id="wl_poll",
                name="Poll Show",
                source_type="podcast_rss",
                feed_url="https://example.com/feed.xml",
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
            )
        )
        tr = clipbot_asr.transcribe_from_srt(_Fixtures.two_speaker_srt.read_text(encoding="utf-8"))
        pipe._transcriber = lambda *_a, **_k: tr
        drafts = pipe.poll_watchlist(wl.id, scout_fn=lambda _u, _t, limit=3: [ScoutItem("ep-10", "Ep 10", str(_Fixtures.two_speaker_mp4))])
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0].status, "draft")
        reloaded = pipe.store.get_watchlist(wl.id)
        assert reloaded is not None
        self.assertEqual(reloaded.seen_ids, ["ep-10"])
        self.assertIsNotNone(reloaded.last_checked_at)
        self.assertIsNone(reloaded.last_error)

    def test_t1_f02_poll_watchlist_deduplicates_seen_episodes(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        wl = pipe.store.save_watchlist(
            WatchlistRecord(
                id="wl_dedup",
                name="Dedup Show",
                source_type="podcast_rss",
                feed_url="https://example.com/feed.xml",
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
            )
        )
        tr = clipbot_asr.transcribe_from_srt(_Fixtures.two_speaker_srt.read_text(encoding="utf-8"))
        pipe._transcriber = lambda *_a, **_k: tr
        def scout(_u, _t, limit=3):
            return [ScoutItem("ep-same", "Ep Same", str(_Fixtures.two_speaker_mp4))]
        first = pipe.poll_watchlist(wl.id, scout_fn=scout)
        second = pipe.poll_watchlist(wl.id, scout_fn=scout)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 0)
        self.assertEqual(len(pipe.store.list_drafts()), 1)

    def test_t1_f02_poll_due_watchlists_respects_status_and_interval(self) -> None:
        from datetime import UTC, datetime

        pipe = ClipBotPipeline(self.out_dir)
        pipe.store.save_watchlist(
            WatchlistRecord(id="wl_due", name="Due", source_type="podcast_rss", feed_url="https://example.com/a.xml", min_seconds=20, max_seconds=35, max_clips=1)
        )
        pipe.store.save_watchlist(
            WatchlistRecord(id="wl_paused", name="Paused", source_type="podcast_rss", feed_url="https://example.com/b.xml", status="paused")
        )
        pipe.store.save_watchlist(
            WatchlistRecord(
                id="wl_recent",
                name="Recent",
                source_type="podcast_rss",
                feed_url="https://example.com/c.xml",
                interval_minutes=60,
                last_checked_at=datetime.now(UTC).isoformat(),
            )
        )
        tr = clipbot_asr.transcribe_from_srt(_Fixtures.two_speaker_srt.read_text(encoding="utf-8"))
        pipe._transcriber = lambda *_a, **_k: tr
        summary = pipe.poll_due_watchlists(scout_fn=lambda _u, _t, limit=3: [ScoutItem("ep-due", "Due Ep", str(_Fixtures.two_speaker_mp4))])
        self.assertEqual(summary, {"polled": 1, "drafts_created": 1})

    def test_t1_f02_poll_watchlist_records_last_error_on_failure(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        wl = pipe.store.save_watchlist(
            WatchlistRecord(id="wl_err", name="Err Show", source_type="podcast_rss", feed_url="https://example.com/err.xml")
        )

        def boom(*_a, **_k):
            raise RuntimeError("feed upstream exploded")

        with self.assertRaises(RuntimeError):
            pipe.poll_watchlist(wl.id, scout_fn=boom)
        reloaded = pipe.store.get_watchlist(wl.id)
        assert reloaded is not None
        self.assertIsNotNone(reloaded.last_checked_at)
        self.assertIn("feed upstream exploded", reloaded.last_error or "")


class TestTier1Feature03DeepgramAsr(_BaseE2ETest):
    def test_t1_f03_transcribe_deepgram_local_http_server(self) -> None:
        captured: dict = {}

        class DGHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                ln = int(self.headers.get("Content-Length", "0"))
                captured["path"] = self.path
                captured["auth"] = self.headers.get("Authorization")
                captured["ctype"] = self.headers.get("Content-Type")
                captured["bytes"] = len(self.rfile.read(ln))
                resp = {
                    "results": {
                        "channels": [
                            {
                                "detected_language": "en",
                                "alternatives": [
                                    {
                                        "words": [
                                            {"word": "hello", "punctuated_word": "Hello", "start": 0.1, "end": 0.4, "speaker": 0},
                                            {"word": "world", "punctuated_word": "world!", "start": 0.45, "end": 0.9, "speaker": 1},
                                        ]
                                    }
                                ],
                            }
                        ]
                    }
                }
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(DGHandler) as (base_url, _):
            real_req = clipbot_asr.request_bytes

            def _local_dg(url, **kw):
                if url.startswith("http://127.0.0.1:"):
                    kw["allow_http"] = True
                    kw["allow_loopback"] = True
                return real_req(url, **kw)

            with patch.object(clipbot_asr, "DEEPGRAM_LISTEN_URL", f"{base_url}/v1/listen"), patch.object(
                clipbot_asr, "request_bytes", side_effect=_local_dg
            ):
                tr = clipbot_asr.transcribe_deepgram(_Fixtures.speech_2spk_wav, api_key="dg-test-key")
        self.assertEqual(captured["auth"], "Token dg-test-key")
        self.assertEqual(captured["ctype"], "audio/wav")
        self.assertGreater(captured["bytes"], 1000)
        q = urllib.parse.parse_qs(urllib.parse.urlparse(captured["path"]).query)
        self.assertEqual(q["model"], ["nova-3"])
        self.assertEqual(q["smart_format"], ["true"])
        self.assertEqual(q["punctuate"], ["true"])
        self.assertEqual(q["diarize"], ["true"])
        self.assertEqual(q["utterances"], ["true"])
        self.assertEqual(q["detect_language"], ["true"])
        self.assertEqual(tr.provider, "deepgram:nova-3")
        self.assertEqual(tr.speaker_count, 2)
        self.assertEqual([w.text for w in tr.words], ["Hello", "world!"])

    def test_t1_f03_deepgram_explicit_language_param(self) -> None:
        captured_qs: dict = {}

        class DGHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                ln = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(ln)
                captured_qs.update(urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"results": {"channels": [{"alternatives": [{"words": [{"word": "hola", "punctuated_word": "Hola.", "start": 0.1, "end": 0.5, "speaker": 0}]}]}]}}).encode())

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(DGHandler) as (base_url, _):
            real_req = clipbot_asr.request_bytes

            def _local_dg(url, **kw):
                if url.startswith("http://127.0.0.1:"):
                    kw["allow_http"] = True
                    kw["allow_loopback"] = True
                return real_req(url, **kw)

            with patch.object(clipbot_asr, "DEEPGRAM_LISTEN_URL", f"{base_url}/v1/listen"), patch.object(
                clipbot_asr, "request_bytes", side_effect=_local_dg
            ):
                tr = clipbot_asr.transcribe_deepgram(_Fixtures.speech_2spk_wav, api_key="dg-key", language="es")
        self.assertEqual(captured_qs["language"], ["es"])
        self.assertNotIn("detect_language", captured_qs)
        self.assertEqual(tr.language, "es")

    def test_t1_f03_parse_deepgram_speaker_remapping(self) -> None:
        payload = {
            "results": {
                "channels": [
                    {
                        "detected_language": "en",
                        "alternatives": [
                            {
                                "words": [
                                    {"word": "a", "start": 0.0, "end": 0.2, "speaker": 4},
                                    {"word": "b", "start": 0.3, "end": 0.5, "speaker": 9},
                                    {"word": "c", "start": 0.6, "end": 0.8, "speaker": 4},
                                    {"word": "d", "start": 0.9, "end": 1.1, "speaker": 2},
                                ]
                            }
                        ],
                    }
                ]
            }
        }
        tr = clipbot_asr.parse_deepgram_response(payload)
        self.assertEqual(tr.speaker_count, 3)
        self.assertEqual([w.speaker for w in tr.words], [0, 1, 0, 2])

    def test_t1_f03_parse_deepgram_prefers_punctuated_word(self) -> None:
        payload = {
            "results": {
                "channels": [
                    {
                        "alternatives": [
                            {
                                "words": [
                                    {"word": "why", "punctuated_word": "Why,", "start": 0.0, "end": 0.3, "speaker": 0},
                                    {"word": "now", "start": 0.35, "end": 0.6, "speaker": 0},
                                ]
                            }
                        ]
                    }
                ]
            }
        }
        tr = clipbot_asr.parse_deepgram_response(payload)
        self.assertEqual([w.text for w in tr.words], ["Why,", "now"])

    def test_t1_f03_transcribe_media_deepgram_provider(self) -> None:
        class DGHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                ln = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(ln)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"results": {"channels": [{"detected_language": "en", "alternatives": [{"words": [{"word": "ship", "punctuated_word": "Ship.", "start": 0.2, "end": 0.7, "speaker": 0}]}]}]}}).encode())

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(DGHandler) as (base_url, _):
            real_req = clipbot_asr.request_bytes

            def _local_dg(url, **kw):
                if url.startswith("http://127.0.0.1:"):
                    kw["allow_http"] = True
                    kw["allow_loopback"] = True
                return real_req(url, **kw)

            with patch.object(clipbot_asr, "DEEPGRAM_LISTEN_URL", f"{base_url}/v1/listen"), patch.object(
                clipbot_asr, "request_bytes", side_effect=_local_dg
            ):
                tr = clipbot_asr.transcribe_media(
                    _Fixtures.two_speaker_mp4,
                    self.tmp_dir / "asr_work",
                    provider="deepgram",
                    deepgram_api_key="dg-e2e",
                )
        self.assertEqual(tr.provider, "deepgram:nova-3")
        self.assertEqual(tr.words[0].text, "Ship.")


class TestTier1Feature04FasterWhisperDiarizer(_BaseE2ETest):
    def test_t1_f04_extract_wav_16k_format(self) -> None:
        wav = clipbot_asr.extract_wav_16k(_Fixtures.two_speaker_mp4, self.tmp_dir / "out16k.wav")
        self.assertTrue(wav.is_file())
        with wave.open(str(wav), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getframerate(), 16_000)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertGreater(wf.getnframes(), 16_000 * 15)

    def test_t1_f04_diarize_wav_16k_two_synthetic_pitches(self) -> None:
        wav = _make_two_pitch_wav(self.tmp_dir / "two_pitch.wav", half_s=4.0)
        words = [
            WordToken("first", 200, 1000, 0),
            WordToken("host", 1100, 2200, 0),
            WordToken("guest", 5200, 6200, 0),
            WordToken("reply", 6300, 7400, 0),
        ]
        labels = clipbot_asr.diarize_wav_16k(wav, words)
        self.assertEqual(len(labels), 4)
        self.assertEqual(labels[0], labels[1])
        self.assertEqual(labels[2], labels[3])
        self.assertNotEqual(labels[0], labels[2])

    def test_t1_f04_diarize_wav_16k_real_say_two_speakers(self) -> None:
        tr = clipbot_asr.transcribe_from_srt(
            _Fixtures.two_speaker_whisper_srt.read_text(encoding="utf-8"),
            wav_path=_Fixtures.speech_2spk_wav,
        )
        self.assertGreaterEqual(tr.speaker_count, 2)
        self.assertEqual(sorted({w.speaker for w in tr.words})[:2], [0, 1])

    def test_t1_f04_transcribe_faster_whisper_real_speech(self) -> None:
        res = _run_clipbot_faster_whisper(_Fixtures.speech_2spk_wav, model_size="tiny.en")
        self.assertEqual(res["provider"], "faster-whisper:tiny.en")
        self.assertGreater(len(res["words"]), 30)
        self.assertGreaterEqual(res["speaker_count"], 2)

    def test_t1_f04_auto_asr_selects_faster_whisper_without_deepgram_key(self) -> None:
        if importlib.util.find_spec("faster_whisper") is not None:
            with _isolated_env(self.out_dir, {"CLIPBOT_WHISPER_MODEL": "tiny.en", "HF_HUB_OFFLINE": "1"}):
                tr = clipbot_asr.transcribe_media(_Fixtures.two_speaker_mp4, self.tmp_dir / "auto_fw", provider="auto")
            self.assertEqual(tr.provider, "faster-whisper:tiny.en")
            return
        code = (
            "import json, sys; "
            "from pathlib import Path; "
            "from clipbot.asr import transcribe_media; "
            "tr = transcribe_media(Path(sys.argv[1]), Path(sys.argv[2]), provider='auto'); "
            "print(json.dumps(tr.as_dict()))"
        )
        env = _subprocess_isolated_env(
            self.out_dir,
            {
                "PYTHONPATH": str(REPO_ROOT),
                "HF_HUB_OFFLINE": "1",
                "CLIPBOT_WHISPER_MODEL": "tiny.en",
            },
        )
        proc = subprocess.run(
            [str(FF_PYTHON), "-c", code, str(_Fixtures.two_speaker_mp4), str(self.tmp_dir / "auto_fw")],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"auto faster-whisper failed:\n{proc.stderr.strip()}")
        res = json.loads(proc.stdout)
        self.assertEqual(res["provider"], "faster-whisper:tiny.en")


class TestTier1Feature05SrtIngestion(_BaseE2ETest):
    def test_t1_f05_transcribe_from_srt_basic_cues(self) -> None:
        srt = "1\n00:00:01,000 --> 00:00:03,000\nBuild fast products.\n"
        tr = clipbot_asr.transcribe_from_srt(srt)
        self.assertEqual(tr.provider, "srt")
        self.assertEqual([w.text for w in tr.words], ["Build", "fast", "products."])
        self.assertEqual(tr.words[0].start_ms, 1000)
        self.assertEqual(tr.words[-1].end_ms, 3000)

    def test_t1_f05_transcribe_from_srt_dot_ms_and_bom(self) -> None:
        srt = "\ufeff1\n00:00:02.250 --> 00:00:04.750\nLaunch ugly prototypes.\n"
        tr = clipbot_asr.transcribe_from_srt(srt)
        self.assertEqual(len(tr.words), 3)
        self.assertEqual(tr.words[0].start_ms, 2250)
        self.assertEqual(tr.words[-1].end_ms, 4750)

    def test_t1_f05_transcribe_from_srt_speaker_tags_formats(self) -> None:
        srt = (
            "1\n00:00:00,000 --> 00:00:02,000\n[Speaker 4]: First speaker.\n\n"
            "2\n00:00:02,500 --> 00:00:04,500\nSPEAKER_09: Second speaker.\n\n"
            "3\n00:00:05,000 --> 00:00:07,000\nSpeaker 4: Back again.\n"
        )
        tr = clipbot_asr.transcribe_from_srt(srt)
        self.assertEqual(tr.speaker_count, 2)
        self.assertEqual([w.speaker for w in tr.words], [0, 0, 1, 1, 0, 0])

    def test_t1_f05_transcribe_from_srt_diarizes_untagged_via_wav(self) -> None:
        untagged = re.sub(r"\[Speaker \d+\]:\s*", "", _Fixtures.two_speaker_srt.read_text(encoding="utf-8"))
        tr = clipbot_asr.transcribe_from_srt(untagged, wav_path=_Fixtures.speech_2spk_wav)
        self.assertGreaterEqual(tr.speaker_count, 2)

    def test_t1_f05_transcribe_media_sidecar_srt_provider(self) -> None:
        local_mp4 = self.tmp_dir / "clip_input.mp4"
        local_srt = self.tmp_dir / "clip_input.srt"
        local_mp4.write_bytes(_Fixtures.two_speaker_mp4.read_bytes())
        local_srt.write_text(_Fixtures.two_speaker_srt.read_text(encoding="utf-8"), encoding="utf-8")
        tr = clipbot_asr.transcribe_media(local_mp4, self.tmp_dir / "srt_work", provider="srt")
        self.assertEqual(tr.provider, "srt")
        self.assertGreater(len(tr.words), 20)


class TestTier1Feature06MomentDiscovery(_BaseE2ETest):
    def test_t1_f06_find_highlights_20_90s_sentence_aligned(self) -> None:
        tr = clipbot_asr.transcribe_from_srt(_Fixtures.two_speaker_srt.read_text(encoding="utf-8"))
        moments = find_highlight_moments(tr, min_seconds=20, max_seconds=90, max_clips=3)
        self.assertEqual(len(moments), 1)
        m = moments[0]
        self.assertGreaterEqual(m.duration_ms, 20_000)
        self.assertLessEqual(m.duration_ms, 90_000)
        self.assertTrue(m.quote_text.endswith((".", "?", "!")))

    def test_t1_f06_non_overlapping_multi_clip_chronological(self) -> None:
        tr = clipbot_asr.transcribe_from_srt(_Fixtures.long_multi_srt.read_text(encoding="utf-8"))
        moments = find_highlight_moments(tr, min_seconds=20, max_seconds=32, max_clips=2)
        self.assertEqual(len(moments), 2)
        self.assertLessEqual(moments[0].end_ms, moments[1].start_ms)

    def test_t1_f06_verbatim_words_and_quote_text_exact_slice(self) -> None:
        tr = clipbot_asr.transcribe_from_srt(_Fixtures.two_speaker_srt.read_text(encoding="utf-8"))
        moments = find_highlight_moments(tr, min_seconds=20, max_seconds=90, max_clips=1)
        m = moments[0]
        slice_words = [w for w in tr.words if w.start_ms >= m.start_ms and w.end_ms <= m.end_ms]
        self.assertEqual(list(m.words), slice_words)
        self.assertEqual(m.quote_text, " ".join(w.text for w in slice_words))

    def test_t1_f06_virality_scoring_hooks_questions_numbers(self) -> None:
        hooked = score_virality(
            "Why do 90 percent of founders fail? Because you wait too long! Actually speed wins.",
            2.5,
            clean_start=True,
            clean_end=True,
        )
        flat = score_virality(
            "The system processes items in a sequential manner during normal operation.",
            2.5,
            clean_start=True,
            clean_end=True,
        )
        self.assertGreater(hooked.hook_strength, flat.hook_strength)
        self.assertGreater(hooked.total, flat.total)
        self.assertTrue(0 <= hooked.total <= 100)

    def test_t1_f06_derive_title_highlight_and_hashtags(self) -> None:
        title, hl = derive_title_and_highlight("Why do founders ignore customer retention? Build daily habits.")
        tags = derive_hashtags("Founders obsession with retention creates unstoppable growth.", "#Shorts")
        self.assertTrue(title.startswith("Why do founders"))
        self.assertIsNotNone(hl)
        self.assertIn("#Shorts", tags)
        self.assertLessEqual(len(tags.split()), 4)


class TestTier1Feature07Reframe9x16(_BaseE2ETest):
    def test_t1_f07_detect_skin_peaks_dual_and_solo(self) -> None:
        dual = _extract_png_frame(_Fixtures.two_speaker_mp4, 1.0)
        peaks = detect_skin_peaks(dual)
        self.assertEqual(len(peaks), 2)
        self.assertLess(peaks[0], 0.35)
        self.assertGreater(peaks[1], 0.65)

        solo = _extract_png_frame(_Fixtures.solo_offcenter_mp4, 1.0)
        solo_peaks = detect_skin_peaks(solo)
        self.assertEqual(len(solo_peaks), 1)
        self.assertLess(solo_peaks[0], 0.40)

    def test_t1_f07_plan_framing_auto_split_screen_for_two_speakers(self) -> None:
        fp = plan_framing(_Fixtures.two_speaker_mp4, 0, 22_000, 1280, 720, requested="auto", speaker_count=2)
        self.assertEqual(fp.mode, "split_screen")
        self.assertIsNotNone(fp.secondary_center_x)

    def test_t1_f07_plan_framing_auto_speaker_crop_for_solo(self) -> None:
        fp = plan_framing(_Fixtures.solo_offcenter_mp4, 0, 22_000, 1280, 720, requested="auto", speaker_count=1)
        self.assertEqual(fp.mode, "speaker_crop")
        self.assertLess(fp.primary_center_x, 0.40)

    def test_t1_f07_render_split_screen_and_speaker_crop_ffprobe(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        d_split = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.two_speaker_mp4),
                srt_path=str(_Fixtures.two_speaker_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="split_screen",
                caption_style="pop",
            )
        )[0]
        self.assertEqual(d_split.layout_used, "split_screen")
        _assert_valid_9x16_mp4(self, Path(d_split.mp4_path), d_split.duration_ms)

        d_crop = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.solo_offcenter_mp4),
                srt_path=str(_Fixtures.solo_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
                caption_style="highlight",
            )
        )[0]
        self.assertEqual(d_crop.layout_used, "speaker_crop")
        _assert_valid_9x16_mp4(self, Path(d_crop.mp4_path), d_crop.duration_ms)

    def test_t1_f07_render_quote_card_pixel_regions(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        draft = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.two_speaker_mp4),
                srt_path=str(_Fixtures.two_speaker_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="quote_card",
                caption_style="highlight",
            )
        )[0]
        self.assertEqual(draft.layout_used, "quote_card")
        _assert_valid_9x16_mp4(self, Path(draft.mp4_path), draft.duration_ms)
        frame = _extract_png_frame(draft.mp4_path, 0.8)
        blue_px = sum(1 for r, g, b in _rgb_pixels(frame.crop((80, 30, 1000, 90))) if b > 150 and b > r + 40)
        bright_quote = sum(1 for r, g, b in _rgb_pixels(frame.crop((60, 115, 1020, 380))) if r > 180 and g > 170)
        video_px = sum(1 for r, g, b in _rgb_pixels(frame.crop((100, 560, 980, 1080))) if (r + g + b) > 35)
        self.assertGreater(blue_px, 120)
        self.assertGreater(bright_quote, 300)
        self.assertGreater(video_px, 40_000)


class TestTier1Feature08WordCaptionsAndSidecars(_BaseE2ETest):
    def test_t1_f08_all_four_caption_styles_render_and_animate(self) -> None:
        page = [
            WordToken("Why", 100, 400, 0),
            WordToken("do", 450, 700, 0),
            WordToken("founders", 750, 1200, 0),
        ]
        for style in ("pop", "highlight", "boxed", "sweep"):
            f0 = _draw_caption_frame(page, 0, style, "speaker_crop")  # type: ignore[arg-type]
            f2 = _draw_caption_frame(page, 2, style, "speaker_crop")  # type: ignore[arg-type]
            self.assertEqual(f0.size, (1080, 1920))
            self.assertNotEqual(_rgb_pixels(f0.crop((80, 1150, 1000, 1450))), _rgb_pixels(f2.crop((80, 1150, 1000, 1450))))

    def test_t1_f08_shift_words_and_group_caption_pages(self) -> None:
        words = [
            WordToken("Hello", 1000, 1300, 0),
            WordToken("world!", 1350, 1700, 0),
            WordToken("Next", 1800, 2100, 1),
            WordToken("idea", 2150, 2500, 1),
            WordToken("pause", 3300, 3600, 1),
        ]
        shifted = shift_words(words, 1000, 4000)
        self.assertEqual(shifted[0].start_ms, 0)
        pages = group_caption_pages(shifted, words_per_page=4)
        self.assertEqual([[w.text for w in p] for p in pages], [["Hello", "world!"], ["Next", "idea"], ["pause"]])

    def test_t1_f08_srt_and_vtt_sidecars_valid_format(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        draft = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.two_speaker_mp4),
                srt_path=str(_Fixtures.two_speaker_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
                caption_style="boxed",
            )
        )[0]
        _assert_valid_sidecars(self, Path(draft.srt_path), Path(draft.vtt_path), draft.quote_text)

    def test_t1_f08_no_leftover_partial_mp4(self) -> None:
        out_mp4 = self.out_dir / "render_clean.mp4"
        words = [WordToken("Clean", 0, 500, 0), WordToken("render.", 550, 1200, 0)]
        render_clip_mp4(
            _Fixtures.solo_offcenter_mp4,
            0,
            2000,
            1280,
            720,
            words,
            plan_framing(_Fixtures.solo_offcenter_mp4, 0, 2000, 1280, 720, requested="quote_card"),
            "pop",
            out_mp4,
            self.tmp_dir / "work",
            ("#Tags", "Clean render.", "Clean"),
        )
        self.assertTrue(out_mp4.is_file())
        self.assertFalse(out_mp4.with_suffix(".partial.mp4").exists())

    def test_t1_f08_draw_caption_frame_rgba_dimensions(self) -> None:
        page = [WordToken("Testing", 0, 300, 0), WordToken("captions.", 320, 700, 0)]
        img = _draw_caption_frame(page, 1, "sweep", "quote_card", ("#Tags", "Testing captions.", "Testing"))
        self.assertEqual(img.mode, "RGBA")
        self.assertEqual(img.size, (1080, 1920))


class TestTier1Feature09QaGuardrails(_BaseE2ETest):
    def test_t1_f09_qa_passes_valid_rendered_clip(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        draft = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.two_speaker_mp4),
                srt_path=str(_Fixtures.two_speaker_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
            )
        )[0]
        for key in ("passed", "duration_ok", "sentence_bounds_ok", "verbatim_grounded", "speakers_grounded", "timestamps_monotonic", "media_valid", "draft_only"):
            self.assertTrue(draft.qa[key], f"QA flag {key} failed: {draft.qa}")

    def test_t1_f09_qa_rejects_hallucinated_quote_or_words(self) -> None:
        tr = _make_words_from_sentences([("Real sentence one.", 0, 11_000, 0), ("Real sentence two.", 11_200, 22_000, 0)])
        mp4 = self.out_dir / "fake_check.mp4"
        render_clip_mp4(
            _Fixtures.solo_offcenter_mp4,
            0,
            22_000,
            1280,
            720,
            tr.words,
            plan_framing(_Fixtures.solo_offcenter_mp4, 0, 22_000, 1280, 720, requested="quote_card"),
            "pop",
            mp4,
            self.tmp_dir / "w",
            ("#T", "Real sentence one.", None),
        )
        cand = MomentCandidate(
            start_ms=0,
            end_ms=22_000,
            title="Invented",
            quote_text="Invented hallucinated quote.",
            words=tr.words,
            speakers=(0,),
            score=50.0,
            reasons=(),
            virality=ViralityScore(50, 50, 50, 50, 50),
        )
        qa = verify_clip_qa(cand, tr, mp4, 20, 30, is_draft=True)
        self.assertFalse(qa.passed)
        self.assertFalse(qa.verbatim_grounded)

    def test_t1_f09_qa_rejects_hallucinated_speaker_id(self) -> None:
        tr = _make_words_from_sentences([("First part.", 0, 10_000, 0), ("Second part.", 10_500, 21_000, 0)])
        mp4 = self.out_dir / "spk_check.mp4"
        render_clip_mp4(
            _Fixtures.solo_offcenter_mp4,
            0,
            21_000,
            1280,
            720,
            tr.words,
            plan_framing(_Fixtures.solo_offcenter_mp4, 0, 21_000, 1280, 720, requested="quote_card"),
            "pop",
            mp4,
            self.tmp_dir / "w",
            ("#T", "First part.", None),
        )
        cand = MomentCandidate(
            start_ms=0,
            end_ms=21_000,
            title="First part",
            quote_text="First part. Second part.",
            words=tr.words,
            speakers=(0, 99),
            score=50.0,
            reasons=(),
            virality=ViralityScore(50, 50, 50, 50, 50),
        )
        qa = verify_clip_qa(cand, tr, mp4, 20, 30, is_draft=True)
        self.assertFalse(qa.passed)
        self.assertFalse(qa.speakers_grounded)

    def test_t1_f09_qa_rejects_non_draft_status(self) -> None:
        tr = _make_words_from_sentences([("First part.", 0, 10_000, 0), ("Second part.", 10_500, 21_000, 0)])
        mp4 = self.out_dir / "draft_check.mp4"
        render_clip_mp4(
            _Fixtures.solo_offcenter_mp4,
            0,
            21_000,
            1280,
            720,
            tr.words,
            plan_framing(_Fixtures.solo_offcenter_mp4, 0, 21_000, 1280, 720, requested="quote_card"),
            "pop",
            mp4,
            self.tmp_dir / "w",
            ("#T", "First part.", None),
        )
        cand = MomentCandidate(
            start_ms=0,
            end_ms=21_000,
            title="First part",
            quote_text="First part. Second part.",
            words=tr.words,
            speakers=(0,),
            score=50.0,
            reasons=(),
            virality=ViralityScore(50, 50, 50, 50, 50),
        )
        qa = verify_clip_qa(cand, tr, mp4, 20, 30, is_draft=False)
        self.assertFalse(qa.passed)
        self.assertFalse(qa.draft_only)

    def test_t1_f09_pipeline_preserves_source_and_creates_drafts_only(self) -> None:
        src_copy = self.tmp_dir / "source_orig.mp4"
        src_copy.write_bytes(_Fixtures.solo_offcenter_mp4.read_bytes())
        before_hash = hashlib.sha256(src_copy.read_bytes()).hexdigest()
        pipe = ClipBotPipeline(self.out_dir)
        drafts = pipe.run(
            PipelineRunRequest(
                source=str(src_copy),
                srt_path=str(_Fixtures.solo_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
            )
        )
        self.assertTrue(src_copy.is_file())
        self.assertEqual(hashlib.sha256(src_copy.read_bytes()).hexdigest(), before_hash)
        self.assertTrue(all(d.status == "draft" for d in drafts))


class TestTier1Feature10ReviewTrimHandoff(_BaseE2ETest):
    def test_t1_f10_review_draft_approve_reject_and_retitle(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        d = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.solo_offcenter_mp4),
                srt_path=str(_Fixtures.solo_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
            )
        )[0]
        r1 = pipe.review_draft(d.id, "approved", title="Custom Title")
        self.assertEqual(r1.status, "approved")
        self.assertEqual(r1.title, "Custom Title")
        r2 = pipe.review_draft(d.id, "rejected")
        self.assertEqual(r2.status, "rejected")
        r3 = pipe.review_draft(d.id, "draft")
        self.assertEqual(r3.status, "draft")

    def test_t1_f10_trim_draft_verbatim_rerender_and_resets_to_draft(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        d = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.solo_offcenter_mp4),
                srt_path=str(_Fixtures.solo_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
            )
        )[0]
        pipe.review_draft(d.id, "approved")
        trimmed = pipe.trim_draft(d.id, start_ms=0, end_ms=_Fixtures.solo_trim_end_ms, layout="quote_card", caption_style="sweep")
        self.assertEqual(trimmed.status, "draft")
        self.assertEqual(trimmed.layout_used, "quote_card")
        self.assertEqual(trimmed.caption_style, "sweep")
        self.assertLessEqual(trimmed.end_ms, _Fixtures.solo_trim_end_ms)
        self.assertTrue(trimmed.qa["passed"], f"Trim QA failed: {trimmed.qa}")

    def test_t1_f10_handoff_webhook_hmac_signature_and_draft_mode(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        d = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.solo_offcenter_mp4),
                srt_path=str(_Fixtures.solo_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
            )
        )[0]
        pipe.review_draft(d.id, "approved")
        received: dict = {}

        class Hook(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                ln = int(self.headers.get("Content-Length", "0"))
                received["raw"] = self.rfile.read(ln)
                received["sig"] = self.headers.get("X-ClipBot-Signature")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(Hook) as (base_url, _), _isolated_env(
            self.out_dir, {"CLIPBOT_WEBHOOK_SECRET": "hmac-secret-1"}
        ):
            receipt = pipe.handoff_draft(d.id, target="webhook", webhook_url=f"{base_url}/hook", publish_mode="draft")
        self.assertTrue(receipt.ok)
        expected = "sha256=" + hmac.new(b"hmac-secret-1", received["raw"], hashlib.sha256).hexdigest()
        self.assertEqual(received["sig"], expected)
        body = json.loads(received["raw"].decode("utf-8"))
        self.assertFalse(body["auto_publish"])
        self.assertEqual(body["publish_mode"], "draft")
        self.assertEqual(pipe.store.get_draft(d.id).status, "handed_off")

    def test_t1_f10_handoff_notion_payload_and_receipt(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        d = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.solo_offcenter_mp4),
                srt_path=str(_Fixtures.solo_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
            )
        )[0]
        approved = pipe.review_draft(d.id, "approved")
        captured: dict = {}

        class NotionHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                ln = int(self.headers.get("Content-Length", "0"))
                captured["auth"] = self.headers.get("Authorization")
                captured["version"] = self.headers.get("Notion-Version")
                captured["body"] = json.loads(self.rfile.read(ln).decode("utf-8"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"id": "notion-page-42"}).encode("utf-8"))

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(NotionHandler) as (base_url, _):
            real_req = clipbot_handoff.request_bytes

            def _redirect_notion(url, **kw):
                if url.startswith("https://api.notion.com/"):
                    url = f"{base_url}/v1/pages"
                    kw["allow_http"] = True
                    kw["allow_loopback"] = True
                return real_req(url, **kw)

            with patch.object(clipbot_handoff, "request_bytes", side_effect=_redirect_notion):
                receipt = handoff_to_notion(approved, database_id="db-999", notion_token="secret_tok", publish_mode="draft")

        self.assertTrue(receipt.ok)
        self.assertEqual(receipt.target, "notion")
        self.assertEqual(receipt.external_id, "notion-page-42")
        self.assertEqual(captured["auth"], "Bearer secret_tok")
        self.assertEqual(captured["version"], "2022-06-28")
        self.assertEqual(captured["body"]["parent"]["database_id"], "db-999")

    def test_t1_f10_handoff_receipt_persisted_on_draft(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        d = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.solo_offcenter_mp4),
                srt_path=str(_Fixtures.solo_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
            )
        )[0]
        pipe.review_draft(d.id, "approved")

        class Hook(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(202)
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(Hook) as (base_url, _):
            pipe.handoff_draft(d.id, target="webhook", webhook_url=f"{base_url}/hook")
        persisted = pipe.store.get_draft(d.id)
        assert persisted is not None and persisted.handoff is not None
        self.assertTrue(persisted.handoff["ok"])
        self.assertEqual(persisted.handoff["target"], "webhook")


class TestTier1Feature11StorePersistence(_BaseE2ETest):
    @staticmethod
    def _sample_draft(draft_id: str = "d1", run_id: str = "r1", status: str = "draft") -> ClipDraftRecord:
        return ClipDraftRecord(
            id=draft_id,
            run_id=run_id,
            source="/tmp/a.mp4",
            source_title="Source A",
            clip_index=1,
            status=status,  # type: ignore[arg-type]
            title="Title",
            quote_text="Quote text.",
            hashtags="#Test",
            start_ms=0,
            end_ms=21_000,
            duration_ms=21_000,
            speakers=[0, 1],
            asr_provider="srt",
            layout_used="split_screen",
            caption_style="pop",
            virality={"total": 80},
            qa={"passed": True},
            mp4_path="/tmp/a_out.mp4",
            srt_path="/tmp/a_out.srt",
            vtt_path="/tmp/a_out.vtt",
            words=[{"text": "Quote", "start_ms": 0, "end_ms": 500, "speaker": 0}],
        )

    def test_t1_f11_sqlite_schema_tables_and_index_created(self) -> None:
        db_file = self.out_dir / "clipbot.db"
        ClipBotStore(db_file)
        with sqlite3.connect(str(db_file)) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertTrue({"clip_drafts", "watchlists"}.issubset(tables))
        self.assertIn("ix_clip_drafts_status", indexes)

    def test_t1_f11_draft_roundtrip_and_filtering(self) -> None:
        store = ClipBotStore(self.out_dir / "clipbot.db")
        store.save_draft(self._sample_draft("d1", "r1", "draft"))
        store.save_draft(self._sample_draft("d2", "r1", "approved"))
        store.save_draft(self._sample_draft("d3", "r2", "approved"))
        self.assertEqual([d.id for d in store.list_drafts(status="approved", run_id="r2")], ["d3"])
        got = store.get_draft("d1")
        assert got is not None
        self.assertEqual(got.speakers, [0, 1])
        self.assertEqual(got.qa, {"passed": True})

    def test_t1_f11_draft_upsert_preserves_created_at_updates_updated_at(self) -> None:
        store = ClipBotStore(self.out_dir / "clipbot.db")
        d = store.save_draft(self._sample_draft("d_up"))
        created = d.created_at
        time.sleep(0.01)
        d.title = "Updated Title"
        d2 = store.save_draft(d)
        self.assertEqual(d2.created_at, created)
        self.assertNotEqual(d2.updated_at, "")
        self.assertGreaterEqual(d2.updated_at, created)

    def test_t1_f11_watchlist_roundtrip_and_delete(self) -> None:
        store = ClipBotStore(self.out_dir / "clipbot.db")
        wl = WatchlistRecord(id="w1", name="Show", source_type="podcast_rss", feed_url="https://example.com/r.xml", seen_ids=["e1", "e2"])
        store.save_watchlist(wl)
        got = store.get_watchlist("w1")
        assert got is not None
        self.assertEqual(got.seen_ids, ["e1", "e2"])
        self.assertTrue(store.delete_watchlist("w1"))
        self.assertFalse(store.delete_watchlist("w1"))

    def test_t1_f11_isolated_db_per_output_dir(self) -> None:
        s1 = ClipBotStore(self.out_dir / "a" / "clipbot.db")
        s2 = ClipBotStore(self.out_dir / "b" / "clipbot.db")
        s1.save_draft(self._sample_draft("only_a"))
        self.assertIsNotNone(s1.get_draft("only_a"))
        self.assertIsNone(s2.get_draft("only_a"))
        self.assertNotEqual(s1.db_path.resolve(), LIVE_DB_PATH)


class TestTier1Feature13Surfaces(_BaseE2ETest):
    def test_t1_f13_http_healthz_and_dashboard_html(self) -> None:
        with _ephemeral_api_server(self.out_dir) as base_url:
            st, health = _http_json(f"{base_url}/healthz")
            self.assertEqual(st, 200)
            self.assertEqual(health, {"ok": True})
            st_html, body, hdrs = _http_bytes(f"{base_url}/")
            self.assertEqual(st_html, 200)
            html = body.decode("utf-8")
            self.assertIn("Clip Bot Studio", html)
            self.assertIn("escapeHtml", html)
            self.assertIn("text/html", hdrs.get("content-type", ""))

    def test_t1_f13_http_clipbot_runs_sync_drafts_video_srt_review_trim_handoff(self) -> None:
        class Hook(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(Hook) as (hook_base, _), _ephemeral_api_server(self.out_dir) as base_url:
            st, run_res = _http_json(
                f"{base_url}/v1/clipbot/runs?sync=true",
                method="POST",
                body={
                    "source": str(_Fixtures.solo_offcenter_mp4),
                    "srt_path": str(_Fixtures.solo_srt),
                    "min_seconds": 20,
                    "max_seconds": 35,
                    "max_clips": 1,
                    "layout": "speaker_crop",
                    "caption_style": "pop",
                },
            )
            self.assertEqual(st, 200, run_res)
            self.assertEqual(run_res["status"], "done")
            did = run_res["draft_ids"][0]

            st_list, listed = _http_json(f"{base_url}/v1/clipbot/drafts")
            self.assertEqual(st_list, 200)
            self.assertEqual(len(listed["drafts"]), 1)

            st_get, got = _http_json(f"{base_url}/v1/clipbot/drafts/{did}")
            self.assertEqual(st_get, 200)
            self.assertEqual(got["status"], "draft")

            st_vid, vid_bytes, vid_hdrs = _http_bytes(f"{base_url}/v1/clipbot/drafts/{did}/video")
            self.assertEqual(st_vid, 200)
            self.assertGreater(len(vid_bytes), 10_000)
            self.assertIn("video/mp4", vid_hdrs.get("content-type", ""))

            st_srt, srt_bytes, _ = _http_bytes(f"{base_url}/v1/clipbot/drafts/{did}/srt")
            self.assertEqual(st_srt, 200)
            self.assertIn("-->", srt_bytes.decode("utf-8"))

            st_trim, trimmed = _http_json(
                f"{base_url}/v1/clipbot/drafts/{did}/trim",
                method="POST",
                body={"start_ms": 0, "end_ms": _Fixtures.solo_trim_end_ms, "layout": "quote_card"},
            )
            self.assertEqual(st_trim, 200)
            self.assertEqual(trimmed["status"], "draft")

            st_rev, rev = _http_json(
                f"{base_url}/v1/clipbot/drafts/{did}/review",
                method="POST",
                body={"decision": "approved", "title": "HTTP Approved"},
            )
            self.assertEqual(st_rev, 200)
            self.assertEqual(rev["status"], "approved")

            st_ho, ho = _http_json(
                f"{base_url}/v1/clipbot/drafts/{did}/handoff",
                method="POST",
                body={"target": "webhook", "webhook_url": f"{hook_base}/hook", "publish_mode": "draft"},
            )
            self.assertEqual(st_ho, 200)
            self.assertTrue(ho["ok"])

    def test_t1_f13_http_clipbot_runs_async_poll(self) -> None:
        with _ephemeral_api_server(self.out_dir) as base_url:
            st, queued = _http_json(
                f"{base_url}/v1/clipbot/runs",
                method="POST",
                body={
                    "source": str(_Fixtures.solo_offcenter_mp4),
                    "srt_path": str(_Fixtures.solo_srt),
                    "min_seconds": 20,
                    "max_seconds": 35,
                    "max_clips": 1,
                    "layout": "speaker_crop",
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(queued["status"], "queued")
            job_id = queued["job_id"]
            deadline = time.monotonic() + 60.0
            final = {}
            while time.monotonic() < deadline:
                _, final = _http_json(f"{base_url}/v1/clipbot/runs/{job_id}")
                if final["status"] in ("done", "failed"):
                    break
                time.sleep(0.25)
            self.assertEqual(final.get("status"), "done", final)
            self.assertEqual(final.get("count"), 1)

    def test_t1_f13_http_watchlists_crud_and_poll(self) -> None:
        tr_solo = clipbot_asr.transcribe_from_srt(_Fixtures.solo_srt.read_text(encoding="utf-8"))
        dg_words = [
            {
                "word": w.text,
                "punctuated_word": w.text,
                "start": w.start_ms / 1000.0,
                "end": w.end_ms / 1000.0,
                "speaker": w.speaker,
            }
            for w in tr_solo.words
        ]

        class RssHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/ep1.mp4":
                    data = _Fixtures.solo_offcenter_mp4.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                host = self.headers.get("Host", "127.0.0.1")
                xml = (
                    "<?xml version='1.0'?><rss version='2.0'><channel><title>WL</title>"
                    f"<item><guid>wl-ep-1</guid><title>WL Ep</title>"
                    f"<enclosure url='http://{host}/ep1.mp4' type='video/mp4'/></item>"
                    "</channel></rss>"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.end_headers()
                self.wfile.write(xml)

            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                payload = {
                    "results": {
                        "channels": [
                            {"detected_language": "en", "alternatives": [{"words": dg_words}]}
                        ]
                    }
                }
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode("utf-8"))

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(RssHandler) as (rss_base, _), _ephemeral_api_server(
            self.out_dir, {"DEEPGRAM_API_KEY": "dg-wl-poll"}
        ) as base_url:
            st, wl = _http_json(
                f"{base_url}/v1/clipbot/watchlists",
                method="POST",
                body={
                    "name": "API WL",
                    "source_type": "podcast_rss",
                    "feed_url": f"{rss_base}/rss.xml",
                    "asr_provider": "deepgram",
                    "min_seconds": 20,
                    "max_seconds": 35,
                    "max_clips": 1,
                },
            )
            self.assertEqual(st, 200)
            wl_id = wl["id"]
            st_list, listed = _http_json(f"{base_url}/v1/clipbot/watchlists")
            self.assertEqual(st_list, 200)
            self.assertEqual(len(listed["watchlists"]), 1)

            real_validate = clipbot_scout.validate_and_pin_url
            real_scout_req = clipbot_scout.request_bytes
            real_asr_req = clipbot_asr.request_bytes

            def _allow_local_validate(url, *, allow_http=False, allow_loopback=False):
                return real_validate(
                    url,
                    allow_http=True,
                    allow_loopback=url.startswith("http://127.0.0.1:"),
                )

            def _allow_local_scout_req(url, **kw):
                if url.startswith("http://127.0.0.1:"):
                    kw["allow_http"] = True
                    kw["allow_loopback"] = True
                return real_scout_req(url, **kw)

            def _allow_local_asr_req(url, **kw):
                if url.startswith("http://127.0.0.1:"):
                    kw["allow_http"] = True
                    kw["allow_loopback"] = True
                return real_asr_req(url, **kw)

            def _local_download_media(url: str, dest_dir: Path) -> tuple[Path, str]:
                dest_dir.mkdir(parents=True, exist_ok=True)
                resp = clipbot_netguard.request_bytes(
                    url,
                    allow_http=True,
                    allow_loopback=url.startswith("http://127.0.0.1:"),
                    max_bytes=25 * 1024 * 1024,
                )
                out_mp4 = dest_dir / "source.mp4"
                out_mp4.write_bytes(resp.body)
                return out_mp4, "WL Ep"

            with (
                patch.object(clipbot_scout, "validate_and_pin_url", side_effect=_allow_local_validate),
                patch.object(clipbot_scout, "request_bytes", side_effect=_allow_local_scout_req),
                patch.object(clipbot_pipeline, "download_source_media", side_effect=_local_download_media),
                patch.object(clipbot_asr, "DEEPGRAM_LISTEN_URL", f"{rss_base}/v1/listen"),
                patch.object(clipbot_asr, "request_bytes", side_effect=_allow_local_asr_req),
            ):
                st_poll, polled = _http_json(
                    f"{base_url}/v1/clipbot/watchlists/{wl_id}/poll",
                    method="POST",
                )
            self.assertEqual(st_poll, 200, polled)
            self.assertEqual(polled["created"], 1)
            self.assertEqual(len(polled["draft_ids"]), 1)

            st_drafts, drafts_payload = _http_json(f"{base_url}/v1/clipbot/drafts")
            self.assertEqual(st_drafts, 200)
            self.assertEqual([d["id"] for d in drafts_payload["drafts"]], polled["draft_ids"])

            st_del, deleted = _http_json(f"{base_url}/v1/clipbot/watchlists/{wl_id}", method="DELETE")
            self.assertEqual(st_del, 200)
            self.assertEqual(deleted, {"deleted": wl_id})

    def test_t1_f13_cli_run_drafts_review_trim_handoff_watchlists(self) -> None:
        def _cli(*args: str) -> dict:
            env = _subprocess_isolated_env(self.out_dir)
            proc = subprocess.run(
                [sys.executable, "clipbot_cli.py", "--output-dir", str(self.out_dir), *args],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
                timeout=120,
            )
            return json.loads(proc.stdout)

        run_out = _cli(
            "run",
            str(_Fixtures.solo_offcenter_mp4),
            "--srt",
            str(_Fixtures.solo_srt),
            "--min-seconds",
            "20",
            "--max-seconds",
            "35",
            "--max-clips",
            "1",
            "--layout",
            "speaker_crop",
        )
        self.assertEqual(run_out["count"], 1)
        did = run_out["drafts"][0]["id"]
        self.assertEqual(len(_cli("drafts", "--status", "draft")["drafts"]), 1)
        trimmed = _cli("trim", did, "--start", "0", "--end", f"{_Fixtures.solo_trim_end_ms / 1000.0:.3f}", "--layout", "quote_card")
        self.assertEqual(trimmed["status"], "draft")
        approved = _cli("review", did, "approved", "--title", "CLI Approved")
        self.assertEqual(approved["status"], "approved")

        class Hook(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(Hook) as (hook_base, _):
            ho = _cli("handoff", did, "--target", "webhook", "--webhook-url", f"{hook_base}/hook")
            self.assertTrue(ho["ok"])
        wl = _cli("watchlists", "add", "--name", "CLI WL", "--url", "https://example.com/feed.xml")
        self.assertEqual(wl["name"], "CLI WL")
        self.assertEqual(len(_cli("watchlists", "list")["watchlists"]), 1)

    def test_t1_f13_mcp_list_tools_and_stdio_call_tool(self) -> None:
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        mcp_py = _active_mcp_python()
        env = _subprocess_isolated_env(self.out_dir)

        async def _run_mcp() -> tuple[list[str], dict, dict]:
            params = StdioServerParameters(command=mcp_py, args=["mcp_server.py"], env=env, cwd=str(REPO_ROOT))
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                tools_res = await session.list_tools()
                names = sorted(t.name for t in tools_res.tools)
                run_res = await session.call_tool(
                    "clipbot_run",
                    {
                        "source": str(_Fixtures.solo_offcenter_mp4),
                        "srt_path": str(_Fixtures.solo_srt),
                        "min_seconds": 20,
                        "max_seconds": 35,
                        "max_clips": 1,
                        "layout": "speaker_crop",
                        "caption_style": "boxed",
                    },
                )
                self.assertFalse(bool(getattr(run_res, "is_error", getattr(run_res, "isError", False))))
                run_payload = json.loads(run_res.content[0].text)
                did = run_payload["drafts"][0]["id"]
                rev_res = await session.call_tool(
                    "clipbot_review_draft",
                    {"draft_id": did, "decision": "approved", "title": "MCP Stdio"},
                )
                rev_payload = json.loads(rev_res.content[0].text)
                return names, run_payload, rev_payload

        names, run_payload, rev_payload = asyncio.run(_run_mcp())
        self.assertEqual(
            names,
            [
                "clipbot_handoff_draft",
                "clipbot_list_drafts",
                "clipbot_manage_watchlist",
                "clipbot_review_draft",
                "clipbot_run",
                "clipbot_trim_draft",
                "create_clip",
                "generate_clipbot_flywheel",
            ],
        )
        self.assertEqual(run_payload["count"], 1)
        self.assertEqual(rev_payload["status"], "approved")

    @unittest.skipUnless(HAS_ACP, "agent-client-protocol (acp) not installed in active interpreter")
    def test_t1_f13_acp_clipbot_mode_and_clipmaker_build_video(self) -> None:
        async def _run_acp():
            client = _ACPTestClient()
            env = _subprocess_isolated_env(self.out_dir)
            async with acp.spawn_agent_process(client, _active_cm_python(), "acp_agent.py", env=env, cwd=REPO_ROOT) as (conn, proc):
                init = await conn.initialize(protocol_version=acp.PROTOCOL_VERSION)
                self.assertEqual(init.agentInfo.name, "clip-machine")
                sess = await conn.new_session(cwd=str(REPO_ROOT))
                resp = await conn.prompt(
                    session_id=sess.sessionId,
                    prompt=[
                        acp.text_block(
                            f"mode: clipbot\nsource: {_Fixtures.solo_offcenter_mp4}\nsrt_path: {_Fixtures.solo_srt}\n"
                            "layout: speaker_crop\ncaption_style: sweep\nmin_seconds: 20\nmax_seconds: 35\nmax_clips: 1\n"
                        )
                    ],
                )
                proc.terminate()
                await proc.wait()
                return resp, client.messages

        resp, msgs = asyncio.run(_run_acp())
        self.assertEqual(resp.stopReason, "end_turn")
        self.assertIn("Created 1 draft clip(s)", "\n".join(msgs))

        self.assertEqual(clipmaker.parse_time("1:02:03"), 3723.0)
        legacy_out = self.out_dir / "legacy_quote.mp4"
        clipmaker.build_video(_Fixtures.solo_offcenter_mp4, "#Founders #Build", "Ship every single week", "Ship", legacy_out)
        info = _ffprobe_json(legacy_out)
        v = next(s for s in info["streams"] if s["codec_type"] == "video")
        self.assertEqual((int(v["width"]), int(v["height"])), (1080, 1920))


# ==============================================================================
# TIER 2: BOUNDARY, CORNER, NEGATIVE & SECURITY CASES (>=5 per area, >=60 total)
# ==============================================================================


class TestTier2Feature01ScoutXmlBoundaries(_BaseE2ETest):
    def test_t2_f01_rejects_xxe_doctype_entity_case_insensitive(self) -> None:
        for payload in (
            '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY x "1">]><rss><channel/></rss>',
            '<?xml version="1.0"?><!doctype bar><rss><channel/></rss>',
            '<?xml version="1.0"?><!entity baz "x"><rss><channel/></rss>',
        ):
            with self.assertRaises(ValueError):
                parse_feed_xml(payload)

    def test_t2_f01_rejects_oversized_feed_over_2mib(self) -> None:
        huge_body = ("A" * (2 * 1024 * 1024 + 4096)).encode("utf-8")
        xml_bytes = b"<rss version='2.0'><channel><title>" + huge_body + b"</title></channel></rss>"

        class HugeHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", str(len(xml_bytes)))
                self.end_headers()
                self.wfile.write(xml_bytes)

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(HugeHandler) as (base_url, _):
            real_validate = clipbot_scout.validate_and_pin_url
            real_req = clipbot_scout.request_bytes

            def _allow_local_validate(url, *, allow_http=False, allow_loopback=False):
                return real_validate(url, allow_http=True, allow_loopback=url.startswith("http://127.0.0.1:"))

            def _allow_local_req(url, **kw):
                if url.startswith("http://127.0.0.1:"):
                    kw["allow_loopback"] = True
                return real_req(url, **kw)

            with (
                patch.object(clipbot_scout, "validate_and_pin_url", side_effect=_allow_local_validate),
                patch.object(clipbot_scout, "request_bytes", side_effect=_allow_local_req),
                self.assertRaises(ValueError),
            ):
                scout_feed(f"{base_url}/huge.xml", source_type="podcast_rss", limit=2)

    def test_t2_f01_rejects_unsafe_schemes_file_ftp_javascript(self) -> None:
        for bad_url in ("file:///etc/passwd", "ftp://example.com/feed.xml", "javascript:alert(1)", "/etc/passwd"):
            with self.assertRaises(ValueError):
                scout_feed(bad_url, source_type="podcast_rss")

    def test_t2_f01_rejects_ssrf_private_and_link_local_urls(self) -> None:
        for ssrf_url in ("http://169.254.169.254/latest/meta-data", "http://10.0.0.1/feed.xml", "http://127.0.0.1:9/feed.xml"):
            with self.assertRaises(ValueError, msg=f"Expected SSRF rejection for {ssrf_url}"):
                scout_feed(ssrf_url, source_type="podcast_rss")

    def test_t2_f01_rejects_advanced_ssrf_vectors(self) -> None:
        vectors = (
            "https://user:pass@example.com/feed.xml",
            "http://[64:ff9b::127.0.0.1]/feed.xml",
            "http://0177.0.0.1/feed.xml",
            "http://08.0.0.1/feed.xml",
            "http://09.0.0.1/feed.xml",
            "http://8.8.8.08/feed.xml",
            "http://008.008.008.008/feed.xml",
            "http://0x7f000001/feed.xml",
            "http://[::ffff:127.0.0.1]/feed.xml",
            "https://\uff10\uff11\uff17\uff17.\uff10.\uff10.\uff11/feed.xml",
        )
        for bad_url in vectors:
            with self.assertRaises(SSRFError, msg=f"Expected SSRFError for {bad_url}"):
                scout_feed(bad_url, source_type="podcast_rss")

        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
            pinned = clipbot_netguard.validate_and_pin_url("https://01.example.com/feed.xml")
            self.assertEqual(pinned.host, "01.example.com")

    def test_t2_f01_rejects_http_302_redirect(self) -> None:
        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data")
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(RedirectHandler) as (base_url, _):
            real_validate = clipbot_scout.validate_and_pin_url
            real_req = clipbot_scout.request_bytes

            def _allow_local_validate(url, *, allow_http=False, allow_loopback=False):
                return real_validate(url, allow_http=True, allow_loopback=url.startswith("http://127.0.0.1:"))

            def _allow_local_req(url, **kw):
                if url.startswith("http://127.0.0.1:"):
                    kw["allow_loopback"] = True
                return real_req(url, **kw)

            with (
                patch.object(clipbot_scout, "validate_and_pin_url", side_effect=_allow_local_validate),
                patch.object(clipbot_scout, "request_bytes", side_effect=_allow_local_req),
                self.assertRaises(SSRFError) as ctx,
            ):
                scout_feed(f"{base_url}/redir.xml", source_type="podcast_rss")
            self.assertIn("redirect", str(ctx.exception).lower())

    def test_t2_f01_malformed_xml_and_items_without_media_url(self) -> None:
        with self.assertRaises(ET.ParseError):
            parse_feed_xml("<rss><channel><item></rss>")
        no_url = "<rss version='2.0'><channel><item><guid>x</guid><title>No Media</title></item></channel></rss>"
        self.assertEqual(parse_feed_xml(no_url), [])


class TestTier2Feature02WatchlistsBoundaries(_BaseE2ETest):
    def test_t2_f02_invalid_youtube_channel_id_rejected(self) -> None:
        with self.assertRaises(ValueError):
            scout_feed("UC../../etc/passwd", source_type="youtube_channel")

    def test_t2_f02_watchlist_seen_ids_retains_over_500_in_normalized_table(self) -> None:
        store = ClipBotStore(self.out_dir / "clipbot.db")
        ids = [f"ep-{i:04d}" for i in range(525)]
        store.save_watchlist(WatchlistRecord(id="w500", name="Cap", source_type="podcast_rss", feed_url="https://example.com/f.xml", seen_ids=ids))
        store.save_watchlist(WatchlistRecord(id="w500", name="Cap", source_type="podcast_rss", feed_url="https://example.com/f.xml", seen_ids=ids[:10]))
        got = store.get_watchlist("w500")
        assert got is not None
        self.assertEqual(len(got.seen_ids), 525)
        self.assertEqual(got.seen_ids[0], "ep-0000")
        self.assertEqual(got.seen_ids[-1], "ep-0524")
        self.assertTrue(store.is_watchlist_item_seen("w500", "ep-0000"))
        self.assertTrue(store.is_watchlist_item_seen("w500", "ep-0524"))

    def test_t2_f02_concurrent_poll_watchlist_lock_deduplication(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        wl = pipe.store.save_watchlist(
            WatchlistRecord(
                id="wl_lock",
                name="Lock Show",
                source_type="podcast_rss",
                feed_url="https://example.com/lock.xml",
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
            )
        )
        tr = clipbot_asr.transcribe_from_srt(_Fixtures.solo_srt.read_text(encoding="utf-8"))
        barrier = threading.Barrier(2)

        def _poll_worker() -> list[ClipDraftRecord]:
            worker_pipe = ClipBotPipeline(self.out_dir, transcriber_fn=lambda *_a, **_k: tr)
            barrier.wait(timeout=10)
            return worker_pipe.poll_watchlist(
                wl.id,
                scout_fn=lambda _u, _t, limit=3: [
                    ScoutItem("ep-race-1", "Race Ep", str(_Fixtures.solo_offcenter_mp4))
                ],
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_poll_worker)
            f2 = pool.submit(_poll_worker)
            res1 = f1.result(timeout=60)
            res2 = f2.result(timeout=60)

        self.assertEqual(len(res1) + len(res2), 1)
        self.assertEqual(len(pipe.store.list_drafts()), 1)

        # Verify DB lease exclusion when another worker holds the poll lock
        claimed = pipe.store.try_claim_watchlist_poll(wl.id, "external-owner", ttl_seconds=60)
        self.assertIsNotNone(claimed)
        try:
            scout_calls = 0

            def _counting_scout(*_a, **_k):
                nonlocal scout_calls
                scout_calls += 1
                return [ScoutItem("ep-race-2", "Should Not Run", str(_Fixtures.solo_offcenter_mp4))]

            skipped = pipe.poll_watchlist(wl.id, scout_fn=_counting_scout)
            self.assertEqual(skipped, [])
            self.assertEqual(scout_calls, 0)
        finally:
            pipe.store.release_watchlist_poll(
                wl.id,
                "external-owner",
                last_checked_at="2026-11-20T00:00:00+00:00",
                last_error=None,
            )

    def test_t2_f02_poll_unknown_watchlist_raises_keyerror(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        with self.assertRaises(KeyError):
            pipe.poll_watchlist("nonexistent-wl")

    def test_t2_f02_poll_due_watchlists_isolates_failing_watchlist(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        pipe.store.save_watchlist(WatchlistRecord(id="w_bad", name="Bad", source_type="podcast_rss", feed_url="https://example.com/bad.xml"))
        pipe.store.save_watchlist(
            WatchlistRecord(id="w_good", name="Good", source_type="podcast_rss", feed_url="https://example.com/good.xml", min_seconds=20, max_seconds=35, max_clips=1)
        )
        tr = clipbot_asr.transcribe_from_srt(_Fixtures.solo_srt.read_text(encoding="utf-8"))
        pipe._transcriber = lambda *_a, **_k: tr

        def mixed_scout(url, *_a, **_k):
            if "bad" in url:
                raise RuntimeError("X" * 500)
            return [ScoutItem("ok-1", "OK", str(_Fixtures.solo_offcenter_mp4))]

        summary = pipe.poll_due_watchlists(scout_fn=mixed_scout)
        self.assertEqual(summary, {"polled": 2, "drafts_created": 1})
        bad_wl = pipe.store.get_watchlist("w_bad")
        assert bad_wl is not None and bad_wl.last_error is not None
        self.assertLessEqual(len(bad_wl.last_error), 300)

    def test_t2_f02_audio_only_podcast_rss_handling(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        drafts = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.podcast_mp3),
                srt_path=str(_Fixtures.two_speaker_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="quote_card",
            )
        )
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0].layout_used, "quote_card")
        _assert_valid_9x16_mp4(self, Path(drafts[0].mp4_path), drafts[0].duration_ms)


class TestTier2Feature03DeepgramBoundaries(_BaseE2ETest):
    def test_t2_f03_missing_api_key_raises_asr_error(self) -> None:
        with self.assertRaises(clipbot_asr.ASRError):
            clipbot_asr.transcribe_deepgram(_Fixtures.speech_2spk_wav)

    def test_t2_f03_empty_audio_file_raises_asr_error(self) -> None:
        empty_wav = self.tmp_dir / "empty.wav"
        empty_wav.write_bytes(b"")
        with self.assertRaises(clipbot_asr.ASRError):
            clipbot_asr.transcribe_deepgram(empty_wav, api_key="dg-key")

    def test_t2_f03_empty_channels_payload_raises_asr_error(self) -> None:
        with self.assertRaises(clipbot_asr.ASRError):
            clipbot_asr.parse_deepgram_response({"results": {"channels": []}})

    def test_t2_f03_zero_duration_word_clamped_end_gt_start(self) -> None:
        payload = {
            "results": {
                "channels": [
                    {
                        "alternatives": [
                            {"words": [{"word": "instant", "start": 1.5, "end": 1.5, "speaker": 0}]}
                        ]
                    }
                ]
            }
        }
        tr = clipbot_asr.parse_deepgram_response(payload)
        self.assertEqual(tr.words[0].start_ms, 1500)
        self.assertGreater(tr.words[0].end_ms, tr.words[0].start_ms)

    def test_t2_f03_deepgram_http_401_and_429_raise_asr_error(self) -> None:
        attempts = {"401": 0, "429": 0}

        class ErrHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if "401" in self.path:
                    attempts["401"] += 1
                    code = 401
                else:
                    attempts["429"] += 1
                    code = 429
                self.send_response(code)
                if code == 429:
                    self.send_header("Retry-After", "0")
                self.end_headers()
                self.wfile.write(b'{"error":"denied"}')

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(ErrHandler) as (base_url, _):
            real_req = clipbot_asr.request_bytes

            def _local_dg(url, **kw):
                if url.startswith("http://127.0.0.1:"):
                    kw["allow_http"] = True
                    kw["allow_loopback"] = True
                return real_req(url, **kw)

            with (
                patch.object(clipbot_asr, "DEEPGRAM_LISTEN_URL", f"{base_url}/401"),
                patch.object(clipbot_asr, "request_bytes", side_effect=_local_dg),
                self.assertRaises(clipbot_asr.ASRError) as ctx_401,
            ):
                clipbot_asr.transcribe_deepgram(_Fixtures.speech_2spk_wav, api_key="bad-key")
            self.assertEqual(ctx_401.exception.status_code, 401)
            self.assertIn("401", str(ctx_401.exception))
            self.assertEqual(attempts["401"], 1)

            with (
                patch.object(clipbot_asr, "DEEPGRAM_LISTEN_URL", f"{base_url}/429"),
                patch.object(clipbot_asr, "request_bytes", side_effect=_local_dg),
                self.assertRaises(clipbot_asr.ASRError) as ctx_429,
            ):
                clipbot_asr.transcribe_deepgram(_Fixtures.speech_2spk_wav, api_key="rate-key")
            self.assertEqual(ctx_429.exception.status_code, 429)
            self.assertIn("429", str(ctx_429.exception))
            self.assertEqual(attempts["429"], 3)


class TestTier2Feature04FasterWhisperDiarizerBoundaries(_BaseE2ETest):
    def test_t2_f04_diarize_empty_words_returns_empty(self) -> None:
        self.assertEqual(clipbot_asr.diarize_wav_16k(_Fixtures.speech_2spk_wav, []), [])

    def test_t2_f04_diarize_missing_wav_falls_back_to_zero(self) -> None:
        words = [WordToken("one", 0, 500, 0), WordToken("two", 1200, 1800, 0)]
        self.assertEqual(clipbot_asr.diarize_wav_16k(self.tmp_dir / "missing.wav", words), [0, 0])

    def test_t2_f04_diarize_silent_wav_falls_back_to_zero(self) -> None:
        silent_wav = self.tmp_dir / "silent.wav"
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-y", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "3", "-c:a", "pcm_s16le", str(silent_wav)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        words = [WordToken("a", 100, 500, 0), WordToken("b", 1200, 1700, 0)]
        self.assertEqual(clipbot_asr.diarize_wav_16k(silent_wav, words), [0, 0])

    def test_t2_f04_diarize_short_sub40ms_words_handled(self) -> None:
        words = [WordToken("x", 0, 15, 0), WordToken("y", 700, 720, 0)]
        labels = clipbot_asr.diarize_wav_16k(_Fixtures.speech_2spk_wav, words)
        self.assertEqual(labels, [0, 0])

    def test_t2_f04_auto_mode_does_not_mask_deepgram_401(self) -> None:
        class AuthFailHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"err_code":"INVALID_AUTH","err_msg":"Invalid credentials"}')

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(AuthFailHandler) as (base_url, _):
            real_req = clipbot_asr.request_bytes

            def _local_dg(url, **kw):
                if url.startswith("http://127.0.0.1:"):
                    kw["allow_http"] = True
                    kw["allow_loopback"] = True
                return real_req(url, **kw)

            with patch.object(clipbot_asr, "DEEPGRAM_LISTEN_URL", f"{base_url}/v1/listen"), patch.object(
                clipbot_asr, "request_bytes", side_effect=_local_dg
            ):
                with self.assertRaises(clipbot_asr.ASRError) as ctx:
                    clipbot_asr.transcribe_media(
                        _Fixtures.solo_offcenter_mp4,
                        self.tmp_dir / "auto_401",
                        provider="auto",
                        deepgram_api_key="invalid-key",
                    )
                self.assertIn("401", str(ctx.exception))


class TestTier2Feature05SrtBoundaries(_BaseE2ETest):
    def test_t2_f05_empty_srt_and_blank_cues_ignored(self) -> None:
        tr = clipbot_asr.transcribe_from_srt("1\n00:00:00,000 --> 00:00:01,000\n\n\n")
        self.assertEqual(len(tr.words), 0)
        self.assertEqual(tr.speaker_count, 0)

    def test_t2_f05_ultra_short_cue_monotonic_words_no_inversion(self) -> None:
        srt = "1\n00:00:01,000 --> 00:00:01,010\none two three four five\n"
        tr = clipbot_asr.transcribe_from_srt(srt)
        self.assertEqual(len(tr.words), 5)
        for i, w in enumerate(tr.words):
            self.assertLess(w.start_ms, w.end_ms, f"Inverted token timestamps at {i}: {w}")
            if i > 0:
                self.assertLessEqual(tr.words[i - 1].start_ms, w.start_ms)

    def test_t2_f05_overlapping_cues_and_missing_cue_numbers(self) -> None:
        srt = (
            "00:00:01,000 --> 00:00:04,000\nFirst cue words\n\n"
            "00:00:03,500 --> 00:00:06,000\nSecond cue words\n"
        )
        tr = clipbot_asr.transcribe_from_srt(srt)
        self.assertEqual([w.text for w in tr.words], ["First", "cue", "words", "Second", "cue", "words"])

    def test_t2_f05_missing_sidecar_srt_raises_asr_error(self) -> None:
        mp4_no_srt = self.tmp_dir / "lone.mp4"
        mp4_no_srt.write_bytes(_Fixtures.solo_offcenter_mp4.read_bytes())
        with self.assertRaises(clipbot_asr.ASRError):
            clipbot_asr.transcribe_media(mp4_no_srt, self.tmp_dir / "w", provider="srt")

    def test_t2_f05_srt_single_digit_ms_and_long_hours(self) -> None:
        srt = "1\n100:00:01,5 --> 100:00:02,50\nDone.\n"
        tr = clipbot_asr.transcribe_from_srt(srt)
        self.assertEqual(tr.words[0].start_ms, 360_001_500)
        self.assertEqual(tr.words[0].end_ms, 360_002_500)


class TestTier2Feature06MomentDiscoveryBoundaries(_BaseE2ETest):
    def test_t2_f06_duration_boundary_19s_excluded_20s_included(self) -> None:
        tr_19 = _make_words_from_sentences([("Why wait so long to ship?", 0, 9_000, 0), ("Just launch today!", 9_500, 19_000, 0)])
        self.assertEqual(find_highlight_moments(tr_19, min_seconds=20, max_seconds=90), [])
        tr_20 = _make_words_from_sentences([("Why wait so long to ship?", 0, 9_000, 0), ("Just launch today!", 9_500, 20_000, 0)])
        self.assertEqual(len(find_highlight_moments(tr_20, min_seconds=20, max_seconds=90)), 1)

    def test_t2_f06_duration_boundary_90s_included_91s_excluded(self) -> None:
        tr_90 = _make_words_from_sentences([("One complete ninety second sentence.", 0, 90_000, 0)])
        self.assertEqual(len(find_highlight_moments(tr_90, min_seconds=20, max_seconds=90)), 1)
        tr_91 = _make_words_from_sentences([("One complete ninety one second sentence.", 0, 91_000, 0)])
        self.assertEqual(find_highlight_moments(tr_91, min_seconds=20, max_seconds=90), [])

    def test_t2_f06_invalid_bounds_min_gt_max_and_out_of_range(self) -> None:
        tr = _make_words_from_sentences([("Sentence.", 0, 20_000, 0)])
        for lo, hi in ((4, 30), (20, 301), (60, 30)):
            with self.assertRaises(ValueError):
                find_highlight_moments(tr, min_seconds=lo, max_seconds=hi)

    def test_t2_f06_unpunctuated_and_abbreviation_heavy_transcript(self) -> None:
        unpunctuated = _make_words_from_sentences(
            [
                ("this stream has no punctuation at all and keeps going steadily", 0, 11_000, 0),
                ("while the speaker explains product velocity across twenty two seconds", 12_500, 23_000, 0),
            ]
        )
        spans = split_into_sentences(unpunctuated.words)
        self.assertEqual(len(spans), 2)
        self.assertFalse(any(s.ends_sentence for s in spans))
        self.assertEqual(find_highlight_moments(unpunctuated, min_seconds=20, max_seconds=30), [])

        abbrev = _make_words_from_sentences(
            [
                ("Dr. Smith and Mr. Lee met at U.S. Inc. headquarters yesterday morning.", 0, 12_000, 0),
                ("They agreed every founder must talk to real users weekly!", 12_300, 23_500, 0),
            ]
        )
        moments_abbr = find_highlight_moments(abbrev, min_seconds=20, max_seconds=30)
        self.assertEqual(len(moments_abbr), 1)
        self.assertTrue(moments_abbr[0].quote_text.startswith("Dr. Smith"))

    def test_t2_f06_empty_transcript_returns_empty_and_pipeline_raises(self) -> None:
        empty = TranscriptResult(words=(), language="en", provider="srt", speaker_count=0)
        self.assertEqual(find_highlight_moments(empty), [])
        pipe = ClipBotPipeline(self.out_dir, transcriber_fn=lambda *_a, **_k: empty)
        with self.assertRaises(ValueError):
            pipe.run(PipelineRunRequest(source=str(_Fixtures.solo_offcenter_mp4)))


class TestTier2Feature07ReframeBoundaries(_BaseE2ETest):
    def test_t2_f07_portrait_720x1280_split_screen_falls_back_to_speaker_crop(self) -> None:
        fp = plan_framing(_Fixtures.portrait_mp4, 0, 20_000, 720, 1280, requested="split_screen", speaker_count=2)
        self.assertEqual(fp.mode, "speaker_crop")

    def test_t2_f07_dark_no_skin_frame_returns_empty_peaks_and_centers(self) -> None:
        dark = Image.new("RGB", (640, 360), (16, 24, 40))
        self.assertEqual(detect_skin_peaks(dark), [])
        fp = plan_framing(_Fixtures.silent_mp4, 0, 5_000, 1280, 720, requested="auto", speaker_count=1)
        self.assertEqual(fp.mode, "speaker_crop")
        self.assertEqual(fp.primary_center_x, 0.5)

    def test_t2_f07_extreme_left_right_skin_clamped_to_012_088(self) -> None:
        far_left = self.tmp_dir / "far_left.mp4"
        _make_video_from_wav(_Fixtures.speech_solo_wav, far_left, boxes=[(0, 100, 60, 200)])
        fp = plan_framing(far_left, 0, 10_000, 1280, 720, requested="speaker_crop", samples=2)
        self.assertGreaterEqual(fp.primary_center_x, 0.12)
        self.assertLessEqual(fp.primary_center_x, 0.88)

    def test_t2_f07_silent_video_no_audio_rejected_cleanly(self) -> None:
        info = clipbot_asr.probe_media(_Fixtures.silent_mp4)
        self.assertFalse(info["has_audio"])
        pipe = ClipBotPipeline(self.out_dir)
        with self.assertRaises(ValueError):
            pipe.run(PipelineRunRequest(source=str(_Fixtures.silent_mp4), srt_path=str(_Fixtures.solo_srt)))

    def test_t2_f07_crop_box_even_dimensions_within_bounds(self) -> None:
        for sw, sh, cx in ((1280, 720, 0.0), (1280, 720, 1.0), (720, 720, 0.5), (720, 1280, 0.3)):
            w, h, x, y = crop_box(sw, sh, 1080, 1920, cx)
            self.assertEqual(w % 2, 0)
            self.assertEqual(h % 2, 0)
            self.assertGreaterEqual(x, 0)
            self.assertGreaterEqual(y, 0)
            self.assertLessEqual(x + w, sw)
            self.assertLessEqual(y + h, sh)


class TestTier2Feature08CaptionsBoundaries(_BaseE2ETest):
    def test_t2_f08_shift_words_outside_clip_window_excluded(self) -> None:
        words = [
            WordToken("before", 0, 900, 0),
            WordToken("overlap", 950, 1300, 0),
            WordToken("inside", 1400, 1800, 0),
            WordToken("after", 3100, 3500, 0),
        ]
        shifted = shift_words(words, 1000, 3000)
        self.assertEqual([w.text for w in shifted], ["overlap", "inside"])
        self.assertEqual(shifted[0].start_ms, 0)

    def test_t2_f08_group_caption_pages_breaks_on_speaker_and_pause(self) -> None:
        words = [
            WordToken("one", 0, 200, 0),
            WordToken("two", 250, 450, 1),
            WordToken("three", 1200, 1500, 1),
        ]
        pages = group_caption_pages(words, words_per_page=10)
        self.assertEqual(len(pages), 3)

    def test_t2_f08_wrap_quote_header_long_quote_truncates_with_ellipsis(self) -> None:
        long_q = " ".join(["entrepreneurship"] * 30)
        lines = _wrap_quote_header(long_q, width=28, max_lines=5)
        self.assertLessEqual(len(lines), 5)
        self.assertTrue(lines[-1].endswith("…"))

    def test_t2_f08_long_word_and_special_chars_in_captions(self) -> None:
        page = [
            WordToken("Supercalifragilisticexpialidocious!", 0, 500, 0),
            WordToken("Café&\"Quotes\"—100%", 550, 1000, 0),
        ]
        img = _draw_caption_frame(page, 0, "boxed", "speaker_crop")
        self.assertEqual(img.size, (1080, 1920))

    def test_t2_f08_empty_words_render_produces_blank_concat_and_empty_srt(self) -> None:
        self.assertEqual(build_srt([]), "")
        self.assertEqual(build_vtt([]), "WEBVTT\n")
        concat = build_caption_concat_track([], 1500, self.tmp_dir / "empty_caps", "pop", "speaker_crop")
        self.assertTrue(concat.is_file())
        self.assertIn("ffconcat version 1.0", concat.read_text(encoding="utf-8"))


class TestTier2Feature09QaBoundaries(_BaseE2ETest):
    def _render_dummy_vertical(self, name: str, words: tuple[WordToken, ...]) -> Path:
        mp4 = self.out_dir / f"{name}.mp4"
        render_clip_mp4(
            _Fixtures.solo_offcenter_mp4,
            0,
            21_000,
            1280,
            720,
            words,
            plan_framing(_Fixtures.solo_offcenter_mp4, 0, 21_000, 1280, 720, requested="quote_card"),
            "pop",
            mp4,
            self.tmp_dir / f"w_{name}",
            ("#T", "Check.", None),
        )
        return mp4

    def test_t2_f09_qa_fails_non_monotonic_timestamps(self) -> None:
        words = (WordToken("First", 5000, 10_000, 0), WordToken("backwards.", 2000, 21_000, 0))
        tr = TranscriptResult(words=words, language="en", provider="srt", speaker_count=1)
        mp4 = self._render_dummy_vertical("nonmono", words)
        cand = MomentCandidate(0, 21_000, "T", "First backwards.", words, (0,), 50.0, (), ViralityScore(50, 50, 50, 50, 50))
        qa = verify_clip_qa(cand, tr, mp4, 20, 30, is_draft=True)
        self.assertFalse(qa.passed)
        self.assertFalse(qa.timestamps_monotonic)

    def test_t2_f09_qa_fails_duration_outside_bounds(self) -> None:
        tr = _make_words_from_sentences([("Short clip.", 0, 10_000, 0)])
        mp4 = self.out_dir / "short.mp4"
        render_clip_mp4(
            _Fixtures.solo_offcenter_mp4,
            0,
            10_000,
            1280,
            720,
            tr.words,
            plan_framing(_Fixtures.solo_offcenter_mp4, 0, 10_000, 1280, 720, requested="quote_card"),
            "pop",
            mp4,
            self.tmp_dir / "ws",
            ("#T", "Short clip.", None),
        )
        cand = MomentCandidate(0, 10_000, "T", "Short clip.", tr.words, (0,), 50.0, (), ViralityScore(50, 50, 50, 50, 50))
        qa = verify_clip_qa(cand, tr, mp4, 20, 30, is_draft=True)
        self.assertFalse(qa.passed)
        self.assertFalse(qa.duration_ok)

    def test_t2_f09_qa_fails_missing_terminal_punctuation(self) -> None:
        tr = _make_words_from_sentences([("Sentence without punctuation", 0, 21_000, 0)])
        mp4 = self._render_dummy_vertical("nopunct", tr.words)
        cand = MomentCandidate(0, 21_000, "T", "Sentence without punctuation", tr.words, (0,), 50.0, (), ViralityScore(50, 50, 50, 50, 50))
        qa = verify_clip_qa(cand, tr, mp4, 20, 30, is_draft=True)
        self.assertFalse(qa.passed)
        self.assertFalse(qa.sentence_bounds_ok)

    def test_t2_f09_qa_fails_missing_or_empty_mp4(self) -> None:
        tr = _make_words_from_sentences([("Valid text.", 0, 21_000, 0)])
        cand = MomentCandidate(0, 21_000, "T", "Valid text.", tr.words, (0,), 50.0, (), ViralityScore(50, 50, 50, 50, 50))
        empty_mp4 = self.out_dir / "zero.mp4"
        empty_mp4.write_bytes(b"")
        qa_missing = verify_clip_qa(cand, tr, self.out_dir / "absent.mp4", 20, 30, is_draft=True)
        qa_empty = verify_clip_qa(cand, tr, empty_mp4, 20, 30, is_draft=True)
        self.assertFalse(qa_missing.media_valid)
        self.assertFalse(qa_empty.media_valid)

    def test_t2_f09_qa_fails_wrong_aspect_resolution_mp4(self) -> None:
        tr = _make_words_from_sentences([("Valid text.", 0, 21_000, 0)])
        cand = MomentCandidate(0, 21_000, "T", "Valid text.", tr.words, (0,), 50.0, (), ViralityScore(50, 50, 50, 50, 50))
        qa = verify_clip_qa(cand, tr, _Fixtures.solo_offcenter_mp4, 20, 30, is_draft=True)
        self.assertFalse(qa.passed)
        self.assertFalse(qa.media_valid)
        self.assertEqual((qa.width, qa.height), (1280, 720))


class TestTier2Feature10ReviewTrimHandoffBoundaries(_BaseE2ETest):
    def test_t2_f10_handoff_draft_and_rejected_raise_handoff_error(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        d = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.solo_offcenter_mp4),
                srt_path=str(_Fixtures.solo_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
            )
        )[0]
        with self.assertRaises(HandoffError):
            pipe.handoff_draft(d.id, target="webhook", webhook_url="http://127.0.0.1:9/hook")
        pipe.review_draft(d.id, "rejected")
        with self.assertRaises(HandoffError):
            pipe.handoff_draft(d.id, target="webhook", webhook_url="http://127.0.0.1:9/hook")

    def test_t2_f10_handoff_webhook_rejects_unsafe_schemes_and_ssrf(self) -> None:
        approved = TestTier1Feature11StorePersistence._sample_draft("d_ho", status="approved")
        for bad_url in ("http://example.com/hook", "file:///etc/passwd", "http://169.254.169.254/hook", "http://10.0.0.5/hook"):
            with self.assertRaises(HandoffError):
                handoff_to_webhook(approved, webhook_url=bad_url)

    def test_t2_f10_handoff_notion_missing_credentials_raises(self) -> None:
        approved = TestTier1Feature11StorePersistence._sample_draft("d_no_tok", status="approved")
        with self.assertRaises(HandoffError):
            handoff_to_notion(approved, database_id="", notion_token="")

    def test_t2_f10_trim_window_too_short_or_empty_words_raises(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        d = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.solo_offcenter_mp4),
                srt_path=str(_Fixtures.solo_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
            )
        )[0]
        with self.assertRaises(ValueError):
            pipe.trim_draft(d.id, start_ms=1000, end_ms=1500)
        with self.assertRaises(ValueError):
            pipe.trim_draft(d.id, start_ms=900_000, end_ms=910_000)

    def test_t2_f10_review_invalid_decision_and_missing_draft_raises(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        with self.assertRaises(KeyError):
            pipe.review_draft("missing-id", "approved")
        d = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.solo_offcenter_mp4),
                srt_path=str(_Fixtures.solo_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
            )
        )[0]
        with self.assertRaises(ValueError):
            pipe.review_draft(d.id, "published")

    def test_t2_f10_review_rejects_approving_failed_qa_draft(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        bad_draft = TestTier1Feature11StorePersistence._sample_draft("d_bad_qa", status="draft")
        bad_draft.qa = {"passed": False, "reasons": ["duration_ok=False"]}
        pipe.store.save_draft(bad_draft)

        with self.assertRaises(ValueError) as ctx:
            pipe.review_draft(bad_draft.id, "approved")
        self.assertIn("QA", str(ctx.exception))

        # Rejecting a failed-QA draft remains permitted, while HTTP approval returns 422
        rejected = pipe.review_draft(bad_draft.id, "rejected")
        self.assertEqual(rejected.status, "rejected")

        with _ephemeral_api_server(self.out_dir) as base_url:
            st, payload = _http_json(
                f"{base_url}/v1/clipbot/drafts/{bad_draft.id}/review",
                method="POST",
                body={"decision": "approved"},
            )
            self.assertEqual(st, 422, payload)
            self.assertIn("QA", str(payload.get("detail", "")))

    def test_t2_f10_handoff_webhook_blocks_loopback_and_advanced_ssrf_vectors(self) -> None:
        approved = TestTier1Feature11StorePersistence._sample_draft("d_ssrf_wh", status="approved")

        with _isolated_env(self.out_dir, {"CLIPBOT_ALLOW_LOCAL_WEBHOOK": "0"}):
            with self.assertRaises(HandoffError) as ctx_disabled:
                handoff_to_webhook(approved, webhook_url="http://127.0.0.1:9/hook")
            self.assertEqual(ctx_disabled.exception.status_code, 422)

        with _isolated_env(self.out_dir, {"CLIPBOT_API_TOKEN": "prod-token-active"}):
            with self.assertRaises(HandoffError) as ctx_tok:
                handoff_to_webhook(approved, webhook_url="http://127.0.0.1:9/hook")
            self.assertEqual(ctx_tok.exception.status_code, 422)

        for bad_url in (
            "https://user:pass@example.com/hook",
            "https://[64:ff9b::127.0.0.1]/hook",
            "https://0177.0.0.1/hook",
            "https://0x7f000001/hook",
            "https://[::ffff:127.0.0.1]/hook",
        ):
            with self.assertRaises(HandoffError, msg=f"Expected HandoffError for {bad_url}"):
                handoff_to_webhook(approved, webhook_url=bad_url)

        class RedirectHook(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/hook")
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(RedirectHook) as (hook_base, _):
            with self.assertRaises(HandoffError) as ctx_redir:
                handoff_to_webhook(approved, webhook_url=f"{hook_base}/hook")
            self.assertEqual(ctx_redir.exception.status_code, 422)
            self.assertIn("redirect", str(ctx_redir.exception).lower())

    def test_t2_f10_concurrent_trim_and_review_serialized_cleanly(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        d = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.solo_offcenter_mp4),
                srt_path=str(_Fixtures.solo_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
            )
        )[0]
        barrier = threading.Barrier(2)

        def _do_trim() -> ClipDraftRecord:
            worker = ClipBotPipeline(self.out_dir)
            barrier.wait(timeout=10)
            return worker.trim_draft(d.id, start_ms=0, end_ms=_Fixtures.solo_trim_end_ms, caption_style="boxed")

        def _do_review() -> ClipDraftRecord:
            worker = ClipBotPipeline(self.out_dir)
            barrier.wait(timeout=10)
            return worker.review_draft(d.id, "approved", title="Concurrent Review")

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_trim = pool.submit(_do_trim)
            f_rev = pool.submit(_do_review)
            trimmed = f_trim.result(timeout=120)
            reviewed = f_rev.result(timeout=120)

        self.assertEqual(trimmed.status, "draft")
        self.assertEqual(reviewed.status, "approved")
        persisted = pipe.store.get_draft(d.id)
        assert persisted is not None
        self.assertIn(persisted.status, ("draft", "approved"))
        self.assertTrue(persisted.qa["passed"])
        _assert_valid_9x16_mp4(self, Path(persisted.mp4_path), persisted.duration_ms)


class TestTier2Feature11StoreBoundaries(_BaseE2ETest):
    def test_t2_f11_nonexistent_draft_and_watchlist_return_none_false(self) -> None:
        store = ClipBotStore(self.out_dir / "clipbot.db")
        self.assertIsNone(store.get_draft("nope"))
        self.assertIsNone(store.get_watchlist("nope"))
        self.assertFalse(store.delete_watchlist("nope"))

    def test_t2_f11_list_drafts_empty_and_limit_respected(self) -> None:
        store = ClipBotStore(self.out_dir / "clipbot.db")
        self.assertEqual(store.list_drafts(), [])
        for i in range(4):
            store.save_draft(TestTier1Feature11StorePersistence._sample_draft(f"d{i}"))
        self.assertEqual(len(store.list_drafts(limit=2)), 2)

    def test_t2_f11_sqlite_concurrent_writes_no_database_locked(self) -> None:
        store = ClipBotStore(self.out_dir / "clipbot.db")

        def worker(tid: int) -> None:
            for i in range(15):
                store.save_draft(TestTier1Feature11StorePersistence._sample_draft(f"t{tid}_{i}"))
                store.save_watchlist(
                    WatchlistRecord(
                        id=f"w{tid}_{i}",
                        name=f"W{tid}",
                        source_type="podcast_rss",
                        feed_url="https://example.com/r.xml",
                    )
                )

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(worker, t) for t in range(4)]
            for fut in futures:
                fut.result(timeout=60)
        self.assertEqual(len(store.list_drafts(limit=100)), 60)

    def test_t2_f11_sqlite_journal_mode_wal_and_integrity_check(self) -> None:
        db_file = self.out_dir / "clipbot.db"
        store = ClipBotStore(db_file)
        store.save_draft(TestTier1Feature11StorePersistence._sample_draft("d_wal"))
        with sqlite3.connect(str(db_file)) as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            jmode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(integrity, "ok")
        self.assertEqual(jmode.lower(), "wal")

    def test_t2_f11_store_handles_unicode_and_quotes_in_titles(self) -> None:
        store = ClipBotStore(self.out_dir / "clipbot.db")
        d = TestTier1Feature11StorePersistence._sample_draft("d_uni")
        d.title = "Café & 'Quotes' \"Test\" 🚀 <script>"
        d.quote_text = "Line1\nLine2 — 100% \"verbatim\"."
        store.save_draft(d)
        got = store.get_draft("d_uni")
        assert got is not None
        self.assertEqual(got.title, d.title)
        self.assertEqual(got.quote_text, d.quote_text)

    def test_t2_f11_legacy_v0_schema_migration_to_v1_and_seen_backfill(self) -> None:
        db_file = self.out_dir / "clipbot.db"
        with sqlite3.connect(str(db_file)) as conn:
            conn.execute(
                """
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
                )
                """
            )
            conn.execute(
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
                )
                """
            )
            conn.execute(
                """
                INSERT INTO watchlists VALUES (
                    'wl_v0', 'Legacy Show', 'podcast_rss', 'https://example.com/v0.xml',
                    60, 20, 60, 2, 'auto', 'auto', 'pop', 'active',
                    '["v0-ep-1", "v0-ep-2"]', NULL, NULL, '2026-01-01T00:00:00+00:00'
                )
                """
            )
            conn.execute(
                """
                INSERT INTO clip_drafts VALUES (
                    'd_v0', 'r_v0', '/tmp/a.mp4', 'Legacy A', 1, 'draft', 'Legacy Clip',
                    'Verbatim quote.', '#Legacy', 0, 21000, 21000, '[0]', 'srt',
                    'speaker_crop', 'pop', '{"total": 75}', '{"passed": true}',
                    '/tmp/a.mp4', '/tmp/a.srt', '/tmp/a.vtt', '[]', NULL,
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'
                )
                """
            )
            conn.execute("PRAGMA user_version = 0;")
            conn.commit()

        store = ClipBotStore(db_file)
        with sqlite3.connect(str(db_file)) as conn:
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        self.assertEqual(ver, SCHEMA_VERSION)
        self.assertEqual(fk_issues, [])
        self.assertEqual(integrity, "ok")
        self.assertIn("watchlist_seen_items", tables)

        wl = store.get_watchlist("wl_v0")
        assert wl is not None
        self.assertEqual(wl.seen_ids, ["v0-ep-1", "v0-ep-2"])
        self.assertTrue(store.is_watchlist_item_seen("wl_v0", "v0-ep-1"))
        self.assertTrue(store.is_watchlist_item_seen("wl_v0", "v0-ep-2"))
        draft = store.get_draft("d_v0")
        assert draft is not None
        self.assertEqual(draft.title, "Legacy Clip")
        self.assertIsNone(draft.watchlist_id)


class TestTier2Feature13SurfacesBoundaries(_BaseE2ETest):
    def test_t2_f13_http_404_missing_resources(self) -> None:
        with _ephemeral_api_server(self.out_dir) as base_url:
            for method, path, body in (
                ("GET", "/clips/missing", None),
                ("GET", "/clips/missing/download", None),
                ("GET", "/v1/clipbot/runs/missing", None),
                ("GET", "/v1/clipbot/drafts/missing", None),
                ("GET", "/v1/clipbot/drafts/missing/video", None),
                ("GET", "/v1/clipbot/drafts/missing/srt", None),
                ("POST", "/v1/clipbot/drafts/missing/review", {"decision": "approved"}),
                ("POST", "/v1/clipbot/drafts/missing/trim", {"start_ms": 0, "end_ms": 2000}),
                ("POST", "/v1/clipbot/drafts/missing/handoff", {"target": "webhook"}),
                ("POST", "/v1/clipbot/watchlists/missing/poll", None),
                ("DELETE", "/v1/clipbot/watchlists/missing", None),
            ):
                st, _ = _http_json(f"{base_url}{path}", method=method, body=body)
                self.assertEqual(st, 404, f"Expected 404 for {method} {path}, got {st}")

    def test_t2_f13_http_422_bad_payloads_and_min_gt_max(self) -> None:
        with _ephemeral_api_server(self.out_dir) as base_url:
            for path, body in (
                ("/v1/clipbot/runs", {"source": "x.mp4", "min_seconds": 60, "max_seconds": 20}),
                ("/v1/clipbot/runs", {"source": "x.mp4", "max_clips": 99}),
                ("/v1/clipbot/runs", {"source": "x.mp4", "layout": "invalid_layout"}),
                ("/v1/clipbot/drafts/any/review", {"decision": "auto_publish"}),
                ("/v1/clipbot/drafts/any/trim", {"start_ms": 0, "end_ms": 0}),
            ):
                st, _ = _http_json(f"{base_url}{path}", method="POST", body=body)
                self.assertEqual(st, 422, f"Expected 422 for {path} {body}, got {st}")

    def test_t2_f13_http_409_unapproved_handoff(self) -> None:
        with _ephemeral_api_server(self.out_dir) as base_url:
            _, res = _http_json(
                f"{base_url}/v1/clipbot/runs?sync=true",
                method="POST",
                body={
                    "source": str(_Fixtures.solo_offcenter_mp4),
                    "srt_path": str(_Fixtures.solo_srt),
                    "min_seconds": 20,
                    "max_seconds": 35,
                    "max_clips": 1,
                    "layout": "speaker_crop",
                },
            )
            did = res["draft_ids"][0]
            st, _ = _http_json(
                f"{base_url}/v1/clipbot/drafts/{did}/handoff",
                method="POST",
                body={"target": "webhook", "webhook_url": "http://127.0.0.1:9/hook"},
            )
            self.assertEqual(st, 409)

    def test_t2_f13_http_path_traversal_source_and_srt_rejected(self) -> None:
        with _ephemeral_api_server(self.out_dir) as base_url:
            st1, res1 = _http_json(
                f"{base_url}/v1/clipbot/runs",
                method="POST",
                body={"source": "../../etc/passwd"},
            )
            self.assertIn(st1, (400, 403, 422), f"Expected 400/403/422 for traversal source, got {st1}: {res1}")

            st2, res2 = _http_json(
                f"{base_url}/v1/clipbot/runs?sync=true",
                method="POST",
                body={"source": str(_Fixtures.solo_offcenter_mp4), "srt_path": "/etc/passwd"},
            )
            self.assertIn(st2, (400, 403, 422), f"Expected 400/403/422 for /etc/passwd srt_path, got {st2}: {res2}")

    def test_t2_f13_dashboard_html_xss_escaping(self) -> None:
        html = (REPO_ROOT / "clipbot" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("function escapeHtml", html)
        for expr in ("${escapeHtml(d.title)}", "${escapeHtml(d.quote_text)}", "${escapeHtml(w.name)}", "${escapeHtml(w.feed_url)}"):
            self.assertIn(expr, html)
        self.assertNotIn("${d.title}", html)
        self.assertNotIn("${d.quote_text}", html)
        self.assertNotIn("${d.status}", html)
        self.assertIn("${escapeHtml(st.label)}", html)

    def test_t2_f13_clipmaker_ytdlp_flag_injection_and_bad_range(self) -> None:
        from clipbot.netguard import PinnedTarget, SSRFError

        proc = subprocess.run(
            [
                sys.executable,
                "clipmaker.py",
                "--url",
                "--exec=echo pwned",
                "--start",
                "0:20",
                "--end",
                "0:10",
                "--hashtags",
                "#Test",
                "--quote",
                "Test",
                "--output",
                str(self.out_dir / "bad.mp4"),
            ],
            cwd=str(REPO_ROOT),
            env=_subprocess_isolated_env(self.out_dir),
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        self.assertNotEqual(proc.returncode, 0)

        with self.assertRaises(SSRFError):
            clipmaker.download_clip("--exec=touch /tmp/pwn", "0:00", "0:05", self.tmp_dir / "x.mp4")

        captured_cmds: list[list[str]] = []
        fake_pin = PinnedTarget("https://example.com/v.mp4", "https", "example.com", 443, "example.com", "/v.mp4", 2, ("93.184.216.34", 443), False)
        with (
            patch.object(clipmaker, "validate_and_pin_url", return_value=fake_pin),
            patch.object(clipmaker, "run", side_effect=lambda cmd, **_k: captured_cmds.append(list(cmd))),
        ):
            clipmaker.download_clip("https://example.com/v.mp4", "0:00", "0:05", self.tmp_dir / "x.mp4")
        argv = captured_cmds[0]
        self.assertIn("--", argv, f"Expected '--' separator before URL in yt-dlp argv: {argv}")
        self.assertLess(argv.index("--"), argv.index("https://example.com/v.mp4"))

    def test_t2_f13_mcp_and_acp_error_handling(self) -> None:
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        mcp_py = _active_mcp_python()
        env = _subprocess_isolated_env(self.out_dir)

        async def _mcp_err() -> bool:
            params = StdioServerParameters(command=mcp_py, args=["mcp_server.py"], env=env, cwd=str(REPO_ROOT))
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                res = await session.call_tool("clipbot_manage_watchlist", {"action": "add"})
                return bool(getattr(res, "is_error", getattr(res, "isError", False)))

        self.assertTrue(asyncio.run(_mcp_err()))

        if HAS_ACP:
            async def _acp_err() -> tuple[str, list[str]]:
                client = _ACPTestClient()
                async with acp.spawn_agent_process(client, _active_cm_python(), "acp_agent.py", env=env, cwd=REPO_ROOT) as (conn, proc):
                    await conn.initialize(protocol_version=acp.PROTOCOL_VERSION)
                    sess = await conn.new_session(cwd=str(REPO_ROOT))
                    resp = await conn.prompt(session_id=sess.sessionId, prompt=[acp.text_block("url: https://example.com\nstart: 0:00")])
                    proc.terminate()
                    await proc.wait()
                    return resp.stopReason, client.messages

            stop_reason, msgs = asyncio.run(_acp_err())
            self.assertEqual(stop_reason, "end_turn")
            self.assertTrue(any(m.startswith("error:") for m in msgs))

    def test_t2_f13_http_api_token_auth_401_and_bearer_x_api_key_200(self) -> None:
        token = "e2e-api-token-xyz"
        with _ephemeral_api_server(self.out_dir, {"CLIPBOT_API_TOKEN": token}) as base_url:
            st_health, _ = _http_json(f"{base_url}/healthz")
            self.assertEqual(st_health, 200)

            st_no_auth, _, hdr_no_auth = _http_json_ex(f"{base_url}/v1/clipbot/drafts")
            self.assertEqual(st_no_auth, 401)
            self.assertIn("Bearer", hdr_no_auth.get("www-authenticate", ""))

            st_bad, _ = _http_json(
                f"{base_url}/v1/clipbot/drafts",
                headers={"Authorization": "Bearer wrong-token"},
            )
            self.assertEqual(st_bad, 401)

            st_mut_unauth, _ = _http_json(
                f"{base_url}/v1/clipbot/watchlists",
                method="POST",
                body={"name": "NoAuth", "source_type": "podcast_rss", "feed_url": "https://example.com/f.xml"},
            )
            self.assertEqual(st_mut_unauth, 401)

            st_bearer, _ = _http_json(
                f"{base_url}/v1/clipbot/drafts",
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(st_bearer, 200)

            st_xkey, _ = _http_json(
                f"{base_url}/v1/clipbot/drafts",
                headers={"X-API-Key": token},
            )
            self.assertEqual(st_xkey, 200)

    def test_t2_f13_http_forwarded_header_remote_ip_401_without_token(self) -> None:
        with _ephemeral_api_server(self.out_dir) as base_url:
            st_ok, _ = _http_json(f"{base_url}/v1/clipbot/drafts")
            self.assertEqual(st_ok, 200)

            st_xff, _ = _http_json(
                f"{base_url}/v1/clipbot/drafts",
                headers={"X-Forwarded-For": "203.0.113.42"},
            )
            self.assertEqual(st_xff, 401)

            st_xreal, _ = _http_json(
                f"{base_url}/v1/clipbot/watchlists",
                method="POST",
                body={"name": "Remote", "source_type": "podcast_rss", "feed_url": "https://example.com/f.xml"},
                headers={"X-Real-IP": "198.51.100.7"},
            )
            self.assertEqual(st_xreal, 401)

    def test_t2_f13_http_origin_referer_and_sec_fetch_site_403(self) -> None:
        wl_body = {"name": "OriginCheck", "source_type": "podcast_rss", "feed_url": "https://example.com/f.xml"}
        with _ephemeral_api_server(self.out_dir, {"CLIPBOT_ALLOWED_ORIGINS": "https://studio.example.com"}) as base_url:
            st_sec, _ = _http_json(
                f"{base_url}/v1/clipbot/watchlists",
                method="POST",
                body=wl_body,
                headers={"Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(st_sec, 403)

            st_org, _ = _http_json(
                f"{base_url}/v1/clipbot/watchlists",
                method="POST",
                body=wl_body,
                headers={"Origin": "https://evil.example"},
            )
            self.assertEqual(st_org, 403)

            st_ref, _ = _http_json(
                f"{base_url}/v1/clipbot/watchlists",
                method="POST",
                body=wl_body,
                headers={"Referer": "https://evil.example/attack.html"},
            )
            self.assertEqual(st_ref, 403)

            st_mal_org, _ = _http_json(
                f"{base_url}/v1/clipbot/watchlists",
                method="POST",
                body=wl_body,
                headers={"Origin": "http://[::1"},
            )
            self.assertEqual(st_mal_org, 403)

            st_mal_ref, _ = _http_json(
                f"{base_url}/v1/clipbot/watchlists",
                method="POST",
                body=wl_body,
                headers={"Referer": "http://[::1"},
            )
            self.assertEqual(st_mal_ref, 403)

            st_allowed, _ = _http_json(
                f"{base_url}/v1/clipbot/watchlists",
                method="POST",
                body=wl_body,
                headers={"Origin": "https://studio.example.com"},
            )
            self.assertEqual(st_allowed, 200)

            st_same, _ = _http_json(
                f"{base_url}/v1/clipbot/watchlists",
                method="POST",
                body=wl_body,
                headers={"Origin": base_url},
            )
            self.assertEqual(st_same, 200)

    def test_t2_f13_http_rate_limit_mutate_429_and_retry_after(self) -> None:
        wl_body = {"name": "RateWL", "source_type": "podcast_rss", "feed_url": "https://example.com/f.xml"}
        with _ephemeral_api_server(
            self.out_dir,
            {"CLIPBOT_RATE_LIMIT_MUTATE": "2", "CLIPBOT_RATE_LIMIT_WINDOW_S": "30"},
        ) as base_url:
            st1, _ = _http_json(f"{base_url}/v1/clipbot/watchlists", method="POST", body=wl_body)
            st2, _ = _http_json(f"{base_url}/v1/clipbot/watchlists", method="POST", body=wl_body)
            st3, payload3, hdrs3 = _http_json_ex(f"{base_url}/v1/clipbot/watchlists", method="POST", body=wl_body)
            self.assertEqual(st1, 200)
            self.assertEqual(st2, 200)
            self.assertEqual(st3, 429, payload3)
            retry_after = hdrs3.get("retry-after", "")
            self.assertTrue(retry_after.isdigit() and int(retry_after) >= 1, f"Missing Retry-After: {hdrs3}")

        # Verify _ephemeral_api_server resets runtime rate-limit state for the next server
        with _ephemeral_api_server(self.out_dir) as base_url:
            st_fresh, _ = _http_json(f"{base_url}/v1/clipbot/watchlists", method="POST", body=wl_body)
            self.assertEqual(st_fresh, 200)

    def test_t2_f13_http_media_root_containment_403(self) -> None:
        allowed_dir = self.tmp_dir / "allowed_media"
        allowed_dir.mkdir(parents=True, exist_ok=True)
        outside_mp4 = self.tmp_dir / "outside.mp4"
        outside_mp4.write_bytes(_Fixtures.solo_offcenter_mp4.read_bytes())

        with _ephemeral_api_server(self.out_dir, {"CLIPBOT_MEDIA_ROOT": str(allowed_dir)}) as base_url:
            st, payload = _http_json(
                f"{base_url}/v1/clipbot/runs",
                method="POST",
                body={"source": str(outside_mp4)},
            )
            self.assertEqual(st, 403, payload)


# ==============================================================================
# TIER 3: CROSS-FEATURE PAIRWISE COMBINATIONS (>=10 combinations)
# ==============================================================================


class TestTier3PairwiseCombinations(_BaseE2ETest):
    def test_t3_01_watchlist_poll_split_screen_boxed_review_trim_qa_hmac_handoff(self) -> None:
        received: dict = {}
        get_paths: list[str] = []

        class CombinedServer(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                get_paths.append(self.path)
                if self.path == "/ep.mp4":
                    data = _Fixtures.two_speaker_mp4.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                host_hdr = self.headers.get("Host") or f"127.0.0.1:{self.server.server_port}"  # type: ignore[attr-defined]
                rss = (
                    f"<?xml version='1.0'?><rss version='2.0'><channel><title>Pair1</title>"
                    f"<item><guid>p1-ep1</guid><title>Pair 1 Ep</title><enclosure url='http://{host_hdr}/ep.mp4'/></item>"
                    f"</channel></rss>"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/rss+xml")
                self.send_header("Content-Length", str(len(rss)))
                self.end_headers()
                self.wfile.write(rss)

            def do_POST(self) -> None:
                ln = int(self.headers.get("Content-Length", "0"))
                received["raw"] = self.rfile.read(ln)
                received["sig"] = self.headers.get("X-ClipBot-Signature")
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        pipe = ClipBotPipeline(self.out_dir)
        tr = clipbot_asr.transcribe_from_srt(_Fixtures.two_speaker_srt.read_text(encoding="utf-8"))
        pipe._transcriber = lambda *_a, **_k: tr

        with _local_http_server(CombinedServer) as (base_url, _):
            wl = pipe.store.save_watchlist(
                WatchlistRecord(
                    id="wl_t3_1",
                    name="Pairwise 1",
                    source_type="podcast_rss",
                    feed_url=f"{base_url}/feed.xml",
                    min_seconds=20,
                    max_seconds=35,
                    max_clips=1,
                    layout="split_screen",
                    caption_style="boxed",
                )
            )
            real_scout_pin = clipbot_scout.validate_and_pin_url
            real_scout_req = clipbot_scout.request_bytes
            real_asr_pin = clipbot_asr.validate_and_pin_url

            def _allow_local_scout_pin(url, *, allow_http=False, allow_loopback=False):
                return real_scout_pin(url, allow_http=True, allow_loopback=url.startswith("http://127.0.0.1:"))

            def _allow_local_scout_req(url, **kw):
                if url.startswith("http://127.0.0.1:"):
                    kw["allow_loopback"] = True
                return real_scout_req(url, **kw)

            def _allow_local_asr_pin(url, *, allow_http=False, allow_loopback=False):
                return real_asr_pin(url, allow_http=True, allow_loopback=url.startswith("http://127.0.0.1:"))

            with (
                patch.object(clipbot_scout, "validate_and_pin_url", side_effect=_allow_local_scout_pin),
                patch.object(clipbot_scout, "request_bytes", side_effect=_allow_local_scout_req),
                patch.object(clipbot_asr, "validate_and_pin_url", side_effect=_allow_local_asr_pin),
            ):
                created = pipe.poll_watchlist(wl.id)
            self.assertIn("/feed.xml", get_paths)
            self.assertIn("/ep.mp4", get_paths)
            self.assertEqual(len(created), 1)
            d = created[0]
            self.assertEqual(d.layout_used, "split_screen")
            self.assertEqual(d.caption_style, "boxed")
            pipe.review_draft(d.id, "rejected")
            trimmed = pipe.trim_draft(d.id, start_ms=0, end_ms=_Fixtures.two_spk_trim_end_ms, caption_style="pop")
            self.assertEqual(trimmed.status, "draft")
            self.assertTrue(trimmed.qa["passed"], f"Trimmed QA failed: {trimmed.qa}")
            pipe.review_draft(d.id, "approved")
            with _isolated_env(self.out_dir, {"CLIPBOT_WEBHOOK_SECRET": "t3-sec"}):
                receipt = pipe.handoff_draft(d.id, target="webhook", webhook_url=f"{base_url}/hook")
        self.assertTrue(receipt.ok)
        self.assertEqual(received["sig"], "sha256=" + hmac.new(b"t3-sec", received["raw"], hashlib.sha256).hexdigest())

    def test_t3_02_deepgram_http_to_moments_to_speaker_crop_sweep(self) -> None:
        tr = clipbot_asr.transcribe_from_srt(_Fixtures.solo_srt.read_text(encoding="utf-8"))
        dg_words = [
            {"word": w.text, "punctuated_word": w.text, "start": w.start_ms / 1000.0, "end": w.end_ms / 1000.0, "speaker": w.speaker}
            for w in tr.words
        ]

        class DG(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"results": {"channels": [{"detected_language": "en", "alternatives": [{"words": dg_words}]}]}}).encode())

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(DG) as (base_url, _):
            real_req = clipbot_asr.request_bytes

            def _local_dg(url, **kw):
                if url.startswith("http://127.0.0.1:"):
                    kw["allow_http"] = True
                    kw["allow_loopback"] = True
                return real_req(url, **kw)

            with (
                _isolated_env(self.out_dir, {"DEEPGRAM_API_KEY": "dg-t3"}),
                patch.object(clipbot_asr, "DEEPGRAM_LISTEN_URL", f"{base_url}/v1/listen"),
                patch.object(clipbot_asr, "request_bytes", side_effect=_local_dg),
            ):
                pipe = ClipBotPipeline(self.out_dir)
                drafts = pipe.run(
                    PipelineRunRequest(
                        source=str(_Fixtures.solo_offcenter_mp4),
                        asr_provider="deepgram",
                        min_seconds=20,
                        max_seconds=35,
                        max_clips=1,
                        layout="speaker_crop",
                        caption_style="sweep",
                    )
                )
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0].asr_provider, "deepgram:nova-3")
        self.assertEqual(drafts[0].layout_used, "speaker_crop")
        self.assertEqual(drafts[0].caption_style, "sweep")
        _assert_valid_9x16_mp4(self, Path(drafts[0].mp4_path), drafts[0].duration_ms)

    def test_t3_03_srt_acoustic_diarize_to_quote_card_highlight_to_notion_handoff(self) -> None:
        untagged = re.sub(r"\[Speaker \d+\]:\s*", "", _Fixtures.two_speaker_srt.read_text(encoding="utf-8"))
        srt_untagged = self.tmp_dir / "untagged.srt"
        srt_untagged.write_text(untagged, encoding="utf-8")

        pipe = ClipBotPipeline(self.out_dir)
        d = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.two_speaker_mp4),
                srt_path=str(srt_untagged),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="quote_card",
                caption_style="highlight",
            )
        )[0]
        self.assertGreaterEqual(len(d.speakers), 2)
        self.assertEqual(d.layout_used, "quote_card")
        pipe.review_draft(d.id, "approved")

        class Notion(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"id":"pg-t3-03"}')

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(Notion) as (base_url, _):
            real_req = clipbot_handoff.request_bytes

            def _redir(url, **kw):
                if url.startswith("https://api.notion.com/"):
                    url = f"{base_url}/v1/pages"
                    kw["allow_http"] = True
                    kw["allow_loopback"] = True
                return real_req(url, **kw)

            with (
                _isolated_env(self.out_dir, {"NOTION_API_KEY": "ntok", "NOTION_DATABASE_ID": "ndb"}),
                patch.object(clipbot_handoff, "request_bytes", side_effect=_redir),
            ):
                rec = pipe.handoff_draft(d.id, target="notion")
        self.assertTrue(rec.ok)
        self.assertEqual(rec.external_id, "pg-t3-03")

    def test_t3_04_http_sync_run_reject_reapprove_and_webhook_handoff(self) -> None:
        class Hook(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(Hook) as (hook_base, _), _ephemeral_api_server(self.out_dir) as base_url:
            _, run_res = _http_json(
                f"{base_url}/v1/clipbot/runs?sync=true",
                method="POST",
                body={"source": str(_Fixtures.solo_offcenter_mp4), "srt_path": str(_Fixtures.solo_srt), "min_seconds": 20, "max_seconds": 35, "max_clips": 1},
            )
            did = run_res["draft_ids"][0]
            st_rej, _ = _http_json(f"{base_url}/v1/clipbot/drafts/{did}/review", method="POST", body={"decision": "rejected"})
            self.assertEqual(st_rej, 200)
            st409, _ = _http_json(f"{base_url}/v1/clipbot/drafts/{did}/handoff", method="POST", body={"target": "webhook", "webhook_url": f"{hook_base}/h"})
            self.assertEqual(st409, 409)
            st_app, _ = _http_json(f"{base_url}/v1/clipbot/drafts/{did}/review", method="POST", body={"decision": "approved"})
            self.assertEqual(st_app, 200)
            st200, ho = _http_json(f"{base_url}/v1/clipbot/drafts/{did}/handoff", method="POST", body={"target": "webhook", "webhook_url": f"{hook_base}/h"})
            self.assertEqual(st200, 200)
            self.assertTrue(ho["ok"])

    def test_t3_05_http_trim_resets_approved_to_draft_and_re_verifies_qa(self) -> None:
        with _ephemeral_api_server(self.out_dir) as base_url:
            _, run_res = _http_json(
                f"{base_url}/v1/clipbot/runs?sync=true",
                method="POST",
                body={"source": str(_Fixtures.solo_offcenter_mp4), "srt_path": str(_Fixtures.solo_srt), "min_seconds": 20, "max_seconds": 35, "max_clips": 1},
            )
            did = run_res["draft_ids"][0]
            st_app, _ = _http_json(f"{base_url}/v1/clipbot/drafts/{did}/review", method="POST", body={"decision": "approved"})
            self.assertEqual(st_app, 200)
            st, trimmed = _http_json(
                f"{base_url}/v1/clipbot/drafts/{did}/trim",
                method="POST",
                body={"start_ms": 0, "end_ms": _Fixtures.solo_trim_end_ms, "caption_style": "boxed"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(trimmed["status"], "draft")
            self.assertTrue(trimmed["qa"]["passed"])
            st_ho, _ = _http_json(f"{base_url}/v1/clipbot/drafts/{did}/handoff", method="POST", body={"target": "webhook", "webhook_url": "http://127.0.0.1:9/h"})
            self.assertEqual(st_ho, 409)

    def test_t3_06_cli_run_to_http_api_drafts_and_video_srt_download(self) -> None:
        env = _subprocess_isolated_env(self.out_dir)
        proc = subprocess.run(
            [
                sys.executable,
                "clipbot_cli.py",
                "--output-dir",
                str(self.out_dir),
                "run",
                str(_Fixtures.solo_offcenter_mp4),
                "--srt",
                str(_Fixtures.solo_srt),
                "--min-seconds",
                "20",
                "--max-seconds",
                "35",
                "--max-clips",
                "1",
                "--layout",
                "speaker_crop",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        )
        did = json.loads(proc.stdout)["drafts"][0]["id"]
        with _ephemeral_api_server(self.out_dir) as base_url:
            st, got = _http_json(f"{base_url}/v1/clipbot/drafts/{did}")
            self.assertEqual(st, 200)
            self.assertEqual(got["id"], did)
            st_v, vb, _ = _http_bytes(f"{base_url}/v1/clipbot/drafts/{did}/video")
            st_s, sb, _ = _http_bytes(f"{base_url}/v1/clipbot/drafts/{did}/srt")
            self.assertEqual(st_v, 200)
            self.assertEqual(st_s, 200)
            self.assertGreater(len(vb), 10_000)
            self.assertIn("-->", sb.decode("utf-8"))

    def test_t3_07_mcp_stdio_run_and_review_to_cli_handoff(self) -> None:
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        mcp_py = _active_mcp_python()
        env = _subprocess_isolated_env(self.out_dir)

        async def _mcp_flow() -> str:
            params = StdioServerParameters(command=mcp_py, args=["mcp_server.py"], env=env, cwd=str(REPO_ROOT))
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                r = await session.call_tool(
                    "clipbot_run",
                    {"source": str(_Fixtures.solo_offcenter_mp4), "srt_path": str(_Fixtures.solo_srt), "min_seconds": 20, "max_seconds": 35, "max_clips": 1, "layout": "speaker_crop"},
                )
                did = json.loads(r.content[0].text)["drafts"][0]["id"]
                await session.call_tool("clipbot_review_draft", {"draft_id": did, "decision": "approved"})
                return did

        did = asyncio.run(_mcp_flow())

        class Hook(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(Hook) as (hook_base, _):
            proc = subprocess.run(
                [sys.executable, "clipbot_cli.py", "--output-dir", str(self.out_dir), "handoff", did, "--target", "webhook", "--webhook-url", f"{hook_base}/hook"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            receipt = json.loads(proc.stdout)
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["draft_id"], did)

    @unittest.skipUnless(HAS_ACP, "agent-client-protocol (acp) not installed in active interpreter")
    def test_t3_08_acp_clipbot_run_to_http_api_inspect_and_trim(self) -> None:
        env = _subprocess_isolated_env(self.out_dir)

        async def _acp_run() -> None:
            client = _ACPTestClient()
            async with acp.spawn_agent_process(client, _active_cm_python(), "acp_agent.py", env=env, cwd=REPO_ROOT) as (conn, proc):
                await conn.initialize(protocol_version=acp.PROTOCOL_VERSION)
                sess = await conn.new_session(cwd=str(REPO_ROOT))
                await conn.prompt(
                    session_id=sess.sessionId,
                    prompt=[acp.text_block(f"mode: clipbot\nsource: {_Fixtures.solo_offcenter_mp4}\nsrt_path: {_Fixtures.solo_srt}\nmin_seconds: 20\nmax_seconds: 35\nmax_clips: 1\n")],
                )
                proc.terminate()
                await proc.wait()

        asyncio.run(_acp_run())
        with _ephemeral_api_server(self.out_dir) as base_url:
            st, listed = _http_json(f"{base_url}/v1/clipbot/drafts")
            self.assertEqual(st, 200)
            did = listed["drafts"][0]["id"]
            st_t, trimmed = _http_json(f"{base_url}/v1/clipbot/drafts/{did}/trim", method="POST", body={"start_ms": 0, "end_ms": _Fixtures.solo_trim_end_ms})
            self.assertEqual(st_t, 200)
            self.assertEqual(trimmed["status"], "draft")

    def test_t3_09_portrait_video_requesting_split_screen_with_srt_and_pop(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        draft = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.portrait_mp4),
                srt_path=str(_Fixtures.portrait_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="split_screen",
                caption_style="pop",
            )
        )[0]
        self.assertEqual(draft.layout_used, "speaker_crop")
        _assert_valid_9x16_mp4(self, Path(draft.mp4_path), draft.duration_ms)
        _assert_valid_sidecars(self, Path(draft.srt_path), Path(draft.vtt_path), draft.quote_text)

    def test_t3_10_watchlist_poll_two_episodes_one_missing_one_valid(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        wl = pipe.store.save_watchlist(
            WatchlistRecord(id="wl_t3_10", name="Resilient", source_type="podcast_rss", feed_url="https://example.com/r.xml", min_seconds=20, max_seconds=35, max_clips=1)
        )
        tr = clipbot_asr.transcribe_from_srt(_Fixtures.solo_srt.read_text(encoding="utf-8"))
        pipe._transcriber = lambda *_a, **_k: tr
        with self.assertRaises(FileNotFoundError):
            pipe.poll_watchlist(
                wl.id,
                scout_fn=lambda _u, _t, limit=3: [
                    ScoutItem("ep-ok", "OK", str(_Fixtures.solo_offcenter_mp4)),
                    ScoutItem("ep-missing", "Missing", str(self.tmp_dir / "absent.mp4")),
                ],
            )
        self.assertEqual(len(pipe.store.list_drafts()), 1)
        self.assertTrue(pipe.store.is_watchlist_item_seen(wl.id, "ep-ok"))
        self.assertFalse(pipe.store.is_watchlist_item_seen(wl.id, "ep-missing"))
        wl_after = pipe.store.get_watchlist(wl.id)
        self.assertIsNotNone(wl_after)
        assert wl_after is not None
        self.assertTrue(bool(wl_after.last_error))
        self.assertIsNotNone(wl_after.last_checked_at)
        with pipe.store._connect() as conn:
            lock_row = conn.execute(
                "SELECT poll_locked_until, poll_lock_owner FROM watchlists WHERE id = ?",
                (wl.id,),
            ).fetchone()
        self.assertIsNotNone(lock_row)
        self.assertIsNone(lock_row["poll_locked_until"])
        self.assertIsNone(lock_row["poll_lock_owner"])
        retried = pipe.poll_watchlist(
            wl.id,
            scout_fn=lambda _u, _t, limit=3: [ScoutItem("ep-ok", "OK", str(_Fixtures.solo_offcenter_mp4))],
        )
        self.assertEqual(retried, [])
        self.assertEqual(len(pipe.store.list_drafts()), 1)
        wl_cleared = pipe.store.get_watchlist(wl.id)
        assert wl_cleared is not None
        self.assertIsNone(wl_cleared.last_error)

    def test_t3_11_multi_clip_long_recording_non_overlapping_and_status_filter(self) -> None:
        pipe = ClipBotPipeline(self.out_dir)
        drafts = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.long_multi_mp4),
                srt_path=str(_Fixtures.long_multi_srt),
                min_seconds=20,
                max_seconds=32,
                max_clips=2,
                layout="auto",
            )
        )
        self.assertEqual(len(drafts), 2)
        self.assertLessEqual(drafts[0].end_ms, drafts[1].start_ms)
        pipe.review_draft(drafts[0].id, "approved")
        self.assertEqual(len(pipe.store.list_drafts(status="approved")), 1)
        self.assertEqual(len(pipe.store.list_drafts(status="draft")), 1)

    def test_t3_12_legacy_clipmaker_and_clipbot_share_output_dir_without_collision(self) -> None:
        legacy_mp4 = self.out_dir / "legacy_manual.mp4"
        clipmaker.build_video(_Fixtures.solo_offcenter_mp4, "#Legacy #Quote", "Ship ugly prototypes every week", "Ship", legacy_mp4)
        pipe = ClipBotPipeline(self.out_dir)
        drafts = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.solo_offcenter_mp4),
                srt_path=str(_Fixtures.solo_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="quote_card",
            )
        )
        self.assertTrue(legacy_mp4.is_file())
        self.assertTrue(Path(drafts[0].mp4_path).is_file())
        self.assertNotEqual(legacy_mp4.resolve(), Path(drafts[0].mp4_path).resolve())


# ==============================================================================
# TIER 4: REAL-WORLD APPLICATION SCENARIOS (All 5 scenarios)
# ==============================================================================


class TestTier4RealWorldScenarios(_BaseE2ETest):
    def test_t4_01_two_speaker_podcast_interview_end_to_end(self) -> None:
        """Scenario 1: 2-speaker 16:9 /usr/bin/say interview -> faster-whisper -> split_screen -> review -> approve -> HMAC webhook."""
        received: dict = {}

        class Webhook(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                ln = int(self.headers.get("Content-Length", "0"))
                received["raw"] = self.rfile.read(ln)
                received["sig"] = self.headers.get("X-ClipBot-Signature")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"accepted":true}')

            def log_message(self, *args) -> None:
                pass

        pipe = ClipBotPipeline(self.out_dir)
        if importlib.util.find_spec("faster_whisper") is not None:
            with _isolated_env(self.out_dir, {"CLIPBOT_WHISPER_MODEL": "tiny.en", "HF_HUB_OFFLINE": "1"}):
                drafts = pipe.run(
                    PipelineRunRequest(
                        source=str(_Fixtures.two_speaker_mp4),
                        asr_provider="faster-whisper",
                        min_seconds=20,
                        max_seconds=35,
                        max_clips=1,
                        layout="auto",
                        caption_style="pop",
                    )
                )
        else:
            if not FF_PYTHON.is_file():
                self.skipTest("faster-whisper not available in active or FilmFusion venv")
            code = (
                "import sys; "
                "from pathlib import Path; "
                "from clipbot.models import PipelineRunRequest; "
                "from clipbot.pipeline import ClipBotPipeline; "
                "ClipBotPipeline(Path(sys.argv[1])).run("
                "PipelineRunRequest("
                "source=sys.argv[2], asr_provider='faster-whisper', "
                "min_seconds=20, max_seconds=35, max_clips=1, layout='auto', caption_style='pop'"
                "))"
            )
            env = _subprocess_isolated_env(
                self.out_dir,
                {
                    "PYTHONPATH": str(REPO_ROOT),
                    "HF_HUB_OFFLINE": "1",
                    "CLIPBOT_WHISPER_MODEL": "tiny.en",
                },
            )
            proc = subprocess.run(
                [str(FF_PYTHON), "-c", code, str(self.out_dir), str(_Fixtures.two_speaker_mp4)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"Scenario 1 faster-whisper pipeline failed:\n{proc.stderr.strip()}")
            drafts = pipe.store.list_drafts()
        self.assertEqual(len(drafts), 1)
        d = drafts[0]
        self.assertEqual(d.asr_provider, "faster-whisper:tiny.en")
        self.assertEqual(d.status, "draft")
        self.assertEqual(d.layout_used, "split_screen")
        self.assertGreaterEqual(len(d.speakers), 2)
        self.assertTrue(d.qa["passed"], f"Scenario 1 QA failed: {d.qa}")
        _assert_valid_9x16_mp4(self, Path(d.mp4_path), d.duration_ms)
        _assert_valid_sidecars(self, Path(d.srt_path), Path(d.vtt_path), d.quote_text)

        approved = pipe.review_draft(d.id, "approved", title="Founders Launch Truth")
        self.assertEqual(approved.status, "approved")

        with _local_http_server(Webhook) as (hook_base, _), _isolated_env(
            self.out_dir, {"CLIPBOT_WEBHOOK_SECRET": "scenario1-secret"}
        ):
            receipt = pipe.handoff_draft(d.id, target="webhook", webhook_url=f"{hook_base}/webhook", publish_mode="draft")
        self.assertTrue(receipt.ok)
        expected_sig = "sha256=" + hmac.new(b"scenario1-secret", received["raw"], hashlib.sha256).hexdigest()
        self.assertEqual(received["sig"], expected_sig)
        payload = json.loads(received["raw"].decode("utf-8"))
        self.assertFalse(payload["auto_publish"])
        self.assertEqual(payload["publish_mode"], "draft")
        self.assertEqual(pipe.store.get_draft(d.id).status, "handed_off")

    def test_t4_02_solo_talking_head_keynote_trim_and_notion_handoff(self) -> None:
        """Scenario 2: Solo talking-head keynote -> speaker_crop + highlight -> trim -> QA re-verify -> Notion handoff."""
        pipe = ClipBotPipeline(self.out_dir)
        d = pipe.run(
            PipelineRunRequest(
                source=str(_Fixtures.solo_offcenter_mp4),
                srt_path=str(_Fixtures.solo_srt),
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="speaker_crop",
                caption_style="highlight",
            )
        )[0]
        self.assertEqual(d.layout_used, "speaker_crop")
        self.assertEqual(d.caption_style, "highlight")
        self.assertTrue(d.qa["passed"])

        pipe.review_draft(d.id, "approved")
        trimmed = pipe.trim_draft(d.id, start_ms=0, end_ms=_Fixtures.solo_trim_end_ms)
        self.assertEqual(trimmed.status, "draft")
        self.assertTrue(trimmed.qa["passed"], f"Trim QA failed: {trimmed.qa}")
        _assert_valid_9x16_mp4(self, Path(trimmed.mp4_path), trimmed.duration_ms)

        pipe.review_draft(d.id, "approved", title="Keynote Highlight")
        notion_reqs: list[dict] = []

        class NotionSrv(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                ln = int(self.headers.get("Content-Length", "0"))
                notion_reqs.append(
                    {
                        "auth": self.headers.get("Authorization"),
                        "version": self.headers.get("Notion-Version"),
                        "body": json.loads(self.rfile.read(ln).decode("utf-8")),
                    }
                )
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"id":"notion-keynote-1"}')

            def log_message(self, *args) -> None:
                pass

        with _local_http_server(NotionSrv) as (base_url, _):
            real_req = clipbot_handoff.request_bytes

            def _redir(url, **kw):
                if url.startswith("https://api.notion.com/"):
                    url = f"{base_url}/v1/pages"
                    kw["allow_http"] = True
                    kw["allow_loopback"] = True
                return real_req(url, **kw)

            with (
                _isolated_env(self.out_dir, {"NOTION_API_KEY": "secret-keynote", "NOTION_DATABASE_ID": "db-keynote"}),
                patch.object(clipbot_handoff, "request_bytes", side_effect=_redir),
            ):
                receipt = pipe.handoff_draft(d.id, target="notion", publish_mode="draft")
        self.assertTrue(receipt.ok)
        self.assertEqual(receipt.external_id, "notion-keynote-1")
        self.assertEqual(notion_reqs[0]["auth"], "Bearer secret-keynote")
        self.assertEqual(pipe.store.get_draft(d.id).status, "handed_off")

    def test_t4_03_recurring_podcast_rss_incremental_poll_dedup(self) -> None:
        """Scenario 3: Recurring RSS show with multiple episodes & incremental new episode poll (zero duplicates)."""
        episodes = [
            ScoutItem("rss-ep-1", "Ep 1", str(_Fixtures.solo_offcenter_mp4)),
            ScoutItem("rss-ep-2", "Ep 2", str(_Fixtures.two_speaker_mp4)),
        ]
        pipe = ClipBotPipeline(self.out_dir)
        wl = pipe.store.save_watchlist(
            WatchlistRecord(
                id="wl_show",
                name="Weekly Show",
                source_type="podcast_rss",
                feed_url="https://example.com/weekly.xml",
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
            )
        )
        tr_solo = clipbot_asr.transcribe_from_srt(_Fixtures.solo_srt.read_text(encoding="utf-8"))
        tr_two = clipbot_asr.transcribe_from_srt(_Fixtures.two_speaker_srt.read_text(encoding="utf-8"))
        pipe._transcriber = lambda media_path, *_a, **_k: tr_two if "two_speaker" in str(media_path) else tr_solo

        first = pipe.poll_watchlist(wl.id, scout_fn=lambda _u, _t, limit=3: list(episodes))
        self.assertEqual(len(first), 2)
        second = pipe.poll_watchlist(wl.id, scout_fn=lambda _u, _t, limit=3: list(episodes))
        self.assertEqual(len(second), 0)

        episodes.append(ScoutItem("rss-ep-3", "Ep 3", str(_Fixtures.solo_offcenter_mp4)))
        third = pipe.poll_watchlist(wl.id, scout_fn=lambda _u, _t, limit=3: list(episodes))
        self.assertEqual(len(third), 1)
        self.assertEqual(len(pipe.store.list_drafts()), 3)
        self.assertEqual(pipe.store.get_watchlist(wl.id).seen_ids, ["rss-ep-1", "rss-ep-2", "rss-ep-3"])

    def test_t4_04_audio_only_podcast_rss_and_quote_card_sidecars(self) -> None:
        """Scenario 4: Audio-only podcast RSS episode / SRT-driven transcript -> quote_card + .srt/.vtt sidecars."""
        pipe = ClipBotPipeline(self.out_dir)
        wl = pipe.store.save_watchlist(
            WatchlistRecord(
                id="wl_audio",
                name="Audio Pod",
                source_type="podcast_rss",
                feed_url="https://example.com/audio.xml",
                min_seconds=20,
                max_seconds=35,
                max_clips=1,
                layout="quote_card",
            )
        )
        tr = clipbot_asr.transcribe_from_srt(_Fixtures.two_speaker_srt.read_text(encoding="utf-8"), wav_path=_Fixtures.speech_2spk_wav)
        pipe._transcriber = lambda *_a, **_k: tr
        drafts = pipe.poll_watchlist(
            wl.id,
            scout_fn=lambda _u, _t, limit=3: [ScoutItem("audio-ep-1", "Audio Pod Ep 1", str(_Fixtures.podcast_mp3))],
        )
        self.assertEqual(len(drafts), 1)
        d = drafts[0]
        self.assertEqual(d.layout_used, "quote_card")
        _assert_valid_9x16_mp4(self, Path(d.mp4_path), d.duration_ms)
        _assert_valid_sidecars(self, Path(d.srt_path), Path(d.vtt_path), d.quote_text)

    def test_t4_05_multi_surface_persistence_and_concurrency(self) -> None:
        """Scenario 5: Concurrent pipeline runs + HTTP API + CLI + MCP (+ ACP) querying same isolated SQLite DB."""
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        ClipBotPipeline(self.out_dir)

        def _run_concurrent(src: Path, srt: Path) -> list[str]:
            res = ClipBotPipeline(self.out_dir).run(
                PipelineRunRequest(source=str(src), srt_path=str(srt), min_seconds=20, max_seconds=35, max_clips=1, layout="speaker_crop")
            )
            return [r.id for r in res]

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_run_concurrent, _Fixtures.solo_offcenter_mp4, _Fixtures.solo_srt)
            f2 = pool.submit(_run_concurrent, _Fixtures.two_speaker_mp4, _Fixtures.two_speaker_srt)
            created_ids = f1.result(timeout=120) + f2.result(timeout=120)
        self.assertEqual(len(created_ids), 2)

        with _ephemeral_api_server(self.out_dir) as base_url:
            st, http_drafts = _http_json(f"{base_url}/v1/clipbot/drafts")
            self.assertEqual(st, 200)
            self.assertEqual(sorted(d["id"] for d in http_drafts["drafts"]), sorted(created_ids))

            env = _subprocess_isolated_env(self.out_dir)
            cli_proc = subprocess.run(
                [sys.executable, "clipbot_cli.py", "--output-dir", str(self.out_dir), "drafts"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
            cli_ids = [d["id"] for d in json.loads(cli_proc.stdout)["drafts"]]
            self.assertEqual(sorted(cli_ids), sorted(created_ids))

            mcp_py = _active_mcp_python()

            async def _mcp_list() -> list[str]:
                params = StdioServerParameters(command=mcp_py, args=["mcp_server.py"], env=env, cwd=str(REPO_ROOT))
                async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                    await session.initialize()
                    res = await session.call_tool("clipbot_list_drafts", {"limit": 10})
                    return [d["id"] for d in json.loads(res.content[0].text)["drafts"]]

            self.assertEqual(sorted(asyncio.run(_mcp_list())), sorted(created_ids))

            if HAS_ACP:
                async def _acp_add() -> None:
                    client = _ACPTestClient()
                    async with acp.spawn_agent_process(client, _active_cm_python(), "acp_agent.py", env=env, cwd=REPO_ROOT) as (conn, proc):
                        await conn.initialize(protocol_version=acp.PROTOCOL_VERSION)
                        sess = await conn.new_session(cwd=str(REPO_ROOT))
                        await conn.prompt(
                            session_id=sess.sessionId,
                            prompt=[acp.text_block(f"mode: clipbot\nsource: {_Fixtures.solo_offcenter_mp4}\nsrt_path: {_Fixtures.solo_srt}\nmin_seconds: 20\nmax_seconds: 35\nmax_clips: 1\n")],
                        )
                        proc.terminate()
                        await proc.wait()

                asyncio.run(_acp_add())
                _, after_acp = _http_json(f"{base_url}/v1/clipbot/drafts")
                self.assertEqual(len(after_acp["drafts"]), 3)


if __name__ == "__main__":
    unittest.main()
