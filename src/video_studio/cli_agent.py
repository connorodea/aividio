"""Talk to the agent from the terminal (UPS-695): `video-studio ask "<text>"`, and quoted free text as the first
argument (`video-studio "make a 60 second video about ocean tides"`). Both open an agent conversation through the same
session API the dashboard uses (the agent_* methods in client.py; docs/AGENT.md). Replies and progress stream to the
terminal, each video is reported with its link when made, and follow-up lines continue the conversation. An empty line
or Ctrl-D ends it. Pass `--once` or `--json` (or pipe stdin / run non-TTY) for headless single-turn execution with no
prompts. The main parser routes free text here; see cli._route_free_text."""

import argparse
import sys
import time
from urllib.parse import urlsplit

AGENT_OFF = 'The agent is off on this server. Make a video now with `video-studio make "<topic>"`.'
AGENT_BUSY = "The agent is busy right now. Try again in a minute."
SIGN_IN = "Please sign in first with `video-studio login`."
POLL_S = 1.0
RUN_TIMEOUT_S = 30 * 60

_STOP_MESSAGES = {
    "call_limit": "This request reached its step limit. Send another message to continue.",
    "tool_limit": "This request reached its action limit. Send another message to continue.",
    "time_limit": "This request ran out of time. Send another message to continue.",
    "abandoned": "The server lost track of this request. Send another message to continue.",
    "interrupted": "Stopped, as you asked. Send another message to continue.",
    "too_long": "That message is too long. Try a shorter message.",
}

_NON_VIDEO_TOOLS = {
    "get_job",
    "list_jobs",
    "get_captions",
    "list_job_files",
    "cancel_job",
    "purge_job",
    "set_outcome",
    "transcribe_project",
}

_TOOL_LABELS = {
    "create_job": "make a video",
    "get_job": "check a video",
    "list_jobs": "list your videos",
    "edit_job": "edit a video",
    "export_job": "resize a video",
    "list_job_files": "list video files",
    "cancel_job": "stop a video",
    "purge_job": "delete a video",
    "render_draft": "make a video from a draft",
    "render_project": "export a project",
    "create_draft": "save a script draft",
    "get_draft": "read a script draft",
    "list_drafts": "list script drafts",
    "update_draft": "update a script draft",
    "delete_draft": "delete a script draft",
    "write_script": "write a script",
}


def _tool_label(name: object) -> str:
    raw = str(name or "action").strip()
    if raw in _TOOL_LABELS:
        return _TOOL_LABELS[raw]
    words = raw.replace("_", " ").replace("-", " ").split()
    plain = ["video" if w == "job" else "videos" if w == "jobs" else "make" if w == "render" else w for w in words]
    return " ".join(plain) or "action"


def _is_tty() -> bool:
    from video_studio import cli_output

    return cli_output.stdin_is_tty()


def _default_read_line(prompt: str) -> str:
    """A line from the terminal, stripped. Ctrl-D reads as an empty line."""
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


_read_line = _default_read_line


def _is_interactive() -> bool:
    """True when stdin is a TTY, or a test has monkeypatched `_read_line`."""
    return _is_tty() or _read_line is not _default_read_line


def _read_piped_stdin() -> str:
    try:
        return sys.stdin.read().strip()
    except OSError:
        return ""


def register(sub: argparse._SubParsersAction) -> None:
    from video_studio import cli_agent_admin

    p = sub.add_parser("ask", help="Talk to the agent: it writes scripts and makes videos for you")
    p.add_argument("text", nargs="*", help="what you want; with none, read interactively or from stdin")
    p.add_argument(
        "--once",
        action="store_true",
        help="run one turn headlessly with no follow-up prompt (implied when stdin is not a TTY or with --json)",
    )
    p.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print the final result as one JSON document on stdout (implies --once)",
    )
    p.add_argument("--conversation", metavar="ID", help="continue an existing conversation instead of starting one")
    p.add_argument("--project-id", metavar="ID", help="bind a new conversation to this Studio project")
    approval = p.add_mutually_exclusive_group()
    approval.add_argument(
        "--yes",
        "--approve",
        dest="auto_approve",
        action="store_const",
        const=True,
        default=None,
        help="automatically approve waiting tool requests without prompting",
    )
    approval.add_argument(
        "--deny",
        dest="auto_approve",
        action="store_const",
        const=False,
        help="automatically deny waiting tool requests without prompting",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=RUN_TIMEOUT_S,
        help=f"maximum seconds to wait for a run (default {RUN_TIMEOUT_S})",
    )
    p.set_defaults(func=_ask)

    cli_agent_admin.register(sub)


