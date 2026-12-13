"""UI-free helpers for the interactive menu: error messages, charts, job filtering and the doctor checks.

Kept separate from the Textual widgets so every rule here is unit-tested without a terminal.
"""

from __future__ import annotations

import shutil
import statistics
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
from rich.text import Text

from video_studio.client import ClientError
from video_studio.config import DEFAULT_PUBLIC_BASE_URL, PRODUCTION_PUBLIC_BASE_URL

LOCAL_URL = DEFAULT_PUBLIC_BASE_URL
PRODUCTION_URL = PRODUCTION_PUBLIC_BASE_URL
EXAMPLE_TOPICS = [
    "How tides are created by the moon",
    "Why octopuses have three hearts",
    "The science of a perfect night's sleep",
    "How bees make honey",
    "Three habits that make you a faster reader",
]
STAGE_LABELS = [
    ("research", "Research"),
    ("script", "Script"),
    ("media", "Visuals"),
    ("narration", "Narration"),
    ("timeline", "Captions"),
    ("render", "Render"),
]
STATUS_STYLES = {
    "succeeded": "bold #b2edc5 on #214134",
    "failed": "bold #ffbec7 on #4a2932",
    "cancelled": "bold #ffd99f on #4a3724",
    "running": "bold #b3e8f8 on #233e4b",
    "queued": "bold #c5d5ff on #293858",
}
TERMINAL = {"succeeded", "failed", "cancelled"}
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
BLOCKS = " ▁▂▃▄▅▆▇█"


# ---------------------------------------------------------------- errors


def _detail(exc: ClientError) -> str:
    text = str(exc)
    return text.split(": ", 1)[1] if text.startswith("HTTP ") and ": " in text else text


CONCURRENCY_DETAIL = "concurrency limit reached"
CONCURRENCY_HINT = (
    "Your plan's limit of videos are already queued or rendering; wait for one to finish or cancel one. "
    "A batch queues more."
)


def describe_error(exc: BaseException) -> str:
    """One plain sentence for the user. Never a traceback."""
    if isinstance(exc, ClientError):
        detail, code = _detail(exc), exc.status
        if code == 401:
            return f"Not authorized (401): {detail}. Check the API key on the Account screen."
        if code == 403:
            return f"Forbidden (403): {detail}."
        if code == 404:
            return f"Not found (404): {detail}. It does not exist or belongs to another account."
        if code == 409:
            return f"Conflict (409): {detail}."
        if code == 410:
            return f"Gone (410): {detail}. The files were already deleted from the server."
        if code == 422:
            return f"Invalid input (422): {detail}"
        if code == 429:
            wait = f" Retry in {exc.retry_after:.0f} s." if exc.retry_after is not None else ""
            if detail == CONCURRENCY_DETAIL:
                wait = f" {CONCURRENCY_HINT}{wait}"
            return f"Too many requests (429): {detail}.{wait}"
        if code is not None and code >= 500:
            return f"Server error ({code}): {detail}. Try again shortly."
        return detail
    if isinstance(exc, httpx.TimeoutException):
        return "The server did not answer in time (timeout). Check the network or the server."
    if isinstance(exc, httpx.TransportError):
        return f"Cannot reach the server: {exc or type(exc).__name__}. Is it running, and is the URL right?"
    if isinstance(exc, OSError):
        return f"Local file or network error: {exc}"
    return f"Unexpected error ({type(exc).__name__}): {exc}"


# ---------------------------------------------------------------- formatting


def mask_key(key: str | None) -> str:
    if not key:
        return "(none)"
    if len(key) <= 10:
        return "•" * len(key)
    return f"{key[:5]}…{key[-4:]}"


