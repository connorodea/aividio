"""Full CLI control surface for the Video Studio agent HTTP APIs:
agent_api.py, agent_cost_api.py, agent_memory_api.py, and agent_schedule_api.py.

Registered under `video-studio agent ...` by cli_agent.register(sub). Every command calls the
HTTP API via video_studio.client.Client, supports `--json` (one JSON document on stdout, nothing
else), never prompts when `--yes` / `--json` / non-TTY, and returns non-zero on error.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable

TOOL_MODES = ("auto", "ask", "check_first")
SCHEDULE_MODES = ("cron", "continuous")
MISSED_POLICIES = ("skip", "run_once")


def _emit_json(data: object) -> None:
    from video_studio import cli_output

    cli_output.emit_json(data)


def _failed(exc: BaseException, *, code: str | None = None) -> int:
    from video_studio import cli_output

    return cli_output.emit_error(exc, code=code)


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    def _parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be a whole number between {low} and {high}") from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be a whole number between {low} and {high}")
        return value

    return _parse


def _non_negative_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a non-negative integer") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return value


def _is_tty() -> bool:
    from video_studio import cli_output

    return cli_output.stdin_is_tty()


def _confirm_destructive(question: str, *, yes: bool, json_mode: bool) -> bool:
    """Destructive actions need --yes unless a person confirms at a TTY; never prompt otherwise."""
    from video_studio import cli, cli_output, cli_rails

    if yes:
        return True
    if cli_output.current_context().explicit_no_input:
        cli_output.require_interactive("confirmation required: pass --yes when running with --no-input")
    if json_mode or cli_output.is_machine_output() or not _is_tty():
        print("✗ error: confirmation required; pass --yes in non-interactive mode", file=sys.stderr)
        return False
    if cli_rails.is_interactive_tty():
        confirmed = cli_rails.RailSession().confirm(question, confirm_word="delete")
        if not confirmed:
            cli._console().print("not deleted")
        return confirmed
    answer = input(f"{question} Type 'delete' to confirm: ")
    if answer.strip().lower() != "delete":
        cli._console().print("not deleted")
        return False
    return True


def _format_message_content(content: object) -> str:
    if not isinstance(content, list):
        return str(content or "")
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict):
            btype = block.get("type")
            if btype == "text":
                parts.append(str(block.get("text") or ""))
            elif btype == "tool_use":
                parts.append(f"[tool_use: {block.get('name', '?')}]")
            elif btype == "tool_result":
                parts.append(f"[tool_result: {str(block.get('content') or '')[:120]}]")
            else:
                parts.append(json.dumps(block, ensure_ascii=False))
        else:
            parts.append(str(block))
    return " ".join(p for p in parts if p)


def _status(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().agent_status()
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(data)
        return 0
    t = Table(title="Agent status", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value")
    t.add_row("available", str(data.get("available")))
    if data.get("reason"):
        t.add_row("reason", str(data["reason"]))
    t.add_row("model", str(data.get("model") or ""))
    t.add_row("tenant_month_usd", f"${float(data.get('tenant_month_usd') or 0):.4f}")
    cli._console().print(t)
    return 0


def _tools(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        rows = cli._client().agent_tools(conversation_id=args.conversation)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(rows)
        return 0
    if not rows:
        cli._console().print("no agent tools available")
        return 0
    t = Table(title="Agent tools")
    for col in ("name", "paid", "needs_grant", "always_ask", "description"):
        t.add_column(col)
    for row in rows:
        t.add_row(
            str(row.get("name") or ""),
            "yes" if row.get("paid") else "no",
            "yes" if row.get("needs_grant") else "no",
            "yes" if row.get("always_ask") else "no",
            str(row.get("description") or ""),
        )
    cli._console().print(t)
    return 0


def _conversations_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        rows = cli._client().agent_conversations(limit=args.limit)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(rows)
        return 0
    if not rows:
        cli._console().print("no conversations yet")
        return 0
    t = Table(title="Agent conversations")
    for col in ("id", "title", "project_id", "grants", "updated_at"):
        t.add_column(col)
    for row in rows:
        t.add_row(
            str(row.get("id") or ""),
            str(row.get("title") or ""),
            str(row.get("project_id") or ""),
            ", ".join(row.get("granted_tools") or []),
            str(row.get("updated_at") or ""),
        )
    cli._console().print(t)
    return 0


def _conversations_create(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        conv = cli._client().agent_create_conversation(title=args.title, project_id=args.project_id)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(conv)
        return 0
    cli._console().print(f"created conversation [magenta]{conv['id']}[/]")
    return 0


def _conversations_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        conv = cli._client().agent_conversation(args.conversation_id)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(conv)
        return 0
    console = cli._console()
    meta = Table(title=f"Conversation {conv['id']}", show_header=False)
    meta.add_column("field", style="bold")
    meta.add_column("value")
    meta.add_row("id", str(conv.get("id") or ""))
    meta.add_row("title", str(conv.get("title") or ""))
    meta.add_row("project_id", str(conv.get("project_id") or ""))
    meta.add_row("granted_tools", ", ".join(conv.get("granted_tools") or []) or "(none)")
    modes = conv.get("tool_modes") or {}
    meta.add_row("tool_modes", ", ".join(f"{k}={v}" for k, v in sorted(modes.items())) or "(all auto)")
    meta.add_row("created_at", str(conv.get("created_at") or ""))
    meta.add_row("updated_at", str(conv.get("updated_at") or ""))
    console.print(meta)
    messages = conv.get("messages") or []
    if messages:
        mt = Table(title="Messages")
        for col in ("seq", "role", "content", "created_at"):
            mt.add_column(col)
        for m in messages:
            mt.add_row(
                str(m.get("seq", "")),
                str(m.get("role", "")),
                _format_message_content(m.get("content")),
                str(m.get("created_at", "")),
            )
        console.print(mt)
    return 0


def _send(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    text = " ".join(args.text).strip()
    if not text:
        return _failed(ValueError("message text cannot be empty"))
    try:
        turn = cli._client().agent_send_message(args.conversation_id, text, wait=args.wait)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(turn)
        return 0
    run = turn.get("run") or {}
    console = cli._console()
    console.print(f"run [magenta]{run.get('id', '')}[/] status={run.get('status', '')}")
    if turn.get("reply"):
        console.print(str(turn["reply"]), markup=False, highlight=False)
    return 0


def _events(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli, cli_output
    from video_studio.client import ClientError

    try:
        rows = cli._client().agent_events_page(args.conversation_id, after=args.after, limit=args.limit)
    except ClientError as exc:
        return _failed(exc)
    if cli_output.is_jsonl(args):
        cli_output.emit_jsonl(rows)
        return 0
    if cli_output.is_json(args):
        _emit_json(rows)
        return 0
    if not rows:
        cli._console().print("no events")
        return 0
    t = Table(title=f"Events ({args.conversation_id})")
    for col in ("seq", "run_id", "kind", "data", "created_at"):
        t.add_column(col)
    for row in rows:
        t.add_row(
            str(row.get("seq", "")),
            str(row.get("run_id", "")),
            str(row.get("kind", "")),
            json.dumps(row.get("data") or {}, ensure_ascii=False),
            str(row.get("created_at", "")),
        )
    cli._console().print(t)
    return 0


def _runs_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        rows = cli._client().agent_runs(args.conversation_id, limit=args.limit)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(rows)
        return 0
    if not rows:
        cli._console().print("no runs yet")
        return 0
    t = Table(title=f"Runs ({args.conversation_id})")
    for col in ("id", "status", "stop_reason", "model", "tool_calls", "claude_usd", "started_at"):
        t.add_column(col)
    for row in rows:
        t.add_row(
            str(row.get("id", "")),
            str(row.get("status", "")),
            str(row.get("stop_reason") or ""),
            str(row.get("model") or ""),
            str(row.get("tool_calls", "")),
            f"${float(row.get('claude_usd') or 0):.4f}",
            str(row.get("started_at") or ""),
        )
    cli._console().print(t)
    return 0


def _runs_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        rows = cli._client().agent_runs(args.conversation_id, limit=100)
    except ClientError as exc:
        return _failed(exc)
    match = next((r for r in rows if str(r.get("id")) == args.run_id), None)
    if match is None:
        return _failed(
            LookupError(f"run {args.run_id} not found in conversation {args.conversation_id}"),
            code="not_found",
        )
    if args.json:
        _emit_json(match)
        return 0
    t = Table(title=f"Run {match['id']}", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value")
    for key in (
        "id",
        "conversation_id",
        "status",
        "stop_reason",
        "error",
        "model",
        "interrupted_at",
        "steers_waiting",
        "tool_calls",
        "model_calls",
        "input_tokens",
        "output_tokens",
        "claude_usd",
        "claude_unsettled_usd",
        "started_at",
        "finished_at",
    ):
        val = match.get(key)
        t.add_row(key, "" if val is None else str(val))
    if match.get("asks"):
        t.add_row("asks", json.dumps(match["asks"], ensure_ascii=False))
    cli._console().print(t)
    return 0


def _interrupt(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        run = cli._client().agent_interrupt_run(args.conversation_id, args.run_id)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(run)
        return 0
    cli._console().print(f"run [magenta]{run.get('id', args.run_id)}[/] status={run.get('status', '')} (interrupted)")
    return 0


def _steer(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    text = " ".join(args.text).strip()
    if not text:
        return _failed(ValueError("steer text cannot be empty"))
    try:
        run = cli._client().agent_steer_run(args.conversation_id, args.run_id, text)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(run)
        return 0
    cli._console().print(
        f"steered run [magenta]{run.get('id', args.run_id)}[/] (steers_waiting={run.get('steers_waiting', 0)})"
    )
    return 0


def _answer(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        turn = cli._client().agent_answer_run(args.conversation_id, args.run_id, args.approve, wait=args.wait)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(turn)
        return 0
    run = turn.get("run") or {}
    decision = "approved" if args.approve else "denied"
    cli._console().print(f"run [magenta]{run.get('id', args.run_id)}[/] {decision} (status={run.get('status', '')})")
    if turn.get("reply"):
        cli._console().print(str(turn["reply"]), markup=False, highlight=False)
    return 0


def _actions(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        rows = cli._client().agent_actions(args.conversation_id, run_id=args.run_id, limit=args.limit)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(rows)
        return 0
    if not rows:
        cli._console().print("no actions recorded")
        return 0
    t = Table(title=f"Actions ({args.conversation_id})")
    for col in ("id", "run_id", "tool", "outcome", "status_code", "created_at"):
        t.add_column(col)
    for row in rows:
        t.add_row(
            str(row.get("id", "")),
            str(row.get("run_id", "")),
            str(row.get("tool", "")),
            str(row.get("outcome", "")),
            "" if row.get("status_code") is None else str(row["status_code"]),
            str(row.get("created_at", "")),
        )
    cli._console().print(t)
    return 0


def _outcomes_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        rows = cli._client().agent_outcomes_list(args.conversation_id, limit=args.limit)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(rows)
        return 0
    if not rows:
        cli._console().print("no outcomes yet")
        return 0
    t = Table(title=f"Outcomes ({args.conversation_id})")
    for col in ("id", "job_id", "status", "revisions", "reason", "created_at"):
        t.add_column(col)
    for row in rows:
        revs = f"{row.get('revisions', 0)}/{row.get('max_revisions', 0)}"
        t.add_row(
            str(row.get("id", "")),
            str(row.get("job_id") or ""),
            str(row.get("status", "")),
            revs,
            str(row.get("reason") or ""),
            str(row.get("created_at", "")),
        )
    cli._console().print(t)
    return 0


def _outcomes_cancel(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        outcome = cli._client().agent_cancel_outcome(args.conversation_id, args.outcome_id)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(outcome)
        return 0
    cli._console().print(f"outcome [magenta]{outcome.get('id', args.outcome_id)}[/] status={outcome.get('status', '')}")
    return 0


def _trace(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        runs = cli._client().agent_trace_list(args.conversation_id, limit=args.limit)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(runs)
        return 0
    if not runs:
        cli._console().print("no trace runs yet")
        return 0
    console = cli._console()
    for entry in runs:
        run = entry.get("run") or {}
        t = Table(title=f"Run {run.get('id', '')} ({run.get('status', '')})")
        for col in ("at", "kind", "detail", "cost_usd"):
            t.add_column(col)
        for ev in entry.get("events") or []:
            if ev.get("kind") == "model_call":
                detail = f"{ev.get('model') or ''} ({ev.get('state') or ''})"
                cost = ev.get("charged_usd")
            else:
                detail = f"{ev.get('tool') or ''} -> {ev.get('outcome') or ''}"
                if ev.get("job_id"):
                    detail += f" job={ev['job_id']}"
                cost = ev.get("provider_usd")
            t.add_row(
                str(ev.get("at") or ""),
                str(ev.get("kind") or ""),
                detail,
                "" if cost is None else f"${float(cost):.4f}",
            )
        console.print(t)
    return 0


def _grants_list(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        conv = cli._client().agent_conversation(args.conversation_id)
    except ClientError as exc:
        return _failed(exc)
    tools = list(conv.get("granted_tools") or [])
    if args.json:
        _emit_json({"conversation_id": conv.get("id", args.conversation_id), "granted_tools": tools})
        return 0
    if not tools:
        cli._console().print("no granted tools")
        return 0
    for name in tools:
        cli._console().print(name, markup=False, highlight=False)
    return 0


def _grants_set(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    if args.clear and args.tools:
        return _failed(ValueError("do not pass tool names together with --clear"))
    if not args.clear and not args.tools:
        return _failed(ValueError("specify one or more tool names, or pass --clear to revoke all grants"))
    tool_list = [] if args.clear else list(args.tools)
    try:
        conv = cli._client().agent_set_grants(args.conversation_id, tool_list)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(conv)
        return 0
    granted = ", ".join(conv.get("granted_tools") or []) or "(none)"
    cli._console().print(f"grants for [magenta]{conv['id']}[/]: {granted}")
    return 0


def _tool_modes_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        conv = cli._client().agent_conversation(args.conversation_id)
    except ClientError as exc:
        return _failed(exc)
    modes = dict(conv.get("tool_modes") or {})
    approved = list(conv.get("approved_tools") or [])
    if args.json:
        _emit_json(
            {
                "conversation_id": conv.get("id", args.conversation_id),
                "tool_modes": modes,
                "approved_tools": approved,
            }
        )
        return 0
    if not modes:
        cli._console().print("all tools are in default auto mode")
        return 0
    t = Table(title=f"Tool modes ({conv.get('id', args.conversation_id)})")
    t.add_column("tool")
    t.add_column("mode")
    for name, mode in sorted(modes.items()):
        t.add_row(name, str(mode))
    cli._console().print(t)
    if approved:
        cli._console().print(f"approved (check_first): {', '.join(approved)}")
    return 0


def _parse_tool_modes(pairs: list[str]) -> dict[str, str]:
    modes: dict[str, str] = {}
    for raw in pairs:
        name, sep, mode = raw.partition("=")
        name, mode = name.strip(), mode.strip()
        if not sep or not name or mode not in TOOL_MODES:
            raise ValueError(f"invalid tool mode {raw!r}; use TOOL=MODE where MODE is one of {', '.join(TOOL_MODES)}")
        modes[name] = mode
    return modes


def _tool_modes_set(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    if args.clear and args.modes:
        return _failed(ValueError("do not pass TOOL=MODE pairs together with --clear"))
    if not args.clear and not args.modes:
        return _failed(ValueError("specify one or more TOOL=MODE pairs, or pass --clear to reset all to auto"))
    try:
        parsed = {} if args.clear else _parse_tool_modes(args.modes)
    except ValueError as exc:
        return _failed(exc)
    try:
        conv = cli._client().agent_set_tool_modes(args.conversation_id, parsed)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(conv)
        return 0
    modes = conv.get("tool_modes") or {}
    shown = ", ".join(f"{k}={v}" for k, v in sorted(modes.items())) or "(all auto)"
    cli._console().print(f"tool modes for [magenta]{conv['id']}[/]: {shown}")
    return 0


def _memory_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        notes = cli._client().agent_memory_list()
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(notes)
        return 0
    if not notes:
        cli._console().print("no memory notes yet")
        return 0
    t = Table(title="Agent memory notes")
    for col in ("id", "source", "text", "created_at"):
        t.add_column(col)
    for note in notes:
        t.add_row(
            str(note.get("id", "")),
            str(note.get("source", "")),
            str(note.get("text", "")),
            str(note.get("created_at", "")),
        )
    cli._console().print(t)
    return 0


def _memory_add(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    text = " ".join(args.text).strip()
    if not text:
        return _failed(ValueError("note text cannot be empty"))
    try:
        note = cli._client().agent_memory_add(text)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(note)
        return 0
    cli._console().print(f"saved note [magenta]{note['id']}[/]: {note['text']}", highlight=False)
    return 0


def _memory_delete(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    if not _confirm_destructive(f"Delete agent memory note {args.note_id}?", yes=args.yes, json_mode=args.json):
        return 1
    try:
        note = cli._client().agent_memory_delete(args.note_id)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(note)
        return 0
    cli._console().print(f"deleted note [magenta]{note.get('id', args.note_id)}[/]")
    return 0


def _schedules_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        rows = cli._client().agent_schedules(limit=args.limit)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(rows)
        return 0
    if not rows:
        cli._console().print("no schedules yet")
        return 0
    t = Table(title="Agent schedules")
    for col in ("id", "name", "mode", "schedule", "status", "next_run_at"):
        t.add_column(col)
    for row in rows:
        when = (
            f"every {row.get('delay_seconds')}s (max {row.get('max_runs')})"
            if row.get("mode") == "continuous"
            else f"{row.get('cron', '')} ({row.get('time_zone', '')})"
        )
        t.add_row(
            str(row.get("id", "")),
            str(row.get("name", "")),
            str(row.get("mode", "")),
            when,
            str(row.get("status", "")),
            str(row.get("next_run_at") or ""),
        )
    cli._console().print(t)
    return 0


def _schedules_show(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        row = cli._client().agent_schedule(args.schedule_id)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(row)
        return 0
    t = Table(title=f"Schedule {row['id']}", show_header=False)
    t.add_column("field", style="bold")
    t.add_column("value")
    for key in (
        "id",
        "name",
        "prompt",
        "mode",
        "cron",
        "time_zone",
        "missed_policy",
        "delay_seconds",
        "max_runs",
        "runs_done",
        "status",
        "pause_reason",
        "granted_tools",
        "max_usd_per_run",
        "max_paid_actions",
        "next_run_at",
        "consecutive_failures",
        "created_at",
        "updated_at",
    ):
        val = row.get(key)
        if isinstance(val, list):
            val = ", ".join(str(x) for x in val)
        t.add_row(key, "" if val is None else str(val))
    cli._console().print(t)
    return 0


def _schedules_create(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    body: dict = {
        "name": args.name,
        "prompt": args.prompt,
        "mode": args.mode,
    }
    if args.cron is not None:
        body["cron"] = args.cron
    if args.time_zone is not None:
        body["time_zone"] = args.time_zone
    if args.missed_policy is not None:
        body["missed_policy"] = args.missed_policy
    if args.delay_seconds is not None:
        body["delay_seconds"] = args.delay_seconds
    if args.max_runs is not None:
        body["max_runs"] = args.max_runs
    if args.grant:
        body["granted_tools"] = list(args.grant)
    if args.max_usd_per_run is not None:
        body["max_usd_per_run"] = args.max_usd_per_run
    if args.max_paid_actions is not None:
        body["max_paid_actions"] = args.max_paid_actions

    try:
        row = cli._client().agent_schedule_create(body)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(row)
        return 0
    cli._console().print(f"created schedule [magenta]{row['id']}[/] ({row['name']}, status={row['status']})")
    return 0


def _schedules_pause(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        row = cli._client().agent_schedule_pause(args.schedule_id)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(row)
        return 0
    cli._console().print(f"schedule [magenta]{row['id']}[/] status={row['status']}")
    return 0


def _schedules_resume(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        row = cli._client().agent_schedule_resume(args.schedule_id)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(row)
        return 0
    cli._console().print(f"schedule [magenta]{row['id']}[/] status={row['status']} next={row.get('next_run_at') or ''}")
    return 0


def _schedules_delete(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    if not _confirm_destructive(
        f"Cancel schedule {args.schedule_id}? This is final and cannot be resumed.",
        yes=args.yes,
        json_mode=args.json,
    ):
        return 1
    try:
        row = cli._client().agent_schedule_cancel(args.schedule_id)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(row)
        return 0
    cli._console().print(f"cancelled schedule [magenta]{row['id']}[/] status={row['status']}")
    return 0


def _schedules_occurrences(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        rows = cli._client().agent_schedule_occurrences(args.schedule_id, limit=args.limit)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(rows)
        return 0
    if not rows:
        cli._console().print("no occurrences yet")
        return 0
    t = Table(title=f"Occurrences ({args.schedule_id})")
    for col in ("id", "scheduled_for", "status", "conversation_id", "run_id", "detail"):
        t.add_column(col)
    for row in rows:
        t.add_row(
            str(row.get("id", "")),
            str(row.get("scheduled_for", "")),
            str(row.get("status", "")),
            str(row.get("conversation_id") or ""),
            str(row.get("run_id") or ""),
            str(row.get("detail") or ""),
        )
    cli._console().print(t)
    return 0


def _alerts_list(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        rows = cli._client().agent_alerts(unread=args.unread, limit=args.limit)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(rows)
        return 0
    if not rows:
        cli._console().print("no alerts")
        return 0
    t = Table(title="Agent alerts")
    for col in ("id", "schedule_name", "reason", "created_at", "read_at"):
        t.add_column(col)
    for row in rows:
        t.add_row(
            str(row.get("id", "")),
            str(row.get("schedule_name", "")),
            str(row.get("reason", "")),
            str(row.get("created_at", "")),
            str(row.get("read_at") or "unread"),
        )
    cli._console().print(t)
    return 0


def _alerts_read(args: argparse.Namespace) -> int:
    from video_studio import cli
    from video_studio.client import ClientError

    try:
        row = cli._client().agent_alert_read(args.alert_id)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(row)
        return 0
    cli._console().print(f"marked alert [magenta]{row['id']}[/] read at {row.get('read_at') or ''}")
    return 0


def _costs(args: argparse.Namespace) -> int:
    from rich.table import Table

    from video_studio import cli
    from video_studio.client import ClientError

    try:
        data = cli._client().agent_costs(month=args.month)
    except ClientError as exc:
        return _failed(exc)
    if args.json:
        _emit_json(data)
        return 0
    console = cli._console()
    cap = data.get("tenant_cap_usd")
    cap_str = f"${float(cap):.2f}" if cap is not None else "none"
    console.print(
        f"[bold]Agent costs {data.get('month', '')}[/]  model={data.get('model', '')}  "
        f"price_version={data.get('price_version', '')}  cap={cap_str}"
    )
    claude = data.get("claude") or {}
    ct = Table(title="Claude")
    ct.add_column("metric")
    ct.add_column("value")
    for k, v in claude.items():
        ct.add_row(k, f"${float(v):.4f}" if k.endswith("_usd") else str(v))
    console.print(ct)

    provider = data.get("provider") or {}
    pt = Table(title="Video providers")
    pt.add_column("metric")
    pt.add_column("value")
    for k, v in provider.items():
        if isinstance(v, list):
            shown = ", ".join(str(x) for x in v)
        elif k.endswith("_usd"):
            shown = f"${float(v):.4f}"
        else:
            shown = str(v)
        pt.add_row(k, shown)
    console.print(pt)
    return 0


def _add_json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="print one JSON document on stdout")


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio import cli

    g = cli.subcommands(
        sub,
        "agent",
        help="Manage agent conversations, runs, grants, tool modes, memory, schedules, alerts and costs",
    )

    # status & tools & costs
    p = g.add_parser("status", help="Check whether the agent is available and see this month's spend")
    _add_json(p)
    p.set_defaults(func=_status)

    p = g.add_parser("tools", help="List available agent tools and grant/approval rules")
    p.add_argument("--conversation", metavar="ID", help="scope to a conversation's available tools")
    _add_json(p)
    p.set_defaults(func=_tools)

    p = g.add_parser("costs", help="Monthly Claude and video provider costs via HTTP API")
    p.add_argument("--month", help="YYYY-MM in UTC (default: current month)")
    _add_json(p)
    p.set_defaults(func=_costs)

    # conversations
    conv = g.add_parser("conversations", help="List, create, or inspect agent conversations")
    conv_sub = conv.add_subparsers(dest="agent_conversations_cmd", required=True, metavar="COMMAND")

    p = conv_sub.add_parser("list", help="List this account's conversations, newest first")
    p.add_argument("--limit", type=cli.limit_1_100, default=50, help="1-100 (default 50)")
    _add_json(p)
    p.set_defaults(func=_conversations_list)

    p = conv_sub.add_parser("create", help="Start a new conversation (optionally bound to a Studio project)")
    p.add_argument("--title", help="optional conversation title (max 200 chars)")
    p.add_argument("--project-id", metavar="ID", help="bind this conversation to a Studio project")
    _add_json(p)
    p.set_defaults(func=_conversations_create)

    p = conv_sub.add_parser("show", help="Show one conversation with its messages, grants and tool modes")
    p.add_argument("conversation_id")
    _add_json(p)
    p.set_defaults(func=_conversations_show)

    # send / events / actions / trace
    p = g.add_parser("send", help="Send a message to an existing conversation")
    p.add_argument("conversation_id")
    p.add_argument("text", nargs="+", help="message text")
    p.add_argument("--wait", action=argparse.BooleanOptionalAction, default=True, help="wait for the reply (default)")
    _add_json(p)
    p.set_defaults(func=_send)

    p = g.add_parser("events", help="List conversation events after a sequence number")
    p.add_argument("conversation_id")
    p.add_argument("--after", type=_non_negative_int, default=0, help="return events with seq > N (default 0)")
    p.add_argument("--limit", type=_bounded_int(1, 500), default=200, help="1-500 (default 200)")
    _add_json(p)
    p.set_defaults(func=_events)

    p = g.add_parser("actions", help="List audited tool actions in a conversation")
    p.add_argument("conversation_id")
    p.add_argument("--run-id", metavar="ID", help="filter actions to one run")
    p.add_argument("--limit", type=_bounded_int(1, 200), default=100, help="1-200 (default 100)")
    _add_json(p)
    p.set_defaults(func=_actions)

    p = g.add_parser("trace", help="Show model calls, tool calls, results and costs for a conversation")
    p.add_argument("conversation_id")
    p.add_argument("--limit", type=_bounded_int(1, 50), default=20, help="1-50 runs (default 20)")
    _add_json(p)
    p.set_defaults(func=_trace)

    # runs + top-level interrupt / steer / answer
    runs = g.add_parser("runs", help="List, inspect, or cancel runs in a conversation")
    runs_sub = runs.add_subparsers(dest="agent_runs_cmd", required=True, metavar="COMMAND")

    p = runs_sub.add_parser("list", help="List runs in a conversation, newest first")
    p.add_argument("conversation_id")
    p.add_argument("--limit", type=cli.limit_1_100, default=50, help="1-100 (default 50)")
    _add_json(p)
    p.set_defaults(func=_runs_list)

    p = runs_sub.add_parser("show", help="Show details for one run in a conversation")
    p.add_argument("conversation_id")
    p.add_argument("run_id")
    _add_json(p)
    p.set_defaults(func=_runs_show)

    p = runs_sub.add_parser("cancel", help="Cancel/interrupt a running or waiting run")
    p.add_argument("conversation_id")
    p.add_argument("run_id")
    _add_json(p)
    p.set_defaults(func=_interrupt)

    p = g.add_parser("interrupt", help="Stop a running or waiting run at its next step")
    p.add_argument("conversation_id")
    p.add_argument("run_id")
    _add_json(p)
    p.set_defaults(func=_interrupt)

    p = g.add_parser("steer", help="Send steering instructions to an active run")
    p.add_argument("conversation_id")
    p.add_argument("run_id")
    p.add_argument("text", nargs="+", help="steering message")
    _add_json(p)
    p.set_defaults(func=_steer)

    p = g.add_parser("answer", help="Approve or deny a waiting run's tool request")
    p.add_argument("conversation_id")
    p.add_argument("run_id")
    decision = p.add_mutually_exclusive_group(required=True)
    decision.add_argument("--approve", dest="approve", action="store_true", help="allow the waiting tool call(s)")
    decision.add_argument("--deny", dest="approve", action="store_false", help="refuse the waiting tool call(s)")
    p.add_argument("--wait", action=argparse.BooleanOptionalAction, default=True, help="wait for the reply (default)")
    _add_json(p)
    p.set_defaults(func=_answer)

    # outcomes
    outcomes = g.add_parser("outcomes", help="List or cancel outcome checks for a conversation")
    outcomes_sub = outcomes.add_subparsers(dest="agent_outcomes_cmd", required=True, metavar="COMMAND")

    p = outcomes_sub.add_parser("list", help="List video outcomes for a conversation")
    p.add_argument("conversation_id")
    p.add_argument("--limit", type=cli.limit_1_100, default=50, help="1-100 (default 50)")
    _add_json(p)
    p.set_defaults(func=_outcomes_list)

    p = outcomes_sub.add_parser("cancel", help="Stop checking and revising an outcome")
    p.add_argument("conversation_id")
    p.add_argument("outcome_id")
    _add_json(p)
    p.set_defaults(func=_outcomes_cancel)

    # grants
    grants = g.add_parser("grants", help="List or replace destructive tool grants on a conversation")
    grants_sub = grants.add_subparsers(dest="agent_grants_cmd", required=True, metavar="COMMAND")

    p = grants_sub.add_parser("list", help="Show tools currently granted on a conversation")
    p.add_argument("conversation_id")
    _add_json(p)
    p.set_defaults(func=_grants_list)

    p = grants_sub.add_parser("set", help="Replace granted tools on a conversation (pass tool names or --clear)")
    p.add_argument("conversation_id")
    p.add_argument("tools", nargs="*", help="tool names to grant (replaces the full list)")
    p.add_argument("--clear", action="store_true", help="revoke all granted tools")
    _add_json(p)
    p.set_defaults(func=_grants_set)

    # tool-modes
    modes = g.add_parser("tool-modes", help="List or replace per-tool permission modes on a conversation")
    modes_sub = modes.add_subparsers(dest="agent_tool_modes_cmd", required=True, metavar="COMMAND")

    p = modes_sub.add_parser("list", help="Show tool permission modes on a conversation")
    p.add_argument("conversation_id")
    _add_json(p)
    p.set_defaults(func=_tool_modes_list)

    p = modes_sub.add_parser("set", help="Replace tool permission modes (TOOL=auto|ask|check_first, or --clear)")
    p.add_argument("conversation_id")
    p.add_argument("modes", nargs="*", metavar="TOOL=MODE", help="pairs such as create_job=ask cancel_job=check_first")
    p.add_argument("--clear", action="store_true", help="reset all tools to auto")
    _add_json(p)
    p.set_defaults(func=_tool_modes_set)

    # memory
    memory = g.add_parser("memory", help="List, add, or delete persistent account memory notes")
    memory_sub = memory.add_subparsers(dest="agent_memory_cmd", required=True, metavar="COMMAND")

    p = memory_sub.add_parser("list", help="List all account memory notes")
    _add_json(p)
    p.set_defaults(func=_memory_list)

    p = memory_sub.add_parser("add", help="Add a persistent memory note")
    p.add_argument("text", nargs="+", help="one-line note text (max 300 chars)")
    _add_json(p)
    p.set_defaults(func=_memory_add)

    p = memory_sub.add_parser("delete", help="Delete a memory note by ID")
    p.add_argument("note_id")
    p.add_argument("--yes", action="store_true", help="do not ask to confirm")
    _add_json(p)
    p.set_defaults(func=_memory_delete)

    # schedules
    schedules = g.add_parser("schedules", help="Manage scheduled and continuous agent runs")
    sched_sub = schedules.add_subparsers(dest="agent_schedules_cmd", required=True, metavar="COMMAND")

    p = sched_sub.add_parser("list", help="List this account's schedules")
    p.add_argument("--limit", type=cli.limit_1_100, default=50, help="1-100 (default 50)")
    _add_json(p)
    p.set_defaults(func=_schedules_list)

    p = sched_sub.add_parser("show", help="Show one schedule")
    p.add_argument("schedule_id")
    _add_json(p)
    p.set_defaults(func=_schedules_show)

    p = sched_sub.add_parser("create", help="Create a cron or continuous agent schedule")
    p.add_argument("--name", required=True, help="schedule name")
    p.add_argument("--prompt", required=True, help="prompt the agent runs each time")
    p.add_argument("--mode", choices=SCHEDULE_MODES, default="cron", help="cron (default) or continuous")
    p.add_argument("--cron", help="cron mode: 5-field cron expression (minute hour dom month dow)")
    p.add_argument("--time-zone", dest="time_zone", help="cron mode: IANA timezone, e.g. America/Denver")
    p.add_argument("--missed-policy", dest="missed_policy", choices=MISSED_POLICIES, help="cron mode: skip or run_once")
    p.add_argument("--delay-seconds", dest="delay_seconds", type=int, help="continuous mode: delay between runs")
    p.add_argument("--max-runs", dest="max_runs", type=int, help="continuous mode: stop after N runs")
    p.add_argument("--grant", action="append", default=[], metavar="TOOL", help="grantable tool (repeatable)")
    p.add_argument("--max-usd-per-run", dest="max_usd_per_run", type=float, help="optional lower USD cap per run")
    p.add_argument("--max-paid-actions", dest="max_paid_actions", type=int, help="optional lower paid action cap")
    _add_json(p)
    p.set_defaults(func=_schedules_create)

    p = sched_sub.add_parser("pause", help="Pause a schedule")
    p.add_argument("schedule_id")
    _add_json(p)
    p.set_defaults(func=_schedules_pause)

    p = sched_sub.add_parser("resume", help="Resume a paused schedule")
    p.add_argument("schedule_id")
    _add_json(p)
    p.set_defaults(func=_schedules_resume)

    p = sched_sub.add_parser("delete", aliases=["cancel"], help="Cancel a schedule permanently")
    p.add_argument("schedule_id")
    p.add_argument("--yes", action="store_true", help="do not ask to confirm")
    _add_json(p)
    p.set_defaults(func=_schedules_delete)

    p = sched_sub.add_parser("occurrences", help="List past and queued occurrences of a schedule")
    p.add_argument("schedule_id")
    p.add_argument("--limit", type=_bounded_int(1, 200), default=50, help="1-200 (default 50)")
    _add_json(p)
    p.set_defaults(func=_schedules_occurrences)

    # alerts
    alerts = g.add_parser("alerts", help="List or acknowledge schedule alerts")
    alerts_sub = alerts.add_subparsers(dest="agent_alerts_cmd", required=True, metavar="COMMAND")

    p = alerts_sub.add_parser("list", help="List schedule alerts")
    p.add_argument("--unread", action="store_true", help="show only unread alerts")
    p.add_argument("--limit", type=cli.limit_1_100, default=50, help="1-100 (default 50)")
    _add_json(p)
    p.set_defaults(func=_alerts_list)

    p = alerts_sub.add_parser("read", help="Mark an alert as read")
    p.add_argument("alert_id")
    _add_json(p)
    p.set_defaults(func=_alerts_read)
