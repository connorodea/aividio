"""Machine-readable CLI catalog and Markdown reference generator (`video-studio commands`).

Walks the live `argparse` tree built by `video_studio.cli.build_parser()` so AI agents can discover every
command path, argument schema, global flag, semantic exit code, and usage example without parsing `--help`,
and regenerates `docs/CLI_REFERENCE.md` deterministically.
"""

from __future__ import annotations

import argparse
import inspect
import json
import sys
from pathlib import Path
from typing import Any

from video_studio import __version__

DEFAULT_REFERENCE_PATH = Path("docs/CLI_REFERENCE.md")

_GLOBAL_FLAG_NAMES = frozenset(
    {
        "--format",
        "--json",
        "--no-input",
        "--quiet",
        "--no-color",
        "--url",
        "--api-key",
        "--idempotency-key",
        "--timeout",
        "--llms",
        "--llms-full",
    }
)

_EXAMPLE_OVERRIDES: dict[str, str] = {
    "ask": 'video-studio ask --once "How many jobs ran this week?" --json',
    "commands": "video-studio commands --json",
    "completion": "video-studio completion bash",
    "doctor": "video-studio doctor --json",
    "estimate": 'video-studio estimate "How ocean tides work" --visuals stock --json',
    "jobs": "video-studio jobs --limit 10 --json",
    "jobs events": "video-studio jobs events <job_id> --json",
    "jobs list": "video-studio jobs list --limit 10 --json",
    "login": "video-studio login --url https://api.example.com --key <api-key> --json",
    "make": 'video-studio make "How ocean tides work" --no-wait --json',
    "menu": "video-studio menu",
    "styles": "video-studio styles --json",
    "version": "video-studio version --json",
}

_PLACEHOLDER_BY_NAME: dict[str, str] = {
    "topic": '"How ocean tides work"',
    "prompt": '"Remove filler words"',
    "instruction": '"tighten the intro"',
    "request": '"bar chart of monthly sales"',
    "query": "interview",
    "url": "https://example.com/media.mp4",
    "base_url": "https://voicebox.example.com",
    "uri": "https://example.com/media.mp4",
    "file": "input.mp4",
    "video": "talking-head.mp4",
    "srt": "captions.srt",
    "path": "input.mp4",
    "out": "output",
    "data": "data.csv",
    "name": "my-item",
    "slug": "my-channel",
    "text": '"Hello world"',
    "usd": "0.01",
    "note": '"invoice reconciliation"',
    "license": '"Commercial license"',
    "action": "list_jobs",
    "language": "es",
}


def _clean_text(text: object) -> str:
    if text is None or text is argparse.SUPPRESS:
        return ""
    raw = str(text).replace("%(prog)s", "video-studio").replace("%%", "%")
    return " ".join(raw.split())


def _json_safe(value: Any) -> Any:
    if value is None or value is argparse.SUPPRESS:
        return None
    if isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, list | tuple | range):
        return [_json_safe(v) for v in value]
    if isinstance(value, set | frozenset):
        return sorted((_json_safe(v) for v in value), key=str)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return str(value)


def _action_name(action: argparse.Action) -> str:
    if not action.option_strings:
        if isinstance(action.metavar, str) and action.metavar:
            return action.metavar
        return action.dest
    long_flags = [f for f in action.option_strings if f.startswith("--")]
    if long_flags:
        if isinstance(action, argparse.BooleanOptionalAction):
            positive = [f for f in long_flags if not f.startswith("--no-")]
            if positive:
                return positive[0]
        return max(long_flags, key=len)
    return action.option_strings[0]


