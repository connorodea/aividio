"""Web readiness auditor: UX-audit fix verification, strict CSP security auditing, and Core Web Vitals p75 gates.

Addresses three ``prod-readiness-2026-11-11.json`` gaps without modifying ``web/*``:
1. Customer Path ``not_measured`` (line 166): verifies whether all 9 ``docs/UX-AUDIT.md`` fixes are present.
2. Security gap (line 80): extracts and audits ``web/next.config.ts`` CSP (flagging ``'unsafe-inline'`` in
   ``script-src``) and builds hardened cryptographic nonce-based CSP headers with ``'strict-dynamic'``.
3. Performance ``not_measured`` (line 126): computes Core Web Vitals ``p75`` grouped by ``(route, form_factor)``
   across mobile (``390x844``) and desktop (``1440x900``) budgets.
"""

from __future__ import annotations

import base64
import binascii
import math
import os
import re
import secrets
import sqlite3
import stat
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_AUDITED_FILE_BYTES = 4 * 1024 * 1024
MIN_NONCE_BYTES = 16
MAX_NONCE_BYTES = 128

FormFactor = Literal["mobile", "desktop"]
VitalRating = Literal["good", "needs_improvement", "poor"]
CspSeverity = Literal["critical", "high", "medium", "low"]

CANONICAL_VIEWPORTS: dict[FormFactor, str] = {
    "mobile": "390x844",
    "desktop": "1440x900",
}

_NONCE_TOKEN_RE = re.compile(r"^[A-Za-z0-9+/=_-]{22,256}$")
_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_TAILWIND_HEIGHT_RE = re.compile(r"\b(?:min-h|h|size)-(\d+(?:\.\d+)?)\b")
_TAILWIND_PX_HEIGHT_RE = re.compile(r"\b(?:min-h|h|size)-\[(\d+(?:\.\d+)?)px\]")


class WebReadinessError(ValueError):
    """Raised on invalid input, symlink traversal, or malformed web configuration (HTTP 422)."""

    status_code: int = 422

    def __init__(self, message: str, *, code: str = "web_readiness_error") -> None:
        super().__init__(message)
        self.code = code
        self.status_code = 422


class WebReadinessNotFoundError(LookupError):
    """Raised when a persisted web readiness report does not exist in the caller's scope (HTTP 404)."""

    status_code: int = 404

    def __init__(self, message: str, *, code: str = "web_readiness_not_found") -> None:
        super().__init__(message)
        self.code = code
        self.status_code = 404


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_scope_id(scope_id: str) -> str:
    if not isinstance(scope_id, str) or not _SCOPE_ID_RE.fullmatch(scope_id):
        raise WebReadinessError("scope_id must be 1..128 safe ASCII identifier characters")
    return scope_id


def _ensure_safe_dir(dir_path: Path | str, *, label: str = "directory") -> tuple[Path, Path]:
    raw = Path(dir_path)
    if raw.is_symlink() or raw.parent.is_symlink():
        raise WebReadinessError(f"{label} must not be a symbolic link: {raw}", code="symlink_rejected")
    try:
        resolved = raw.resolve(strict=True)
    except OSError as exc:
        raise WebReadinessError(f"{label} does not exist or cannot be resolved: {raw}") from exc
    if not resolved.is_dir():
        raise WebReadinessError(f"{label} must be a directory: {raw}")
    return raw, resolved


