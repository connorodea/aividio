"""Shared agent harness helpers for the Video Studio CLI: output formatting, structured errors, semantic exit codes,
non-interactive guards, `video-studio version`, and `video-studio completion bash|zsh|fish`."""

from __future__ import annotations

import argparse
import json
import platform
import shlex
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from video_studio import __version__

# Semantic exit codes (documented in docs/CLI.md)
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_NOT_FOUND = 4
EXIT_CONFLICT = 5
EXIT_RATE_LIMITED = 6
EXIT_VALIDATION = 7
EXIT_SERVER = 8
EXIT_NETWORK = EXIT_SERVER
EXIT_TIMEOUT = 9
EXIT_INTERRUPTED = 130

EXIT_CODES_TABLE: tuple[tuple[int, str, str], ...] = (
    (EXIT_OK, "ok", "Command succeeded"),
    (EXIT_ERROR, "error", "Generic / unclassified failure"),
    (EXIT_USAGE, "usage", "Invalid CLI arguments, unknown command, or --no-input prompt refusal"),
    (EXIT_AUTH, "auth", "Authentication or authorization failure (HTTP 401/403 or missing credentials)"),
    (EXIT_NOT_FOUND, "not_found", "Resource not found (HTTP 404)"),
    (EXIT_CONFLICT, "conflict", "State conflict or idempotency mismatch (HTTP 409)"),
    (EXIT_RATE_LIMITED, "rate_limited", "Rate limit, concurrency limit, or quota exceeded (HTTP 429)"),
    (EXIT_VALIDATION, "validation", "Request validation failed (HTTP 422)"),
    (EXIT_SERVER, "server", "Server or network/connection error (HTTP 5xx or transport failure)"),
    (EXIT_TIMEOUT, "timeout", "Request or job wait timed out"),
    (EXIT_INTERRUPTED, "interrupted", "Interrupted by user (SIGINT / Ctrl-C)"),
)

_STATUS_TO_CODE: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    408: "timeout",
    409: "conflict",
    410: "gone",
    422: "validation_error",
    429: "rate_limited",
}

OUTPUT_FORMATS: tuple[str, ...] = ("table", "json", "jsonl")


class NoInputError(RuntimeError):
    """Raised when a command would prompt interactively while --no-input (or non-TTY stdin) is active."""

    code = "no_input"


@dataclass
class CliContext:
    json_mode: bool = False
    output_format: str = "table"
    no_input: bool = False
    explicit_no_input: bool = False
    quiet: bool = False
    url: str | None = None
    api_key: str | None = None
    idempotency_key: str | None = None
    timeout: float | None = None
    prog: str = "video-studio"


_CTX = CliContext()


def stdin_is_tty() -> bool:
    """True when standard input is connected to an interactive terminal."""
    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except Exception:
        return False


def current_context() -> CliContext:
    return _CTX


def _resolve_output_format(json_mode: bool, output_format: str | None) -> tuple[bool, str]:
    if output_format in OUTPUT_FORMATS:
        fmt = output_format
    else:
        fmt = "json" if json_mode else "table"
    if json_mode and output_format is None:
        fmt = "json"
    elif json_mode and fmt == "table":
        fmt = "json"
    return (fmt == "json"), fmt


def set_context(
    *,
    json_mode: bool = False,
    output_format: str | None = None,
    explicit_no_input: bool = False,
    quiet: bool = False,
    url: str | None = None,
    api_key: str | None = None,
    idempotency_key: str | None = None,
    timeout: float | None = None,
    prog: str = "video-studio",
) -> CliContext:
    global _CTX
    effective_json, effective_fmt = _resolve_output_format(bool(json_mode), output_format)
    _CTX = CliContext(
        json_mode=effective_json,
        output_format=effective_fmt,
        no_input=bool(explicit_no_input or not stdin_is_tty()),
        explicit_no_input=bool(explicit_no_input),
        quiet=bool(quiet),
        url=url,
        api_key=api_key,
        idempotency_key=idempotency_key,
        timeout=timeout,
        prog=prog,
    )
    return _CTX


def reset_context() -> CliContext:
    global _CTX
    _CTX = CliContext()
    return _CTX


