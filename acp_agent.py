"""ACP (Agent Client Protocol) agent exposing clip-machine to ACP-speaking
editors/agents (e.g. Zed).

Run: python3 acp_agent.py  (stdio transport)

Prompt format (plain text, one "key: value" per line):
    url: https://youtube.com/watch?v=...
    start: 0:12
    end: 0:25
    hashtags: #foo #bar
    quote: some quote text
    highlight: word          (optional)
"""
import asyncio
import tempfile
import uuid
from pathlib import Path

import acp

from clipmaker import build_video, download_clip

OUTPUT_DIR = Path(__file__).parent / "outputs"
OUTPUT_DIR.mkdir(exist_ok=True)

REQUIRED_FIELDS = ("url", "start", "end", "hashtags", "quote")


def parse_prompt(prompt: list) -> dict:
    text = "\n".join(
        block.text for block in prompt if getattr(block, "type", None) == "text"
    )
    fields = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key in REQUIRED_FIELDS + ("highlight",):
            fields[key] = value
    missing = [f for f in REQUIRED_FIELDS if f not in fields]
    if missing:
        raise ValueError(f"missing required field(s): {', '.join(missing)}")
    return fields


def render_clip(fields: dict) -> Path:
    output = OUTPUT_DIR / f"{uuid.uuid4().hex}.mp4"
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
    return output


class ClipMachineAgent(acp.Agent):
    def __init__(self):
        self.sessions: dict[str, str] = {}
        self.conn: acp.Client | None = None

    def on_connect(self, conn: acp.Client) -> None:
        self.conn = conn

    async def initialize(self, protocol_version, client_capabilities=None, client_info=None, **kwargs):
        return acp.InitializeResponse(
            protocolVersion=acp.PROTOCOL_VERSION,
            agentInfo=acp.schema.Implementation(name="clip-machine", version="0.1.0"),
        )

    async def new_session(self, cwd, additional_directories=None, mcp_servers=None, **kwargs):
        session_id = uuid.uuid4().hex
        self.sessions[session_id] = cwd
        return acp.NewSessionResponse(sessionId=session_id)

    async def prompt(self, session_id, prompt, **kwargs):
        try:
            fields = parse_prompt(prompt)
        except ValueError as e:
            await self.conn.session_update(
                session_id=session_id,
                update=acp.update_agent_message_text(f"error: {e}"),
            )
            return acp.PromptResponse(stopReason="end_turn")

        await self.conn.session_update(
            session_id=session_id,
            update=acp.update_agent_message_text("Downloading and rendering clip..."),
        )
        try:
            output = await asyncio.to_thread(render_clip, fields)
        except Exception as e:
            await self.conn.session_update(
                session_id=session_id,
                update=acp.update_agent_message_text(f"error: {e}"),
            )
            return acp.PromptResponse(stopReason="end_turn")

        await self.conn.session_update(
            session_id=session_id,
            update=acp.update_agent_message_text(f"Done: {output}"),
        )
        return acp.PromptResponse(stopReason="end_turn")

    async def cancel(self, session_id, **kwargs):
        return None


async def main():
    await acp.run_agent(ClipMachineAgent())


if __name__ == "__main__":
    asyncio.run(main())
