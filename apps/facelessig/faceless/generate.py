"""Generation pipeline: OpenAI Images call → composition → disk → manifest."""

from __future__ import annotations

import base64
import json
import random
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openai import OpenAI
from PIL import Image, ImageOps

from . import compose, styles, templates
from .config import Config
from .quotes import Quote


@dataclass
class GenItem:
    index: int
    filename: str
    headline: str
    subtitle: str | None
    prompt: str
    model: str
    seed: int
    variation: int = 1


@dataclass
class GenResult:
    run_id: str
    run_dir: Path
    items: list[GenItem] = field(default_factory=list)


def _build_run_id(niche: str, style_name: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    safe_niche = re.sub(r"[^a-z0-9]+", "-", niche.lower()).strip("-") or "run"
    return f"{stamp}-{safe_niche}-{style_name}-{secrets.token_hex(6)}"


def _normalize_openai_output(b64: str) -> bytes:
    return base64.b64decode(b64)


# OpenAI gpt-image-1 accepts only these sizes. Preserve image geometry when
# adapting its 2:3 output to IG-native ratios using a cover crop, never stretching.
_OPENAI_ASPECT_TO_SIZE: dict[str, str] = {
    "1:1": "1024x1024",
    "4:5": "1024x1536",
    "9:16": "1024x1536",
}


_DEFAULT_OPENAI_MODEL = "gpt-image-1"


def _resolve_openai_model(model: str) -> str:
    """Style packs may carry legacy fal/Replicate ids — normalize to gpt-image-1."""
    if model.startswith(("gpt-image", "dall-e")):
        return model
    return _DEFAULT_OPENAI_MODEL


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    s = value.lstrip("#")
    if len(s) != 6:
        return (40, 40, 40)
    return tuple(int(s[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _dry_run_background(style_name: str, aspect: str, seed: int) -> Image.Image:
    """Solid background derived from the style's accent color, with a subtle
    radial vignette so layout previews look natural. No network calls."""
    pack = styles.get(style_name)
    w, h = compose.parse_aspect(aspect)
    rng = random.Random(seed)
    base = _hex_to_rgb(pack.accent_color)
    # Darken slightly so white text remains readable
    darkened = tuple(max(0, int(c * 0.55)) for c in base)
    img = Image.new("RGB", (w, h), darkened)
    # Speckle to make seeds visually distinct
    pixels = img.load()
    for _ in range(800):
        x, y = rng.randrange(w), rng.randrange(h)
        pixels[x, y] = tuple(min(255, c + rng.randint(-25, 35)) for c in darkened)  # type: ignore[index]
    return img


def _generate_background(
    *,
    client: OpenAI,
    style_name: str,
    prompt: str,
    aspect: str,
    quality: str = "medium",
) -> Image.Image:
    pack = styles.get(style_name)
    full_prompt = prompt
    if pack.negative_prompt:
        full_prompt = f"{prompt}. Avoid: {pack.negative_prompt}"

    kwargs: dict[str, Any] = {
        "model": _resolve_openai_model(pack.model),
        "prompt": full_prompt,
        "size": _OPENAI_ASPECT_TO_SIZE.get(aspect, "1024x1536"),
        "quality": quality,
        "n": 1,
        **pack.extra_input,
    }
    response = client.images.generate(**kwargs)
    b64 = response.data[0].b64_json
    if not b64:
        raise RuntimeError(f"OpenAI returned no image data: {response!r}")
    data = _normalize_openai_output(b64)
    img = compose.load_image_from_bytes(data)
    target = compose.parse_aspect(aspect)
    if img.size != target:
        # A direct resize distorts 4:5 and 9:16 images from provider 2:3
        # canvases. Cover and center-crop instead of non-uniform stretching.
        img = ImageOps.fit(img, target, method=Image.Resampling.LANCZOS)
    return img


def run(
    *,
    style_name: str,
    template_name: str,
    quotes: list[Quote],
    aspect: str = "4:5",
    niche: str = "general",
    seed: int | None = None,
    variations: int = 1,
    scene_override: str | None = None,
    dry_run: bool = False,
    quality: str = "medium",
    kicker: str | None = None,
    handle: str | None = None,
) -> GenResult:
    cfg = Config.load()
    client: OpenAI | None = None
    if not dry_run:
        client = OpenAI(api_key=cfg.require_openai())
    pack = styles.get(style_name)
    template = templates.get(template_name)

    # Claim an immutable output directory atomically. Never reopen a prior
    # run, even when parallel workers share the same second/niche/style.
    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    for _attempt in range(8):
        run_id = _build_run_id(niche, style_name)
        run_dir = cfg.output_dir / run_id
        try:
            run_dir.mkdir(mode=0o700)
        except FileExistsError:
            continue
        break
    else:
        raise FileExistsError("Unable to claim an unused output directory")

    rng = random.Random(seed)
    result = GenResult(run_id=run_id, run_dir=run_dir)

    for i, quote in enumerate(quotes, start=1):
        scene = scene_override or _scene_from_quote(quote)
        prompt = pack.build_prompt(scene)

        for v in range(1, variations + 1):
            item_seed = rng.randint(1, 2**31 - 1)
            if dry_run:
                background = _dry_run_background(style_name, aspect, item_seed)
            else:
                assert client is not None
                background = _generate_background(
                    client=client,
                    style_name=style_name,
                    prompt=prompt,
                    aspect=aspect,
                    quality=quality,
                )
            effective_kicker = (
                kicker if kicker is not None else (niche if niche != "general" else None)
            )
            rendered = compose.render(
                compose.ComposeInput(
                    background=background,
                    style=pack,
                    template=template,
                    headline=quote.headline,
                    subtitle=quote.subtitle,
                    kicker=effective_kicker,
                    handle=handle,
                )
            )
            filename = f"post_{i:03d}.png" if variations == 1 else f"post_{i:03d}_v{v:02d}.png"
            # Exclusive creation protects even against an accidental
            # duplicate filename within the same run.
            with (run_dir / filename).open("xb") as image_file:
                rendered.save(image_file, format="PNG", optimize=True)
            result.items.append(
                GenItem(
                    index=i,
                    filename=filename,
                    headline=quote.headline,
                    subtitle=quote.subtitle,
                    prompt=prompt,
                    model="dry-run" if dry_run else pack.model,
                    seed=item_seed,
                    variation=v,
                )
            )

    _write_manifest(
        result,
        style_name=style_name,
        template_name=template_name,
        aspect=aspect,
        niche=niche,
        variations=variations,
        dry_run=dry_run,
        scene_override=scene_override,
        quality=quality,
    )
    return result


def run_multi_style(
    *,
    style_names: list[str],
    template_name: str,
    quotes: list[Quote],
    aspect: str = "4:5",
    niche: str = "general",
    seed: int | None = None,
    variations: int = 1,
    scene_override: str | None = None,
    dry_run: bool = False,
    quality: str = "medium",
    kicker: str | None = None,
    handle: str | None = None,
) -> list[GenResult]:
    """Fan a quote set across multiple style packs — one run dir per style."""
    results: list[GenResult] = []
    for style_name in style_names:
        results.append(
            run(
                style_name=style_name,
                template_name=template_name,
                quotes=quotes,
                aspect=aspect,
                niche=niche,
                seed=seed,
                variations=variations,
                scene_override=scene_override,
                dry_run=dry_run,
                quality=quality,
                kicker=kicker,
                handle=handle,
            )
        )
    return results


def _scene_from_quote(quote: Quote) -> str:
    """Generate a visual scene description from the quote.
    Kept simple for v1: the style pack carries the heavy aesthetic, the scene
    keyword just gives variation so every image isn't identical.
    """
    text = (quote.subtitle or quote.headline).lower()
    keywords = [
        ("warrior", "lone warrior in dramatic stance"),
        ("battle", "aftermath of an epic battle"),
        ("mountain", "figure on mountain peak overlooking valley"),
        ("ocean", "lone figure facing crashing waves"),
        ("storm", "figure walking through storm"),
        ("city", "figure on rooftop overlooking city skyline"),
        ("forest", "figure walking through misty forest"),
        ("desert", "figure crossing endless desert"),
        ("dawn", "figure facing the rising sun"),
        ("night", "figure under starry night sky"),
        ("road", "endless road stretching to horizon"),
    ]
    for kw, scene in keywords:
        if kw in text:
            return scene
    return "powerful symbolic figure in evocative landscape"


def _write_manifest(
    result: GenResult,
    *,
    style_name: str,
    template_name: str,
    aspect: str,
    niche: str,
    variations: int,
    dry_run: bool,
    scene_override: str | None,
    quality: str,
) -> None:
    payload = {
        "run_id": result.run_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "config": {
            "niche": niche,
            "style": style_name,
            "template": template_name,
            "aspect": aspect,
            "variations": variations,
            "dry_run": dry_run,
            "scene_override": scene_override,
            "quality": quality,
        },
        "reproducibility": {
            "provider_image_replayable_by_seed": False,
            "seed_applies_to": "dry_run_backgrounds" if dry_run else "none",
        },
        "items": [
            {
                "index": item.index,
                "variation": item.variation,
                "filename": item.filename,
                "headline": item.headline,
                "subtitle": item.subtitle,
                "prompt": item.prompt,
                "model": item.model,
                "seed": item.seed,
                "seed_scope": ("dry_run_background_only" if dry_run else "not_applied_to_provider"),
            }
            for item in result.items
        ],
    }
    # Never overwrite an earlier manifest, even if a caller accidentally
    # passes an existing GenResult.
    with (result.run_dir / "manifest.json").open("x", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
