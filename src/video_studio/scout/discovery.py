"""Discover channel concepts from YouTube video evidence."""

import hashlib
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from typing import Protocol

import httpx
import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from video_studio.intel.niche_research import normalize_topic
from video_studio.scout.youtube import Chart, Live, Scan, Video

REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
MODEL = f"https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/{REVISION}"
ARTIFACTS = {
    "tokenizer.json": "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
    "onnx/model_quint8_avx2.onnx": "b941bf19f1f1283680f449fa6a7336bb5600bdcd5f84d10ddc5cd72218a0fd21",
}


class Encoder(Protocol):
    def __call__(self, texts: list[str]) -> np.ndarray: ...


class MiniLM:
    """Pinned Apache-2.0 sentence transformer with attention-mask mean pooling."""

    def __init__(self, cache: Path, client: httpx.Client | None = None):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        paths = []
        for name, digest in ARTIFACTS.items():
            path = cache / Path(name).name
            if not path.exists():
                if client is None:
                    raise ValueError("Run discover with --csv or --live to download the local model once")
                response = client.get(f"{MODEL}/{name}", follow_redirects=True, timeout=90)
                response.raise_for_status()
                if hashlib.sha256(response.content).hexdigest() != digest:
                    raise ValueError("Unexpected model download")
                cache.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(dir=cache, delete=False) as tmp:
                    tmp.write(response.content)
                Path(tmp.name).replace(path)
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError(f"Invalid model file {path}")
            paths.append(str(path))
        self.tokenizer = Tokenizer.from_file(paths[0])
        self.tokenizer.enable_padding()
        self.tokenizer.enable_truncation(max_length=64)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        self.session = ort.InferenceSession(paths[1], opts, providers=["CPUExecutionProvider"])

    def __call__(self, texts):
        batches = []
        for i in range(0, len(texts), 32):
            tokens = self.tokenizer.encode_batch(texts[i : i + 32])
            ids = np.array([t.ids for t in tokens], dtype=np.int64)
            mask = np.array([t.attention_mask for t in tokens], dtype=np.int64)
            vectors = self.session.run(
                None, {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
            )[0]
            pooled = (vectors * mask[:, :, None]).sum(axis=1) / mask.sum(axis=1, keepdims=True)
            batches.append(pooled / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-9))
        return np.vstack(batches)


STOP = set(
    """in of to at is it we he me my by as be but vs an or every do up no if so on and the with
how what why when for your our new his her from its into that this about official
video videos shorts youtube channel live highlights full watch best reaction first episode part funny more
are you can will was they have has not their out all music trailer vlog tiktok viral trending 2023 2024 2026""".split()
)


def phrases(v: Video) -> set[str]:
    """Whole creator tags and adjacent word pairs, counted once per video."""
    words = normalize_topic(v.title).split()
    terms = set(v.tags) | {" ".join(words[i : i + 2]) for i in range(len(words) - 1)}
    return {
        t
        for t in terms
        if 2 <= len(t.split()) <= 4
        and not STOP.intersection(t.split())
        and all(len(w) > 1 for w in t.split())
        and not any(w.isdigit() for w in t.split())
    }


def research(seed: str, limit: int, source: Chart | Live, encode: Encoder) -> Scan:
    seed = normalize_topic(seed)
    if not seed:
        raise ValueError("Choose an English search term")
    videos = source.search(seed)
    if not videos:
        raise ValueError(f"No YouTube videos found for {seed}")
    groups: dict[str, list[Video]] = {}
    for video in videos:
        for label in phrases(video):
            if label != seed:
                groups.setdefault(label, []).append(video)
    support = {label: len({v.channel for v in rows}) for label, rows in groups.items()}
    labels = sorted((k for k, n in support.items() if n >= 2), key=lambda k: (-support[k], k))[:200]
    chosen = {}
    if labels:
        vectors = encode([seed, *labels])
        relevance = vectors[1:] @ vectors[0]
        scores = [float(r) * np.log1p(support[k]) for k, r in zip(labels, relevance, strict=True)]
        for i in np.argsort(-np.array(scores)):
            label = labels[i]
            if relevance[i] < 0.32:
                continue
            ids = {v.video_id for v in groups[label]}
            if any(len(ids & prev) / len(ids | prev) > 0.75 for prev in chosen.values()):
                continue
            chosen[label] = ids
            if len(chosen) == limit:
                break
    # A sparse topic is reported as its original query, never padded with invented niches.
    return Scan(
        seed=seed,
        source=source.source,
        collected=source.collected,
        videos={k: groups[k] for k in chosen} or {seed: videos},
    )


