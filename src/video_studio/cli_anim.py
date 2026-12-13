"""`video-studio anim ... --job-dir DIR` (VS-14-004, VS-14-005): stages of the character explainer pipeline
(docs/animation-studio/pipeline). Each command runs locally, with no API server: it reads earlier stage files from
DIR and writes its own file(s) there. DIR is one job's `anim` directory.

    brief     writes brief.json                     from --topic
    research  writes claims.json                    from brief.json
    cast      writes cast.json                      from brief.json, claims.json
    script    writes script.json                    from brief.json, claims.json, cast.json
    shotplan  writes episode.draft.json             from script.json, cast.json
    voice     writes voice/voice.json + WAVs        from script.json, cast.json
    timing    writes timing.json + episode.timed.json from episode.draft.json, voice/voice.json
    bind      writes episode.json                   from episode.timed.json, timing.json, voice, rigs, backgrounds
    validate  writes validation.json                from episode.json, rigs, backgrounds, timing.json
"""

import argparse
import json
import os
import sys
from pathlib import Path

BRIEF, CLAIMS, CAST, SCRIPT, EPISODE = "brief.json", "claims.json", "cast.json", "script.json", "episode.draft.json"
VOICE = "voice/voice.json"
TIMING = "timing.json"
EPISODE_TIMED = "episode.timed.json"
EPISODE_FINAL = "episode.json"
VALIDATION = "validation.json"

_MADE_BY = {
    BRIEF: "brief",
    CLAIMS: "research",
    CAST: "cast",
    SCRIPT: "script",
    EPISODE: "shotplan",
    VOICE: "voice",
    TIMING: "timing",
    EPISODE_TIMED: "timing",
    EPISODE_FINAL: "bind",
}


class Stop(Exception):
    """The command cannot run; the message says why and what to do."""


def build_director():
    """The director's LLM access (model per role, cost cap, usage), built from settings."""
    from video_studio import config
    from video_studio.director.llm import Director
    from video_studio.director.runner import config_from
    from video_studio.research.llm import OpenRouterChat

    settings = config.get_settings()
    if not settings.openrouter_api_key:
        raise Stop("These commands need a model key; set VS_OPENROUTER_API_KEY, then try again.")
    return Director(OpenRouterChat(settings.openrouter_api_key), config_from(settings))


def _read(job_dir: Path, name: str, model):
    from pydantic import ValidationError

    from video_studio.anim.contracts import problems_of

    path = job_dir / name
    if not path.is_file():
        raise Stop(f"{path} is missing; run `video-studio anim {_MADE_BY[name]} --job-dir {job_dir}` first.")
    try:
        return model.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except ValueError as exc:
        detail = "; ".join(problems_of(exc)[:3]) if isinstance(exc, ValidationError) else "it is not JSON"
        raise Stop(
            f"{path} is not a valid file ({detail}); run `video-studio anim {_MADE_BY[name]}` again to replace it."
        ) from exc


