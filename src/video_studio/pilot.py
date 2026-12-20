"""Channel pilot packages (VS-12-004): one original short, made from a channel profile and a written brief, kept
with everything needed to review and publish it.

`build_package` runs the existing pipeline with the brief's own script (CustomScriptProvider), the channel's
template, voice, caption style and duration, and the deterministic metadata fallback (no LLM call). It then
checks the result with `verify_package` and writes `package.json`: the channel config used, the brief, every
artifact with its sha256, provenance, costs, the checks and anything degraded.

A package is never "publish-ready" on its own: `review.required` is always true, and every degraded part (such as
procedural visuals instead of footage, or espeak instead of Kokoro) is listed as a reason. The publication record
is created afterwards by `register_package` (CLI `pilot-register`), which leaves it awaiting review.
"""

import hashlib
import json
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, HttpUrl

from video_studio.captions import srt_timestamp
from video_studio.channels import ChannelConfig
from video_studio.config import Settings
from video_studio.metadata import publish_description, publish_tags

PACKAGE_VERSION = 1
# YouTube accepts Shorts up to 3 minutes.
SHORTS_MAX_S = 180
# Quieter than this mean level is silence or a broken mix, not narration.
MIN_MEAN_VOLUME_DB = -40.0
# A sampled frame whose luminance barely varies is a blank or frozen frame.
MIN_FRAME_STDDEV = 4.0
# Share of the script's words that must appear in the captions.
MIN_CAPTION_WORD_COVERAGE = 0.9
FRAME_POINTS = (0.1, 0.5, 0.9)
AUDIO_SAMPLE_S = 5.0


class PilotError(ValueError):
    """The brief does not fit the channel, or the package could not be built."""


class BriefSource(BaseModel):
    """Where a claim in the script comes from. Only sources the author actually read; never invented."""

    model_config = ConfigDict(extra="forbid")
    url: HttpUrl
    publisher: str = Field(min_length=1, max_length=200)
    claim: str = Field(min_length=1, max_length=500)
    retrieved_at: datetime | None = None


class PilotBrief(BaseModel):
    """One episode: the series it belongs to, its title and its script (docs/CUSTOM_SCRIPTS.md markup: blank lines
    split scenes, `[note]` steers a scene's visual)."""

    model_config = ConfigDict(extra="forbid")
    series: str
    title: str = Field(min_length=1, max_length=100)
    script: str = Field(min_length=20, max_length=6000)
    sources: list[BriefSource] = Field(default_factory=list, max_length=20)
    # Why the script needs no sources, when it has none (for example "a worked example on synthetic data").
    no_sources_reason: str = Field(default="", max_length=500)
    call_to_action: int | None = Field(default=0, ge=0, description="index into the channel's calls_to_action")


def load_json_model(model: type[BaseModel], path: Path) -> BaseModel:
    try:
        return model.model_validate_json(path.read_text())
    except OSError as exc:
        raise PilotError(f"{path}: {exc}") from exc
    except ValueError as exc:
        raise PilotError(f"{path}: {exc}") from exc


def episode_script(channel: ChannelConfig, brief: PilotBrief) -> str:
    """The script as narrated: the brief's script, then the chosen call to action as its own closing scene."""
    keys = {s.key for s in channel.series}
    if brief.series not in keys:
        raise PilotError(f"series {brief.series!r} is not one of the channel's series: {', '.join(sorted(keys))}")
    if not brief.sources and not brief.no_sources_reason.strip():
        raise PilotError("the brief has no sources; list them, or say why none are needed in no_sources_reason")
    text = brief.script.strip()
    if brief.call_to_action is not None and channel.calls_to_action:
        if brief.call_to_action >= len(channel.calls_to_action):
            raise PilotError(f"call_to_action {brief.call_to_action} is out of range")
        cta = channel.calls_to_action[brief.call_to_action].strip()
        if cta not in text:
            text = f"{text}\n\n{cta}"
    return text


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise PilotError("ffmpeg is not installed")
    return exe


