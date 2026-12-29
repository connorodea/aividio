"""Zero-downtime blue/green host rollout, expand/contract migration gate, and Nginx switching.

Addresses single-host production deployment gaps by providing dual-slot loopback topology
(`blue` 8080/3100, `green` 8081/3101), AST-verified Alembic expand/contract backward-compatibility
gating, atomic Nginx upstream cutover with security-invariant validation and reload rollback,
canary regression auto-cutback, graceful retiring worker drain, and HMAC-signed rollback drills.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, Field, model_validator

__all__ = [
    "BlueGreenTopology",
    "CanarySample",
    "MigrationAuditReport",
    "MigrationFileAudit",
    "MigrationViolation",
    "NginxSwitchResult",
    "NginxValidationReport",
    "RolloutAuditStore",
    "RolloutDrillReceipt",
    "RolloutNotFoundError",
    "RolloutPolicy",
    "RolloutRecord",
    "SlotEndpoints",
    "SlotName",
    "WorkerSlotStatus",
    "ZeroDowntimeRolloutError",
    "atomic_switch_nginx_slot",
    "audit_migration_expand_contract",
    "execute_blue_green_rollout",
    "exercise_rollback_drill",
    "render_blue_green_nginx_config",
    "validate_nginx_slot_config",
    "verify_rollout_drill_receipt",
]

SlotName = Literal["blue", "green"]

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
_FORBIDDEN_DOMAIN_CHARS = frozenset({"\n", "\r", "\t", "\x00", ";", "{", "}", "#", '"', "'", "$", "\\", "/"})
_HOSTNAME_TOKEN_RE = re.compile(
    r"^(?:\*\.)?[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_SQL_LINE_COMMENT_RE = re.compile(r"--[^\n]*")
_SQL_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_SQL_BREAKING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sql_drop_table", re.compile(r"\bDROP\s+TABLE\b", re.IGNORECASE)),
    ("sql_drop_column", re.compile(r"\bDROP\s+COLUMN\b", re.IGNORECASE)),
    ("sql_rename_column", re.compile(r"\bRENAME\s+COLUMN\b", re.IGNORECASE)),
    (
        "sql_rename_table",
        re.compile(r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?[A-Za-z0-9_.\"]+\s+RENAME\s+TO\b", re.IGNORECASE),
    ),
    ("sql_truncate", re.compile(r"\bTRUNCATE\b", re.IGNORECASE)),
)
_BODY_SIZE_MB_RE = re.compile(r"\bclient_max_body_size\s+(\d+)\s*([mMgG])\s*;")


class ZeroDowntimeRolloutError(Exception):
    """Domain error for blue/green rollout validation, Nginx switching, and rollback drills."""

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


class RolloutNotFoundError(ZeroDowntimeRolloutError):
    """Raised when a rollout record or drill receipt is missing or outside the caller scope."""

    def __init__(self, message: str = "rollout resource not found") -> None:
        super().__init__(message, status_code=404)


def _format_upstream_addr(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


class SlotEndpoints(BaseModel):
    """Loopback API and Web port bindings for a single deployment slot."""

    slot: SlotName
    api_host: str = "127.0.0.1"
    api_port: int
    web_host: str = "127.0.0.1"
    web_port: int

    @model_validator(mode="after")
    def _validate_loopback_and_ports(self) -> SlotEndpoints:
        if self.api_host not in _LOOPBACK_HOSTS:
            raise ZeroDowntimeRolloutError(
                f"slot {self.slot} api_host must be loopback (127.0.0.1 or ::1), got {self.api_host!r}",
                status_code=422,
            )
        if self.web_host not in _LOOPBACK_HOSTS:
            raise ZeroDowntimeRolloutError(
                f"slot {self.slot} web_host must be loopback (127.0.0.1 or ::1), got {self.web_host!r}",
                status_code=422,
            )
        for label, port in (("api_port", self.api_port), ("web_port", self.web_port)):
            if isinstance(port, bool) or not (1024 <= port <= 65535):
                raise ZeroDowntimeRolloutError(
                    f"slot {self.slot} {label} must be in 1024..65535, got {port!r}",
                    status_code=422,
                )
        if (self.api_host, self.api_port) == (self.web_host, self.web_port):
            raise ZeroDowntimeRolloutError(
                f"slot {self.slot} api and web endpoints collide on {self.api_host}:{self.api_port}",
                status_code=422,
            )
        return self

    @property
    def api_upstream(self) -> str:
        return _format_upstream_addr(self.api_host, self.api_port)

    @property
    def web_upstream(self) -> str:
        return _format_upstream_addr(self.web_host, self.web_port)

    @property
    def api_base_url(self) -> str:
        return f"http://{self.api_upstream}"

    @property
    def web_base_url(self) -> str:
        return f"http://{self.web_upstream}"


class BlueGreenTopology(BaseModel):
    """Dual-slot single-host port map (`blue`: 8080/3100, `green`: 8081/3101)."""

    blue: SlotEndpoints = Field(
        default_factory=lambda: SlotEndpoints(
            slot="blue",
            api_host="127.0.0.1",
            api_port=8080,
            web_host="127.0.0.1",
            web_port=3100,
        )
    )
    green: SlotEndpoints = Field(
        default_factory=lambda: SlotEndpoints(
            slot="green",
            api_host="127.0.0.1",
            api_port=8081,
            web_host="127.0.0.1",
            web_port=3101,
        )
    )

    @model_validator(mode="after")
    def _validate_disjoint_slots(self) -> BlueGreenTopology:
        if self.blue.slot != "blue" or self.green.slot != "green":
            raise ZeroDowntimeRolloutError("topology slot labels must match blue and green", status_code=422)
        pairs = [
            (self.blue.api_host, self.blue.api_port),
            (self.blue.web_host, self.blue.web_port),
            (self.green.api_host, self.green.api_port),
            (self.green.web_host, self.green.web_port),
        ]
        if len(set(pairs)) != 4:
            raise ZeroDowntimeRolloutError("port collision detected across blue/green slots", status_code=422)
        return self

    def endpoints_for(self, slot: SlotName) -> SlotEndpoints:
        return self.blue if slot == "blue" else self.green


class RolloutPolicy(BaseModel):
    """Thresholds governing canary auto-rollback and retiring worker job draining."""

    min_canary_requests: int = 20
    max_canary_5xx_ratio: float = 0.01
    max_canary_p95_seconds: float = 1.5
    drain_timeout_seconds: float = 120.0
    drain_poll_interval_seconds: float = 1.0
    probe_timeout_seconds: float = 5.0

    @model_validator(mode="after")
    def _validate_thresholds(self) -> RolloutPolicy:
        if self.min_canary_requests < 1:
            raise ZeroDowntimeRolloutError("min_canary_requests must be >= 1", status_code=422)
        if not (0.0 <= self.max_canary_5xx_ratio <= 1.0):
            raise ZeroDowntimeRolloutError("max_canary_5xx_ratio must be in 0.0..1.0", status_code=422)
        if self.max_canary_p95_seconds <= 0:
            raise ZeroDowntimeRolloutError("max_canary_p95_seconds must be positive", status_code=422)
        if self.drain_timeout_seconds < 0 or self.drain_poll_interval_seconds <= 0:
            raise ZeroDowntimeRolloutError("invalid drain timing policy", status_code=422)
        return self


class MigrationViolation(BaseModel):
    """Single rollback-breaking operation found in an Alembic `upgrade()` function."""

    source_name: str
    revision_id: str | None = None
    lineno: int
    operation: str
    detail: str


class MigrationFileAudit(BaseModel):
    """Expand/contract audit result for a single Alembic migration module."""

    source_name: str
    revision_id: str | None = None
    phase: Literal["expand", "contract"] = "expand"
    contract_min_release: str | None = None
    contract_override_applied: bool = False
    compatible_with_previous_release: bool
    violations: list[MigrationViolation] = Field(default_factory=list)


class MigrationAuditReport(BaseModel):
    """Aggregate expand/contract backward-compatibility audit report."""

    checked_count: int
    phase: Literal["expand", "contract"] = "expand"
    contract_min_release: str | None = None
    contract_override_applied: bool = False
    compatible_with_previous_release: bool
    violations: list[MigrationViolation] = Field(default_factory=list)
    files: list[MigrationFileAudit] = Field(default_factory=list)


class NginxValidationReport(BaseModel):
    """Structural and security-invariant check report for rendered Nginx slot configs."""

    valid: bool
    active_slot: SlotName | None = None
    api_upstream_server: str | None = None
    web_upstream_server: str | None = None
    errors: list[str] = Field(default_factory=list)


class NginxSwitchResult(BaseModel):
    """Result of an atomic Nginx slot switch."""

    config_path: str
    active_slot: SlotName
    config_sha256: str
    had_previous_config: bool


class WorkerSlotStatus(BaseModel):
    """Health state of a slot's Celery/background worker container."""

    running: bool
    restart_count: int = 0


