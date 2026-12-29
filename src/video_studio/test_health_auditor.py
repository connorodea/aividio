"""Test health, flake classification, diff-coverage gate, and AST suite hygiene auditor.

Closes the ``prod-readiness-2026-11-11.json`` testing readiness measurement gap
(pass rate at commit, line & diff coverage percentage, flake & order-dependency
rate, and static test-suite hygiene) using pure Python 3.13 standard library
modules plus ``pydantic``.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import uuid
import xml.etree.ElementTree as ET  # noqa: S405
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

DEFAULT_MAX_XML_BYTES = 8 * 1024 * 1024

_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_TENANT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_RECEIPT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_XML_FORBIDDEN_DECL_RE = re.compile(r"<!\s*(?:doctype|entity)\b", re.IGNORECASE)
_DIFF_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_PRAGMA_NO_COVER_RE = re.compile(r"#\s*pragma:\s*no\s*cover\b", re.IGNORECASE)
_NON_EXEC_LINE_RE = re.compile(r"^(?:else\s*:|try\s*:|finally\s*:|[)\]}]+[,;]?)$")

_GENERIC_SKIP_TOKENS = frozenset(
    {
        "",
        "todo",
        "wip",
        "tbd",
        "fixme",
        "skip",
        "skipped",
        "later",
        "temp",
        "temporary",
        "flaky",
        "broken",
        "disabled",
        "none",
        "n/a",
    }
)

_TOOL_GATE_REASON_RE = re.compile(
    r"\b(?:"
    r"ffmpeg|ffprobe|espeak|docker|podman|modal|postgres|postgresql|sqlite|redis|"
    r"minio|s3|r2|linux|darwin|macos|windows|win32|gpu|cuda|mps|metal|resolve|"
    r"davinci|playwright|chromium|webkit|firefox|browser|e2e|network|internet|"
    r"live|credential|credentials|token|secret|api[_\s-]?key|binary|executable|"
    r"installed|unavailable|not\s+available|not\s+found|missing|requires|"
    r"only\s+on|sandbox|ci|whisper|kokoro|voicebox|blender|manim|font|tts|asr|"
    r"driver|daemon|hardware|permission|root"
    r")\b",
    re.IGNORECASE,
)


class TestHealthError(Exception):
    """Base error for test health auditing failures."""

    __test__ = False
    status_code: int = 500

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class TestHealthValidationError(TestHealthError, ValueError):
    """Raised when XML, diff, path, or signature validation fails (HTTP 422)."""

    status_code: int = 422


class TestHealthNotFoundError(TestHealthError, LookupError):
    """Raised when a receipt is missing or outside the caller's tenant scope (HTTP 404)."""

    status_code: int = 404


JUnitCaseOutcome = Literal["passed", "failed", "error", "skipped"]
TestCaseClassification = Literal[
    "deterministic_pass",
    "deterministic_fail",
    "flaky",
    "tool_gated_skip",
    "unguarded_skip",
]
HygieneCategory = Literal[
    "reasonless_skip_or_xfail",
    "bare_time_sleep",
    "empty_test_body",
]
HygieneSeverity = Literal["error", "warning"]


class JUnitTestCaseResult(BaseModel):
    """Single ``<testcase>`` observation parsed from a JUnit XML run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    test_id: str
    classname: str
    name: str
    outcome: JUnitCaseOutcome
    duration_s: float = Field(ge=0.0)
    execution_index: int = Field(ge=0)
    message: str = ""
    detail_type: str = ""


class JUnitRunSummary(BaseModel):
    """Summary and ordered testcase list for a single JUnit XML test run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    total_cases: int = Field(ge=0)
    passed_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)
    error_count: int = Field(ge=0)
    skipped_count: int = Field(ge=0)
    total_duration_s: float = Field(ge=0.0)
    cases: tuple[JUnitTestCaseResult, ...]


class ClassifiedTestCase(BaseModel):
    """Aggregated stability & skip classification for one testcase across runs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    test_id: str
    classification: TestCaseClassification
    pass_runs: int = Field(ge=0)
    fail_runs: int = Field(ge=0)
    skip_runs: int = Field(ge=0)
    order_dependent: bool = False
    execution_indices: tuple[int, ...] = ()
    max_duration_s: float = Field(ge=0.0)
    skip_reasons: tuple[str, ...] = ()


class TestRunAnalysisReport(BaseModel):
    """Multi-run pass-rate, flake-rate, latency, and skip-hygiene report."""

    __test__: ClassVar[bool] = False
    model_config = ConfigDict(extra="forbid", frozen=True)

    commit_sha: str
    run_count: int = Field(ge=1)
    total_unique_cases: int = Field(ge=1)
    deterministic_pass_count: int = Field(ge=0)
    deterministic_fail_count: int = Field(ge=0)
    flaky_count: int = Field(ge=0)
    order_dependent_count: int = Field(ge=0)
    tool_gated_skip_count: int = Field(ge=0)
    unguarded_skip_count: int = Field(ge=0)
    pass_rate_pct: float = Field(ge=0.0, le=100.0)
    flake_rate_pct: float = Field(ge=0.0, le=100.0)
    p95_duration_s: float = Field(ge=0.0)
    passed_gate: bool
    cases: tuple[ClassifiedTestCase, ...]


class DiffCoverageReport(BaseModel):
    """Overall and unified-diff changed-line coverage evaluation report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    total_statements: int = Field(ge=0)
    covered_statements: int = Field(ge=0)
    total_coverage_pct: float = Field(ge=0.0, le=100.0)
    diff_executable_lines: int = Field(ge=0)
    diff_covered_lines: int = Field(ge=0)
    diff_coverage_pct: float = Field(ge=0.0, le=100.0)
    min_total_coverage_pct: float = Field(ge=0.0, le=100.0)
    min_diff_coverage_pct: float = Field(ge=0.0, le=100.0)
    uncovered_diff_locations: list[str] = Field(default_factory=list)
    total_passed: bool
    diff_passed: bool
    passed: bool


