"""B-roll insertion for talking-head video: where to cut away, what to search for, how to compose it.

Pure and deterministic, like edit_ops. `plan_broll` picks keyword moments from output-timed words; the caller
fetches one clip per slot (tenant asset library first, then stock) and fills `BrollSlot.path`;
`broll_filter_complex` turns the filled slots into one ffmpeg filtergraph. The voice track is never touched.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, get_args

from video_studio.config import Settings
from video_studio.edit_ops import EMPHASIS_WORDS, FILLERS, Word

if TYPE_CHECKING:
    from video_studio.providers.base import MediaResult

log = logging.getLogger(__name__)

Layout = Literal["full", "rounded", "split-50", "split-35", "pip-tr", "pip-br"]
LAYOUTS: Final = get_args(Layout)
LAYOUT_ALIASES: Final[dict[str, Layout]] = {
    "cover": "full",
    "full": "full",
    "split": "split-50",
    "split_50_50": "split-50",
    "split-50": "split-50",
    "split-35": "split-35",
    "pip": "pip-br",
    "pip-br": "pip-br",
    "pip-tr": "pip-tr",
    "rounded": "rounded",
}


def normalize_layout(layout: str) -> Layout:
    """Normalize user-facing layout names (`cover`, `split_50_50`, `pip`, etc.) to a canonical `Layout`.

    Never echoes caller-supplied values in error messages.
    """
    if not isinstance(layout, str):
        raise ValueError(f"unknown layout; one of {', '.join(LAYOUTS)} (aliases: cover, split, split_50_50, pip)")
    resolved = LAYOUT_ALIASES.get(layout.strip().lower())
    if resolved is None:
        raise ValueError(f"unknown layout; one of {', '.join(LAYOUTS)} (aliases: cover, split, split_50_50, pip)")
    return resolved


HOOK_MS: Final = 1500
TAIL_MS: Final = 500
MIN_SLOT_MS: Final = 1000
MAX_SLOT_MS: Final = 4000
GAP_MS: Final = 1000
MANUAL_MIN_MS: Final = 500

STOPWORDS: Final = frozenset(
    """about after again also because been before being between both could does doing down each even every from
    going have here into just like look make many more most much only other over really same should since some such
    than that their them then there these they this those through today very want were what when where which while
    will with would your lets know thing things talk matters survive depend depends need""".split()
)  # fmt: skip


@dataclass(frozen=True)
class Candidate:
    query: str
    start_ms: int
    score: float


@dataclass(frozen=True)
class BrollSlot:
    start_ms: int
    end_ms: int
    query: str
    layout: str
    path: str | None = None


def _core(text: str) -> str:
    return re.sub(r"[^a-z0-9']", "", text.lower())


def keyword_candidates(words: Sequence[Word]) -> list[Candidate]:
    """Concrete-looking words worth a picture: long enough, not filler or a common function word."""
    out = []
    for w in words:
        core = _core(w.text)
        if len(core) < 5 or core in STOPWORDS or core in FILLERS or core.isdigit():
            continue
        score = len(core) / 10 + (1.0 if core in EMPHASIS_WORDS else 0.0)
        out.append(Candidate(core, w.start_ms, score))
    return out


def plan_broll(
    words: Sequence[Word],
    total_ms: int,
    frequency: int,
    layout: Layout = "full",
    slot_ms: int = 2400,
) -> list[BrollSlot]:
    """Slots covering about `frequency` percent of the video (0-100), best keywords first.

    Slots avoid the hook and the ending, never overlap, keep GAP_MS of talking head between them, and start on the
    keyword so the picture arrives with the word. A repeated keyword is used once per slot window only.
    """
    if not 0 <= frequency <= 100:
        raise ValueError("frequency must be 0-100")
    layout = normalize_layout(layout)
    budget = total_ms * frequency // 100
    if budget < MIN_SLOT_MS:
        return []
    length = max(MIN_SLOT_MS, min(MAX_SLOT_MS, slot_ms))
    chosen: list[BrollSlot] = []
    used = 0
    for c in sorted(keyword_candidates(words), key=lambda c: (-c.score, c.start_ms)):
        start = c.start_ms
        end = min(start + length, total_ms - TAIL_MS)
        if start < HOOK_MS or end - start < MIN_SLOT_MS or used + (end - start) > budget:
            continue
        if any(start < s.end_ms + GAP_MS and end + GAP_MS > s.start_ms for s in chosen):
            continue
        chosen.append(BrollSlot(start, end, c.query, layout))
        used += end - start
    return sorted(chosen, key=lambda s: s.start_ms)


def manual_slots(items: Sequence[dict], total_ms: int, default_layout: str = "full") -> list[BrollSlot]:
    """Slots the user placed by hand, on the output timeline. Bad windows raise: they were asked for, not guessed."""
    out: list[BrollSlot] = []
    for it in items:
        start, end = int(it["start_ms"]), int(it["end_ms"])
        query = str(it.get("query", "")).strip()
        layout = it.get("layout") or default_layout
        if not query:
            raise ValueError("a manual B-roll slot needs a search query")
        layout = normalize_layout(layout)
        if start < 0 or end > total_ms:
            raise ValueError("a B-roll slot falls outside the video")  # the window is the caller's own numbers
        if end - start < MANUAL_MIN_MS:
            raise ValueError(f"B-roll must last at least {MANUAL_MIN_MS} ms")
        out.append(BrollSlot(start, end, query, layout))
    out.sort(key=lambda s: s.start_ms)
    for a, b in zip(out, out[1:], strict=False):
        if b.start_ms < a.end_ms:
            raise ValueError(f"manual B-roll slots overlap at {b.start_ms} ms")
    return out


def merge_manual(auto: Sequence[BrollSlot], manual: Sequence[BrollSlot]) -> list[BrollSlot]:
    """Manual slots always win; an automatic slot that touches one (within GAP_MS) is dropped."""
    kept = [
        a for a in auto if not any(a.start_ms < m.end_ms + GAP_MS and a.end_ms + GAP_MS > m.start_ms for m in manual)
    ]
    return sorted([*kept, *manual], key=lambda s: s.start_ms)


def with_paths(slots: Sequence[BrollSlot], paths: Sequence[str | None]) -> list[BrollSlot]:
    """Attach fetched clips; a slot whose clip could not be found is dropped (the talking head stays)."""
    return [replace(s, path=p) for s, p in zip(slots, paths, strict=True) if p]


def _compose(layout: str, w: int, h: int) -> tuple[str, str, str]:
    """(b-roll scale/crop chain, base-prep chain or '', overlay x:y) for one layout at w x h."""
    fill = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"
    if layout == "full":
        return fill, "", "0:0"
    if layout == "rounded":
        mw, mh = int(w * 0.86) // 2 * 2, int(h * 0.5) // 2 * 2
        return f"scale={mw}:{mh}:force_original_aspect_ratio=increase,crop={mw}:{mh}", "", f"(W-w)/2:{int(h * 0.1)}"
    if layout in ("split-50", "split-35"):
        top = int(h * (0.5 if layout == "split-50" else 0.35)) // 2 * 2
        broll = f"scale={w}:{top}:force_original_aspect_ratio=increase,crop={w}:{top}"
        rest = h - top
        base = f"scale={w}:-2,crop={w}:{rest}:0:(ih-{rest})/2,pad={w}:{h}:0:{top}:black"
        return broll, base, "0:0"
    pw, ph = int(w * 0.4) // 2 * 2, int(h * 0.22) // 2 * 2
    y = int(h * 0.08) if layout == "pip-tr" else int(h * 0.62)
    return f"scale={pw}:{ph}:force_original_aspect_ratio=increase,crop={pw}:{ph}", "", f"W-w-{int(w * 0.05)}:{y}"


def broll_filter_complex(
    slots: Sequence[BrollSlot], width: int, height: int, base_label: str, first_input: int
) -> tuple[str, str]:
    """Filtergraph overlaying each slot's clip (input `first_input + i`) on `base_label`; returns (graph, out label).

    Each clip is retimed to start at its slot and shown only inside [start, end] via an enable gate, so the base
    video and its audio keep their timeline. Split layouts re-frame the base for the duration of the slot.
    """
    if not slots:
        return "", base_label
    parts: list[str] = []
    cur = base_label
    for i, s in enumerate(slots):
        if s.path is None:
            raise ValueError("every slot needs a clip path before composing")
        a, b = s.start_ms / 1000, s.end_ms / 1000
        broll_chain, base_prep, xy = _compose(s.layout, width, height)
        gate = f"between(t,{a:.3f},{b:.3f})"
        retime = f"trim=duration={b - a:.3f},setpts=PTS-STARTPTS+{a:.3f}/TB"
        parts.append(f"[{first_input + i}:v]{retime},{broll_chain},setsar=1[b{i}]")
        if base_prep:
            parts.append(
                f"[{cur}]split[k{i}][p{i}];[p{i}]{base_prep}[s{i}];[k{i}][s{i}]overlay=0:0:enable='{gate}'[m{i}]"
            )
            cur = f"m{i}"
        nxt = f"v{i}"
        parts.append(f"[{cur}][b{i}]overlay={xy}:enable='{gate}':eof_action=pass[{nxt}]")
        cur = nxt
    return ";".join(parts), cur


# ---------- fetching ----------

Fetch = Callable[[str, int, Path], "MediaResult"]  # (query, slot index, download dir) -> clip


def stock_fetch(settings: Settings) -> Fetch | None:
    """Pexels search-and-download when this deployment has a key; None means B-roll is unavailable here."""
    if not settings.pexels_api_key:
        return None
    from video_studio.providers.pexels import PexelsMediaProvider

    provider = PexelsMediaProvider(settings.pexels_api_key)
    return lambda query, index, out_dir: provider.fetch(query, index, out_dir, 1080, 1920)


def fetch_slots(slots: Sequence[BrollSlot], fetch: Fetch, out_dir: Path) -> tuple[list[BrollSlot], list[dict]]:
    """Fill each slot's clip. A slot whose search or download fails is dropped, never fatal: the talking head stays.

    Returns the usable slots and one credit per clip (query, source, license, author, url) for the job record.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[str | None] = []
    credits: list[dict] = []
    for i, slot in enumerate(slots):
        try:
            clip = fetch(slot.query, i, out_dir)
        except Exception:  # noqa: BLE001 - provider errors, network, empty results: all mean "no clip for this slot"
            log.warning("no b-roll for %r", slot.query, exc_info=True)
            paths.append(None)
            continue
        paths.append(str(clip.path))
        p = clip.provenance
        credit: dict[str, object] = {
            "query": slot.query,
            "source": p.source,
            "license": p.license,
            "author": p.author,
            "url": p.url,
        }
        if p.upload_id is not None:
            credit["upload_id"] = p.upload_id
        credits.append(credit)
    return with_paths(slots, paths), credits


def slots_to_json(slots: Sequence[BrollSlot], credits: Sequence[dict]) -> dict:
    return {"slots": [asdict(s) for s in slots], "credits": list(credits)}


def slots_from_json(data: dict) -> list[BrollSlot]:
    return [BrollSlot(**s) for s in data["slots"]]
