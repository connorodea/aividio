"""Repeatable Playwright demo capture pipeline with synthetic data (task 12-006).

Captures scripted product workflows against deterministic synthetic fixtures, fails
visibly with high-contrast diagnostic PNGs on broken UI expectations, tracks target
controls into a 1080x1920 vertical frame, pairs steps with synced narration and
captions, and renders canonical Timelines with full Asset Provenance.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import uuid
import wave
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageStat
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from video_studio import captions, pilot, render, timeline
from video_studio import proc as proc_util

ALLOWED_SYNTHETIC_EMAIL_DOMAINS: tuple[str, ...] = ("synthetic.invalid", "example.test")
DEMO_PROVENANCE_SOURCE = "demo-capture"
DEMO_PROVENANCE_LICENSE = "synthetic-first-party"
DEMO_PROVENANCE_AUTHOR = "video-studio-demo-capture"

StepAction = Literal["goto", "click", "fill", "hover", "select", "wait"]
AssertionKind = Literal["selector_present", "text_contains", "value_equals", "control_visible"]

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_SECRET_LIKE_RE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{6,}|\bghp_[A-Za-z0-9]{6,}|\bgithub_pat_[A-Za-z0-9_]{6,}|"
    r"\bAKIA[0-9A-Z]{12,}|\bwhsec_[A-Za-z0-9_-]{6,}|\bvs_[A-Za-z0-9_-]{8,}|"
    r"\b(?i:bearer)\s+[A-Za-z0-9._~+/=-]{6,})"
)


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


def scrub_demo_secrets(text: str) -> str:
    """Redact secret-shaped tokens and non-synthetic email addresses from error text."""
    if not text:
        return ""
    cleaned = _SECRET_LIKE_RE.sub("[REDACTED]", str(text))

    def _mask_email(match: re.Match[str]) -> str:
        domain = match.group(1).lower()
        if domain in ALLOWED_SYNTHETIC_EMAIL_DOMAINS:
            return match.group(0)
        return "[REDACTED_EMAIL]"

    return _EMAIL_RE.sub(_mask_email, cleaned)


class DemoCaptureError(ValueError):
    """Base validation or execution error for the demo capture pipeline."""

    status_code: int = 422

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        if status_code is not None:
            self.status_code = status_code
        super().__init__(scrub_demo_secrets(message))


class DemoCaptureNotFoundError(DemoCaptureError):
    """Raised when a demo capture run or artifact is missing or belongs to another tenant."""

    status_code: int = 404


class DemoAssertionError(DemoCaptureError):
    """Raised when a scripted step expectation or viewport containment check fails visibly."""

    status_code: int = 422

    def __init__(
        self,
        message: str,
        *,
        step_index: int,
        step_id: str,
        assertion_kind: str,
        expected: Any,
        actual: Any,
        diagnostic_frame_path: Path | None = None,
        report_path: Path | None = None,
    ) -> None:
        super().__init__(message, status_code=422)
        self.step_index = step_index
        self.step_id = step_id
        self.assertion_kind = assertion_kind
        self.expected = expected
        self.actual = actual
        self.diagnostic_frame_path = diagnostic_frame_path
        self.report_path = report_path


def validate_tenant_id(tenant_id: str) -> str:
    """Enforce a safe non-empty tenant identifier with zero path traversal or control bytes."""
    if not isinstance(tenant_id, str) or not tenant_id:
        raise DemoCaptureError("tenant_id must be a non-empty string")
    if (
        tenant_id.strip() != tenant_id
        or any(ch.isspace() for ch in tenant_id)
        or ".." in tenant_id
        or "/" in tenant_id
        or "\\" in tenant_id
        or "\x00" in tenant_id
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in tenant_id)
        or len(tenant_id) > 128
    ):
        raise DemoCaptureError("invalid tenant_id")
    return tenant_id


def _validate_safe_slug(value: str, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID_RE.match(value) or ".." in value:
        raise DemoCaptureError(f"invalid {label}")
    return value


def validate_synthetic_value(value: Any, *, field_path: str = "input") -> None:
    """Reject non-synthetic email addresses and secret-like tokens anywhere in demo data."""
    if isinstance(value, str):
        if _SECRET_LIKE_RE.search(value):
            raise DemoCaptureError(f"{field_path} contains a forbidden credential or token prefix")
        for match in _EMAIL_RE.finditer(value):
            domain = match.group(1).lower()
            if domain not in ALLOWED_SYNTHETIC_EMAIL_DOMAINS:
                allowed = ", ".join(f"@{d}" for d in ALLOWED_SYNTHETIC_EMAIL_DOMAINS)
                raise DemoCaptureError(f"{field_path} contains a non-synthetic email domain; use {allowed}")
        return
    if isinstance(value, BaseModel):
        validate_synthetic_value(value.model_dump(), field_path=field_path)
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            validate_synthetic_value(k, field_path=f"{field_path}.key")
            validate_synthetic_value(v, field_path=f"{field_path}.{k}")
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for idx, item in enumerate(value):
            validate_synthetic_value(item, field_path=f"{field_path}[{idx}]")


def _atomic_write_text(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Synthetic Fixtures & Scripted Capture Models
# ---------------------------------------------------------------------------


class _DemoBaseModel(BaseModel):
    """Strict frozen Pydantic base that surfaces DemoCaptureError (422) without secret echo."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    def __init__(self, /, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            for err in exc.errors():
                cause = err.get("ctx", {}).get("error")
                if isinstance(cause, DemoCaptureError):
                    raise cause from None
            raise DemoCaptureError(scrub_demo_secrets(str(exc))) from None


class ControlBox(_DemoBaseModel):
    """Bounding box of an interactive UI control in viewport pixel coordinates."""

    x: int
    y: int
    width: int = Field(gt=0)
    height: int = Field(gt=0)

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    @property
    def center(self) -> tuple[float, float]:
        return (self.x + self.width / 2.0, self.y + self.height / 2.0)


class StepAssertion(_DemoBaseModel):
    """Explicit UI expectation evaluated at the end of a scripted step."""

    kind: AssertionKind
    selector: str | None = None
    expected: str | bool = True

    @model_validator(mode="after")
    def _check_synthetic(self) -> StepAssertion:
        if isinstance(self.expected, str):
            validate_synthetic_value(self.expected, field_path="assertion.expected")
        if self.selector is not None:
            validate_synthetic_value(self.selector, field_path="assertion.selector")
        return self


class DemoStep(_DemoBaseModel):
    """One deterministic browser interaction and narration beat in a demo capture plan."""

    step_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    action: StepAction
    target_selector: str = Field(min_length=1, max_length=160)
    target_box: ControlBox
    narration_text: str = Field(min_length=3, max_length=360)
    duration_ms: int = Field(default=1800, ge=600, le=30000)
    assertions: list[StepAssertion] = Field(default_factory=list)
    value: str = Field(default="", max_length=240)
    label: str = Field(default="", max_length=100)

    @model_validator(mode="after")
    def _check_synthetic_inputs(self) -> DemoStep:
        validate_synthetic_value(self.target_selector, field_path=f"step({self.step_id}).target_selector")
        validate_synthetic_value(self.narration_text, field_path=f"step({self.step_id}).narration_text")
        validate_synthetic_value(self.value, field_path=f"step({self.step_id}).value")
        validate_synthetic_value(self.label, field_path=f"step({self.step_id}).label")
        return self


class SyntheticDemoFixture(_DemoBaseModel):
    """Deterministic synthetic dataset used to drive repeatable product demo captures."""

    seed: int
    workspace_id: str
    workspace_name: str
    operator_email: str
    reviewer_email: str
    channel_slug: str
    sample_jobs: list[dict[str, Any]]
    metrics: dict[str, Any]
    ui_elements: dict[str, dict[str, Any]]

    @model_validator(mode="after")
    def _guard_synthetic_only(self) -> SyntheticDemoFixture:
        validate_synthetic_value(
            {
                "workspace_id": self.workspace_id,
                "workspace_name": self.workspace_name,
                "operator_email": self.operator_email,
                "reviewer_email": self.reviewer_email,
                "channel_slug": self.channel_slug,
                "sample_jobs": self.sample_jobs,
                "metrics": self.metrics,
                "ui_elements": self.ui_elements,
            },
            field_path="SyntheticDemoFixture",
        )
        return self