def _fail(console, msg: str, *, json_mode: bool, code: str | None = None, exc: BaseException | None = None) -> int:
    from video_studio import cli_output

    if json_mode:
        return cli_output.emit_error(exc or RuntimeError(msg), json_mode=True, code=code)
    _say(console, msg)
    return cli_output.EXIT_ERROR


def _ask(args: argparse.Namespace) -> int:
    from video_studio import cli, cli_output, cli_rails
    from video_studio.client import ClientError

    console = cli._console()
    json_mode = cli_output.is_json(args)
    jsonl_mode = cli_output.is_jsonl(args)
    quiet = cli_output.is_quiet(args)
    explicit_no_input = bool(getattr(args, "no_input", False)) or cli_output.current_context().explicit_no_input
    interactive = _is_interactive() and not explicit_no_input
    once = bool(getattr(args, "once", False) or json_mode or jsonl_mode or not interactive)
    conversation_id = getattr(args, "conversation", None)
    project_id = getattr(args, "project_id", None)
    auto_approve = getattr(args, "auto_approve", None)
    timeout_s = float(getattr(args, "timeout", RUN_TIMEOUT_S))
    use_rails = cli_rails.is_interactive_tty(args) and _read_line is _default_read_line

    if conversation_id and project_id:
        return cli_output.emit_error(
            ValueError("--conversation and --project-id cannot be combined"),
            args=args,
            code="invalid_arguments",
        )
    if timeout_s <= 0:
        return cli_output.emit_error(
            ValueError("--timeout must be greater than 0"),
            args=args,
            code="invalid_arguments",
        )

    text = " ".join(args.text).strip()
    if not text:
        if not once and interactive:
            if use_rails:
                text = cli_rails.RailSession().text("What would you like the agent to do?", prompt_fn=_read_line)
            else:
                text = _read_line("you> ")
        elif not explicit_no_input and not _is_tty():
            text = _read_piped_stdin()
    if not text:
        cli_output.require_interactive(
            'prompt text is required in non-interactive mode: video-studio ask "<text>"', args=args
        )
        return _fail(console, 'Nothing to ask. Usage: video-studio ask "<text>"', json_mode=json_mode or jsonl_mode)
    try:
        client = cli._client()
    except ClientError as exc:
        if json_mode or jsonl_mode:
            return cli_output.emit_error(exc, args=args)
        _say(console, SIGN_IN)
        return cli_output.EXIT_ERROR
    return converse(
        client,
        console,
        text,
        once=once,
        json_mode=json_mode,
        jsonl_mode=jsonl_mode,
        quiet=quiet,
        conversation_id=conversation_id,
        project_id=project_id,
        auto_approve=auto_approve,
        timeout_s=timeout_s,
    )


def _title(text: str) -> str:
    line = " ".join(text.split())
    return f"{line[:59]}…" if len(line) > 60 else line


def _is_busy_503(exc, session_started: bool) -> bool:
    code = getattr(exc, "code", None)
    if code in ("off", "agent_off", "disabled", "unavailable"):
        return False
    text = str(exc).lower()
    if any(phrase in text for phrase in ("is off", "turned off", "not configured", "disabled")):
        return False
    if code in ("busy", "agent_busy", "overloaded") or getattr(exc, "retry_after", None) is not None or "busy" in text:
        return True
    return session_started