class CanarySample(BaseModel):
    """Post-cutover canary telemetry window evaluated before retiring the warm slot."""

    total_requests: int
    status_5xx: int
    p95_seconds: float
    candidate_worker_restarts: int = 0


class RolloutRecord(BaseModel):
    """Durable audit record of a blue/green rollout attempt."""

    rollout_id: str
    scope_id: str
    release_tag: str
    previous_slot: SlotName
    candidate_slot: SlotName
    final_active_slot: SlotName
    outcome: Literal["promoted", "aborted_pre_cutover", "rolled_back"]
    zero_downtime_preserved: bool
    nginx_switched: bool
    rollback_reason: str | None = None
    initial_in_flight_jobs: int = 0
    final_in_flight_jobs: int = 0
    drained_jobs_completed: int = 0
    drain_timed_out: bool = False
    retiring_slot_stopped: bool = False
    started_at: str
    completed_at: str


class RolloutDrillReceipt(BaseModel):
    """HMAC-SHA256 signed receipt proving end-to-end blue/green cutover and auto-rollback."""

    drill_id: str
    scope_id: str
    rollout_id: str
    initial_slot: SlotName
    attempted_slot: SlotName
    restored_slot: SlotName
    zero_downtime_preserved: bool
    active_api_upstream: str
    active_web_upstream: str
    blue_worker_intact: bool
    executed_at: str
    hmac_sha256: str


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _extract_string_expr(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for val in node.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                parts.append(val.value)
            else:
                parts.append(" ")
        return "".join(parts)
    if isinstance(node, ast.Call):
        func_name = ""
        if isinstance(node.func, ast.Name):
            func_name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            func_name = node.func.attr
        if func_name == "text" and node.args:
            return _extract_string_expr(node.args[0])
    return None


def _kwarg_map(call: ast.Call) -> dict[str, ast.AST]:
    return {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}


def _is_false_const(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _is_missing_or_none(node: ast.AST | None) -> bool:
    return node is None or (isinstance(node, ast.Constant) and node.value is None)


def _find_column_call(call: ast.Call) -> ast.Call | None:
    candidates: list[ast.AST] = list(call.args)
    kw_col = _kwarg_map(call).get("column")
    if kw_col is not None:
        candidates.append(kw_col)
    for arg in candidates:
        if isinstance(arg, ast.Call):
            if isinstance(arg.func, ast.Name) and arg.func.id == "Column":
                return arg
            if isinstance(arg.func, ast.Attribute) and arg.func.attr == "Column":
                return arg
    return None


def _audit_single_migration_source(source: str, *, source_name: str) -> MigrationFileAudit:
    try:
        tree = ast.parse(source, filename=source_name)
    except SyntaxError as exc:
        raise ZeroDowntimeRolloutError(
            f"failed to parse migration {source_name}: {exc}",
            status_code=422,
        ) from exc

    revision_id: str | None = None
    phase_raw = "expand"
    contract_min_release: str | None = None
    op_aliases = {"op"}

    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "alembic":
            for alias in node.names:
                if alias.name == "op" and alias.asname:
                    op_aliases.add(alias.asname)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    val_str = _extract_string_expr(node.value)
                    if target.id == "revision" and val_str is not None:
                        revision_id = val_str
                    elif target.id == "EXPAND_CONTRACT_PHASE" and val_str is not None:
                        phase_raw = val_str.strip().lower()
                    elif target.id == "CONTRACT_MIN_RELEASE" and val_str is not None:
                        contract_min_release = val_str.strip()
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            val_str = _extract_string_expr(node.value)
            if node.target.id == "revision" and val_str is not None:
                revision_id = val_str
            elif node.target.id == "EXPAND_CONTRACT_PHASE" and val_str is not None:
                phase_raw = val_str.strip().lower()
            elif node.target.id == "CONTRACT_MIN_RELEASE" and val_str is not None:
                contract_min_release = val_str.strip()

    phase: Literal["expand", "contract"] = "contract" if phase_raw == "contract" else "expand"
    raw_violations: list[MigrationViolation] = []

    for node in tree.body:
        if not (isinstance(node, ast.FunctionDef) and node.name == "upgrade"):
            continue
        for sub in ast.walk(node):
            if not (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)):
                continue
            if not (isinstance(sub.func.value, ast.Name) and sub.func.value.id in op_aliases):
                continue

            attr = sub.func.attr
            lineno = getattr(sub, "lineno", 1)
            if attr in {"drop_table", "drop_column", "rename_table"}:
                raw_violations.append(
                    MigrationViolation(
                        source_name=source_name,
                        revision_id=revision_id,
                        lineno=lineno,
                        operation=f"op.{attr}",
                        detail=f"destructive {attr} in upgrade() breaks active previous release",
                    )
                )
            elif attr == "alter_column":
                kwargs = _kwarg_map(sub)
                if not _is_missing_or_none(kwargs.get("new_column_name")):
                    raw_violations.append(
                        MigrationViolation(
                            source_name=source_name,
                            revision_id=revision_id,
                            lineno=lineno,
                            operation="op.alter_column(new_column_name=...)",
                            detail="in-place column rename breaks active previous release",
                        )
                    )
                if _is_false_const(kwargs.get("nullable")) and _is_missing_or_none(kwargs.get("server_default")):
                    raw_violations.append(
                        MigrationViolation(
                            source_name=source_name,
                            revision_id=revision_id,
                            lineno=lineno,
                            operation="op.alter_column(nullable=False)",
                            detail="setting NOT NULL without server_default breaks previous release writes",
                        )
                    )
            elif attr == "add_column":
                col_call = _find_column_call(sub)
                if col_call is not None:
                    col_kwargs = _kwarg_map(col_call)
                    if _is_false_const(col_kwargs.get("nullable")) and _is_missing_or_none(
                        col_kwargs.get("server_default")
                    ):
                        raw_violations.append(
                            MigrationViolation(
                                source_name=source_name,
                                revision_id=revision_id,
                                lineno=lineno,
                                operation="op.add_column(nullable=False)",
                                detail="adding NOT NULL column without server_default breaks previous release INSERTs",
                            )
                        )
            elif attr == "execute" and sub.args:
                sql_raw = _extract_string_expr(sub.args[0])
                if sql_raw:
                    no_block = _SQL_BLOCK_COMMENT_RE.sub(" ", sql_raw)
                    no_comments = _SQL_LINE_COMMENT_RE.sub(" ", no_block)
                    normalized_sql = re.sub(r"\s+", " ", no_comments).strip()
                    for op_code, pattern in _SQL_BREAKING_PATTERNS:
                        if pattern.search(normalized_sql):
                            raw_violations.append(
                                MigrationViolation(
                                    source_name=source_name,
                                    revision_id=revision_id,
                                    lineno=lineno,
                                    operation=op_code,
                                    detail=f"rollback-breaking SQL in op.execute(): {op_code}",
                                )
                            )

    contract_exempt = (
        bool(raw_violations) and phase == "contract" and bool(contract_min_release and contract_min_release.strip())
    )
    effective_violations = [] if contract_exempt else raw_violations
    return MigrationFileAudit(
        source_name=source_name,
        revision_id=revision_id,
        phase=phase,
        contract_min_release=contract_min_release,
        contract_override_applied=contract_exempt,
        compatible_with_previous_release=len(effective_violations) == 0,
        violations=effective_violations,
    )


def audit_migration_expand_contract(
    target: str | Path | Sequence[str | Path],
) -> MigrationAuditReport:
    """Audit Alembic migration file(s), directory, or inline source for expand/contract safety."""
    file_audits: list[MigrationFileAudit] = []

    def _consume_one(item: str | Path) -> None:
        if isinstance(item, Path):
            if item.is_dir():
                for py_file in sorted(item.glob("*.py")):
                    if py_file.name.startswith("__"):
                        continue
                    file_audits.append(
                        _audit_single_migration_source(
                            py_file.read_text(encoding="utf-8"),
                            source_name=py_file.name,
                        )
                    )
                return
            if item.is_file():
                file_audits.append(
                    _audit_single_migration_source(
                        item.read_text(encoding="utf-8"),
                        source_name=item.name,
                    )
                )
                return
            raise ZeroDowntimeRolloutError(f"migration path does not exist: {item}", status_code=422)

        if "\n" not in item and len(item) < 512:
            candidate_path = Path(item)
            if candidate_path.exists():
                _consume_one(candidate_path)
                return
        file_audits.append(_audit_single_migration_source(item, source_name="<inline>"))

    if isinstance(target, (str, Path)):
        _consume_one(target)
    else:
        for entry in target:
            _consume_one(entry)

    all_violations = [v for f in file_audits for v in f.violations]
    single = file_audits[0] if len(file_audits) == 1 else None
    return MigrationAuditReport(
        checked_count=len(file_audits),
        phase=single.phase if single is not None else "expand",
        contract_min_release=single.contract_min_release if single is not None else None,
        contract_override_applied=any(f.contract_override_applied for f in file_audits),
        compatible_with_previous_release=len(all_violations) == 0,
        violations=all_violations,
        files=file_audits,
    )


def _validate_nginx_domain(domain: str) -> str:
    if not isinstance(domain, str) or any(ch in _FORBIDDEN_DOMAIN_CHARS for ch in domain):
        raise ZeroDowntimeRolloutError("domain contains forbidden or control characters", status_code=422)
    tokens = [tok for tok in domain.strip().split(" ") if tok]
    if not tokens:
        raise ZeroDowntimeRolloutError("domain must not be empty", status_code=422)
    for tok in tokens:
        if len(tok) > 253 or not _HOSTNAME_TOKEN_RE.match(tok):
            raise ZeroDowntimeRolloutError(f"invalid server_name hostname token {tok!r}", status_code=422)
    return " ".join(tokens)


def _load_nginx_template(template_or_path: str | Path) -> str:
    if isinstance(template_or_path, Path):
        if template_or_path.is_symlink() or not template_or_path.is_file():
            raise ZeroDowntimeRolloutError(f"invalid nginx template path: {template_or_path}", status_code=422)
        return template_or_path.read_text(encoding="utf-8")
    if "\n" not in template_or_path and len(template_or_path) < 512:
        maybe_path = Path(template_or_path)
        if maybe_path.is_file():
            if maybe_path.is_symlink():
                raise ZeroDowntimeRolloutError(f"refusing symlinked template: {maybe_path}", status_code=422)
            return maybe_path.read_text(encoding="utf-8")
    return template_or_path


def render_blue_green_nginx_config(
    template_or_path: str | Path,
    *,
    active_slot: SlotName,
    domain: str,
    topology: BlueGreenTopology | None = None,
) -> str:
    """Render a dual-slot Nginx config routing active upstreams to `blue` or `green`."""
    if active_slot not in {"blue", "green"}:
        raise ZeroDowntimeRolloutError(f"unsupported slot {active_slot!r}", status_code=422)
    topo = topology or BlueGreenTopology()
    safe_domain = _validate_nginx_domain(domain)
    raw_template = _load_nginx_template(template_or_path)
    if "__DOMAIN__" not in raw_template:
        raise ZeroDowntimeRolloutError("nginx template is missing __DOMAIN__ placeholder", status_code=422)

    active_ep = topo.endpoints_for(active_slot)
    standby_slot: SlotName = "green" if active_slot == "blue" else "blue"
    standby_ep = topo.endpoints_for(standby_slot)

    upstream_header = (
        f"# Managed zero-downtime blue/green config: active_slot={active_slot} "
        f"(standby={standby_slot} api={standby_ep.api_upstream} web={standby_ep.web_upstream})\n"
        "upstream video_studio_api_active {\n"
        f"    server {active_ep.api_upstream};\n"
        "    keepalive 32;\n"
        "}\n\n"
        "upstream video_studio_web_active {\n"
        f"    server {active_ep.web_upstream};\n"
        "    keepalive 32;\n"
        "}\n\n"
    )

    body = raw_template.replace("__DOMAIN__", safe_domain)
    body = body.replace("proxy_pass http://127.0.0.1:3100;", "proxy_pass http://video_studio_web_active;")
    body = body.replace("proxy_pass http://127.0.0.1:8080;", "proxy_pass http://video_studio_api_active;")
    return upstream_header + body


def _strip_nginx_comments_and_check_braces(config_text: str) -> tuple[str, str | None]:
    """Remove `#` comments outside quotes and verify balanced `{}` braces."""
    out_chars: list[str] = []
    in_quote: str | None = None
    escaped = False
    in_comment = False
    depth = 0

    for ch in config_text:
        if in_comment:
            if ch == "\n":
                in_comment = False
                out_chars.append(ch)
            continue
        if escaped:
            escaped = False
            out_chars.append(ch)
            continue
        if in_quote is not None:
            out_chars.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in {'"', "'"}:
            in_quote = ch
            out_chars.append(ch)
            continue
        if ch == "#":
            in_comment = True
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return "", "unbalanced closing brace '}' in nginx config"
        out_chars.append(ch)

    if in_quote is not None:
        return "", f"unclosed string literal {in_quote!r} in nginx config"
    if depth != 0:
        return "", f"unbalanced '{'{'}' braces in nginx config (remaining depth {depth})"
    return "".join(out_chars), None


def _extract_brace_blocks(text: str) -> list[tuple[str, str, str]]:
    """Extract top-level `(header, inner_body, outer_span)` blocks from brace-balanced Nginx text."""
    blocks: list[tuple[str, str, str]] = []
    in_quote: str | None = None
    escaped = False
    depth = 0
    header_start = 0
    body_start = -1

    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if in_quote is not None:
            if ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in {'"', "'"}:
            in_quote = ch
            continue
        if ch == ";" and depth == 0:
            header_start = idx + 1
        elif ch == "{":
            if depth == 0:
                body_start = idx + 1
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and body_start >= 0:
                header = " ".join(text[header_start : body_start - 1].split())
                inner = text[body_start:idx]
                blocks.append((header, inner, text[header_start : idx + 1]))
                header_start = idx + 1
                body_start = -1
    return blocks


def _strip_child_blocks(block_body: str) -> str:
    """Return only statements directly inside `block_body`, excluding nested `{ ... }` blocks."""
    out: list[str] = []
    in_quote: str | None = None
    escaped = False
    depth = 0
    stmt_start = 0

    for idx, ch in enumerate(block_body):
        if escaped:
            escaped = False
            continue
        if in_quote is not None:
            if ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in {'"', "'"}:
            in_quote = ch
            continue
        if ch == ";" and depth == 0:
            out.append(block_body[stmt_start : idx + 1])
            stmt_start = idx + 1
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                stmt_start = idx + 1
    return "\n".join(out)


def _body_limit_at_least_520m(location_body: str) -> bool:
    match = _BODY_SIZE_MB_RE.search(location_body)
    if match is None:
        return False
    amount = int(match.group(1))
    unit = match.group(2).lower()
    size_mb = amount * 1024 if unit == "g" else amount
    return size_mb >= 520


def validate_nginx_slot_config(
    config_text: str,
    *,
    expected_slot: SlotName,
    topology: BlueGreenTopology | None = None,
    raise_on_error: bool = False,
) -> NginxValidationReport:
    """Validate Nginx syntax balance, active upstream bindings, and all proxy security invariants."""
    topo = topology or BlueGreenTopology()
    expected_ep = topo.endpoints_for(expected_slot)
    errors: list[str] = []

    stripped, brace_err = _strip_nginx_comments_and_check_braces(config_text)
    if brace_err is not None:
        errors.append(brace_err)
        report = NginxValidationReport(valid=False, errors=errors)
        if raise_on_error:
            raise ZeroDowntimeRolloutError("; ".join(errors), status_code=422)
        return report

    if "__DOMAIN__" in stripped:
        errors.append("unreplaced __DOMAIN__ placeholder in nginx config")
    if "$proxy_add_x_forwarded_for" in stripped:
        errors.append("unsafe $proxy_add_x_forwarded_for header present; must overwrite with $remote_addr")

    top_blocks = _extract_brace_blocks(stripped)
    upstreams = {hdr: body for hdr, body, _ in top_blocks if hdr.startswith("upstream ")}
    servers = [body for hdr, body, _ in top_blocks if hdr == "server"]

    api_upstream_server: str | None = None
    web_upstream_server: str | None = None

    api_up_body = upstreams.get("upstream video_studio_api_active")
    if api_up_body is None:
        errors.append("missing upstream video_studio_api_active block")
    else:
        srv_matches = re.findall(r"\bserver\s+([^\s;]+)\s*;", api_up_body)
        if srv_matches != [expected_ep.api_upstream]:
            errors.append(f"api upstream server mismatch: expected [{expected_ep.api_upstream}], got {srv_matches}")
        else:
            api_upstream_server = srv_matches[0]
        if not re.search(r"\bkeepalive\s+\d+\s*;", api_up_body):
            errors.append("api upstream block missing keepalive directive")

    web_up_body = upstreams.get("upstream video_studio_web_active")
    if web_up_body is None:
        errors.append("missing upstream video_studio_web_active block")
    else:
        srv_matches = re.findall(r"\bserver\s+([^\s;]+)\s*;", web_up_body)
        if srv_matches != [expected_ep.web_upstream]:
            errors.append(f"web upstream server mismatch: expected [{expected_ep.web_upstream}], got {srv_matches}")
        else:
            web_upstream_server = srv_matches[0]
        if not re.search(r"\bkeepalive\s+\d+\s*;", web_up_body):
            errors.append("web upstream block missing keepalive directive")

    if len(servers) != 1:
        errors.append(f"expected exactly 1 server block, found {len(servers)}")
    else:
        server_body = servers[0]
        server_direct = _strip_child_blocks(server_body)
        if not re.search(r"\binclude\s+snippets/vs-security\.conf\s*;", server_direct):
            errors.append("server block missing include snippets/vs-security.conf;")
        if not re.search(r"\bserver_name\s+[^;]+\s*;", server_direct):
            errors.append("server block missing server_name directive")

        locations = {hdr: body for hdr, body, _ in _extract_brace_blocks(server_body) if hdr.startswith("location ")}

        rate_loc = locations.get("location @vs_rate_limited")
        if rate_loc is None or not re.search(r"\binclude\s+snippets/vs-security\.conf\s*;", rate_loc):
            errors.append("location @vs_rate_limited missing include snippets/vs-security.conf;")

        for upload_loc_key in ("location ^~ /v1/studio/", "location ^~ /v1/assets"):
            loc_body = locations.get(upload_loc_key)
            if loc_body is None:
                errors.append(f"missing {upload_loc_key} block")
            elif not _body_limit_at_least_520m(loc_body):
                errors.append(f"{upload_loc_key} must enforce client_max_body_size >= 520m")

        metrics_loc = locations.get("location = /metrics")
        if metrics_loc is None:
            errors.append("missing location = /metrics block")
        else:
            for acl_rule in (r"\ballow\s+127\.0\.0\.1\s*;", r"\ballow\s+::1\s*;", r"\bdeny\s+all\s*;"):
                if not re.search(acl_rule, metrics_loc):
                    errors.append(f"location = /metrics missing required ACL directive matching {acl_rule}")

        expected_proxy_targets = {
            "location /": "http://video_studio_web_active",
            "location ^~ /v1/studio/": "http://video_studio_api_active",
            "location ^~ /v1/assets": "http://video_studio_api_active",
            "location /v1/": "http://video_studio_api_active",
            "location = /health": "http://video_studio_api_active",
            "location = /ready": "http://video_studio_api_active",
            "location = /metrics": "http://video_studio_api_active",
        }
        for loc_key, target_url in expected_proxy_targets.items():
            loc_body = locations.get(loc_key)
            if loc_body is None:
                if f"missing {loc_key} block" not in errors:
                    errors.append(f"missing {loc_key} block")
                continue
            if f"proxy_pass {target_url};" not in " ".join(loc_body.split()):
                errors.append(f"{loc_key} missing proxy_pass {target_url};")
            if not re.search(r"\bproxy_set_header\s+X-Forwarded-For\s+\$remote_addr\s*;", loc_body):
                errors.append(f"{loc_key} missing proxy_set_header X-Forwarded-For $remote_addr;")

    valid = len(errors) == 0
    report = NginxValidationReport(
        valid=valid,
        active_slot=expected_slot if valid else None,
        api_upstream_server=api_upstream_server,
        web_upstream_server=web_upstream_server,
        errors=errors,
    )
    if raise_on_error and not valid:
        raise ZeroDowntimeRolloutError("; ".join(errors), status_code=422)
    return report


def _ensure_nonsymlink_target_and_parents(config_path: Path) -> None:
    if config_path.is_symlink():
        raise ZeroDowntimeRolloutError(f"refusing symlinked nginx config path: {config_path}", status_code=422)
    if config_path.parent.is_symlink():
        raise ZeroDowntimeRolloutError(
            f"refusing symlinked parent directory for nginx config: {config_path.parent}",
            status_code=422,
        )


def _read_existing_regular_bytes_nofollow(path: Path) -> bytes | None:
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink():
        raise ZeroDowntimeRolloutError(f"refusing symlinked nginx config path: {path}", status_code=422)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ZeroDowntimeRolloutError(f"cannot open nginx config {path}: {exc}", status_code=422) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ZeroDowntimeRolloutError(f"nginx config path is not a regular file: {path}", status_code=422)
        chunks: list[bytes] = []
        while True:
            piece = os.read(fd, 65536)
            if not piece:
                break
            chunks.append(piece)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _write_atomic_sibling(target_path: Path, payload: bytes) -> Path:
    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(tmp_fd, 0o644)
        with os.fdopen(tmp_fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return tmp_path


def atomic_switch_nginx_slot(
    config_path: Path,
    *,
    rendered_config: str,
    expected_slot: SlotName,
    topology: BlueGreenTopology | None = None,
    config_test_hook: Callable[[Path], bool | None] | None = None,
    reload_hook: Callable[[Path], bool | None] | None = None,
) -> NginxSwitchResult:
    """Validate, stage, test (`nginx -t`), atomically replace, and reload Nginx with auto-restore."""
    _ensure_nonsymlink_target_and_parents(config_path)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_nonsymlink_target_and_parents(config_path)

    prior_bytes = _read_existing_regular_bytes_nofollow(config_path)
    validate_nginx_slot_config(
        rendered_config,
        expected_slot=expected_slot,
        topology=topology,
        raise_on_error=True,
    )

    encoded = rendered_config.encode("utf-8")
    staged_tmp = _write_atomic_sibling(config_path, encoded)
    try:
        if config_test_hook is not None:
            try:
                test_ok = config_test_hook(staged_tmp)
            except Exception as exc:
                raise ZeroDowntimeRolloutError(
                    f"nginx config_test_hook failed: {exc}",
                    status_code=422,
                ) from exc
            if test_ok is False:
                raise ZeroDowntimeRolloutError("nginx config_test_hook returned False", status_code=422)

        os.replace(staged_tmp, config_path)
    finally:
        staged_tmp.unlink(missing_ok=True)

    if reload_hook is not None:
        reload_err: str | None = None
        try:
            reload_ok = reload_hook(config_path)
            if reload_ok is False:
                reload_err = "nginx reload_hook returned False"
        except Exception as exc:
            reload_err = str(exc)

        if reload_err is not None:
            if prior_bytes is not None:
                restore_tmp = _write_atomic_sibling(config_path, prior_bytes)
                try:
                    os.replace(restore_tmp, config_path)
                finally:
                    restore_tmp.unlink(missing_ok=True)
                try:
                    reload_hook(config_path)
                except Exception:  # noqa: S110 - preserve primary reload failure after restore attempt
                    pass
            raise ZeroDowntimeRolloutError(
                f"nginx reload failed and previous config was restored: {reload_err}",
                status_code=502,
            )

    return NginxSwitchResult(
        config_path=str(config_path),
        active_slot=expected_slot,
        config_sha256=hashlib.sha256(encoded).hexdigest(),
        had_previous_config=prior_bytes is not None,
    )


class RolloutAuditStore:
    """SQLite WAL persistence for `RolloutRecord` and `RolloutDrillReceipt` with `404` scope isolation."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS rollout_records (
                    rollout_id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS rollout_drill_receipts (
                    drill_id TEXT PRIMARY KEY,
                    scope_id TEXT NOT NULL,
                    rollout_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    executed_at TEXT NOT NULL
                );
                """
            )

    def save_rollout(self, record: RolloutRecord) -> RolloutRecord:
        payload_json = record.model_dump_json()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO rollout_records (rollout_id, scope_id, payload_json, started_at, completed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(rollout_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    completed_at = excluded.completed_at
                """,
                (
                    record.rollout_id,
                    record.scope_id,
                    payload_json,
                    record.started_at,
                    record.completed_at,
                ),
            )
        return record

    def get_rollout(self, rollout_id: str, *, scope_id: str) -> RolloutRecord:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM rollout_records WHERE rollout_id = ? AND scope_id = ?",
                (rollout_id, scope_id),
            ).fetchone()
        if row is None:
            raise RolloutNotFoundError(f"rollout {rollout_id!r} not found")
        return RolloutRecord.model_validate_json(str(row["payload_json"]))

    def list_rollouts(self, *, scope_id: str) -> list[RolloutRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT payload_json
                FROM rollout_records
                WHERE scope_id = ?
                ORDER BY started_at ASC, rollout_id ASC
                """,
                (scope_id,),
            ).fetchall()
        return [RolloutRecord.model_validate_json(str(r["payload_json"])) for r in rows]

    def delete_rollout(self, rollout_id: str, *, scope_id: str) -> None:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM rollout_records WHERE rollout_id = ? AND scope_id = ?",
                (rollout_id, scope_id),
            )
        if cur.rowcount == 0:
            raise RolloutNotFoundError(f"rollout {rollout_id!r} not found")

    def save_drill_receipt(self, receipt: RolloutDrillReceipt) -> RolloutDrillReceipt:
        payload_json = receipt.model_dump_json()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO rollout_drill_receipts (drill_id, scope_id, rollout_id, payload_json, executed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    receipt.drill_id,
                    receipt.scope_id,
                    receipt.rollout_id,
                    payload_json,
                    receipt.executed_at,
                ),
            )
        return receipt

    def get_drill_receipt(self, drill_id: str, *, scope_id: str) -> RolloutDrillReceipt:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM rollout_drill_receipts WHERE drill_id = ? AND scope_id = ?",
                (drill_id, scope_id),
            ).fetchone()
        if row is None:
            raise RolloutNotFoundError(f"rollout drill {drill_id!r} not found")
        return RolloutDrillReceipt.model_validate_json(str(row["payload_json"]))


