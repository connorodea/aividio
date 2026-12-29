"""Git history secret scanner, cross-ecosystem license/AST compliance auditor, and scan store.

Implements `prod-readiness-2026-11-11.json` security & supply-chain controls using ONLY
Python 3.13 stdlib + `pydantic`:

1. Zero-echo secret scanning across git commit history (`scan_git_history_secrets`) and
   symlink-safe working trees (`scan_working_tree_secrets`) with `.gitleaksignore` fingerprint
   suppression (`parse_gitleaksignore`). Raw secret values are NEVER stored or echoed; only
   SHA-256 digests and masked previews are retained.
2. Pure-stdlib supply-chain compliance auditing (`audit_supply_chain_compliance`) covering
   `pyproject.toml` runtime licenses, `web/package.json` + `web/pnpm-lock.yaml` registry/tarball
   integrity, in-process Python AST copyleft import boundaries, and `THIRD_PARTY_NOTICES.md`
   adapted-file attribution headers.
3. HMAC-SHA256 scan attestations (`sign_security_scan_attestation`,
   `verify_security_scan_attestation`) and SQLite WAL persistence (`SecurityScanStore`) with
   strict `404` `SecurityScanNotFoundError` scope isolation.
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import hmac
import importlib.metadata as importlib_metadata
import json
import math
import os
import re
import sqlite3
import subprocess
import threading
import tomllib
import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

LicenseVerdict = Literal["ALLOW", "WARN", "DENY"]

FORBIDDEN_AST_IMPORT_ROOTS: frozenset[str] = frozenset(
    {
        "phonemizer",
        "piper",
        "remotion",
        "cap",
        "cv2",
        "opencv",
        "scenedetect",
    }
)

REQUIRED_NOTICE_UPSTREAMS: tuple[str, ...] = (
    "MoneyPrinterTurbo",
    "Anthropic",
    "Strawberry",
    "Voicebox",
)

ADAPTED_ATTRIBUTION_FILES: tuple[tuple[str, str], ...] = (
    ("src/video_studio/script_text.py", "MoneyPrinterTurbo"),
    ("src/video_studio/providers/pixabay.py", "MoneyPrinterTurbo"),
)

DEFAULT_SCAN_EXCLUDES: tuple[str, ...] = (
    "uv.lock",
    "*/uv.lock",
    "pnpm-lock.yaml",
    "*/pnpm-lock.yaml",
    "package-lock.json",
    "*/package-lock.json",
    "*.min.js",
    "*.min.css",
    "*.svg",
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.webp",
    "*.gif",
    "*.mp4",
    "*.mov",
    "*.wav",
    "*.mp3",
    "*.woff",
    "*.woff2",
    "*.ttf",
    "src/video_studio/graphics/vendor/*",
    "legacy/*",
    "tests/*",
)

_WALK_PRUNE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "node_modules",
        ".next",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "legacy",
        "dist",
        "build",
    }
)

_PLACEHOLDER_SUBSTRINGS: tuple[str, ...] = (
    "example",
    "placeholder",
    "dummy",
    "fake",
    "redacted",
    "changeme",
    "replace_me",
    "replace-me",
    "your-",
    "your_",
    "000000",
    "111111",
    "aaaaaa",
    "xxxxxx",
    "test-key",
    "test_key",
    "sample",
)

_URL_PLACEHOLDER_PASSWORDS: frozenset[str] = frozenset(
    {
        "postgres",
        "password",
        "pass",
        "secret",
        "changeme",
        "example",
        "test",
        "admin",
        "guest",
        "[redacted]",
        "redacted",
    }
)

_DENY_LICENSE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bagpl|affero", re.IGNORECASE),
    re.compile(r"\bsspl|server side public", re.IGNORECASE),
    re.compile(r"\bbusl|business source", re.IGNORECASE),
    re.compile(r"polyform[\s-]*noncommercial", re.IGNORECASE),
    re.compile(r"cc[\s-]*by[\s-]*nc|non[\s-]?commercial", re.IGNORECASE),
)
_GPL_PATTERN = re.compile(r"(?<![lL])\bgpl|(?<!lesser )general public license", re.IGNORECASE)
_LGPL_PATTERN = re.compile(r"\blgpl|lesser general public", re.IGNORECASE)

_PEP508_NAME_RE = re.compile(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
_PEP508_EXTRAS_RE = re.compile(r"^\s*[A-Za-z0-9._-]+\s*\[([^\]]+)\]")
_EXTRA_MARKER_RE = re.compile(r"""extra\s*==\s*['"]([^'"]+)['"]""")
_HEX_DIGEST_RE = re.compile(r"^[0-9a-fA-F]{24,128}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_SAFE_REV_RE = re.compile(r"^[A-Za-z0-9._/~^-]{1,200}$")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS security_history_reports (
    scan_id TEXT PRIMARY KEY,
    scope_id TEXT NOT NULL,
    passed INTEGER NOT NULL,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sec_hist_scope_created
    ON security_history_reports (scope_id, created_at);

CREATE TABLE IF NOT EXISTS security_attestations (
    attestation_id TEXT PRIMARY KEY,
    scope_id TEXT NOT NULL,
    overall_passed INTEGER NOT NULL,
    signature_hex TEXT NOT NULL,
    attestation_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sec_att_scope_created
    ON security_attestations (scope_id, created_at);
"""


def _join(*parts: str) -> str:
    return "".join(parts)