def converse(
    c,
    console,
    first: str,
    *,
    once: bool = False,
    json_mode: bool | None = None,
    jsonl_mode: bool | None = None,
    quiet: bool | None = None,
    conversation_id: str | None = None,
    project_id: str | None = None,
    auto_approve: bool | None = None,
    timeout_s: float = RUN_TIMEOUT_S,
) -> int:
    """One conversation: send `first`, follow the reply, then follow-up lines unless `once` or machine output."""
    from video_studio import cli_output, cli_rails
    from video_studio.client import ClientError

    effective_json = cli_output.is_json() if json_mode is None else bool(json_mode)
    effective_jsonl = cli_output.is_jsonl() if jsonl_mode is None else bool(jsonl_mode)
    effective_machine = effective_json or effective_jsonl
    effective_quiet = cli_output.is_quiet() if quiet is None else bool(quiet)
    explicit_no_input = cli_output.current_context().explicit_no_input
    headless = bool(once or effective_machine or explicit_no_input)
    use_rails = not headless and cli_rails.is_interactive_tty() and _read_line is _default_read_line
    rails = cli_rails.RailSession() if use_rails else None
    started = False
    try:
        if not c.agent_status().get("available"):
            return _fail(console, AGENT_OFF, json_mode=effective_machine, code="agent_off")
        if conversation_id is None:
            if project_id is not None:
                conversation_id = c.agent_create_conversation(title=_title(first), project_id=project_id)["id"]
            else:
                conversation_id = c.agent_start(title=_title(first))["id"]
        started = True
        if rails is not None:
            rails.info("Session saved", f'aividio ask --conversation {conversation_id} "continue"')
        seen_videos: set[str] = set()
        run_ids: list[str] = []
        after, message = 0, first
        last_result: dict | None = None
        while message:
            turn = c.agent_send(conversation_id, message)
            run_id = str(turn["run"]["id"])
            run_ids.append(run_id)
            after, last_result = _follow(
                c,
                console,
                conversation_id,
                run_id,
                after,
                headless=headless,
                json_mode=effective_json,
                jsonl_mode=effective_jsonl,
                quiet=effective_quiet,
                auto_approve=auto_approve,
                timeout_s=timeout_s,
                rails=rails,
            )
            if effective_jsonl:
                if last_result["status"] == "succeeded":
                    return cli_output.EXIT_OK
                if last_result["status"] == "timed_out":
                    return cli_output.EXIT_TIMEOUT
                return cli_output.EXIT_ERROR
            if effective_json:
                videos = _collect_videos(c, conversation_id, run_id=run_ids)
                payload = {
                    "conversation_id": conversation_id,
                    "run_id": run_id,
                    "status": last_result["status"],
                    "stop_reason": last_result["stop_reason"],
                    "reply": last_result["reply"],
                    "asks": last_result["asks"],
                    "events": last_result["events"],
                    "videos": videos,
                }
                cli_output.emit_json(payload)
                if last_result["status"] == "succeeded":
                    return cli_output.EXIT_OK
                if last_result["status"] == "timed_out":
                    return cli_output.EXIT_TIMEOUT
                return cli_output.EXIT_ERROR
            if not effective_quiet:
                _report_videos(c, console, conversation_id, seen_videos, run_id=run_ids)
            if headless:
                if last_result["status"] == "succeeded":
                    return cli_output.EXIT_OK
                if last_result["status"] == "timed_out":
                    return cli_output.EXIT_TIMEOUT
                return cli_output.EXIT_ERROR
            if rails is not None:
                message = rails.text("Follow-up (blank to finish)", prompt_fn=_read_line)
                if not message:
                    rails.end()
            else:
                message = _read_line("you> ")
    except ClientError as exc:
        if effective_machine:
            return cli_output.emit_error(exc, json_mode=True)
        if exc.status == 401 or "not logged in" in str(exc).lower():
            return _fail(console, SIGN_IN, json_mode=False)
        if exc.status == 503:
            return _fail(console, AGENT_BUSY if _is_busy_503(exc, started) else AGENT_OFF, json_mode=False)
        raise
    return cli_output.EXIT_OK


def _follow(
    c,
    console,
    conversation_id: str,
    run_id: str,
    after: int,
    *,
    headless: bool = False,
    json_mode: bool = False,
    jsonl_mode: bool = False,
    quiet: bool = False,
    auto_approve: bool | None = None,
    timeout_s: float = RUN_TIMEOUT_S,
    rails=None,
) -> tuple[int, dict]:
    """Keep live activity visible while events stream; always stop before returning or raising."""
    from video_studio.cli_activity import AgentActivity

    with AgentActivity(console, enabled=not (json_mode or jsonl_mode or quiet)) as activity:
        return _follow_events(
            c,
            console,
            conversation_id,
            run_id,
            after,
            headless=headless,
            json_mode=json_mode,
            jsonl_mode=jsonl_mode,
            quiet=quiet,
            auto_approve=auto_approve,
            timeout_s=timeout_s,
            rails=rails,
            activity=activity,
        )


