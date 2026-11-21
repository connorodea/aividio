"""ACP (Agent Client Protocol) agent exposing clip-machine + Grok-style Clip Bot.

Supports two prompt modes (plain text, one `key: value` per line):

1) Manual quote-clip mode (legacy):
    url: https://youtube.com/watch?v=...
    start: 0:12
    end: 0:25
    hashtags: #foo #bar
    quote: some quote text
    highlight: word          (optional)

2) Auto-highlight Clip Bot mode (`mode: clipbot` or `source: ...`):
    mode: clipbot
    source: /path/to/interview.mp4 (or https://...)
    asr: auto                (auto | deepgram | faster-whisper | srt)
    layout: auto             (auto | speaker_crop | split_screen | quote_card)
    caption_style: pop       (pop | highlight | boxed | sweep)
    min_seconds: 20
    max_seconds: 90
    max_clips: 3
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import uuid
from collections import OrderedDict
from pathlib import Path

import acp

from clipbot.models import PipelineRunRequest
from clipbot.netguard import (
    resolve_allowed_media_roots,
    sanitize_error_message,
    validate_and_pin_url,
)
from clipbot.pipeline import ClipBotPipeline
from clipmaker import build_video, download_clip, parse_time

WORKSPACE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", WORKSPACE_DIR / "outputs"))
MAX_SESSIONS = 500

REQUIRED_FIELDS = ("url", "start", "end", "hashtags", "quote")
CLIPBOT_KEYS = (
    "mode",
    "source",
    "asr",
    "layout",
    "caption_style",
    "language",
    "hashtags",
    "min_seconds",
    "max_seconds",
    "max_clips",
    "srt_path",
)
_VALID_ASR = frozenset({"auto", "deepgram", "faster-whisper", "srt"})
_VALID_LAYOUT = frozenset({"auto", "speaker_crop", "split_screen", "quote_card"})
_VALID_STYLE = frozenset({"pop", "highlight", "boxed", "sweep"})


def _output_dir() -> Path:
    out = Path(os.environ.get("CLIPBOT_OUTPUT_DIR", OUTPUT_DIR))
    out.mkdir(parents=True, exist_ok=True)
    return out


def _allowed_roots() -> list[Path]:
    return resolve_allowed_media_roots(_output_dir(), WORKSPACE_DIR)


def parse_prompt(prompt: list) -> dict:
    text = "\n".join(
        block.text for block in prompt if getattr(block, "type", None) == "text"
    )
    fields: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key in REQUIRED_FIELDS + ("highlight",) + CLIPBOT_KEYS:
            fields[key] = value

    if fields.get("mode") == "clipbot" or "source" in fields:
        if not fields.get("source"):
            raise ValueError("missing required field(s): source")
        fields["mode"] = "clipbot"
        asr = fields.get("asr", "auto")
        if asr not in _VALID_ASR:
            raise ValueError(f"invalid asr provider: {asr}")
        layout = fields.get("layout", "auto")
        if layout not in _VALID_LAYOUT:
            raise ValueError(f"invalid layout: {layout}")
        style = fields.get("caption_style", "pop")
        if style not in _VALID_STYLE:
            raise ValueError(f"invalid caption_style: {style}")
        try:
            min_s = int(fields.get("min_seconds", 20))
            max_s = int(fields.get("max_seconds", 90))
            max_c = int(fields.get("max_clips", 3))
        except ValueError as exc:
            raise ValueError("min_seconds, max_seconds, and max_clips must be integers") from exc
        if min_s < 5 or max_s > 300 or min_s > max_s:
            raise ValueError("clip bounds must satisfy 5 <= min_seconds <= max_seconds <= 300")
        if max_c < 1 or max_c > 20:
            raise ValueError("max_clips must be between 1 and 20")
        return fields

    missing = [f for f in REQUIRED_FIELDS if f not in fields]
    if missing:
        raise ValueError(f"missing required field(s): {', '.join(missing)}")

    url = fields["url"].strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("url must use http:// or https://")
    s_sec = parse_time(fields["start"])
    e_sec = parse_time(fields["end"])
    if e_sec <= s_sec:
        raise ValueError("end timestamp must be after start timestamp")
    return fields


def render_clip(fields: dict) -> str:
    out_dir = _output_dir()
    if fields.get("mode") == "clipbot":
        pipe = ClipBotPipeline(out_dir)
        drafts = pipe.run(
            PipelineRunRequest(
                source=fields["source"],
                asr_provider=fields.get("asr", "auto"),  # type: ignore[arg-type]
                layout=fields.get("layout", "auto"),  # type: ignore[arg-type]
                caption_style=fields.get("caption_style", "pop"),  # type: ignore[arg-type]
                language=fields.get("language") or None,
                hashtags=fields.get("hashtags") or "#Clips #Podcast #Highlights",
                min_seconds=int(fields.get("min_seconds", 20)),
                max_seconds=int(fields.get("max_seconds", 90)),
                max_clips=int(fields.get("max_clips", 3)),
                srt_path=fields.get("srt_path"),
            ),
            allowed_roots=_allowed_roots(),
        )
        lines = [f"Created {len(drafts)} draft clip(s) (review required before publishing):"]
        for d in drafts:
            lines.append(
                f"  [{d.id}] {d.title} ({d.duration_ms / 1000:.1f}s, virality {d.virality['total']}/100, {d.layout_used}) -> {d.mp4_path}"
            )
        return "\n".join(lines)

    validate_and_pin_url(fields["url"], allow_http=True, allow_loopback=False)
    output = out_dir / f"{uuid.uuid4().hex}.mp4"
    with tempfile.TemporaryDirectory() as td:
        trimmed = Path(td) / "trimmed.mp4"
        download_clip(fields["url"], fields["start"], fields["end"], trimmed)
        build_video(
            trimmed,
            fields["hashtags"],
            fields["quote"],
            fields.get("highlight"),
            output,
        )
    return f"Done: {output}"


class ClipMachineAgent(acp.Agent):
    def __init__(self):
        self.sessions: OrderedDict[str, str] = OrderedDict()
        self.conn: acp.Client | None = None

    def on_connect(self, conn: acp.Client) -> None:
        self.conn = conn

    async def initialize(self, protocol_version, client_capabilities=None, client_info=None, **kwargs):
        return acp.InitializeResponse(
            protocolVersion=acp.PROTOCOL_VERSION,
            agentInfo=acp.schema.Implementation(name="clip-machine", version="0.2.0"),
        )

    async def new_session(self, cwd, additional_directories=None, mcp_servers=None, **kwargs):
        session_id = uuid.uuid4().hex
        while len(self.sessions) >= MAX_SESSIONS:
            self.sessions.popitem(last=False)
        self.sessions[session_id] = cwd
        return acp.NewSessionResponse(sessionId=session_id)

    async def prompt(self, session_id, prompt, **kwargs):
        try:
            fields = parse_prompt(prompt)
        except (ValueError, OverflowError) as e:
            await self.conn.session_update(
                session_id=session_id,
                update=acp.update_agent_message_text(f"error: {sanitize_error_message(e)}"),
            )
            return acp.PromptResponse(stopReason="end_turn")

        status_text = (
            "Running Clip Bot pipeline..."
            if fields.get("mode") == "clipbot"
            else "Downloading and rendering quote clip..."
        )
        await self.conn.session_update(
            session_id=session_id,
            update=acp.update_agent_message_text(status_text),
        )
        try:
            summary = await asyncio.to_thread(render_clip, fields)
        except Exception as e:  # noqa: BLE001
            await self.conn.session_update(
                session_id=session_id,
                update=acp.update_agent_message_text(f"error: {sanitize_error_message(e)}"),
            )
            return acp.PromptResponse(stopReason="end_turn")

        await self.conn.session_update(
            session_id=session_id,
            update=acp.update_agent_message_text(summary),
        )
        return acp.PromptResponse(stopReason="end_turn")

    async def cancel(self, session_id, **kwargs):
        return None


async def main():
    await acp.run_agent(ClipMachineAgent())


if __name__ == "__main__":
    asyncio.run(main())
