"""Replay recorded research HTTP exchanges (tests/fixtures/research) through httpx.MockTransport.

No live network: an unrecorded request fails the test.
"""

import json
from collections import defaultdict, deque
from pathlib import Path

import httpx

FIXTURES = Path(__file__).parent / "fixtures" / "research"


def agent(system_prompt: str) -> str:
    """Which research agent a system prompt belongs to, so prompt wording can change without re-recording."""
    for key, name in (
        ("structure rubric evaluator", "rubric"),
        ("fact-checker", "verify"),
        ("research analyst", "synthesis"),
        ("You write narration", "write"),
        ("You identify", "entities"),
    ):
        if key in system_prompt[:80]:
            return name
    raise AssertionError(f"unknown agent prompt: {system_prompt[:60]}")


class Replay:
    def __init__(self, name: str) -> None:
        self.gets: dict[tuple[str, frozenset], tuple[int, str]] = {}
        self.posts: dict[str, deque[str]] = defaultdict(deque)
        self.unmatched: list[str] = []
        for f in sorted((FIXTURES / name).glob("*.json")):
            e = json.loads(f.read_text())
            if e["method"] == "GET":
                self.gets[(e["url"], frozenset(e["params"].items()))] = (e["status"], e["body"])
            else:
                self.posts[agent(e["system_prompt_start"])].append(e["body"])

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        if request.method == "GET":
            hit = self.gets.get((url, frozenset(request.url.params.items())))
            if hit is None:
                self.unmatched.append(str(request.url))
                return httpx.Response(599, text="unrecorded request")
            return httpx.Response(hit[0], text=hit[1])
        system = agent(json.loads(request.content)["messages"][0]["content"])
        if not self.posts[system]:
            self.unmatched.append(f"POST {system}")
            return httpx.Response(599, text="unrecorded request")
        return httpx.Response(200, text=self.posts[system].popleft())

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def researcher(name: str, cache_dir: Path | None = None, mode: str = "on", min_coverage: float = 0.7):
    from video_studio.research import ResearchConfig, Researcher
    from video_studio.research.http import CachedHttp
    from video_studio.research.llm import OpenRouterChat

    replay = Replay(name)
    client = replay.client()
    config = ResearchConfig(
        mode=mode,
        models={"research": "z-ai/glm-5.3", "script": "z-ai/glm-5.3", "verify": "z-ai/glm-5.3"},
        max_usd=0.5,
        max_seconds=300,
        min_coverage=min_coverage,
    )
    chat = OpenRouterChat("test-key", client=client, sleep=lambda _s: None)
    http = CachedHttp(cache_dir, client=client, sleep=lambda _s: None)
    return Researcher(config, chat, http), replay