def build_synthetic_fixture(seed: int = 42) -> SyntheticDemoFixture:
    """Create a 100% deterministic synthetic workspace, job list, metrics, and UI state."""
    digest = hashlib.sha256(f"video-studio-demo-fixture:{seed}".encode()).digest()
    tag = digest[:4].hex()
    views_base = 12_400 + (int.from_bytes(digest[4:6], "big") % 8_000)
    ctr_pct = round(5.2 + (digest[6] % 35) / 10.0, 1)
    completion_pct = 74 + (digest[7] % 18)

    studios = ("Northwind Media Lab", "Solstice Science Studio", " Harborlight Shorts", " Meridian Synthetic")
    studio_name = f"{studios[digest[8] % len(studios)].strip()} #{seed}"

    sample_jobs = [
        {
            "id": f"job-synth-{tag}-01",
            "topic": "How deep ocean currents regulate climate",
            "template": "cinematic",
            "status": "succeeded",
            "duration_ms": 18400,
        },
        {
            "id": f"job-synth-{tag}-02",
            "topic": "Why volcanic lightning forms inside ash plumes",
            "template": "bold",
            "status": "succeeded",
            "duration_ms": 15900,
        },
        {
            "id": f"job-synth-{tag}-03",
            "topic": "Three geometric proofs behind suspension bridges",
            "template": "minimal",
            "status": "queued",
            "duration_ms": 14200,
        },
    ]

    ui_elements: dict[str, dict[str, Any]] = {
        "#nav-create-job": {
            "text": "New Short Job",
            "value": "",
            "visible": True,
            "box": {"x": 44, "y": 188, "width": 236, "height": 56},
        },
        "#nav-analytics": {
            "text": "Channel Analytics",
            "value": "",
            "visible": True,
            "box": {"x": 44, "y": 264, "width": 236, "height": 56},
        },
        "#input-topic": {
            "text": "Episode Topic",
            "value": sample_jobs[0]["topic"],
            "visible": True,
            "box": {"x": 680, "y": 310, "width": 440, "height": 64},
        },
        "#select-template": {
            "text": "Template: Cinematic",
            "value": "cinematic",
            "visible": True,
            "box": {"x": 680, "y": 412, "width": 360, "height": 58},
        },
        "#btn-render-preview": {
            "text": "Render Vertical Short",
            "value": "ready",
            "visible": True,
            "box": {"x": 1548, "y": 96, "width": 292, "height": 58},
        },
        "#status-banner": {
            "text": "Synthetic Workspace Ready",
            "value": "ok",
            "visible": True,
            "box": {"x": 340, "y": 96, "width": 420, "height": 52},
        },
        "#hidden-debug-drawer": {
            "text": "Internal Diagnostics",
            "value": "closed",
            "visible": False,
            "box": {"x": 1400, "y": 820, "width": 320, "height": 120},
        },
    }

    return SyntheticDemoFixture(
        seed=seed,
        workspace_id=f"ws-synth-{tag}",
        workspace_name=studio_name,
        operator_email=f"operator.{tag}@synthetic.invalid",
        reviewer_email=f"reviewer.{tag}@example.test",
        channel_slug=f"synth-science-{tag}",
        sample_jobs=sample_jobs,
        metrics={
            "views_7d": views_base,
            "ctr_pct": ctr_pct,
            "avg_completion_pct": completion_pct,
            "published_shorts": 14,
        },
        ui_elements=ui_elements,
    )


class DemoCapturePlan(_DemoBaseModel):
    """Complete multi-step demo capture plan with viewport geometry and assertions."""

    plan_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    title: str = Field(min_length=1, max_length=140)
    app_url: str = Field(default="https://studio.synthetic.invalid")
    src_width: int = Field(default=1920, ge=640, le=3840)
    src_height: int = Field(default=1080, ge=480, le=2160)
    fps: int = Field(default=30, ge=15, le=60)
    steps: list[DemoStep] = Field(min_length=1, max_length=24)

    @model_validator(mode="after")
    def _validate_plan(self) -> DemoCapturePlan:
        if self.src_width % 2 or self.src_height % 2:
            raise DemoCaptureError("src_width and src_height must be even integers")
        validate_synthetic_value(self.title, field_path="plan.title")
        validate_synthetic_value(self.app_url, field_path="plan.app_url")
        return self


def default_studio_demo_plan(
    fixture: SyntheticDemoFixture,
    *,
    step_duration_ms: int = 2000,
) -> DemoCapturePlan:
    """Build a canonical 3-step studio walkthrough spanning left, center, and right controls."""
    return DemoCapturePlan(
        plan_id=f"studio-walkthrough-{fixture.seed}",
        title=f"{fixture.workspace_name} Walkthrough",
        app_url="https://studio.synthetic.invalid/dashboard",
        steps=[
            DemoStep(
                step_id="open-composer",
                action="click",
                target_selector="#nav-create-job",
                target_box=ControlBox(x=44, y=188, width=236, height=56),
                label="Open Short Composer",
                narration_text="Open the new short job composer from the studio sidebar.",
                duration_ms=step_duration_ms,
                assertions=[
                    StepAssertion(kind="selector_present", selector="#nav-create-job", expected=True),
                    StepAssertion(kind="control_visible", selector="#nav-create-job", expected=True),
                    StepAssertion(kind="text_contains", selector="#nav-create-job", expected="New Short Job"),
                ],
            ),
            DemoStep(
                step_id="enter-topic",
                action="fill",
                target_selector="#input-topic",
                target_box=ControlBox(x=680, y=310, width=440, height=64),
                value="How deep ocean currents regulate global climate",
                label="Enter Synthetic Episode Topic",
                narration_text="Type a synthetic science topic and pick the cinematic preset.",
                duration_ms=step_duration_ms,
                assertions=[
                    StepAssertion(
                        kind="value_equals",
                        selector="#input-topic",
                        expected="How deep ocean currents regulate global climate",
                    ),
                    StepAssertion(kind="control_visible", selector="#input-topic", expected=True),
                ],
            ),
            DemoStep(
                step_id="launch-render",
                action="click",
                target_selector="#btn-render-preview",
                target_box=ControlBox(x=1548, y=96, width=292, height=58),
                label="Queue Vertical Render",
                narration_text="Click render vertical short to launch the automated pipeline.",
                duration_ms=step_duration_ms,
                assertions=[
                    StepAssertion(kind="selector_present", selector="#btn-render-preview", expected=True),
                    StepAssertion(kind="text_contains", selector="#btn-render-preview", expected="Render Vertical"),
                ],
            ),
        ],
    )


# ---------------------------------------------------------------------------
# Tenant-Scoped SQLite WAL DemoCaptureStore
# ---------------------------------------------------------------------------


_STORE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS demo_runs (
    run_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    title TEXT NOT NULL,
    seed INTEGER NOT NULL,
    status TEXT NOT NULL,
    run_dir TEXT NOT NULL,
    vertical_mp4 TEXT,
    landscape_mp4 TEXT,
    timeline_json TEXT,
    verify_json TEXT,
    error_json TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS ix_demo_runs_tenant
    ON demo_runs (tenant_id, created_at);
"""


class DemoCaptureStore:
    """Tenant-isolated SQLite WAL registry and artifact store for demo capture runs."""

    def __init__(self, root_dir: Path | str, *, db_path: Path | str | None = None) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = Path(db_path).resolve() if db_path is not None else (self.root_dir / "demo_capture.sqlite3")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as conn:
            conn.executescript(_STORE_SCHEMA_SQL)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("PRAGMA foreign_keys=ON")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def allocate_run_dir(
        self,
        tenant_id: str,
        *,
        run_id: str | None = None,
        title: str = "Demo Capture",
        seed: int = 42,
    ) -> tuple[str, Path]:
        tid = validate_tenant_id(tenant_id)
        rid = _validate_safe_slug(run_id, "run_id") if run_id is not None else f"demo_{uuid.uuid4().hex[:16]}"
        validate_synthetic_value(title, field_path="title")

        tenant_root = (self.root_dir / "tenants" / tid).resolve()
        run_dir = (tenant_root / rid).resolve()
        if not run_dir.is_relative_to(tenant_root):
            raise DemoCaptureError("invalid run directory path")
        run_dir.mkdir(parents=True, exist_ok=True)

        now = _utcnow_iso()
        with self._connect() as conn:
            existing = conn.execute("SELECT tenant_id FROM demo_runs WHERE run_id = ?", (rid,)).fetchone()
            if existing is not None and str(existing["tenant_id"]) != tid:
                raise DemoCaptureNotFoundError("demo capture run not found")
            conn.execute(
                """
                INSERT INTO demo_runs (run_id, tenant_id, title, seed, status, run_dir, created_at)
                VALUES (?, ?, ?, ?, 'running', ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    title = excluded.title,
                    seed = excluded.seed,
                    status = 'running'
                """,
                (rid, tid, title, int(seed), str(run_dir), now),
            )
        return rid, run_dir

    def record_run_result(
        self,
        tenant_id: str,
        run_id: str,
        *,
        status: str,
        vertical_mp4: Path | None = None,
        landscape_mp4: Path | None = None,
        timeline_json: Path | None = None,
        verify_json: Path | None = None,
        error_report: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        tid = validate_tenant_id(tenant_id)
        rid = _validate_safe_slug(run_id, "run_id")
        now = _utcnow_iso()
        err_blob = json.dumps(dict(error_report)) if error_report is not None else None
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE demo_runs
                SET status = ?,
                    vertical_mp4 = COALESCE(?, vertical_mp4),
                    landscape_mp4 = COALESCE(?, landscape_mp4),
                    timeline_json = COALESCE(?, timeline_json),
                    verify_json = COALESCE(?, verify_json),
                    error_json = COALESCE(?, error_json),
                    finished_at = ?
                WHERE run_id = ? AND tenant_id = ?
                """,
                (
                    status,
                    str(vertical_mp4) if vertical_mp4 else None,
                    str(landscape_mp4) if landscape_mp4 else None,
                    str(timeline_json) if timeline_json else None,
                    str(verify_json) if verify_json else None,
                    err_blob,
                    now,
                    rid,
                    tid,
                ),
            )
            if cur.rowcount == 0:
                raise DemoCaptureNotFoundError("demo capture run not found")
        return self.get_run(tid, rid)

    def get_run(self, tenant_id: str, run_id: str) -> dict[str, Any]:
        tid = validate_tenant_id(tenant_id)
        try:
            rid = _validate_safe_slug(run_id, "run_id")
        except DemoCaptureError:
            raise DemoCaptureNotFoundError("demo capture run not found") from None

        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT run_id, tenant_id, title, seed, status, run_dir,
                       vertical_mp4, landscape_mp4, timeline_json, verify_json,
                       error_json, created_at, finished_at
                FROM demo_runs
                WHERE run_id = ? AND tenant_id = ?
                """,
                (rid, tid),
            ).fetchone()
        if row is None:
            raise DemoCaptureNotFoundError("demo capture run not found")
        return self._row_to_dict(row)

    def list_runs(self, tenant_id: str) -> list[dict[str, Any]]:
        tid = validate_tenant_id(tenant_id)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT run_id, tenant_id, title, seed, status, run_dir,
                       vertical_mp4, landscape_mp4, timeline_json, verify_json,
                       error_json, created_at, finished_at
                FROM demo_runs
                WHERE tenant_id = ?
                ORDER BY created_at ASC, run_id ASC
                """,
                (tid,),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def get_artifact_path(self, tenant_id: str, run_id: str, artifact_name: str) -> Path:
        run_meta = self.get_run(tenant_id, run_id)
        if (
            not isinstance(artifact_name, str)
            or not artifact_name
            or "/" in artifact_name
            or "\\" in artifact_name
            or ".." in artifact_name
            or "\x00" in artifact_name
        ):
            raise DemoCaptureNotFoundError("demo artifact not found")

        run_dir = Path(run_meta["run_dir"]).resolve()
        candidate = run_dir / artifact_name
        if candidate.is_symlink():
            raise DemoCaptureNotFoundError("demo artifact not found")
        resolved = candidate.resolve()
        if not resolved.is_relative_to(run_dir) or not resolved.is_file():
            raise DemoCaptureNotFoundError("demo artifact not found")
        return resolved

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "run_id": str(row["run_id"]),
            "tenant_id": str(row["tenant_id"]),
            "title": str(row["title"]),
            "seed": int(row["seed"]),
            "status": str(row["status"]),
            "run_dir": str(row["run_dir"]),
            "vertical_mp4": row["vertical_mp4"],
            "landscape_mp4": row["landscape_mp4"],
            "timeline_json": row["timeline_json"],
            "verify_json": row["verify_json"],
            "error": json.loads(row["error_json"]) if row["error_json"] else None,
            "created_at": str(row["created_at"]),
            "finished_at": row["finished_at"],
        }