class TestHygieneFinding(BaseModel):
    """Single static AST test-hygiene finding."""

    __test__: ClassVar[bool] = False
    model_config = ConfigDict(extra="forbid", frozen=True)

    category: HygieneCategory
    severity: HygieneSeverity
    file_path: str
    lineno: int = Field(ge=1)
    test_name: str
    message: str


class TestSuiteHygieneReport(BaseModel):
    """Read-only static AST audit summary across a ``tests/`` directory."""

    __test__: ClassVar[bool] = False
    model_config = ConfigDict(extra="forbid", frozen=True)

    total_test_files: int = Field(ge=0)
    total_test_functions: int = Field(ge=0)
    reasonless_skip_count: int = Field(ge=0)
    empty_test_count: int = Field(ge=0)
    bare_sleep_count: int = Field(ge=0)
    error_count: int = Field(ge=0)
    warning_count: int = Field(ge=0)
    passed: bool
    findings: tuple[TestHygieneFinding, ...] = ()


class TestHealthReceipt(BaseModel):
    """HMAC-SHA256 signed test-health readiness receipt persisted per tenant."""

    __test__: ClassVar[bool] = False
    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_id: str
    tenant_id: str
    commit_sha: str
    created_at: str
    overall_passed: bool
    receipt_hmac: str
    run_analysis: TestRunAnalysisReport | None = None
    coverage_report: DiffCoverageReport | None = None
    hygiene_report: TestSuiteHygieneReport | None = None


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _validate_commit_sha(commit_sha: str) -> str:
    cleaned = commit_sha.strip() if isinstance(commit_sha, str) else ""
    if not _COMMIT_SHA_RE.fullmatch(cleaned):
        raise TestHealthValidationError("commit_sha must be 7..64 hexadecimal characters")
    return cleaned.lower()


def _validate_tenant_id(tenant_id: str) -> str:
    cleaned = tenant_id.strip() if isinstance(tenant_id, str) else ""
    if not _TENANT_ID_RE.fullmatch(cleaned):
        raise TestHealthValidationError("Invalid tenant_id format")
    return cleaned


def _validate_receipt_id(receipt_id: str) -> str:
    cleaned = receipt_id.strip() if isinstance(receipt_id, str) else ""
    if not _RECEIPT_ID_RE.fullmatch(cleaned):
        raise TestHealthValidationError("Invalid receipt_id format")
    return cleaned