def _action_type(action: argparse.Action) -> str:
    if isinstance(
        action,
        argparse._StoreTrueAction | argparse._StoreFalseAction | argparse.BooleanOptionalAction,
    ):
        return "boolean"
    if isinstance(action, argparse._CountAction):
        return "integer"
    t = action.type
    if t is None or t is str:
        return "string"
    if t is int:
        return "integer"
    if t is float:
        return "number"
    if t is Path:
        return "path"
    try:
        ret = inspect.signature(t).return_annotation
    except (TypeError, ValueError):
        ret = inspect.Signature.empty
    if ret in (int, "int"):
        return "integer"
    if ret in (float, "float"):
        return "number"
    if ret in (Path, "Path", "pathlib.Path"):
        return "path"
    if ret in (bool, "bool"):
        return "boolean"
    if ret in (str, "str"):
        return "string"
    name = getattr(t, "__name__", "").lower()
    if "int" in name or "limit" in name or "days" in name:
        return "integer"
    if "float" in name or "speed" in name:
        return "number"
    if "path" in name:
        return "path"
    return "string"


def _action_required(action: argparse.Action) -> bool:
    if action.option_strings:
        return bool(action.required)
    return action.nargs not in ("?", "*")


def _action_to_dict(action: argparse.Action) -> dict[str, Any]:
    choices = _json_safe(list(action.choices)) if action.choices is not None else None
    entry: dict[str, Any] = {
        "name": _action_name(action),
        "flags": list(action.option_strings),
        "positional": not bool(action.option_strings),
        "type": _action_type(action),
        "required": _action_required(action),
        "default": _json_safe(action.default),
        "choices": choices,
        "help": _clean_text(action.help),
    }
    if isinstance(action, argparse._AppendAction | argparse._AppendConstAction) or action.nargs in ("*", "+"):
        entry["repeatable"] = True
    return entry


