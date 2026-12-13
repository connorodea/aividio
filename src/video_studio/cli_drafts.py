"""`video-studio drafts` (CLI-01): script drafts over /v1/drafts. Write (or store your own) script for a topic, review
and edit it, then render it into one job with the same options as `make`."""

import argparse
from pathlib import Path

STYLES = ("listicle", "story", "how-to", "news", "motivational")


def _show_draft(draft: dict) -> None:
    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    t = Table(title=f"Draft {draft['id']}", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value")
    for key in ("id", "topic", "title", "style", "provider", "job_id", "created_at", "updated_at"):
        t.add_row(key, str(draft.get(key) or ""))
    console.print(t)
    console.print()
    console.print(draft["script"], markup=False, highlight=False)


def _create(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    script = cli.read_script_file(args.script_file) if args.script_file else None
    if script is not None:
        options = {"script": script}
    elif args.style:
        options = {"style": args.style}
    else:
        options = {}
    draft = cli._client().create_draft(args.topic, **options)

    def _render_human() -> None:
        cli._console().print(f"created draft [magenta]{draft['id']}[/]")
        _show_draft(draft)

    cli_output.emit(draft, _render_human, args=args, quiet_value=draft["id"])
    return 0


def _list(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    drafts = cli._client().drafts(limit=args.limit)
    cli_output.emit_table(
        drafts,
        ("id", "title", "style", "provider", "job", "created"),
        lambda d: (
            d["id"],
            d["title"],
            d.get("style") or "",
            d["provider"],
            str(d.get("job_id") or ""),
            d["created_at"],
        ),
        title="Drafts",
        empty_message="no drafts yet: `video-studio drafts create TOPIC`",
        args=args,
    )
    return 0


def _show(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    draft = cli._client().draft(args.draft_id)
    cli_output.emit(draft, lambda: _show_draft(draft), args=args, quiet_value=draft["id"])
    return 0


def _edit(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    changes: dict = {}
    if args.title is not None:
        changes["title"] = args.title
    if args.script_file:
        changes["script"] = cli.read_script_file(args.script_file)
    if not changes:
        raise SystemExit("nothing to change: give --title or --script-file")
    draft = cli._client().update_draft(args.draft_id, **changes)
    cli_output.emit(
        draft,
        lambda: cli._console().print(f"updated draft [magenta]{draft['id']}[/]"),
        args=args,
        quiet_value=draft["id"],
    )
    return 0


def _delete(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    console = cli._console()
    if not cli.confirm_delete(console, f"Delete draft {args.draft_id[:8]}? It cannot be recovered.", args.yes):
        return 1
    cli._client().delete_draft(args.draft_id)
    cli_output.emit(
        {"id": args.draft_id, "deleted": True},
        lambda: console.print(f"deleted draft {args.draft_id[:8]}"),
        args=args,
        quiet_value=args.draft_id,
    )
    return 0


def _render(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    console = cli._console()
    options: dict = {}
    if args.template:
        options["template"] = args.template
    if args.transition:
        options["transition"] = args.transition
    if args.no_effects:
        options["effects"] = False
    if args.visuals:
        options["visuals"] = args.visuals
    if getattr(args, "visual_style", None):
        options["visual_style"] = args.visual_style
    if getattr(args, "quality_tier", None):
        options["quality_tier"] = args.quality_tier
    c = cli._client()
    job = c.render_draft(args.draft_id, **options, **cli._voice_kwargs(args), **cli._caption_kwargs(args))
    if not args.watch:

        def _render_human() -> None:
            console.print(f"created job [magenta]{job['id']}[/] from draft {args.draft_id}")
            console.print(f"follow it with `video-studio watch {job['id']}`")

        cli_output.emit(job, _render_human, args=args, quiet_value=job["id"])
        return 0
    if cli_output.is_json(args) or cli_output.is_quiet(args):
        job = cli._poll_quiet(c, job["id"])
        if job["status"] != "succeeded":
            return cli_output.emit_error(
                RuntimeError(f"job {job['status']}: {job.get('error') or ''}"),
                args=args,
                code="job_failed",
            )
        files = cli._download_files(c, job, Path(args.out))
        payload = {**job, "files": {name: str(path) for name, path in files.items()}}
        cli_output.emit(payload, args=args, quiet_value=job["id"])
        return 0
    console.print(f"created job [magenta]{job['id']}[/] from draft {args.draft_id}")
    return cli.finish_job(c, job["id"], console, Path(args.out), args.open)


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio import cli

    g = cli.subcommands(sub, "drafts", help="Script drafts: write or store a script, edit it, then render it")

    p = g.add_parser("create", help="Write a script for a topic (or store your own) to review before rendering")
    p.add_argument("topic")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--script-file", help="store this UTF-8 text file as the script instead of having one written")
    src.add_argument("--style", choices=STYLES, help="style of the written script (default: the writer's)")
    p.set_defaults(func=_create)

    p = g.add_parser("list", help="Your drafts, newest first")
    p.add_argument("--limit", type=cli.limit_1_100, default=50, help="how many to show (1-100, default 50)")
    p.set_defaults(func=_list)

    p = g.add_parser("show", help="One draft: its fields and full script")
    p.add_argument("draft_id")
    p.set_defaults(func=_show)

    p = g.add_parser("edit", help="Change a draft's title or script (not once it is a video)")
    p.add_argument("draft_id")
    p.add_argument("--title")
    p.add_argument("--script-file", help="replace the script with this UTF-8 text file")
    p.set_defaults(func=_edit)

    p = g.add_parser("delete", help="Delete a draft")
    p.add_argument("draft_id")
    p.add_argument("--yes", action="store_true", help="do not ask")
    p.set_defaults(func=_delete)

    p = g.add_parser("render", help="Render a draft into one video, with the same options as `make`")
    p.add_argument("draft_id")
    p.add_argument("--template", help="template id, as for `make` (default: bold)")
    p.add_argument("--transition", help="scene transition, as for `make` (default: auto)")
    p.add_argument("--no-effects", action="store_true", help="no grade, texture, music or SFX from the effects pack")
    cli._add_voice_args(p)
    cli._add_caption_args(p)
    cli._add_visuals_arg(p)
    p.add_argument("--watch", action="store_true", help="wait for the render, then download and preview it")
    p.add_argument("--out", default="videos", help="with --watch: where to save the files")
    p.add_argument("--open", action="store_true", help="with --watch: open the MP4 when done (macOS)")
    p.set_defaults(func=_render)