def _build_secret_rules() -> tuple[tuple[str, re.Pattern[str]], ...]:
    pem_kw = _join("PRIVATE", " KEY")
    llm_prefix = _join("s", "k", "-")
    gh_pat = _join("gh", "p", "_")
    gh_fine = _join("github", "_pat_")
    aws_ak = _join("AK", "IA")
    slack_p = _join("xo", "x")
    resend_p = _join("r", "e", "_")

    return (
        (
            "pem-private-key",
            re.compile(rf"(-----BEGIN (?:RSA |EC |DSA |OPENSSH )?{pem_kw}-----)"),
        ),
        (
            "api-secret-token",
            re.compile(rf"\b({llm_prefix}(?:live-|test-|proj-|ant-)?[A-Za-z0-9_-]{{20,}})\b"),
        ),
        (
            "github-pat",
            re.compile(rf"\b({gh_pat}[A-Za-z0-9]{{24,}}|{gh_fine}[A-Za-z0-9_]{{24,}})\b"),
        ),
        (
            "aws-access-key-id",
            re.compile(rf"\b({aws_ak}[0-9A-Z]{{16}})\b"),
        ),
        (
            "slack-api-token",
            re.compile(rf"\b({slack_p}[baprs]-[A-Za-z0-9-]{{20,}})\b"),
        ),
        (
            "resend-api-token",
            re.compile(rf"\b({resend_p}[A-Za-z0-9_]{{24,}})\b"),
        ),
    )