def _follow_events(
    c,
    console,
    conversation_id: str,
    run_id: str,
    after: int,
    *,
    headless: bool = False,
    json_mode: bool = False,
    jsonl_mode: bool = False,
    quiet: bool = False,
    auto_approve: bool | None = None,
    timeout_s: float = RUN_TIMEOUT_S,
    rails=None,
    activity=None,
) -> tuple[int, dict]:
    """Follows a turn's events until run_finished, waiting without approval in headless mode, or timeout."""
    from video_studio import cli_output

    machine_mode = json_mode or jsonl_mode
    deadline = time.monotonic() + timeout_s
    turn_events: list[dict] = []
    assistant_chunks: list[str] = []
    while True:
        events = c.agent_events(conversation_id, after=after)
        for event in events:
            after = event["seq"]
            if event["run_id"] != run_id:
                continue
            turn_events.append(event)
            if jsonl_mode:
                cli_output.emit_jsonl_line(event)
            kind, data = event["kind"], event.get("data") or {}
            if kind == "assistant_text":
                text = str(data.get("text", ""))
                assistant_chunks.append(text)
                if not machine_mode:
                    _say(console, text)
            elif kind == "tool_started":
                if activity is not None:
                    activity.started(
                        str(data.get("tool_use_id") or data.get("tool") or event["seq"]), _tool_label(data.get("tool"))
                    )
                if not machine_mode and not quiet:
                    if rails is not None:
                        rails.info(f"running {_tool_label(data.get('tool'))}…")
                    else:
                        _say(console, f"  running {_tool_label(data.get('tool'))}...", style="dim")
            elif kind == "tool_finished":
                if activity is not None:
                    activity.finished_action(str(data.get("tool_use_id") or data.get("tool") or event["seq"]))
                if not machine_mode and not quiet:
                    label = f"{_tool_label(data.get('tool'))}: {'done' if data.get('ok') else 'failed'}"
                    if rails is not None:
                        rails.step(label)
                    else:
                        _say(console, f"  {label}", style="dim")
            elif kind == "waiting":
                asks = list(data.get("asks") or [])
                if auto_approve is not None:
                    c.agent_answer(conversation_id, run_id, auto_approve)
                elif headless:
                    if not machine_mode:
                        names = ", ".join(_tool_label(ask.get("name")) for ask in asks)
                        _say(
                            console,
                            f"Waiting for approval to {names}. "
                            f"Run `video-studio agent answer {conversation_id} {run_id} --approve` "
                            "or re-run with `--yes`.",
                        )
                    return after, {
                        "status": "waiting",
                        "stop_reason": "waiting",
                        "reply": "\n".join(assistant_chunks) or None,
                        "asks": asks,
                        "events": turn_events,
                    }
                else:
                    names = ", ".join(_tool_label(ask.get("name")) for ask in asks)
                    from contextlib import nullcontext

                    with activity.pause() if activity is not None else nullcontext():
                        if rails is not None:
                            approve = rails.confirm(f"Allow the agent to {names}?")
                        else:
                            _say(console, f"The agent wants to {names}.")
                            approve = _read_line("Allow it? [y/N] ").lower() in ("y", "yes")
                    c.agent_answer(conversation_id, run_id, approve)
            elif kind == "run_finished":
                status = str(data.get("status") or "unknown")
                stop_reason = data.get("stop_reason")
                reply = data.get("reply")
                if reply is None and assistant_chunks:
                    reply = "\n".join(assistant_chunks)
                if not machine_mode and status != "succeeded":
                    msg = (
                        data.get("reply")
                        or _STOP_MESSAGES.get(str(stop_reason or ""))
                        or "This request did not finish. Try again or send another message."
                    )
                    _say(console, msg)
                return after, {
                    "status": status,
                    "stop_reason": stop_reason,
                    "reply": reply,
                    "asks": None,
                    "events": turn_events,
                }
        if time.monotonic() >= deadline:
            if not machine_mode:
                span = "30 minutes" if timeout_s == RUN_TIMEOUT_S else f"{timeout_s:g} seconds"
                _say(
                    console,
                    f"Stopped waiting after {span}. "
                    "Your request keeps going on the server; check `video-studio menu` later.",
                )
            return after, {
                "status": "timed_out",
                "stop_reason": "timeout",
                "reply": "\n".join(assistant_chunks) or None,
                "asks": None,
                "events": turn_events,
            }
        time.sleep(POLL_S)


