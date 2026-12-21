"""Interactive shell for the AIVidio / FilmFusion CLI.

Typing ``aividio`` or ``filmfusion`` with no arguments on a TTY drops into this
REPL instead of requiring inline flags.  You can type full command lines
(``production doctor``), browse a numbered menu (``menu``), let the shell prompt
for required arguments interactively, and use ``help <command>``.

Note: typer vendors its own click (``typer._click`` / ``typer.core``), so the
command tree and exception handling here go through typer's classes, with the
standalone ``click`` package used only for prompting helpers.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

import typer.core

from aividio.cli.theme import ACCENT, LOGO, console

if TYPE_CHECKING:
    from typer import Typer

BUILTIN_COMMANDS = ("help", "exit", "quit", "q", "clear", "menu")

HISTORY_PATH = Path.home() / ".aividio_history"
HISTORY_LIMIT = 1000

_NO_SHELL_ENV = "AIVIDIO_NO_SHELL"
_KNOWN_PROGS = {"aividio", "filmfusion"}

# typer vendors its own click — its ClickException family is a different class
# tree than the standalone ``click`` package's.
try:
    from typer._click import exceptions as _typer_click_exc  # noqa: PLC0415
    from typer._click.core import Abort as _typer_abort  # type: ignore[attr-defined]  # noqa: PLC0415

    _CLICK_ERRORS: tuple[type[Exception], ...] = (
        _typer_click_exc.ClickException,
        _typer_abort,
        click.ClickException,
        click.Abort,
    )
except ImportError:  # pragma: no cover — future typer without vendored click
    _CLICK_ERRORS = (click.ClickException, click.Abort)


def should_enter_shell() -> bool:
    """True when a bare invocation should drop into the interactive shell."""
    if os.environ.get(_NO_SHELL_ENV) == "1":
        return False
    return sys.stdin.isatty() and sys.stdout.isatty()


def detect_prog_name() -> str:
    """Return the invoked program name (``aividio`` / ``filmfusion``), else ``aividio``."""
    name = Path(sys.argv[0]).name
    return name if name in _KNOWN_PROGS else "aividio"


def parse_line(line: str) -> list[str]:
    """Split a shell line into argv, honouring quotes."""
    return shlex.split(line)


# ---------------------------------------------------------------------------
# Command-tree discovery
# ---------------------------------------------------------------------------


def get_root_group(app: Typer) -> typer.core.TyperGroup:
    """Return the underlying TyperGroup for a Typer app."""
    from typer.main import get_command

    group = get_command(app)
    if not isinstance(group, typer.core.TyperGroup):
        raise TypeError(f"aividio CLI root is a {type(group).__name__}, not a TyperGroup")
    return group


def _is_group(cmd: Any) -> bool:
    return isinstance(cmd, typer.core.TyperGroup)


def _plain(rich_text: str | None) -> str:
    """Strip rich markup tags from help text."""
    if not rich_text:
        return ""
    return re.sub(r"\[[^\]]*\]", "", rich_text).strip()


def _short_help(cmd: Any) -> str:
    text = _plain(getattr(cmd, "short_help", None) or getattr(cmd, "help", None))
    return text.lstrip("▶ ").strip()


def list_items(group: typer.core.TyperGroup) -> list[tuple[str, Any]]:
    """Return ``(name, command)`` items of a group in stable order."""
    return sorted(group.commands.items())


def flat_command_paths(group: typer.core.TyperGroup) -> list[str]:
    """Every reachable command path (up to ``group sub``) for tab completion."""
    paths: list[str] = []
    for name, cmd in list_items(group):
        paths.append(name)
        if _is_group(cmd):
            paths.extend(f"{name} {sub}" for sub in cmd.commands)
    return paths


# ---------------------------------------------------------------------------
# Interactive argument prompting
# ---------------------------------------------------------------------------


def prompt_command_args(cmd: Any, path: list[str]) -> list[str]:
    """Build the argv for *cmd* by prompting for its required params.

    Options with defaults are left to click/typer defaults; only required
    arguments and required options without defaults are asked for.
    """
    argv = list(path)
    for param in cmd.params:
        if isinstance(param, typer.core.TyperArgument):
            if param.required and param.default is None:
                answer = _ask(param.name, param.help)
                if param.nargs == -1 or param.multiple:
                    argv.extend(shlex.split(answer))
                elif answer:
                    argv.append(answer)
        elif isinstance(param, typer.core.TyperOption):
            if param.required and param.default is None:
                flag = param.opts[-1]
                if param.is_flag:
                    if _confirm(param.name, param.help):
                        argv.append(flag)
                else:
                    answer = _ask(param.name, param.help)
                    if answer:
                        argv.extend([flag, answer])
    return argv


def _ask(name: str | None, help_text: str | None) -> str:
    """Prompt for a free-text value (plain text — click doesn't render markup)."""
    label = name or "value"
    suffix = f" — {_plain(help_text)}" if help_text else ""
    return click.prompt(f"{label}{suffix}", default="")


def _confirm(name: str | None, help_text: str | None) -> bool:
    """Prompt yes/no for a boolean flag."""
    label = name or "value"
    suffix = f" — {_plain(help_text)}" if help_text else ""
    return click.confirm(f"enable {label}{suffix}?", default=False)


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def dispatch(app: Typer, argv: list[str], prog_name: str) -> None:
    """Run one command line through the Typer app without exiting the process."""
    try:
        app(args=argv, prog_name=prog_name, standalone_mode=False)
    except SystemExit as exc:
        if exc.code not in (0, None):
            console.print(f"[warn]command exited with code {exc.code}[/warn]")
    except (EOFError, KeyboardInterrupt):
        console.print("[warn]Aborted.[/warn]")
    except _CLICK_ERRORS as exc:
        if type(exc).__name__ == "Abort":
            console.print("[warn]Aborted.[/warn]")
        else:
            format_message = getattr(exc, "format_message", None)
            message = format_message() if format_message else str(exc)
            console.print(f"[error]{message}[/error]")


# ---------------------------------------------------------------------------
# Menus
# ---------------------------------------------------------------------------


def _print_menu(group: typer.core.TyperGroup) -> None:
    items = list_items(group)
    console.print()
    for idx, (name, cmd) in enumerate(items, start=1):
        desc = _short_help(cmd)
        marker = "[muted]▸[/muted]" if _is_group(cmd) else "[accent]▶[/accent]"
        console.print(f"  [{ACCENT}]{idx}.[/{ACCENT}] {marker} [bold]{name}[/bold]"
                      + (f"  [muted]{desc}[/muted]" if desc else ""))
    console.print()


def _choose_from_menu(group: typer.core.TyperGroup) -> tuple[str, Any] | None:
    """Show a numbered menu and return the selected ``(name, command)``."""
    items = list_items(group)
    _print_menu(group)
    answer = click.prompt(
        "pick a number or command (back/menu/help/exit)", default=""
    ).strip()
    if answer.isdigit() and 1 <= int(answer) <= len(items):
        return items[int(answer) - 1]
    for name, cmd in items:
        if answer == name:
            return name, cmd
    return None


def browse_menu(app: Typer, prog_name: str) -> None:
    """Interactive menu walker: drill groups, run commands, prompt for args."""
    root = get_root_group(app)
    path: list[str] = []
    group: typer.core.TyperGroup = root
    while True:
        console.print(f"[muted]menu:[/muted] [bold]{prog_name}[/bold]" + "".join(f" {p}" for p in path))
        choice = _choose_from_menu(group)
        if choice is None:
            console.print("[warn]Unknown selection — try a number, a name, or 'back'.[/warn]")
            continue
        name, cmd = choice
        if _is_group(cmd):
            if not cmd.commands:
                console.print(f"[warn]{name} has no subcommands.[/warn]")
                continue
            path.append(name)
            group = cmd
            continue
        # Leaf command: prompt for required args interactively, then run.
        argv = prompt_command_args(cmd, [*path, name])
        console.print(f"[muted]$ {' '.join(argv)}[/muted]")
        dispatch(app, argv, prog_name)
        return


# ---------------------------------------------------------------------------
# Shell loop
# ---------------------------------------------------------------------------


def _show_help(app: Typer, prog_name: str, argv: list[str]) -> None:
    """Show global or per-command help."""
    if len(argv) > 1:
        dispatch(app, [*argv[1:], "--help"], prog_name)
    else:
        dispatch(app, ["--help"], prog_name)


def _setup_readline(root: typer.core.TyperGroup) -> None:
    """Configure history + tab completion (no-op if readline is unavailable)."""
    try:
        import readline  # noqa: PLC0415
    except ImportError:
        return

    try:
        readline.set_history_length(HISTORY_LIMIT)
        if HISTORY_PATH.is_file():
            readline.read_history_file(str(HISTORY_PATH))
    except OSError:
        pass

    def _completer(text: str, state: int) -> str | None:
        options = [c for c in (*BUILTIN_COMMANDS, *flat_command_paths(root)) if c.startswith(text)]
        return options[state] if state < len(options) else None

    readline.set_completer(_completer)
    readline.parse_and_bind("tab: complete")


def _save_history() -> None:
    """Persist the readline history (never let failures break the shell)."""
    try:
        import readline  # noqa: PLC0415

        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        if hasattr(readline, "append_history_file"):
            readline.append_history_file(HISTORY_LIMIT, str(HISTORY_PATH))
    except Exception:  # pragma: no cover — best effort only
        pass


def _print_welcome(app: Typer, prog_name: str) -> None:
    """State-of-the-art welcome: logo, command overview, kbd hints."""
    from aividio.cli.theme import header, kbd, styled_table

    console.print(LOGO)
    console.print()
    console.print(header(
        f"{prog_name} interactive shell",
        "Type full commands, browse with 'menu', or ask the shell for missing flags.",
    ))
    console.print()

    table = styled_table("Commands")
    table.add_column("Group", style="bold", no_wrap=True)
    table.add_column("What it does", style="dim")
    table.add_column("Sub", justify="right", style=ACCENT)
    root = get_root_group(app)
    for name, cmd in list_items(root):
        sub_count = len(cmd.commands) if _is_group(cmd) else 0
        table.add_row(name, _short_help(cmd), str(sub_count) if sub_count else "·")
    console.print(table)
    console.print()

    console.print(
        f"  {kbd('menu')} browse commands   {kbd('help <cmd>')} usage   "
        f"{kbd('exit')} quit   {kbd('Tab')} complete"
    )
    console.print()


def run_shell(app: Typer, prog_name: str | None = None) -> None:
    """Main REPL loop: parse, dispatch, loop until exit/EOF."""
    prog_name = prog_name or detect_prog_name()

    root = get_root_group(app)
    _print_welcome(app, prog_name)
    if sys.stdin.isatty():
        _setup_readline(root)
    try:
        while True:
            try:
                line = click.prompt(
                    f"{prog_name} ▸", default="", prompt_suffix=" "
                ).strip()
            except (EOFError, KeyboardInterrupt):
                console.print()
                break

            if not line:
                console.print("[muted]Empty command — 'menu' to browse, 'help' for commands.[/muted]")
                continue

            argv = parse_line(line)
            if not argv:
                continue

            command = argv[0].lower()
            if command in ("exit", "quit", "q"):
                break
            if command == "clear":
                console.clear()
                continue
            if command == "menu":
                browse_menu(app, prog_name)
                continue
            if command in ("help", "?"):
                _show_help(app, prog_name, argv)
                continue
            dispatch(app, argv, prog_name)
    finally:
        _save_history()
    console.print("[muted]bye[/muted]")


def shell_command() -> None:
    """Entry point for the ``shell`` subcommand (forces the REPL even non-TTY)."""
    from aividio.cli.app import app

    run_shell(app, prog_name=detect_prog_name())


__all__ = [
    "run_shell",
    "shell_command",
    "should_enter_shell",
    "detect_prog_name",
    "dispatch",
    "parse_line",
    "flat_command_paths",
    "prompt_command_args",
    "browse_menu",
    "get_root_group",
    "list_items",
]