def _probe(path: Path) -> dict:
    exe = shutil.which("ffprobe")
    if not exe:
        raise PilotError("ffprobe is not installed")
    proc = subprocess.run(
        [exe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise PilotError(f"ffprobe failed: {proc.stderr.decode(errors='replace')[-300:]}")
    return json.loads(proc.stdout)


_SRT_TIME = re.compile(r"(\d\d):(\d\d):(\d\d),(\d\d\d) --> (\d\d):(\d\d):(\d\d),(\d\d\d)")


def parse_srt(text: str) -> list[tuple[int, int, str]]:
    """(start_ms, end_ms, text) for each cue."""
    cues = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.strip().splitlines()
        for i, line in enumerate(lines):
            if m := _SRT_TIME.fullmatch(line.strip()):
                g = [int(x) for x in m.groups()]
                start = ((g[0] * 60 + g[1]) * 60 + g[2]) * 1000 + g[3]
                end = ((g[4] * 60 + g[5]) * 60 + g[6]) * 1000 + g[7]
                cues.append((start, end, " ".join(lines[i + 1 :])))
                break
    return cues


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def _check(checks: list[dict], name: str, ok: bool, detail: str) -> None:
    checks.append({"name": name, "ok": bool(ok), "detail": detail})


def _volume(ffmpeg: str, path: Path) -> tuple[float | None, float | None]:
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostats",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        timeout=300,
    )
    err = proc.stderr.decode(errors="replace")
    mean = re.search(r"mean_volume: (-?[\d.]+|-inf) dB", err)
    peak = re.search(r"max_volume: (-?[\d.]+|-inf) dB", err)

    def num(m: re.Match | None) -> float | None:
        if m is None:
            return None
        return float("-inf") if m.group(1) == "-inf" else float(m.group(1))

    return num(mean), num(peak)


def _frame_stddev(path: Path) -> float:
    from PIL import Image, ImageStat

    with Image.open(path) as im:
        return float(ImageStat.Stat(im.convert("L")).stddev[0])


def verify_package(
    job_dir: Path,
    *,
    width: int,
    height: int,
    min_duration_s: float,
    max_duration_s: float,
    script_text: str,
    expected_sha256: str | None = None,
) -> dict:
    """Independent checks of a finished job directory. Writes sampled frames and an audio sample under
    verification/ for a person to inspect. Returns {"ok", "checks", "samples"}; never raises for a failed check."""
    out = job_dir / "output.mp4"
    checks: list[dict] = []
    samples: dict = {"frames": [], "audio": None}
    vdir = job_dir / "verification"
    vdir.mkdir(exist_ok=True)
    if not out.is_file():
        _check(checks, "artifact", False, "output.mp4 is missing")
        return {"ok": False, "checks": checks, "samples": samples}
    ffmpeg = _ffmpeg()
    sha = _sha256(out)
    _check(
        checks,
        "checksum",
        expected_sha256 is None or sha == expected_sha256,
        f"sha256 {sha}" + ("" if expected_sha256 in (None, sha) else f" != recorded {expected_sha256}"),
    )
    decode = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostats", "-v", "error", "-i", str(out), "-f", "null", "-"],
        capture_output=True,
        timeout=600,
    )
    errors = decode.stderr.decode(errors="replace").strip()
    _check(checks, "decode", decode.returncode == 0 and not errors, errors[-300:] or "full decode, no errors")

    info = _probe(out)
    video = [s for s in info["streams"] if s.get("codec_type") == "video"]
    audio = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    duration_s = float(info.get("format", {}).get("duration") or 0)
    if video:
        v = video[0]
        _check(
            checks,
            "resolution",
            (v.get("width"), v.get("height")) == (width, height),
            f"{v.get('width')}x{v.get('height')} (want {width}x{height})",
        )
    else:
        _check(checks, "resolution", False, "no video stream")
    _check(
        checks,
        "duration",
        min_duration_s <= duration_s <= max_duration_s,
        f"{duration_s:.2f} s (want {min_duration_s:g}-{max_duration_s:g} s)",
    )
    if audio:
        mean, peak = _volume(ffmpeg, out)
        _check(
            checks,
            "audio",
            mean is not None and mean >= MIN_MEAN_VOLUME_DB,
            f"mean {mean} dB, peak {peak} dB (want mean >= {MIN_MEAN_VOLUME_DB:g} dB)",
        )
        at = max(0.0, min(duration_s * 0.25, duration_s - AUDIO_SAMPLE_S))
        sample = vdir / "audio_sample.wav"
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-ss",
                f"{at:.2f}",
                "-t",
                f"{AUDIO_SAMPLE_S:g}",
                "-i",
                str(out),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "24000",
                str(sample),
            ],
            capture_output=True,
            timeout=120,
        )
        if sample.is_file():
            samples["audio"] = {"file": str(sample.relative_to(job_dir)), "at_s": round(at, 2)}
    else:
        _check(checks, "audio", False, "no audio stream")

    srt_path = job_dir / "captions.srt"
    cues = parse_srt(srt_path.read_text()) if srt_path.is_file() else []
    if not cues:
        _check(checks, "captions", False, "captions.srt is missing or has no cues")
    else:
        end_ms = round(duration_s * 1000)
        bad = [
            f"cue {i + 1} {srt_timestamp(s)}-{srt_timestamp(e)}"
            for i, (s, e, _t) in enumerate(cues)
            if s < 0 or e <= s or e > end_ms + 100 or (i and s < cues[i - 1][0])
        ]
        _check(
            checks,
            "caption_timing",
            not bad,
            f"{len(cues)} cues inside 0-{end_ms} ms, in order" if not bad else "; ".join(bad[:5]),
        )
        said, shown = _words(script_text_spoken(script_text)), set(_words(" ".join(t for _s, _e, t in cues)))
        coverage = sum(w in shown for w in said) / len(said) if said else 0.0
        _check(
            checks,
            "caption_text",
            coverage >= MIN_CAPTION_WORD_COVERAGE,
            f"{coverage:.0%} of script words appear in captions (want >= {MIN_CAPTION_WORD_COVERAGE:.0%})",
        )

    blank = []
    for n, point in enumerate(FRAME_POINTS):
        frame = vdir / f"frame_{n}.png"
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-ss",
                f"{duration_s * point:.2f}",
                "-i",
                str(out),
                "-frames:v",
                "1",
                str(frame),
            ],
            capture_output=True,
            timeout=120,
        )
        if not frame.is_file():
            blank.append(f"{point:.0%}: not extracted")
            continue
        sd = _frame_stddev(frame)
        samples["frames"].append(
            {"file": str(frame.relative_to(job_dir)), "at_s": round(duration_s * point, 2), "luma_stddev": round(sd, 2)}
        )
        if sd < MIN_FRAME_STDDEV:
            blank.append(f"{point:.0%}: luma stddev {sd:.1f}")
    _check(checks, "frames", not blank, "; ".join(blank) or f"{len(FRAME_POINTS)} sampled frames have content")
    return {
        "ok": all(c["ok"] for c in checks),
        "checks": checks,
        "samples": samples,
        "sha256": sha,
        "duration_s": round(duration_s, 3),
    }