def fmt_seconds(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def status_chip(status: str) -> Text:
    return Text(f" {status} ", style=STATUS_STYLES.get(status, "bold"))


def bar(fraction: float, width: int = 30, color: str | None = None) -> Text:
    """A horizontal bar. Without `color` it reads as a budget: green below 70%, yellow below 90%, red above."""
    fraction = min(max(fraction, 0.0), 1.0)
    filled = round(fraction * width)
    color = color or ("green" if fraction < 0.7 else "yellow" if fraction < 0.9 else "red")
    return Text.assemble(("█" * filled, color), ("░" * (width - filled), "dim"))


def quota_line(label: str, used: float, total: float, unit: str = "", width: int = 30) -> Text:
    fraction = used / total if total else 0.0
    return (
        Text(f"{label:<16}", style="bold")
        + bar(fraction, width)
        + Text(f" {used:g}/{total:g}{unit}  {fraction:.0%}", style="dim")
    )


def bar_chart(rows: list[tuple[str, float]], width: int = 30, fmt: str = "{:g}") -> Text:
    """Horizontal bars, one row per (label, value), scaled to the largest value."""
    out = Text()
    top = max((v for _, v in rows), default=0) or 1
    label_w = max((len(lbl) for lbl, _ in rows), default=0)
    for i, (label, value) in enumerate(rows):
        filled = round(value / top * width)
        out.append(f"{label:<{label_w}} ", style="bold")
        out.append("█" * filled, style=["cyan", "magenta", "green", "yellow", "blue"][i % 5])
        out.append(f" {fmt.format(value)}\n", style="dim")
    return out


def column_chart(values: list[int], height: int = 6, labels: tuple[str, str] | None = None) -> Text:
    """Vertical bars (one column per value) drawn with eighth-blocks, `height` rows tall."""
    out = Text()
    top = max(values, default=0) or 1
    levels = [v / top * height * 8 for v in values]
    for row in range(height - 1, -1, -1):
        # Empty cells are no-break spaces: plain leading spaces are stripped when the widget wraps lines.
        line = "".join(BLOCKS[int(min(8, max(0, lv - row * 8)))] for lv in levels).replace(" ", "\u00a0")
        out.append(line + "\n", style="cyan")
    if labels:
        gap = max(1, len(values) - len(labels[0]) - len(labels[1]))
        out.append(labels[0] + " " * gap + labels[1], style="dim")
    return out


def sparkline(values: list[int]) -> str:
    top = max(values, default=0) or 1
    return "".join(BLOCKS[1 + min(7, v * 8 // (top + 1))] for v in values)


def stage_timeline(job: dict, tick: int = 0) -> Text:
    """research → script → media → narration → captions → render, with done/active/failed/pending marks."""
    status, stage = job["status"], job.get("stage")
    keys = [k for k, _ in STAGE_LABELS]
    if status == "succeeded":
        current = len(keys)
    elif stage in keys:
        current = keys.index(stage)
    else:
        current = 0
    out = Text()
    for i, (_, label) in enumerate(STAGE_LABELS):
        if i:
            out.append(" ── ", style="green" if i <= current else "dim")
        if i < current:
            out.append(f"✔ {label}", style="bold green")
        elif i == current and status == "running":
            out.append(f"{SPIN[tick % len(SPIN)]} {label}", style="bold cyan")
        elif i == current and status in {"failed", "cancelled"}:
            out.append(f"✘ {label}", style="bold red" if status == "failed" else "bold yellow")
        else:
            out.append(f"· {label}", style="dim")
    return out


def eta(progress: float, elapsed: float) -> str:
    if 0.02 < progress < 1:
        return fmt_seconds(elapsed / progress - elapsed)
    return "-"


def caption_cues(timeline: dict) -> list[dict]:
    return sorted((i for i in timeline.get("items", []) if i.get("type") == "caption"), key=lambda i: i["start_ms"])


def caption_preview(timeline: dict, limit: int = 8) -> Text:
    out = Text()
    cues = caption_cues(timeline)
    for c in cues[:limit]:
        out.append(f"{c['start_ms'] / 1000:5.1f}s ", style="dim")
        out.append(f"{c.get('text', '')}\n")
    if len(cues) > limit:
        out.append(f"… {len(cues) - limit} more", style="dim")
    return out


# ---------------------------------------------------------------- library

SORT_KEYS = {
    "created": lambda j: j.get("created_at") or "",
    "status": lambda j: j.get("status") or "",
    "topic": lambda j: (j.get("topic") or "").lower(),
    "template": lambda j: j.get("template") or "",
    "progress": lambda j: float(j.get("progress") or 0),
    "duration": lambda j: (j.get("result") or {}).get("duration_ms") or 0,
}


def filter_jobs(
    jobs: list[dict], text: str = "", status: str = "all", sort: str = "created", descending: bool = True
) -> list[dict]:
    needle = text.strip().lower()
    rows = [
        j
        for j in jobs
        if (status == "all" or j.get("status") == status)
        and (
            not needle
            or needle in (j.get("topic") or "").lower()
            or j.get("id", "").startswith(needle)
            or needle == (j.get("template") or "")
        )
    ]
    return sorted(rows, key=SORT_KEYS.get(sort, SORT_KEYS["created"]), reverse=descending)


# ---------------------------------------------------------------- doctor


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""


def clock_skew(date_header: str | None, now: datetime) -> float | None:
    """Seconds the local clock is ahead of the server (negative: behind). None if the header is unusable."""
    if not date_header:
        return None
    try:
        server = parsedate_to_datetime(date_header)
    except (TypeError, ValueError):
        return None
    if server.tzinfo is None:
        server = server.replace(tzinfo=UTC)
    return (now - server).total_seconds()


def run_doctor(
    client,
    which: Callable[[str], str | None] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    latency_samples: int = 5,
    max_latency_ms: float = 1000,
    max_skew_s: float = 30,
) -> list[Check]:
    """Connectivity, auth, clock skew, local tools and latency. Each check reports, none raises."""
    which = which or shutil.which
    checks: list[Check] = []
    if client is None:
        checks.append(Check("logged in", False, "no server/API key saved: open Account to log in"))
    else:
        checks.append(Check("logged in", True, client.cfg.url))
        try:
            body, _, date = client.probe()
            checks.append(
                Check("API reachable (/health)", body.get("status") == "ok", f"version {body.get('version', '?')}")
            )
            skew = clock_skew(date, now())
            checks.append(
                Check(
                    "clock skew",
                    skew is not None and abs(skew) <= max_skew_s,
                    "server sent no Date header" if skew is None else f"{skew:+.1f} s vs server",
                )
            )
        except Exception as exc:
            checks.append(Check("API reachable (/health)", False, describe_error(exc)))
        try:
            ready = client.ready()
            checks.append(
                Check(
                    "dependencies (/ready)",
                    ready.get("status") == "ok",
                    f"database {ready.get('database', '?')}, redis {ready.get('redis', '?')}, "
                    f"storage {ready.get('storage', '?')}",
                )
            )
        except Exception as exc:
            checks.append(Check("dependencies (/ready)", False, describe_error(exc)))
        try:
            acct = client.account()
            checks.append(Check("API key accepted", True, f"{acct.get('name')} — plan {acct.get('plan')}"))
        except Exception as exc:
            checks.append(Check("API key accepted", False, describe_error(exc)))
        samples = []
        for _ in range(latency_samples):
            try:
                samples.append(client.probe()[1] * 1000)
            except Exception:  # noqa: S112 - a failed sample just counts as missing
                continue
        if samples:
            med = statistics.median(samples)
            checks.append(
                Check("API latency", med <= max_latency_ms, f"median {med:.0f} ms over {len(samples)} requests")
            )
        else:
            checks.append(Check("API latency", False, "no request succeeded"))
    for tool, why in (("ffprobe", "needed to inspect downloaded videos"), ("ffmpeg", "needed for storyboards")):
        path = which(tool)
        checks.append(Check(f"{tool} installed", path is not None, path or f"not on PATH ({why})"))
    return checks