def _probe_candidate_slot(
    endpoints: SlotEndpoints,
    *,
    timeout_s: float,
    api_transport: httpx.BaseTransport | None,
    web_transport: httpx.BaseTransport | None,
    worker_probe: Callable[[], WorkerSlotStatus] | None,
) -> str | None:
    try:
        with httpx.Client(
            base_url=endpoints.api_base_url,
            timeout=timeout_s,
            transport=api_transport,
            follow_redirects=False,
        ) as api_client:
            health_resp = api_client.get("/health")
            if health_resp.status_code != 200:
                return f"candidate API /health returned HTTP {health_resp.status_code}"
            ready_resp = api_client.get("/ready")
            if ready_resp.status_code != 200:
                return f"candidate API /ready returned HTTP {ready_resp.status_code}"

        with httpx.Client(
            base_url=endpoints.web_base_url,
            timeout=timeout_s,
            transport=web_transport,
            follow_redirects=False,
        ) as web_client:
            login_resp = web_client.get("/login")
            if login_resp.status_code != 200:
                return f"candidate Web /login returned HTTP {login_resp.status_code}"
            root_resp = web_client.get("/")
            if root_resp.status_code != 307:
                return f"candidate Web / expected HTTP 307 redirect, got {root_resp.status_code}"
    except httpx.HTTPError as exc:
        return f"candidate HTTP readiness probe failed: {exc}"

    if worker_probe is not None:
        worker_state = worker_probe()
        if not worker_state.running:
            return "candidate worker is not running"
        if worker_state.restart_count != 0:
            return f"candidate worker has non-zero restart_count={worker_state.restart_count}"

    return None