def script_text_spoken(text: str) -> str:
    from video_studio.script_text import spoken_text

    return spoken_text(text)


def degraded_parts(job_dir: Path) -> list[str]:
    """What in this job is a fallback rather than the intended production quality."""
    reasons = []
    media = json.loads((job_dir / "media.json").read_text()) if (job_dir / "media.json").is_file() else []
    procedural = sum(1 for m in media if m.get("provenance", {}).get("source") == "procedural")
    if procedural:
        reasons.append(f"{procedural}/{len(media)} scene visuals are procedural backgrounds, not footage or demos")
    narr = json.loads((job_dir / "narration.json").read_text()) if (job_dir / "narration.json").is_file() else {}
    if narr.get("engine") == "espeak":
        reasons.append("narration is espeak (robotic), not Kokoro")
    meta = json.loads((job_dir / "metadata.json").read_text()) if (job_dir / "metadata.json").is_file() else {}
    if meta.get("source") == "fallback":
        reasons.append("title/description are the deterministic fallback that quotes the script")
    return reasons


def _artifacts(job_dir: Path) -> dict:
    names = [
        "script.json",
        "media.json",
        "narration.json",
        "timeline.json",
        "captions.srt",
        "metadata.json",
        "cover.jpg",
        "output.mp4",
        "verify.json",
    ]
    return {
        n: {"sha256": _sha256(job_dir / n), "bytes": (job_dir / n).stat().st_size}
        for n in names
        if (job_dir / n).is_file()
    }


