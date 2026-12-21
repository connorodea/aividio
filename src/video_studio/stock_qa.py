"""Vision & semantic relevance QA for stock and fallback footage.

Checks candidate stock clips against the scene's visual description before accepting them,
rejecting off-topic mismatches (e.g. an EV car charger for "suspension bridge steel cables"),
extracting concise stock search terms from long generation prompts, and recording relevance
scores for provenance auditing.

Supports:
- External vision model / CLIP-style embedding callback (`scorer(image_bytes, description) -> float`)
  including the existing OpenRouter vision model path (`make_openrouter_vision_scorer`).
- Zero-cost offline semantic + visual-frame sanity scoring when no external vision model is supplied.
"""

from __future__ import annotations

import io
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_VISION_MIN_SCORE = 0.55
DEFAULT_SEMANTIC_MIN_SCORE = 0.18

# Boilerplate prompt/camera phrasing stripped when deriving concise stock search queries.
_BOILERPLATE_PHRASES = (
    r"\bno text in image\b",
    r"\bno text\b",
    r"\bno watermark\b",
    r"\bextreme close[- ]up of\b",
    r"\bclose[- ]up of\b",
    r"\bslow[- ]motion\b",
    r"\bwide shot of\b",
    r"\bwide shot\b",
    r"\boverhead angle\b",
    r"\baerial view of\b",
    r"\bcinematic lighting\b",
    r"\bcinematic wide shot\b",
    r"\bcinematic overhead angle\b",
    r"\bcinematic\b",
    r"\bmoody archival[- ]style footage of\b",
    r"\barchival[- ]style footage of\b",
    r"\bfootage of\b",
    r"\bgrainy and dramatic\b",
    r"\bphotorealistic\b",
    r"\bhyperrealistic\b",
    r"\bhigh resolution\b",
    r"\b4k\b",
    r"\b8k\b",
    r"\bshot of\b",
)
_BOILERPLATE_RE = re.compile("|".join(_BOILERPLATE_PHRASES), re.I)

_STOPWORDS = frozenset(
    "a an and are as at be by for from has have how in into is it its of off on or over so that the their "
    "there these they this through to under up with without gently smoothly visibly softly slowly quickly "
    "enormous main view angle style moody dramatic grainy humming sliding glinting drifting bending twisting "
    "violently observing visible against below across".split()
)

# Light domain-synonym clusters so related visual nouns match reliably offline without external weights.
_SYNONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"bridge", "viaduct", "overpass", "span", "suspension", "truss", "golden", "gate"}),
    frozenset({"cable", "cables", "wire", "wires", "strand", "strands", "steel", "rope", "tension"}),
    frozenset({"wind", "storm", "gust", "airflow", "breeze", "weather", "gale", "mist", "clouds"}),
    frozenset({"engineer", "engineers", "laboratory", "lab", "scientist", "model", "tunnel", "testing", "blueprint"}),
    frozenset({"ocean", "sea", "wave", "waves", "water", "coast", "beach", "surf", "marine"}),
    frozenset({"sunset", "sunrise", "dawn", "dusk", "sky", "orange", "horizon", "sunlight", "golden"}),
    frozenset({"city", "urban", "skyline", "street", "downtown", "traffic", "cars", "train"}),
    frozenset({"octopus", "cephalopod", "tentacle", "tentacles", "underwater", "reef", "aquarium"}),
    frozenset({"forest", "trees", "woods", "nature", "leaves", "jungle", "wilderness"}),
    frozenset({"mountain", "mountains", "peak", "alpine", "cliff", "valley", "summit"}),
)

# Explicit high-confidence mismatch pairs: if candidate hits one of these tokens and the scene does NOT
# mention any word in the same group, reject immediately (e.g. EV car charger for bridge cables).
_CONFLICT_CLUSTERS: tuple[frozenset[str], ...] = (
    frozenset({"electric", "charging", "charger", "ev", "plug", "battery", "tesla", "sedan"}),
    frozenset({"cooking", "kitchen", "recipe", "plate", "dish", "restaurant", "burger", "pizza", "sushi"}),
    frozenset({"makeup", "cosmetics", "lipstick", "salon", "fashion", "runway"}),
    frozenset({"crypto", "bitcoin", "trading", "stockmarket"}),
)


