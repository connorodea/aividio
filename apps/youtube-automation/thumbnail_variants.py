#!/usr/bin/env python3
"""
thumbnail_variants — generate thumbnail *backgrounds* to A/B, keeping our type.

``thumbnail_gen`` composes one thumbnail: the title set over the channel's flat
palette with ImageMagick. It always works and never surprises, but there is
nothing to test against and no image behind the words.

This generates candidate backgrounds through Monid and hands them to
``thumbnail_gen`` to letter. The division is deliberate and it is the whole
design: **the model makes the background, our code puts the words on.**

Why that split matters. The locked-palette guardrail exists so every video in a
channel looks like one show — that is a defence against the mass-AI-content
demonetisation this repo is built around. A generative model asked for
on-brand type will drift, and drift is exactly what the guardrail forbids. So
the palette is *requested* in the prompt (a hint the model may ignore) and the
typography is *enforced* in ImageMagick (code that cannot). Never move the text
into the prompt.

Providers, selected with ``--provider``:

``minimax``  (default) ``$0.0035`` per image, ``aspect_ratio: "16:9"``, and up to
             9 images in ONE call — so three variants is one charge of
             ``$0.0105``, not three round trips.
``openai``   ``gpt-image-2``. Generates a native 1280x720 (both edges are
             multiples of 16 and it clears the pixel floor), so no crop step.
             **Currently unusable: Monid's upstream OpenAI key returns 401.**
             Kept wired because that is someone else's outage, not our bug.

Input:  scripts/<slug>/<base>.json + channels/<slug>/config.yml
Output: thumbnails/<slug>/variants/<base>_<n>.jpg

Usage:
    ./thumbnail_variants.py scripts/jung-wisdom/<base>.json \\
        --config channels/jung-wisdom/config.yml --n 3
    ./thumbnail_variants.py <script.json> --config <config.yml> --provider openai
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml

import monid_client

ROOT = Path(__file__).resolve().parent

MINIMAX_PROVIDER = "minimax"
MINIMAX_ENDPOINT = "/v1/image_generation"
OPENAI_PROVIDER = "openai"
OPENAI_ENDPOINT = "/v1/image/gpt-image-2"

DEFAULT_N = 3
MAX_N = 9                      # minimax's own ceiling
WAIT_S = 180
CACHE_TTL_S = 30 * 24 * 3600   # an image for a given prompt never changes

# YouTube's thumbnail spec. gpt-image-2 accepts it natively; minimax gets the
# equivalent aspect ratio and is resized on composite.
TW, TH = 1280, 720

# Prompt scaffolding. The negative half is load-bearing: a generated background
# with the model's own garbled lettering in it is unusable, and every image
# model will add text to a "thumbnail" unless told not to.
STYLE_PREFIX = ("Cinematic, photographic, atmospheric background plate for a "
                "long-form video thumbnail.")
NEGATIVE_SUFFIX = ("Absolutely no text, no words, no letters, no numbers, no "
                   "captions, no watermarks, no logos, no signatures. "
                   "Leave the left third visually calm and uncluttered so a "
                   "title can be composited over it.")


# ---------------------------------------------------------------------------
# Prompt construction (pure)
# ---------------------------------------------------------------------------


def build_prompt(script: dict, channel: dict, *, max_chars: int = 1400) -> str:
    """Assemble the generation prompt from the script and the channel's palette.

    Prefers the script's ``thumbnail_concept`` — which ``script_gen`` already
    asks the LLM for and which nothing consumed until now — and falls back to
    the title. The palette hexes go in as a *request*; enforcement is the text
    overlay's job, not the model's.

    ``max_chars`` is minimax's 1500-character limit with headroom.
    """
    concept = (script.get("thumbnail_concept") or script.get("title") or "").strip()
    visuals = channel.get("visuals") or {}
    palette = [h for h in (visuals.get("palette_hex") or []) if isinstance(h, str)]
    niche = (channel.get("channel") or {}).get("niche", "")

    parts = [STYLE_PREFIX]
    if concept:
        parts.append(f"Subject: {concept}.")
    if niche:
        parts.append(f"Genre: {niche}.")
    if palette:
        parts.append("Colour palette, follow it closely: "
                     + ", ".join(palette[:5]) + ".")
    style = visuals.get("style")
    if style:
        parts.append(f"Visual register: {str(style).replace('_', ' ')}.")
    parts.append(NEGATIVE_SUFFIX)

    prompt = " ".join(parts)
    return prompt[:max_chars].rsplit(" ", 1)[0] if len(prompt) > max_chars else prompt


# ---------------------------------------------------------------------------
# Response shaping (pure)
# ---------------------------------------------------------------------------


def minimax_images(output) -> list[str]:
    """Image URLs (or base64 payloads) out of a minimax response.

    Live shape is ``{"id": ..., "data": {"image_urls": [...]}}``; the flatter
    ``{"image_urls": [...]}`` and a bare list are accepted too, because one
    live sample is not a contract.
    """
    if isinstance(output, list):
        return [u for u in output if isinstance(u, str) and u.strip()]
    if not isinstance(output, dict):
        return []
    for container in (output.get("data"), output):
        if isinstance(container, dict):
            for key in ("image_urls", "images", "urls", "image_base64"):
                value = container.get(key)
                if isinstance(value, list):
                    return [u for u in value if isinstance(u, str) and u.strip()]
    return []


def openai_images(output) -> list[str]:
    """Image payloads out of a gpt-image-2 response (``data[].b64_json`` / ``url``).

    Untested against a live response — Monid's upstream key returns 401 — so
    this reads the documented OpenAI Images shape and is deliberately lenient.
    """
    if not isinstance(output, dict):
        return []
    rows = output.get("data")
    out: list[str] = []
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict):
                payload = row.get("b64_json") or row.get("url")
                if isinstance(payload, str) and payload.strip():
                    out.append(payload.strip())
            elif isinstance(row, str) and row.strip():
                out.append(row.strip())
    return out


def is_url(payload: str) -> bool:
    return isinstance(payload, str) and payload.startswith(("http://", "https://"))


# ---------------------------------------------------------------------------
# Providers (network, injectable)
# ---------------------------------------------------------------------------


def fetch_minimax(prompt: str, *, n: int, **call_kw) -> list[str]:
    """Generate ``n`` 16:9 images in a single call."""
    call_kw.setdefault("wait_s", WAIT_S)
    call_kw.setdefault("ttl_s", CACHE_TTL_S)
    output = monid_client.call(
        MINIMAX_PROVIDER, MINIMAX_ENDPOINT,
        body={"model": "image-01", "prompt": prompt, "aspect_ratio": "16:9",
              "response_format": "url", "n": max(1, min(int(n), MAX_N))},
        **call_kw)
    return minimax_images(output)


def fetch_openai(prompt: str, *, n: int, **call_kw) -> list[str]:
    """Generate ``n`` images at native 1280x720, one call each.

    gpt-image-2 takes neither ``n`` nor a seed, so this is n round trips and n
    charges. It also means n identical requests, which would all collide on the
    same cache key and hand back one image n times — so each variant carries a
    distinguishing line in its own prompt. That line is what makes the cache
    key differ; it is phrased as a composition instruction rather than a bare
    counter so it does not read as noise to the model.
    """
    call_kw.setdefault("wait_s", WAIT_S)
    call_kw.setdefault("ttl_s", CACHE_TTL_S)
    framings = ("Wide establishing framing.", "Tighter, more intimate framing.",
                "Low-angle framing with strong depth.", "High-angle framing.",
                "Off-centre framing with negative space.",
                "Silhouetted framing against light.", "Close, textural framing.",
                "Distant framing, subject small in the frame.",
                "Symmetrical, centred framing.")
    out: list[str] = []
    for index in range(max(1, min(int(n), MAX_N))):
        output = monid_client.call(
            OPENAI_PROVIDER, OPENAI_ENDPOINT,
            body={"prompt": f"{prompt} {framings[index]}",
                  "size": f"{TW}x{TH}", "quality": "low",
                  "background": "opaque"},
            **call_kw)
        out += openai_images(output)
    return out


PROVIDERS = {"minimax": fetch_minimax, "openai": fetch_openai}


def _download(url: str, timeout: float = 60.0) -> bytes:
    """Fetch one image's bytes. The only network I/O outside monid_client."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.read()
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise monid_client.MonidError(f"could not download image: {exc}") from exc