def build_package(
    channel: ChannelConfig,
    brief: PilotBrief,
    job_dir: Path,
    settings: Settings,
    *,
    channel_slug: str,
    on_stage=lambda _s: None,
) -> dict:
    """Render (or resume) the episode in job_dir and write package.json. Returns the package manifest."""
    from video_studio.metadata import write_bundle
    from video_studio.pipeline import CaptionChoice, build_providers, run_pipeline
    from video_studio.script_text import CustomScriptProvider
    from video_studio.templates import DEFAULT_TEMPLATE, get_template

    if channel.format != "short":
        raise PilotError("only short-form pilots are supported (channel format is 'long')")
    text = episode_script(channel, brief)
    # No paid calls in a pilot: the user's own script, no research, deterministic metadata.
    settings = settings.model_copy(update={"metadata_llm": "off", "research": "off", "pipeline": "legacy"})
    template = get_template(channel.template or DEFAULT_TEMPLATE)
    providers = build_providers(settings, template, channel.voice, channel.speed)
    providers = type(providers)(
        script=CustomScriptProvider(text), media=providers.media, tts=providers.tts, research=None, director=None
    )
    max_s = min(channel.duration_s, SHORTS_MAX_S)
    started = datetime.now(UTC)
    job_dir.mkdir(parents=True, exist_ok=True)
    summary = run_pipeline(
        brief.title,
        job_dir,
        providers,
        settings,
        on_stage=on_stage,
        template=template,
        max_duration_ms=max_s * 1000,
        seed=f"{channel_slug}:{brief.title}",
        **({"captions": CaptionChoice(style=channel.caption_style)} if channel.caption_style else {}),
    )
    on_stage("metadata")
    write_bundle(job_dir, settings)
    meta_path = job_dir / "metadata.json"
    meta = json.loads(meta_path.read_text())
    notice = channel.disclosures.description_notice.strip()
    if notice and notice not in meta["description"]:
        from video_studio.metadata import DESCRIPTION_MAX, _trim_body

        trimmed = _trim_body(meta["description"], DESCRIPTION_MAX - len(notice) - 2)
        meta["description"] = f"{trimmed}\n\n{notice}".strip()
    meta["contains_synthetic_media"] = channel.disclosures.synthetic_media
    meta["made_for_kids"] = channel.disclosures.made_for_kids
    meta_path.write_text(json.dumps(meta, indent=2) + "\n")

    on_stage("verify")
    script = json.loads((job_dir / "script.json").read_text())
    truncated = "truncated_to_ms" in script
    verification = verify_package(
        job_dir,
        width=summary["width"],
        height=summary["height"],
        min_duration_s=10,
        max_duration_s=max_s,
        script_text="\n\n".join(script["sentences"]),
        expected_sha256=summary["sha256"],
    )
    (job_dir / "verification.json").write_text(json.dumps(verification, indent=2) + "\n")
    degraded = degraded_parts(job_dir)
    if truncated:
        degraded.append(f"script was cut to fit {max_s} s; later sentences are not in the video")
    media = json.loads((job_dir / "media.json").read_text())
    narr = json.loads((job_dir / "narration.json").read_text())
    manifest = {
        "package_version": PACKAGE_VERSION,
        "built_at": started.isoformat(),
        "channel": {"slug": channel_slug, "config": channel.model_dump(mode="json")},
        "brief": brief.model_dump(mode="json"),
        "narrated_script": text,
        "artifacts": _artifacts(job_dir),
        "provenance": {
            "script": {
                "provider": script.get("provider"),
                "author": "brief",
                "sources": brief.model_dump(mode="json")["sources"],
                "no_sources_reason": brief.no_sources_reason,
            },
            "media": [{"path": m["path"], "kind": m["kind"], **m.get("provenance", {})} for m in media],
            "narration": {k: narr[k] for k in ("engine", "voice", "speed", "provider") if k in narr},
            "metadata": meta.get("source"),
        },
        # Every provider in a pilot runs locally; there is no paid call to record.
        "costs": {"estimated_usd": 0.0, "actual_usd": 0.0, "paid_calls": []},
        "verification": {"ok": verification["ok"], "file": "verification.json"},
        "degraded": degraded,
        "review": {
            "required": True,
            "reasons": (
                ["pilot packages are always reviewed by a person before publication"]
                + degraded
                + ([] if verification["ok"] else ["verification failed"])
            ),
        },
        "publish_ready": False,
    }
    (job_dir / "package.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


# Render intermediates stay behind; everything a reviewer or the uploader needs is copied.
_SKIP_ON_REGISTER = shutil.ignore_patterns("work")


def register_package(
    db,
    settings: Settings,
    tenant_id,
    channel_slug: str,
    package_dir: Path,
    *,
    publish_at: datetime | None = None,
):
    """Turn a verified pilot package into a succeeded job and a publication awaiting review. Returns (job, pub).

    Refuses a package whose checks failed, whose files no longer match package.json, or whose channel config is
    not a saved version of the tenant's profile. Re-running returns the same job and publication: the job is keyed
    by the video's checksum and the publication by its live intent (docs/PUBLICATIONS.md). Nothing is approved
    here; a person still approves before any upload.
    """
    from sqlalchemy import select

    from video_studio import channels, publications
    from video_studio.db import ChannelProfile, ChannelProfileVersion, Job, JobStatus, Publication, utcnow
    from video_studio.db import PublicationState as S
    from video_studio.storage import job_dir

    package_dir = Path(package_dir)
    try:
        manifest = json.loads((package_dir / "package.json").read_text())
    except (OSError, ValueError) as exc:
        raise PilotError(f"no readable package.json in {package_dir}") from exc
    if not manifest.get("verification", {}).get("ok"):
        raise PilotError("the package failed verification; fix and rebuild it before registering")
    artifacts = manifest.get("artifacts", {})
    if "output.mp4" not in artifacts:
        raise PilotError("package.json lists no output.mp4")
    for name, expected in artifacts.items():
        path = package_dir / name
        if not path.is_file() or _sha256(path) != expected["sha256"]:
            raise PilotError(f"{name} changed or is missing since the package was built")

    profile = db.execute(
        select(ChannelProfile).where(ChannelProfile.tenant_id == tenant_id, ChannelProfile.slug == channel_slug)
    ).scalar_one_or_none()
    if profile is None:
        raise PilotError(f"no channel profile '{channel_slug}' for this tenant")
    built_with = ChannelConfig.model_validate(manifest["channel"]["config"]).model_dump(mode="json")
    version = next(
        (
            v
            for v in db.execute(
                select(ChannelProfileVersion)
                .where(ChannelProfileVersion.profile_id == profile.id)
                .order_by(ChannelProfileVersion.version.desc())
            ).scalars()
            if ChannelConfig.model_validate(v.config).model_dump(mode="json") == built_with
        ),
        None,
    )
    if version is None:
        raise PilotError(
            f"the package was built from a config that is not a saved version of '{channel_slug}'; "
            "save that config on the profile or rebuild the package from the profile's config"
        )

    sha = artifacts["output.mp4"]["sha256"]
    key = f"pilot:{sha}"
    job = db.execute(select(Job).where(Job.tenant_id == tenant_id, Job.idempotency_key == key)).scalar_one_or_none()
    if job is not None and job.channel_profile_id != profile.id:
        raise PilotError("this video is already registered for a different channel")
    if job is None:
        timeline = json.loads((package_dir / "timeline.json").read_text())
        verification = json.loads((package_dir / "verification.json").read_text())
        now = utcnow()
        job = Job(
            tenant_id=tenant_id,
            idempotency_key=key,
            topic=manifest["brief"]["title"][:500],
            template=built_with.get("template") or "bold",
            options={
                "channel": channels.job_snapshot(profile, version),
                "pilot": {"series": manifest["brief"].get("series"), "package_version": manifest["package_version"]},
            },
            channel_profile_id=profile.id,
            status=JobStatus.SUCCEEDED,
            progress=1.0,
            detail="done",
            attempts=1,
            result={
                "sha256": sha,
                "size_bytes": artifacts["output.mp4"]["bytes"],
                "duration_ms": round(verification["duration_s"] * 1000),
                "width": timeline["width"],
                "height": timeline["height"],
                "degraded": manifest.get("degraded", []),
                "review_reasons": manifest.get("review", {}).get("reasons", []),
            },
            created_at=now,
            started_at=now,
            finished_at=now,
        )
        db.add(job)
        db.flush()
    target = job_dir(settings.data_dir, tenant_id, job.id)
    shutil.copytree(package_dir, target, ignore=_SKIP_ON_REGISTER, dirs_exist_ok=True)
    if _sha256(target / "output.mp4") != sha:
        raise PilotError("the copied video does not match its checksum")

    existing = db.execute(
        select(Publication).where(Publication.job_id == job.id, Publication.state != S.CANCELED)
    ).scalar_one_or_none()
    if existing is not None:
        return job, existing
    meta = json.loads((target / "metadata.json").read_text())
    config = ChannelConfig.model_validate(version.config)
    tags = publish_tags(meta)[:60]
    metadata = publications.default_metadata(config, str(meta["title"])[:100], publish_description(meta), tags)
    try:
        pub = publications.create(db, profile, target / "output.mp4", metadata, job_id=job.id, publish_at=publish_at)
    except publications.DuplicateIntent as exc:
        # The same video was already put up for this channel some other way (for example through the API).
        return job, db.get(Publication, exc.existing_id)
    publications.submit(pub)
    db.flush()
    return job, pub
