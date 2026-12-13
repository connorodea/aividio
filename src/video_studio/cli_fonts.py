"""`video-studio fonts show ID` (CLI-08): one caption font, from GET /v1/caption-fonts/{id}. Adds to the built-in
`fonts` command (list, upload, delete live in cli.py)."""

import argparse


def _show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output

    font = cli._client().get_font(args.font_id)

    def _render_human() -> None:
        t = Table(title=f"Caption font {font['id']}", show_header=False)
        t.add_column("field", style="bold")
        t.add_column("value")
        for key in (
            "id",
            "name",
            "family",
            "filename",
            "format",
            "size_bytes",
            "sha256",
            "license_attestation",
            "created_at",
        ):
            t.add_row(key, str(font.get(key, "")))
        cli._console().print(t)

    cli_output.emit(font, _render_human, args=args, quiet_value=font["id"])
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio.cli import subcommands

    f = subcommands(sub, "fonts").add_parser("show", help="One font: family, format, size, sha256 and license")
    f.add_argument("font_id")
    f.set_defaults(func=_show)