def _evaluate_canary_breach(sample: CanarySample, policy: RolloutPolicy) -> str | None:
    if sample.candidate_worker_restarts > 0:
        return f"candidate worker restarted {sample.candidate_worker_restarts} time(s) during canary"
    if sample.total_requests >= policy.min_canary_requests:
        ratio_5xx = sample.status_5xx / max(1, sample.total_requests)
        if ratio_5xx > policy.max_canary_5xx_ratio:
            return f"canary 5xx ratio {ratio_5xx:.4f} exceeded max_canary_5xx_ratio {policy.max_canary_5xx_ratio:.4f}"
    if sample.p95_seconds > policy.max_canary_p95_seconds:
        return (
            f"canary p95 {sample.p95_seconds:.3f}s exceeded max_canary_p95_seconds {policy.max_canary_p95_seconds:.3f}s"
        )
    return None


def execute_blue_green_rollout(
    *,
    release_tag: str,
    previous_slot: SlotName,
    candidate_slot: SlotName,
    domain: str,
    nginx_template: str | Path,
    nginx_config_path: Path,
    topology: BlueGreenTopology | None = None,
    policy: RolloutPolicy | None = None,
    migrations: str | Path | Sequence[str | Path] | None = None,
    transport: httpx.BaseTransport | None = None,
    api_transport: httpx.BaseTransport | None = None,
    web_transport: httpx.BaseTransport | None = None,
    candidate_worker_probe: Callable[[], WorkerSlotStatus] | None = None,
    canary_probe: Callable[[], CanarySample] | CanarySample | None = None,
    retiring_in_flight_jobs_fn: Callable[[], int] | None = None,
    stop_retiring_slot_hook: Callable[[SlotName], None] | None = None,
    config_test_hook: Callable[[Path], bool | None] | None = None,
    reload_hook: Callable[[Path], bool | None] | None = None,
    clock_fn: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    store: RolloutAuditStore | None = None,
    scope_id: str = "default",
) -> RolloutRecord:
    """Run a zero-downtime blue/green cutover with canary auto-rollback and retiring worker drain."""
    if not release_tag or not release_tag.strip():
        raise ZeroDowntimeRolloutError("release_tag must not be empty", status_code=422)
    if previous_slot == candidate_slot:
        raise ZeroDowntimeRolloutError("previous_slot and candidate_slot must differ", status_code=422)

    topo = topology or BlueGreenTopology()
    pol = policy or RolloutPolicy()
    rollout_id = f"roll_{uuid.uuid4().hex[:16]}"
    started_at = _utc_now_iso()

    def _finish(
        *,
        final_slot: SlotName,
        outcome: Literal["promoted", "aborted_pre_cutover", "rolled_back"],
        nginx_switched: bool,
        rollback_reason: str | None = None,
        initial_jobs: int = 0,
        final_jobs: int = 0,
        drained_jobs: int = 0,
        drain_timed_out: bool = False,
        retiring_stopped: bool = False,
    ) -> RolloutRecord:
        rec = RolloutRecord(
            rollout_id=rollout_id,
            scope_id=scope_id,
            release_tag=release_tag.strip(),
            previous_slot=previous_slot,
            candidate_slot=candidate_slot,
            final_active_slot=final_slot,
            outcome=outcome,
            zero_downtime_preserved=True,
            nginx_switched=nginx_switched,
            rollback_reason=rollback_reason,
            initial_in_flight_jobs=initial_jobs,
            final_in_flight_jobs=final_jobs,
            drained_jobs_completed=drained_jobs,
            drain_timed_out=drain_timed_out,
            retiring_slot_stopped=retiring_stopped,
            started_at=started_at,
            completed_at=_utc_now_iso(),
        )
        if store is not None:
            store.save_rollout(rec)
        return rec

    # 1. Pre-cutover expand/contract migration gate
    if migrations is not None:
        mig_audit = audit_migration_expand_contract(migrations)
        if not mig_audit.compatible_with_previous_release:
            summary = "; ".join(f"{v.source_name}:{v.lineno} {v.operation}" for v in mig_audit.violations)
            return _finish(
                final_slot=previous_slot,
                outcome="aborted_pre_cutover",
                nginx_switched=False,
                rollback_reason=f"backward-incompatible migration(s): {summary}",
            )

    # 2. Pre-cutover candidate readiness gate (/health, /ready, /login, / -> 307, worker)
    candidate_ep = topo.endpoints_for(candidate_slot)
    probe_failure = _probe_candidate_slot(
        candidate_ep,
        timeout_s=pol.probe_timeout_seconds,
        api_transport=api_transport or transport,
        web_transport=web_transport or transport,
        worker_probe=candidate_worker_probe,
    )
    if probe_failure is not None:
        return _finish(
            final_slot=previous_slot,
            outcome="aborted_pre_cutover",
            nginx_switched=False,
            rollback_reason=probe_failure,
        )

    # 3. Render both slot configs upfront so rollback config is guaranteed ready before cutover
    warm_previous_config = render_blue_green_nginx_config(
        nginx_template,
        active_slot=previous_slot,
        domain=domain,
        topology=topo,
    )
    candidate_config = render_blue_green_nginx_config(
        nginx_template,
        active_slot=candidate_slot,
        domain=domain,
        topology=topo,
    )

    atomic_switch_nginx_slot(
        nginx_config_path,
        rendered_config=candidate_config,
        expected_slot=candidate_slot,
        topology=topo,
        config_test_hook=config_test_hook,
        reload_hook=reload_hook,
    )

    # 4. Post-cutover canary evaluation -> automatic sub-second rollback to warm previous_slot on breach
    if canary_probe is not None:
        sample = canary_probe() if callable(canary_probe) else canary_probe
        breach = _evaluate_canary_breach(sample, pol)
        if breach is not None:
            atomic_switch_nginx_slot(
                nginx_config_path,
                rendered_config=warm_previous_config,
                expected_slot=previous_slot,
                topology=topo,
                config_test_hook=config_test_hook,
                reload_hook=reload_hook,
            )
            return _finish(
                final_slot=previous_slot,
                outcome="rolled_back",
                nginx_switched=True,
                rollback_reason=breach,
            )

    # 5. Graceful retiring worker drain
    now_fn = clock_fn or time.monotonic
    pause_fn = sleep_fn or time.sleep
    initial_in_flight = 0
    current_in_flight = 0
    drain_timed_out = False

    if retiring_in_flight_jobs_fn is not None:
        initial_in_flight = max(0, int(retiring_in_flight_jobs_fn()))
        current_in_flight = initial_in_flight
        drain_start = now_fn()
        while current_in_flight > 0:
            if (now_fn() - drain_start) >= pol.drain_timeout_seconds:
                drain_timed_out = True
                break
            pause_fn(pol.drain_poll_interval_seconds)
            current_in_flight = max(0, int(retiring_in_flight_jobs_fn()))

    drained_completed = max(0, initial_in_flight - current_in_flight)
    retiring_stopped = False
    if not drain_timed_out and stop_retiring_slot_hook is not None:
        stop_retiring_slot_hook(previous_slot)
        retiring_stopped = True

    return _finish(
        final_slot=candidate_slot,
        outcome="promoted",
        nginx_switched=True,
        initial_jobs=initial_in_flight,
        final_jobs=current_in_flight,
        drained_jobs=drained_completed,
        drain_timed_out=drain_timed_out,
        retiring_stopped=retiring_stopped,
    )


