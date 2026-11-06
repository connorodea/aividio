"""Generate lane.yaml files for already-running lanes (spec 7.1).

Inputs are the context-checkpoint background registry plus each lane directory's ``run.sh`` and
``PROMPT.md``. This module only writes lane files; it never imports them into the kanban board and it
never starts anything.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import yaml
from pydantic import ValidationError

from lanes_mcp.guards import Refused, check_litigation
from lanes_mcp.schemas import Lane, load_lane

PROMPT_FILE = "PROMPT.md"

_PREFERRED = {
    "claude",
    "codex",
    "fanout",
    "modal",
    "ssh",
    "systemd-run",
    "python",
    "python3",
    "uv",
    "bash",
    "sh",
    "node",
    "npm",
    "pnpm",
    "make",
    "cargo",
    "go",
    "pytest",
}
_IGNORE_PREFIXES = (
    "#",
    "set ",
    "export ",
    "unset ",
    "trap ",
    "echo ",
    "wait",
    "cd ",
    "mkdir ",
    "rmdir ",
    "touch ",
    "chmod ",
    "chown ",
    "ulimit ",
    "source ",
    ". ",
    "do",
    "done",
    "fi",
    "then",
    "else",
    "}",
)


class GenerationError(ValueError):
    """A lane directory or bg entry cannot be turned into a valid lane.yaml."""


@dataclass(frozen=True)
class RunInfo:
    runtime: str
    command: str | None
    workdir: str | None
    host: str | None = None
    prompt_file: str | None = None
    model: str | None = None


@dataclass
class GenerationReport:
    written: list[Path] = field(default_factory=list)
    planned: list[Path] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    refused: list[tuple[str, str]] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.refused and not self.errors

    def summary(self) -> str:
        return (
            f"lane.yaml generator: {len(self.written)} written, {len(self.planned)} planned, "
            f"{len(self.skipped)} skipped, {len(self.refused)} refused, {len(self.errors)} errors"
        )


def slugify(text: str) -> str:
    """LANE_ID-compatible slug: lowercase, [a-z0-9-], starts alphanumeric, max 63 chars."""
    s = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    s = re.sub(r"^-+", "", s)[:63].rstrip("-")
    return s


def is_lane_dir(path: Path) -> bool:
    return (Path(path) / "run.sh").is_file()


def discover_lane_dirs(roots: list[Path]) -> list[Path]:
    """Find lane directories directly under each root and one level deeper."""
    found: list[Path] = []
    for raw in roots:
        root = Path(raw).expanduser()
        if not root.is_dir():
            continue
        if is_lane_dir(root):
            found.append(root)
        for child in sorted(root.glob("*/")):
            if is_lane_dir(child):
                found.append(child)
        for child in sorted(root.glob("*/*/")):
            if is_lane_dir(child):
                found.append(child)
    return _dedupe(found)


def load_bg(path: Path) -> list[dict]:
    """Read a context-checkpoint registry (or ``bg list --json`` output)."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise GenerationError(f"{p}: not found")
    text = p.read_text()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = yaml.safe_load(text)
    if isinstance(data, list):
        return [e for e in data if isinstance(e, dict)]
    if isinstance(data, dict):
        entries = data.get("background", [])
        if isinstance(entries, list):
            return [e for e in entries if isinstance(e, dict)]
        return []
    raise GenerationError(f"{p}: expected a background list")


def parse_run_sh(text: str, lane_dir: Path) -> RunInfo:
    """Best-effort parse of a lane's run.sh: runtime, workdir, command/prompt and model."""
    workdir: str | None = None
    candidates: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line == "&":
            continue
        if line.startswith(("cd ", "cd\t")):
            parts = _split(line)
            if len(parts) > 1 and not parts[1].startswith("$"):
                p = Path(parts[1]).expanduser()
                if not p.is_absolute():
                    p = lane_dir / p
                workdir = str(p)
            continue
        if line.startswith(_IGNORE_PREFIXES):
            continue
        cmd = _clean_command(line)
        if cmd:
            candidates.append(cmd)

    if not candidates:
        raise GenerationError(f"{lane_dir}: run.sh has no runnable command")

    command = _pick_main(candidates)
    low = command.lower()
    runtime = "mac"
    host: str | None = None

    if re.search(r"(?<![\w-])(fanout|modal)(?![\w-])", low):
        runtime = "modal"
        prompt_file, model = None, None
    elif low.startswith("ssh ") or re.search(r"(?<![\w-])(systemd-run|systemctl)(?![\w-])", low):
        runtime = "vps"
        host, remote = _ssh_target(command)
        if host:
            command = remote
            remote_cd = re.search(r"(?:^|&&|;)\s*cd\s+([^\s;&]+)", remote)
            if remote_cd and remote_cd.group(1).startswith("/"):
                workdir = remote_cd.group(1)
        else:
            host = "local"
        prompt_file, model = None, None
    else:
        prompt_file, model = None, None
        if re.search(r"(?<![\w-])claude(?![\w-])", low):
            model = _model(command)
            if (lane_dir / PROMPT_FILE).is_file():
                prompt_file = PROMPT_FILE
                command = None

    return RunInfo(
        runtime=runtime,
        command=command,
        workdir=workdir or str(lane_dir),
        host=host,
        prompt_file=prompt_file,
        model=model,
    )


