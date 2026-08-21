"""Scripted ACP handshake test against acp_agent.py: initialize -> new_session
-> prompt (deliberately missing fields, to check the error path without a
real network download)."""
import asyncio
import sys
from pathlib import Path

import acp

ROOT = Path(__file__).parent.parent


class NullClient(acp.Client):
    async def session_update(self, session_id, update, **kwargs):
        print(f"[session_update] {update}")

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        raise NotImplementedError

    async def write_text_file(self, session_id, path, content, **kwargs):
        return None

    async def read_text_file(self, session_id, line=None, limit=None, **kwargs):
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


async def main():
    async with acp.spawn_agent_process(
        NullClient(), sys.executable, "acp_agent.py", cwd=ROOT
    ) as (conn, proc):
        init = await conn.initialize(protocol_version=acp.PROTOCOL_VERSION)
        print("initialize ->", init)

        session = await conn.new_session(cwd=str(ROOT))
        print("new_session ->", session)

        resp = await conn.prompt(
            session_id=session.sessionId,
            prompt=[acp.text_block("url: https://example.com\nstart: 0:00")],
        )
        print("prompt (missing fields) ->", resp)

        proc.terminate()
        await proc.wait()


if __name__ == "__main__":
    asyncio.run(main())