def get_output_format(args: argparse.Namespace | None = None) -> str:
    """Return the active output format: 'table', 'json', or 'jsonl'."""
    if args is not None:
        if getattr(args, "json", False):
            return "json"
        fmt = getattr(args, "output_format", None)
        if fmt in OUTPUT_FORMATS:
            return fmt
    return _CTX.output_format


def is_json(args: argparse.Namespace | None = None) -> bool:
    return get_output_format(args) == "json"


def is_jsonl(args: argparse.Namespace | None = None) -> bool:
    return get_output_format(args) == "jsonl"


def is_machine_output(args: argparse.Namespace | None = None) -> bool:
    """True when `--json`, `--format json`, or `--format jsonl` is active."""
    return get_output_format(args) in ("json", "jsonl")


def is_quiet(args: argparse.Namespace | None = None) -> bool:
    if args is not None and getattr(args, "quiet", False):
        return True
    return _CTX.quiet


def is_no_input(args: argparse.Namespace | None = None) -> bool:
    if args is not None and getattr(args, "no_input", False):
        return True
    return _CTX.explicit_no_input or not stdin_is_tty()


def require_interactive(reason: str, *, args: argparse.Namespace | None = None) -> None:
    """Refuse interactive prompting when --no-input or non-TTY stdin is active."""
    if is_no_input(args):
        raise NoInputError(reason)