_SECRET_TOKEN_RULES = _build_secret_rules()
_CREDENTIAL_URL_RE = re.compile(
    r"\b(?:postgres(?:ql)?|mysql|redis|rediss|amqp|amqps|https?)://"
    r"([^/\s:@]{1,64}):([^/\s@]{8,128})@[A-Za-z0-9.-]+"
)
_HIGH_ENTROPY_ASSIGNMENT_RE = re.compile(
    r"""(?i)\b(?:api[_-]?key|secret[_-]?key|signing[_-]?secret|client[_-]?secret|"""
    r"""access[_-]?token|auth[_-]?token|private[_-]?key|password)\b"""
    r"""\s*[:=]\s*["']([^"'\s]{24,})["']"""
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_identifier(value: str, field_name: str) -> str:
    cleaned = value.strip() if isinstance(value, str) else ""
    if not cleaned or len(cleaned) > 128 or "\x00" in cleaned:
        raise SecurityScanError(f"Invalid {field_name}: must be 1..128 printable chars", status_code=422)
    return cleaned


def _norm_pkg_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    length = len(value)
    counts = Counter(value)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def _is_plausible_secret_value(candidate: str) -> bool:
    lower = candidate.lower()
    if any(p in lower for p in _PLACEHOLDER_SUBSTRINGS):
        return False
    if _HEX_DIGEST_RE.fullmatch(candidate) or _UUID_RE.fullmatch(candidate):
        return False
    if candidate.startswith(("${", "{{", "<", "/", "./", "../", "http://", "https://", "data:")):
        return False
    if "/" in candidate and candidate.count("/") >= 2:
        return False
    has_upper = any(ch.isupper() for ch in candidate)
    has_lower = any(ch.islower() for ch in candidate)
    has_digit = any(ch.isdigit() for ch in candidate)
    return sum((has_upper, has_lower, has_digit)) >= 2


class SecurityScanError(RuntimeError):
    """Raised when security scan inputs violate validation or symlink-safety boundaries (`422`)."""

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


class SecurityScanNotFoundError(SecurityScanError):
    """Raised when a scan report or attestation does not exist in the caller's scope (`404`)."""

    def __init__(self, resource: str, identifier: str) -> None:
        super().__init__(f"{resource} '{identifier}' not found", status_code=404)
        self.resource = resource
        self.identifier = identifier


class SecretFinding(BaseModel):
    """Zero-echo secret detection record (stores SHA-256 digest and masked preview ONLY)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rule_id: str
    file_path: str
    line_number: int = Field(ge=1)
    commit_sha: str | None = None
    secret_sha256: str
    masked_preview: str
    entropy_bits: float = Field(ge=0.0)
    fingerprint: str


class GitleaksIgnoreEntry(BaseModel):
    """Parsed `.gitleaksignore` fingerprint entry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    raw: str
    commit_sha: str | None = None
    file_path: str
    rule_id: str
    line_number: int = Field(ge=1)


class GitHistoryScanReport(BaseModel):
    """Result of scanning git commit history for leaked credentials."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scan_id: str
    repo_root: str
    commits_scanned: int = Field(ge=0)
    findings: list[SecretFinding]
    ignored_fingerprint_count: int = Field(default=0, ge=0)
    stale_ignore_entries: list[str] = Field(default_factory=list)
    passed: bool
    scanned_at: str = Field(default_factory=_utc_now_iso)


class WorkingTreeScanReport(BaseModel):
    """Result of scanning working-tree files for leaked credentials."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scan_id: str
    root_dir: str
    files_scanned: int = Field(ge=0)
    findings: list[SecretFinding]
    ignored_fingerprint_count: int = Field(default=0, ge=0)
    passed: bool
    scanned_at: str = Field(default_factory=_utc_now_iso)


class PackageLicenseInput(BaseModel):
    """Explicit package license descriptor for supply-chain evaluation and testing."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    version: str = "0.0.0"
    license_expression: str | None = None
    license_field: str | None = None
    classifiers: list[str] = Field(default_factory=list)


class PackageLicenseRecord(BaseModel):
    """Classified runtime package license verdict."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    version: str
    license_text: str
    verdict: LicenseVerdict


class SupplyChainComplianceReport(BaseModel):
    """Cross-ecosystem Python + frontend + AST copyleft + attribution compliance report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scan_id: str
    repo_root: str
    python_packages: list[PackageLicenseRecord]
    ast_copyleft_violations: list[str]
    attribution_violations: list[str]
    frontend_violations: list[str]
    violations: list[str]
    passed: bool
    scanned_at: str = Field(default_factory=_utc_now_iso)


class SecurityScanAttestation(BaseModel):
    """HMAC-SHA256 signed attestation over combined secret and supply-chain scan reports."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    attestation_id: str
    scope_id: str
    history_scan_id: str
    working_tree_scan_id: str
    compliance_scan_id: str
    commits_scanned: int = Field(ge=0)
    files_scanned: int = Field(ge=0)
    history_findings_count: int = Field(ge=0)
    working_tree_findings_count: int = Field(ge=0)
    compliance_violations_count: int = Field(ge=0)
    overall_passed: bool
    created_at: str
    signature_hex: str


def _make_secret_finding(
    *,
    raw_token: str,
    rule_id: str,
    file_path: str,
    line_number: int,
    commit_sha: str | None,
) -> SecretFinding:
    digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    preview = f"{raw_token[:2]}***{raw_token[-2:]}" if len(raw_token) >= 8 else "[REDACTED]"
    entropy = round(_shannon_entropy(raw_token), 3)
    fp = (
        f"{commit_sha}:{file_path}:{rule_id}:{line_number}"
        if commit_sha is not None
        else f"{file_path}:{rule_id}:{line_number}"
    )
    return SecretFinding(
        rule_id=rule_id,
        file_path=file_path,
        line_number=line_number,
        commit_sha=commit_sha,
        secret_sha256=digest,
        masked_preview=preview,
        entropy_bits=entropy,
        fingerprint=fp,
    )


def _scan_line_for_secrets(
    line: str,
    *,
    file_path: str,
    line_number: int,
    commit_sha: str | None,
) -> list[SecretFinding]:
    if not line or len(line) > 8192:
        return []
    if "gitleaks:allow" in line or "pragma: allowlist secret" in line:
        return []

    findings: list[SecretFinding] = []
    seen_digests: set[str] = set()

    for rule_id, pattern in _SECRET_TOKEN_RULES:
        for match in pattern.finditer(line):
            tok = match.group(1)
            if rule_id != "pem-private-key" and any(p in tok.lower() for p in _PLACEHOLDER_SUBSTRINGS):
                continue
            finding = _make_secret_finding(
                raw_token=tok,
                rule_id=rule_id,
                file_path=file_path,
                line_number=line_number,
                commit_sha=commit_sha,
            )
            if finding.secret_sha256 not in seen_digests:
                seen_digests.add(finding.secret_sha256)
                findings.append(finding)

    for url_match in _CREDENTIAL_URL_RE.finditer(line):
        user_part, pw_part = url_match.group(1), url_match.group(2)
        pw_lower = pw_part.lower()
        if (
            pw_lower in _URL_PLACEHOLDER_PASSWORDS
            or pw_lower == user_part.lower()
            or pw_part.startswith(("$", "<", "{", "%"))
            or any(p in pw_lower for p in _PLACEHOLDER_SUBSTRINGS)
        ):
            continue
        finding = _make_secret_finding(
            raw_token=pw_part,
            rule_id="credential-in-url",
            file_path=file_path,
            line_number=line_number,
            commit_sha=commit_sha,
        )
        if finding.secret_sha256 not in seen_digests:
            seen_digests.add(finding.secret_sha256)
            findings.append(finding)

    for assign_match in _HIGH_ENTROPY_ASSIGNMENT_RE.finditer(line):
        candidate = assign_match.group(1)
        if _shannon_entropy(candidate) >= 4.3 and _is_plausible_secret_value(candidate):
            finding = _make_secret_finding(
                raw_token=candidate,
                rule_id="high-entropy-secret",
                file_path=file_path,
                line_number=line_number,
                commit_sha=commit_sha,
            )
            if finding.secret_sha256 not in seen_digests:
                seen_digests.add(finding.secret_sha256)
                findings.append(finding)

    return findings


def parse_gitleaksignore(path: Path) -> list[GitleaksIgnoreEntry]:
    """Parse `.gitleaksignore` 4-part (`commit:path:rule:line`) and 3-part (`path:rule:line`) rules."""
    target = Path(path)
    if target.is_symlink() or target.parent.is_symlink():
        raise SecurityScanError(f"Refusing symlinked gitleaksignore file: {target}", status_code=422)
    if not target.exists():
        return []
    if not target.is_file():
        raise SecurityScanError(f"gitleaksignore path is not a regular file: {target}", status_code=422)

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags)
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            raw_text = handle.read()
    except OSError as exc:
        raise SecurityScanError(f"Failed reading gitleaksignore: {exc}", status_code=422) from exc

    entries: list[GitleaksIgnoreEntry] = []
    for line_idx, raw_line in enumerate(raw_text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split(":")
        if len(parts) < 3:
            raise SecurityScanError(
                f"Malformed gitleaksignore entry at line {line_idx}",
                status_code=422,
            )
        try:
            line_num = int(parts[-1])
        except ValueError as exc:
            raise SecurityScanError(
                f"Invalid line number in gitleaksignore at line {line_idx}",
                status_code=422,
            ) from exc
        rule_id = parts[-2]
        if len(parts) >= 4 and re.fullmatch(r"[0-9a-fA-F]{7,40}", parts[0]):
            commit_sha: str | None = parts[0]
            file_path = ":".join(parts[1:-2])
        else:
            commit_sha = None
            file_path = ":".join(parts[:-2])
        entries.append(
            GitleaksIgnoreEntry(
                raw=stripped,
                commit_sha=commit_sha,
                file_path=file_path,
                rule_id=rule_id,
                line_number=line_num,
            )
        )
    return entries


def _matches_ignore_entry(finding: SecretFinding, entry: GitleaksIgnoreEntry) -> bool:
    if entry.raw == finding.fingerprint:
        return True
    if (
        entry.commit_sha is None
        and entry.file_path == finding.file_path
        and entry.rule_id == finding.rule_id
        and entry.line_number == finding.line_number
    ):
        return True
    # Upstream gitleaks rule-name aliases in existing `.gitleaksignore` files
    if (
        entry.commit_sha is not None
        and entry.commit_sha == finding.commit_sha
        and entry.file_path == finding.file_path
        and entry.line_number == finding.line_number
        and entry.rule_id in {"generic-api-key", "curl-auth-header"}
    ):
        return True
    return False


def _is_path_excluded(rel_path: str, exclude_globs: Sequence[str]) -> bool:
    normalized = rel_path.replace("\\", "/").lstrip("./")
    return any(fnmatch.fnmatch(normalized, pat) for pat in exclude_globs)


def scan_git_history_secrets(
    repo_root: Path,
    *,
    rev_range: str | None = None,
    max_commits: int | None = None,
    gitleaksignore_path: Path | None = None,
    exclude_globs: Sequence[str] = DEFAULT_SCAN_EXCLUDES,
) -> GitHistoryScanReport:
    """Scan git commit history (`git log -p --unified=0`) for historical secret leaks."""
    root = Path(repo_root)
    if root.is_symlink() or not root.exists() or not root.is_dir():
        raise SecurityScanError(f"Invalid or symlinked repository root: {root}", status_code=422)
    if not (root / ".git").exists():
        raise SecurityScanError(f"Directory is not a git repository or worktree: {root}", status_code=422)

    ignore_entries = parse_gitleaksignore(gitleaksignore_path) if gitleaksignore_path is not None else []

    cmd: list[str] = [
        "git",
        "-C",
        str(root),
        "log",
        "--format=__COMMIT__%H",
        "-p",
        "--no-color",
        "--unified=0",
    ]
    if max_commits is not None:
        if isinstance(max_commits, bool) or not isinstance(max_commits, int) or max_commits < 1:
            raise SecurityScanError("max_commits must be a positive integer", status_code=422)
        cmd.append(f"-n{max_commits}")
    if rev_range is not None:
        if not _SAFE_REV_RE.fullmatch(rev_range) or rev_range.startswith("-"):
            raise SecurityScanError("Invalid rev_range specification", status_code=422)
        cmd.append(rev_range)

    proc = subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        # Empty newly initialized repo with zero commits returns non-zero on `git log`
        if "does not have any commits yet" in proc.stderr:
            return GitHistoryScanReport(
                scan_id=f"ghs_{uuid.uuid4().hex}",
                repo_root=str(root),
                commits_scanned=0,
                findings=[],
                ignored_fingerprint_count=0,
                stale_ignore_entries=[],
                passed=True,
            )
        raise SecurityScanError(f"git log failed: {proc.stderr.strip()[:200]}", status_code=422)

    scanned_commits: list[str] = []
    raw_findings: list[SecretFinding] = []
    current_commit: str | None = None
    current_file: str | None = None
    in_diff = False
    msg_line_no = 0
    new_line_no = 0

    for line in proc.stdout.splitlines():
        if line.startswith("__COMMIT__"):
            current_commit = line[len("__COMMIT__") :].strip()
            scanned_commits.append(current_commit)
            current_file = None
            in_diff = False
            msg_line_no = 0
            new_line_no = 0
            continue

        if current_commit is None:
            continue

        if line.startswith("diff --git "):
            in_diff = True
            current_file = None
            new_line_no = 0
            continue

        if not in_diff:
            if line.strip():
                msg_line_no += 1
                raw_findings.extend(
                    _scan_line_for_secrets(
                        line,
                        file_path="<commit-message>",
                        line_number=msg_line_no,
                        commit_sha=current_commit,
                    )
                )
            continue

        if line.startswith("+++ "):
            target_spec = line[4:].strip()
            if target_spec == "/dev/null":
                current_file = None
            elif target_spec.startswith("b/"):
                current_file = target_spec[2:]
            else:
                current_file = target_spec
            continue

        if line.startswith("--- "):
            continue

        hunk_match = _HUNK_HEADER_RE.match(line)
        if hunk_match is not None:
            new_line_no = int(hunk_match.group(1))
            continue

        if current_file is None or new_line_no <= 0:
            continue

        if line.startswith("+"):
            if not _is_path_excluded(current_file, exclude_globs):
                raw_findings.extend(
                    _scan_line_for_secrets(
                        line[1:],
                        file_path=current_file,
                        line_number=new_line_no,
                        commit_sha=current_commit,
                    )
                )
            new_line_no += 1
        elif line.startswith(" "):
            new_line_no += 1

    active_findings: list[SecretFinding] = []
    matched_entry_indices: set[int] = set()
    ignored_count = 0

    for finding in raw_findings:
        matched = False
        for idx, entry in enumerate(ignore_entries):
            if _matches_ignore_entry(finding, entry):
                matched = True
                matched_entry_indices.add(idx)
        if matched:
            ignored_count += 1
        else:
            active_findings.append(finding)

    scanned_set = set(scanned_commits)
    stale_entries = [
        entry.raw
        for idx, entry in enumerate(ignore_entries)
        if idx not in matched_entry_indices and (entry.commit_sha is None or entry.commit_sha in scanned_set)
    ]

    return GitHistoryScanReport(
        scan_id=f"ghs_{uuid.uuid4().hex}",
        repo_root=str(root),
        commits_scanned=len(scanned_commits),
        findings=active_findings,
        ignored_fingerprint_count=ignored_count,
        stale_ignore_entries=stale_entries,
        passed=len(active_findings) == 0,
    )


def scan_working_tree_secrets(
    root_dir: Path,
    *,
    gitleaksignore_path: Path | None = None,
    exclude_globs: Sequence[str] = DEFAULT_SCAN_EXCLUDES,
    max_file_bytes: int = 2 * 1024 * 1024,
) -> WorkingTreeScanReport:
    """Symlink-safe (`O_NOFOLLOW`) working-tree secret scanner."""
    root = Path(root_dir)
    if root.is_symlink() or not root.exists() or not root.is_dir():
        raise SecurityScanError(f"Invalid or symlinked working-tree root: {root}", status_code=422)

    ignore_entries = parse_gitleaksignore(gitleaksignore_path) if gitleaksignore_path is not None else []
    files_scanned = 0
    active_findings: list[SecretFinding] = []
    ignored_count = 0
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current_dir = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d not in _WALK_PRUNE_DIRS and not (current_dir / d).is_symlink())
        for filename in sorted(filenames):
            candidate = current_dir / filename
            if candidate.is_symlink() or not candidate.is_file():
                continue
            rel_path = candidate.relative_to(root).as_posix()
            if _is_path_excluded(rel_path, exclude_globs):
                continue
            try:
                stat_res = candidate.stat()
                if stat_res.st_size > max_file_bytes or stat_res.st_size == 0:
                    continue
                fd = os.open(candidate, open_flags)
                with os.fdopen(fd, "rb") as raw_handle:
                    raw_bytes = raw_handle.read(max_file_bytes)
            except OSError:
                continue
            if b"\x00" in raw_bytes[:4096]:
                continue
            text = raw_bytes.decode("utf-8", errors="replace")
            files_scanned += 1
            for line_idx, line in enumerate(text.splitlines(), start=1):
                for finding in _scan_line_for_secrets(
                    line,
                    file_path=rel_path,
                    line_number=line_idx,
                    commit_sha=None,
                ):
                    if any(_matches_ignore_entry(finding, e) for e in ignore_entries):
                        ignored_count += 1
                    else:
                        active_findings.append(finding)

    return WorkingTreeScanReport(
        scan_id=f"wts_{uuid.uuid4().hex}",
        root_dir=str(root),
        files_scanned=files_scanned,
        findings=active_findings,
        ignored_fingerprint_count=ignored_count,
        passed=len(active_findings) == 0,
    )