# Descriptions are semantic anchors, not a list of candidate markets.
FORMATS = [
    (
        "video game gaming console gameplay Minecraft Roblox Fortnite VR gaming game review",
        "Narrated gameplay",
        3,
        "Capture your own gameplay under the publisher’s terms. Annotate one decision per scene.",
        "A strategy guide",
        "accessory brands",
    ),
    (
        "movie review cinema series film criticism plot analysis",
        "Illustrated critique",
        3,
        "Use original diagrams and commentary. Check rights before using any film material.",
        "A film analysis workbook",
        "streaming services",
    ),
    (
        "makeup cosmetics beauty products tutorial hair",
        "Product comparison",
        4,
        "Film original swatches and overhead tests in consistent lighting. Check advertising claims.",
        "A comparison worksheet",
        "beauty retailers",
    ),
    (
        "music theory piano technique guitar chords instruments musical practice lessons",
        "Annotated lesson",
        2.5,
        "Create original exercises and annotate each step. Use only cleared material.",
        "An original practice workbook",
        "instrument retailers",
    ),
    (
        "software coding desktop tutorials data computers technology",
        "Screen recording",
        1.5,
        "Record a clean sandbox, zoom in on each action and show the result.",
        "A downloadable starter file",
        "software vendors",
    ),
    (
        "chess strategy games tactics puzzle board move diagrams",
        "Animated replay",
        1.5,
        "Animate one decision at a time. Pause before the solution, then replay the alternative.",
        "A practice pack with worked solutions",
        "training platforms",
    ),
    (
        "photography visual art animation film drawing design composition editing",
        "Visual breakdown",
        2.5,
        "Use original images and animate annotations over a before-and-after comparison.",
        "A project pack with annotated examples",
        "creative tool makers",
    ),
    (
        "gardening growing plants vegetables flowers farm soil greenhouse compost",
        "Illustrated field guide",
        2,
        "Animate a planting calendar, then show a labeled diagram of the setup.",
        "A seasonal planning worksheet",
        "garden suppliers",
    ),
    (
        "cooking recipes food kitchen baking meal preparation ingredients",
        "Overhead demonstration",
        4,
        "Shoot original hands-only steps. Verify timing and food safety before narration.",
        "A printable recipe planner",
        "kitchenware brands",
    ),
    (
        "sewing woodworking DIY repair craft workshop building construction hands on projects LEGO DIY "
        "Halloween decorations",
        "Bench demonstration",
        4,
        "Film a hands-only build with measurements and safety checks. Automate labels and captions.",
        "A measured project plan",
        "tool suppliers",
    ),
    (
        "education explainer lessons history business money finance science mathematics",
        "Narrated explainer",
        2,
        "Draw the process in original diagrams. Check every claim before recording.",
        "A worked example workbook",
        "education providers",
    ),
]


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_views: int = Field(default=1000, ge=1)
    disclosure_weight: float = Field(default=60, ge=0, le=100)
    episodes: int = Field(default=8, ge=1, le=100)
    hourly: float = Field(default=35, gt=0, allow_inf_nan=False)
    fixed: float = Field(default=80, ge=0, allow_inf_nan=False)
    assets: float = Field(default=6, ge=0, allow_inf_nan=False)
    receipts: float = Field(default=0, ge=0, allow_inf_nan=False)
    budget: float = Field(default=1000, gt=0, allow_inf_nan=False)