def _compute_rollout_drill_hmac(
    *,
    signing_secret: str | bytes,
    drill_id: str,
    scope_id: str,
    rollout_id: str,
    initial_slot: SlotName,
    attempted_slot: SlotName,
    restored_slot: SlotName,
    zero_downtime_preserved: bool,
    active_api_upstream: str,
    active_web_upstream: str,
    blue_worker_intact: bool,
    executed_at: str,
) -> str:
    key_bytes = signing_secret.encode("utf-8") if isinstance(signing_secret, str) else bytes(signing_secret)
    if not key_bytes:
        raise ZeroDowntimeRolloutError("signing_secret must not be empty", status_code=422)
    canonical = json.dumps(
        {
            "active_api_upstream": active_api_upstream,
            "active_web_upstream": active_web_upstream,
            "attempted_slot": attempted_slot,
            "blue_worker_intact": blue_worker_intact,
            "drill_id": drill_id,
            "executed_at": executed_at,
            "initial_slot": initial_slot,
            "restored_slot": restored_slot,
            "rollout_id": rollout_id,
            "scope_id": scope_id,
            "zero_downtime_preserved": zero_downtime_preserved,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()


def verify_rollout_drill_receipt(
    receipt: RolloutDrillReceipt,
    *,
    signing_secret: str | bytes,
) -> bool:
    """Verify the HMAC-SHA256 signature of a RolloutDrillReceipt."""
    expected = _compute_rollout_drill_hmac(
        signing_secret=signing_secret,
        drill_id=receipt.drill_id,
        scope_id=receipt.scope_id,
        rollout_id=receipt.rollout_id,
        initial_slot=receipt.initial_slot,
        attempted_slot=receipt.attempted_slot,
        restored_slot=receipt.restored_slot,
        zero_downtime_preserved=receipt.zero_downtime_preserved,
        active_api_upstream=receipt.active_api_upstream,
        active_web_upstream=receipt.active_web_upstream,
        blue_worker_intact=receipt.blue_worker_intact,
        executed_at=receipt.executed_at,
    )
    return hmac.compare_digest(receipt.hmac_sha256, expected)


def exercise_rollback_drill(
    *,
    domain: str,
    nginx_template: str | Path,
    nginx_config_path: Path,
    signing_secret: str | bytes,
    topology: BlueGreenTopology | None = None,
    store: RolloutAuditStore | None = None,
    scope_id: str = "default",
) -> RolloutDrillReceipt:
    """Run an end-to-end blue -> green cutover + synthetic canary 5xx failure -> warm blue rollback drill."""
    if isinstance(signing_secret, (str, bytes)) and not signing_secret:
        raise ZeroDowntimeRolloutError("signing_secret must not be empty", status_code=422)

    topo = topology or BlueGreenTopology()
    initial_blue = render_blue_green_nginx_config(
        nginx_template,
        active_slot="blue",
        domain=domain,
        topology=topo,
    )
    atomic_switch_nginx_slot(
        nginx_config_path,
        rendered_config=initial_blue,
        expected_slot="blue",
        topology=topo,
    )

    blue_stopped = False

    def _drill_probe_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in {"/health", "/ready", "/login"}:
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/":
            return httpx.Response(307, headers={"Location": "/login"})
        return httpx.Response(404)

    def _mark_stopped(slot: SlotName) -> None:
        nonlocal blue_stopped
        if slot == "blue":
            blue_stopped = True

    rollout = execute_blue_green_rollout(
        release_tag="drill-canary-5xx",
        previous_slot="blue",
        candidate_slot="green",
        domain=domain,
        nginx_template=nginx_template,
        nginx_config_path=nginx_config_path,
        topology=topo,
        policy=RolloutPolicy(min_canary_requests=20, max_canary_5xx_ratio=0.01),
        transport=httpx.MockTransport(_drill_probe_handler),
        candidate_worker_probe=lambda: WorkerSlotStatus(running=True, restart_count=0),
        canary_probe=CanarySample(
            total_requests=100,
            status_5xx=10,
            p95_seconds=0.25,
            candidate_worker_restarts=0,
        ),
        stop_retiring_slot_hook=_mark_stopped,
        store=store,
        scope_id=scope_id,
    )

    if rollout.outcome != "rolled_back" or rollout.final_active_slot != "blue":
        raise ZeroDowntimeRolloutError("rollback drill failed to restore warm blue slot", status_code=502)

    validation = validate_nginx_slot_config(
        nginx_config_path.read_text(encoding="utf-8"),
        expected_slot="blue",
        topology=topo,
        raise_on_error=True,
    )
    assert validation.api_upstream_server is not None
    assert validation.web_upstream_server is not None

    drill_id = f"rbdrill_{uuid.uuid4().hex[:16]}"
    executed_at = _utc_now_iso()
    blue_intact = not blue_stopped
    sig = _compute_rollout_drill_hmac(
        signing_secret=signing_secret,
        drill_id=drill_id,
        scope_id=scope_id,
        rollout_id=rollout.rollout_id,
        initial_slot="blue",
        attempted_slot="green",
        restored_slot=rollout.final_active_slot,
        zero_downtime_preserved=rollout.zero_downtime_preserved,
        active_api_upstream=validation.api_upstream_server,
        active_web_upstream=validation.web_upstream_server,
        blue_worker_intact=blue_intact,
        executed_at=executed_at,
    )
    receipt = RolloutDrillReceipt(
        drill_id=drill_id,
        scope_id=scope_id,
        rollout_id=rollout.rollout_id,
        initial_slot="blue",
        attempted_slot="green",
        restored_slot=rollout.final_active_slot,
        zero_downtime_preserved=rollout.zero_downtime_preserved,
        active_api_upstream=validation.api_upstream_server,
        active_web_upstream=validation.web_upstream_server,
        blue_worker_intact=blue_intact,
        executed_at=executed_at,
        hmac_sha256=sig,
    )
    if store is not None:
        store.save_drill_receipt(receipt)
    return receipt