def _extract_global_flags(root: argparse.ArgumentParser) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Extract documented global flags from the root parser plus flag->dest map."""
    flags: list[dict[str, Any]] = []
    flag_dest: dict[str, str] = {}
    for action in root._actions:
        if isinstance(action, argparse._HelpAction | argparse._SubParsersAction):
            continue
        if action.help is argparse.SUPPRESS:
            continue
        if isinstance(action, argparse._VersionAction):
            flags.append(
                {
                    "name": _action_name(action),
                    "flags": list(action.option_strings),
                    "positional": False,
                    "type": "boolean",
                    "required": False,
                    "default": None,
                    "choices": None,
                    "help": "Show program version and exit",
                }
            )
            continue
        flags.append(_action_to_dict(action))
        for opt in action.option_strings:
            flag_dest[opt] = action.dest
    return flags, flag_dest


def _is_inherited_global_duplicate(action: argparse.Action, root_flag_dest: dict[str, str]) -> bool:
    if not action.option_strings:
        return False
    if action.help is argparse.SUPPRESS:
        return True
    if action.required:
        return False
    if all(opt in _GLOBAL_FLAG_NAMES and root_flag_dest.get(opt) == action.dest for opt in action.option_strings):
        # Omit plain duplicates of global flags (e.g. local `--json` or `--no-input` flags with generic help).
        # Keep command-specific overrides such as `login --url` that document distinct semantics.
        if "--url" in action.option_strings and _clean_text(action.help):
            return False
        if "--idempotency-key" in action.option_strings and _clean_text(action.help):
            return False
        return True
    return False


def _placeholder_value(arg: dict[str, Any]) -> str:
    choices = arg.get("choices")
    if choices:
        return str(choices[0])
    raw_name = arg["name"].lstrip("-").replace("-", "_").lower()
    if raw_name in _PLACEHOLDER_BY_NAME:
        return _PLACEHOLDER_BY_NAME[raw_name]
    arg_type = arg["type"]
    if arg_type == "integer":
        return "1"
    if arg_type == "number":
        return "1.0"
    if arg_type == "path":
        return f"<{raw_name.replace('_', '-')}>"
    return f"<{raw_name.replace('_', '-')}>"


def _synthesize_example(path: str, arguments: list[dict[str, Any]]) -> str:
    if path in _EXAMPLE_OVERRIDES:
        return _EXAMPLE_OVERRIDES[path]
    parts = ["video-studio", path]
    for arg in arguments:
        if not arg["required"]:
            continue
        if arg["positional"]:
            parts.append(_placeholder_value(arg))
        else:
            flag = arg["name"]
            if arg["type"] == "boolean":
                parts.append(flag)
            else:
                parts.append(f"{flag} {_placeholder_value(arg)}")
    if path != "menu":
        parts.append("--json")
    return " ".join(parts)


def _summary_for_parser(parser: argparse.ArgumentParser, choice_help: str) -> str:
    if choice_help:
        return choice_help
    if parser.description:
        return _clean_text(parser.description)
    func = parser.get_default("func")
    if callable(func) and func.__doc__:
        first_line = func.__doc__.strip().splitlines()[0]
        return _clean_text(first_line)
    return ""


def _walk_commands(
    root: argparse.ArgumentParser,
    root_flag_dest: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Walk every command path in `root` and return (sorted commands, top-level group summaries)."""
    commands: list[dict[str, Any]] = []
    group_summaries: dict[str, str] = {}

    def _emit_command(
        parser: argparse.ArgumentParser,
        prefix: tuple[str, ...],
        choice_help: str,
        aliases: list[str],
    ) -> None:
        args: list[dict[str, Any]] = []
        for action in parser._actions:
            if isinstance(action, argparse._HelpAction | argparse._SubParsersAction | argparse._VersionAction):
                continue
            if _is_inherited_global_duplicate(action, root_flag_dest):
                continue
            args.append(_action_to_dict(action))
        path = " ".join(prefix)
        commands.append(
            {
                "path": path,
                "tokens": list(prefix),
                "group": prefix[0],
                "aliases": aliases,
                "summary": _summary_for_parser(parser, choice_help),
                "arguments": args,
                "example": _synthesize_example(path, args),
            }
        )

    def _walk(
        parser: argparse.ArgumentParser,
        prefix: tuple[str, ...],
        choice_help: str = "",
        aliases: list[str] | None = None,
    ) -> None:
        subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        if not subs:
            if prefix:
                _emit_command(parser, prefix, choice_help, aliases or [])
            return

        if prefix and parser.get_default("func") is not None and not any(s.required for s in subs):
            _emit_command(parser, prefix, choice_help, aliases or [])

        for sub_action in subs:
            help_by_name = {
                ca.dest: _clean_text(ca.help) for ca in sub_action._choices_actions if ca.help is not argparse.SUPPRESS
            }
            canonical_by_id: dict[int, tuple[str, argparse.ArgumentParser, list[str]]] = {}
            ordered_ids: list[int] = []
            for choice, subp in sub_action.choices.items():
                pid = id(subp)
                if pid not in canonical_by_id:
                    canonical_by_id[pid] = (choice, subp, [])
                    ordered_ids.append(pid)
                else:
                    canonical_by_id[pid][2].append(" ".join((*prefix, choice)))

            for pid in ordered_ids:
                choice, subp, child_aliases = canonical_by_id[pid]
                child_help = help_by_name.get(choice, "")
                if not prefix:
                    group_summaries[choice] = child_help or _summary_for_parser(subp, "")
                _walk(subp, (*prefix, choice), child_help, child_aliases)

    _walk(root, ())
    commands.sort(key=lambda c: c["path"])
    return commands, group_summaries


def build_catalog(
    parser: argparse.ArgumentParser | None = None,
    *,
    group: str | None = None,
) -> dict[str, Any]:
    """Build the complete machine-readable catalog of the Video Studio CLI."""
    from video_studio import cli, cli_output

    root = parser if parser is not None else cli.build_parser()
    global_flags, root_flag_dest = _extract_global_flags(root)
    commands, group_summaries = _walk_commands(root, root_flag_dest)

    if group is not None:
        commands = [c for c in commands if c["group"] == group]
        group_summaries = {k: v for k, v in group_summaries.items() if k == group}

    exit_codes = [{"code": code, "name": name, "description": desc} for code, name, desc in cli_output.EXIT_CODES_TABLE]
    return {
        "cli": "video-studio",
        "version": __version__,
        "command_count": len(commands),
        "global_flags": global_flags,
        "exit_codes": exit_codes,
        "groups": [
            {
                "name": name,
                "summary": group_summaries.get(name, ""),
                "command_count": sum(1 for c in commands if c["group"] == name),
            }
            for name in sorted({c["group"] for c in commands})
        ],
        "commands": commands,
    }