def payload_bytes(payload: str, *, downloader=_download) -> bytes:
    """Decode one image payload, whether it is a URL or base64.

    minimax URLs **expire in 24 hours**, so they are downloaded immediately
    rather than stored and fetched later.
    """
    if is_url(payload):
        return downloader(payload)
    try:
        return base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise monid_client.MonidError(f"image payload was neither a URL nor "
                                      f"base64: {exc}") from exc


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def variants_dir(slug: str, out_dir: Path | None = None) -> Path:
    return (Path(out_dir) if out_dir else ROOT / "thumbnails") / slug / "variants"


def generate(script: dict, channel: dict, *, n: int = DEFAULT_N,
             provider: str = "minimax", out_dir: Path | None = None,
             base: str = "thumb", fetcher=None, downloader=_download,
             call_kwargs: dict | None = None) -> dict:
    """Generate and save ``n`` background candidates.

    A partial result is a result: if two of three images download and the third
    does not, the two are saved and the failure is reported. A thumbnail
    pipeline that returns nothing because one CDN hiccuped is worse than one
    that returns two options.
    """
    fetch = fetcher or PROVIDERS.get(provider)
    if fetch is None:
        raise monid_client.MonidError(
            f"unknown provider {provider!r} (have: {', '.join(sorted(PROVIDERS))})")

    prompt = build_prompt(script, channel)
    slug = (channel.get("channel") or {}).get("slug", "channel")
    errors: list[str] = []
    try:
        payloads = fetch(prompt, n=n, **(call_kwargs or {}))
    except monid_client.MonidError as exc:
        return {"prompt": prompt, "provider": provider, "paths": [],
                "requested": n, "errors": [str(exc)]}

    directory = variants_dir(slug, out_dir)
    paths: list[str] = []
    for index, payload in enumerate(payloads, start=1):
        try:
            data = payload_bytes(payload, downloader=downloader)
        except monid_client.MonidError as exc:
            errors.append(f"variant {index}: {exc}")
            continue
        if not data:
            errors.append(f"variant {index}: empty image")
            continue
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{base}_{index}.jpg"
        path.write_bytes(data)
        paths.append(str(path))

    if payloads and not paths:
        errors.append(f"{len(payloads)} image(s) returned but none could be saved")
    if not payloads:
        errors.append("provider returned no images")
    return {"prompt": prompt, "provider": provider, "paths": paths,
            "requested": n, "errors": errors}


