"""Inline ``ProviderRef`` asset materialization for ``RenderSpec`` through ``providers/budget.py``.

Resolves ``tts``, ``image``, ``video``, and ``music`` ``ProviderRef`` clips prior to FFmpeg compositing:
1. Computes a tenant-scoped deterministic content hash.
2. Serves verified hits from the tenant content-hash cache (zero provider call, zero charge).
3. On cache miss, atomically reserves worst-case spend through ``providers/budget.CostBudget``, dispatches
   the configured provider adapter, records external request IDs, settles actual spend (or releases/marks
   uncertain fail-closed), caches the output atomically, and returns full ``Provenance`` for ``timeline.json``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from video_studio.config import Settings, get_settings
from video_studio.effects import load_library
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import BudgetCapExceeded, CostBudget, Reservation, estimate_model_cost
from video_studio.providers.offline import EspeakTTS, ProceduralMediaProvider
from video_studio.render import RenderError, _ffmpeg, _run
from video_studio.render_spec import ProviderRef
from video_studio.timeline import Provenance

ProviderKind = Literal["tts", "image", "video", "music"]

SUPPORTED_PROVIDERS: dict[ProviderKind, frozenset[str]] = {
    "image": frozenset({"procedural", "openrouter_image", "replicate", "fal", "pexels", "pixabay", "dalle"}),
    "video": frozenset({"procedural", "pexels", "pixabay", "replicate", "fal"}),
    "tts": frozenset({"espeak", "kokoro", "fish_audio", "deepgram", "openai", "elevenlabs", "fal", "replicate"}),
    "music": frozenset({"procedural", "effects_pack", "local"}),
}

FREE_PROVIDERS: frozenset[str] = frozenset(
    {"local", "procedural", "espeak", "kokoro", "pexels", "pixabay", "effects_pack"}
)

_CLIP_KIND_TO_PROVIDER_KINDS: dict[str, frozenset[ProviderKind]] = {
    "image": frozenset({"image"}),
    "video": frozenset({"video"}),
    "audio": frozenset({"tts", "music"}),
}


@dataclass(frozen=True)
class ProviderDispatchResult:
    """Raw output produced by a single provider adapter call (real or stubbed)."""

    path: Path
    kind: Literal["image", "video", "audio"]
    provenance: Provenance
    actual_usd: float | None = None
    provider_request_id: str | None = None
    provider_meta: dict[str, Any] | None = None


@dataclass(frozen=True)
class MaterializedAsset:
    """Materialized local file + provenance + budget/cache metadata ready for FFmpeg rendering."""

    path: Path
    kind: Literal["image", "video", "audio"]
    sha256: str
    provenance: Provenance
    content_hash: str
    cached: bool
    cost_usd: float
    reservation_id: str | None = None
    cost_basis: Literal["confirmed", "estimated", "free", "cached"] = "free"
    actual_cost_usd: float | None = None
    estimated_cost_usd: float = 0.0
    provider_request_id: str | None = None


ProviderHandler = Callable[..., ProviderDispatchResult]


def _sha256_file(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def resolve_provider_kind(clip_kind: str, ref: ProviderRef) -> ProviderKind:
    """Infer or validate the semantic provider kind (``tts``, ``image``, ``video``, ``music``) for ``ref``."""
    allowed = _CLIP_KIND_TO_PROVIDER_KINDS.get(clip_kind)
    if allowed is None:
        raise ValueError(f"clip kind {clip_kind!r} does not support inline provider materialization")
    if ref.kind is not None:
        if ref.kind not in allowed:
            raise ValueError(f"provider kind {ref.kind!r} is not valid for a {clip_kind!r} clip")
        return ref.kind
    if clip_kind == "image":
        return "image"
    if clip_kind == "video":
        return "video"
    # audio clip: infer music vs tts from provider name
    if ref.name in SUPPORTED_PROVIDERS["music"]:
        return "music"
    return "tts"


def validate_provider_ref(
    clip_kind: str,
    ref: ProviderRef,
    *,
    allow_custom_providers: bool = False,
) -> str | None:
    """Return an error description if ``ref`` cannot be materialized for ``clip_kind``, else ``None``."""
    try:
        pkind = resolve_provider_kind(clip_kind, ref)
    except ValueError as exc:
        return str(exc)

    if not allow_custom_providers and ref.name not in SUPPORTED_PROVIDERS[pkind]:
        supported = ", ".join(sorted(SUPPORTED_PROVIDERS[pkind]))
        return f"unsupported {pkind} provider {ref.name!r}; supported: {supported}"

    if pkind == "tts" and not (ref.prompt and ref.prompt.strip()):
        return f"tts provider {ref.name!r} requires a non-empty prompt"
    if pkind in ("image", "video") and ref.name != "procedural" and not (ref.prompt and ref.prompt.strip()):
        return f"{pkind} provider {ref.name!r} requires a non-empty prompt"
    return None


def _resolve_effective_ref_settings(
    ref: ProviderRef,
    *,
    provider_kind: ProviderKind,
    settings: Settings | None,
    seed: int,
) -> tuple[str | None, str | None, float | None, dict[str, Any] | None, int | None]:
    """Resolve all effective model, voice, speed, quality/params, and seed values before cache hashing."""
    model = ref.model
    voice = ref.voice
    speed = ref.speed
    params = dict(ref.params) if ref.params else {}
    effective_seed: int | None = (
        seed if (ref.name == "procedural" or provider_kind in ("image", "video", "music")) else None
    )

    if settings is not None:
        if provider_kind == "tts":
            if speed is None:
                speed = 1.0
            if ref.name == "openai":
                model = model or settings.openai_tts_model
                voice = (voice or settings.openai_tts_voice).strip().removeprefix("openai:")
            elif ref.name == "elevenlabs":
                model = model or settings.elevenlabs_tts_model
                raw_v = (voice or settings.elevenlabs_voice_id).strip().removeprefix("elevenlabs:")
                voice = raw_v or None
            elif ref.name == "fish_audio":
                from video_studio.providers.fish_audio_tts import resolve_fish_voice

                model = model or settings.fish_audio_tts_model
                voice = resolve_fish_voice(voice, settings.fish_audio_voice)
            elif ref.name == "deepgram":
                model = model or voice or settings.deepgram_tts_model
                voice = model
            elif ref.name == "fal":
                from video_studio.providers.hosted_tts import resolve_hosted_tts_target

                model, voice = resolve_hosted_tts_target(
                    "fal",
                    model=model,
                    voice=voice,
                    default_model=settings.fal_tts_model,
                )
            elif ref.name == "replicate":
                from video_studio.providers.hosted_tts import resolve_hosted_tts_target

                model, voice = resolve_hosted_tts_target(
                    "replicate",
                    model=model,
                    voice=voice,
                    default_model=settings.replicate_tts_model,
                )
            elif ref.name == "kokoro":
                voice = voice or settings.kokoro_voice
            elif ref.name == "espeak":
                voice = voice or "en-us"
        elif provider_kind == "image":
            if ref.name == "dalle":
                from video_studio.providers.openai_images import resolve_image_quality

                model = model or settings.openai_image_model
                raw_q = params.get("quality") or settings.openai_image_quality
                try:
                    params["quality"] = resolve_image_quality(str(raw_q), model=model)
                except ProviderError:
                    params["quality"] = str(raw_q)
            elif ref.name == "openrouter_image":
                model = model or settings.openrouter_image_model
            elif ref.name == "replicate":
                model = model or settings.replicate_image_model
            elif ref.name == "fal":
                model = model or settings.fal_image_model
        elif provider_kind == "video":
            if ref.name == "replicate":
                model = model or settings.replicate_video_model
            elif ref.name == "fal":
                model = model or settings.fal_video_model

    return model, voice, speed, (params or None), effective_seed


def compute_content_hash(
    ref: ProviderRef,
    *,
    tenant_id: uuid.UUID | None,
    clip_kind: str,
    provider_kind: ProviderKind,
    width: int,
    height: int,
    duration_ms: int,
    seed: int = 0,
    settings: Settings | None = None,
) -> str:
    """Compute a tenant-scoped deterministic SHA-256 content hash for cache keying and budget idempotency."""
    eff_model, eff_voice, eff_speed, eff_params, eff_seed = _resolve_effective_ref_settings(
        ref,
        provider_kind=provider_kind,
        settings=settings,
        seed=seed,
    )
    payload = {
        "v": 2,
        "tenant": str(tenant_id) if tenant_id is not None else "local",
        "clip_kind": clip_kind,
        "provider_kind": provider_kind,
        "name": ref.name,
        "model": eff_model,
        "prompt": ref.prompt,
        "voice": eff_voice,
        "speed": eff_speed,
        "params": eff_params,
        "width": width if provider_kind in ("image", "video") else None,
        "height": height if provider_kind in ("image", "video") else None,
        "duration_ms": duration_ms if provider_kind in ("video", "music") else None,
        "seed": eff_seed,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def estimate_provider_cost_usd(
    provider_kind: ProviderKind,
    ref: ProviderRef,
    settings: Settings,
    *,
    width: int = 1080,
    height: int = 1920,
) -> float | None:
    """Return model- and input-aware USD estimate for one provider call, or `None` when rates are unknown."""
    name = ref.name
    if name in FREE_PROVIDERS:
        return 0.0
    if name == "dalle" and provider_kind == "image":
        from video_studio.providers.openai_images import OpenAIImageProvider

        model = ref.model or settings.openai_image_model
        raw_quality = (ref.params or {}).get("quality")
        quality = str(raw_quality) if raw_quality else settings.openai_image_quality
        try:
            est = OpenAIImageProvider("pricing", model=model, quality=quality).estimate_cost(f"{width}x{height}")
        except ProviderError:
            return None
        return est.estimated_usd
    if name == "replicate":
        if provider_kind == "image":
            return float(settings.replicate_image_price_usd)
        if provider_kind == "video":
            return float(settings.replicate_video_price_usd)
        if provider_kind == "tts":
            from video_studio.providers.hosted_tts import resolve_hosted_tts_target

            chosen_model, _ = resolve_hosted_tts_target(
                "replicate",
                model=ref.model,
                voice=ref.voice,
                default_model=settings.replicate_tts_model,
            )
            model = chosen_model.strip().lower()
            prompt_text = ref.prompt or ""
            qty = float(len(prompt_text)) if prompt_text.strip() else None
            return estimate_model_cost("replicate", model, quantity=qty, expected_unit="character").estimated_usd
    if name == "openrouter_image" and provider_kind == "image":
        return float(settings.openrouter_image_max_usd_per_image)
    if name == "fal":
        if provider_kind in ("image", "video"):
            return None
        if provider_kind == "tts":
            from video_studio.providers.hosted_tts import resolve_hosted_tts_target

            chosen_model, _ = resolve_hosted_tts_target(
                "fal",
                model=ref.model,
                voice=ref.voice,
                default_model=settings.fal_tts_model,
            )
            model = chosen_model.strip().lower()
            prompt_text = ref.prompt or ""
            qty = float(len(prompt_text)) if prompt_text.strip() else None
            return estimate_model_cost("fal", model, quantity=qty, expected_unit="character").estimated_usd
    if name == "deepgram" and provider_kind == "tts":
        prompt_text = ref.prompt or ""
        qty = float(len(prompt_text)) if prompt_text.strip() else None
        return estimate_model_cost("deepgram", "aura-2", quantity=qty, expected_unit="character").estimated_usd
    if name == "fish_audio" and provider_kind == "tts":
        model = (ref.model or settings.fish_audio_tts_model).strip().lower()
        prompt_text = ref.prompt or ""
        if not prompt_text.strip():
            probe = estimate_model_cost("fish_audio", model, quantity=1.0, expected_unit="character")
            return 0.0 if probe.estimated_usd == 0.0 else None
        utf8_bytes = float(len(prompt_text.encode("utf-8")))
        return estimate_model_cost("fish_audio", model, quantity=utf8_bytes, expected_unit="character").estimated_usd
    if name == "openai" and provider_kind == "tts":
        model = (ref.model or settings.openai_tts_model).strip().lower()
        prompt_text = ref.prompt or ""
        qty = float(len(prompt_text)) if prompt_text.strip() else None
        return estimate_model_cost("openai", model, quantity=qty, expected_unit="character").estimated_usd
    if name == "elevenlabs" and provider_kind == "tts":
        model = (ref.model or settings.elevenlabs_tts_model).strip().lower()
        prompt_text = ref.prompt or ""
        qty = float(len(prompt_text)) if prompt_text.strip() else None
        return estimate_model_cost("elevenlabs", model, quantity=qty, expected_unit="character").estimated_usd
    # Unknown rate: never fabricate a fixed fallback dollar amount.
    return None


def _cache_dir_for_tenant(base_cache_dir: Path, tenant_id: uuid.UUID | None) -> Path:
    bucket = tenant_id.hex if tenant_id is not None else "local"
    return base_cache_dir / bucket


def _read_cache_hit(
    cache_bucket: Path,
    content_hash: str,
    dest_dir: Path,
    dest_stem: str,
) -> MaterializedAsset | None:
    meta_path = cache_bucket / f"{content_hash}.meta.json"
    if not meta_path.is_file() or meta_path.is_symlink():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    filename = meta.get("filename")
    expected_sha = meta.get("sha256")
    kind = meta.get("kind")
    prov_raw = meta.get("provenance")
    if (
        not isinstance(filename, str)
        or "/" in filename
        or "\\" in filename
        or not isinstance(expected_sha, str)
        or kind not in ("image", "video", "audio")
        or not isinstance(prov_raw, dict)
    ):
        return None
    cached_file = cache_bucket / filename
    if not cached_file.is_file() or cached_file.is_symlink():
        return None
    if _sha256_file(cached_file) != expected_sha:
        return None
    suffix = cached_file.suffix or ".bin"
    staged = dest_dir / f"{dest_stem}{suffix}"
    dest_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(cached_file, staged)
    prov = Provenance.model_validate({**prov_raw, "content_hash": content_hash, "cached": True})
    return MaterializedAsset(
        path=staged,
        kind=kind,
        sha256=expected_sha,
        provenance=prov,
        content_hash=content_hash,
        cached=True,
        cost_usd=0.0,
        reservation_id=meta.get("reservation_id"),
        cost_basis="cached",
        actual_cost_usd=0.0,
        estimated_cost_usd=0.0,
    )


def _write_cache_entry(
    cache_bucket: Path,
    content_hash: str,
    src_path: Path,
    *,
    kind: Literal["image", "video", "audio"],
    sha256: str,
    provenance: Provenance,
    reservation_id: str | None,
) -> None:
    cache_bucket.mkdir(parents=True, exist_ok=True)
    suffix = src_path.suffix or ".bin"
    filename = f"{content_hash}{suffix}"
    target = cache_bucket / filename
    tmp_file = cache_bucket / f".{filename}.{uuid.uuid4().hex[:8]}.tmp"
    shutil.copyfile(src_path, tmp_file)
    os.replace(tmp_file, target)

    meta = {
        "content_hash": content_hash,
        "filename": filename,
        "kind": kind,
        "sha256": sha256,
        "provenance": provenance.model_dump(mode="json", exclude_none=True),
        "reservation_id": reservation_id,
    }
    meta_target = cache_bucket / f"{content_hash}.meta.json"
    tmp_meta = cache_bucket / f".{content_hash}.{uuid.uuid4().hex[:8]}.meta.tmp"
    tmp_meta.write_text(json.dumps(meta, sort_keys=True, indent=2), encoding="utf-8")
    os.replace(tmp_meta, meta_target)


def _generate_procedural_video(
    prompt: str,
    out_dir: Path,
    *,
    width: int,
    height: int,
    duration_ms: int,
    seed: int,
    fps: int = 30,
) -> ProviderDispatchResult:
    """Create a deterministic zero-cost procedural MP4 clip via ProceduralMediaProvider + FFmpeg."""
    img_res = ProceduralMediaProvider().fetch(prompt or "scene", seed % 100, out_dir, width, height)
    mp4_path = out_dir / f"procedural_vid_{seed & 0xFFFFFFFF:08x}.mp4"
    dur_s = max(0.1, duration_ms / 1000.0)
    frames = max(1, round(duration_ms * fps / 1000))
    _run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-threads",
            "1",
            "-loop",
            "1",
            "-framerate",
            str(fps),
            "-i",
            str(img_res.path),
            "-vf",
            f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1",
            "-t",
            f"{dur_s:.6f}",
            "-frames:v",
            str(frames),
            "-fflags",
            "+bitexact",
            "-flags:v",
            "+bitexact",
            "-map_metadata",
            "-1",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-x264-params",
            "threads=1:sliced-threads=0:non-deterministic=0",
            "-r",
            str(fps),
            str(mp4_path),
        ],
        60,
    )
    return ProviderDispatchResult(
        path=mp4_path,
        kind="video",
        provenance=Provenance(source="procedural", license="original work (generated)"),
        actual_usd=0.0,
    )


def _generate_procedural_music(
    out_dir: Path,
    *,
    duration_ms: int,
    seed: int,
    sample_rate: int = 44100,
    channels: int = 2,
) -> ProviderDispatchResult:
    """Generate a deterministic zero-cost ambient chord bed WAV for ``provider.kind='music'``."""
    base_freqs = (220.0, 261.63, 293.66, 329.63)
    f1 = base_freqs[seed % len(base_freqs)]
    f2 = f1 * 1.5
    dur_s = max(0.1, duration_ms / 1000.0)
    cl = "mono" if channels == 1 else "stereo"
    wav_path = out_dir / f"procedural_music_{seed & 0xFFFFFFFF:08x}.wav"
    _run(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-threads",
            "1",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={f1:.2f}:sample_rate={sample_rate}:duration={dur_s:.6f}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={f2:.2f}:sample_rate={sample_rate}:duration={dur_s:.6f}",
            "-filter_complex",
            f"[0:a][1:a]amix=inputs=2:normalize=0,volume=-12dB,aformat=sample_rates={sample_rate}:channel_layouts={cl}[a]",
            "-map",
            "[a]",
            "-t",
            f"{dur_s:.6f}",
            "-fflags",
            "+bitexact",
            "-flags:a",
            "+bitexact",
            "-map_metadata",
            "-1",
            "-c:a",
            "pcm_s16le",
            "-ar",
            str(sample_rate),
            "-ac",
            str(channels),
            str(wav_path),
        ],
        60,
    )
    return ProviderDispatchResult(
        path=wav_path,
        kind="audio",
        provenance=Provenance(source="procedural", license="original work (generated)"),
        actual_usd=0.0,
    )


def _dispatch_builtin_provider(
    provider_kind: ProviderKind,
    ref: ProviderRef,
    *,
    work_dir: Path,
    width: int,
    height: int,
    duration_ms: int,
    seed: int,
    settings: Settings,
    budget: CostBudget,
    reservation: Reservation,
) -> ProviderDispatchResult:
    """Dispatch to an existing adapter in ``video_studio.providers.*``."""
    name = ref.name
    prompt = (ref.prompt or "").strip()

    if provider_kind == "image":
        if name == "procedural":
            res = ProceduralMediaProvider().fetch(prompt or "scene", seed % 100, work_dir, width, height)
            return ProviderDispatchResult(path=res.path, kind="image", provenance=res.provenance, actual_usd=0.0)
        if name == "openrouter_image":
            if not settings.openrouter_api_key:
                raise ProviderError("openrouter_image: VS_OPENROUTER_API_KEY is not configured", retryable=False)
            from video_studio.providers.openrouter_images import OpenRouterImages

            client = OpenRouterImages(
                api_key=settings.openrouter_api_key,
                model=ref.model or settings.openrouter_image_model,
                max_usd_per_job=settings.openrouter_image_max_usd_per_job,
                max_usd_per_image=settings.openrouter_image_max_usd_per_image,
            )
            receipt = client.generate(prompt, work_dir, canvas=(width, height))
            return ProviderDispatchResult(
                path=receipt.path,
                kind="image",
                provenance=Provenance(source="openrouter_image", license="AI-generated (OpenRouter)"),
                actual_usd=float(receipt.cost_usd),
                provider_request_id=receipt.generation_id or receipt.dispatch_id,
                provider_meta={"dispatch_id": receipt.dispatch_id},
            )
        if name == "replicate":
            if not settings.replicate_api_token:
                raise ProviderError("replicate: VS_REPLICATE_API_TOKEN is not configured", retryable=False)
            from video_studio.providers.replicate import ReplicateImageProvider

            with ReplicateImageProvider(
                settings.replicate_api_token,
                model=ref.model or settings.replicate_image_model,
                price_usd=settings.replicate_image_price_usd,
                budget=budget,
            ) as prov:
                res = prov.fetch(prompt, seed % 100, work_dir, width, height)
            return ProviderDispatchResult(
                path=res.path,
                kind="image",
                provenance=res.provenance,
                actual_usd=float(settings.replicate_image_price_usd),
            )
        if name == "fal":
            if not settings.fal_api_key:
                raise ProviderError("fal: VS_FAL_API_KEY is not configured", retryable=False)
            from video_studio.providers.fal import FalImageProvider

            with FalImageProvider(
                settings.fal_api_key,
                model=ref.model or settings.fal_image_model,
                budget=budget,
            ) as prov:
                res = prov.fetch(prompt, seed % 100, work_dir, width, height)
            return ProviderDispatchResult(path=res.path, kind="image", provenance=res.provenance)
        if name == "dalle":
            if not settings.openai_api_key:
                raise ProviderError("dalle: VS_OPENAI_API_KEY is not configured", retryable=False)
            from video_studio.providers.openai_images import OpenAIImageProvider

            model = ref.model or settings.openai_image_model
            raw_quality = (ref.params or {}).get("quality")
            quality = str(raw_quality) if raw_quality else settings.openai_image_quality
            prov = OpenAIImageProvider(settings.openai_api_key, model=model, quality=quality)
            res = prov.fetch(prompt, seed % 100, work_dir, width, height)
            return ProviderDispatchResult(
                path=res.path,
                kind="image",
                provenance=res.provenance,
                actual_usd=None,
                provider_request_id=None,
                provider_meta={"model": prov.model, "quality": prov.quality, "cost_basis": "estimated"},
            )
        if name == "pixabay":
            if not settings.pixabay_api_key:
                raise ProviderError("pixabay: VS_PIXABAY_API_KEY is not configured", retryable=False)
            from video_studio.providers.pixabay import PixabayImageProvider

            with PixabayImageProvider(settings.pixabay_api_key) as prov:
                res = prov.fetch(prompt, seed % 100, work_dir, width, height)
            stem = res.path.stem
            source_id = stem.removeprefix("pixabay_img_") if stem.startswith("pixabay_img_") else stem
            return ProviderDispatchResult(
                path=res.path,
                kind="image",
                provenance=res.provenance,
                actual_usd=0.0,
                provider_request_id=f"pixabay:{source_id}",
                provider_meta={"source_id": source_id},
            )

    if provider_kind == "video":
        if name == "procedural":
            return _generate_procedural_video(
                prompt, work_dir, width=width, height=height, duration_ms=duration_ms, seed=seed
            )
        if name == "pexels":
            if not settings.pexels_api_key:
                raise ProviderError("pexels: VS_PEXELS_API_KEY is not configured", retryable=False)
            from video_studio.providers.pexels import PexelsMediaProvider

            with PexelsMediaProvider(settings.pexels_api_key) as prov:
                res = prov.fetch(prompt, seed % 100, work_dir, width, height)
            return ProviderDispatchResult(path=res.path, kind="video", provenance=res.provenance, actual_usd=0.0)
        if name == "pixabay":
            if not settings.pixabay_api_key:
                raise ProviderError("pixabay: VS_PIXABAY_API_KEY is not configured", retryable=False)
            from video_studio.providers.pixabay import PixabayMediaProvider

            with PixabayMediaProvider(settings.pixabay_api_key) as prov:
                res = prov.fetch(prompt, seed % 100, work_dir, width, height)
            return ProviderDispatchResult(path=res.path, kind="video", provenance=res.provenance, actual_usd=0.0)
        if name == "replicate":
            if not settings.replicate_api_token:
                raise ProviderError("replicate: VS_REPLICATE_API_TOKEN is not configured", retryable=False)
            from video_studio.providers.replicate import ReplicateVideoProvider

            with ReplicateVideoProvider(
                settings.replicate_api_token,
                model=ref.model or settings.replicate_video_model,
                price_usd=settings.replicate_video_price_usd,
                budget=budget,
            ) as prov:
                res = prov.fetch(prompt, seed % 100, work_dir, width, height)
            return ProviderDispatchResult(
                path=res.path,
                kind="video",
                provenance=res.provenance,
                actual_usd=float(settings.replicate_video_price_usd),
            )
        if name == "fal":
            if not settings.fal_api_key:
                raise ProviderError("fal: VS_FAL_API_KEY is not configured", retryable=False)
            from video_studio.providers.fal import FalVideoProvider

            with FalVideoProvider(
                settings.fal_api_key,
                model=ref.model or settings.fal_video_model,
                budget=budget,
            ) as prov:
                res = prov.fetch(prompt, seed % 100, work_dir, width, height)
            return ProviderDispatchResult(path=res.path, kind="video", provenance=res.provenance)

    if provider_kind == "tts":
        wav_out = work_dir / "tts.wav"
        speed = ref.speed or 1.0
        if name == "espeak":
            voice = ref.voice or "en-us"
            tts = EspeakTTS(voice=voice, words_per_minute=max(80, min(350, round(165 * speed))))
            out_wav = tts.synthesize(prompt, wav_out)
            return ProviderDispatchResult(
                path=out_wav,
                kind="audio",
                provenance=Provenance(source="espeak", license="generated", engine="espeak", voice=voice, speed=speed),
                actual_usd=0.0,
            )
        if name == "kokoro":
            import shlex

            from video_studio.providers.kokoro_proc import KokoroProcessTTS

            voice = ref.voice or settings.kokoro_voice
            tts = KokoroProcessTTS(
                command=shlex.split(settings.kokoro_command),
                model=settings.kokoro_model,
                voices=settings.kokoro_voices,
                voice=voice,
                speed=speed,
            )
            out_wav = tts.synthesize(prompt, wav_out)
            return ProviderDispatchResult(
                path=out_wav,
                kind="audio",
                provenance=Provenance(source="kokoro", license="generated", engine="kokoro", voice=voice, speed=speed),
                actual_usd=0.0,
            )
        if name == "deepgram":
            if not settings.deepgram_api_key:
                raise ProviderError("deepgram: VS_DEEPGRAM_API_KEY is not configured", retryable=False)
            from video_studio.providers.deepgram_tts import DeepgramTTS

            model = ref.model or ref.voice or settings.deepgram_tts_model
            tts = DeepgramTTS(settings.deepgram_api_key, model=model, speed=speed)
            out_wav = tts.synthesize(prompt, wav_out)
            return ProviderDispatchResult(
                path=out_wav,
                kind="audio",
                provenance=Provenance(
                    source="deepgram", license="generated", engine="deepgram", voice=model, speed=speed
                ),
            )
        if name == "fish_audio":
            if not settings.fish_api_key:
                raise ProviderError("fish_audio: VS_FISH_API_KEY is not configured", retryable=False)
            from video_studio.providers.fish_audio_tts import FishAudioTTS

            model = ref.model or settings.fish_audio_tts_model
            voice = ref.voice or (settings.fish_audio_voice or None)
            tts = FishAudioTTS(settings.fish_api_key, voice=voice, model=model, speed=speed)
            out_wav = tts.synthesize(prompt, wav_out)
            return ProviderDispatchResult(
                path=out_wav,
                kind="audio",
                provenance=Provenance(
                    source="fish_audio", license="generated", engine="fish_audio", voice=voice or model, speed=speed
                ),
                actual_usd=0.0 if model.endswith("-free") else None,
                provider_request_id=tts.last_request_id,
                provider_meta={"model": model, "voice": voice or model},
            )
        if name == "openai":
            if not settings.openai_api_key:
                raise ProviderError("openai: VS_OPENAI_API_KEY is not configured", retryable=False)
            from video_studio.providers.openai_tts import OpenAITTS

            model = ref.model or settings.openai_tts_model
            voice = ref.voice or settings.openai_tts_voice
            tts = OpenAITTS(settings.openai_api_key, voice=voice, model=model, speed=speed)
            out_wav = tts.synthesize(prompt, wav_out)
            return ProviderDispatchResult(
                path=out_wav,
                kind="audio",
                provenance=Provenance(
                    source="openai",
                    license=f"Commercial API (OpenAI {model})",
                    engine="openai",
                    voice=voice,
                    speed=speed,
                ),
                actual_usd=None,
                provider_request_id=tts.last_request_id,
                provider_meta={"model": model, "voice": voice, "cost_basis": "estimated"},
            )
        if name == "elevenlabs":
            if not settings.elevenlabs_api_key:
                raise ProviderError("elevenlabs: VS_ELEVENLABS_API_KEY is not configured", retryable=False)
            from video_studio.providers.elevenlabs_tts import ElevenLabsTTS
            from video_studio.voices import check_elevenlabs_voice_allowed

            if ref.voice is not None:
                problem = check_elevenlabs_voice_allowed(settings, ref.voice)
                if problem is not None:
                    raise ProviderError(f"elevenlabs: {problem}", retryable=False)
            model = ref.model or settings.elevenlabs_tts_model
            voice = ref.voice or settings.elevenlabs_voice_id
            if not voice:
                raise ProviderError("elevenlabs: VS_ELEVENLABS_VOICE_ID is required", retryable=False)
            tts = ElevenLabsTTS(settings.elevenlabs_api_key, voice_id=voice, model=model, speed=speed)
            out_wav = tts.synthesize(prompt, wav_out)
            return ProviderDispatchResult(
                path=out_wav,
                kind="audio",
                provenance=Provenance(
                    source="elevenlabs",
                    license=f"Commercial API (ElevenLabs {model})",
                    engine="elevenlabs",
                    voice=tts.voice,
                    speed=speed,
                ),
                actual_usd=None,
                provider_request_id=tts.last_request_id,
                provider_meta={"model": model, "voice_id": tts.voice, "cost_basis": "estimated"},
            )
        if name == "fal":
            if not settings.fal_api_key:
                raise ProviderError("fal: VS_FAL_API_KEY is not configured", retryable=False)
            from video_studio.providers.hosted_tts import FalTTS, resolve_hosted_tts_target

            chosen_model, chosen_voice = resolve_hosted_tts_target(
                "fal",
                model=ref.model,
                voice=ref.voice,
                default_model=settings.fal_tts_model,
            )
            tts = FalTTS(settings.fal_api_key, model=chosen_model, voice=chosen_voice, speed=speed)
            out_wav = tts.synthesize(prompt, wav_out)
            return ProviderDispatchResult(
                path=out_wav,
                kind="audio",
                provenance=Provenance(
                    source="fal",
                    license=f"Commercial API (fal.ai; {tts.spec.license})",
                    engine="fal",
                    voice=chosen_voice or tts.spec.key,
                    speed=speed,
                ),
                actual_usd=None,
                provider_request_id=tts.last_request_id,
                provider_meta={"model": tts.spec.key, "model_id": tts.spec.model_id, "cost_basis": "estimated"},
            )
        if name == "replicate":
            if not settings.replicate_api_token:
                raise ProviderError("replicate: VS_REPLICATE_API_TOKEN is not configured", retryable=False)
            from video_studio.providers.hosted_tts import ReplicateTTS, resolve_hosted_tts_target

            chosen_model, chosen_voice = resolve_hosted_tts_target(
                "replicate",
                model=ref.model,
                voice=ref.voice,
                default_model=settings.replicate_tts_model,
            )
            tts = ReplicateTTS(settings.replicate_api_token, model=chosen_model, voice=chosen_voice, speed=speed)
            out_wav = tts.synthesize(prompt, wav_out)
            return ProviderDispatchResult(
                path=out_wav,
                kind="audio",
                provenance=Provenance(
                    source="replicate",
                    license=f"Commercial API (Replicate; {tts.spec.license})",
                    engine="replicate",
                    voice=chosen_voice or tts.spec.key,
                    speed=speed,
                ),
                actual_usd=None,
                provider_request_id=tts.last_request_id,
                provider_meta={"model": tts.spec.key, "model_id": tts.spec.model_id, "cost_basis": "estimated"},
            )

    if provider_kind == "music":
        if name == "procedural":
            return _generate_procedural_music(work_dir, duration_ms=duration_ms, seed=seed)
        if name in ("effects_pack", "local"):
            lib = load_library(settings.effects_dir)
            asset_id = ref.model or ref.prompt
            if lib is None or not asset_id:
                raise ProviderError(
                    f"music provider {name!r} requires a configured effects pack and asset id", retryable=False
                )
            asset = lib.usable(asset_id, "music")
            if asset is None:
                raise ProviderError(f"music asset {asset_id!r} not found in effects pack", retryable=False)
            return ProviderDispatchResult(
                path=lib.root / asset.path,
                kind="audio",
                provenance=Provenance(source="effects_pack", license=asset.license),
                actual_usd=0.0,
            )

    raise ProviderError(f"no builtin provider adapter for {provider_kind}:{name}", retryable=False)


def materialize_provider_clip(
    ref: ProviderRef,
    *,
    clip_kind: Literal["image", "video", "audio"],
    dest_dir: Path,
    dest_stem: str,
    width: int,
    height: int,
    duration_ms: int,
    seed: int = 0,
    tenant_id: uuid.UUID | None = None,
    job_id: uuid.UUID | None = None,
    settings: Settings | None = None,
    budget: CostBudget | None = None,
    cache_dir: Path | None = None,
    provider_overrides: Mapping[Any, ProviderHandler] | None = None,
) -> MaterializedAsset:
    """Materialize one ``ProviderRef`` clip through ``CostBudget`` with tenant-scoped content-hash caching."""
    cfg = settings if settings is not None else get_settings()
    override: ProviderHandler | None = None
    pkind = resolve_provider_kind(clip_kind, ref)
    if provider_overrides is not None:
        override = provider_overrides.get((pkind, ref.name)) or provider_overrides.get(ref.name)

    problem = validate_provider_ref(clip_kind, ref, allow_custom_providers=override is not None)
    if problem is not None:
        raise RenderError(problem)

    if pkind == "tts" and ref.name == "elevenlabs" and ref.voice is not None and override is None:
        from video_studio.voices import check_elevenlabs_voice_allowed

        el_problem = check_elevenlabs_voice_allowed(cfg, ref.voice)
        if el_problem is not None:
            raise RenderError(el_problem)

    content_hash = compute_content_hash(
        ref,
        tenant_id=tenant_id,
        clip_kind=clip_kind,
        provider_kind=pkind,
        width=width,
        height=height,
        duration_ms=duration_ms,
        seed=seed,
        settings=cfg,
    )

    base_cache = cache_dir if cache_dir is not None else (cfg.data_dir / "provider-cache")
    cache_bucket = _cache_dir_for_tenant(base_cache, tenant_id)

    # 1. Check tenant-scoped content-hash cache first (zero provider call, zero budget reservation).
    hit = _read_cache_hit(cache_bucket, content_hash, dest_dir, dest_stem)
    if hit is not None:
        return hit

    # 2. Enforce persistent/in-memory CostBudget reservation BEFORE any provider call leaves the process.
    est_usd = estimate_provider_cost_usd(pkind, ref, cfg, width=width, height=height)
    if est_usd is None:
        if override is None:
            raise RenderError(
                f"cannot estimate cost for {pkind}:{ref.name} (model={ref.model!r}); refusing unpriced provider call"
            )
        reserve_usd = 0.0
    else:
        reserve_usd = est_usd
    eff_model, _eff_voice, _eff_speed, _eff_params, _eff_seed = _resolve_effective_ref_settings(
        ref,
        provider_kind=pkind,
        settings=cfg,
        seed=seed,
    )
    active_budget = budget
    if active_budget is None:
        default_cap = max(float(cfg.replicate_max_usd_per_job), float(cfg.openrouter_image_max_usd_per_job), 1.0)
        active_budget = CostBudget.for_job(
            cfg,
            default_cap,
            tenant_id=tenant_id,
            job_id=job_id,
            provider=ref.name,
            model=eff_model or ref.model or "default",
        )

    idem_key = active_budget.make_key("materialize", pkind, ref.name, content_hash[:24])
    try:
        reservation = active_budget.reserve(
            reserve_usd,
            what=f"render_spec:{pkind}:{ref.name}",
            idempotency_key=idem_key,
            provider=ref.name,
            model=eff_model or ref.model or "default",
            input_hash=content_hash,
        )
    except BudgetCapExceeded as exc:
        raise RenderError(f"provider budget cap exceeded for {ref.name}: {exc}") from exc
    except ProviderError as exc:
        raise RenderError(f"provider budget reservation failed for {ref.name}: {exc}") from exc

    # 3. Dispatch provider adapter inside an isolated scratch dir.
    with tempfile.TemporaryDirectory(prefix=f"vs-mat-{ref.name}-") as tmp:
        scratch = Path(tmp)
        try:
            if override is not None:
                result = override(
                    provider_kind=pkind,
                    ref=ref,
                    work_dir=scratch,
                    width=width,
                    height=height,
                    duration_ms=duration_ms,
                    seed=seed,
                    settings=cfg,
                    budget=active_budget,
                    reservation=reservation,
                )
            else:
                result = _dispatch_builtin_provider(
                    pkind,
                    ref,
                    work_dir=scratch,
                    width=width,
                    height=height,
                    duration_ms=duration_ms,
                    seed=seed,
                    settings=cfg,
                    budget=active_budget,
                    reservation=reservation,
                )
        except BudgetCapExceeded as exc:
            raise RenderError(f"provider budget cap exceeded for {ref.name}: {exc}") from exc
        except ProviderError as exc:
            # Definitive pre-billing rejection releases the reservation; ambiguous/retryable failure stays fail-closed.
            if not exc.retryable and not reservation.provider_request_id:
                active_budget.release(reservation, note=str(exc)[:100])
            else:
                active_budget.mark_uncertain(reservation, note=str(exc)[:100])
            raise RenderError(f"inline provider {ref.name!r} failed: {exc}") from exc
        except Exception as exc:
            active_budget.mark_uncertain(reservation, note=str(exc)[:100])
            raise RenderError(f"inline provider {ref.name!r} failed unexpectedly: {exc}") from exc

        if not result.path.is_file():
            active_budget.mark_uncertain(reservation, note="provider returned missing output file")
            raise RenderError(f"inline provider {ref.name!r} produced no output file")

        if result.provider_request_id:
            reservation = active_budget.record_request(
                reservation,
                result.provider_request_id,
                provider_meta=result.provider_meta,
            )

        suffix = result.path.suffix or (
            ".png" if result.kind == "image" else ".mp4" if result.kind == "video" else ".wav"
        )
        dest_dir.mkdir(parents=True, exist_ok=True)
        staged = dest_dir / f"{dest_stem}{suffix}"
        shutil.copyfile(result.path, staged)
        digest = _sha256_file(staged)

        meta = {**(result.provider_meta or {}), "content_hash": content_hash, "sha256": digest}
        if result.actual_usd is not None:
            confirmed_usd = float(result.actual_usd)
            cost_basis: Literal["confirmed", "estimated", "free", "cached"] = (
                "free" if (confirmed_usd == 0.0 and reserve_usd == 0.0) else "confirmed"
            )
            final_res = active_budget.settle(
                reservation,
                confirmed_usd,
                provider_request_id=result.provider_request_id,
                provider_meta={**meta, "cost_basis": cost_basis},
            )
            reported_cost_usd = confirmed_usd
            actual_cost_usd: float | None = confirmed_usd
        elif reserve_usd == 0.0:
            final_res = active_budget.settle(
                reservation,
                0.0,
                provider_request_id=result.provider_request_id,
                provider_meta={**meta, "cost_basis": "free"},
            )
            cost_basis = "free"
            reported_cost_usd = 0.0
            actual_cost_usd = 0.0
        else:
            # Paid call with no provider billing receipt: keep the reservation fail-closed as an
            # estimated commitment (`state="uncertain"`, `actual_micros=None`) rather than recording
            # an estimate as confirmed settled spend.
            final_res = active_budget.mark_uncertain(
                reservation,
                note="estimated commitment; no provider billing receipt",
                provider_request_id=result.provider_request_id,
                provider_meta={**meta, "cost_basis": "estimated", "estimated_usd": reserve_usd},
            )
            cost_basis = "estimated"
            reported_cost_usd = reserve_usd
            actual_cost_usd = None

        res_id = str(final_res.entry_id) if final_res.entry_id is not None else final_res.idempotency_key
        enriched_prov = result.provenance.model_copy(
            update={
                "provider": ref.name,
                "model": eff_model or ref.model or result.provenance.model,
                "content_hash": content_hash,
                "cached": False,
                "reservation_id": res_id,
            }
        )

        # 4. Persist atomically into tenant-scoped content-hash cache.
        _write_cache_entry(
            cache_bucket,
            content_hash,
            staged,
            kind=result.kind,
            sha256=digest,
            provenance=enriched_prov,
            reservation_id=res_id,
        )

        return MaterializedAsset(
            path=staged,
            kind=result.kind,
            sha256=digest,
            provenance=enriched_prov,
            content_hash=content_hash,
            cached=False,
            cost_usd=reported_cost_usd,
            reservation_id=res_id,
            cost_basis=cost_basis,
            actual_cost_usd=actual_cost_usd,
            estimated_cost_usd=reserve_usd,
            provider_request_id=result.provider_request_id,
        )