# ---------------------------------------------------------------------------
# Control-Tracked Vertical 1080x1920 Crop Planner
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CropWindow:
    """Computed per-step vertical crop window in scaled source coordinates."""

    step_index: int
    scale: float
    scaled_w: int
    scaled_h: int
    crop_x: int
    crop_y: int
    crop_w: int
    crop_h: int
    projected_box: ControlBox
    control_in_frame_ratio: float
    safe_in_frame_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "scale": round(self.scale, 6),
            "scaled_w": self.scaled_w,
            "scaled_h": self.scaled_h,
            "crop_x": self.crop_x,
            "crop_y": self.crop_y,
            "crop_w": self.crop_w,
            "crop_h": self.crop_h,
            "projected_box": self.projected_box.model_dump(),
            "control_in_frame_ratio": round(self.control_in_frame_ratio, 6),
            "safe_in_frame_ratio": round(self.safe_in_frame_ratio, 6),
        }


def _even(val: float) -> int:
    rounded = int(round(val))
    return rounded if rounded % 2 == 0 else rounded + 1


def _box_overlap_ratio(box: ControlBox, x0: int, y0: int, x1: int, y1: int) -> float:
    area = float(box.width * box.height)
    if area <= 0:
        return 0.0
    ix0 = max(box.x, x0)
    iy0 = max(box.y, y0)
    ix1 = min(box.right, x1)
    iy1 = min(box.bottom, y1)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    return ((ix1 - ix0) * (iy1 - iy0)) / area


def compute_vertical_control_crop(
    step_boxes: Sequence[ControlBox],
    *,
    src_w: int = 1920,
    src_h: int = 1080,
    dst_w: int = 1080,
    dst_h: int = 1920,
    safe_margin_px: int = 48,
) -> list[CropWindow]:
    """Compute smoothed vertical crop windows keeping 100% of each target_box in frame."""
    if not step_boxes:
        raise DemoCaptureError("step_boxes must contain at least one ControlBox")
    if dst_w % 2 or dst_h % 2:
        raise DemoCaptureError("dst_w and dst_h must be even integers")
    safe_w = dst_w - 2 * safe_margin_px
    safe_h = dst_h - 2 * safe_margin_px
    if safe_w <= 0 or safe_h <= 0:
        raise DemoCaptureError("safe_margin_px leaves no positive safe viewport")

    raw_scale = max(dst_w / float(src_w), dst_h / float(src_h))
    scaled_w = max(dst_w, _even(src_w * raw_scale))
    scaled_h = max(dst_h, _even(src_h * raw_scale))
    sx = scaled_w / float(src_w)
    sy = scaled_h / float(src_h)
    scale = min(sx, sy)

    x_bounds: list[tuple[int, int, float]] = []
    y_bounds: list[tuple[int, int, float]] = []
    scaled_boxes: list[tuple[int, int, int, int]] = []

    for idx, box in enumerate(step_boxes):
        if box.x < 0 or box.y < 0 or box.right > src_w or box.bottom > src_h:
            raise DemoAssertionError(
                f"step {idx}: target_box {box.model_dump()} lies outside source viewport {src_w}x{src_h}",
                step_index=idx,
                step_id=f"step-{idx}",
                assertion_kind="control_in_viewport",
                expected=f"inside 0..{src_w} x 0..{src_h}",
                actual=box.model_dump(),
            )

        bx0 = int(math.floor(box.x * sx))
        by0 = int(math.floor(box.y * sy))
        bx1 = int(math.ceil(box.right * sx))
        by1 = int(math.ceil(box.bottom * sy))
        bw = bx1 - bx0
        bh = by1 - by0
        if bw > safe_w or bh > safe_h:
            raise DemoAssertionError(
                f"step {idx}: scaled control {bw}x{bh} exceeds vertical safe frame {safe_w}x{safe_h}",
                step_index=idx,
                step_id=f"step-{idx}",
                assertion_kind="control_fits_vertical_safe_frame",
                expected={"max_width": safe_w, "max_height": safe_h},
                actual={"scaled_width": bw, "scaled_height": bh},
            )

        max_crop_x = scaled_w - dst_w
        max_crop_y = scaled_h - dst_h

        strict_x_lo = max(0, bx1 - dst_w)
        strict_x_hi = min(max_crop_x, bx0)
        pref_x_lo = max(0, bx1 - (dst_w - safe_margin_px))
        pref_x_hi = min(max_crop_x, bx0 - safe_margin_px)
        x_lo, x_hi = (pref_x_lo, pref_x_hi) if pref_x_lo <= pref_x_hi else (strict_x_lo, strict_x_hi)

        strict_y_lo = max(0, by1 - dst_h)
        strict_y_hi = min(max_crop_y, by0)
        pref_y_lo = max(0, by1 - (dst_h - safe_margin_px))
        pref_y_hi = min(max_crop_y, by0 - safe_margin_px)
        y_lo, y_hi = (pref_y_lo, pref_y_hi) if pref_y_lo <= pref_y_hi else (strict_y_lo, strict_y_hi)

        ideal_x = min(max((bx0 + bx1) / 2.0 - dst_w / 2.0, float(x_lo)), float(x_hi))
        ideal_y = min(max((by0 + by1) / 2.0 - dst_h / 2.0, float(y_lo)), float(y_hi))

        x_bounds.append((x_lo, x_hi, ideal_x))
        y_bounds.append((y_lo, y_hi, ideal_y))
        scaled_boxes.append((bx0, by0, bx1, by1))

    raw_xs = [b[2] for b in x_bounds]
    raw_ys = [b[2] for b in y_bounds]
    n = len(step_boxes)

    windows: list[CropWindow] = []
    for i in range(n):
        prev_x = raw_xs[max(0, i - 1)]
        next_x = raw_xs[min(n - 1, i + 1)]
        smooth_x = 0.25 * prev_x + 0.5 * raw_xs[i] + 0.25 * next_x

        prev_y = raw_ys[max(0, i - 1)]
        next_y = raw_ys[min(n - 1, i + 1)]
        smooth_y = 0.25 * prev_y + 0.5 * raw_ys[i] + 0.25 * next_y

        x_lo, x_hi, _ = x_bounds[i]
        y_lo, y_hi, _ = y_bounds[i]

        cx = int(round(min(max(smooth_x, float(x_lo)), float(x_hi))))
        cy = int(round(min(max(smooth_y, float(y_lo)), float(y_hi))))
        # Prefer even crop offsets for yuv420p chroma alignment when within feasible interval
        if cx % 2 == 1:
            if cx + 1 <= x_hi:
                cx += 1
            elif cx - 1 >= x_lo:
                cx -= 1
        if cy % 2 == 1:
            if cy + 1 <= y_hi:
                cy += 1
            elif cy - 1 >= y_lo:
                cy -= 1

        bx0, by0, bx1, by1 = scaled_boxes[i]
        proj = ControlBox(
            x=bx0 - cx,
            y=by0 - cy,
            width=max(1, bx1 - bx0),
            height=max(1, by1 - by0),
        )
        in_frame = _box_overlap_ratio(proj, 0, 0, dst_w, dst_h)
        in_safe = _box_overlap_ratio(
            proj, safe_margin_px, safe_margin_px, dst_w - safe_margin_px, dst_h - safe_margin_px
        )

        windows.append(
            CropWindow(
                step_index=i,
                scale=scale,
                scaled_w=scaled_w,
                scaled_h=scaled_h,
                crop_x=cx,
                crop_y=cy,
                crop_w=dst_w,
                crop_h=dst_h,
                projected_box=proj,
                control_in_frame_ratio=in_frame,
                safe_in_frame_ratio=in_safe,
            )
        )

    return windows


# ---------------------------------------------------------------------------
# Playwright .mjs Runner Script Generator & Subprocess Driver
# ---------------------------------------------------------------------------


