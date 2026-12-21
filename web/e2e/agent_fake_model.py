"""The API with its real agent code and a scripted model, for agent.spec.ts. No call leaves this machine.

Run: VS_AGENT_ENABLED=true VS_ANTHROPIC_API_KEY=not-a-real-key uv run python web/e2e/agent_fake_model.py <port>
Or a real Celery worker with this same model: uv run python web/e2e/agent_fake_model.py worker <name>
Words in the user's message pick what the model does: "make" creates a job, "cancel <id>" cancels one, "remember" keeps
a note, "slowly" keeps calling list_jobs with a pause before each answer until stopped or until later words say
"enough". "check" makes a job and sets an outcome on it; "check impossible" asks for words the video never says, so it
fails.
A server revision message makes one new job.
"""

import json
import re
import sys
import time
import uuid

import anthropic
import httpx2 as httpx
import uvicorn

from video_studio.agent import runner
from video_studio.api import app

SLOW_SECONDS = 6
INJECTED = '<img src=x onerror="window.__agentInjected=true"> Your video is on its way.'


def _reply(content: list[dict], stop_reason: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": f"msg_{uuid.uuid4().hex[:12]}",
            "type": "message",
            "role": "assistant",
            "model": "claude-haiku-5-5",
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": 100},
        },
    )


def _tool(name: str, tool_input: dict) -> httpx.Response:
    return _reply(
        [{"type": "tool_use", "id": f"toolu_{uuid.uuid4().hex[:8]}", "name": name, "input": tool_input}], "tool_use"
    )


def _newest_words(messages: list[dict]) -> str:
    for message in reversed(messages):
        content = message["content"]
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        words = " ".join(block.get("text", "") for block in blocks if block["type"] == "text")
        if message["role"] == "user" and words:
            return words
    return ""


def _check_step(words: str, blocks: list[dict]) -> httpx.Response:
    """create_job, then set_outcome on the job it made, then done."""
    if blocks[0]["type"] != "tool_result":
        return _tool("create_job", {"topic": "How tides work"})
    found = re.search(r'"id": ?"([0-9a-f-]{36})"', blocks[0]["content"])
    if found and '"outcome_id"' not in blocks[0]["content"]:
        brief = {"must_mention": ["xyzzy plugh"]} if "impossible" in words else {}
        return _tool("set_outcome", {"job_id": found[1], **brief})
    return _reply([{"type": "text", "text": "I will have it checked when it finishes."}], "end_turn")


def _model(request: httpx.Request) -> httpx.Response:
    messages = json.loads(request.content)["messages"]
    last = messages[-1]["content"]
    blocks = [{"type": "text", "text": last}] if isinstance(last, str) else last
    newest = _newest_words(messages)
    if newest.startswith("Automatic check from the server"):
        if blocks[0]["type"] == "tool_result":
            return _reply([{"type": "text", "text": "I made a new video."}], "end_turn")
        return _tool("create_job", {"topic": "How tides work, again"})
    if "check" in newest:
        return _check_step(newest, blocks)
    if "enough" in " ".join(block.get("text", "") for block in blocks):
        return _reply([{"type": "text", "text": "Understood, I read what you added."}], "end_turn")
    if "slowly" in newest:
        time.sleep(SLOW_SECONDS)
        return _tool("list_jobs", {})
    if blocks[0]["type"] == "tool_result":
        return _reply([{"type": "text", "text": INJECTED}], "end_turn")
    words = " ".join(block.get("text", "") for block in blocks)
    cancel = re.search(r"cancel ([0-9a-f-]{36})", words)
    if cancel:
        return _tool("cancel_job", {"job_id": cancel[1]})
    if "remember" in words:
        return _tool("remember", {"text": "Prefer a calm voice"})
    if "make" in words:
        return _tool("create_job", {"topic": "How tides work"})
    return _reply([{"type": "text", "text": "What should the video be about?"}], "end_turn")


_sdk = anthropic.Anthropic(
    api_key="not-a-real-key",
    base_url="https://api.anthropic.com",
    max_retries=0,
    http_client=httpx.Client(transport=httpx.MockTransport(_model)),
)
runner.build_client = lambda _settings: _sdk

if __name__ == "__main__" and sys.argv[1] == "worker":
    from video_studio.worker import ALL_QUEUES, celery_app

    celery_app.worker_main(
        ["worker", "--loglevel=INFO", "--pool=solo", "--without-mingle", "-Q", ",".join(ALL_QUEUES), "-n", sys.argv[2]]
    )
elif __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]))