def emit_json(data: object) -> None:
    """Write exactly one machine-readable JSON document to stdout, with no wrapping or ANSI escapes."""
    sys.stdout.write(json.dumps(data, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def emit_jsonl_line(item: object) -> None:
    """Write a single JSON Lines record to stdout and flush immediately."""
    sys.stdout.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def emit_jsonl(data: object) -> None:
    """Write one JSON object per line for sequences, or a single JSON line for scalars/dicts."""
    if isinstance(data, list | tuple):
        for item in data:
            emit_jsonl_line(item)
        return
    emit_jsonl_line(data)


def emit_success(
    message: str,
    *,
    next_hint: str | None = None,
    args: argparse.Namespace | None = None,
) -> None:
    """Print a Whop-style `✓ <message>` line (with optional indented hint) in human mode."""
    if is_machine_output(args) or is_quiet(args):
        return
    from video_studio import cli_rails, cli_style

    color = cli_style.use_color(sys.stdout)
    sys.stdout.write(cli_rails.format_success(message, next_hint=next_hint, color=color) + "\n")
    sys.stdout.flush()


def emit_failure(message: str, *, next_hint: str | None = None) -> None:
    """Print a Whop-style `✗ <message>` line to stderr."""
    from video_studio import cli_rails, cli_style

    color = cli_style.use_color(sys.stderr)
    sys.stderr.write(cli_rails.format_failure(message, next_hint=next_hint, color=color) + "\n")
    sys.stderr.flush()


def emit(
    data: object,
    render_human: Callable[[], None] | None = None,
    *,
    args: argparse.Namespace | None = None,
    quiet_value: str | None = None,
) -> None:
    """Emit JSON under --json/--format json, JSONL under --format jsonl, minimal output under --quiet, or human."""
    fmt = get_output_format(args)
    if fmt == "json":
        emit_json(data)
        return
    if fmt == "jsonl":
        emit_jsonl(data)
        return
    if is_quiet(args):
        if quiet_value is not None:
            sys.stdout.write(f"{quiet_value}\n")
            sys.stdout.flush()
        return
    if render_human is not None:
        render_human()


def emit_table(
    rows: Sequence[Any],
    columns: Sequence[str],
    render_row: Callable[[Any], Sequence[str]],
    *,
    title: str | None = None,
    empty_message: str | None = None,
    args: argparse.Namespace | None = None,
    raw_data: object | None = None,
    id_key: str = "id",
    column_kwargs: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Emit a list/table as JSON (--json), JSONL (--format jsonl), IDs (--quiet), or a Rich Table."""
    fmt = get_output_format(args)
    if fmt == "json":
        emit_json(raw_data if raw_data is not None else list(rows))
        return
    if fmt == "jsonl":
        emit_jsonl(raw_data if raw_data is not None else list(rows))
        return
    if is_quiet(args):
        for row in rows:
            if isinstance(row, dict):
                val = row.get(id_key) or row.get("name")
                if val is not None:
                    sys.stdout.write(f"{val}\n")
        sys.stdout.flush()
        return

    from rich.table import Table

    from video_studio import cli

    console = cli._console()
    if not rows and empty_message is not None:
        console.print(empty_message)
        return
    table = Table(title=title)
    col_opts = column_kwargs or {}
    for col in columns:
        table.add_column(col, **col_opts.get(col, {}))
    for row in rows:
        table.add_row(*render_row(row))
    console.print(table)


def status_print(message: str, *, args: argparse.Namespace | None = None) -> None:
    """Print human progress/info only when neither machine output nor --quiet is active."""
    if is_machine_output(args) or is_quiet(args):
        return
    from video_studio import cli

    cli._console().print(message)


def _is_timeout_exc(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    name = type(exc).__name__
    if "Timeout" in name:
        return True
    if getattr(exc, "code", None) == "timeout":
        return True
    return False


def _is_transport_exc(exc: BaseException) -> bool:
    try:
        import httpx

        return isinstance(exc, httpx.TransportError)
    except Exception:
        return False


def _is_httpx_exc(exc: BaseException) -> bool:
    try:
        import httpx

        return isinstance(exc, httpx.HTTPError)
    except Exception:
        return False


def _exc_status(exc: BaseException, status: int | None = None) -> int | None:
    if status is not None:
        return status
    st = getattr(exc, "status", None)
    if st is not None:
        return st
    resp = getattr(exc, "response", None)
    return getattr(resp, "status_code", None)


def exit_code_for_error(exc: BaseException, *, status: int | None = None) -> int:
    """Map an exception (or HTTP status) to the documented semantic CLI exit code."""
    if isinstance(exc, KeyboardInterrupt):
        return EXIT_INTERRUPTED
    if isinstance(exc, NoInputError):
        return EXIT_USAGE
    if _is_timeout_exc(exc):
        return EXIT_TIMEOUT

    st = _exc_status(exc, status)
    code = getattr(exc, "code", None)
    if st in (401, 403):
        return EXIT_AUTH
    if st == 404:
        return EXIT_NOT_FOUND
    if st == 409:
        return EXIT_CONFLICT
    if st == 429:
        return EXIT_RATE_LIMITED
    if st == 422:
        return EXIT_VALIDATION
    if st is not None and 500 <= st <= 599:
        return EXIT_SERVER
    if st == 408:
        return EXIT_TIMEOUT

    if code in ("not_logged_in", "unauthorized", "forbidden"):
        return EXIT_AUTH
    if code == "not_found":
        return EXIT_NOT_FOUND
    if code == "conflict":
        return EXIT_CONFLICT
    if code == "rate_limited":
        return EXIT_RATE_LIMITED
    if code == "validation_error":
        return EXIT_VALIDATION
    if code in ("server_error", "network_error"):
        return EXIT_SERVER
    if code == "timeout":
        return EXIT_TIMEOUT
    if code == "usage_error":
        return EXIT_USAGE

    if _is_httpx_exc(exc):
        return EXIT_SERVER

    # PublishError duck-typing (youtube.py)
    kind = getattr(exc, "kind", None)
    if kind == "auth":
        return EXIT_AUTH
    if kind == "quota":
        return EXIT_RATE_LIMITED

    return EXIT_ERROR


_EXIT_CODE_TO_CATEGORY: dict[int, str] = {
    EXIT_ERROR: "error",
    EXIT_USAGE: "usage",
    EXIT_AUTH: "auth",
    EXIT_NOT_FOUND: "not_found",
    EXIT_CONFLICT: "conflict",
    EXIT_RATE_LIMITED: "rate_limited",
    EXIT_VALIDATION: "validation",
    EXIT_SERVER: "server",
    EXIT_TIMEOUT: "timeout",
    EXIT_INTERRUPTED: "interrupted",
}


def error_category_for(exit_code: int, code: str) -> str:
    """Map semantic exit code and machine error code to a Whop-style error category."""
    if exit_code == EXIT_SERVER and code == "network_error":
        return "network"
    return _EXIT_CODE_TO_CATEGORY.get(exit_code, "error")


def error_payload(
    exc: BaseException,
    *,
    code: str | None = None,
    status: int | None = None,
    retryable: bool | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Build the structured JSON error object for stderr under `--format json|jsonl` / `--json`.

    Top-level Whop-style fields: `code`, `message`, `retryable`, `category`, `exitCode`, plus
    `status` and `request_id` (and the backward-compatible nested `error` envelope).
    """
    st = _exc_status(exc, status)
    req_id = request_id if request_id is not None else getattr(exc, "request_id", None)
    resolved_req_id = req_id if isinstance(req_id, str) else None

    resolved_code = code or getattr(exc, "code", None)
    if not isinstance(resolved_code, str) or not resolved_code:
        if _is_timeout_exc(exc):
            resolved_code = "timeout"
        elif st is not None and st in _STATUS_TO_CODE:
            resolved_code = _STATUS_TO_CODE[st]
        elif st is not None and 500 <= st <= 599:
            resolved_code = "server_error"
        elif _is_transport_exc(exc) or _is_httpx_exc(exc):
            resolved_code = "network_error"
        elif isinstance(exc, NoInputError):
            resolved_code = "no_input"
        else:
            resolved_code = "error"

    if retryable is not None:
        resolved_retryable = bool(retryable)
    elif hasattr(exc, "retryable") and isinstance(exc.retryable, bool):
        resolved_retryable = exc.retryable
    elif _is_timeout_exc(exc) or _is_transport_exc(exc) or (_is_httpx_exc(exc) and st is None):
        resolved_retryable = True
    elif resolved_code in ("timeout", "network_error"):
        resolved_retryable = True
    elif st is not None and (st in (408, 429) or 500 <= st <= 599):
        resolved_retryable = True
    else:
        resolved_retryable = False

    rc = exit_code_for_error(exc, status=st)
    category = error_category_for(rc, resolved_code)
    message = str(exc) or type(exc).__name__
    inner = {
        "code": resolved_code,
        "message": message,
        "status": st,
        "retryable": resolved_retryable,
        "request_id": resolved_req_id,
        "category": category,
        "exitCode": rc,
    }
    return {
        "code": resolved_code,
        "message": message,
        "retryable": resolved_retryable,
        "category": category,
        "exitCode": rc,
        "status": st,
        "request_id": resolved_req_id,
        "error": inner,
    }


def emit_error(
    exc: BaseException,
    *,
    args: argparse.Namespace | None = None,
    json_mode: bool | None = None,
    code: str | None = None,
    status: int | None = None,
    retryable: bool | None = None,
    request_id: str | None = None,
) -> int:
    """Print an error to stderr (JSON under --json/--format json|jsonl, `✗ ...` otherwise) and return exit code."""
    use_json = is_machine_output(args) if json_mode is None else json_mode
    payload = error_payload(exc, code=code, status=status, retryable=retryable, request_id=request_id)
    rc = int(payload["exitCode"])
    if use_json:
        sys.stderr.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    else:
        message = str(exc) or type(exc).__name__
        emit_failure(f"error: {message}")
    return rc


def emit_usage_error(message: str, *, json_mode: bool = False) -> None:
    """Emit a usage error to stderr (JSON when --json/--format json|jsonl, `✗ ...` otherwise) without exiting."""
    if json_mode:
        inner = {
            "code": "usage_error",
            "message": message,
            "status": None,
            "retryable": False,
            "request_id": None,
            "category": "usage",
            "exitCode": EXIT_USAGE,
        }
        payload = {
            "code": "usage_error",
            "message": message,
            "retryable": False,
            "category": "usage",
            "exitCode": EXIT_USAGE,
            "status": None,
            "request_id": None,
            "error": inner,
        }
        sys.stderr.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    else:
        emit_failure(f"{current_context().prog}: error: {message}")


# ---------- `video-studio version` & `video-studio completion` ----------


def _version_cmd(args: argparse.Namespace) -> int:
    payload = {
        "name": current_context().prog,
        "version": __version__,
        "python": platform.python_version(),
    }
    if is_json(args):
        emit_json(payload)
        return EXIT_OK
    if is_jsonl(args):
        emit_jsonl_line(payload)
        return EXIT_OK
    if is_quiet(args):
        sys.stdout.write(f"{__version__}\n")
        sys.stdout.flush()
        return EXIT_OK
    sys.stdout.write(f"{current_context().prog} {__version__}\n")
    sys.stdout.flush()
    return EXIT_OK


def _collect_parser_spec(
    parser: argparse.ArgumentParser,
) -> tuple[list[str], dict[str, tuple[str, list[str], dict[str, list[str]]]]]:
    """Introspect the root parser for shell completion: (root_flags, {cmd: (help, flags, {subcmd: subflags})})."""
    root_flags: list[str] = []
    commands: dict[str, tuple[str, list[str], dict[str, list[str]]]] = {}

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            help_map = {ca.dest: (ca.help or "") for ca in action._choices_actions}
            for cmd_name, subparser in action.choices.items():
                cmd_flags: list[str] = []
                subcmds: dict[str, list[str]] = {}
                for sub_action in subparser._actions:
                    if isinstance(sub_action, argparse._SubParsersAction):
                        for sub_name, leaf in sub_action.choices.items():
                            leaf_flags: list[str] = []
                            for leaf_action in leaf._actions:
                                if leaf_action.help is not argparse.SUPPRESS:
                                    leaf_flags.extend(leaf_action.option_strings)
                            subcmds[sub_name] = sorted(set(leaf_flags))
                    elif sub_action.help is not argparse.SUPPRESS:
                        cmd_flags.extend(sub_action.option_strings)
                commands[cmd_name] = (help_map.get(cmd_name, ""), sorted(set(cmd_flags)), subcmds)
        elif action.help is not argparse.SUPPRESS:
            root_flags.extend(action.option_strings)

    return sorted(set(root_flags)), commands


def _bash_completion(root_flags: list[str], commands: dict[str, tuple[str, list[str], dict[str, list[str]]]]) -> str:
    cmd_names = " ".join(sorted(commands))
    root_opts = " ".join(root_flags)
    cases: list[str] = []
    for name in sorted(commands):
        _help, flags, subcmds = commands[name]
        words = " ".join(sorted(subcmds) + flags)
        if subcmds:
            sub_cases = []
            for sname in sorted(subcmds):
                sflags = " ".join(subcmds[sname])
                sub_cases.append(f'                {sname}) COMPREPLY=( $(compgen -W "{sflags}" -- "$cur") ) ;;')
            sub_block = "\n".join(sub_cases)
            cases.append(
                f"        {name})\n"
                f"            if [[ $COMP_CWORD -eq $((cmd_idx + 1)) ]]; then\n"
                f'                COMPREPLY=( $(compgen -W "{words}" -- "$cur") )\n'
                f"            else\n"
                f'                case "${{COMP_WORDS[$((cmd_idx + 1))]}}" in\n'
                f"{sub_block}\n"
                f"                esac\n"
                f"            fi\n"
                f"            ;;"
            )
        else:
            cases.append(f'        {name}) COMPREPLY=( $(compgen -W "{words}" -- "$cur") ) ;;')
    case_block = "\n".join(cases)
    return (
        "# bash completion for video-studio\n"
        "_video_studio_completions() {\n"
        '    local cur="${COMP_WORDS[COMP_CWORD]}"\n'
        '    local cmd=""\n'
        "    local cmd_idx=0\n"
        "    local i\n"
        "    for ((i = 1; i < COMP_CWORD; i++)); do\n"
        '        case "${COMP_WORDS[i]}" in\n'
        "            --url|--api-key|--idempotency-key|--timeout|--format) ((i++)) ;;\n"
        "            -*) ;;\n"
        '            *) cmd="${COMP_WORDS[i]}"; cmd_idx=$i; break ;;\n'
        "        esac\n"
        "    done\n"
        '    if [[ -z "$cmd" ]]; then\n'
        '        if [[ "$cur" == -* ]]; then\n'
        f'            COMPREPLY=( $(compgen -W "{root_opts}" -- "$cur") )\n'
        "        else\n"
        f'            COMPREPLY=( $(compgen -W "{cmd_names}" -- "$cur") )\n'
        "        fi\n"
        "        return\n"
        "    fi\n"
        '    case "$cmd" in\n'
        f"{case_block}\n"
        "    esac\n"
        "}\n"
        "complete -F _video_studio_completions video-studio\n"
    )


def _zsh_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "'\\''").replace(":", "\\:")


def _zsh_completion(root_flags: list[str], commands: dict[str, tuple[str, list[str], dict[str, list[str]]]]) -> str:
    cmd_entries = []
    for name in sorted(commands):
        help_text = _zsh_escape(commands[name][0] or name)
        cmd_entries.append(f"        '{name}:{help_text}'")
    cmd_block = "\n".join(cmd_entries)
    root_args = "\n".join(f"        '{f}'" for f in root_flags)

    sub_cases: list[str] = []
    for name in sorted(commands):
        _help, flags, subcmds = commands[name]
        parts = sorted(subcmds) + flags
        quoted = " ".join(shlex.quote(p) for p in parts)
        sub_cases.append(f"            {name}) compadd -- {quoted} ;;")
    sub_block = "\n".join(sub_cases)

    return (
        "#compdef video-studio\n"
        "_video_studio() {\n"
        "    local -a commands\n"
        "    commands=(\n"
        f"{cmd_block}\n"
        "    )\n"
        "    _arguments -C \\\n"
        f"{root_args} \\\n"
        "        '1:command:->cmd' \\\n"
        "        '*::arg:->args'\n"
        "    case $state in\n"
        "        cmd)\n"
        "            _describe -t commands 'video-studio commands' commands\n"
        "            ;;\n"
        "        args)\n"
        "            case $words[1] in\n"
        f"{sub_block}\n"
        "            esac\n"
        "            ;;\n"
        "    esac\n"
        "}\n"
        "compdef _video_studio video-studio\n"
    )


def _fish_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'")


def _fish_completion(root_flags: list[str], commands: dict[str, tuple[str, list[str], dict[str, list[str]]]]) -> str:
    lines = ["# fish completion for video-studio"]
    for flag in root_flags:
        if flag.startswith("--"):
            lines.append(f"complete -c video-studio -n '__fish_use_subcommand' -l {shlex.quote(flag[2:])}")
        elif flag.startswith("-") and len(flag) == 2:
            lines.append(f"complete -c video-studio -n '__fish_use_subcommand' -s {shlex.quote(flag[1:])}")
    for name in sorted(commands):
        help_text, flags, subcmds = commands[name]
        desc = _fish_escape(help_text or name)
        lines.append(f"complete -c video-studio -n '__fish_use_subcommand' -a {shlex.quote(name)} -d '{desc}'")
        for flag in flags:
            if flag.startswith("--"):
                lines.append(
                    f"complete -c video-studio -n '__fish_seen_subcommand_from {name}' -l {shlex.quote(flag[2:])}"
                )
        for sub_name in sorted(subcmds):
            lines.append(f"complete -c video-studio -n '__fish_seen_subcommand_from {name}' -a {shlex.quote(sub_name)}")
            for sflag in subcmds[sub_name]:
                if sflag.startswith("--"):
                    lines.append(
                        f"complete -c video-studio -n '__fish_seen_subcommand_from {sub_name}' "
                        f"-l {shlex.quote(sflag[2:])}"
                    )
    return "\n".join(lines) + "\n"


def generate_completion(shell: str, parser: argparse.ArgumentParser | None = None) -> str:
    if parser is None:
        from video_studio import cli

        parser = cli.build_parser()
    root_flags, commands = _collect_parser_spec(parser)
    generators = {"bash": _bash_completion, "zsh": _zsh_completion, "fish": _fish_completion}
    if shell not in generators:
        raise ValueError(f"unsupported shell: {shell}")
    script = generators[shell](root_flags, commands)
    return script.replace("video-studio", parser.prog) if parser.prog in ("aividio", "vidmation") else script


def _completion_cmd(args: argparse.Namespace) -> int:
    from video_studio import cli

    script = generate_completion(args.shell, parser=cli.build_parser(prog=current_context().prog))
    if is_json(args):
        emit_json({"shell": args.shell, "script": script})
        return EXIT_OK
    sys.stdout.write(script)
    sys.stdout.flush()
    return EXIT_OK


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("version", help="Show CLI version (use --json for machine output)")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON")
    p.set_defaults(func=_version_cmd)

    p = sub.add_parser("completion", help="Print shell completion script for bash, zsh or fish")
    p.add_argument("shell", choices=("bash", "zsh", "fish"), help="target shell")
    p.set_defaults(func=_completion_cmd)