def _read_regular_file_nofollow(target: Path, *, label: str) -> str:
    if target.is_symlink() or target.parent.is_symlink():
        raise WebReadinessError(f"{label} must not be a symbolic link: {target}", code="symlink_rejected")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise WebReadinessError(f"Unable to open {label} safely: {target}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise WebReadinessError(f"{label} must be a regular file: {target}")
        if st.st_size > MAX_AUDITED_FILE_BYTES:
            raise WebReadinessError(f"{label} exceeds maximum audited size ({MAX_AUDITED_FILE_BYTES} bytes)")
        chunks: list[bytes] = []
        remaining = MAX_AUDITED_FILE_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw_bytes = b"".join(chunks)
        if len(raw_bytes) > MAX_AUDITED_FILE_BYTES:
            raise WebReadinessError(f"{label} exceeds maximum audited size ({MAX_AUDITED_FILE_BYTES} bytes)")
    finally:
        os.close(fd)
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WebReadinessError(f"{label} is not valid UTF-8: {target}") from exc


def _read_within_root(raw_root: Path, resolved_root: Path, rel_posix: str) -> str:
    rel = Path(rel_posix)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise WebReadinessError(f"Unsafe relative path requested: {rel_posix}", code="path_traversal_rejected")
    cur = raw_root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise WebReadinessError(
                f"Audited web source path contains symbolic link: {rel_posix}",
                code="symlink_rejected",
            )
    try:
        resolved_target = cur.resolve(strict=True)
    except OSError as exc:
        raise WebReadinessError(f"Required web source file missing: {rel_posix}") from exc
    if not resolved_target.is_relative_to(resolved_root):
        raise WebReadinessError(
            f"Audited path escaped web root containment: {rel_posix}",
            code="path_traversal_rejected",
        )
    return _read_regular_file_nofollow(cur, label=rel_posix)


# ---------------------------------------------------------------------------
# 1. Nine docs/UX-AUDIT.md Fix Verifier
# ---------------------------------------------------------------------------


class UxFindingVerdict(BaseModel):
    """Verification verdict for a single ``docs/UX-AUDIT.md`` finding (#1-#9)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    finding_id: int = Field(ge=1, le=9)
    area: str
    title: str
    passed: bool
    files_checked: list[str]
    matched_evidence: list[str]
    missing_requirements: list[str]


class UxAuditVerificationReport(BaseModel):
    """Aggregate verification report across all nine ``docs/UX-AUDIT.md`` fixes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    report_id: str = Field(default_factory=lambda: f"ux_{uuid.uuid4().hex[:16]}")
    scope_id: str = "default"
    web_root: str
    audited_at: str = Field(default_factory=_utc_now_iso)
    total_findings: int = 9
    verified_count: int = Field(ge=0, le=9)
    missing_ids: list[int]
    all_present: bool
    findings: list[UxFindingVerdict]


def _max_tailwind_height_px(snippet: str) -> float:
    heights: list[float] = [float(m) * 4.0 for m in _TAILWIND_HEIGHT_RE.findall(snippet)]
    heights.extend(float(m) for m in _TAILWIND_PX_HEIGHT_RE.findall(snippet))
    return max(heights, default=0.0)


def _check_finding_1(create_form: str, jobs_route: str) -> UxFindingVerdict:
    matched: list[str] = []
    missing: list[str] = []

    has_mode_switch = (
        'aria-label="Script source"' in create_form
        and '["topic",' in create_form
        and '["script",' in create_form
        and ("My own script" in create_form or "My script" in create_form)
    )
    if has_mode_switch:
        matched.append('CreateForm.tsx: radiogroup "Script source" with topic/script mode switch')
    else:
        missing.append('Missing "Script source" topic/script mode switch in CreateForm.tsx')

    has_bounds = bool(
        re.search(r"\bSCRIPT_MIN\s*=\s*20\b", create_form) and re.search(r"\bSCRIPT_MAX\s*=\s*5000\b", create_form)
    )
    if has_bounds:
        matched.append("CreateForm.tsx: SCRIPT_MIN = 20 and SCRIPT_MAX = 5000 character bounds")
    else:
        missing.append("Missing exact SCRIPT_MIN = 20 / SCRIPT_MAX = 5000 bounds in CreateForm.tsx")

    has_editor_and_counter = (
        'data-testid="script-input"' in create_form
        and "maxLength={SCRIPT_MAX}" in create_form
        and "{script.length}/{SCRIPT_MAX}" in create_form
        and "&lt;break" in create_form
    )
    if has_editor_and_counter:
        matched.append("CreateForm.tsx: script-input textarea with maxLength, counter, and scene/break help")
    else:
        missing.append("Missing script-input editor, counter, or markup help in CreateForm.tsx")

    has_route_validation = (
        "input.script.trim().length < 20" in jobs_route
        and "input.script.length > 5000" in jobs_route
        and "narration.script = input.script.trim()" in jobs_route
    )
    if has_route_validation:
        matched.append("app/api/jobs/route.ts: 20-5000 script validation and narration.script forwarding")
    else:
        missing.append("Missing 20-5000 script validation/forwarding in app/api/jobs/route.ts")

    return UxFindingVerdict(
        finding_id=1,
        area="Create flow",
        title="Own script mode switch with 20-5000 character counter and markup help",
        passed=len(missing) == 0,
        files_checked=["app/components/CreateForm.tsx", "app/api/jobs/route.ts"],
        matched_evidence=matched,
        missing_requirements=missing,
    )


def _check_finding_2(create_form: str) -> UxFindingVerdict:
    matched: list[str] = []
    missing: list[str] = []

    has_numbered_steps = all(
        token in create_form
        for token in (
            "n={1}",
            'id="step-content"',
            "n={2}",
            'id="step-look"',
            "n={3}",
            'id="step-voice"',
            "Step {n}:",
        )
    )
    if has_numbered_steps:
        matched.append("CreateForm.tsx: numbered Step 1 (content), Step 2 (look), Step 3 (voice)")
    else:
        missing.append("Missing numbered Step 1-3 structure in CreateForm.tsx")

    has_render_rail = (
        'aria-labelledby="render-title"' in create_form
        and 'id="render-title"' in create_form
        and "lg:sticky" in create_form
    )
    if has_render_rail:
        matched.append("CreateForm.tsx: Step 4 sticky Render rail with live preview")
    else:
        missing.append("Missing sticky Render rail in CreateForm.tsx")

    has_render_summary = 'data-testid="render-summary"' in create_form and all(
        f'["{key}"' in create_form for key in ("Source", "Look", "Voice", "Speed", "Format", "Length")
    )
    if has_render_summary:
        matched.append(
            'CreateForm.tsx: data-testid="render-summary" listing Source, Look, Voice, Speed, Format, Length'
        )
    else:
        missing.append('Missing data-testid="render-summary" or required summary rows in CreateForm.tsx')

    has_mobile_fixed_bar = (
        "fixed inset-x-0 bottom-0" in create_form
        and "safe-area-inset-bottom" in create_form
        and "lg:hidden" in create_form
    )
    if has_mobile_fixed_bar:
        matched.append("CreateForm.tsx: safe-area-aware fixed bottom Generate bar on mobile viewports")
    else:
        missing.append("Missing fixed mobile bottom Generate bar in CreateForm.tsx")

    return UxFindingVerdict(
        finding_id=2,
        area="Create flow",
        title="Numbered 1-4 step path with sticky render summary and fixed mobile bar",
        passed=len(missing) == 0,
        files_checked=["app/components/CreateForm.tsx"],
        matched_evidence=matched,
        missing_requirements=missing,
    )


def _check_finding_3(job_detail: str) -> UxFindingVerdict:
    matched: list[str] = []
    missing: list[str] = []

    has_classifier = "export function describeFailure(" in job_detail and "function isReadable(" in job_detail
    if has_classifier:
        matched.append("JobDetail.tsx: describeFailure() and isReadable() human-message classifier")
    else:
        missing.append("Missing describeFailure() / isReadable() classifier in JobDetail.tsx")

    has_medical_refusal = (
        'low.includes("medical")' in job_detail
        and 'title: "Your script was refused"' in job_detail
        and 'retry: "topic"' in job_detail
        and "Make it from the topic" in job_detail
    )
    if has_medical_refusal:
        matched.append('JobDetail.tsx: explicit medical script refusal ("Your script was refused" -> retry as topic)')
    else:
        missing.append("Missing actionable medical script refusal handling in JobDetail.tsx")

    has_visible_reason_and_scoped_temp = (
        'data-testid="job-failure"' in job_detail
        and "{failure.reason ?" in job_detail
        and "!failure.reason" in job_detail
        and 'low.includes("timeout")' in job_detail
    )
    if has_visible_reason_and_scoped_temp:
        matched.append("JobDetail.tsx: readable API reason surfaced upfront; Technical details hidden when readable")
    else:
        missing.append("Missing upfront failure.reason rendering or transient-only timeout scoping in JobDetail.tsx")

    return UxFindingVerdict(
        finding_id=3,
        area="Job errors",
        title="Actionable non-generic failed-job messages and fix actions",
        passed=len(missing) == 0,
        files_checked=["app/components/JobDetail.tsx"],
        matched_evidence=matched,
        missing_requirements=missing,
    )


def _check_finding_4(job_detail: str, types_ts: str) -> UxFindingVerdict:
    matched: list[str] = []
    missing: list[str] = []

    retry_match = re.search(
        r"async function retry\([^)]*\)\s*\{(?P<body>.*?)\n  \}",
        job_detail,
        flags=re.DOTALL,
    )
    retry_body = retry_match.group("body") if retry_match else ""
    preserves_script = "o.script" in retry_body and "script: o.script" in retry_body
    preserves_voice = "o.voice" in retry_body and "voice: o.voice" in retry_body
    preserves_speed = "o.speed" in retry_body and "speed: o.speed" in retry_body

    if preserves_script and preserves_voice and preserves_speed:
        matched.append("JobDetail.tsx: retry() forwards original job.options (script, voice, speed)")
    else:
        missing.append("retry() in JobDetail.tsx does not preserve all of script, voice, and speed")

    has_topic_options = (
        "interface TopicOptions" in types_ts
        and "script?:" in types_ts
        and "voice?:" in types_ts
        and "speed?:" in types_ts
    )
    if has_topic_options:
        matched.append("lib/types.ts: TopicOptions defines script, voice, and speed on Job.options")
    else:
        missing.append("Missing TopicOptions (script, voice, speed) definition in lib/types.ts")

    return UxFindingVerdict(
        finding_id=4,
        area="Job errors",
        title="Generate again retry() preserves original script, voice, and speed options",
        passed=len(missing) == 0,
        files_checked=["app/components/JobDetail.tsx", "lib/types.ts"],
        matched_evidence=matched,
        missing_requirements=missing,
    )


def _check_finding_5(stage_timeline: str, e2e_spec: str) -> UxFindingVerdict:
    matched: list[str] = []
    missing: list[str] = []

    omits_research = (
        "export const SCRIPT_STAGES" in stage_timeline
        and 's.id !== "research"' in stage_timeline
        and "if (job.options?.script) return SCRIPT_STAGES;" in stage_timeline
    )
    if omits_research:
        matched.append('StageTimeline.tsx: SCRIPT_STAGES filters out "research" when job.options?.script is set')
    else:
        missing.append('StageTimeline.tsx does not omit "research" stage for script-mode jobs')

    has_e2e_guard = 'not.toContainText("Research")' in e2e_spec
    if has_e2e_guard:
        matched.append('e2e/create-flow.spec.ts: asserts Render stages list excludes "Research" for script jobs')
    else:
        missing.append('Missing E2E assertion excluding "Research" in e2e/create-flow.spec.ts')

    return UxFindingVerdict(
        finding_id=5,
        area="Progress",
        title="Script-mode progress omits skipped Research stage",
        passed=len(missing) == 0,
        files_checked=["app/components/StageTimeline.tsx", "e2e/create-flow.spec.ts"],
        matched_evidence=matched,
        missing_requirements=missing,
    )


def _check_finding_6(job_detail: str, delete_card: str) -> UxFindingVerdict:
    matched: list[str] = []
    missing: list[str] = []

    has_download_trigger = (
        "setDownloaded(true)" in job_detail and "prompted={downloaded}" in job_detail and "Download MP4" in job_detail
    )
    if has_download_trigger:
        matched.append("JobDetail.tsx: Download MP4 sets downloaded=true and prompts DeleteFromServer")
    else:
        missing.append("Missing Download MP4 -> prompted={downloaded} handoff in JobDetail.tsx")

    has_bundle_files = all(
        f'name: "{fname}"' in job_detail for fname in ("captions.srt", "timeline.json", "metadata.json", "cover.jpg")
    )
    if has_bundle_files:
        matched.append("JobDetail.tsx: lists captions.srt, timeline.json, metadata.json, and cover.jpg bundle links")
    else:
        missing.append("Missing metadata.json or cover.jpg bundle download links in JobDetail.tsx")

    has_confirm_delete_prompt = (
        "scrollIntoView" in delete_card
        and "Download started." in delete_card
        and "I have downloaded and saved this video" in delete_card
        and "disabled={!confirmed || busy}" in delete_card
    )
    if has_confirm_delete_prompt:
        matched.append("DeleteFromServer.tsx: scrolls into view on download and requires confirmation checkbox")
    else:
        missing.append("Missing scrollIntoView prompt or confirmation gate in DeleteFromServer.tsx")

    return UxFindingVerdict(
        finding_id=6,
        area="Result page",
        title="Post-download confirm-and-delete prompt plus metadata.json and cover.jpg links",
        passed=len(missing) == 0,
        files_checked=["app/components/JobDetail.tsx", "app/components/DeleteFromServer.tsx"],
        matched_evidence=matched,
        missing_requirements=missing,
    )


def _check_finding_7(create_form: str) -> UxFindingVerdict:
    matched: list[str] = []
    missing: list[str] = []

    preview_match = re.search(
        r"<button[^>]*data-testid=\"voice-preview\"[^>]*>",
        create_form,
        flags=re.DOTALL,
    )
    preview_tag = preview_match.group(0) if preview_match else ""
    has_preview_hint = "disabled={!voice || previewing}" in preview_tag and "Pick a voice to preview it" in preview_tag
    if has_preview_hint:
        matched.append('CreateForm.tsx: voice-preview button includes disabled hint ("Pick a voice to preview it")')
    else:
        missing.append("Missing disabled voice-preview reason hint in CreateForm.tsx")

    has_voicebox_state = (
        'data-testid="voice-help"' in create_form
        and 'data-testid="voicebox-unreachable"' in create_form
        and "Use your own voices with Voicebox" in create_form
        and "/settings#integrations" in create_form
    )
    if has_voicebox_state:
        matched.append("CreateForm.tsx: voice-help count summary and Voicebox connection/empty state lines")
    else:
        missing.append("Missing voice-help or Voicebox state lines under voice picker in CreateForm.tsx")

    return UxFindingVerdict(
        finding_id=7,
        area="Voice",
        title="Voice preview disabled hint and Voicebox state line under picker",
        passed=len(missing) == 0,
        files_checked=["app/components/CreateForm.tsx"],
        matched_evidence=matched,
        missing_requirements=missing,
    )


def _check_finding_8(create_form: str, ui_tsx: str, delete_card: str) -> UxFindingVerdict:
    matched: list[str] = []
    missing: list[str] = []

    slider_match = re.search(
        r'<input\s+id="speed"\s+type="range".*?/>',
        create_form,
        flags=re.DOTALL,
    )
    slider_tag = slider_match.group(0) if slider_match else ""
    slider_px = _max_tailwind_height_px(slider_tag)
    if slider_px >= 24.0:
        matched.append(f"CreateForm.tsx: #speed range input hit height is {int(slider_px)}px (>= 24px WCAG 2.5.8)")
    else:
        missing.append(f"#speed range input hit height is {int(slider_px)}px (< 24px WCAG 2.5.8 minimum)")

    reset_match = re.search(
        r"<button[^>]*onClick=\{\(\)\s*=>\s*setSpeed\(null\)\}[^>]*>",
        create_form,
        flags=re.DOTALL,
    )
    reset_tag = reset_match.group(0) if reset_match else ""
    uses_button_token = "button.ghost" in reset_tag or "button.secondary" in reset_tag
    ghost_default_px = 40.0 if "ghost: `${BASE} h-10" in ui_tsx else 0.0
    explicit_reset_px = _max_tailwind_height_px(reset_tag)
    reset_px = explicit_reset_px if explicit_reset_px > 0.0 else ghost_default_px
    if uses_button_token and reset_px >= 24.0:
        matched.append(f"CreateForm.tsx: pace reset uses button control at {int(reset_px)}px (>= 24px WCAG 2.5.8)")
    else:
        missing.append("Pace reset control is missing button styling or >= 24px touch target height")

    confirm_label_px = _max_tailwind_height_px(delete_card)
    if confirm_label_px >= 44.0:
        matched.append(f"DeleteFromServer.tsx: confirmation label target height is {int(confirm_label_px)}px")
    else:
        missing.append("DeleteFromServer.tsx confirmation label height < 44px")

    return UxFindingVerdict(
        finding_id=8,
        area="Touch targets",
        title="WCAG 2.5.8 >= 24px / 44px touch target sizing on speed slider and reset button",
        passed=len(missing) == 0,
        files_checked=[
            "app/components/CreateForm.tsx",
            "app/components/ui.tsx",
            "app/components/DeleteFromServer.tsx",
        ],
        matched_evidence=matched,
        missing_requirements=missing,
    )


def _check_finding_9(create_form: str) -> UxFindingVerdict:
    matched: list[str] = []
    missing: list[str] = []

    speed_section_idx = create_form.find('htmlFor="speed"')
    speed_window = (
        create_form[max(0, speed_section_idx - 160) : speed_section_idx + 520] if speed_section_idx >= 0 else ""
    )

    has_run_together_bug = '"template pace"' in speed_window or "Speed template pace" in create_form
    has_middle_dot_copy = "Speed · Template pace" in create_form
    has_flex_separated_copy = (
        "justify-between" in speed_window and "Speed" in speed_window and '"Template pace"' in speed_window
    )

    if not has_run_together_bug and (has_middle_dot_copy or has_flex_separated_copy):
        matched.append(
            'CreateForm.tsx: "Speed" and capitalized "Template pace" are visually separated (no "Speed template pace")'
        )
    else:
        missing.append(
            'Speed label still contains lowercase run-together "template pace" or lacks "Template pace" separation'
        )

    return UxFindingVerdict(
        finding_id=9,
        area="Copy",
        title='Separated "Speed" and "Template pace" copy instead of run-together phrase',
        passed=len(missing) == 0,
        files_checked=["app/components/CreateForm.tsx"],
        matched_evidence=matched,
        missing_requirements=missing,
    )


def verify_ux_audit_fixes(
    web_root: Path | str,
    *,
    scope_id: str = "default",
) -> UxAuditVerificationReport:
    """Inspect ``web/`` source files and verify all 9 ``docs/UX-AUDIT.md`` fixes deterministically."""
    validated_scope = _validate_scope_id(scope_id)
    raw_root, resolved_root = _ensure_safe_dir(web_root, label="web_root")

    create_form = _read_within_root(raw_root, resolved_root, "app/components/CreateForm.tsx")
    jobs_route = _read_within_root(raw_root, resolved_root, "app/api/jobs/route.ts")
    job_detail = _read_within_root(raw_root, resolved_root, "app/components/JobDetail.tsx")
    stage_timeline = _read_within_root(raw_root, resolved_root, "app/components/StageTimeline.tsx")
    delete_card = _read_within_root(raw_root, resolved_root, "app/components/DeleteFromServer.tsx")
    ui_tsx = _read_within_root(raw_root, resolved_root, "app/components/ui.tsx")
    types_ts = _read_within_root(raw_root, resolved_root, "lib/types.ts")
    e2e_spec = _read_within_root(raw_root, resolved_root, "e2e/create-flow.spec.ts")

    verdicts = [
        _check_finding_1(create_form, jobs_route),
        _check_finding_2(create_form),
        _check_finding_3(job_detail),
        _check_finding_4(job_detail, types_ts),
        _check_finding_5(stage_timeline, e2e_spec),
        _check_finding_6(job_detail, delete_card),
        _check_finding_7(create_form),
        _check_finding_8(create_form, ui_tsx, delete_card),
        _check_finding_9(create_form),
    ]
    missing_ids = [v.finding_id for v in verdicts if not v.passed]
    verified_count = sum(1 for v in verdicts if v.passed)

    return UxAuditVerificationReport(
        scope_id=validated_scope,
        web_root=str(resolved_root),
        total_findings=9,
        verified_count=verified_count,
        missing_ids=missing_ids,
        all_present=len(missing_ids) == 0,
        findings=verdicts,
    )


# ---------------------------------------------------------------------------
# 2. Strict Nonce-Based CSP Builder, Parser & Inline-Script Security Auditor
# ---------------------------------------------------------------------------


class CspFinding(BaseModel):
    """Single security finding discovered when auditing a Content-Security-Policy header."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    severity: CspSeverity
    directive: str
    message: str
    remediation: str


class CspAuditReport(BaseModel):
    """Structured security audit report for a Content-Security-Policy header."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    report_id: str = Field(default_factory=lambda: f"csp_{uuid.uuid4().hex[:16]}")
    scope_id: str = "default"
    source_label: str = "inline"
    audited_at: str = Field(default_factory=_utc_now_iso)
    raw_csp: str
    directives: dict[str, list[str]]
    score: float = Field(ge=0.0, le=100.0)
    passed: bool
    high_or_critical_count: int = Field(ge=0)
    has_script_nonce: bool
    has_strict_dynamic: bool
    has_frame_ancestors_none: bool
    has_object_src_none: bool
    has_base_uri_none: bool
    findings: list[CspFinding]


def generate_csp_nonce(num_bytes: int = 16) -> str:
    """Generate a cryptographic base64 CSP nonce with >= 128 bits of entropy."""
    if isinstance(num_bytes, bool) or not isinstance(num_bytes, int):
        raise WebReadinessError("num_bytes must be an integer >= 16")
    if num_bytes < MIN_NONCE_BYTES or num_bytes > MAX_NONCE_BYTES:
        raise WebReadinessError(
            f"CSP nonce entropy must be between {MIN_NONCE_BYTES} and {MAX_NONCE_BYTES} bytes (>= 128 bits)"
        )
    return base64.b64encode(secrets.token_bytes(num_bytes)).decode("ascii")


def _validate_csp_nonce_value(nonce: str) -> str:
    if not isinstance(nonce, str) or not _NONCE_TOKEN_RE.fullmatch(nonce):
        raise WebReadinessError("CSP nonce must be a valid base64 token with >= 128 bits of entropy")
    padded = nonce + "=" * ((4 - len(nonce) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, binascii.Error) as exc:
        raise WebReadinessError("CSP nonce is not valid base64") from exc
    if len(decoded) < MIN_NONCE_BYTES:
        raise WebReadinessError("Decoded CSP nonce has fewer than 16 bytes (128 bits) of entropy")
    return nonce


def build_strict_csp_header(
    *,
    nonce: str,
    allow_local_voicebox: bool = True,
    is_dev: bool = False,
) -> str:
    """Build a hardened nonce-based CSP header eliminating ``'unsafe-inline'`` in production."""
    clean_nonce = _validate_csp_nonce_value(nonce)
    script_tokens = ["'self'", f"'nonce-{clean_nonce}'", "'strict-dynamic'"]
    if is_dev:
        script_tokens.append("'unsafe-eval'")

    connect_tokens = ["'self'"]
    if allow_local_voicebox:
        connect_tokens.extend(
            [
                "http://127.0.0.1:*",
                "http://localhost:*",
                "https://127.0.0.1:*",
                "https://localhost:*",
            ]
        )

    directives = [
        "default-src 'self'",
        f"script-src {' '.join(script_tokens)}",
        f"style-src 'self' 'nonce-{clean_nonce}'",
        "img-src 'self' data: blob:",
        "media-src 'self' blob:",
        f"connect-src {' '.join(connect_tokens)}",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "object-src 'none'",
    ]
    return "; ".join(directives)


def parse_csp_directives(csp: str) -> dict[str, list[str]]:
    """Parse a semicolon-delimited CSP header into ``{directive: [source_tokens]}``."""
    if not isinstance(csp, str) or not csp.strip():
        raise WebReadinessError("CSP header string must be non-empty")
    if any(ch in csp for ch in ("\r", "\n", "\x00")):
        raise WebReadinessError("CSP header must not contain CR/LF/NUL control characters")

    parsed: dict[str, list[str]] = {}
    for raw_part in csp.split(";"):
        part = raw_part.strip()
        if not part:
            continue
        tokens = part.split()
        name = tokens[0].lower()
        if not re.fullmatch(r"[a-z0-9-]+", name):
            raise WebReadinessError(f"Invalid CSP directive name: {name!r}")
        if name not in parsed:
            parsed[name] = tokens[1:]
    if not parsed:
        raise WebReadinessError("CSP header contained zero valid directives")
    return parsed


def _split_top_level_js_array(array_body: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    paren_depth = 0

    for ch in array_body:
        if quote is not None:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue

        if ch in ('"', "'"):
            quote = ch
            buf.append(ch)
        elif ch == "(":
            paren_depth += 1
            buf.append(ch)
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
            buf.append(ch)
        elif ch == "," and paren_depth == 0:
            candidate = "".join(buf).strip()
            if candidate:
                items.append(candidate)
            buf = []
        else:
            buf.append(ch)

    trailing = "".join(buf).strip()
    if trailing:
        items.append(trailing)
    return items


def _unquote_js_string(expr: str) -> str | None:
    stripped = expr.strip()
    if len(stripped) >= 2 and stripped[0] in ('"', "'") and stripped[-1] == stripped[0]:
        return stripped[1:-1]
    return None


def extract_next_config_production_csp(next_config_ts_path: Path | str) -> str:
    """Extract the assembled production ``Content-Security-Policy`` value from ``next.config.ts``."""
    raw_path = Path(next_config_ts_path)
    source = _read_regular_file_nofollow(raw_path, label="next.config.ts")

    # Strip full-line comments to simplify deterministic array extraction.
    cleaned_lines = [line for line in source.splitlines() if not line.lstrip().startswith("//")]
    cleaned = "\n".join(cleaned_lines)

    join_match = re.search(
        r'key\s*:\s*["\']Content-Security-Policy["\']\s*,\s*value\s*:\s*\[(?P<body>.*?)\]\s*\.join\(\s*(?P<q>["\'])(?P<sep>.*?)(?P=q)\s*\)',
        cleaned,
        flags=re.DOTALL,
    )
    if join_match:
        body = join_match.group("body")
        sep = join_match.group("sep")
        resolved_directives: list[str] = []
        str_pat = r'(?:"(?P<{name}_dq>[^"]*)"|\'(?P<{name}_sq>[^\']*)\')'
        dev_str = str_pat.format(name="dev")
        prod_str = str_pat.format(name="prod")
        for expr in _split_top_level_js_array(body):
            dev_eq_ternary = re.fullmatch(
                rf'process\.env\.NODE_ENV\s*===\s*["\']development["\']\s*\?\s*{dev_str}\s*:\s*{prod_str}',
                expr.strip(),
                flags=re.DOTALL,
            )
            if dev_eq_ternary:
                val = dev_eq_ternary.group("prod_dq")
                resolved_directives.append(val if val is not None else dev_eq_ternary.group("prod_sq"))
                continue

            prod_eq_ternary = re.fullmatch(
                rf'process\.env\.NODE_ENV\s*===\s*["\']production["\']\s*\?\s*{prod_str}\s*:\s*{dev_str}',
                expr.strip(),
                flags=re.DOTALL,
            )
            if prod_eq_ternary:
                val = prod_eq_ternary.group("prod_dq")
                resolved_directives.append(val if val is not None else prod_eq_ternary.group("prod_sq"))
                continue

            dev_neq_ternary = re.fullmatch(
                rf'process\.env\.NODE_ENV\s*!==\s*["\']development["\']\s*\?\s*{prod_str}\s*:\s*{dev_str}',
                expr.strip(),
                flags=re.DOTALL,
            )
            if dev_neq_ternary:
                val = dev_neq_ternary.group("prod_dq")
                resolved_directives.append(val if val is not None else dev_neq_ternary.group("prod_sq"))
                continue

            unquoted = _unquote_js_string(expr)
            if unquoted is not None:
                resolved_directives.append(unquoted)
                continue

            raise WebReadinessError(f"Unsupported CSP expression in next.config.ts: {expr!r}")

        if not resolved_directives:
            raise WebReadinessError("Content-Security-Policy array in next.config.ts is empty")
        return sep.join(resolved_directives)

    literal_csp = re.search(
        r'key\s*:\s*["\']Content-Security-Policy["\']\s*,\s*value\s*:\s*(?P<q>["\'])(?P<val>.+?)(?P=q)',
        cleaned,
        flags=re.DOTALL,
    )
    if literal_csp:
        return literal_csp.group("val")

    raise WebReadinessError("No Content-Security-Policy header definition found in next.config.ts")


def _extract_valid_nonces(tokens: Sequence[str]) -> list[str]:
    valid: list[str] = []
    for tok in tokens:
        if tok.startswith("'nonce-") and tok.endswith("'") and len(tok) > 8:
            candidate = tok[7:-1]
            try:
                _validate_csp_nonce_value(candidate)
                valid.append(candidate)
            except WebReadinessError:
                continue
    return valid


def audit_csp_header(
    csp: str,
    *,
    scope_id: str = "default",
    source_label: str = "inline",
) -> CspAuditReport:
    """Audit a CSP header for inline script execution, eval, wildcards, and missing framing/base locks."""
    validated_scope = _validate_scope_id(scope_id)
    directives = parse_csp_directives(csp)
    findings: list[CspFinding] = []

    default_src = directives.get("default-src")
    script_src = directives.get("script-src")
    effective_script = script_src if script_src is not None else default_src

    if default_src is None:
        findings.append(
            CspFinding(
                code="missing_default_src",
                severity="medium",
                directive="default-src",
                message="Missing default-src fallback directive.",
                remediation="Set default-src 'self' or default-src 'none'.",
            )
        )

    has_script_nonce = False
    has_strict_dynamic = False
    if effective_script is None:
        findings.append(
            CspFinding(
                code="missing_script_src",
                severity="critical",
                directive="script-src",
                message="Neither script-src nor default-src restricts script execution.",
                remediation="Define script-src 'self' 'nonce-<random>' 'strict-dynamic'.",
            )
        )
    else:
        lower_script = [t.lower() for t in effective_script]
        valid_nonces = _extract_valid_nonces(effective_script)
        has_script_nonce = len(valid_nonces) > 0
        has_strict_dynamic = "'strict-dynamic'" in lower_script

        if "'unsafe-inline'" in lower_script:
            findings.append(
                CspFinding(
                    code="unsafe_inline_script",
                    severity="high",
                    directive="script-src",
                    message="script-src permits 'unsafe-inline', allowing injected inline XSS payloads to execute.",
                    remediation=(
                        "Replace 'unsafe-inline' with a per-request cryptographic 'nonce-<token>' and 'strict-dynamic'."
                    ),
                )
            )
        if "'unsafe-eval'" in lower_script:
            findings.append(
                CspFinding(
                    code="unsafe_eval_script",
                    severity="critical",
                    directive="script-src",
                    message="script-src permits 'unsafe-eval' in production CSP.",
                    remediation="Remove 'unsafe-eval' outside local development.",
                )
            )
        if "*" in lower_script or "http:" in lower_script or "https:" in lower_script:
            findings.append(
                CspFinding(
                    code="wildcard_script_src",
                    severity="critical",
                    directive="script-src",
                    message="script-src allows wildcard or bare scheme script origins.",
                    remediation="Restrict script-src to 'self' and per-request cryptographic nonces.",
                )
            )
        if "data:" in lower_script:
            findings.append(
                CspFinding(
                    code="data_uri_script_src",
                    severity="critical",
                    directive="script-src",
                    message="script-src allows data: URIs, enabling arbitrary inline script injection.",
                    remediation="Remove data: from script-src.",
                )
            )

    style_src = directives.get("style-src")
    if style_src is not None and "'unsafe-inline'" in [t.lower() for t in style_src]:
        findings.append(
            CspFinding(
                code="unsafe_inline_style",
                severity="low",
                directive="style-src",
                message="style-src permits 'unsafe-inline' styles.",
                remediation="Prefer nonce-bound style-src 'self' 'nonce-<token>' where supported.",
            )
        )

    frame_ancestors = [t.lower() for t in directives.get("frame-ancestors", [])]
    has_frame_ancestors_none = frame_ancestors == ["'none'"]
    if not has_frame_ancestors_none:
        findings.append(
            CspFinding(
                code="missing_frame_ancestors_none",
                severity="high",
                directive="frame-ancestors",
                message="CSP does not lock frame-ancestors to 'none' against clickjacking.",
                remediation="Add frame-ancestors 'none'.",
            )
        )

    object_src = [t.lower() for t in directives.get("object-src", [])]
    has_object_src_none = object_src == ["'none'"]
    if not has_object_src_none:
        findings.append(
            CspFinding(
                code="missing_object_src_none",
                severity="high",
                directive="object-src",
                message="CSP does not lock object-src to 'none'.",
                remediation="Add object-src 'none'.",
            )
        )

    base_uri = [t.lower() for t in directives.get("base-uri", [])]
    has_base_uri_none = base_uri == ["'none'"]
    if base_uri not in (["'none'"], ["'self'"]):
        findings.append(
            CspFinding(
                code="missing_base_uri_none",
                severity="high",
                directive="base-uri",
                message="CSP is missing a restrictive base-uri ('none' or 'self') against base-tag hijacking.",
                remediation="Add base-uri 'none'.",
            )
        )

    severity_weights: dict[CspSeverity, float] = {
        "critical": 35.0,
        "high": 25.0,
        "medium": 10.0,
        "low": 5.0,
    }
    penalty = sum(severity_weights[f.severity] for f in findings)
    score = round(max(0.0, 100.0 - penalty), 2)
    high_or_critical = sum(1 for f in findings if f.severity in ("critical", "high"))

    return CspAuditReport(
        scope_id=validated_scope,
        source_label=source_label,
        raw_csp=csp,
        directives=directives,
        score=score,
        passed=high_or_critical == 0 and score >= 95.0,
        high_or_critical_count=high_or_critical,
        has_script_nonce=has_script_nonce,
        has_strict_dynamic=has_strict_dynamic,
        has_frame_ancestors_none=has_frame_ancestors_none,
        has_object_src_none=has_object_src_none,
        has_base_uri_none=has_base_uri_none,
        findings=findings,
    )


# ---------------------------------------------------------------------------
# 3. Core Web Vitals p75 Budget Gate
# ---------------------------------------------------------------------------


class WebVitalsSample(BaseModel):
    """Single Real-User / Synthetic Core Web Vitals telemetry sample."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    route: str
    form_factor: FormFactor
    viewport_width: int | None = None
    viewport_height: int | None = None
    lcp_ms: float
    inp_ms: float
    cls: float
    fcp_ms: float
    ttfb_ms: float

    @model_validator(mode="after")
    def _validate_sample(self) -> WebVitalsSample:
        if not self.route.startswith("/") or len(self.route) > 256:
            raise WebReadinessError("route must start with '/' and be <= 256 characters")
        for field_name in ("lcp_ms", "inp_ms", "cls", "fcp_ms", "ttfb_ms"):
            val = getattr(self, field_name)
            if not math.isfinite(val) or val < 0.0:
                raise WebReadinessError(f"{field_name} must be a finite non-negative number")
        if self.viewport_width is not None and self.viewport_width <= 0:
            raise WebReadinessError("viewport_width must be positive when provided")
        if self.viewport_height is not None and self.viewport_height <= 0:
            raise WebReadinessError("viewport_height must be positive when provided")
        return self


class WebVitalsBudget(BaseModel):
    """Google Core Web Vitals p75 thresholds for 'good' and 'poor' classifications."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lcp_good_ms: float = 2500.0
    lcp_poor_ms: float = 4000.0
    inp_good_ms: float = 200.0
    inp_poor_ms: float = 500.0
    cls_good: float = 0.10
    cls_poor: float = 0.25
    fcp_good_ms: float = 1800.0
    fcp_poor_ms: float = 3000.0
    ttfb_good_ms: float = 800.0
    ttfb_poor_ms: float = 1800.0

    @model_validator(mode="after")
    def _validate_thresholds(self) -> WebVitalsBudget:
        pairs = (
            ("lcp", self.lcp_good_ms, self.lcp_poor_ms),
            ("inp", self.inp_good_ms, self.inp_poor_ms),
            ("cls", self.cls_good, self.cls_poor),
            ("fcp", self.fcp_good_ms, self.fcp_poor_ms),
            ("ttfb", self.ttfb_good_ms, self.ttfb_poor_ms),
        )
        for name, good_val, poor_val in pairs:
            if not (math.isfinite(good_val) and math.isfinite(poor_val)) or good_val <= 0.0 or good_val >= poor_val:
                raise WebReadinessError(f"Invalid {name} budget thresholds: good={good_val}, poor={poor_val}")
        return self


class RouteFormFactorVitals(BaseModel):
    """Aggregated p75 Core Web Vitals verdict for a single ``(route, form_factor)`` slice."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    route: str
    form_factor: FormFactor
    canonical_viewport: str
    sample_count: int = Field(ge=1)
    p75_lcp_ms: float
    p75_inp_ms: float
    p75_cls: float
    p75_fcp_ms: float
    p75_ttfb_ms: float
    ratings: dict[str, VitalRating]
    overall_rating: VitalRating
    passed: bool
    failing_metrics: list[str]


class WebVitalsReport(BaseModel):
    """Core Web Vitals p75 gate report across routes and mobile/desktop form factors."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    report_id: str = Field(default_factory=lambda: f"cwv_{uuid.uuid4().hex[:16]}")
    scope_id: str = "default"
    evaluated_at: str = Field(default_factory=_utc_now_iso)
    total_samples: int = Field(ge=1)
    budget: WebVitalsBudget
    groups: list[RouteFormFactorVitals]
    passed: bool
    failing_groups: list[str]


def compute_p75(values: Sequence[float]) -> float:
    """Compute the exact Google CWV 75th-percentile order statistic (smallest x covering >= 75% of samples)."""
    if not values:
        raise WebReadinessError("Cannot compute p75 of an empty sample sequence")
    ordered = sorted(values)
    idx = max(0, math.ceil(0.75 * len(ordered)) - 1)
    return round(ordered[idx], 4)


def _classify_vital(value: float, *, good_max: float, poor_above: float) -> VitalRating:
    if value <= good_max:
        return "good"
    if value <= poor_above:
        return "needs_improvement"
    return "poor"


def evaluate_web_vitals(
    samples: Sequence[WebVitalsSample],
    *,
    budget: WebVitalsBudget | None = None,
    scope_id: str = "default",
) -> WebVitalsReport:
    """Group telemetry by ``(route, form_factor)``, compute ``p75``, and evaluate CWV budgets."""
    validated_scope = _validate_scope_id(scope_id)
    if not samples:
        raise WebReadinessError("At least one WebVitalsSample is required to evaluate Core Web Vitals")
    effective_budget = budget or WebVitalsBudget()

    grouped: dict[tuple[str, FormFactor], list[WebVitalsSample]] = {}
    for sample in samples:
        grouped.setdefault((sample.route, sample.form_factor), []).append(sample)

    group_reports: list[RouteFormFactorVitals] = []
    failing_groups: list[str] = []

    for route, form_factor in sorted(grouped.keys()):
        bucket = grouped[(route, form_factor)]
        p75_lcp = compute_p75([s.lcp_ms for s in bucket])
        p75_inp = compute_p75([s.inp_ms for s in bucket])
        p75_cls = compute_p75([s.cls for s in bucket])
        p75_fcp = compute_p75([s.fcp_ms for s in bucket])
        p75_ttfb = compute_p75([s.ttfb_ms for s in bucket])

        ratings: dict[str, VitalRating] = {
            "lcp_ms": _classify_vital(
                p75_lcp,
                good_max=effective_budget.lcp_good_ms,
                poor_above=effective_budget.lcp_poor_ms,
            ),
            "inp_ms": _classify_vital(
                p75_inp,
                good_max=effective_budget.inp_good_ms,
                poor_above=effective_budget.inp_poor_ms,
            ),
            "cls": _classify_vital(
                p75_cls,
                good_max=effective_budget.cls_good,
                poor_above=effective_budget.cls_poor,
            ),
            "fcp_ms": _classify_vital(
                p75_fcp,
                good_max=effective_budget.fcp_good_ms,
                poor_above=effective_budget.fcp_poor_ms,
            ),
            "ttfb_ms": _classify_vital(
                p75_ttfb,
                good_max=effective_budget.ttfb_good_ms,
                poor_above=effective_budget.ttfb_poor_ms,
            ),
        }

        failing_metrics = [metric for metric, rating in ratings.items() if rating != "good"]
        if any(r == "poor" for r in ratings.values()):
            overall: VitalRating = "poor"
        elif failing_metrics:
            overall = "needs_improvement"
        else:
            overall = "good"

        group_passed = len(failing_metrics) == 0
        if not group_passed:
            failing_groups.append(f"{route}:{form_factor}")

        group_reports.append(
            RouteFormFactorVitals(
                route=route,
                form_factor=form_factor,
                canonical_viewport=CANONICAL_VIEWPORTS[form_factor],
                sample_count=len(bucket),
                p75_lcp_ms=p75_lcp,
                p75_inp_ms=p75_inp,
                p75_cls=p75_cls,
                p75_fcp_ms=p75_fcp,
                p75_ttfb_ms=p75_ttfb,
                ratings=ratings,
                overall_rating=overall,
                passed=group_passed,
                failing_metrics=failing_metrics,
            )
        )

    return WebVitalsReport(
        scope_id=validated_scope,
        total_samples=len(samples),
        budget=effective_budget,
        groups=group_reports,
        passed=len(failing_groups) == 0,
        failing_groups=failing_groups,
    )


# ---------------------------------------------------------------------------
# 4. SQLite WAL WebReadinessStore
# ---------------------------------------------------------------------------


class WebReadinessStore:
    """SQLite WAL store persisting UX-audit, CSP, and Core Web Vitals reports with scope isolation."""

    def __init__(self, db_path: Path | str) -> None:
        raw = Path(db_path)
        if raw.is_symlink() or raw.parent.is_symlink():
            raise WebReadinessError(f"SQLite path must not be a symbolic link: {raw}", code="symlink_rejected")
        raw.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = raw
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if self._db_path.is_symlink() or self._db_path.parent.is_symlink():
            raise WebReadinessError(
                f"SQLite path must not be a symbolic link: {self._db_path}",
                code="symlink_rejected",
            )
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS web_readiness_reports (
                    report_id TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('ux', 'csp', 'vitals')),
                    scope_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (kind, report_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_web_readiness_scope_kind
                ON web_readiness_reports (scope_id, kind, created_at DESC)
                """
            )

    def wal_mode(self) -> str:
        with self._connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def _save(
        self,
        *,
        kind: Literal["ux", "csp", "vitals"],
        report_id: str,
        scope_id: str,
        created_at: str,
        passed: bool,
        payload_json: str,
    ) -> str:
        validated_scope = _validate_scope_id(scope_id)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO web_readiness_reports (report_id, kind, scope_id, created_at, passed, payload_json)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(kind, report_id) DO UPDATE SET
                    scope_id = excluded.scope_id,
                    created_at = excluded.created_at,
                    passed = excluded.passed,
                    payload_json = excluded.payload_json
                WHERE web_readiness_reports.scope_id = excluded.scope_id
                """,
                (report_id, kind, validated_scope, created_at, int(passed), payload_json),
            )
        return report_id

    def _get_json(self, *, kind: Literal["ux", "csp", "vitals"], report_id: str, scope_id: str) -> str:
        validated_scope = _validate_scope_id(scope_id)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT payload_json
                FROM web_readiness_reports
                WHERE kind = ? AND report_id = ? AND scope_id = ?
                """,
                (kind, report_id, validated_scope),
            ).fetchone()
        if row is None:
            raise WebReadinessNotFoundError(f"{kind} report {report_id!r} not found in scope {validated_scope!r}")
        return str(row["payload_json"])

    def _list_json(self, *, kind: Literal["ux", "csp", "vitals"], scope_id: str, limit: int) -> list[str]:
        validated_scope = _validate_scope_id(scope_id)
        if limit < 1 or limit > 500:
            raise WebReadinessError("limit must be between 1 and 500")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT payload_json
                FROM web_readiness_reports
                WHERE kind = ? AND scope_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (kind, validated_scope, limit),
            ).fetchall()
        return [str(r["payload_json"]) for r in rows]

    def _delete(self, *, kind: Literal["ux", "csp", "vitals"], report_id: str, scope_id: str) -> None:
        validated_scope = _validate_scope_id(scope_id)
        with self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM web_readiness_reports
                WHERE kind = ? AND report_id = ? AND scope_id = ?
                """,
                (kind, report_id, validated_scope),
            )
        if cur.rowcount == 0:
            raise WebReadinessNotFoundError(f"{kind} report {report_id!r} not found in scope {validated_scope!r}")

    def save_ux_report(self, report: UxAuditVerificationReport) -> str:
        return self._save(
            kind="ux",
            report_id=report.report_id,
            scope_id=report.scope_id,
            created_at=report.audited_at,
            passed=report.all_present,
            payload_json=report.model_dump_json(),
        )

    def get_ux_report(self, report_id: str, *, scope_id: str = "default") -> UxAuditVerificationReport:
        raw = self._get_json(kind="ux", report_id=report_id, scope_id=scope_id)
        return UxAuditVerificationReport.model_validate_json(raw)

    def list_ux_reports(self, *, scope_id: str = "default", limit: int = 50) -> list[UxAuditVerificationReport]:
        return [
            UxAuditVerificationReport.model_validate_json(raw)
            for raw in self._list_json(kind="ux", scope_id=scope_id, limit=limit)
        ]

    def delete_ux_report(self, report_id: str, *, scope_id: str = "default") -> None:
        self._delete(kind="ux", report_id=report_id, scope_id=scope_id)

    def save_csp_report(self, report: CspAuditReport) -> str:
        return self._save(
            kind="csp",
            report_id=report.report_id,
            scope_id=report.scope_id,
            created_at=report.audited_at,
            passed=report.passed,
            payload_json=report.model_dump_json(),
        )

    def get_csp_report(self, report_id: str, *, scope_id: str = "default") -> CspAuditReport:
        raw = self._get_json(kind="csp", report_id=report_id, scope_id=scope_id)
        return CspAuditReport.model_validate_json(raw)

    def list_csp_reports(self, *, scope_id: str = "default", limit: int = 50) -> list[CspAuditReport]:
        return [
            CspAuditReport.model_validate_json(raw)
            for raw in self._list_json(kind="csp", scope_id=scope_id, limit=limit)
        ]

    def delete_csp_report(self, report_id: str, *, scope_id: str = "default") -> None:
        self._delete(kind="csp", report_id=report_id, scope_id=scope_id)

    def save_vitals_report(self, report: WebVitalsReport) -> str:
        return self._save(
            kind="vitals",
            report_id=report.report_id,
            scope_id=report.scope_id,
            created_at=report.evaluated_at,
            passed=report.passed,
            payload_json=report.model_dump_json(),
        )

    def get_vitals_report(self, report_id: str, *, scope_id: str = "default") -> WebVitalsReport:
        raw = self._get_json(kind="vitals", report_id=report_id, scope_id=scope_id)
        return WebVitalsReport.model_validate_json(raw)

    def list_vitals_reports(self, *, scope_id: str = "default", limit: int = 50) -> list[WebVitalsReport]:
        return [
            WebVitalsReport.model_validate_json(raw)
            for raw in self._list_json(kind="vitals", scope_id=scope_id, limit=limit)
        ]

    def delete_vitals_report(self, report_id: str, *, scope_id: str = "default") -> None:
        self._delete(kind="vitals", report_id=report_id, scope_id=scope_id)


__all__ = [
    "CANONICAL_VIEWPORTS",
    "CspAuditReport",
    "CspFinding",
    "RouteFormFactorVitals",
    "UxAuditVerificationReport",
    "UxFindingVerdict",
    "WebReadinessError",
    "WebReadinessNotFoundError",
    "WebReadinessStore",
    "WebVitalsBudget",
    "WebVitalsReport",
    "WebVitalsSample",
    "audit_csp_header",
    "build_strict_csp_header",
    "compute_p75",
    "evaluate_web_vitals",
    "extract_next_config_production_csp",
    "generate_csp_nonce",
    "parse_csp_directives",
    "verify_ux_audit_fixes",
]