def _md_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def _md_code(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return f"`{str(value).lower()}`"
    if isinstance(value, list):
        if not value:
            return "`[]`"
        return ", ".join(f"`{v}`" for v in value)
    return f"`{_md_escape(str(value))}`"


def render_markdown(
    catalog: dict[str, Any] | None = None,
    *,
    parser: argparse.ArgumentParser | None = None,
) -> str:
    """Render `docs/CLI_REFERENCE.md` deterministically from the CLI catalog."""
    cat = catalog if catalog is not None else build_catalog(parser)
    lines: list[str] = [
        "<!-- Generated by `video-studio commands --markdown`. Do not edit by hand. -->",
        "",
        "# Video Studio CLI Reference",
        "",
        f"Auto-generated reference for all **{cat['command_count']}** `video-studio` commands.",
        "For live machine-readable discovery, run `video-studio commands --json`.",
        "To regenerate this file after changing any CLI parser, run `video-studio commands --markdown --write`.",
        "",
        "## Global Flags",
        "",
        "Global flags work both before and after any subcommand.",
        "",
        "| Flag | Type | Default | Description |",
        "|---|---|---|---|",
    ]
    for flag in cat["global_flags"]:
        names = ", ".join(f"`{f}`" for f in flag["flags"]) or f"`{flag['name']}`"
        lines.append(
            f"| {names} | `{flag['type']}` | {_md_code(flag['default'])} | {_md_escape(flag['help']) or '—'} |"
        )

    lines.extend(
        [
            "",
            "## Exit Codes",
            "",
            "| Code | Name | Meaning |",
            "|---|---|---|",
        ]
    )
    for ec in cat["exit_codes"]:
        lines.append(f"| `{ec['code']}` | `{ec['name']}` | {_md_escape(ec['description'])} |")

    lines.extend(
        [
            "",
            "## Command Groups",
            "",
            "| Group | Commands | Summary |",
            "|---|---|---|",
        ]
    )
    for grp in cat["groups"]:
        anchor = grp["name"].lower().replace(" ", "-")
        summary = _md_escape(grp["summary"]) or "—"
        lines.append(f"| [`{grp['name']}`](#{anchor}) | {grp['command_count']} | {summary} |")

    by_group: dict[str, list[dict[str, Any]]] = {}
    for cmd in cat["commands"]:
        by_group.setdefault(cmd["group"], []).append(cmd)

    for grp in cat["groups"]:
        gname = grp["name"]
        lines.extend(["", f"## {gname}", ""])
        if grp["summary"]:
            lines.extend([grp["summary"], ""])
        for cmd in by_group.get(gname, []):
            lines.append(f"### `video-studio {cmd['path']}`")
            lines.append("")
            if cmd["summary"]:
                lines.append(cmd["summary"])
                lines.append("")
            if cmd["aliases"]:
                alias_str = ", ".join(f"`video-studio {a}`" for a in cmd["aliases"])
                lines.append(f"Aliases: {alias_str}")
                lines.append("")
            lines.append("```bash")
            lines.append(cmd["example"])
            lines.append("```")
            lines.append("")
            if cmd["arguments"]:
                lines.extend(
                    [
                        "| Argument | Type | Required | Default | Choices | Help |",
                        "|---|---|---|---|---|---|",
                    ]
                )
                for arg in cmd["arguments"]:
                    if arg["positional"]:
                        arg_label = f"`{arg['name']}`"
                    else:
                        arg_label = ", ".join(f"`{f}`" for f in arg["flags"])
                    req = "yes" if arg["required"] else "no"
                    default_cell = _md_code(arg["default"])
                    choices_cell = _md_code(arg["choices"])
                    help_cell = _md_escape(arg["help"]) or "—"
                    lines.append(
                        f"| {arg_label} | `{arg['type']}` | {req} | {default_cell} | {choices_cell} | {help_cell} |"
                    )
                lines.append("")
            else:
                lines.append("No command-specific arguments.")
                lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_llms_manifest(
    catalog: dict[str, Any] | None = None,
    *,
    parser: argparse.ArgumentParser | None = None,
    full: bool = False,
    group: str | None = None,
) -> str:
    """Render the `video-studio --llms` (compact table) or `--llms-full` (full reference) manifest."""
    cat = catalog if catalog is not None else build_catalog(parser, group=group)
    if full:
        return render_markdown(cat)

    from video_studio import cli_style

    title = f"# {cli_style.CLI_NAME}" if not group else f"# {cli_style.CLI_NAME} {group}"
    lines: list[str] = [
        title,
        "",
        cli_style.CLI_TAGLINE,
        "",
        f"Version: {cat['version']}",
        f"Commands: {cat['command_count']}",
        "",
        "| Command | Description |",
        "|---|---|",
    ]
    for cmd in cat["commands"]:
        pos_tokens: list[str] = []
        for arg in cmd["arguments"]:
            if not arg["positional"]:
                continue
            label = arg["name"].strip("<>").replace("_", "-").lower()
            pos_tokens.append(f"<{label}>" if arg["required"] else f"[{label}]")
        invocation = f"{cli_style.CLI_NAME} {cmd['path']}"
        if pos_tokens:
            invocation = f"{invocation} {' '.join(pos_tokens)}"
        summary = _md_escape(cmd["summary"]) or "—"
        lines.append(f"| `{invocation}` | {summary} |")
    return "\n".join(lines) + "\n"


def render_llms_section(
    catalog: dict[str, Any] | None = None,
    *,
    parser: argparse.ArgumentParser | None = None,
) -> str:
    """Compact CLI catalog listing for GET /llms.txt (contains no `{` braces)."""
    cat = catalog if catalog is not None else build_catalog(parser)
    by_group: dict[str, list[dict[str, Any]]] = {}
    for cmd in cat["commands"]:
        by_group.setdefault(cmd["group"], []).append(cmd)

    lines = [
        f"CLI catalog ({cat['command_count']} commands; full JSON schema via `video-studio commands --json`, "
        "full Markdown reference in `docs/CLI_REFERENCE.md`):",
    ]
    for grp in cat["groups"]:
        gname = grp["name"]
        cmds = by_group.get(gname, [])
        subpaths = [c["path"][len(gname) :].strip() for c in cmds if c["path"] != gname]
        if subpaths:
            preview = ", ".join(subpaths)
            line = f"- `video-studio {gname}`: {preview}"
        else:
            summary = (grp["summary"] or "").replace("{", "(").replace("}", ")")
            line = f"- `video-studio {gname}`: {summary}" if summary else f"- `video-studio {gname}`"
        lines.append(line.replace("{", "(").replace("}", ")"))
    return "\n".join(lines)


def _resolve_output_path(raw: str | None) -> Path:
    if raw:
        return Path(raw)
    return DEFAULT_REFERENCE_PATH


def _commands_cmd(args: argparse.Namespace) -> int:
    from video_studio import cli_output

    group = getattr(args, "group", None)
    catalog = build_catalog(group=group)
    if group is not None and not catalog["commands"]:
        return cli_output.emit_error(
            ValueError(f"unknown command group: {group}"),
            args=args,
            code="not_found",
            status=404,
        )

    want_check = bool(getattr(args, "check", False))
    want_write = bool(getattr(args, "write", False))
    want_markdown = bool(getattr(args, "markdown", False) or want_write or want_check)
    out_raw = getattr(args, "out", None)

    if want_check:
        target = _resolve_output_path(out_raw)
        expected = render_markdown(catalog)
        try:
            current = target.read_text(encoding="utf-8")
        except OSError as exc:
            return cli_output.emit_error(
                RuntimeError(f"{target} could not be read ({exc}); run `video-studio commands --markdown --write`"),
                args=args,
                code="stale_reference",
            )
        if current != expected:
            return cli_output.emit_error(
                RuntimeError(f"{target} is stale; regenerate with `video-studio commands --markdown --write`"),
                args=args,
                code="stale_reference",
            )
        cli_output.emit(
            {"path": str(target), "up_to_date": True, "command_count": catalog["command_count"]},
            lambda: sys.stdout.write(f"{target} is up to date ({catalog['command_count']} commands)\n"),
            args=args,
            quiet_value=str(target),
        )
        return cli_output.EXIT_OK

    if want_markdown:
        md = render_markdown(catalog)
        if want_write or out_raw:
            target = _resolve_output_path(out_raw)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(md, encoding="utf-8")
            except OSError as exc:
                return cli_output.emit_error(exc, args=args, code="write_error")
            payload = {
                "path": str(target),
                "bytes": len(md.encode("utf-8")),
                "command_count": catalog["command_count"],
            }
            cli_output.emit(
                payload,
                lambda: sys.stdout.write(f"wrote {target} ({catalog['command_count']} commands)\n"),
                args=args,
                quiet_value=str(target),
            )
            return cli_output.EXIT_OK

        if cli_output.is_json(args):
            cli_output.emit_json(
                {
                    "format": "markdown",
                    "command_count": catalog["command_count"],
                    "markdown": md,
                }
            )
            return cli_output.EXIT_OK

        sys.stdout.write(md)
        sys.stdout.flush()
        return cli_output.EXIT_OK

    if out_raw:
        target = Path(out_raw)
        serialized = json.dumps(catalog, indent=2, ensure_ascii=False) + "\n"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(serialized, encoding="utf-8")
        except OSError as exc:
            return cli_output.emit_error(exc, args=args, code="write_error")
        cli_output.emit(
            {
                "path": str(target),
                "bytes": len(serialized.encode("utf-8")),
                "command_count": catalog["command_count"],
            },
            lambda: sys.stdout.write(f"wrote {target} ({catalog['command_count']} commands)\n"),
            args=args,
            quiet_value=str(target),
        )
        return cli_output.EXIT_OK

    if cli_output.is_json(args):
        cli_output.emit_json(catalog)
        return cli_output.EXIT_OK

    if cli_output.is_quiet(args):
        for cmd in catalog["commands"]:
            sys.stdout.write(f"{cmd['path']}\n")
        sys.stdout.flush()
        return cli_output.EXIT_OK

    cli_output.emit_table(
        catalog["commands"],
        ("command", "args", "summary"),
        lambda c: (
            c["path"],
            str(len(c["arguments"])),
            c["summary"],
        ),
        title=f"Video Studio CLI commands ({catalog['command_count']})",
        empty_message="No commands found.",
        args=args,
        raw_data=catalog,
        id_key="path",
    )
    return cli_output.EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "commands",
        help="List every CLI command with arguments, global flags, exit codes, and examples (--json or --markdown)",
    )
    p.add_argument(
        "--markdown",
        action="store_true",
        help="render the full Markdown CLI reference (docs/CLI_REFERENCE.md format)",
    )
    p.add_argument(
        "--write",
        action="store_true",
        help="write Markdown reference directly to docs/CLI_REFERENCE.md (implies --markdown)",
    )
    p.add_argument(
        "--check",
        action="store_true",
        help="exit non-zero if docs/CLI_REFERENCE.md (or --out) is stale (implies --markdown)",
    )
    p.add_argument(
        "--out",
        metavar="PATH",
        help="write output to PATH instead of stdout (or target file for --check)",
    )
    p.add_argument(
        "--group",
        metavar="NAME",
        help="filter commands to a single top-level group (e.g. studio, agent, publish-adapter)",
    )
    p.set_defaults(func=_commands_cmd)
