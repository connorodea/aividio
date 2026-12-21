"""Clack/Whop-style interactive terminal rails for TTY flows in `video-studio`.

Glyph vocabulary (mirrors Whop CLI / Clack):
- `│`  spacer / rail continuation
- `◆`  active prompt
- `◇`  completed step
- `●`  info / link / selected radio option
- `○`  unselected radio option
- `↑/↓ to navigate • Enter: confirm`  radio picker hint
- `└`  end of rail block
- `✓ <result>`  final success line (optionally followed by an indented next-step hint)
- `✗ <error>`   failure line (written to stderr)

Interactive rails are ONLY rendered when attached to an interactive TTY and neither `--json` / `--format json|jsonl`,
`--no-input`, nor `--quiet` is active. Respects `NO_COLOR` and `--no-color`.
"""

from __future__ import annotations

import argparse
import getpass
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TextIO

from video_studio.cli_style import _BOLD, _CYAN, _DIM, _GREEN, _RED, style, use_color

RAIL = "│"
ACTIVE = "◆"
DONE = "◇"
BULLET_ON = "●"
BULLET_OFF = "○"
END = "└"
SUCCESS_MARK = "✓"
FAILURE_MARK = "✗"
NAV_HINT = "↑/↓ to navigate • Enter: confirm"
SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


@dataclass(frozen=True)
class RadioOption:
    value: str
    label: str
    hint: str = ""