@dataclass(frozen=True)
class StockQAScore:
    """Relevance assessment for one candidate stock asset against a scene description."""

    score: float  # normalized 0.0..1.0
    passed: bool
    method: str  # "vision_model" | "clip_embedding" | "semantic_metadata" | "unverified"
    reason: str = ""
    candidate_label: str = ""


# Optional vision / CLIP callback: (image_bytes, scene_description) -> float in [0.0, 1.0] (or 0..10 auto-normalized).
VisionScoreFn = Callable[[bytes, str], float]


def _stem(word: str) -> str:
    w = word.lower().strip()
    if len(w) > 4 and w.endswith("ing"):
        w = w[:-3]
    elif len(w) > 3 and w.endswith("es") and not w.endswith(("ses", "ies")):
        w = w[:-1]
    elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    return w[:6]


def _content_tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z]{2,}", text.lower())
    return [w for w in words if w not in _STOPWORDS and len(w) >= 3]


def _expanded_stems(tokens: list[str]) -> set[str]:
    stems = {_stem(t) for t in tokens}
    raw_set = set(tokens)
    for group in _SYNONYM_GROUPS:
        if raw_set & group:
            stems.update(_stem(g) for g in group)
    return stems


def pexels_slug_text(url: str | None) -> str:
    """Extract readable words from a Pexels video/photo page URL, ignoring bare numeric IDs."""
    if not url:
        return ""
    m = re.search(r"/(?:video|photo)/([^/?#]+?)/?(?:[?#].*)?$", url)
    if not m:
        return ""
    slug = re.sub(r"-\d+$", "", m.group(1))
    if slug.isdigit():
        return ""
    # Strip trailing or standalone pure numbers and generic words like "video", "videographie".
    parts = [p for p in slug.replace("_", "-").split("-") if p and not p.isdigit()]
    ignore = {"video", "videographie", "clip", "footage", "of", "a", "an", "the"}
    cleaned = [p for p in parts if p.lower() not in ignore]
    return " ".join(cleaned)


def extract_stock_query(description: str, max_words: int = 5) -> str:
    """Distill a verbose visual direction into 2-5 concrete search nouns for Pexels/Pixabay."""
    cleaned_raw = " ".join(description.split()).strip()
    if not cleaned_raw:
        return ""
    # Preserve short, already-concise stock queries verbatim (e.g. "ocean waves").
    if len(cleaned_raw.split()) <= max_words and not _BOILERPLATE_RE.search(cleaned_raw):
        return cleaned_raw
    stripped = _BOILERPLATE_RE.sub(" ", cleaned_raw)
    tokens = _content_tokens(stripped)
    seen: set[str] = set()
    picked: list[str] = []
    for tok in tokens:
        key = _stem(tok)
        if key in seen:
            continue
        seen.add(key)
        picked.append(tok)
        if len(picked) >= max_words:
            break
    return " ".join(picked) if picked else " ".join(cleaned_raw.split()[:max_words])


def _is_blank_or_dark_frame(image_bytes: bytes) -> bool:
    """Detect near-black or uniform blank preview thumbnails using Pillow."""
    try:
        from PIL import Image, ImageStat

        with Image.open(io.BytesIO(image_bytes)) as img:
            gray = img.convert("L").resize((64, 64))
            stat = ImageStat.Stat(gray)
            mean_luma = float(stat.mean[0])
            std_luma = float(stat.stddev[0])
            return mean_luma < 8.0 and std_luma < 5.0
    except Exception:
        return False


def _normalize_score(raw: float) -> float:
    val = float(raw)
    if val > 1.0:
        val = val / 10.0
    return round(max(0.0, min(1.0, val)), 4)