def _split(line: str) -> list[str]:
    try:
        return shlex.split(line, comments=False, posix=True)
    except ValueError:
        return line.split()


def _clean_command(line: str) -> str:
    cmd = re.split(r"\s(?:2>|&>|>)", line, maxsplit=1)[0]
    cmd = re.sub(r"\s*&\s*$", "", cmd).strip()
    cmd = re.sub(r"^(?:nohup|exec)\s+", "", cmd)
    cmd = re.sub(r"^(?:env\s+)?(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)+", "", cmd)
    return cmd.strip()


def _pick_main(candidates: list[str]) -> str:
    for cmd in candidates:
        parts = _split(cmd)
        if parts and Path(parts[0]).name in _PREFERRED:
            return cmd
    return candidates[0]


def _model(command: str) -> str | None:
    m = re.search(r"(?:--model|-m)[=\s]+([^\s]+)", command)
    return m.group(1) if m else None


def _ssh_target(command: str) -> tuple[str | None, str]:
    parts = _split(command)
    if not parts or parts[0] != "ssh":
        return None, command
    i = 1
    with_value = {"-o", "-p", "-i", "-l", "-F", "-J", "-b", "-c", "-D", "-E", "-L", "-R", "-W"}
    while i < len(parts):
        token = parts[i]
        if token in with_value:
            i += 2
            continue
        if token.startswith("-"):
            i += 1
            continue
        return token, " ".join(parts[i + 1 :]).strip()
    return None, command


def _dedupe(paths: list[Path]) -> list[Path]:
    seen: set[Path] = set()
    out: list[Path] = []
    for p in paths:
        rp = Path(p).expanduser().resolve()
        if rp not in seen:
            seen.add(rp)
            out.append(rp)
    return out


def _paths_in(text: str | None) -> list[Path]:
    if not text:
        return []
    out: list[Path] = []
    for token in _split(str(text)):
        if token.startswith(("/", "~/")):
            out.append(Path(token).expanduser())
    return out


def find_lane_dir(entry: dict, candidates: list[Path]) -> Path | None:
    """Resolve a bg entry to its lane directory (run.sh + optional PROMPT.md)."""
    dirs = _dedupe(candidates)
    for key in ("lane_dir", "workdir"):
        for p in _paths_in(entry.get(key)):
            for cand in (p, p.parent):
                if cand.is_dir() and is_lane_dir(cand):
                    return cand
    for key in ("result_path", "check", "relaunch", "what"):
        for p in _paths_in(entry.get(key)):
            for cand in (p, p.parent):
                if cand.is_dir() and is_lane_dir(cand):
                    return cand
    wanted = {entry.get("id"), slugify(entry.get("id") or "")}
    for cand in dirs:
        if cand.name in wanted or slugify(cand.name) in wanted:
            return cand
    return None


def _goal(entry: dict, prompt_text: str | None, lane_id: str) -> str:
    what = " ".join(str(entry.get("what") or "").split())
    if what:
        return what[:160]
    if prompt_text:
        for line in prompt_text.splitlines():
            line = line.strip().lstrip("#").strip()
            if line:
                return line[:160]
    return f"imported running lane {lane_id}"


def build_lane(
    entry: dict,
    lane_dir: Path,
    *,
    approved: date | None = None,
) -> Lane:
    lane_dir = Path(lane_dir)
    if not is_lane_dir(lane_dir):
        raise GenerationError(f"{lane_dir}: no run.sh")
    lane_id = slugify(str(entry.get("id") or lane_dir.name))
    if not lane_id:
        raise GenerationError(f"{entry.get('id')!r}: id does not slug to a valid lane id")

    prompt_path = lane_dir / PROMPT_FILE
    prompt_text = prompt_path.read_text() if prompt_path.is_file() else None
    info = parse_run_sh((lane_dir / "run.sh").read_text(), lane_dir)
    source = f"context-checkpoint bg:{entry.get('id')}" if entry.get("id") else "connor"

    data = {
        "schema": "aividio.lane/v1",
        "id": lane_id,
        "goal": _goal(entry, prompt_text, lane_id),
        "owner": "Connor",
        # Only Connor's stated date counts (spec 4.3: missing = needs_connor before launch). The bg
        # entry's added_at is when an agent registered the process, not an approval.
        "approved": approved.isoformat() if approved else None,
        "source": source,
        "runtime": info.runtime,
        "host": info.host,
        "workdir": info.workdir,
        "command": info.command,
        "prompt_file": info.prompt_file,
        "model": info.model,
        "deploy_rule": None,
        "budget_usd_month": 20,
        "max_runtime_h": 6,
        "max_retries": 2,
        "done_when": {"result_status_in": ["LIVE", "STOP"]},
        "heartbeat_file": "heartbeat",
        "result_file": "RESULT.yaml",
        "hard_rules": ["litigation_hold", "no_deploy", "no_delete", "no_force_push"],
    }
    try:
        lane = Lane.model_validate(data)
    except ValidationError as e:
        raise GenerationError(f"{lane_id}: {str(e)[:300]}") from e

    check_litigation(
        lane.id,
        lane.goal,
        lane.source,
        lane.workdir,
        lane.command,
        lane.host,
        prompt_text,
    )
    return lane