def _validate_pct(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TestHealthValidationError(f"{name} must be numeric")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0 or fval > 100.0:
        raise TestHealthValidationError(f"{name} must be between 0.0 and 100.0")
    return fval


def _safe_parse_xml(
    xml_text: str,
    *,
    max_bytes: int = DEFAULT_MAX_XML_BYTES,
    context: str = "XML payload",
) -> ET.Element:
    if not isinstance(xml_text, str) or not xml_text.strip():
        raise TestHealthValidationError(f"{context} must be a non-empty string")
    if "\x00" in xml_text:
        raise TestHealthValidationError(f"{context} contains NUL bytes")
    if max_bytes <= 0:
        raise TestHealthValidationError("max_bytes must be positive")
    encoded_len = len(xml_text.encode("utf-8"))
    if encoded_len > max_bytes:
        raise TestHealthValidationError(f"{context} exceeds max allowed size ({encoded_len} > {max_bytes} bytes)")
    lowered = xml_text.lower()
    if "<!doctype" in lowered or "<!entity" in lowered or _XML_FORBIDDEN_DECL_RE.search(xml_text) is not None:
        raise TestHealthValidationError(f"{context} contains forbidden DTD or entity declaration")
    try:
        return ET.fromstring(xml_text)  # noqa: S314
    except ET.ParseError as exc:
        raise TestHealthValidationError(f"Malformed {context}: {exc}") from exc


def parse_junit_xml(
    xml_text: str,
    *,
    run_id: str | None = None,
    max_xml_bytes: int = DEFAULT_MAX_XML_BYTES,
) -> JUnitRunSummary:
    """Safely parse JUnit XML into ordered testcase outcomes and timing metrics."""
    root = _safe_parse_xml(xml_text, max_bytes=max_xml_bytes, context="JUnit XML")
    root_tag = _local_tag(root.tag)
    if root_tag not in {"testsuite", "testsuites"}:
        raise TestHealthValidationError(
            f"Unsupported JUnit root element '{root_tag}'; expected testsuite or testsuites"
        )

    resolved_run_id = (run_id or "").strip() or f"run-{uuid.uuid4().hex[:12]}"
    cases: list[JUnitTestCaseResult] = []
    passed_count = 0
    failed_count = 0
    error_count = 0
    skipped_count = 0

    exec_idx = 0
    for elem in root.iter():
        if _local_tag(elem.tag) != "testcase":
            continue
        name = (elem.attrib.get("name") or "").strip()
        if not name:
            raise TestHealthValidationError("JUnit <testcase> is missing required 'name' attribute")
        classname = (elem.attrib.get("classname") or "").strip()
        raw_time = (elem.attrib.get("time") or "0").strip()
        try:
            duration_s = float(raw_time.replace(",", ""))
        except ValueError as exc:
            raise TestHealthValidationError(f"Invalid testcase time '{raw_time}' on '{name}'") from exc
        if not math.isfinite(duration_s) or duration_s < 0.0:
            raise TestHealthValidationError(f"Negative or non-finite testcase time '{raw_time}' on '{name}'")

        outcome: JUnitCaseOutcome = "passed"
        message = ""
        detail_type = ""
        child_by_kind: dict[str, ET.Element] = {}
        for child in elem:
            ctag = _local_tag(child.tag)
            if ctag in {"error", "failure", "skipped"} and ctag not in child_by_kind:
                child_by_kind[ctag] = child

        if "error" in child_by_kind:
            outcome = "error"
            chosen = child_by_kind["error"]
            error_count += 1
        elif "failure" in child_by_kind:
            outcome = "failed"
            chosen = child_by_kind["failure"]
            failed_count += 1
        elif "skipped" in child_by_kind:
            outcome = "skipped"
            chosen = child_by_kind["skipped"]
            skipped_count += 1
        else:
            chosen = None
            passed_count += 1

        if chosen is not None:
            attr_msg = (chosen.attrib.get("message") or "").strip()
            body_msg = (chosen.text or "").strip()
            message = attr_msg if attr_msg else body_msg
            detail_type = (chosen.attrib.get("type") or "").strip()

        test_id = f"{classname}::{name}" if classname else name
        cases.append(
            JUnitTestCaseResult(
                test_id=test_id,
                classname=classname,
                name=name,
                outcome=outcome,
                duration_s=round(duration_s, 6),
                execution_index=exec_idx,
                message=message,
                detail_type=detail_type,
            )
        )
        exec_idx += 1

    total_duration_s = round(sum(c.duration_s for c in cases), 6)
    return JUnitRunSummary(
        run_id=resolved_run_id,
        total_cases=len(cases),
        passed_count=passed_count,
        failed_count=failed_count,
        error_count=error_count,
        skipped_count=skipped_count,
        total_duration_s=total_duration_s,
        cases=tuple(cases),
    )


def _is_tool_gated_skip_reason(reason: str) -> bool:
    cleaned = reason.strip()
    if len(cleaned) < 5:
        return False
    if cleaned.lower() in _GENERIC_SKIP_TOKENS:
        return False
    return _TOOL_GATE_REASON_RE.search(cleaned) is not None


def analyze_test_runs(
    runs: Sequence[JUnitRunSummary | str],
    *,
    commit_sha: str,
    max_flake_rate_pct: float = 0.0,
    min_pass_rate_pct: float = 100.0,
    allow_unguarded_skips: bool = False,
) -> TestRunAnalysisReport:
    """Aggregate one or more JUnit runs into pass-rate, flake, and order-dependency metrics."""
    normalized_sha = _validate_commit_sha(commit_sha)
    max_flake = _validate_pct(max_flake_rate_pct, "max_flake_rate_pct")
    min_pass = _validate_pct(min_pass_rate_pct, "min_pass_rate_pct")

    if isinstance(runs, (str, bytes)) or not runs:
        raise TestHealthValidationError("runs must be a non-empty sequence of JUnit runs")

    parsed_runs: list[JUnitRunSummary] = []
    for idx, entry in enumerate(runs):
        if isinstance(entry, JUnitRunSummary):
            parsed_runs.append(entry)
        elif isinstance(entry, str):
            parsed_runs.append(parse_junit_xml(entry, run_id=f"run-{idx + 1}"))
        else:
            raise TestHealthValidationError(f"Unsupported run entry at index {idx}: {type(entry).__name__}")

    grouped: dict[str, list[JUnitTestCaseResult]] = {}
    all_durations: list[float] = []
    for run in parsed_runs:
        for case in run.cases:
            grouped.setdefault(case.test_id, []).append(case)
            all_durations.append(case.duration_s)

    if not grouped:
        raise TestHealthValidationError("At least one JUnit testcase is required for analysis")

    classified_cases: list[ClassifiedTestCase] = []
    deterministic_pass_count = 0
    deterministic_fail_count = 0
    flaky_count = 0
    order_dependent_count = 0
    tool_gated_skip_count = 0
    unguarded_skip_count = 0

    for test_id in sorted(grouped):
        obs_list = grouped[test_id]
        pass_runs = sum(1 for o in obs_list if o.outcome == "passed")
        fail_runs = sum(1 for o in obs_list if o.outcome in {"failed", "error"})
        skip_runs = sum(1 for o in obs_list if o.outcome == "skipped")
        exec_indices = tuple(o.execution_index for o in obs_list)
        max_dur = max(o.duration_s for o in obs_list)
        skip_reasons = tuple(dict.fromkeys(o.message for o in obs_list if o.outcome == "skipped" and o.message))
        order_dependent = False

        if pass_runs > 0 and fail_runs > 0:
            classification: TestCaseClassification = "flaky"
            flaky_count += 1
            pass_idx_set = {o.execution_index for o in obs_list if o.outcome == "passed"}
            fail_idx_set = {o.execution_index for o in obs_list if o.outcome in {"failed", "error"}}
            if len(pass_idx_set | fail_idx_set) > 1 and pass_idx_set.isdisjoint(fail_idx_set):
                order_dependent = True
                order_dependent_count += 1
        elif fail_runs > 0:
            classification = "deterministic_fail"
            deterministic_fail_count += 1
        elif pass_runs > 0:
            classification = "deterministic_pass"
            deterministic_pass_count += 1
        else:
            skipped_obs = [o for o in obs_list if o.outcome == "skipped"]
            if skipped_obs and all(_is_tool_gated_skip_reason(o.message) for o in skipped_obs):
                classification = "tool_gated_skip"
                tool_gated_skip_count += 1
            else:
                classification = "unguarded_skip"
                unguarded_skip_count += 1

        classified_cases.append(
            ClassifiedTestCase(
                test_id=test_id,
                classification=classification,
                pass_runs=pass_runs,
                fail_runs=fail_runs,
                skip_runs=skip_runs,
                order_dependent=order_dependent,
                execution_indices=exec_indices,
                max_duration_s=max_dur,
                skip_reasons=skip_reasons,
            )
        )

    non_skipped_execs = sum(r.passed_count + r.failed_count + r.error_count for r in parsed_runs)
    passed_execs = sum(r.passed_count for r in parsed_runs)
    pass_rate_pct = round(100.0 * passed_execs / non_skipped_execs, 2) if non_skipped_execs > 0 else 100.0

    executed_unique = deterministic_pass_count + deterministic_fail_count + flaky_count
    flake_rate_pct = round(100.0 * flaky_count / executed_unique, 2) if executed_unique > 0 else 0.0

    ordered_durations = sorted(all_durations)
    p95_idx = max(0, math.ceil(0.95 * len(ordered_durations)) - 1)
    p95_duration_s = round(ordered_durations[p95_idx], 6)

    passed_gate = (
        deterministic_fail_count == 0
        and pass_rate_pct >= min_pass
        and flake_rate_pct <= max_flake
        and (allow_unguarded_skips or unguarded_skip_count == 0)
    )

    return TestRunAnalysisReport(
        commit_sha=normalized_sha,
        run_count=len(parsed_runs),
        total_unique_cases=len(classified_cases),
        deterministic_pass_count=deterministic_pass_count,
        deterministic_fail_count=deterministic_fail_count,
        flaky_count=flaky_count,
        order_dependent_count=order_dependent_count,
        tool_gated_skip_count=tool_gated_skip_count,
        unguarded_skip_count=unguarded_skip_count,
        pass_rate_pct=pass_rate_pct,
        flake_rate_pct=flake_rate_pct,
        p95_duration_s=p95_duration_s,
        passed_gate=passed_gate,
        cases=tuple(classified_cases),
    )


class _FileLineCoverage:
    __slots__ = ("excluded", "executed", "missing")

    def __init__(self) -> None:
        self.executed: set[int] = set()
        self.missing: set[int] = set()
        self.excluded: set[int] = set()


def _normalize_repo_rel_path(raw_path: str, *, sources: Sequence[str] = ()) -> str:
    cleaned = raw_path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        raise TestHealthValidationError("Coverage file path must not be empty")
    parts = [p for p in cleaned.split("/") if p]
    if any(p == ".." for p in parts):
        raise TestHealthValidationError(f"Path traversal rejected in coverage path: {raw_path}")
    norm = "/".join(parts)

    for src in sources:
        src_clean = src.replace("\\", "/").strip().strip("/")
        if not src_clean:
            continue
        src_tail = src_clean.rsplit("/", 1)[-1]
        if src_clean in {"src", "tests"} and not norm.startswith(f"{src_clean}/"):
            return f"{src_clean}/{norm}"
        if src_tail == "src" and not norm.startswith("src/"):
            return f"src/{norm}"
    return norm


def _parse_coverage_json_map(payload: Mapping[str, Any]) -> dict[str, _FileLineCoverage]:
    files_obj = payload.get("files")
    if not isinstance(files_obj, Mapping):
        raise TestHealthValidationError("coverage.py JSON payload must contain a 'files' object")

    result: dict[str, _FileLineCoverage] = {}
    for raw_path, fdata in files_obj.items():
        if not isinstance(raw_path, str) or not isinstance(fdata, Mapping):
            raise TestHealthValidationError("Invalid entry in coverage.py 'files' mapping")
        norm_path = _normalize_repo_rel_path(raw_path)
        bucket = result.setdefault(norm_path, _FileLineCoverage())
        for key, target in (
            ("executed_lines", bucket.executed),
            ("missing_lines", bucket.missing),
            ("excluded_lines", bucket.excluded),
        ):
            raw_lines = fdata.get(key, [])
            if not isinstance(raw_lines, Sequence) or isinstance(raw_lines, (str, bytes)):
                raise TestHealthValidationError(f"Invalid '{key}' list for '{norm_path}'")
            for item in raw_lines:
                if isinstance(item, bool) or not isinstance(item, int) or item < 1:
                    raise TestHealthValidationError(
                        f"Line numbers in '{key}' for '{norm_path}' must be positive integers"
                    )
                target.add(item)
        bucket.missing -= bucket.executed
    return result


def _parse_cobertura_xml_map(xml_text: str) -> dict[str, _FileLineCoverage]:
    root = _safe_parse_xml(xml_text, context="Cobertura XML")
    if _local_tag(root.tag) != "coverage":
        raise TestHealthValidationError(f"Unsupported Cobertura root tag '{_local_tag(root.tag)}'; expected 'coverage'")
    sources: list[str] = []
    for elem in root.iter():
        if _local_tag(elem.tag) == "source" and elem.text and elem.text.strip():
            sources.append(elem.text.strip())

    result: dict[str, _FileLineCoverage] = {}
    for cls_elem in root.iter():
        if _local_tag(cls_elem.tag) != "class":
            continue
        raw_filename = (cls_elem.attrib.get("filename") or "").strip()
        if not raw_filename:
            raise TestHealthValidationError("Cobertura <class> element missing 'filename'")
        norm_path = _normalize_repo_rel_path(raw_filename, sources=sources)
        bucket = result.setdefault(norm_path, _FileLineCoverage())
        for sub in cls_elem.iter():
            if _local_tag(sub.tag) != "line":
                continue
            raw_num = (sub.attrib.get("number") or "").strip()
            raw_hits = (sub.attrib.get("hits") or "0").strip()
            try:
                lineno = int(raw_num)
                hits = int(raw_hits)
            except ValueError as exc:
                raise TestHealthValidationError(f"Invalid Cobertura <line> attributes on '{norm_path}'") from exc
            if lineno < 1 or hits < 0:
                raise TestHealthValidationError(f"Out-of-range Cobertura <line> values on '{norm_path}'")
            if hits > 0:
                bucket.executed.add(lineno)
                bucket.missing.discard(lineno)
            elif lineno not in bucket.executed:
                bucket.missing.add(lineno)
    return result


def _classify_python_diff_line(
    code_line: str,
    in_docstring_delim: str | None,
) -> tuple[bool, str | None]:
    """Return ``(is_executable, next_docstring_delim)`` for one Python source line."""
    stripped = code_line.strip()

    if in_docstring_delim is not None:
        if in_docstring_delim in stripped:
            # Toggle off if an odd number of delimiter occurrences appear on this line.
            if stripped.count(in_docstring_delim) % 2 == 1:
                return False, None
        return False, in_docstring_delim

    if not stripped or stripped.startswith("#"):
        return False, None

    if stripped.startswith(('"""', "'''")):
        delim = stripped[:3]
        rest = stripped[3:]
        if delim in rest:
            return False, None
        return False, delim

    if _PRAGMA_NO_COVER_RE.search(stripped) is not None:
        return False, None

    if _NON_EXEC_LINE_RE.fullmatch(stripped) is not None:
        return False, None

    return True, None


def _extract_executable_diff_lines(
    diff_text: str,
    *,
    target_prefix: str = "src/",
) -> list[tuple[str, int]]:
    if not isinstance(diff_text, str):
        raise TestHealthValidationError("diff_text must be a string")
    if not diff_text.strip():
        return []

    added_locations: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    current_file: str | None = None
    in_hunk = False
    new_lineno = 0
    in_docstring_delim: str | None = None

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("diff --git "):
            current_file = None
            in_hunk = False
            in_docstring_delim = None
            continue

        if raw_line.startswith("--- ") and not in_hunk:
            continue

        if raw_line.startswith("+++ ") and not in_hunk:
            plus_target = raw_line[4:].strip()
            if plus_target == "/dev/null":
                current_file = None
            else:
                if plus_target.startswith("b/"):
                    plus_target = plus_target[2:]
                current_file = _normalize_repo_rel_path(plus_target)
            continue

        hunk_match = _DIFF_HUNK_RE.match(raw_line)
        if hunk_match is not None:
            new_lineno = int(hunk_match.group(1))
            in_hunk = True
            in_docstring_delim = None
            continue

        if not in_hunk:
            continue

        if raw_line.startswith("\\"):
            continue

        if raw_line.startswith("+"):
            if current_file is not None and current_file.startswith(target_prefix) and current_file.endswith(".py"):
                is_exec, in_docstring_delim = _classify_python_diff_line(raw_line[1:], in_docstring_delim)
                loc = (current_file, new_lineno)
                if is_exec and loc not in seen:
                    seen.add(loc)
                    added_locations.append(loc)
            new_lineno += 1
        elif raw_line.startswith(" "):
            if current_file is not None and current_file.startswith(target_prefix) and current_file.endswith(".py"):
                _, in_docstring_delim = _classify_python_diff_line(raw_line[1:], in_docstring_delim)
            new_lineno += 1
        elif raw_line.startswith("-"):
            continue
        else:
            in_hunk = False
            in_docstring_delim = None

    return added_locations


def evaluate_diff_coverage(
    coverage_payload: str | Mapping[str, Any],
    diff_text: str = "",
    *,
    min_total_coverage_pct: float = 80.0,
    min_diff_coverage_pct: float = 85.0,
    target_prefix: str = "src/",
) -> DiffCoverageReport:
    """Evaluate total line coverage and unified-diff changed-line coverage gates."""
    min_total = _validate_pct(min_total_coverage_pct, "min_total_coverage_pct")
    min_diff = _validate_pct(min_diff_coverage_pct, "min_diff_coverage_pct")

    if isinstance(coverage_payload, Mapping):
        file_map = _parse_coverage_json_map(coverage_payload)
    elif isinstance(coverage_payload, str):
        stripped_payload = coverage_payload.lstrip()
        if stripped_payload.startswith("{"):
            try:
                parsed_json = json.loads(coverage_payload)
            except json.JSONDecodeError as exc:
                raise TestHealthValidationError(f"Invalid coverage.py JSON: {exc}") from exc
            if not isinstance(parsed_json, Mapping):
                raise TestHealthValidationError("coverage.py JSON root must be an object")
            file_map = _parse_coverage_json_map(parsed_json)
        elif stripped_payload.startswith("<"):
            file_map = _parse_cobertura_xml_map(coverage_payload)
        else:
            raise TestHealthValidationError("coverage_payload must be coverage.py JSON or Cobertura XML")
    else:
        raise TestHealthValidationError("Unsupported coverage_payload type")

    total_statements = sum(len(fc.executed | fc.missing) for fc in file_map.values())
    covered_statements = sum(len(fc.executed) for fc in file_map.values())
    total_coverage_pct = round(100.0 * covered_statements / total_statements, 2) if total_statements > 0 else 100.0

    candidate_diff_locs = _extract_executable_diff_lines(diff_text, target_prefix=target_prefix)
    diff_executable_lines = 0
    diff_covered_lines = 0
    uncovered_diff_locations: list[str] = []

    for file_path, lineno in candidate_diff_locs:
        fc = file_map.get(file_path)
        if fc is not None and lineno in fc.excluded:
            continue
        diff_executable_lines += 1
        if fc is not None and lineno in fc.executed:
            diff_covered_lines += 1
        else:
            uncovered_diff_locations.append(f"{file_path}:{lineno}")

    diff_coverage_pct = (
        round(100.0 * diff_covered_lines / diff_executable_lines, 2) if diff_executable_lines > 0 else 100.0
    )

    total_passed = total_coverage_pct >= min_total
    diff_passed = diff_coverage_pct >= min_diff

    return DiffCoverageReport(
        total_statements=total_statements,
        covered_statements=covered_statements,
        total_coverage_pct=total_coverage_pct,
        diff_executable_lines=diff_executable_lines,
        diff_covered_lines=diff_covered_lines,
        diff_coverage_pct=diff_coverage_pct,
        min_total_coverage_pct=min_total,
        min_diff_coverage_pct=min_diff,
        uncovered_diff_locations=uncovered_diff_locations,
        total_passed=total_passed,
        diff_passed=diff_passed,
        passed=total_passed and diff_passed,
    )


def _read_utf8_nofollow(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise TestHealthValidationError(f"Failed to safely open '{path}': {exc}") from exc
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    try:
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TestHealthValidationError(f"Non-UTF8 test file '{path}': {exc}") from exc


def _collect_test_files_nofollow(root: Path, resolved_root: Path) -> list[Path]:
    collected: list[Path] = []

    def _walk(current: Path) -> None:
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            raise TestHealthValidationError(f"Unable to scan test directory '{current}': {exc}") from exc

        for entry in entries:
            if entry.is_symlink():
                raise TestHealthValidationError(f"Symlink entry inside tests directory rejected: {entry.path}")
            entry_path = Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                if entry.name in {"__pycache__", ".pytest_cache"}:
                    continue
                _walk(entry_path)
            elif entry.is_file(follow_symlinks=False):
                is_pytest_file = (entry.name.startswith("test_") and entry.name.endswith(".py")) or entry.name.endswith(
                    "_test.py"
                )
                if not is_pytest_file:
                    continue
                resolved_entry = entry_path.resolve()
                try:
                    resolved_entry.relative_to(resolved_root)
                except ValueError as exc:
                    raise TestHealthValidationError(f"Test file escaped tests root: {entry.path}") from exc
                collected.append(entry_path)

    _walk(root)
    return collected


def _decorator_target_mark(expr: ast.expr) -> str | None:
    target = expr.func if isinstance(expr, ast.Call) else expr
    if isinstance(target, ast.Attribute) and target.attr in {"skip", "xfail"}:
        owner = target.value
        if isinstance(owner, ast.Name) and owner.id == "mark":
            return target.attr
        if (
            isinstance(owner, ast.Attribute)
            and owner.attr == "mark"
            and isinstance(owner.value, ast.Name)
            and owner.value.id == "pytest"
        ):
            return target.attr
    return None


def _is_reasonless_skip_or_xfail(dec: ast.expr) -> str | None:
    mark_kind = _decorator_target_mark(dec)
    if mark_kind is None:
        return None
    if not isinstance(dec, ast.Call):
        return mark_kind

    if dec.args:
        first_arg = dec.args[0]
        if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str) and not first_arg.value.strip():
            return mark_kind
        return None

    for kw in dec.keywords:
        if kw.arg is None:
            return None
        if kw.arg == "reason":
            if isinstance(kw.value, ast.Constant):
                if kw.value.value is None:
                    return mark_kind
                if isinstance(kw.value.value, str) and not kw.value.value.strip():
                    return mark_kind
            return None

    return mark_kind


def _is_empty_test_body(body: Sequence[ast.stmt]) -> bool:
    stmts = list(body)
    if (
        stmts
        and isinstance(stmts[0], ast.Expr)
        and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    ):
        stmts = stmts[1:]
    if not stmts:
        return True
    for stmt in stmts:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
            continue
        return False
    return True


def _find_bare_sleep_linenos(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    time_aliases: set[str],
    sleep_aliases: set[str],
) -> list[int]:
    linenos: list[int] = []
    for sub in ast.walk(fn_node):
        if not isinstance(sub, ast.Call):
            continue
        func = sub.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "sleep"
            and isinstance(func.value, ast.Name)
            and func.value.id in time_aliases
        ):
            linenos.append(sub.lineno)
        elif isinstance(func, ast.Name) and func.id in sleep_aliases:
            linenos.append(sub.lineno)
    return sorted(linenos)