def generate_playwright_mjs_script(
    plan: DemoCapturePlan,
    fixture: SyntheticDemoFixture | None = None,
) -> str:
    """Emit a deterministic, syntax-valid Playwright .mjs script with synthetic route mocks."""
    resolved_fixture = fixture if fixture is not None else build_synthetic_fixture()
    fixture_json = json.dumps(resolved_fixture.model_dump(mode="json"), indent=2, sort_keys=True)
    plan_json = json.dumps(plan.model_dump(mode="json"), indent=2, sort_keys=True)

    return f"""// Auto-generated deterministic Playwright demo capture runner (synthetic data only).
import {{ chromium }} from 'playwright';
import fs from 'node:fs/promises';
import path from 'node:path';

const SYNTHETIC_FIXTURE = {fixture_json};
const CAPTURE_PLAN = {plan_json};

async function writeFailureArtifacts(page, outDir, failure) {{
  const diagPath = path.join(outDir, 'diagnostic_frame.png');
  const reportPath = path.join(outDir, 'failure_report.json');
  try {{
    await page.evaluate((info) => {{
      const banner = document.createElement('div');
      banner.id = '__demo_failure_banner__';
      banner.style.cssText = [
        'position:fixed', 'top:0', 'left:0', 'right:0', 'z-index:2147483647',
        'background:#B91C1C', 'color:#FFFFFF', 'padding:20px 28px',
        'font:700 22px/1.35 system-ui,sans-serif', 'border-bottom:6px solid #FCA5A5'
      ].join(';');
      banner.textContent = `DEMO ASSERTION FAILED [${{info.step_id}}]: ${{info.assertion_kind}}`;
      document.body.appendChild(banner);
    }}, failure);
    await page.screenshot({{ path: diagPath, fullPage: false }});
  }} catch (_screenshotErr) {{
    // Fallback handled by Python supervisor if browser context already closed.
  }}
  await fs.writeFile(
    reportPath,
    JSON.stringify({{ ...failure, diagnostic_frame_path: diagPath }}, null, 2),
    'utf-8',
  );
}}

async function runCapture(outDir) {{
  await fs.mkdir(outDir, {{ recursive: true }});
  const browser = await chromium.launch({{ headless: true }});
  const context = await browser.newContext({{
    viewport: {{ width: CAPTURE_PLAN.src_width, height: CAPTURE_PLAN.src_height }},
    recordVideo: {{
      dir: outDir,
      size: {{ width: CAPTURE_PLAN.src_width, height: CAPTURE_PLAN.src_height }},
    }},
  }});
  const page = await context.newPage();

  await page.route('**/v1/**', async (route) => {{
    await route.fulfill({{
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({{
        synthetic: true,
        workspace_id: SYNTHETIC_FIXTURE.workspace_id,
        operator_email: SYNTHETIC_FIXTURE.operator_email,
        jobs: SYNTHETIC_FIXTURE.sample_jobs,
        metrics: SYNTHETIC_FIXTURE.metrics,
      }}),
    }});
  }});

  if (CAPTURE_PLAN.steps.length > 0 && CAPTURE_PLAN.steps[0].action !== 'goto') {{
    await page.goto(CAPTURE_PLAN.app_url, {{ waitUntil: 'domcontentloaded' }});
  }}

  const recordedSteps = [];
  for (let i = 0; i < CAPTURE_PLAN.steps.length; i += 1) {{
    const step = CAPTURE_PLAN.steps[i];
    try {{
      if (step.action === 'goto') {{
        await page.goto(step.value || CAPTURE_PLAN.app_url, {{ waitUntil: 'domcontentloaded' }});
      }} else {{
        const loc = page.locator(step.target_selector).first();
        if (step.action === 'click') await loc.click({{ timeout: 5000 }});
        else if (step.action === 'fill') await loc.fill(step.value, {{ timeout: 5000 }});
        else if (step.action === 'hover') await loc.hover({{ timeout: 5000 }});
        else if (step.action === 'select') await loc.selectOption(step.value, {{ timeout: 5000 }});
      }}

      for (const assertion of step.assertions) {{
        const sel = assertion.selector || step.target_selector;
        const target = page.locator(sel).first();
        const count = await page.locator(sel).count();
        if (assertion.kind === 'selector_present' && Boolean(count > 0) !== Boolean(assertion.expected)) {{
          throw {{ kind: assertion.kind, expected: assertion.expected, actual: count > 0 }};
        }}
        if (assertion.kind === 'control_visible') {{
          const vis = count > 0 ? await target.isVisible() : false;
          if (Boolean(vis) !== Boolean(assertion.expected)) {{
            throw {{ kind: assertion.kind, expected: assertion.expected, actual: vis }};
          }}
        }}
        if (assertion.kind === 'text_contains') {{
          const txt = count > 0 ? (await target.innerText()) : '';
          if (!txt.includes(String(assertion.expected))) {{
            throw {{ kind: assertion.kind, expected: assertion.expected, actual: txt }};
          }}
        }}
        if (assertion.kind === 'value_equals') {{
          const val = count > 0 ? (await target.inputValue()) : '';
          if (val !== String(assertion.expected)) {{
            throw {{ kind: assertion.kind, expected: assertion.expected, actual: val }};
          }}
        }}
      }}

      const rawBox = await page.locator(step.target_selector).first().boundingBox();
      const bbox = rawBox
        ? {{
            x: Math.round(rawBox.x),
            y: Math.round(rawBox.y),
            width: Math.max(1, Math.round(rawBox.width)),
            height: Math.max(1, Math.round(rawBox.height)),
          }}
        : step.target_box;
      await page.waitForTimeout(step.duration_ms);
      recordedSteps.push({{ step_index: i, step_id: step.step_id, bounding_box: bbox }});
    }} catch (err) {{
      const failure = {{
        step_index: i,
        step_id: step.step_id,
        assertion_kind: err.kind || 'playwright_step_failure',
        expected: err.expected ?? 'step succeeded',
        actual: err.actual ?? String(err.message || err),
      }};
      await writeFailureArtifacts(page, outDir, failure);
      await context.close();
      await browser.close();
      process.exit(2);
    }}
  }}

  const videoRef = page.video();
  await context.close();
  const videoPath = videoRef ? await videoRef.path() : null;
  await browser.close();
  const payload = recordedSteps.map((s) => ({{ ...s, clip_path: videoPath }}));
  await fs.writeFile(path.join(outDir, 'step_captures.json'), JSON.stringify(payload, null, 2), 'utf-8');
}}

const targetOutDir = process.argv[2] || '.';
runCapture(targetOutDir).catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""


@dataclass(frozen=True)
class CapturedStepClip:
    """Captured landscape step clip and verified control box."""

    step_index: int
    step_id: str
    clip_path: Path
    duration_ms: int
    target_box: ControlBox


class SubprocessPlaywrightDriver:
    """Executes the generated Playwright .mjs capture runner as a subprocess."""

    def __init__(
        self,
        *,
        node_executable: str | None = None,
        timeout_s: int = 120,
        run_fn: Callable[[list[str], Path], subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.node_executable = node_executable or shutil.which("node") or "node"
        self.timeout_s = timeout_s
        self._run_fn = run_fn

    def capture(
        self,
        plan: DemoCapturePlan,
        fixture: SyntheticDemoFixture,
        run_dir: Path,
    ) -> list[CapturedStepClip]:
        run_dir.mkdir(parents=True, exist_ok=True)
        script_path = _atomic_write_text(run_dir / "capture_runner.mjs", generate_playwright_mjs_script(plan, fixture))
        cmd = [self.node_executable, str(script_path), str(run_dir)]

        if self._run_fn is not None:
            proc = self._run_fn(cmd, run_dir)
        else:
            try:
                proc = proc_util.run_bounded(
                    cmd,
                    timeout=self.timeout_s,
                    text=True,
                    on_overflow="truncate",
                )
            except (OSError, subprocess.TimeoutExpired, proc_util.OutputLimitExceeded) as exc:
                raise DemoCaptureError(f"Playwright runner failed to execute: {exc}") from exc

        report_path = run_dir / "failure_report.json"
        if proc.returncode != 0:
            if report_path.is_file():
                data = json.loads(report_path.read_text(encoding="utf-8"))
                step_idx = min(max(0, int(data.get("step_index", 0))), len(plan.steps) - 1)
                diag_raw = data.get("diagnostic_frame_path")
                diag_path = Path(diag_raw) if diag_raw else None
                if diag_path is None or not diag_path.is_file():
                    diag_path, report_path = render_failure_diagnostic(
                        plan=plan,
                        fixture=fixture,
                        ui_state=fixture.ui_elements,
                        step=plan.steps[step_idx],
                        step_index=step_idx,
                        assertion_kind=str(data.get("assertion_kind", "assertion_failed")),
                        expected=data.get("expected"),
                        actual=data.get("actual"),
                        run_dir=run_dir,
                    )
                raise DemoAssertionError(
                    f"Playwright step {data.get('step_id')} failed assertion {data.get('assertion_kind')}",
                    step_index=step_idx,
                    step_id=str(data.get("step_id", plan.steps[step_idx].step_id)),
                    assertion_kind=str(data.get("assertion_kind", "assertion_failed")),
                    expected=data.get("expected"),
                    actual=data.get("actual"),
                    diagnostic_frame_path=diag_path,
                    report_path=report_path,
                )
            stderr_tail = scrub_demo_secrets((proc.stderr or "")[-400:])
            raise DemoCaptureError(
                f"Playwright capture exited with code {proc.returncode}: {stderr_tail}",
                status_code=502,
            )

        captures_json = run_dir / "step_captures.json"
        if not captures_json.is_file():
            raise DemoCaptureError("Playwright capture produced no step_captures.json manifest", status_code=502)
        records = json.loads(captures_json.read_text(encoding="utf-8"))
        out: list[CapturedStepClip] = []
        for idx, step in enumerate(plan.steps):
            rec = records[idx] if idx < len(records) else {}
            raw_bbox = rec.get("bounding_box") or step.target_box.model_dump()
            bbox = {
                "x": round(float(raw_bbox["x"])),
                "y": round(float(raw_bbox["y"])),
                "width": max(1, round(float(raw_bbox["width"]))),
                "height": max(1, round(float(raw_bbox["height"]))),
            }
            clip = Path(rec.get("clip_path") or (run_dir / f"pw_step_{idx:02d}.mp4"))
            out.append(
                CapturedStepClip(
                    step_index=idx,
                    step_id=step.step_id,
                    clip_path=clip,
                    duration_ms=step.duration_ms,
                    target_box=ControlBox.model_validate(bbox),
                )
            )
        return out


# ---------------------------------------------------------------------------
# Visible Failure Diagnostic Renderer & Deterministic Canvas UI Capture Driver
# ---------------------------------------------------------------------------


def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(render.FONT_PATH), size)


def _draw_synthetic_ui_canvas(
    plan: DemoCapturePlan,
    fixture: SyntheticDemoFixture,
    ui_state: Mapping[str, dict[str, Any]],
    *,
    active_step: DemoStep,
    step_index: int,
) -> Image.Image:
    """Render a crisp 1920x1080 studio dashboard canvas with synthetic KPIs and controls."""
    w, h = plan.src_width, plan.src_height
    img = Image.new("RGB", (w, h), (15, 23, 42))
    draw = ImageDraw.Draw(img)

    title_font = _font(28)
    label_font = _font(22)
    small_font = _font(18)
    metric_font = _font(36)

    # Sidebar
    draw.rectangle([0, 0, 304, h], fill=(22, 32, 56))
    draw.line([(304, 0), (304, h)], fill=(51, 65, 85), width=2)
    draw.text((36, 36), "VIDEO STUDIO", font=title_font, fill=(248, 250, 252))
    draw.text((36, 74), fixture.channel_slug, font=small_font, fill=(148, 163, 184))

    # Top bar
    draw.rectangle([305, 0, w, 168], fill=(19, 29, 51))
    draw.line([(305, 168), (w, 168)], fill=(51, 65, 85), width=2)
    draw.text((340, 34), fixture.workspace_name, font=title_font, fill=(241, 245, 249))
    draw.text((340, 68), f"Operator: {fixture.operator_email}", font=small_font, fill=(148, 163, 184))

    # KPI cards row
    kpis = [
        ("7d Synthetic Views", f"{fixture.metrics['views_7d']:,}"),
        ("Impression CTR", f"{fixture.metrics['ctr_pct']}%"),
        ("Avg Completion", f"{fixture.metrics['avg_completion_pct']}%"),
    ]
    for idx, (k_label, k_val) in enumerate(kpis):
        cx0 = 340 + idx * 360
        cy0 = 192
        draw.rounded_rectangle([cx0, cy0, cx0 + 332, cy0 + 92], radius=14, fill=(30, 41, 69), outline=(51, 65, 85))
        draw.text((cx0 + 20, cy0 + 14), k_label, font=small_font, fill=(148, 163, 184))
        draw.text((cx0 + 20, cy0 + 42), k_val, font=metric_font, fill=(248, 250, 252))

    # Recent synthetic jobs table
    draw.rounded_rectangle([340, 520, w - 64, h - 56], radius=16, fill=(23, 33, 58), outline=(51, 65, 85))
    draw.text((368, 544), "Synthetic Render Queue", font=label_font, fill=(226, 232, 240))
    for j_idx, job in enumerate(fixture.sample_jobs[:3]):
        ry = 594 + j_idx * 78
        draw.rounded_rectangle([368, ry, w - 92, ry + 62], radius=10, fill=(30, 44, 74))
        draw.text((390, ry + 18), f"{job['id']}  —  {job['topic']}", font=small_font, fill=(241, 245, 249))
        draw.text((w - 280, ry + 18), str(job["status"]).upper(), font=small_font, fill=(56, 189, 248))

    # Visible UI elements from synthetic state
    for selector, meta in ui_state.items():
        if not meta.get("visible", True):
            continue
        raw_box = meta.get("box")
        if not isinstance(raw_box, Mapping):
            continue
        bx, by = int(raw_box["x"]), int(raw_box["y"])
        bw, bh = int(raw_box["width"]), int(raw_box["height"])
        is_target = selector == active_step.target_selector
        fill_rgb = (14, 116, 144) if is_target else (37, 52, 84)
        outline_rgb = (0, 240, 255) if is_target else (71, 85, 105)
        draw.rounded_rectangle([bx, by, bx + bw, by + bh], radius=12, fill=fill_rgb, outline=outline_rgb, width=3)
        display_txt = str(meta.get("value") or meta.get("text") or selector)[:42]
        draw.text((bx + 18, by + max(8, (bh - 24) // 2)), display_txt, font=label_font, fill=(255, 255, 255))

    # Ensure active target_box always receives high-visibility focus border even for custom selectors
    tb = active_step.target_box
    if 0 <= tb.x and 0 <= tb.y and tb.right <= w and tb.bottom <= h:
        draw.rounded_rectangle(
            [max(0, tb.x - 6), max(0, tb.y - 6), min(w - 1, tb.right + 6), min(h - 1, tb.bottom + 6)],
            radius=16,
            outline=(56, 189, 248),
            width=4,
        )
        draw.rounded_rectangle(
            [tb.x, tb.y, tb.right, tb.bottom],
            radius=12,
            fill=(14, 116, 144),
            outline=(0, 240, 255),
            width=8,
        )
        ctrl_text = (active_step.value or active_step.label or active_step.target_selector)[:40]
        draw.text(
            (tb.x + 18, tb.y + max(8, (tb.height - 24) // 2)),
            ctrl_text,
            font=label_font,
            fill=(255, 255, 255),
        )
        badge_y = max(12, tb.y - 42)
        badge_w = min(320, max(160, tb.width))
        draw.rounded_rectangle(
            [tb.x, badge_y, min(w - 12, tb.x + badge_w), badge_y + 32],
            radius=8,
            fill=(0, 210, 245),
        )
        draw.text(
            (tb.x + 12, badge_y + 6),
            f"STEP {step_index + 1}: {active_step.action.upper()}",
            font=small_font,
            fill=(8, 18, 34),
        )

    return img


def render_failure_diagnostic(
    *,
    plan: DemoCapturePlan,
    fixture: SyntheticDemoFixture,
    ui_state: Mapping[str, dict[str, Any]],
    step: DemoStep,
    step_index: int,
    assertion_kind: str,
    expected: Any,
    actual: Any,
    run_dir: Path,
    failing_selector: str | None = None,
) -> tuple[Path, Path]:
    """Write a high-contrast red-bannered diagnostic PNG and JSON failure report to run_dir."""
    run_dir.mkdir(parents=True, exist_ok=True)
    img = _draw_synthetic_ui_canvas(plan, fixture, ui_state, active_step=step, step_index=step_index)
    draw = ImageDraw.Draw(img)
    w, h = img.size
    effective_selector = failing_selector or step.target_selector

    # Highlight failing target region in bright red
    tb = step.target_box
    rx0 = min(max(tb.x, 4), w - 20)
    ry0 = min(max(tb.y, 136), h - 20)
    rx1 = min(max(tb.right, rx0 + 16), w - 4)
    ry1 = min(max(tb.bottom, ry0 + 16), h - 4)
    draw.rounded_rectangle([rx0, ry0, rx1, ry1], radius=12, outline=(239, 68, 68), width=8)

    # Full-width high-contrast red banner at top (y = 0..128)
    draw.rectangle([0, 0, w, 128], fill=(185, 28, 28))
    draw.line([(0, 128), (w, 128)], fill=(252, 165, 165), width=6)
    header_font = _font(30)
    detail_font = _font(20)

    headline = f"DEMO ASSERTION FAILED  |  STEP {step_index + 1} ({step.step_id})  |  {assertion_kind}"
    subline = scrub_demo_secrets(f"selector={effective_selector}   expected={expected!r}   actual={actual!r}")[:140]
    draw.text((28, 22), headline, font=header_font, fill=(255, 255, 255))
    draw.text((28, 72), subline, font=detail_font, fill=(254, 226, 226))

    diag_path = run_dir / "diagnostic_frame.png"
    tmp_png = run_dir / f".diagnostic.{os.getpid()}.png"
    img.save(tmp_png, format="PNG")
    os.replace(tmp_png, diag_path)

    report_payload = {
        "failed_at": _utcnow_iso(),
        "plan_id": plan.plan_id,
        "step_index": step_index,
        "step_id": step.step_id,
        "action": step.action,
        "target_selector": step.target_selector,
        "failing_selector": effective_selector,
        "assertion_kind": assertion_kind,
        "expected": expected,
        "actual": actual,
        "diagnostic_frame_path": str(diag_path),
    }
    report_path = _atomic_write_text(
        run_dir / "failure_report.json",
        json.dumps(report_payload, indent=2, sort_keys=True) + "\n",
    )
    return diag_path, report_path


class DeterministicCanvasCaptureDriver:
    """Renders repeatable 1920x1080@30fps step clips from synthetic UI state with cursor & click animation."""

    def capture(
        self,
        plan: DemoCapturePlan,
        fixture: SyntheticDemoFixture,
        run_dir: Path,
    ) -> list[CapturedStepClip]:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise DemoCaptureError("ffmpeg is required for demo capture rendering", status_code=502)

        run_dir.mkdir(parents=True, exist_ok=True)
        clips_dir = run_dir / "assets"
        clips_dir.mkdir(parents=True, exist_ok=True)
        ui_state: dict[str, dict[str, Any]] = {sel: dict(meta) for sel, meta in fixture.ui_elements.items()}

        clips: list[CapturedStepClip] = []
        prev_cursor = (plan.src_width / 2.0, plan.src_height / 2.0)

        for idx, step in enumerate(plan.steps):
            # Validate target_box fits inside source viewport before executing step
            tb = step.target_box
            if tb.x < 0 or tb.y < 0 or tb.right > plan.src_width or tb.bottom > plan.src_height:
                diag_p, rep_p = render_failure_diagnostic(
                    plan=plan,
                    fixture=fixture,
                    ui_state=ui_state,
                    step=step,
                    step_index=idx,
                    assertion_kind="control_in_viewport",
                    expected=f"0..{plan.src_width}x0..{plan.src_height}",
                    actual=tb.model_dump(),
                    run_dir=run_dir,
                )
                raise DemoAssertionError(
                    f"step {idx} ({step.step_id}): target_box outside source viewport",
                    step_index=idx,
                    step_id=step.step_id,
                    assertion_kind="control_in_viewport",
                    expected=f"0..{plan.src_width}x0..{plan.src_height}",
                    actual=tb.model_dump(),
                    diagnostic_frame_path=diag_p,
                    report_path=rep_p,
                )

            # Apply deterministic UI state transition for step action
            if step.target_selector in ui_state:
                entry = dict(ui_state[step.target_selector])
                entry["box"] = tb.model_dump()
                if step.action in ("fill", "select"):
                    entry["value"] = step.value
                elif step.action == "click" and step.value:
                    entry["value"] = step.value
                ui_state[step.target_selector] = entry
            elif step.action == "goto":
                ui_state["#current-url"] = {
                    "text": step.value or plan.app_url,
                    "value": step.value or plan.app_url,
                    "visible": True,
                    "box": tb.model_dump(),
                }

            # Evaluate all assertions against live synthetic UI state
            for assertion in step.assertions:
                sel = assertion.selector or step.target_selector
                found = sel in ui_state
                elem = ui_state.get(sel, {})
                passed = True
                actual_val: Any = None

                if assertion.kind == "selector_present":
                    actual_val = found
                    passed = bool(found) == bool(assertion.expected)
                elif assertion.kind == "control_visible":
                    actual_val = bool(found and elem.get("visible", False))
                    passed = actual_val == bool(assertion.expected)
                elif assertion.kind == "text_contains":
                    actual_val = str(elem.get("text", "")) if found else ""
                    passed = found and str(assertion.expected) in actual_val
                elif assertion.kind == "value_equals":
                    actual_val = str(elem.get("value", "")) if found else ""
                    passed = found and actual_val == str(assertion.expected)

                if not passed:
                    diag_p, rep_p = render_failure_diagnostic(
                        plan=plan,
                        fixture=fixture,
                        ui_state=ui_state,
                        step=step,
                        step_index=idx,
                        assertion_kind=assertion.kind,
                        expected=assertion.expected,
                        actual=actual_val,
                        run_dir=run_dir,
                        failing_selector=sel,
                    )
                    raise DemoAssertionError(
                        f"step {idx} ({step.step_id}) failed {assertion.kind}: "
                        f"expected {assertion.expected!r}, got {actual_val!r}",
                        step_index=idx,
                        step_id=step.step_id,
                        assertion_kind=assertion.kind,
                        expected=assertion.expected,
                        actual=actual_val,
                        diagnostic_frame_path=diag_p,
                        report_path=rep_p,
                    )

            # Interactive actions also require target_selector to exist and be visible
            if step.action in ("click", "fill", "hover", "select"):
                if step.target_selector not in ui_state:
                    diag_p, rep_p = render_failure_diagnostic(
                        plan=plan,
                        fixture=fixture,
                        ui_state=ui_state,
                        step=step,
                        step_index=idx,
                        assertion_kind="selector_present",
                        expected=True,
                        actual=False,
                        run_dir=run_dir,
                    )
                    raise DemoAssertionError(
                        f"step {idx} ({step.step_id}): missing target selector {step.target_selector!r}",
                        step_index=idx,
                        step_id=step.step_id,
                        assertion_kind="selector_present",
                        expected=True,
                        actual=False,
                        diagnostic_frame_path=diag_p,
                        report_path=rep_p,
                    )
                if not bool(ui_state[step.target_selector].get("visible", False)):
                    diag_p, rep_p = render_failure_diagnostic(
                        plan=plan,
                        fixture=fixture,
                        ui_state=ui_state,
                        step=step,
                        step_index=idx,
                        assertion_kind="control_visible",
                        expected=True,
                        actual=False,
                        run_dir=run_dir,
                    )
                    raise DemoAssertionError(
                        f"step {idx} ({step.step_id}): hidden target selector {step.target_selector!r}",
                        step_index=idx,
                        step_id=step.step_id,
                        assertion_kind="control_visible",
                        expected=True,
                        actual=False,
                        diagnostic_frame_path=diag_p,
                        report_path=rep_p,
                    )

            # Render crisp animated step clip (cursor glide + click ripple + focus highlight)
            base_canvas = _draw_synthetic_ui_canvas(
                plan,
                fixture,
                ui_state,
                active_step=step,
                step_index=idx,
            )
            total_frames = max(1, round(step.duration_ms * plan.fps / 1000))
            step_clip = clips_dir / f"step_{idx:02d}_raw.mp4"
            target_cursor = tb.center

            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-y",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                f"{plan.src_width}x{plan.src_height}",
                "-r",
                str(plan.fps),
                "-i",
                "-",
                *render.BT709_OUT,
                "-threads",
                "2",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "17",
                "-pix_fmt",
                "yuv420p",
                "-an",
                str(step_clip),
            ]
            child = subprocess.Popen(
                proc_util.wrap_cpu_limit(cmd, 60.0),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                shell=False,
                start_new_session=True,
            )
            stderr_sink: dict[str, tuple[bytes, bool]] = {}
            stderr_thread = threading.Thread(
                target=proc_util.drain_pipe_bounded,
                args=(child.stderr, proc_util.DEFAULT_MAX_STDERR_BYTES),
                kwargs={"on_overflow": "truncate", "proc": child, "sink": stderr_sink, "key": "stderr"},
                daemon=True,
            )
            stderr_thread.start()
            try:
                assert child.stdin is not None
                for f_idx in range(total_frames):
                    u = f_idx / max(1, total_frames - 1)
                    move_t = min(1.0, u / 0.45)
                    ease = 1.0 - (1.0 - move_t) ** 3
                    cx = prev_cursor[0] + (target_cursor[0] - prev_cursor[0]) * ease
                    cy = prev_cursor[1] + (target_cursor[1] - prev_cursor[1]) * ease

                    frame = base_canvas.copy()
                    fdraw = ImageDraw.Draw(frame)

                    if u >= 0.45 and step.action in ("click", "fill", "select"):
                        ripple_u = min(1.0, (u - 0.45) / 0.35)
                        radius = int(12 + 34 * ripple_u)
                        fdraw.ellipse(
                            [cx - radius, cy - radius, cx + radius, cy + radius],
                            outline=(250, 204, 21),
                            width=4,
                        )

                    # High-contrast pointer arrow / circle
                    fdraw.ellipse(
                        [cx - 11, cy - 11, cx + 11, cy + 11],
                        fill=(250, 204, 21),
                        outline=(15, 23, 42),
                        width=3,
                    )
                    child.stdin.write(frame.tobytes())
                child.stdin.close()
                child.stdin = None
                rc = child.wait(timeout=60)
                stderr_thread.join(timeout=5.0)
                stderr_bytes = stderr_sink.get("stderr", (b"", False))[0]
            except (OSError, subprocess.TimeoutExpired) as exc:
                proc_util.kill_process_group(child)
                raise DemoCaptureError(f"ffmpeg failed encoding step {idx}: {exc}", status_code=502) from exc
            finally:
                if child.poll() is None:
                    proc_util.kill_process_group(child)
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                stderr_thread.join(timeout=1.0)
                for pipe in (child.stdin, child.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            pass
            if rc != 0:
                raise DemoCaptureError(
                    f"ffmpeg failed encoding step {idx}: {stderr_bytes.decode(errors='replace')[-300:]}",
                    status_code=502,
                )

            prev_cursor = target_cursor
            clips.append(
                CapturedStepClip(
                    step_index=idx,
                    step_id=step.step_id,
                    clip_path=step_clip,
                    duration_ms=step.duration_ms,
                    target_box=tb,
                )
            )

        return clips


# ---------------------------------------------------------------------------
# Synced Narration Synthesis, Vertical Crop Encoding & Timeline Verification
# ---------------------------------------------------------------------------


def synthesize_demo_narration_wav(
    narration_text: str,
    duration_ms: int,
    out_path: Path,
    *,
    sample_rate: int = 24000,
) -> Path:
    """Synthesize a clean, syllable-modulated narration WAV matching duration_ms."""
    total_samples = max(1, round(duration_ms * sample_rate / 1000))
    t = np.arange(total_samples, dtype=np.float64) / float(sample_rate)

    words = [w for w in re.findall(r"[A-Za-z0-9']+", narration_text) if w]
    n_words = max(1, len(words))

    # Build a natural speech-like amplitude envelope across words so audio is crisp and audible
    envelope = np.full(total_samples, 0.08, dtype=np.float64)
    seg_len = total_samples // n_words
    for idx in range(n_words):
        s0 = idx * seg_len
        s1 = total_samples if idx == n_words - 1 else (idx + 1) * seg_len
        voiced_end = s0 + max(1, int((s1 - s0) * 0.86))
        length = voiced_end - s0
        if length > 0:
            win = np.hanning(min(length, max(4, int(0.03 * sample_rate) * 2)))
            local_env = np.ones(length, dtype=np.float64)
            ramp = len(win) // 2
            if ramp > 0 and length >= 2 * ramp:
                local_env[:ramp] = win[:ramp]
                local_env[-ramp:] = win[-ramp:]
            envelope[s0:voiced_end] = 0.15 + 0.85 * local_env

    # Gentle pitch contour + rich vocal harmonics -> ~ -14 dB mean volume, zero clipping
    f0 = 152.0 + 14.0 * np.sin(2.0 * math.pi * 1.4 * t)
    phase = 2.0 * math.pi * np.cumsum(f0) / float(sample_rate)
    signal_f = (
        0.58 * np.sin(phase) + 0.24 * np.sin(2.0 * phase) + 0.12 * np.sin(3.0 * phase) + 0.06 * np.sin(4.0 * phase)
    )
    samples = np.clip(signal_f * envelope * 0.72 * 32767.0, -32767.0, 32767.0).astype("<i2")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = out_path.with_name(f".{out_path.name}.{os.getpid()}.wav")
    with wave.open(str(tmp_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())
    os.replace(tmp_wav, out_path)
    return out_path


def _crop_step_clip_to_vertical(
    src_clip: Path,
    window: CropWindow,
    out_clip: Path,
    *,
    fps: int,
) -> Path:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise DemoCaptureError("ffmpeg is not installed", status_code=502)
    vf = (
        f"scale={window.scaled_w}:{window.scaled_h}:flags=lanczos,"
        f"crop={window.crop_w}:{window.crop_h}:{window.crop_x}:{window.crop_y},"
        f"fps={fps},setsar=1,{render.BT709}"
    )
    out_clip.parent.mkdir(parents=True, exist_ok=True)
    tmp_clip = out_clip.with_name(f".{out_clip.name}.{os.getpid()}.mp4")
    try:
        proc = proc_util.run_bounded(
            [
                ffmpeg_bin,
                "-nostdin",
                "-hide_banner",
                "-y",
                "-i",
                str(src_clip),
                "-vf",
                vf,
                *render.BT709_OUT,
                "-threads",
                "2",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "17",
                "-pix_fmt",
                "yuv420p",
                "-an",
                str(tmp_clip),
            ],
            timeout=120,
            on_overflow="truncate",
        )
    except (OSError, subprocess.TimeoutExpired, proc_util.OutputLimitExceeded) as exc:
        raise DemoCaptureError(f"ffmpeg vertical crop failed: {exc}", status_code=502) from exc
    if proc.returncode != 0:
        raise DemoCaptureError(
            f"ffmpeg vertical crop failed: {proc.stderr.decode(errors='replace')[-300:]}",
            status_code=502,
        )
    os.replace(tmp_clip, out_clip)
    return out_clip


def _build_demo_timeline(
    *,
    width: int,
    height: int,
    fps: int,
    asset_root: Path,
    visual_paths: Sequence[Path],
    audio_paths: Sequence[Path],
    steps: Sequence[DemoStep],
    caption_y_ratio: float = 0.88,
) -> tuple[timeline.Timeline, list[captions.Cue]]:
    provenance = timeline.Provenance(
        source=DEMO_PROVENANCE_SOURCE,
        license=DEMO_PROVENANCE_LICENSE,
        author=DEMO_PROVENANCE_AUTHOR,
    )

    assets: list[timeline.Asset] = []
    items: list[timeline.Item] = []
    all_cues: list[captions.Cue] = []
    cursor_ms = 0

    for idx, (step, v_path, a_path) in enumerate(zip(steps, visual_paths, audio_paths, strict=True)):
        v_id = f"demo_vis_{idx:02d}"
        a_id = f"demo_aud_{idx:02d}"
        assets.append(
            timeline.Asset(
                id=v_id,
                kind="video",
                path=str(v_path.relative_to(asset_root)),
                sha256=_sha256_file(v_path),
                provenance=provenance,
            )
        )
        assets.append(
            timeline.Asset(
                id=a_id,
                kind="audio",
                path=str(a_path.relative_to(asset_root)),
                sha256=_sha256_file(a_path),
                provenance=provenance,
            )
        )
        items.append(
            timeline.VisualClip(
                asset_id=v_id,
                start_ms=cursor_ms,
                duration_ms=step.duration_ms,
                motion="none",
            )
        )
        items.append(
            timeline.AudioClip(
                asset_id=a_id,
                start_ms=cursor_ms,
                duration_ms=step.duration_ms,
                gain_db=0.0,
            )
        )

        step_cues = captions.merge_short(
            captions.cues_for_sentence(step.narration_text, cursor_ms, step.duration_ms, max_words=5)
        )
        for cue in step_cues:
            clipped_dur = min(cue.duration_ms, cursor_ms + step.duration_ms - cue.start_ms)
            if clipped_dur > 0:
                items.append(
                    timeline.Caption(
                        text=cue.text,
                        start_ms=cue.start_ms,
                        duration_ms=clipped_dur,
                    )
                )
                all_cues.append(captions.Cue(cue.text, cue.start_ms, clipped_dur))

        cursor_ms += step.duration_ms

    style = timeline.CaptionStyle(
        font_size=52 if width <= 1080 else 46,
        text_color="#FFFFFF",
        stroke_color="#000000",
        stroke_width=5,
        box_color="#0B132BC8",
        max_width_ratio=0.88,
        y_ratio=caption_y_ratio,
    )

    tl = timeline.Timeline(
        width=width,
        height=height,
        fps=fps,
        duration_ms=cursor_ms,
        assets=assets,
        items=items,
        caption_style=style,
    )
    return tl, all_cues


def _measure_mean_volume_db(mp4_path: Path) -> tuple[float, float]:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise DemoCaptureError("ffmpeg is not installed", status_code=502)
    try:
        proc = proc_util.run_bounded(
            [
                ffmpeg_bin,
                "-nostdin",
                "-hide_banner",
                "-nostats",
                "-i",
                str(mp4_path),
                "-map",
                "0:a:0",
                "-af",
                "volumedetect",
                "-f",
                "null",
                "-",
            ],
            timeout=120,
            on_overflow="truncate",
        )
    except (OSError, subprocess.TimeoutExpired, proc_util.OutputLimitExceeded) as exc:
        raise DemoCaptureError(f"ffmpeg volumedetect failed: {exc}", status_code=502) from exc
    err = proc.stderr.decode(errors="replace")
    mean_m = re.search(r"mean_volume:\s*(-?[\d.]+|-inf)\s*dB", err)
    peak_m = re.search(r"max_volume:\s*(-?[\d.]+|-inf)\s*dB", err)
    mean_db = float("-inf") if (mean_m is None or mean_m.group(1) == "-inf") else float(mean_m.group(1))
    peak_db = float("-inf") if (peak_m is None or peak_m.group(1) == "-inf") else float(peak_m.group(1))
    return mean_db, peak_db


def _extract_frame_png(mp4_path: Path, timestamp_s: float, out_png: Path) -> Path:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise DemoCaptureError("ffmpeg is not installed", status_code=502)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    try:
        proc = proc_util.run_bounded(
            [
                ffmpeg_bin,
                "-nostdin",
                "-hide_banner",
                "-y",
                "-v",
                "error",
                "-ss",
                f"{max(0.0, timestamp_s):.3f}",
                "-i",
                str(mp4_path),
                "-frames:v",
                "1",
                str(out_png),
            ],
            timeout=60,
            on_overflow="truncate",
        )
    except (OSError, subprocess.TimeoutExpired, proc_util.OutputLimitExceeded) as exc:
        raise DemoCaptureError(
            f"failed extracting verification frame at {timestamp_s:.2f}s: {exc}", status_code=502
        ) from exc
    if proc.returncode != 0 or not out_png.is_file():
        raise DemoCaptureError(f"failed extracting verification frame at {timestamp_s:.2f}s", status_code=502)
    return out_png


def verify_demo_output(
    mp4_path: Path,
    tl: timeline.Timeline,
    *,
    steps: Sequence[DemoStep],
    crop_windows: Sequence[CropWindow] | None,
    cues: Sequence[captions.Cue],
    sample_dir: Path,
    label: str = "vertical",
) -> dict[str, Any]:
    """Verify codec/resolution/fps/duration, audio volume, caption word coverage, and control visibility."""
    stream_summary = render.verify_output(mp4_path, tl, tolerance_ms=150)
    probe_info = render.probe(mp4_path)
    video_stream = next((s for s in probe_info.get("streams", []) if s.get("codec_type") == "video"), {})
    fps_raw = str(video_stream.get("avg_frame_rate") or video_stream.get("r_frame_rate") or f"{tl.fps}/1")
    if "/" in fps_raw:
        num_s, den_s = fps_raw.split("/", 1)
        actual_fps = float(num_s) / max(1.0, float(den_s))
    else:
        actual_fps = float(fps_raw)
    pix_fmt = str(video_stream.get("pix_fmt", ""))
    if abs(actual_fps - float(tl.fps)) > 0.5:
        raise DemoCaptureError(f"{label} fps mismatch: expected {tl.fps}, got {actual_fps:.2f}")
    if pix_fmt and pix_fmt != "yuv420p":
        raise DemoCaptureError(f"{label} pix_fmt mismatch: expected yuv420p, got {pix_fmt}")
    mean_db, peak_db = _measure_mean_volume_db(mp4_path)

    spoken_tokens = re.findall(r"[a-z0-9']+", " ".join(s.narration_text for s in steps).lower())
    caption_tokens = set(re.findall(r"[a-z0-9']+", " ".join(c.text for c in cues).lower()))
    coverage = (sum(tok in caption_tokens for tok in spoken_tokens) / len(spoken_tokens)) if spoken_tokens else 1.0

    cursor_ms = 0
    step_checks: list[dict[str, Any]] = []
    stddevs: list[float] = []

    for idx, step in enumerate(steps):
        mid_s = (cursor_ms + step.duration_ms * 0.6) / 1000.0
        frame_png = _extract_frame_png(mp4_path, mid_s, sample_dir / f"sampled_step{idx + 1}_{label}.png")
        with Image.open(frame_png) as im:
            luma_sd = float(ImageStat.Stat(im.convert("L")).stddev[0])
            rgb_arr = np.asarray(im.convert("RGB"))
        stddevs.append(luma_sd)

        highlight_visible = True
        in_frame_ratio = 1.0
        projected_dict: dict[str, Any] | None = None
        if crop_windows is not None:
            win = crop_windows[idx]
            in_frame_ratio = win.control_in_frame_ratio
            pbox = win.projected_box
            projected_dict = pbox.model_dump()
            y0 = max(0, pbox.y - 12)
            y1 = min(tl.height, pbox.bottom + 12)
            x0 = max(0, pbox.x - 12)
            x1 = min(tl.width, pbox.right + 12)
            patch = rgb_arr[y0:y1, x0:x1, :]
            cyan_pixels = int(
                (
                    (patch[:, :, 2].astype(np.int32) - patch[:, :, 0].astype(np.int32) > 80)
                    & (patch[:, :, 1].astype(np.int32) > 140)
                ).sum()
            )
            highlight_visible = cyan_pixels >= 40

        step_checks.append(
            {
                "step_index": idx,
                "step_id": step.step_id,
                "sampled_frame": str(frame_png),
                "luma_stddev": round(luma_sd, 3),
                "control_in_frame_ratio": round(in_frame_ratio, 6),
                "projected_box": projected_dict,
                "highlight_visible": highlight_visible,
            }
        )
        cursor_ms += step.duration_ms

    min_sd = min(stddevs) if stddevs else 0.0
    ok = (
        mean_db >= pilot.MIN_MEAN_VOLUME_DB
        and coverage >= pilot.MIN_CAPTION_WORD_COVERAGE
        and min_sd >= pilot.MIN_FRAME_STDDEV
        and all(sc["control_in_frame_ratio"] == 1.0 and sc["highlight_visible"] for sc in step_checks)
    )
    if not ok:
        raise DemoCaptureError(
            f"{label} demo output failed quality checks: mean_db={mean_db:.2f}, "
            f"coverage={coverage:.3f}, min_stddev={min_sd:.2f}"
        )

    return {
        **stream_summary,
        "fps": round(actual_fps, 2),
        "pix_fmt": pix_fmt,
        "mean_volume_db": round(mean_db, 2),
        "peak_volume_db": round(peak_db, 2),
        "caption_word_coverage": round(coverage, 4),
        "min_frame_stddev": round(min_sd, 3),
        "step_checks": step_checks,
        "ok": ok,
    }


def run_demo_capture_pipeline(
    tenant_id: str,
    plan: DemoCapturePlan,
    fixture: SyntheticDemoFixture,
    *,
    store: DemoCaptureStore | None = None,
    run_id: str | None = None,
    output_dir: Path | None = None,
    driver: DeterministicCanvasCaptureDriver | SubprocessPlaywrightDriver | None = None,
    render_landscape: bool = True,
    safe_margin_px: int = 48,
) -> dict[str, Any]:
    """Execute end-to-end synthetic demo capture, control-tracked vertical crop, and MP4 render."""
    tid = validate_tenant_id(tenant_id)
    if store is not None:
        rid, run_dir = store.allocate_run_dir(tid, run_id=run_id, title=plan.title, seed=fixture.seed)
    else:
        rid = _validate_safe_slug(run_id, "run_id") if run_id is not None else f"demo_{uuid.uuid4().hex[:12]}"
        if output_dir is None:
            raise DemoCaptureError("either store or output_dir must be provided")
        run_dir = Path(output_dir).resolve()
        run_dir.mkdir(parents=True, exist_ok=True)

    mjs_path = _atomic_write_text(run_dir / "capture_runner.mjs", generate_playwright_mjs_script(plan, fixture))
    capture_driver = driver if driver is not None else DeterministicCanvasCaptureDriver()
    assets_dir = run_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    try:
        captured = capture_driver.capture(plan, fixture, run_dir)
        try:
            crop_windows = compute_vertical_control_crop(
                [c.target_box for c in captured],
                src_w=plan.src_width,
                src_h=plan.src_height,
                dst_w=1080,
                dst_h=1920,
                safe_margin_px=safe_margin_px,
            )
        except DemoAssertionError as crop_err:
            diag_p, rep_p = render_failure_diagnostic(
                plan=plan,
                fixture=fixture,
                ui_state=fixture.ui_elements,
                step=plan.steps[crop_err.step_index],
                step_index=crop_err.step_index,
                assertion_kind=crop_err.assertion_kind,
                expected=crop_err.expected,
                actual=crop_err.actual,
                run_dir=run_dir,
            )
            raise DemoAssertionError(
                str(crop_err),
                step_index=crop_err.step_index,
                step_id=plan.steps[crop_err.step_index].step_id,
                assertion_kind=crop_err.assertion_kind,
                expected=crop_err.expected,
                actual=crop_err.actual,
                diagnostic_frame_path=diag_p,
                report_path=rep_p,
            ) from crop_err

        vertical_step_clips: list[Path] = []
        landscape_step_clips: list[Path] = []
        narration_wavs: list[Path] = []

        for idx, (cap, win, step) in enumerate(zip(captured, crop_windows, plan.steps, strict=True)):
            vert_clip = _crop_step_clip_to_vertical(
                cap.clip_path,
                win,
                assets_dir / f"step_{idx:02d}_vertical.mp4",
                fps=plan.fps,
            )
            wav_path = synthesize_demo_narration_wav(
                step.narration_text,
                step.duration_ms,
                assets_dir / f"step_{idx:02d}_narration.wav",
            )
            vertical_step_clips.append(vert_clip)
            landscape_step_clips.append(cap.clip_path)
            narration_wavs.append(wav_path)

        # Keep captions clear of any low-screen target_box
        lowest_proj_bottom = max(w.projected_box.bottom for w in crop_windows)
        cap_y_ratio = 0.14 if lowest_proj_bottom > 1520 else 0.88

        vertical_tl, vert_cues = _build_demo_timeline(
            width=1080,
            height=1920,
            fps=plan.fps,
            asset_root=run_dir,
            visual_paths=vertical_step_clips,
            audio_paths=narration_wavs,
            steps=plan.steps,
            caption_y_ratio=cap_y_ratio,
        )

        tl_json_path = _atomic_write_text(
            run_dir / "timeline.json",
            vertical_tl.model_dump_json(indent=2) + "\n",
        )
        srt_path = _atomic_write_text(run_dir / "captions.srt", captions.to_srt(vert_cues))

        vertical_mp4 = run_dir / "demo_vertical_1080x1920.mp4"
        render.render(vertical_tl, run_dir, run_dir / "work_vertical", vertical_mp4)

        sample_dir = run_dir / "samples"
        vert_verify = verify_demo_output(
            vertical_mp4,
            vertical_tl,
            steps=plan.steps,
            crop_windows=crop_windows,
            cues=vert_cues,
            sample_dir=sample_dir,
            label="vertical",
        )

        landscape_mp4: Path | None = None
        land_verify: dict[str, Any] | None = None
        if render_landscape:
            landscape_tl, land_cues = _build_demo_timeline(
                width=plan.src_width,
                height=plan.src_height,
                fps=plan.fps,
                asset_root=run_dir,
                visual_paths=landscape_step_clips,
                audio_paths=narration_wavs,
                steps=plan.steps,
                caption_y_ratio=0.88,
            )
            _atomic_write_text(
                run_dir / "timeline_landscape.json",
                landscape_tl.model_dump_json(indent=2) + "\n",
            )
            landscape_mp4 = run_dir / "demo_landscape_1920x1080.mp4"
            render.render(landscape_tl, run_dir, run_dir / "work_landscape", landscape_mp4)
            land_verify = verify_demo_output(
                landscape_mp4,
                landscape_tl,
                steps=plan.steps,
                crop_windows=None,
                cues=land_cues,
                sample_dir=sample_dir,
                label="landscape",
            )

        verify_payload = {
            "ok": True,
            "run_id": rid,
            "tenant_id": tid,
            "plan_id": plan.plan_id,
            "synthetic_seed": fixture.seed,
            "crop_windows": [w.to_dict() for w in crop_windows],
            "vertical": vert_verify,
            "landscape": land_verify,
        }
        verify_json_path = _atomic_write_text(
            run_dir / "verify.json",
            json.dumps(verify_payload, indent=2, sort_keys=True) + "\n",
        )

        if store is not None:
            store.record_run_result(
                tid,
                rid,
                status="succeeded",
                vertical_mp4=vertical_mp4,
                landscape_mp4=landscape_mp4,
                timeline_json=tl_json_path,
                verify_json=verify_json_path,
            )

        return {
            "run_id": rid,
            "run_dir": str(run_dir),
            "vertical_mp4": str(vertical_mp4),
            "landscape_mp4": str(landscape_mp4) if landscape_mp4 else None,
            "timeline_json": str(tl_json_path),
            "captions_srt": str(srt_path),
            "playwright_script": str(mjs_path),
            "verify_json": str(verify_json_path),
            "verification": verify_payload,
        }
    except DemoAssertionError as exc:
        if store is not None:
            store.record_run_result(
                tid,
                rid,
                status="failed",
                error_report={
                    "step_index": exc.step_index,
                    "step_id": exc.step_id,
                    "assertion_kind": exc.assertion_kind,
                    "diagnostic_frame_path": str(exc.diagnostic_frame_path) if exc.diagnostic_frame_path else None,
                    "report_path": str(exc.report_path) if exc.report_path else None,
                },
            )
        raise
    except Exception as exc:
        if store is not None:
            store.record_run_result(
                tid,
                rid,
                status="failed",
                error_report={"error": scrub_demo_secrets(str(exc))},
            )
        raise


__all__ = [
    "ALLOWED_SYNTHETIC_EMAIL_DOMAINS",
    "CapturedStepClip",
    "ControlBox",
    "CropWindow",
    "DEMO_PROVENANCE_AUTHOR",
    "DEMO_PROVENANCE_LICENSE",
    "DEMO_PROVENANCE_SOURCE",
    "DemoAssertionError",
    "DemoCaptureError",
    "DemoCaptureNotFoundError",
    "DemoCapturePlan",
    "DemoCaptureStore",
    "DemoStep",
    "DeterministicCanvasCaptureDriver",
    "StepAssertion",
    "SubprocessPlaywrightDriver",
    "SyntheticDemoFixture",
    "build_synthetic_fixture",
    "compute_vertical_control_crop",
    "default_studio_demo_plan",
    "generate_playwright_mjs_script",
    "render_failure_diagnostic",
    "run_demo_capture_pipeline",
    "scrub_demo_secrets",
    "synthesize_demo_narration_wav",
    "validate_synthetic_value",
    "validate_tenant_id",
    "verify_demo_output",
]