def _stream_is_tty(stream: TextIO | None) -> bool:
    if stream is None:
        return False
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def is_interactive_tty(
    args: argparse.Namespace | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> bool:
    """True only when stdin and stdout are TTYs and no machine/quiet/no-input flag is active."""
    from video_studio import cli_output

    if cli_output.is_machine_output(args) or cli_output.is_quiet(args):
        return False
    if args is not None and getattr(args, "no_input", False):
        return False
    if cli_output.current_context().explicit_no_input:
        return False
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    return _stream_is_tty(in_stream) and _stream_is_tty(out_stream)


def format_success(message: str, *, next_hint: str | None = None, color: bool = False) -> str:
    """Format a Whop-style `✓ <result>` line with optional indented next-step hint."""
    mark = style(SUCCESS_MARK, _GREEN, _BOLD, enabled=color)
    lines = [f"{mark} {message}"]
    if next_hint:
        lines.append(f"  {style(next_hint, _DIM, enabled=color)}")
    return "\n".join(lines)


def format_failure(message: str, *, next_hint: str | None = None, color: bool = False) -> str:
    """Format a Whop-style `✗ <error>` line with optional indented next-step hint."""
    mark = style(FAILURE_MARK, _RED, _BOLD, enabled=color)
    lines = [f"{mark} {message}"]
    if next_hint:
        lines.append(f"  {style(next_hint, _DIM, enabled=color)}")
    return "\n".join(lines)


def _read_raw_key(stdin: TextIO) -> str:
    """Read a single keypress (`up`, `down`, `enter`, `ctrl_c`, or raw char) from a POSIX TTY."""
    try:
        import os
        import select
        import termios
        import tty
    except ImportError:
        line = stdin.readline()
        return "enter" if not line or line.strip() == "" else line.strip()

    fd = stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        # Keep keys typed while the menu was drawing; TCSAFLUSH drops rapid Enter/arrow input.
        tty.setraw(fd, when=termios.TCSANOW)
        ch = os.read(fd, 1).decode("utf-8", errors="replace")
        if ch in ("\r", "\n"):
            return "enter"
        if ch in ("\x03", "\x04", ""):
            raise KeyboardInterrupt
        if ch == "\x1b":
            seq = b""
            for _ in range(2):
                if not select.select([fd], [], [], 0.08)[0]:
                    return "esc"
                seq += os.read(fd, 1)
            if seq == b"[A":
                return "up"
            if seq == b"[B":
                return "down"
            return "esc"
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


class RailSession:
    """Stateful clack/Whop-style rail writer for an interactive terminal session."""

    def __init__(
        self,
        stream: TextIO | None = None,
        *,
        err_stream: TextIO | None = None,
        stdin: TextIO | None = None,
        color: bool | None = None,
    ) -> None:
        self.stream: TextIO = sys.stdout if stream is None else stream
        self.err_stream: TextIO = sys.stderr if err_stream is None else err_stream
        self.stdin: TextIO = sys.stdin if stdin is None else stdin
        self.color: bool = use_color(self.stream, color=color)
        self.err_color: bool = use_color(self.err_stream, color=color)

    def _write(self, line: str) -> None:
        self.stream.write(line + "\n")
        self.stream.flush()

    def _rail(self) -> str:
        return style(RAIL, _DIM, enabled=self.color)

    def spacer(self) -> None:
        """Emit a single vertical rail spacer (`│`)."""
        self._write(self._rail())

    def prompt_header(self, title: str) -> None:
        """Emit an active prompt header (`◆  <title>`)."""
        glyph = style(ACTIVE, _CYAN, enabled=self.color)
        self._write(f"{glyph}  {style(title, _BOLD, enabled=self.color)}")

    def step(self, title: str, detail: str | None = None) -> None:
        """Emit a completed step (`◇  <title>`) with an optional rail detail line."""
        glyph = style(DONE, _GREEN, enabled=self.color)
        self._write(f"{glyph}  {title}")
        if detail:
            for part in detail.splitlines():
                self._write(f"{self._rail()}  {style(part, _DIM, enabled=self.color)}")

    def info(self, title: str, detail: str | None = None) -> None:
        """Emit an info/link callout (`●  <title>`) with an optional rail detail line."""
        glyph = style(BULLET_ON, _CYAN, enabled=self.color)
        self._write(f"{glyph}  {title}")
        if detail:
            for part in detail.splitlines():
                self._write(f"{self._rail()}  {detail_line(part, color=self.color)}")

    def end(self, message: str | None = None) -> None:
        """Close the rail block (`└`)."""
        glyph = style(END, _DIM, enabled=self.color)
        if message:
            self._write(f"{glyph}  {message}")
        else:
            self._write(glyph)

    def success(self, message: str, *, next_hint: str | None = None, leading_blank: bool = True) -> None:
        """Emit the final `✓ <result>` line and optional indented next-step hint."""
        if leading_blank:
            self.stream.write("\n")
        self._write(format_success(message, next_hint=next_hint, color=self.color))

    def failure(self, message: str, *, next_hint: str | None = None) -> None:
        """Emit a `✗ <error>` line to stderr."""
        self.err_stream.write(format_failure(message, next_hint=next_hint, color=self.err_color) + "\n")
        self.err_stream.flush()

    def render_radio_lines(
        self,
        title: str,
        options: Sequence[RadioOption],
        selected_idx: int = 0,
    ) -> list[str]:
        """Build the lines for a live clack-style radio picker state."""
        rail = self._rail()
        lines = [
            rail,
            f"{style(ACTIVE, _CYAN, enabled=self.color)}  {style(title, _BOLD, enabled=self.color)}",
        ]
        for idx, opt in enumerate(options):
            is_sel = idx == selected_idx
            bullet = (
                style(BULLET_ON, _GREEN, enabled=self.color) if is_sel else style(BULLET_OFF, _DIM, enabled=self.color)
            )
            label = style(opt.label, _BOLD, enabled=self.color) if is_sel else opt.label
            hint = f" ({style(opt.hint, _DIM, enabled=self.color)})" if opt.hint else ""
            lines.append(f"{rail}  {bullet} {label}{hint}")
        lines.append(f"{rail}  {style(NAV_HINT, _DIM, enabled=self.color)}")
        lines.append(style(END, _DIM, enabled=self.color))
        return lines

    def select(
        self,
        title: str,
        options: Sequence[RadioOption],
        *,
        default: int = 0,
        read_key: Callable[[], str] | None = None,
    ) -> str:
        """Interactive radio selection on TTY; renders live picker and finalizes with `◇` + chosen label."""
        if not options:
            raise ValueError("select() requires at least one option")
        idx = max(0, min(default, len(options) - 1))
        key_reader = read_key or (lambda: _read_raw_key(self.stdin))

        def _draw(first: bool) -> int:
            block = self.render_radio_lines(title, options, idx)
            if not first and self.color:
                self.stream.write(f"\x1b[{len(block)}A\x1b[J")
            self.stream.write("\n".join(block) + "\n")
            self.stream.flush()
            return len(block)

        lines_written = _draw(first=True)
        while True:
            key = key_reader()
            if key in ("up", "k"):
                idx = (idx - 1) % len(options)
                lines_written = _draw(first=False)
            elif key in ("down", "j"):
                idx = (idx + 1) % len(options)
                lines_written = _draw(first=False)
            elif key in ("enter", " ", ""):
                break
            elif key == "esc":
                raise KeyboardInterrupt

        chosen = options[idx]
        if self.color and lines_written > 0:
            self.stream.write(f"\x1b[{lines_written}A\x1b[J")
        self.spacer()
        self.step(title, chosen.label)
        return chosen.value

    def text(
        self,
        title: str,
        *,
        default: str = "",
        secret: bool = False,
        prompt_fn: Callable[[str], str] | None = None,
    ) -> str:
        """Interactive rail text or secret prompt (`◆` active -> `◇` completed)."""
        self.spacer()
        self.prompt_header(title)
        suffix = f" [{default}]" if default and not secret else ""
        prompt = f"{self._rail()}  {suffix.lstrip()}: " if suffix else f"{self._rail()}  "
        if prompt_fn is not None:
            raw = prompt_fn(prompt)
        elif secret:
            raw = getpass.getpass(prompt)
        else:
            raw = input(prompt)
        value = raw.strip() or default
        shown = "••••••••" if (secret and value) else (value or "(empty)")
        self.step(title, shown)
        return value

    def confirm(
        self,
        title: str,
        *,
        confirm_word: str | None = None,
        prompt_fn: Callable[[str], str] | None = None,
        read_key: Callable[[], str] | None = None,
    ) -> bool:
        """Interactive destructive confirmation with clack-style rails.

        When `confirm_word` is given (e.g. `'delete'`, `'revoke'`, `'approve'`), prompts the user to type that word;
        otherwise renders a Yes / No radio selector.
        """
        if confirm_word:
            self.spacer()
            self.prompt_header(title)
            prompt = f"{self._rail()}  Type '{confirm_word}' to confirm: "
            answer = (prompt_fn(prompt) if prompt_fn is not None else input(prompt)).strip().lower()
            confirmed = answer == confirm_word.lower()
            self.step(title, "Confirmed" if confirmed else "Cancelled")
            self.end()
            return confirmed

        choice = self.select(
            title,
            (RadioOption("yes", "Yes"), RadioOption("no", "No")),
            default=1,
            read_key=read_key,
        )
        self.end()
        return choice == "yes"

    @contextmanager
    def spinner_step(self, title: str, *, done_title: str | None = None, interval: float = 0.08) -> Iterator[None]:
        """Run a step with an animated spinner line on TTY, finalizing with `◇` on completion."""
        stop = threading.Event()
        is_tty = _stream_is_tty(self.stream)

        def _spin() -> None:
            tick = 0
            while not stop.is_set():
                frame = style(SPINNER_FRAMES[tick % len(SPINNER_FRAMES)], _CYAN, enabled=self.color)
                self.stream.write(f"\r{frame}  {title}")
                self.stream.flush()
                tick += 1
                stop.wait(interval)

        worker: threading.Thread | None = None
        if is_tty and self.color:
            worker = threading.Thread(target=_spin, daemon=True)
            worker.start()
        try:
            yield
        except BaseException:
            stop.set()
            if worker is not None:
                worker.join(timeout=0.3)
                self.stream.write("\r\x1b[K")
            self.failure(title)
            raise
        else:
            stop.set()
            if worker is not None:
                worker.join(timeout=0.3)
                self.stream.write("\r\x1b[K")
            self.step(done_title or title)

    def render_stages(
        self,
        stages: Sequence[tuple[str, str]],
        *,
        completed_idx: int,
        active_idx: int | None = None,
        failed_idx: int | None = None,
        tick: int = 0,
        detail: str = "",
        header: str | None = None,
    ) -> str:
        """Render clack-style multi-stage progress (completed `◇`, active spinner, pending `○`)."""
        rail = self._rail()
        lines: list[str] = [rail]
        if header:
            lines.append(f"{style(BULLET_ON, _CYAN, enabled=self.color)}  {style(header, _BOLD, enabled=self.color)}")
            lines.append(rail)
        for idx, (_key, label) in enumerate(stages):
            if failed_idx is not None and idx == failed_idx:
                mark = style(FAILURE_MARK, _RED, enabled=self.color)
                lines.append(f"{mark}  {style(label, _RED, enabled=self.color)}")
            elif idx < completed_idx:
                mark = style(DONE, _GREEN, enabled=self.color)
                lines.append(f"{mark}  {label}")
            elif active_idx is not None and idx == active_idx:
                frame = style(SPINNER_FRAMES[tick % len(SPINNER_FRAMES)], _CYAN, enabled=self.color)
                lines.append(f"{frame}  {style(label, _BOLD, enabled=self.color)}")
                if detail:
                    lines.append(f"{rail}  {style(detail, _DIM, enabled=self.color)}")
            else:
                mark = style(BULLET_OFF, _DIM, enabled=self.color)
                lines.append(f"{mark}  {style(label, _DIM, enabled=self.color)}")
        lines.append(style(END, _DIM, enabled=self.color))
        return "\n".join(lines)


def detail_line(text: str, *, color: bool = False) -> str:
    return style(text, _DIM, enabled=color)


def watch_stages_rail(
    client,
    job_id: str,
    *,
    stages: Sequence[tuple[str, str]],
    upload_stages: Sequence[tuple[str, str]],
    terminal_statuses: frozenset[str] | set[str],
    session: RailSession | None = None,
    poll_interval: float = 0.4,
) -> dict:
    """Poll a job and render clack-style stage rail progress until terminal status."""
    from rich.console import Console
    from rich.live import Live
    from rich.text import Text

    rails = session or RailSession()
    job = client.job(job_id)
    active_stages = upload_stages if job.get("source_upload_id") else stages
    tick = 0

    def _build_renderable(cur: dict, step_tick: int) -> Text:
        status, stage = cur["status"], cur.get("stage")
        progress = float(cur.get("progress") or 0.0)
        current = next((i for i, (key, _) in enumerate(active_stages) if key == stage), None)
        if status == "succeeded":
            done_idx = len(active_stages)
            active_idx = None
            failed_idx = None
        elif status == "failed":
            done_idx = current if current is not None else 0
            active_idx = None
            failed_idx = done_idx
        else:
            done_idx = current if current is not None else 0
            active_idx = done_idx if status == "running" else None
            failed_idx = None
        detail = cur.get("detail") or ("waiting for a worker" if status == "queued" else "")
        pct = f"{progress:.0%}"
        hdr = f"Job {cur['id'][:8]} — {cur.get('topic', '')} ({status} {pct})"
        rendered = rails.render_stages(
            active_stages,
            completed_idx=done_idx,
            active_idx=active_idx,
            failed_idx=failed_idx,
            tick=step_tick,
            detail=detail,
            header=hdr,
        )
        return Text.from_ansi(rendered)

    console = Console(file=rails.stream, force_terminal=rails.color, no_color=not rails.color)
    with Live(_build_renderable(job, tick), console=console, refresh_per_second=8) as live:
        while job["status"] not in terminal_statuses:
            time.sleep(poll_interval)
            tick += 1
            job = client.job(job_id)
            live.update(_build_renderable(job, tick))
    return job