def audit_test_suite_hygiene(
    tests_dir: Path | str,
    *,
    fail_on_bare_sleep: bool = False,
) -> TestSuiteHygieneReport:
    """Scan a ``tests/`` tree read-only via Python ``ast`` for flake & skip hygiene."""
    root = Path(tests_dir)
    if root.is_symlink():
        raise TestHealthValidationError(f"Symlinked tests directory rejected: {root}")
    if not root.exists() or not root.is_dir():
        raise TestHealthValidationError(f"Tests directory does not exist: {root}")

    resolved_root = root.resolve()
    test_files = _collect_test_files_nofollow(root, resolved_root)

    total_test_functions = 0
    reasonless_skip_count = 0
    empty_test_count = 0
    bare_sleep_count = 0
    findings: list[TestHygieneFinding] = []
    sleep_severity: HygieneSeverity = "error" if fail_on_bare_sleep else "warning"

    for file_path in test_files:
        rel_posix = file_path.resolve().relative_to(resolved_root).as_posix()
        source_text = _read_utf8_nofollow(file_path)
        try:
            tree = ast.parse(source_text, filename=rel_posix)
        except SyntaxError as exc:
            raise TestHealthValidationError(f"SyntaxError while parsing test file '{rel_posix}': {exc}") from exc

        time_aliases = {"time"}
        sleep_aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "time":
                        time_aliases.add(alias.asname or "time")
            elif isinstance(node, ast.ImportFrom) and node.module == "time":
                for alias in node.names:
                    if alias.name == "sleep":
                        sleep_aliases.add(alias.asname or "sleep")

        fn_nodes = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
        ]
        fn_nodes.sort(key=lambda n: (n.lineno, n.col_offset))

        for fn_node in fn_nodes:
            total_test_functions += 1

            for dec in fn_node.decorator_list:
                mark_kind = _is_reasonless_skip_or_xfail(dec)
                if mark_kind is not None:
                    reasonless_skip_count += 1
                    findings.append(
                        TestHygieneFinding(
                            category="reasonless_skip_or_xfail",
                            severity="error",
                            file_path=rel_posix,
                            lineno=dec.lineno,
                            test_name=fn_node.name,
                            message=(
                                f"@pytest.mark.{mark_kind} on '{fn_node.name}' lacks an explicit non-empty reason"
                            ),
                        )
                    )

            if _is_empty_test_body(fn_node.body):
                empty_test_count += 1
                findings.append(
                    TestHygieneFinding(
                        category="empty_test_body",
                        severity="error",
                        file_path=rel_posix,
                        lineno=fn_node.lineno,
                        test_name=fn_node.name,
                        message=(f"Test '{fn_node.name}' has an empty body (pass/ellipsis only)"),
                    )
                )

            for sleep_lineno in _find_bare_sleep_linenos(
                fn_node,
                time_aliases=time_aliases,
                sleep_aliases=sleep_aliases,
            ):
                bare_sleep_count += 1
                findings.append(
                    TestHygieneFinding(
                        category="bare_time_sleep",
                        severity=sleep_severity,
                        file_path=rel_posix,
                        lineno=sleep_lineno,
                        test_name=fn_node.name,
                        message=(f"Test '{fn_node.name}' calls wall-clock sleep at line {sleep_lineno}"),
                    )
                )

    error_count = sum(1 for f in findings if f.severity == "error")
    warning_count = sum(1 for f in findings if f.severity == "warning")

    return TestSuiteHygieneReport(
        total_test_files=len(test_files),
        total_test_functions=total_test_functions,
        reasonless_skip_count=reasonless_skip_count,
        empty_test_count=empty_test_count,
        bare_sleep_count=bare_sleep_count,
        error_count=error_count,
        warning_count=warning_count,
        passed=error_count == 0,
        findings=tuple(findings),
    )