def _extract_license_text(
    expression: str | None,
    license_field: str | None,
    classifiers: Sequence[str] | None,
) -> str:
    if expression and expression.strip():
        return expression.strip()
    if license_field and license_field.strip() and license_field.strip().upper() != "UNKNOWN":
        return license_field.strip().splitlines()[0][:120]
    found = [c.split("::")[-1].strip() for c in (classifiers or ()) if c.startswith("License ::")]
    return "; ".join(found) or "UNKNOWN"


def classify_license_policy(
    expression: str | None = None,
    license_field: str | None = None,
    classifiers: Sequence[str] | None = None,
    *,
    name: str = "",
    allow_subprocess_only: Iterable[str] = (),
) -> tuple[str, LicenseVerdict]:
    """Classify package license metadata into `(license_text, 'ALLOW' | 'WARN' | 'DENY')`."""
    allowed_subproc = {_norm_pkg_name(item) for item in allow_subprocess_only}
    text = _extract_license_text(expression, license_field, classifiers)
    if any(pat.search(text) for pat in _DENY_LICENSE_PATTERNS):
        return text, "DENY"
    if _GPL_PATTERN.search(text) and not _LGPL_PATTERN.search(text) and _norm_pkg_name(name) not in allowed_subproc:
        return text, "DENY"
    return text, ("WARN" if text == "UNKNOWN" else "ALLOW")