def _dump(lane: Lane) -> str:
    payload = lane.model_dump(mode="json", by_alias=True, exclude_none=True)
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)


def generate(
    bg_paths: list[Path],
    lane_dirs: list[Path] | None = None,
    *,
    out_root: Path,
    approved: date | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> GenerationReport:
    """Write ``<out_root>/<id>/lane.yaml`` for each active process in the given bg registries."""
    report = GenerationReport()
    candidates = _dedupe(list(lane_dirs or []))
    entries: list[dict] = []
    for path in bg_paths:
        try:
            entries.extend(load_bg(Path(path)))
        except (GenerationError, OSError) as e:
            report.errors.append((str(path), str(e)))

    out_root = Path(out_root)
    for entry in entries:
        if entry.get("status", "active") != "active" or entry.get("kind") != "process":
            continue
        raw_id = str(entry.get("id") or "")
        lane_dir = find_lane_dir(entry, candidates)
        if lane_dir is None:
            report.errors.append((raw_id or "?", "no lane directory with run.sh matched this bg entry"))
            continue
        try:
            lane = build_lane(entry, lane_dir, approved=approved)
        except Refused as e:
            report.refused.append((raw_id or lane_dir.name, str(e)))
            continue
        except (GenerationError, OSError) as e:
            report.errors.append((raw_id or lane_dir.name, str(e)))
            continue

        dest = out_root / lane.id / "lane.yaml"
        if dest.exists() and not force:
            report.skipped.append((lane.id, f"{dest} already exists (use --force to replace)"))
            continue
        if dry_run:
            report.planned.append(dest)
            continue

        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".yaml.tmp")
        try:
            tmp.write_text(_dump(lane))
            load_lane(tmp)
            tmp.replace(dest)
        except (ValidationError, ValueError, OSError) as e:
            tmp.unlink(missing_ok=True)
            report.errors.append((lane.id, f"validation/write failed: {str(e)[:300]}"))
            continue
        report.written.append(dest)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lanes-gen",
        description="Generate lane.yaml files for today's running lanes from context-checkpoint bg entries.",
    )
    parser.add_argument(
        "--bg",
        action="append",
        type=Path,
        help="context-checkpoint SESSION_RESOURCES.json or `bg list --json` output (repeatable)",
    )
    parser.add_argument(
        "--lane-dir", action="append", type=Path, default=[], help="lane directory with run.sh (repeatable)"
    )
    parser.add_argument(
        "--search-root",
        action="append",
        type=Path,
        default=[],
        help="root to scan for */run.sh and */*/run.sh (repeatable)",
    )
    parser.add_argument("--out", type=Path, default=Path("lanes"), help="lanes root to write into")
    parser.add_argument("--approved", type=date.fromisoformat, default=None, help="approved date override")
    parser.add_argument("--force", action="store_true", help="replace an existing lane.yaml")
    parser.add_argument("--dry-run", action="store_true", help="validate and plan, write nothing")
    args = parser.parse_args(argv)

    bg_paths = args.bg or [Path(".agent/SESSION_RESOURCES.json")]
    search_roots = args.search_root or ([] if args.lane_dir else [Path.cwd()])
    lane_dirs = list(args.lane_dir) + discover_lane_dirs(search_roots)
    report = generate(
        bg_paths,
        lane_dirs,
        out_root=args.out,
        approved=args.approved,
        force=args.force,
        dry_run=args.dry_run,
    )
    for lane_id, reason in report.refused:
        print(f"refused {lane_id}: {reason}", file=sys.stderr)
    for lane_id, reason in report.errors:
        print(f"error {lane_id}: {reason}", file=sys.stderr)
    for lane_id, reason in report.skipped:
        print(f"skipped {lane_id}: {reason}", file=sys.stderr)
    print(report.summary())
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