def _validate_signing_secret(signing_secret: str) -> bytes:
    if not isinstance(signing_secret, str) or len(signing_secret.strip()) < 16:
        raise TestHealthValidationError("signing_secret must be at least 16 non-whitespace chars")
    return signing_secret.encode("utf-8")


def _compute_receipt_hmac(receipt_body: Mapping[str, Any], secret_bytes: bytes) -> str:
    unsigned = {k: v for k, v in receipt_body.items() if k != "receipt_hmac"}
    canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(secret_bytes, canonical, hashlib.sha256).hexdigest()


def build_signed_test_health_receipt(
    *,
    tenant_id: str,
    commit_sha: str,
    signing_secret: str,
    run_analysis: TestRunAnalysisReport | None = None,
    coverage_report: DiffCoverageReport | None = None,
    hygiene_report: TestSuiteHygieneReport | None = None,
    receipt_id: str | None = None,
) -> TestHealthReceipt:
    """Construct and sign an immutable ``TestHealthReceipt`` with HMAC-SHA256."""
    norm_tenant = _validate_tenant_id(tenant_id)
    norm_sha = _validate_commit_sha(commit_sha)
    secret_bytes = _validate_signing_secret(signing_secret)

    if run_analysis is None and coverage_report is None and hygiene_report is None:
        raise TestHealthValidationError("At least one of run_analysis, coverage_report, or hygiene_report is required")

    resolved_id = _validate_receipt_id(receipt_id) if receipt_id is not None else f"thr-{uuid.uuid4().hex}"
    created_at = datetime.now(UTC).isoformat()
    overall_passed = all(
        [
            run_analysis.passed_gate if run_analysis is not None else True,
            coverage_report.passed if coverage_report is not None else True,
            hygiene_report.passed if hygiene_report is not None else True,
        ]
    )

    provisional = TestHealthReceipt(
        receipt_id=resolved_id,
        tenant_id=norm_tenant,
        commit_sha=norm_sha,
        created_at=created_at,
        overall_passed=overall_passed,
        receipt_hmac="0" * 64,
        run_analysis=run_analysis,
        coverage_report=coverage_report,
        hygiene_report=hygiene_report,
    )
    digest = _compute_receipt_hmac(provisional.model_dump(mode="json"), secret_bytes)
    return provisional.model_copy(update={"receipt_hmac": digest})