def _parse_pep508_req(raw_req: str) -> tuple[str | None, frozenset[str], str | None]:
    parts = raw_req.split(";", 1)
    spec_part = parts[0].strip()
    marker_part = parts[1].strip() if len(parts) > 1 else None
    name_match = _PEP508_NAME_RE.match(spec_part)
    if name_match is None:
        return None, frozenset(), marker_part
    pkg_name = _norm_pkg_name(name_match.group(1))
    extras_match = _PEP508_EXTRAS_RE.match(spec_part)
    extras = (
        frozenset(_norm_pkg_name(e) for e in extras_match.group(1).split(",") if e.strip())
        if extras_match is not None
        else frozenset()
    )
    return pkg_name, extras, marker_part


def _marker_allows(marker: str | None, requested_extras: frozenset[str]) -> bool:
    if marker is None:
        return True
    extra_matches = _EXTRA_MARKER_RE.findall(marker)
    if not extra_matches:
        return True
    return any(_norm_pkg_name(m) in requested_extras for m in extra_matches)


def _discover_installed_runtime_packages(pyproject_path: Path) -> list[PackageLicenseInput]:
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data.get("project", {})
    raw_deps: list[str] = list(project.get("dependencies", []))
    for extra_deps in project.get("optional-dependencies", {}).values():
        raw_deps.extend(extra_deps)

    installed: dict[str, importlib_metadata.Distribution] = {}
    for dist in importlib_metadata.distributions():
        dist_name = dist.metadata.get("Name")
        if dist_name:
            installed.setdefault(_norm_pkg_name(dist_name), dist)

    seen_pkgs: dict[str, importlib_metadata.Distribution] = {}
    visited: set[tuple[str, frozenset[str]]] = set()
    queue: list[tuple[str, frozenset[str]]] = []
    for req_str in raw_deps:
        pkg_name, extras, _ = _parse_pep508_req(req_str)
        if pkg_name is not None:
            queue.append((pkg_name, extras))

    while queue:
        pkg_name, extras = queue.pop()
        state = (pkg_name, extras)
        if state in visited or pkg_name not in installed:
            continue
        visited.add(state)
        dist = seen_pkgs.setdefault(pkg_name, installed[pkg_name])
        for sub_req in dist.requires or []:
            sub_name, sub_extras, sub_marker = _parse_pep508_req(sub_req)
            if sub_name is not None and _marker_allows(sub_marker, extras):
                queue.append((sub_name, sub_extras))

    results: list[PackageLicenseInput] = []
    for pkg_name in sorted(seen_pkgs):
        dist = seen_pkgs[pkg_name]
        meta = dist.metadata
        results.append(
            PackageLicenseInput(
                name=pkg_name,
                version=dist.version,
                license_expression=meta.get("License-Expression"),
                license_field=meta.get("License"),
                classifiers=list(meta.get_all("Classifier") or []),
            )
        )
    return results