def main() -> int:  # pragma: no cover - argparse glue, logic tested directly
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("script_json", type=Path)
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--n", type=int, default=DEFAULT_N,
                    help=f"Variants to generate (1-{MAX_N}) — this is the cost dial")
    ap.add_argument("--provider", choices=sorted(PROVIDERS), default="minimax")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()

    channel = yaml.safe_load(args.config.read_text())
    script = json.loads(args.script_json.read_text())
    slug = channel["channel"]["slug"]
    state_dir = ROOT / "channels" / slug / "state"

    result = generate(script, channel, n=args.n, provider=args.provider,
                      out_dir=args.out, base=args.script_json.stem,
                      call_kwargs={"cache_dir": state_dir / "monid_cache",
                                   "ledger_path": state_dir / "monid_spend.jsonl"})
    for err in result["errors"]:
        print(f"!! {err}", file=sys.stderr)
    if not result["paths"]:
        print("!! no variants generated — thumbnail_gen's palette thumbnail is "
              "still available and needs no network")
        return 1

    print(f"[thumbnail_variants] {slug}: {len(result['paths'])} of "
          f"{result['requested']} via {result['provider']}")
    for path in result["paths"]:
        print(f"  {path}")
    print("\nLetter one with the channel's locked typography:")
    print(f"  ./thumbnail_gen.py {args.script_json} --config {args.config} "
          f"--background {result['paths'][0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