def economics(hours: float, p: Plan) -> dict:
    cost = round(p.fixed + p.episodes * (p.assets + p.hourly * hours), 2)
    return dict(
        cost=cost,
        profit=round(p.receipts - cost, 2),
        margin=round(100 * (p.receipts - cost) / p.receipts, 1) if p.receipts else None,
    )


def evaluate(scan: Scan, encode: Encoder, plan: Plan) -> list[dict]:
    labels = list(scan.videos)
    if not labels:
        return []
    titles = list(dict.fromkeys([v.title for videos in scan.videos.values() for v in videos]))
    texts = labels + [x[0] for x in FORMATS] + titles
    vectors = dict(zip(texts, encode(texts), strict=True))
    result = []
    for name, videos in scan.videos.items():

        def similarity(text, name=name):
            return float(vectors[name] @ vectors[text])

        hits = list(
            {
                v.video_id: v
                for v in videos
                if similarity(v.title) >= 0.32 or f" {name} " in f" {normalize_topic(v.title)} "
            }.values()
        )
        if not hits:
            continue
        disclosed = len({v.channel for v in hits if v.sponsor or v.affiliate})
        channels = len({v.channel for v in hits})
        recent = [v for v in hits if 0 <= (scan.collected - v.published.date()).days < 365]
        prior = [v for v in hits if 365 <= (scan.collected - v.published.date()).days < 730]
        entrants = [v.views for v in hits if v.created and 0 <= (scan.collected - v.created.date()).days < 365]
        style = max(FORMATS, key=lambda f: similarity(f[0]))
        if similarity(style[0]) < 0.24:
            style = FORMATS[-1]
        _, form, hours, workflow, offer, sponsors = style
        money = economics(hours, plan)
        commercial = (
            round(
                plan.disclosure_weight * min(disclosed / 5, 1)
                + (100 - plan.disclosure_weight) * max(0, 1 - money["cost"] / plan.budget),
                1,
            )
            if disclosed
            else 0.0
        )
        typical = median(v.views for v in hits) if hits else None
        gaps = []
        if disclosed < 2:
            gaps.append("Fewer than two channels with possible commercial disclosures")
        if channels < 2 or len(hits) < 3:
            gaps.append("Need three matching videos across two or more channels")
        if typical is None or typical < plan.min_views:
            gaps.append(f"Median below {plan.min_views} views or unavailable")
        if not recent:
            gaps.append("No matching upload in the last year")
        if money["cost"] > plan.budget:
            gaps.append("Estimated cost exceeds the monthly budget")
        result.append(
            dict(
                name=name,
                seed=scan.seed,
                source=scan.source,
                date=scan.collected.isoformat(),
                score=commercial,
                qualified=not gaps,
                gaps=gaps,
                disclosing_channels=disclosed,
                sponsor_mentions=sum(v.sponsor for v in hits),
                affiliate_mentions=sum(v.affiliate for v in hits),
                channels=channels,
                median=typical,
                recent=len(recent),
                prior=len(prior),
                entrant_median=median(entrants) if entrants else None,
                videos=[v.evidence() for v in sorted(hits, key=lambda v: -similarity(v.title))],
                format=form,
                hours=hours,
                workflow=workflow,
                offer=offer,
                sponsors=sponsors,
                **money,
            )
        )
    return result


def shortlist(scans: list[Scan], encode: Encoder, plan: Plan) -> list[dict]:
    rows = [row for s in scans for row in evaluate(s, encode, plan)]
    best = {}
    for row in rows:
        k = (row["name"], row["source"], row["date"])
        if k not in best or len(row["videos"]) > len(best[k]["videos"]):
            best[k] = row
    return sorted(best.values(), key=lambda r: (not r["qualified"], -r["score"], r["name"]))