def _audit_ast_copyleft_imports(repo_root: Path) -> list[str]:
    src_pkg = repo_root / "src" / "video_studio"
    if not src_pkg.exists():
        return []
    violations: list[str] = []
    for py_file in sorted(src_pkg.rglob("*.py")):
        if py_file.is_symlink():
            violations.append(f"{py_file.relative_to(repo_root).as_posix()}: symlinked python source file")
            continue
        rel = py_file.relative_to(repo_root).as_posix()
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError as exc:
            violations.append(f"{rel}:{exc.lineno or 1}: syntax error during AST audit")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0].lower()
                    if root in FORBIDDEN_AST_IMPORT_ROOTS:
                        violations.append(
                            f"{rel}:{node.lineno}: forbidden in-process copyleft/restricted import '{alias.name}'"
                        )
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0].lower()
                if root in FORBIDDEN_AST_IMPORT_ROOTS:
                    violations.append(
                        f"{rel}:{node.lineno}: forbidden in-process copyleft/restricted import '{node.module}'"
                    )
    return violations


def _audit_third_party_attributions(repo_root: Path) -> list[str]:
    violations: list[str] = []
    notices_path = repo_root / "THIRD_PARTY_NOTICES.md"
    if not notices_path.exists() or notices_path.is_symlink():
        violations.append("THIRD_PARTY_NOTICES.md is missing or symlinked")
    else:
        notices_text = notices_path.read_text(encoding="utf-8")
        for upstream in REQUIRED_NOTICE_UPSTREAMS:
            if upstream not in notices_text:
                violations.append(f"THIRD_PARTY_NOTICES.md missing required attribution section for '{upstream}'")

    for rel_path, expected_upstream in ADAPTED_ATTRIBUTION_FILES:
        adapted_file = repo_root / rel_path
        if not adapted_file.exists():
            continue
        if adapted_file.is_symlink():
            violations.append(f"{rel_path}: symlinked adapted source file")
            continue
        lines = adapted_file.read_text(encoding="utf-8").splitlines()[:15]
        header_comments = "\n".join(line for line in lines if line.lstrip().startswith("#"))
        if expected_upstream not in header_comments or "THIRD_PARTY_NOTICES.md" not in header_comments:
            violations.append(
                f"{rel_path}: missing required header comment naming '{expected_upstream}' and 'THIRD_PARTY_NOTICES.md'"
            )
    return violations


def _audit_frontend_manifests(
    repo_root: Path,
    *,
    allow_subprocess_only: Iterable[str],
    allowed_https_hosts: Sequence[str] = ("https://registry.npmjs.org/",),
) -> list[str]:
    violations: list[str] = []
    pkg_json_path = repo_root / "web" / "package.json"
    if pkg_json_path.exists():
        if pkg_json_path.is_symlink():
            violations.append("web/package.json: refusing symlinked manifest")
        else:
            pkg_data = json.loads(pkg_json_path.read_text(encoding="utf-8"))
            if "license" in pkg_data and isinstance(pkg_data["license"], str):
                _, verdict = classify_license_policy(
                    pkg_data["license"],
                    name=str(pkg_data.get("name", "web")),
                    allow_subprocess_only=allow_subprocess_only,
                )
                if verdict == "DENY":
                    violations.append(f"web/package.json declares forbidden license '{pkg_data['license']}'")
            for section in ("dependencies", "devDependencies", "optionalDependencies"):
                deps = pkg_data.get(section, {})
                if isinstance(deps, dict):
                    for dep_name, spec in deps.items():
                        spec_str = str(spec)
                        if "http://" in spec_str or spec_str.startswith(("git://", "git+http://", "github:")):
                            violations.append(
                                f"web/package.json {section}.{dep_name} uses unapproved or insecure spec '{spec_str}'"
                            )

    lock_path = repo_root / "web" / "pnpm-lock.yaml"
    if lock_path.exists():
        if lock_path.is_symlink():
            violations.append("web/pnpm-lock.yaml: refusing symlinked lockfile")
        else:
            lock_lines = lock_path.read_text(encoding="utf-8").splitlines()
            if not any(line.startswith("lockfileVersion:") for line in lock_lines[:10]):
                violations.append("web/pnpm-lock.yaml missing lockfileVersion header")
            for idx, line in enumerate(lock_lines, start=1):
                stripped = line.strip()
                if "http://" in stripped or "git://" in stripped or "git+http://" in stripped:
                    violations.append(f"web/pnpm-lock.yaml:{idx}: insecure non-HTTPS resolution URL: {stripped[:120]}")
                elif "tarball:" in stripped:
                    tar_match = re.search(r"tarball:\s*['\"]?([^'\"}\s,]+)", stripped)
                    if tar_match is not None:
                        url = tar_match.group(1)
                        if not any(url.startswith(host) for host in allowed_https_hosts):
                            violations.append(f"web/pnpm-lock.yaml:{idx}: unapproved tarball registry URL: {url[:120]}")
                if stripped.startswith("license:"):
                    lic_val = stripped.split(":", 1)[1].strip().strip("'\"")
                    _, verdict = classify_license_policy(
                        lic_val,
                        allow_subprocess_only=allow_subprocess_only,
                    )
                    if verdict == "DENY":
                        violations.append(f"web/pnpm-lock.yaml:{idx}: forbidden frontend license '{lic_val}'")
    return violations


