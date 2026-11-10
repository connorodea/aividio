"""Faceless niche scout (UPS-692, slice 1).

Given a topic, ask the LLM for faceless-channel niche ideas, then keep only what the evidence can back:
- an idea cites evidence by id; ids that are not in the evidence list are dropped, never invented;
- a figure (a number) in an idea's wording must appear in the topic or the evidence text, or the idea is dropped;
- ideas with evidence rank first, ranked by how many sources back them.

With no evidence supplied, every idea is labelled untested. Nothing here fetches data: the evidence comes
from a JSON file the operator provides. See docs/scout/README.md.
"""

import json
import re
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from video_studio.config import get_settings
from video_studio.providers.base import ProviderError
from video_studio.research.llm import Budget, OpenRouterChat

SYSTEM_PROMPT = """You suggest niches for FACELESS YouTube channels: no on-camera host, narration or captions \
plus visuals.
Given a topic and a list of evidence items, reply with strict JSON:
{"niches": [{"name": str, "format": str, "why": str, "evidence_ids": [str]}]}
Rules:
- Give 3 to 8 niche ideas that fit the topic. "format" is the video style in a few words.
- evidence_ids lists only ids from the evidence list that support the idea. Use [] when none does.
- Never invent statistics, view counts, subscriber numbers, dates or sources. Write no numbers in "why"
  unless they appear in the topic or the evidence.
- Keep every field to plain words a first-time creator understands."""

_FIGURE = re.compile(r"(?<![A-Za-z0-9])\d[\d,.]*")


class ScoutError(Exception):
    """A plain-language failure the CLI can show as is."""


class Evidence(BaseModel):
    id: str = Field(min_length=1)
    title: str = ""
    url: str = ""
    text: str = ""


class ScoutNiche(BaseModel):
    name: str
    format: str
    why: str
    evidence: list[Evidence] = Field(default_factory=list)

    @property
    def sourced(self) -> bool:
        return bool(self.evidence)


class ScoutReport(BaseModel):
    topic: str
    evidence_supplied: bool
    niches: list[ScoutNiche] = Field(default_factory=list)
    dropped_unsupported: int = 0
    usage: list[dict] = Field(default_factory=list)


class _LLMNiche(BaseModel):
    name: str = Field(min_length=1)
    format: str = ""
    why: str = ""
    evidence_ids: list[str] = Field(default_factory=list)


class _LLMReply(BaseModel):
    niches: list[_LLMNiche] = Field(default_factory=list)


def load_evidence(path: Path) -> list[Evidence]:
    """Read a JSON list of {id, title, url, text} sources. Ids must be unique."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ScoutError(f"Scout could not find the evidence file at {path}. Check the path and try again.") from exc
    except (OSError, ValueError) as exc:
        raise ScoutError(f"Scout could not read the evidence file {path}. It must be a JSON list of sources.") from exc
    if not isinstance(raw, list):
        raise ScoutError('The evidence file must be a list of sources, like [{"id": "e1", "title": "..."}].')
    items: list[Evidence] = []
    for n, entry in enumerate(raw, 1):
        try:
            items.append(Evidence.model_validate(entry))
        except ValidationError as exc:
            raise ScoutError(f"Evidence item {n} needs a non-empty id.") from exc
    seen: set[str] = set()
    for item in items:
        if item.id in seen:
            raise ScoutError(f"Two evidence items share the id {item.id}. Give each source its own id.")
        seen.add(item.id)
    return items


def _figures_supported(why: str, corpus: str) -> bool:
    for token in _FIGURE.findall(why):
        tok = token.rstrip(".,")
        if tok and not re.search(rf"(?<!\d){re.escape(tok)}(?!\d)", corpus):
            return False
    return True


def scout_niches(
    topic: str,
    chat: OpenRouterChat,
    budget: Budget,
    *,
    model: str,
    evidence: list[Evidence],
) -> ScoutReport:
    topic = topic.strip()
    if not topic:
        raise ScoutError('Give scout a topic, for example: video-studio scout "sleep tips"')
    by_id = {e.id: e for e in evidence}
    listing = "\n".join(f"[{e.id}] {e.title} ({e.url}): {e.text}" for e in evidence) or "(no evidence supplied)"
    user = f"Topic: {topic}\n\nEvidence:\n{listing}"
    reply = chat.structured("scout", model, SYSTEM_PROMPT, user, _LLMReply, budget)

    corpus = " ".join([topic] + [f"{e.title} {e.url} {e.text}" for e in evidence])
    scored: list[tuple[int, int, ScoutNiche]] = []
    dropped = 0
    for index, idea in enumerate(reply.niches):
        if not _figures_supported(idea.why, corpus):
            dropped += 1
            continue
        cited: list[Evidence] = []
        for eid in dict.fromkeys(idea.evidence_ids):
            if eid in by_id:
                cited.append(by_id[eid])
        niche = ScoutNiche(name=idea.name.strip(), format=idea.format.strip(), why=idea.why.strip(), evidence=cited)
        scored.append((-len(cited), index, niche))
    scored.sort(key=lambda t: (t[0], t[1]))
    return ScoutReport(
        topic=topic,
        evidence_supplied=bool(evidence),
        niches=[niche for _, _, niche in scored],
        dropped_unsupported=dropped,
        usage=budget.report(),
    )


def run_scout(
    topic: str,
    *,
    api_key: str | None = None,
    chat: OpenRouterChat | None = None,
    budget: Budget | None = None,
    model: str | None = None,
    evidence: list[Evidence] | tuple[Evidence, ...] = (),
) -> ScoutReport:
    if chat is None:
        if not api_key:
            raise ScoutError(
                "Scout can't start yet: add your OpenRouter key to .env as VS_OPENROUTER_API_KEY, then try again."
            )
        chat = OpenRouterChat(api_key)
    if not topic.strip():
        raise ScoutError('Give scout a topic, for example: video-studio scout "sleep tips"')
    try:
        return scout_niches(
            topic,
            chat,
            budget or Budget(max_usd=0.25, max_seconds=180.0),
            model=model or get_settings().openrouter_model,
            evidence=list(evidence),
        )
    except ProviderError as exc:
        raise ScoutError(f"Scout could not finish: {exc}. Try again in a minute.") from exc


def format_report_lines(report: ScoutReport, limit: int = 5) -> list[str]:
    if report.evidence_supplied:
        head = f'Niche ideas for "{report.topic}" (ideas backed by your sources come first):'
    else:
        head = f'Niche ideas for "{report.topic}" (no sources supplied, so every idea is untested):'
    lines = [head]
    if not report.niches:
        lines.append("No ideas came back. Try a broader topic.")
    for i, niche in enumerate(report.niches[:limit], 1):
        lines.append(f"{i}. {niche.name} - {niche.format}")
        lines.append(f"   Why: {niche.why}")
        if niche.evidence:
            for e in niche.evidence:
                tail = f" ({e.url})" if e.url else ""
                lines.append(f"   From: [{e.id}] {e.title}{tail}")
        else:
            lines.append("   From: nothing yet - untested idea")
    return lines