def _write(job_dir: Path, name: str, model) -> Path:
    path = job_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(model.to_contract(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def _given(**options) -> dict:
    """The options the caller gave. One left out keeps the stage's default (the pipeline's `params` default)."""
    return {name: value for name, value in options.items() if value is not None}


def _emit_json(payload: dict) -> None:
    from video_studio import cli_output

    cli_output.emit_json(payload)


def _run(args: argparse.Namespace, name: str, work) -> int:
    """Run one LLM plan stage: `work(job_dir, ask)` returns the stage output, written to DIR/`name`."""
    from video_studio import cli_output
    from video_studio.providers.base import ProviderError

    job_dir = Path(args.job_dir).expanduser()
    try:
        director = build_director()
        path = _write(job_dir, name, work(job_dir, director.ask))
    except (Stop, ProviderError) as exc:
        if cli_output.is_json(args):
            return cli_output.emit_error(exc, args=args, code="anim_error")
        print(f"error: {exc}", file=sys.stderr)
        return 1
    cli_output.emit(
        {"path": str(path), "cost_usd": director.spent},
        lambda: print(f"wrote {path} (model cost ${director.spent:.4f})"),
        args=args,
        quiet_value=str(path),
    )
    return 0


def _brief(args: argparse.Namespace) -> int:
    def work(job_dir: Path, ask):
        from video_studio.anim import plan

        return plan.brief(
            args.topic,
            ask,
            **_given(audience=args.audience, target_duration_s=args.target_duration_s, language=args.language),
        )

    return _run(args, BRIEF, work)


def _research(args: argparse.Namespace) -> int:
    def work(job_dir: Path, ask):
        from video_studio.anim import plan
        from video_studio.anim.contracts import Brief

        return plan.research(_read(job_dir, BRIEF, Brief), ask)

    return _run(args, CLAIMS, work)


def _cast(args: argparse.Namespace) -> int:
    def work(job_dir: Path, ask):
        from video_studio.anim import plan
        from video_studio.anim.contracts import Brief, Claims

        brief = _read(job_dir, BRIEF, Brief)
        return plan.cast(brief, _read(job_dir, CLAIMS, Claims), ask, **_given(show_id=args.show_id))

    return _run(args, CAST, work)


def _script(args: argparse.Namespace) -> int:
    def work(job_dir: Path, ask):
        from video_studio.anim import plan
        from video_studio.anim.contracts import Brief, Cast, Claims

        brief = _read(job_dir, BRIEF, Brief)
        claims = _read(job_dir, CLAIMS, Claims)
        return plan.script(brief, claims, _read(job_dir, CAST, Cast), ask)

    return _run(args, SCRIPT, work)


def _shotplan(args: argparse.Namespace) -> int:
    def work(job_dir: Path, ask):
        from pydantic import ValidationError

        from video_studio.anim import plan
        from video_studio.anim.contracts import Canvas, Cast, DialogueScript

        canvas = None
        if args.canvas is not None:
            try:
                width, _, height = args.canvas.lower().partition("x")
                canvas = Canvas(width=int(width), height=int(height))
            except (ValueError, ValidationError) as exc:
                raise Stop(
                    "--canvas must be WIDTHxHEIGHT, for example 1920x1080 (width 480 to 7680, height 480 to 4320)."
                ) from exc
        script = _read(job_dir, SCRIPT, DialogueScript)
        options = _given(canvas=canvas, fps=args.fps, language=args.language, episode_id=args.episode_id)
        return plan.shotplan(script, _read(job_dir, CAST, Cast), ask, **options)

    return _run(args, EPISODE, work)


def _voice(args: argparse.Namespace) -> int:
    from video_studio import cli_output
    from video_studio.anim.contracts import Cast, DialogueScript
    from video_studio.anim.voice import synthesize_voice
    from video_studio.providers.base import ProviderError

    job_dir = Path(args.job_dir).expanduser()
    try:
        script = _read(job_dir, SCRIPT, DialogueScript)
        cast = _read(job_dir, CAST, Cast)
        manifest = synthesize_voice(
            script,
            cast,
            job_dir,
            **_given(provider=args.provider, language=args.language, budget_usd=args.budget_usd),
        )
        path = _write(job_dir, VOICE, manifest)
    except (Stop, ProviderError) as exc:
        if cli_output.is_json(args):
            return cli_output.emit_error(exc, args=args, code="anim_error")
        print(f"error: {exc}", file=sys.stderr)
        return 1
    cli_output.emit(
        {"path": str(path), "voice": manifest.to_contract()},
        lambda: print(f"wrote {path} ({len(manifest.lines)} line(s) at {manifest.sample_rate_hz} Hz)"),
        args=args,
        quiet_value=str(path),
    )
    return 0


def _timing(args: argparse.Namespace) -> int:
    from video_studio import cli_output
    from video_studio.anim.contracts import Episode, VoiceManifest
    from video_studio.anim.timing import measure_timing, resolve_aligner_name
    from video_studio.providers.base import ProviderError

    job_dir = Path(args.job_dir).expanduser()
    try:
        draft = _read(job_dir, EPISODE, Episode)
        voice = _read(job_dir, VOICE, VoiceManifest)
        chosen_aligner = resolve_aligner_name(args.aligner, model_size=args.whisper_model)
        timing, timed = measure_timing(
            draft,
            voice,
            job_dir,
            fps=args.fps,
            aligner_mode=args.aligner,
            whisper_model=args.whisper_model,
            enforce_format_duration=args.strict_duration,
        )
        timing_path = _write(job_dir, TIMING, timing)
        episode_path = _write(job_dir, EPISODE_TIMED, timed)
    except (Stop, ProviderError) as exc:
        if cli_output.is_json(args):
            return cli_output.emit_error(exc, args=args, code="anim_error")
        print(f"error: {exc}", file=sys.stderr)
        return 1
    cli_output.emit(
        {
            "timing_path": str(timing_path),
            "episode_timed_path": str(episode_path),
            "fps": timing.fps,
            "duration_frames": timed.duration_frames,
            "lines": len(timing.lines),
            "aligner": chosen_aligner,
        },
        lambda: print(
            f"wrote {timing_path} and {episode_path} "
            f"({timed.duration_frames} frames at {timing.fps} fps, aligner={chosen_aligner})"
        ),
        args=args,
        quiet_value=str(episode_path),
    )
    return 0


def _bind(args: argparse.Namespace) -> int:
    from video_studio import cli_output
    from video_studio.anim.bind import bind_episode
    from video_studio.anim.contracts import Episode, Timing, VoiceManifest
    from video_studio.providers.base import ProviderError

    job_dir = Path(args.job_dir).expanduser()
    try:
        timed = _read(job_dir, EPISODE_TIMED, Episode)
        timing = _read(job_dir, TIMING, Timing)
        voice = _read(job_dir, VOICE, VoiceManifest)
        episode = bind_episode(timed, timing, voice, job_dir)
        path = _write(job_dir, EPISODE_FINAL, episode)
    except (Stop, ProviderError) as exc:
        if cli_output.is_json(args):
            return cli_output.emit_error(exc, args=args, code="anim_error")
        print(f"error: {exc}", file=sys.stderr)
        return 1
    cli_output.emit(
        {"path": str(path), "episode": episode.to_contract()},
        lambda: print(f"wrote {path} ({len(episode.assets)} asset(s), {len(episode.shots)} shot(s))"),
        args=args,
        quiet_value=str(path),
    )
    return 0


def _validate(args: argparse.Namespace) -> int:
    from video_studio import cli_output
    from video_studio.anim.validate import validate_episode
    from video_studio.providers.base import ProviderError

    job_dir = Path(args.job_dir).expanduser()
    ep_override = Path(args.episode).expanduser() if args.episode else None
    try:
        report = validate_episode(job_dir, episode_path=ep_override)
        path = _write(job_dir, VALIDATION, report)
    except (Stop, ProviderError) as exc:
        if cli_output.is_json(args):
            return cli_output.emit_error(exc, args=args, code="anim_error")
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if cli_output.is_json(args):
        _emit_json({"path": str(path), **report.to_contract()})
    elif report.ok:
        print(f"wrote {path} (ok)")
    else:
        print(f"error: validation failed ({len(report.errors)} error(s)); wrote {path}:", file=sys.stderr)
        for err in report.errors:
            print(f"  - {err}", file=sys.stderr)
    return 0 if report.ok else 1


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(
        sub,
        "anim",
        help="Character explainer cartoon: plan, voice, timing, bind and validate stages",
    )

    def stage(name: str, text: str, func, *, with_json: bool = False) -> argparse.ArgumentParser:
        p = g.add_parser(name, help=text)
        p.add_argument("--job-dir", required=True, metavar="DIR", help="the job's anim directory (files are in it)")
        if with_json:
            p.add_argument("--json", action="store_true", help="emit one JSON object on stdout")
        p.set_defaults(func=func)
        return p

    p = stage("brief", "Topic -> brief.json: audience, goal, tone, length and the real steps to act out", _brief)
    p.add_argument("--topic", required=True, help="what the video explains")
    p.add_argument("--audience", default=None, help="who the video is for (default: the pipeline's)")
    p.add_argument("--target-duration-s", type=int, default=None, metavar="SECONDS")
    p.add_argument("--language", default=None, help="spoken language, for example en")
    stage("research", "brief.json -> claims.json: the facts the script may state, each with a source", _research)
    p = stage("cast", "brief.json + claims.json -> cast.json: original characters and locations", _cast)
    p.add_argument("--show-id", default=None)
    stage("script", "brief.json + claims.json + cast.json -> script.json: the dialogue, checked in code", _script)
    p = stage("shotplan", "script.json + cast.json -> episode.draft.json: shots with estimated frames", _shotplan)
    p.add_argument("--canvas", default=None, metavar="WIDTHxHEIGHT", help="output size, for example 1920x1080")
    p.add_argument("--fps", type=int, default=None, choices=(24, 25, 30, 60))
    p.add_argument("--language", default=None, help="spoken language, for example en or en-US")
    p.add_argument("--episode-id", default=None, help="default: made from the script title")

    p = stage(
        "voice",
        "script.json + cast.json -> voice/voice.json + one WAV per line (distinct character voices)",
        _voice,
        with_json=True,
    )
    p.add_argument("--language", default=None, help="spoken language, for example en")
    p.add_argument("--budget-usd", type=float, default=0.0, metavar="USD", help="maximum paid TTS spend (default 0)")
    p.add_argument(
        "--provider",
        default=None,
        choices=("espeak", "kokoro", "deepgram", "fish_audio"),
        help="TTS adapter (default: VS_TTS_PROVIDER)",
    )

    p = stage(
        "timing",
        "episode.draft.json + voice/voice.json -> timing.json + episode.timed.json (measured frames & mouth shapes)",
        _timing,
        with_json=True,
    )
    p.add_argument("--fps", type=int, default=None, choices=(24, 25, 30, 60))
    p.add_argument(
        "--aligner",
        default="auto",
        choices=("auto", "whisper", "envelope"),
        help=(
            "word-timing aligner: auto (cached Whisper else line-measured/word-estimated PCM envelope), "
            "whisper, or envelope"
        ),
    )
    p.add_argument("--whisper-model", default="tiny.en", help="faster-whisper model size when using Whisper")
    p.add_argument(
        "--strict-duration",
        action="store_true",
        help="refuse measured episode duration outside format.duration_s (90 to 240 s)",
    )

    stage(
        "bind",
        "episode.timed.json + timing.json + rigs + backgrounds + voice -> episode.json",
        _bind,
        with_json=True,
    )

    p = stage(
        "validate",
        "episode.json + rigs + backgrounds -> validation.json (schema, refs, rigs, gaps, drawable actions)",
        _validate,
        with_json=True,
    )
    p.add_argument("--episode", default=None, metavar="FILE", help="episode JSON path (default: DIR/episode.json)")
