"""`video-studio styles`: the video types and AI models in plain words (UPS-696).

video-studio styles                      list the video types and the models
video-studio styles show ID              one type: its looks and example clips
video-studio styles make-like ID [--topic TEXT]   print a ready-to-use prompt for that type
"""

import argparse


def _list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    client = cli._client()
    types = client.catalog_types()
    models = client.catalog_models()

    def _render_human() -> None:
        styles = Table(title="Video styles")
        for col in ("style", "id", "what it is"):
            styles.add_column(col)
        for row in types:
            styles.add_row(row["name"], row["id"], row["description"])
        cli._console().print(styles)

        ai = Table(title="AI models and engines")
        for col in ("model", "made by", "status", "good for"):
            ai.add_column(col)
        for row in models:
            status = "ready now" if row["wired"] else "not set up here"
            ai.add_row(row["name"], row["vendor"], status, row["strengths"])
        cli._console().print(ai)
        cli._console().print('Make one: video-studio styles make-like ID --topic "your subject"')

    cli_output.emit({"types": types, "models": models}, _render_human, args=args)
    return 0


def _show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    detail = cli._client().catalog_type(args.type_id)

    def _render_human() -> None:
        cli._console().print(f"[bold]{detail['name']}[/]  ({detail['id']})")
        cli._console().print(detail["description"])
        looks = ", ".join(
            t["name"] + (" (default)" if t["id"] == detail["default_template"] else "") for t in detail["templates"]
        )
        cli._console().print(f"Looks: {looks}")
        for title, empty, rows in (
            ("Example clips", "No example clips yet.", detail["references"]),
            ("More like this", "Nothing more like this yet.", detail["more_like_this"]),
        ):
            if not rows:
                cli._console().print(empty)
                continue
            table = Table(title=title)
            for col in ("model", "cost", "prompt", "link"):
                table.add_column(col)
            for row in rows:
                table.add_row(
                    row["model"], f"${row['cost_usd']:.2f}", row["prompt"], row.get("url") or row.get("file") or ""
                )
            cli._console().print(table)

    cli_output.emit(detail, _render_human, args=args, quiet_value=detail["id"])
    return 0


def _make_like(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output

    out = cli._client().make_like(args.type_id, args.topic)

    def _render_human() -> None:
        cli._console().print(out["prompt"], markup=False, highlight=False)
        cli._console().print(f'To make it now: video-studio make "your subject" --template {out["template"]}')

    cli_output.emit(out, _render_human, args=args, quiet_value=out["prompt"])
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "styles", help="Video types and AI models in plain words; make-like writes a prompt to start from"
    )
    p.set_defaults(func=_list)
    ss = p.add_subparsers(dest="styles_cmd")
    s = ss.add_parser("show", help="One video type: its looks and example clips")
    s.add_argument("type_id", metavar="ID")
    s.set_defaults(func=_show)
    m = ss.add_parser("make-like", help="Print a ready-to-use prompt for a video type")
    m.add_argument("type_id", metavar="ID")
    m.add_argument("--topic", help="what the video is about")
    m.set_defaults(func=_make_like)
