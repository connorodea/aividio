"""Tests for repeatable Playwright demo capture with synthetic data (task 12-006)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from video_studio import demo_capture as dc
from video_studio import pilot, render, timeline

# ---------------------------------------------------------------------------
# 1. SyntheticDemoFixture determinism & anti-leakage guardrails
# ---------------------------------------------------------------------------


def test_synthetic_demo_fixture_is_deterministic_and_blocks_real_emails_and_secrets() -> None:
    fix_a = dc.build_synthetic_fixture(seed=108)
    fix_b = dc.build_synthetic_fixture(seed=108)
    fix_c = dc.build_synthetic_fixture(seed=109)

    assert fix_a.model_dump() == fix_b.model_dump()
    assert fix_a.workspace_id != fix_c.workspace_id
    assert fix_a.operator_email.endswith("@synthetic.invalid")
    assert fix_a.reviewer_email.endswith("@example.test")
    assert len(fix_a.sample_jobs) >= 3

    # Real / non-synthetic email domains rejected with 422
    for real_email in ("founder@gmail.com", "ops@company.io", "user@outlook.com"):
        with pytest.raises(dc.DemoCaptureError) as exc_email:
            dc.validate_synthetic_value({"contact": real_email})
        assert exc_email.value.status_code == 422
        assert real_email not in str(exc_email.value)

    # Secret prefixes rejected in fixture or step inputs with 422 and never echoed
    probe_sk = "sk-" + ("x" * 18)
    probe_gh = "ghp_" + ("y" * 18)
    probe_aws = "AKIA" + ("Z" * 16)
    probe_wh = "whsec_" + ("w" * 18)
    for bad_token in (probe_sk, probe_gh, probe_aws, probe_wh, "Bearer live_token_value"):
        with pytest.raises(dc.DemoCaptureError) as exc_sec:
            dc.DemoStep(
                step_id="leak-step",
                action="fill",
                target_selector="#input-topic",
                target_box=dc.ControlBox(x=600, y=300, width=360, height=56),
                narration_text="Enter a safe synthetic topic.",
                duration_ms=1200,
                value=f"payload {bad_token}",
            )
        assert exc_sec.value.status_code == 422
        assert bad_token not in str(exc_sec.value)


# ---------------------------------------------------------------------------
# 2. Playwright .mjs script generation & SubprocessPlaywrightDriver handling
# ---------------------------------------------------------------------------


def test_playwright_mjs_generator_passes_node_syntax_check_and_subprocess_driver_handles_errors(
    tmp_path: Path,
) -> None:
    fixture = dc.build_synthetic_fixture(seed=7)
    plan = dc.default_studio_demo_plan(fixture, step_duration_ms=1200)
    mjs_source = dc.generate_playwright_mjs_script(plan, fixture)
    mjs_default = dc.generate_playwright_mjs_script(plan)

    assert "chromium.launch" in mjs_source
    assert "chromium.launch" in mjs_default
    assert "${{" not in mjs_source
    assert "page.route" in mjs_source
    assert "boundingBox" in mjs_source
    assert "diagnostic_frame.png" in mjs_source
    assert "failure_report.json" in mjs_source
    assert "@synthetic.invalid" in mjs_source

    mjs_path = tmp_path / "capture_runner.mjs"
    mjs_path.write_text(mjs_source, encoding="utf-8")

    node_bin = shutil.which("node")
    if node_bin:
        proc = subprocess.run(
            [node_bin, "--check", str(mjs_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

    # SubprocessPlaywrightDriver converts a runner-written failure_report.json into DemoAssertionError (422)
    run_dir = tmp_path / "pw_fail_run"
    run_dir.mkdir()

    def fake_failing_runner(_cmd: list[str], out_dir: Path) -> subprocess.CompletedProcess[str]:
        diag = out_dir / "diagnostic_frame.png"
        Image.new("RGB", (320, 180), (185, 28, 28)).save(diag, format="PNG")
        report = {
            "step_index": 1,
            "step_id": plan.steps[1].step_id,
            "assertion_kind": "text_contains",
            "expected": "Ready",
            "actual": "Missing banner",
            "diagnostic_frame_path": str(diag),
        }
        (out_dir / "failure_report.json").write_text(json.dumps(report), encoding="utf-8")
        return subprocess.CompletedProcess(args=["node"], returncode=2, stdout="", stderr="assertion failed")

    driver = dc.SubprocessPlaywrightDriver(run_fn=fake_failing_runner)
    with pytest.raises(dc.DemoAssertionError) as exc_pw:
        driver.capture(plan, fixture, run_dir)
    assert exc_pw.value.status_code == 422
    assert exc_pw.value.step_index == 1
    assert exc_pw.value.assertion_kind == "text_contains"
    assert exc_pw.value.diagnostic_frame_path is not None and exc_pw.value.diagnostic_frame_path.is_file()

    # Non-assertion runner crash scrubs secrets from stderr
    probe_secret = "sk-" + ("q" * 18)
    crash_driver = dc.SubprocessPlaywrightDriver(
        run_fn=lambda _c, _d: subprocess.CompletedProcess(
            args=["node"],
            returncode=1,
            stdout="",
            stderr=f"browser launch failed with token {probe_secret}",
        )
    )
    with pytest.raises(dc.DemoCaptureError) as exc_crash:
        crash_driver.capture(plan, fixture, tmp_path / "pw_crash_run")
    assert probe_secret not in str(exc_crash.value)


# ---------------------------------------------------------------------------
# 3. Visible assertion failures write red-bannered diagnostic PNG + JSON report
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("assertion", "target_selector", "target_box"),
    [
        (
            dc.StepAssertion(kind="selector_present", selector="#does-not-exist", expected=True),
            "#nav-create-job",
            dc.ControlBox(x=48, y=200, width=240, height=56),
        ),
        (
            dc.StepAssertion(kind="text_contains", selector="#nav-create-job", expected="Nonexistent Label XYZ"),
            "#nav-create-job",
            dc.ControlBox(x=48, y=200, width=240, height=56),
        ),
        (
            dc.StepAssertion(kind="value_equals", selector="#input-topic", expected="Wrong Value"),
            "#input-topic",
            dc.ControlBox(x=680, y=320, width=420, height=60),
        ),
        (
            dc.StepAssertion(kind="control_visible", selector="#hidden-debug-drawer", expected=True),
            "#nav-create-job",
            dc.ControlBox(x=48, y=200, width=240, height=56),
        ),
    ],
)
def test_visible_assertion_failure_writes_red_bannered_diagnostic_png_and_report(
    tmp_path: Path,
    assertion: dc.StepAssertion,
    target_selector: str,
    target_box: dc.ControlBox,
) -> None:
    fixture = dc.build_synthetic_fixture(seed=21)
    bad_plan = dc.DemoCapturePlan(
        plan_id="failing-plan",
        title="Visible Failure Check",
        steps=[
            dc.DemoStep(
                step_id="step-fail-check",
                action="fill" if target_selector == "#input-topic" else "click",
                target_selector=target_selector,
                target_box=target_box,
                narration_text="Verify that broken UI expectations fail loudly with diagnostics.",
                duration_ms=1200,
                value="Actual Synthetic Topic" if target_selector == "#input-topic" else "",
                assertions=[assertion],
            )
        ],
    )

    store = dc.DemoCaptureStore(tmp_path / "store")
    with pytest.raises(dc.DemoAssertionError) as exc_info:
        dc.run_demo_capture_pipeline(
            "tenant-diag",
            bad_plan,
            fixture,
            store=store,
            run_id="run-fail-01",
        )

    err = exc_info.value
    assert err.status_code == 422
    assert err.step_index == 0
    assert err.step_id == "step-fail-check"
    assert err.assertion_kind == assertion.kind
    assert err.diagnostic_frame_path is not None and err.diagnostic_frame_path.is_file()
    assert err.report_path is not None and err.report_path.is_file()

    # Inspect diagnostic PNG: must be 1920x1080 with high-contrast red banner at the top
    with Image.open(err.diagnostic_frame_path) as diag_img:
        assert diag_img.size == (1920, 1080)
        banner_arr = np.asarray(diag_img.convert("RGB"))[:110, :, :]
        # Red channel strongly dominates green & blue in the failure banner
        assert float(banner_arr[:, :, 0].mean()) > 150.0
        assert float(banner_arr[:, :, 0].mean()) > float(banner_arr[:, :, 1].mean()) + 80.0

    report_data = json.loads(err.report_path.read_text(encoding="utf-8"))
    assert report_data["step_id"] == "step-fail-check"
    assert report_data["assertion_kind"] == assertion.kind
    assert store.get_run("tenant-diag", "run-fail-01")["status"] == "failed"
    assert store.get_artifact_path("tenant-diag", "run-fail-01", "diagnostic_frame.png").is_file()


def test_missing_interactive_target_selector_without_explicit_assertions_fails_visibly(tmp_path: Path) -> None:
    fixture = dc.build_synthetic_fixture(seed=22)
    missing_plan = dc.DemoCapturePlan(
        plan_id="missing-selector-plan",
        title="Missing Selector Check",
        steps=[
            dc.DemoStep(
                step_id="click-ghost-btn",
                action="click",
                target_selector="#ghost-nonexistent-btn",
                target_box=dc.ControlBox(x=120, y=220, width=220, height=56),
                narration_text="Click a missing control to confirm visible failure.",
                duration_ms=1000,
                assertions=[],
            )
        ],
    )
    out_dir = tmp_path / "missing_sel_run"
    with pytest.raises(dc.DemoAssertionError) as exc_miss:
        dc.run_demo_capture_pipeline("tenant-diag", missing_plan, fixture, output_dir=out_dir)
    assert exc_miss.value.status_code == 422
    assert exc_miss.value.assertion_kind == "selector_present"
    assert (out_dir / "diagnostic_frame.png").is_file()
    assert (out_dir / "failure_report.json").is_file()


# ---------------------------------------------------------------------------
# 4. Control-tracked vertical 1080x1920 crop math & oversized control failure
# ---------------------------------------------------------------------------


def test_compute_vertical_control_crop_keeps_left_center_and_right_controls_inside_safe_frame(
    tmp_path: Path,
) -> None:
    boxes = [
        dc.ControlBox(x=36, y=160, width=240, height=58),  # Left-edge sidebar control
        dc.ControlBox(x=740, y=410, width=420, height=64),  # Center workspace input
        dc.ControlBox(x=1590, y=92, width=280, height=56),  # Right-edge action button
    ]
    windows = dc.compute_vertical_control_crop(
        boxes,
        src_w=1920,
        src_h=1080,
        dst_w=1080,
        dst_h=1920,
        safe_margin_px=48,
    )
    assert len(windows) == 3
    for win in windows:
        assert win.crop_w == 1080 and win.crop_h == 1920
        assert 0 <= win.crop_x <= win.scaled_w - 1080
        assert 0 <= win.crop_y <= win.scaled_h - 1920
        assert win.control_in_frame_ratio == 1.0
        pbox = win.projected_box
        assert pbox.x >= 48 and pbox.y >= 48
        assert pbox.x + pbox.width <= 1080 - 48
        assert pbox.y + pbox.height <= 1920 - 48

    # Oversized control wider than safe vertical viewport raises DemoAssertionError (422)
    oversized = dc.ControlBox(x=100, y=200, width=900, height=80)
    with pytest.raises(dc.DemoAssertionError) as exc_over:
        dc.compute_vertical_control_crop([oversized])
    assert exc_over.value.status_code == 422

    fixture = dc.build_synthetic_fixture(seed=9)
    oversized_plan = dc.DemoCapturePlan(
        plan_id="oversized-plan",
        title="Oversized Control Failure",
        steps=[
            dc.DemoStep(
                step_id="wide-table",
                action="click",
                target_selector="#nav-create-job",
                target_box=oversized,
                narration_text="Wide control cannot fit vertical safe frame.",
                duration_ms=1200,
            )
        ],
    )
    store = dc.DemoCaptureStore(tmp_path / "oversized_store")
    with pytest.raises(dc.DemoAssertionError) as exc_pipe_over:
        dc.run_demo_capture_pipeline("tenant-crop", oversized_plan, fixture, store=store, run_id="run-oversized")
    assert exc_pipe_over.value.diagnostic_frame_path is not None
    assert exc_pipe_over.value.diagnostic_frame_path.is_file()


# ---------------------------------------------------------------------------
# 5. End-to-end capture & render: 1080x1920 vertical + 1920x1080 landscape MP4s
# ---------------------------------------------------------------------------


def test_end_to_end_demo_capture_renders_vertical_and_landscape_mp4s_with_provenance(
    tmp_path: Path,
) -> None:
    fixture = dc.build_synthetic_fixture(seed=42)
    plan = dc.default_studio_demo_plan(fixture, step_duration_ms=1200)
    store = dc.DemoCaptureStore(tmp_path / "e2e_store")

    result = dc.run_demo_capture_pipeline(
        "tenant-studio",
        plan,
        fixture,
        store=store,
        run_id="run-e2e-42",
        render_landscape=True,
    )

    vert_mp4 = Path(result["vertical_mp4"])
    land_mp4 = Path(result["landscape_mp4"])
    tl_path = Path(result["timeline_json"])
    verify_path = Path(result["verify_json"])
    mjs_path = Path(result["playwright_script"])

    assert vert_mp4.is_file() and vert_mp4.stat().st_size > 10_000
    assert land_mp4.is_file() and land_mp4.stat().st_size > 10_000
    assert tl_path.is_file() and verify_path.is_file() and mjs_path.is_file()

    # Validate canonical Timeline & Asset Provenance
    vert_tl = timeline.Timeline.model_validate_json(tl_path.read_text(encoding="utf-8"))
    assert (vert_tl.width, vert_tl.height, vert_tl.fps) == (1080, 1920, 30)
    assert vert_tl.duration_ms == 3600
    assert len(vert_tl.visuals()) == 3
    assert len(vert_tl.audio()) == 3
    assert len(vert_tl.captions()) >= 3
    for asset in vert_tl.assets:
        assert asset.provenance.source == "demo-capture"
        assert asset.provenance.license == "synthetic-first-party"
        assert asset.provenance.author == "video-studio-demo-capture"

    # Canonical render.verify_output passes on vertical MP4
    vert_summary = render.verify_output(vert_mp4, vert_tl, tolerance_ms=150)
    assert vert_summary["video_codec"] == "h264"
    assert vert_summary["audio_codec"] == "aac"

    # Quality metrics exceed pilot thresholds & confirm target control highlight is visible in 1080x1920 frame
    verification = json.loads(verify_path.read_text(encoding="utf-8"))
    assert verification["ok"] is True
    assert verification["vertical"]["mean_volume_db"] > pilot.MIN_MEAN_VOLUME_DB
    assert verification["vertical"]["mean_volume_db"] > -32.0
    assert verification["vertical"]["caption_word_coverage"] >= 0.95
    assert verification["vertical"]["min_frame_stddev"] > pilot.MIN_FRAME_STDDEV
    assert all(step["control_in_frame_ratio"] == 1.0 for step in verification["vertical"]["step_checks"])
    assert all(step["highlight_visible"] is True for step in verification["vertical"]["step_checks"])
    assert verification["landscape"]["width"] == 1920
    assert verification["landscape"]["height"] == 1080


# ---------------------------------------------------------------------------
# 6. Strict 404 tenant isolation & path traversal defenses
# ---------------------------------------------------------------------------


def test_strict_404_tenant_isolation_and_traversal_blocking_on_demo_capture_store(
    tmp_path: Path,
) -> None:
    store = dc.DemoCaptureStore(tmp_path / "iso_store")
    run_id, run_dir = store.allocate_run_dir("tenant-alpha", run_id="run-alpha-1", title="Alpha Demo", seed=1)
    marker = run_dir / "timeline.json"
    marker.write_text('{"ok": true}', encoding="utf-8")
    store.record_run_result("tenant-alpha", run_id, status="succeeded", timeline_json=marker)

    assert store.get_run("tenant-alpha", run_id)["run_id"] == run_id
    assert store.get_artifact_path("tenant-alpha", run_id, "timeline.json") == marker.resolve()
    assert len(store.list_runs("tenant-alpha")) == 1
    assert store.list_runs("tenant-beta") == []

    # Cross-tenant run lookup & artifact lookup -> 404 (never 403)
    with pytest.raises(dc.DemoCaptureNotFoundError) as exc_run:
        store.get_run("tenant-beta", run_id)
    assert exc_run.value.status_code == 404

    with pytest.raises(dc.DemoCaptureNotFoundError) as exc_art:
        store.get_artifact_path("tenant-beta", run_id, "timeline.json")
    assert exc_art.value.status_code == 404

    # Unknown run_id or missing artifact -> 404
    with pytest.raises(dc.DemoCaptureNotFoundError) as exc_unk:
        store.get_run("tenant-alpha", "run-missing")
    assert exc_unk.value.status_code == 404

    with pytest.raises(dc.DemoCaptureNotFoundError) as exc_nofile:
        store.get_artifact_path("tenant-alpha", run_id, "missing.mp4")
    assert exc_nofile.value.status_code == 404

    # Traversal and symlink escape attempts -> 404
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("do not read", encoding="utf-8")
    (run_dir / "escape_link.json").symlink_to(outside)

    for bad_artifact in ("../outside_secret.txt", "sub/file.json", "escape_link.json"):
        with pytest.raises(dc.DemoCaptureNotFoundError) as exc_trav:
            store.get_artifact_path("tenant-alpha", run_id, bad_artifact)
        assert exc_trav.value.status_code == 404

    # Invalid tenant_id -> 422
    for bad_tid in ("", "  ", "../bad", "tenant/x", "tenant\\x", "tenant\x00x"):
        with pytest.raises(dc.DemoCaptureError) as exc_tid:
            store.list_runs(bad_tid)
        assert exc_tid.value.status_code == 422
