"""`video-studio anim brief | research | cast | script | shotplan --job-dir DIR` (VS-14-004): the plan stages of the
character explainer pipeline (docs/animation-studio/pipeline). Each command runs here, with no API server: it reads
the files of the earlier stages from DIR and writes its own file there. DIR is one job's `anim` directory.

    brief     writes brief.json            from --topic
    research  writes claims.json           from brief.json
    cast      writes cast.json             from brief.json, claims.json
    script    writes script.json           from brief.json, claims.json, cast.json
    shotplan  writes episode.draft.json    from script.json, cast.json

The commands take a directory, not a tenant: they read no asset library, so `cast` marks every character as new.
"""

import argparse
import json
import os
import sys
from pathlib import Path

BRIEF, CLAIMS, CAST, SCRIPT, EPISODE = "brief.json", "claims.json", "cast.json", "script.json", "episode.draft.json"
_MADE_BY = {BRIEF: "brief", CLAIMS: "research", CAST: "cast", SCRIPT: "script"}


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
    job_dir.mkdir(parents=True, exist_ok=True)
    path = job_dir / name
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(model.to_contract(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def _given(**options) -> dict:
    """The options the caller gave. One left out keeps the stage's default (the pipeline's `params` default)."""
    return {name: value for name, value in options.items() if value is not None}


def _run(args: argparse.Namespace, name: str, work) -> int:
    """Run one stage: `work(job_dir, ask)` returns the stage output, which is written to DIR/`name`."""
    from video_studio.providers.base import ProviderError

    job_dir = Path(args.job_dir).expanduser()
    try:
        director = build_director()
        path = _write(job_dir, name, work(job_dir, director.ask))
    except (Stop, ProviderError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {path} (model cost ${director.spent:.4f})")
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


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    g = subcommands(sub, "anim", help="Character explainer cartoon: plan stages (brief, research, cast, script, shots)")

    def stage(name: str, text: str, func) -> argparse.ArgumentParser:
        p = g.add_parser(name, help=text)
        p.add_argument("--job-dir", required=True, metavar="DIR", help="the job's anim directory (files are in it)")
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