class TestHealthStore:
    """SQLite WAL store for tenant-isolated, HMAC-verified ``TestHealthReceipt`` records."""

    __test__ = False

    def __init__(self, db_path: Path | str, *, signing_secret: str) -> None:
        self._secret_bytes = _validate_signing_secret(signing_secret)
        raw_path = Path(db_path)
        self._validate_db_path(raw_path)
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        self._validate_db_path(raw_path)
        self._db_path = raw_path
        self._init_schema()

    @staticmethod
    def _validate_db_path(path: Path) -> None:
        if path.is_symlink() or path.parent.is_symlink():
            raise TestHealthValidationError(f"Symlink SQLite path rejected: {path}")
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.is_symlink():
                raise TestHealthValidationError(f"Symlink SQLite sidecar rejected: {sidecar}")
        if path.exists():
            if not path.is_file():
                raise TestHealthValidationError(f"SQLite path is not a regular file: {path}")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(path, flags)
            except OSError as exc:
                raise TestHealthValidationError(f"SQLite path failed O_NOFOLLOW check: {path}") from exc
            os.close(fd)

    def _connect(self) -> sqlite3.Connection:
        self._validate_db_path(self._db_path)
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS test_health_receipts (
                        receipt_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        commit_sha TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        overall_passed INTEGER NOT NULL,
                        receipt_hmac TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_test_health_tenant_created
                        ON test_health_receipts (tenant_id, created_at DESC)
                    """
                )
        finally:
            conn.close()

    def wal_mode(self) -> str:
        """Return active SQLite ``journal_mode`` (expected ``'wal'``)."""
        conn = self._connect()
        try:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""
        finally:
            conn.close()

    def _verify_receipt_hmac(self, receipt: TestHealthReceipt) -> None:
        expected = _compute_receipt_hmac(receipt.model_dump(mode="json"), self._secret_bytes)
        if not hmac.compare_digest(receipt.receipt_hmac, expected):
            raise TestHealthValidationError(f"Receipt '{receipt.receipt_id}' failed HMAC-SHA256 verification")

    def save_receipt(self, receipt: TestHealthReceipt) -> TestHealthReceipt:
        """Verify HMAC signature and persist ``receipt`` scoped to its tenant."""
        if not isinstance(receipt, TestHealthReceipt):
            raise TestHealthValidationError("receipt must be a TestHealthReceipt instance")
        norm_tenant = _validate_tenant_id(receipt.tenant_id)
        norm_id = _validate_receipt_id(receipt.receipt_id)
        _validate_commit_sha(receipt.commit_sha)
        self._verify_receipt_hmac(receipt)

        payload_json = json.dumps(
            receipt.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        )
        conn = self._connect()
        try:
            with conn:
                existing = conn.execute(
                    "SELECT tenant_id FROM test_health_receipts WHERE receipt_id = ?",
                    (norm_id,),
                ).fetchone()
                if existing is not None and existing[0] != norm_tenant:
                    raise TestHealthValidationError(f"Receipt ID '{norm_id}' already belongs to another tenant")
                conn.execute(
                    """
                    INSERT INTO test_health_receipts (
                        receipt_id,
                        tenant_id,
                        commit_sha,
                        created_at,
                        overall_passed,
                        receipt_hmac,
                        payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(receipt_id) DO UPDATE SET
                        commit_sha = excluded.commit_sha,
                        created_at = excluded.created_at,
                        overall_passed = excluded.overall_passed,
                        receipt_hmac = excluded.receipt_hmac,
                        payload_json = excluded.payload_json
                    """,
                    (
                        norm_id,
                        norm_tenant,
                        receipt.commit_sha,
                        receipt.created_at,
                        int(receipt.overall_passed),
                        receipt.receipt_hmac,
                        payload_json,
                    ),
                )
        finally:
            conn.close()
        return receipt

    def _deserialize_and_verify_row(
        self,
        *,
        payload_json: str,
        row_hmac: str,
        expected_tenant_id: str,
    ) -> TestHealthReceipt:
        try:
            raw_obj = json.loads(payload_json)
            receipt = TestHealthReceipt.model_validate(raw_obj)
        except (json.JSONDecodeError, ValidationError) as exc:
            raise TestHealthValidationError(f"Corrupted persisted TestHealthReceipt JSON: {exc}") from exc

        if receipt.tenant_id != expected_tenant_id:
            raise TestHealthValidationError("Persisted receipt tenant_id mismatch")
        if not hmac.compare_digest(receipt.receipt_hmac, row_hmac):
            raise TestHealthValidationError("Persisted receipt HMAC column mismatch")
        self._verify_receipt_hmac(receipt)
        return receipt

    def get_receipt(self, receipt_id: str, *, tenant_id: str) -> TestHealthReceipt:
        """Load and HMAC-verify a single receipt for ``tenant_id`` (404 on unknown/cross-tenant)."""
        norm_id = _validate_receipt_id(receipt_id)
        norm_tenant = _validate_tenant_id(tenant_id)
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT payload_json, receipt_hmac
                FROM test_health_receipts
                WHERE receipt_id = ? AND tenant_id = ?
                """,
                (norm_id, norm_tenant),
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            raise TestHealthNotFoundError(f"Test health receipt '{norm_id}' not found")
        return self._deserialize_and_verify_row(
            payload_json=str(row[0]),
            row_hmac=str(row[1]),
            expected_tenant_id=norm_tenant,
        )

    def list_receipts(self, *, tenant_id: str, limit: int = 50) -> list[TestHealthReceipt]:
        """List and HMAC-verify receipts belonging strictly to ``tenant_id``."""
        norm_tenant = _validate_tenant_id(tenant_id)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 500:
            raise TestHealthValidationError("limit must be an integer between 1 and 500")
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT payload_json, receipt_hmac
                FROM test_health_receipts
                WHERE tenant_id = ?
                ORDER BY created_at DESC, receipt_id DESC
                LIMIT ?
                """,
                (norm_tenant, limit),
            ).fetchall()
        finally:
            conn.close()

        return [
            self._deserialize_and_verify_row(
                payload_json=str(r[0]),
                row_hmac=str(r[1]),
                expected_tenant_id=norm_tenant,
            )
            for r in rows
        ]

    def delete_receipt(self, receipt_id: str, *, tenant_id: str) -> None:
        """Delete a receipt scoped to ``tenant_id`` (404 on unknown or cross-tenant ID)."""
        norm_id = _validate_receipt_id(receipt_id)
        norm_tenant = _validate_tenant_id(tenant_id)
        conn = self._connect()
        try:
            with conn:
                cur = conn.execute(
                    "DELETE FROM test_health_receipts WHERE receipt_id = ? AND tenant_id = ?",
                    (norm_id, norm_tenant),
                )
        finally:
            conn.close()

        if cur.rowcount == 0:
            raise TestHealthNotFoundError(f"Test health receipt '{norm_id}' not found")


__all__ = [
    "ClassifiedTestCase",
    "DEFAULT_MAX_XML_BYTES",
    "DiffCoverageReport",
    "JUnitRunSummary",
    "JUnitTestCaseResult",
    "TestHealthError",
    "TestHealthNotFoundError",
    "TestHealthReceipt",
    "TestHealthStore",
    "TestHealthValidationError",
    "TestHygieneFinding",
    "TestRunAnalysisReport",
    "TestSuiteHygieneReport",
    "analyze_test_runs",
    "audit_test_suite_hygiene",
    "build_signed_test_health_receipt",
    "evaluate_diff_coverage",
    "parse_junit_xml",
]