def audit_supply_chain_compliance(
    repo_root: Path,
    *,
    python_packages: Sequence[PackageLicenseInput] | None = None,
    allow_subprocess_only: Iterable[str] = (),
) -> SupplyChainComplianceReport:
    """Audit Python licenses, frontend lockfiles, AST copyleft imports, and third-party notices."""
    root = Path(repo_root)
    if root.is_symlink() or not root.exists() or not root.is_dir():
        raise SecurityScanError(f"Invalid or symlinked repository root: {root}", status_code=422)

    pyproject_path = root / "pyproject.toml"
    if python_packages is not None:
        pkg_inputs = list(python_packages)
    elif pyproject_path.exists() and not pyproject_path.is_symlink():
        pkg_inputs = _discover_installed_runtime_packages(pyproject_path)
    else:
        pkg_inputs = []

    py_records: list[PackageLicenseRecord] = []
    violations: list[str] = []

    for pkg in pkg_inputs:
        lic_text, verdict = classify_license_policy(
            pkg.license_expression,
            pkg.license_field,
            pkg.classifiers,
            name=pkg.name,
            allow_subprocess_only=allow_subprocess_only,
        )
        py_records.append(
            PackageLicenseRecord(
                name=_norm_pkg_name(pkg.name),
                version=pkg.version,
                license_text=lic_text,
                verdict=verdict,
            )
        )
        if verdict == "DENY":
            violations.append(f"python dependency '{pkg.name}' has forbidden license '{lic_text}'")

    ast_violations = _audit_ast_copyleft_imports(root)
    attr_violations = _audit_third_party_attributions(root)
    fe_violations = _audit_frontend_manifests(root, allow_subprocess_only=allow_subprocess_only)

    violations.extend(ast_violations)
    violations.extend(attr_violations)
    violations.extend(fe_violations)

    return SupplyChainComplianceReport(
        scan_id=f"scc_{uuid.uuid4().hex}",
        repo_root=str(root),
        python_packages=py_records,
        ast_copyleft_violations=ast_violations,
        attribution_violations=attr_violations,
        frontend_violations=fe_violations,
        violations=violations,
        passed=len(violations) == 0,
    )