def score_stock_candidate(
    description: str,
    candidate_text: str = "",
    *,
    image_bytes: bytes | None = None,
    vision_scorer: VisionScoreFn | None = None,
    min_score: float | None = None,
) -> StockQAScore:
    """Evaluate how well a stock candidate matches `description`.

    Uses `vision_scorer` (CLIP embedding similarity or vision LLM) when supplied with image bytes;
    otherwise scores candidate metadata (URL slug / tags / alt text) + visual frame sanity offline.
    """
    label = " ".join(candidate_text.split()).strip()
    if image_bytes and _is_blank_or_dark_frame(image_bytes):
        return StockQAScore(
            score=0.05,
            passed=False,
            method="vision_model" if vision_scorer is not None else "semantic_metadata",
            reason="candidate preview frame is near-black or blank",
            candidate_label=label,
        )

    if vision_scorer is not None and image_bytes:
        threshold = DEFAULT_VISION_MIN_SCORE if min_score is None else float(min_score)
        try:
            norm = _normalize_score(vision_scorer(image_bytes, description))
        except Exception as exc:
            log.warning("stock_qa: vision scorer failed (%s); falling back to semantic metadata QA", str(exc)[:160])
        else:
            passed = norm >= threshold
            reason = "" if passed else f"vision relevance {norm:.2f} < {threshold:.2f}"
            return StockQAScore(
                score=norm,
                passed=passed,
                method="vision_model",
                reason=reason,
                candidate_label=label,
            )

    # Zero-cost semantic metadata QA (Pexels slug / Pixabay tags / alt text).
    cand_tokens = _content_tokens(label)
    desc_tokens = _content_tokens(extract_stock_query(description, max_words=12) or description)
    if not cand_tokens or not desc_tokens:
        return StockQAScore(
            score=0.5,
            passed=True,
            method="unverified",
            reason="no descriptive candidate metadata available",
            candidate_label=label,
        )

    cand_raw = set(cand_tokens)
    desc_raw = set(desc_tokens)
    for cluster in _CONFLICT_CLUSTERS:
        if (cand_raw & cluster) and not (desc_raw & cluster):
            hit = sorted(cand_raw & cluster)[0]
            return StockQAScore(
                score=0.0,
                passed=False,
                method="semantic_metadata",
                reason=f"off-topic mismatch: candidate depicts {hit!r} ({label!r})",
                candidate_label=label,
            )

    cand_stems = {_stem(t) for t in cand_tokens}
    desc_stems = {_stem(t) for t in desc_tokens}
    direct_overlap = len(cand_stems & desc_stems)
    expanded_overlap = len(_expanded_stems(cand_tokens) & _expanded_stems(desc_tokens))

    if direct_overlap > 0:
        precision = direct_overlap / max(1, len(cand_stems))
        recall = direct_overlap / max(1, min(len(desc_stems), 5))
        score = min(1.0, round(0.45 * precision + 0.55 * recall, 4))
    elif expanded_overlap > 0:
        score = min(0.65, round(0.35 * (expanded_overlap / max(1, len(cand_stems) + 1)), 4))
    else:
        score = 0.0

    threshold = DEFAULT_SEMANTIC_MIN_SCORE if min_score is None else float(min_score)
    passed = score >= threshold
    short_desc = extract_stock_query(description)
    reason = "" if passed else f"no semantic match between candidate ({label!r}) and scene ({short_desc!r})"
    return StockQAScore(
        score=score,
        passed=passed,
        method="semantic_metadata",
        reason=reason,
        candidate_label=label,
    )


def make_openrouter_vision_scorer(chat: Any, model: str, budget: Any | None = None) -> VisionScoreFn:
    """Adapt the existing OpenRouterChat vision model path to `VisionScoreFn` (no new provider)."""
    from pydantic import BaseModel, Field

    from video_studio.research.llm import Budget

    class _SingleScore(BaseModel):
        relevance: float = Field(ge=0, le=10)
        reason: str = ""

    system = (
        "You check whether a candidate stock video thumbnail matches a scene's visual description. "
        "Be strict and literal: if the scene asks for suspension bridge cables and the image shows an EV car "
        'charger, score 0-1. Return strict JSON: {"relevance": number (0-10), "reason": str}. JSON only.'
    )

    def _score(image_bytes: bytes, description: str) -> float:
        active_budget = budget or Budget(max_usd=0.25, max_seconds=30.0)
        verdict = chat.structured(
            "stock_qa",
            model,
            system,
            f"Scene description: {description}\nScore this candidate frame 0-10 for literal visual relevance.",
            _SingleScore,
            active_budget,
            0.0,
            images=[image_bytes],
        )
        return float(verdict.relevance) / 10.0

    return _score


__all__ = [
    "DEFAULT_SEMANTIC_MIN_SCORE",
    "DEFAULT_VISION_MIN_SCORE",
    "StockQAScore",
    "VisionScoreFn",
    "extract_stock_query",
    "make_openrouter_vision_scorer",
    "pexels_slug_text",
    "score_stock_candidate",
]