def _conversation_videos(
    c, conversation_id: str, run_id: str | list[str] | set[str] | tuple[str, ...] | None = None
) -> list[tuple[str, str | None]]:
    """Videos made in `run_id`, as (video_id, job_status) pairs in creation order."""
    if not hasattr(c, "agent_trace"):
        return []
    trace = list(c.agent_trace(conversation_id))
    if run_id is None and trace and isinstance(trace[0], dict) and "run" in trace[0]:
        trace = trace[:1]
    allowed_runs = None if run_id is None else {str(run_id)} if isinstance(run_id, str) else {str(r) for r in run_id}
    statuses: dict[str, str | None] = {}
    for item in reversed(trace):
        if not isinstance(item, dict):
            continue
        if "run" in item:
            item_run = str((item.get("run") or {}).get("id") or "")
            if allowed_runs is not None and item_run not in allowed_runs:
                continue
            events = item.get("events") or ()
        else:
            item_run = item.get("run_id")
            if allowed_runs is not None and item_run is not None and str(item_run) not in allowed_runs:
                continue
            events = (item,)
        for event in events:
            if not isinstance(event, dict) or not event.get("job_id"):
                continue
            if event.get("outcome") not in (None, "ok") or event.get("tool") in _NON_VIDEO_TOOLS:
                continue
            video_id = str(event["job_id"])
            status = str(event["job_status"]) if event.get("job_status") else statuses.get(video_id)
            statuses[video_id] = status
    return list(statuses.items())


def _collect_videos(
    c, conversation_id: str, run_id: str | list[str] | set[str] | tuple[str, ...] | None = None
) -> list[dict]:
    items = []
    for video_id, status in _conversation_videos(c, conversation_id, run_id=run_id):
        entry: dict = {"job_id": video_id, "status": status}
        if status == "succeeded":
            entry["download_url"] = _video_link(c, video_id)
        items.append(entry)
    return items


def _video_link(c, video_id: str, files: dict | None = None) -> str | None:
    """The signed download link for the video, or None when there is no usable one."""
    if files is None and hasattr(c, "files"):
        try:
            files = c.files(video_id)
        except Exception:  # noqa: S110  (no link: the caller says to try again)
            files = None
    url = files.get("output.mp4") if isinstance(files, dict) else None
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.netloc:
        return None
    if parts.path.rstrip("/").endswith(f"/v1/media/{video_id}"):  # the unsigned form never downloads
        return None
    return url


def _report_videos(
    c, console, conversation_id: str, seen: set[str], run_id: str | list[str] | set[str] | tuple[str, ...] | None = None
) -> None:
    for video_id, status in _conversation_videos(c, conversation_id, run_id=run_id):
        if video_id in seen:
            continue
        if status in ("queued", "running"):
            pending_key = f"pending:{video_id}"
            if pending_key in seen:
                continue
            seen.add(pending_key)
            _say(
                console,
                "Your video is still being made. Check back in a few minutes. "
                f"(watch with `video-studio watch {video_id}`)",
            )
        elif status in ("failed", "cancelled"):
            seen.add(video_id)
            _say(
                console,
                f"Making your video failed ({video_id}); "
                'send another message or try again with `video-studio make "<topic>"`.',
            )
        elif status == "succeeded":
            try:
                files = c.files(video_id)
            except Exception:
                files = None
            link = _video_link(c, video_id, files) if files is not None else None
            if link is None:
                _say(
                    console,
                    "Your video is finished, but I couldn't get the download link right now. "
                    f"Try again in a minute: video-studio show {video_id}",
                )
                continue
            seen.add(video_id)
            _say(
                console,
                f"Your video is ready ({video_id}): watch with `video-studio watch {video_id}`, "
                f"download with `video-studio show {video_id}` — {link}",
            )


def _say(console, text: str, style: str | None = None) -> None:
    # markup off: agent replies may contain square brackets
    console.print(text, style=style, markup=False, highlight=False)