def _canonical_attestation_payload(
    *,
    attestation_id: str,
    scope_id: str,
    history_scan_id: str,
    working_tree_scan_id: str,
    compliance_scan_id: str,
    commits_scanned: int,
    files_scanned: int,
    history_findings_count: int,
    working_tree_findings_count: int,
    compliance_violations_count: int,
    overall_passed: bool,
    created_at: str,
) -> bytes:
    payload = {
        "attestation_id": attestation_id,
        "commits_scanned": commits_scanned,
        "compliance_scan_id": compliance_scan_id,
        "compliance_violations_count": compliance_violations_count,
        "created_at": created_at,
        "files_scanned": files_scanned,
        "history_findings_count": history_findings_count,
        "history_scan_id": history_scan_id,
        "overall_passed": overall_passed,
        "scope_id": scope_id,
        "working_tree_findings_count": working_tree_findings_count,
        "working_tree_scan_id": working_tree_scan_id,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _normalize_signing_key(signing_key: str | bytes) -> bytes:
    raw = signing_key.encode("utf-8") if isinstance(signing_key, str) else bytes(signing_key)
    if len(raw) < 16:
        raise SecurityScanError("signing_key must be at least 16 bytes", status_code=422)
    return raw


def sign_security_scan_attestation(
    *,
    history_report: GitHistoryScanReport,
    working_tree_report: WorkingTreeScanReport,
    compliance_report: SupplyChainComplianceReport,
    signing_key: str | bytes,
    scope_id: str = "default",
) -> SecurityScanAttestation:
    """Create an HMAC-SHA256 signed attestation over combined scan results."""
    scope = _validate_identifier(scope_id, "scope_id")
    key_bytes = _normalize_signing_key(signing_key)
    attestation_id = f"att_{uuid.uuid4().hex}"
    created_at = _utc_now_iso()
    overall_passed = bool(history_report.passed and working_tree_report.passed and compliance_report.passed)
    msg = _canonical_attestation_payload(
        attestation_id=attestation_id,
        scope_id=scope,
        history_scan_id=history_report.scan_id,
        working_tree_scan_id=working_tree_report.scan_id,
        compliance_scan_id=compliance_report.scan_id,
        commits_scanned=history_report.commits_scanned,
        files_scanned=working_tree_report.files_scanned,
        history_findings_count=len(history_report.findings),
        working_tree_findings_count=len(working_tree_report.findings),
        compliance_violations_count=len(compliance_report.violations),
        overall_passed=overall_passed,
        created_at=created_at,
    )
    sig = hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()
    return SecurityScanAttestation(
        attestation_id=attestation_id,
        scope_id=scope,
        history_scan_id=history_report.scan_id,
        working_tree_scan_id=working_tree_report.scan_id,
        compliance_scan_id=compliance_report.scan_id,
        commits_scanned=history_report.commits_scanned,
        files_scanned=working_tree_report.files_scanned,
        history_findings_count=len(history_report.findings),
        working_tree_findings_count=len(working_tree_report.findings),
        compliance_violations_count=len(compliance_report.violations),
        overall_passed=overall_passed,
        created_at=created_at,
        signature_hex=sig,
    )


def verify_security_scan_attestation(
    attestation: SecurityScanAttestation,
    *,
    signing_key: str | bytes,
) -> bool:
    """Verify an HMAC-SHA256 security scan attestation in constant time."""
    key_bytes = _normalize_signing_key(signing_key)
    msg = _canonical_attestation_payload(
        attestation_id=attestation.attestation_id,
        scope_id=attestation.scope_id,
        history_scan_id=attestation.history_scan_id,
        working_tree_scan_id=attestation.working_tree_scan_id,
        compliance_scan_id=attestation.compliance_scan_id,
        commits_scanned=attestation.commits_scanned,
        files_scanned=attestation.files_scanned,
        history_findings_count=attestation.history_findings_count,
        working_tree_findings_count=attestation.working_tree_findings_count,
        compliance_violations_count=attestation.compliance_violations_count,
        overall_passed=attestation.overall_passed,
        created_at=attestation.created_at,
    )
    expected = hmac.new(key_bytes, msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, attestation.signature_hex)


class SecurityScanStore:
    """SQLite WAL persistence store for zero-echo scan reports and HMAC attestations."""

    def __init__(self, db_path: Path | str) -> None:
        resolved = Path(db_path)
        if resolved.is_symlink() or resolved.parent.is_symlink():
            raise SecurityScanError("Refusing symlinked SecurityScanStore database path", status_code=422)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = resolved
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def save_history_report(self, report: GitHistoryScanReport, *, scope_id: str = "default") -> None:
        scope = _validate_identifier(scope_id, "scope_id")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO security_history_reports (
                    scan_id, scope_id, passed, report_json, created_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(scan_id) DO UPDATE SET
                    report_json = excluded.report_json
                """,
                (
                    report.scan_id,
                    scope,
                    1 if report.passed else 0,
                    report.model_dump_json(),
                    report.scanned_at,
                ),
            )

    def get_history_report(self, scan_id: str, *, scope_id: str = "default") -> GitHistoryScanReport:
        scope = _validate_identifier(scope_id, "scope_id")
        ident = _validate_identifier(scan_id, "scan_id")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT report_json
                FROM security_history_reports
                WHERE scan_id = ? AND scope_id = ?
                """,
                (ident, scope),
            ).fetchone()
        if row is None:
            raise SecurityScanNotFoundError("history_report", ident)
        return GitHistoryScanReport.model_validate_json(str(row["report_json"]))

    def save_attestation(self, attestation: SecurityScanAttestation, *, scope_id: str | None = None) -> None:
        scope = _validate_identifier(scope_id or attestation.scope_id, "scope_id")
        updated = attestation.model_copy(update={"scope_id": scope})
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO security_attestations (
                    attestation_id, scope_id, overall_passed,
                    signature_hex, attestation_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(attestation_id) DO UPDATE SET
                    signature_hex = excluded.signature_hex,
                    attestation_json = excluded.attestation_json
                """,
                (
                    updated.attestation_id,
                    scope,
                    1 if updated.overall_passed else 0,
                    updated.signature_hex,
                    updated.model_dump_json(),
                    updated.created_at,
                ),
            )

    def get_attestation(self, attestation_id: str, *, scope_id: str = "default") -> SecurityScanAttestation:
        scope = _validate_identifier(scope_id, "scope_id")
        ident = _validate_identifier(attestation_id, "attestation_id")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT attestation_json
                FROM security_attestations
                WHERE attestation_id = ? AND scope_id = ?
                """,
                (ident, scope),
            ).fetchone()
        if row is None:
            raise SecurityScanNotFoundError("attestation", ident)
        return SecurityScanAttestation.model_validate_json(str(row["attestation_json"]))

    def delete_attestation(self, attestation_id: str, *, scope_id: str = "default") -> None:
        scope = _validate_identifier(scope_id, "scope_id")
        ident = _validate_identifier(attestation_id, "attestation_id")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM security_attestations WHERE attestation_id = ? AND scope_id = ?",
                (ident, scope),
            )
            if cur.rowcount == 0:
                raise SecurityScanNotFoundError("attestation", ident)


__all__ = [
    "ADAPTED_ATTRIBUTION_FILES",
    "DEFAULT_SCAN_EXCLUDES",
    "FORBIDDEN_AST_IMPORT_ROOTS",
    "REQUIRED_NOTICE_UPSTREAMS",
    "GitHistoryScanReport",
    "GitleaksIgnoreEntry",
    "LicenseVerdict",
    "PackageLicenseInput",
    "PackageLicenseRecord",
    "SecretFinding",
    "SecurityScanAttestation",
    "SecurityScanError",
    "SecurityScanNotFoundError",
    "SecurityScanStore",
    "SupplyChainComplianceReport",
    "WorkingTreeScanReport",
    "audit_supply_chain_compliance",
    "classify_license_policy",
    "parse_gitleaksignore",
    "scan_git_history_secrets",
    "scan_working_tree_secrets",
    "sign_security_scan_attestation",
    "verify_security_scan_attestation",
]
