"""Discover channel concepts from product listings and test them against public videos."""

import hashlib
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from typing import Protocol

import httpx
import numpy as np
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl

from video_studio.intel.niche_research import normalize_topic
from video_studio.intel.outliers import YouTubeDataApiOutlierProvider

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
                    raise ValueError("Run discover with --live to download the local model once")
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


class Product(BaseModel):
    title: str
    vendor: str
    price: float = Field(gt=0, allow_inf_nan=False)
    url: HttpUrl


class Video(BaseModel):
    title: str
    channel: str
    views: int = Field(ge=0)
    published: AwareDatetime
    url: HttpUrl
    created: AwareDatetime | None = None


class Scan(BaseModel):
    seed: str
    collected: AwareDatetime
    platform: str
    listings: list[Product]
    videos: dict[str, list[Video]]


def books(client, seed):
    r = client.get(
        "https://itunes.apple.com/search", params={"term": seed, "country": "us", "entity": "ebook", "limit": 200}
    )
    r.raise_for_status()
    items = {}
    for x in r.json()["results"]:
        if any(
            re.search(r"fiction|romance|thriller|mystery|fantasy|comics|erotica", g, re.I)
            for g in x.get("genres", [])
            if "nonfiction" not in g.lower()
        ):
            continue
        if x.get("currency") == "USD" and (x.get("price") or 0) > 0 and x.get("trackViewUrl"):
            items[x["trackId"]] = Product(
                title=x["trackName"], vendor=x["artistName"], price=x["price"], url=x["trackViewUrl"]
            )
    return list(items.values())


def peertube(client, query):
    r = client.get(
        "https://sepiasearch.org/api/v1/search/videos", params={"search": f'"{query}"', "count": 50, "nsfw": "false"}
    )
    r.raise_for_status()
    return [
        Video(title=x["name"], channel=x["channel"]["url"], views=x["views"], published=x["publishedAt"], url=x["url"])
        for x in r.json()["data"]
        if not x.get("nsfw") and not x.get("isLive") and x.get("channel", {}).get("url")
    ]


def youtube(provider: YouTubeDataApiOutlierProvider, query: str) -> list[Video]:
    ids = provider.search_videos(query, max_results=25, order="relevance")
    videos = provider.video_details(ids).values()
    dates = provider.channel_creation_dates([v.channel_id for v in videos])
    return [
        Video(
            title=v.title,
            channel=v.channel_id,
            views=v.views,
            published=v.published_at,
            created=dates.get(v.channel_id),
            url=f"https://www.youtube.com/watch?v={v.video_id}",
        )
        for v in videos
    ]


STOP = set(
    """a an the in on and or for of to from by with my your his her their that this is at as through into using
how what why learn learning guide guides handbook complete ultimate essential easy basic basics
practical master mastering
beginners beginner advanced book new introduction tips secrets best modern simple successful step american pro
professional
art science world about everything all great beginners s series bible illustrated edition dummies made make making
start starting more do like understanding really first only one top free better every today explained manual course
way big little quick perfect good real fun ideas techniques business amazing expert success principles strategies
power fundamentals everyday effective photo growing plant begin elementary unique beginning buying financial advice
advance custom light are after guidebook quickstart desk fool essentials
easily volume anthology magazine being""".split()
)


def concepts(seed: str, items: list[Product], encode: Encoder, limit: int) -> list[str]:
    """Mine distinct title phrases, then select relevant, semantically diverse search queries."""
    seed = normalize_topic(seed)
    if not seed or not items:
        return []
    counts = Counter()
    for item in items:
        terms = set()
        for part in re.split(r"[:;,|!?()–—]", item.title.lower()):
            words = normalize_topic(part).split()
            n = len(seed.split())
            for i in range(len(words) - n + 1):
                if " ".join(words[i : i + n]) != seed:
                    continue
                for j in (i - 1, i + n):
                    if 0 <= j < len(words) and words[j].isalpha() and len(words[j]) >= 3 and words[j] not in STOP:
                        terms.add(" ".join(words[min(i, j) : max(i + n, j + 1)]))
        counts.update(terms)
    if not counts:
        return []
    labels = sorted(counts)
    vectors = encode([seed, *labels, *[x.title for x in items]])
    candidates = vectors[1 : len(labels) + 1]
    relevance = candidates @ vectors[0]
    matches = candidates @ vectors[len(labels) + 1 :].T
    scores = np.array([min(counts[k], 5) for k in labels]) + relevance + np.clip(matches - 0.58, 0, 1).sum(axis=1)
    chosen = []
    for i in np.argsort(-scores):
        if relevance[i] < 0.40 or any(candidates[i] @ candidates[j] > 0.89 for j in chosen):
            continue
        chosen.append(i)
        if len(chosen) == limit:
            break
    return [labels[i] for i in chosen]


def research(seed, limit, client, encode, provider=None):
    listings = books(client, seed)
    labels = concepts(seed, listings, encode, limit)
    if not labels:
        raise ValueError(f"No distinct product-backed topics for {seed}. Try a broader category.")
    videos = {label: youtube(provider, label) if provider else peertube(client, label) for label in labels}
    return Scan(
        seed=seed,
        collected=datetime.now(UTC),
        platform="YouTube" if provider else "PeerTube",
        listings=listings,
        videos=videos,
    )


# Descriptions are semantic anchors, not a list of candidate markets.
FORMATS = [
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
        "sewing woodworking DIY repair craft workshop building construction hands on projects",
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
    min_views: int = Field(default=10, ge=1)
    author_weight: float = Field(default=60, ge=0, le=100)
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

        # Require a literal listing and keep the semantic video gate independent of views.
        products = [p for p in scan.listings if f" {name} " in f" {normalize_topic(p.title)} "]
        vendors = len({x.vendor.casefold().strip() for x in products if x.vendor.strip()})
        matched = {
            (v.channel, normalize_topic(v.title)): v
            for v in videos
            if similarity(v.title) >= 0.40 or name in normalize_topic(v.title)
        }
        hits = list(matched.values())
        channels = len({v.channel for v in hits})
        recent = [v for v in hits if 0 <= (scan.collected - v.published).days < 365]
        prior = [v for v in hits if 365 <= (scan.collected - v.published).days < 730]
        entrants = [v.views for v in hits if v.created and 0 <= (scan.collected - v.created).days < 365]
        style = max(FORMATS, key=lambda f: similarity(f[0]))
        if similarity(style[0]) < 0.24:
            style = FORMATS[-1]
        _, form, hours, workflow, offer, sponsors = style
        money = economics(hours, plan)
        commercial = round(
            plan.author_weight * min(vendors / 5, 1)
            + (100 - plan.author_weight) * max(0, 1 - money["cost"] / plan.budget),
            1,
        )
        typical = median(v.views for v in hits) if hits else None
        gaps = []
        if vendors < 2:
            gaps.append("Fewer than two distinct author credits")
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
                source=scan.platform,
                date=scan.collected.date().isoformat(),
                score=commercial,
                qualified=not gaps,
                gaps=gaps,
                authors=vendors,
                channels=channels,
                median=typical,
                recent=len(recent),
                prior=len(prior),
                entrant_median=median(entrants) if entrants else None,
                products=[p.model_dump(mode="json") for p in products],
                videos=[v.model_dump(mode="json") for v in sorted(hits, key=lambda v: -similarity(v.title))],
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
    return sorted(rows, key=lambda r: (not r["qualified"], -r["score"], r["name"]))
