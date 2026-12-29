from __future__ import annotations

import ast
import base64
import shutil
import sys
from pathlib import Path

import pytest

from video_studio.web_readiness_auditor import (
    WebReadinessError,
    WebReadinessNotFoundError,
    WebReadinessStore,
    WebVitalsBudget,
    WebVitalsSample,
    audit_csp_header,
    build_strict_csp_header,
    evaluate_web_vitals,
    extract_next_config_production_csp,
    generate_csp_nonce,
    parse_csp_directives,
    verify_ux_audit_fixes,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = REPO_ROOT / "web"
MODULE_PATH = REPO_ROOT / "src" / "video_studio" / "web_readiness_auditor.py"
TEST_PATH = Path(__file__).resolve()

UX_REQUIRED_FILES = (
    "app/components/CreateForm.tsx",
    "app/api/jobs/route.ts",
    "app/components/JobDetail.tsx",
    "app/components/StageTimeline.tsx",
    "app/components/DeleteFromServer.tsx",
    "app/components/ui.tsx",
    "lib/types.ts",
    "e2e/create-flow.spec.ts",
)


def _copy_web_subset(dst_web: Path) -> None:
    for rel in UX_REQUIRED_FILES:
        src = WEB_ROOT / rel
        target = dst_web / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)


def test_live_origin_main_ux_audit_fixes_and_all_nine_negative_mutations(tmp_path: Path) -> None:
    live_report = verify_ux_audit_fixes(WEB_ROOT, scope_id="origin-main")
    assert live_report.total_findings == 9
    assert live_report.verified_count == 9
    assert live_report.missing_ids == []
    assert live_report.all_present is True
    assert [f.finding_id for f in live_report.findings] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    for verdict in live_report.findings:
        assert verdict.passed is True
        assert len(verdict.matched_evidence) >= 1
        assert verdict.missing_requirements == []

    web_copy = tmp_path / "web_copy"
    _copy_web_subset(web_copy)
    baseline_copy = verify_ux_audit_fixes(web_copy, scope_id="copy-baseline")
    assert baseline_copy.all_present is True
    assert baseline_copy.verified_count == 9

    mutations: list[tuple[int, str, str, str]] = [
        (
            1,
            "app/components/CreateForm.tsx",
            "const SCRIPT_MAX = 5000;",
            "const SCRIPT_MAX = 500;",
        ),
        (
            2,
            "app/components/CreateForm.tsx",
            'data-testid="render-summary"',
            'data-testid="legacy-summary"',
        ),
        (
            3,
            "app/components/JobDetail.tsx",
            'title: "Your script was refused"',
            'title: "Something went wrong. This is often temporary."',
        ),
        (
            4,
            "app/components/JobDetail.tsx",
            "...(o.voice ? { voice: o.voice } : {}),",
            "",
        ),
        (
            5,
            "app/components/StageTimeline.tsx",
            'STAGES.filter((s) => s.id !== "research")',
            "STAGES.slice()",
        ),
        (
            6,
            "app/components/JobDetail.tsx",
            '{ name: "metadata.json", label: "Title and hashtags", note: "For posting" },',
            "",
        ),
        (
            7,
            "app/components/CreateForm.tsx",
            'title={voice ? undefined : "Pick a voice to preview it"}',
            "",
        ),
        (
            8,
            "app/components/CreateForm.tsx",
            "mt-3 block h-8 w-full cursor-pointer",
            "mt-3 block h-4 w-full cursor-pointer",
        ),
        (
            9,
            "app/components/CreateForm.tsx",
            '{speed === null ? "Template pace" : `${speed.toFixed(2)}×`}',
            '{speed === null ? "template pace" : `${speed.toFixed(2)}×`}',
        ),
    ]

    for expected_id, rel_path, target_text, replacement_text in mutations:
        file_path = web_copy / rel_path
        original = file_path.read_text(encoding="utf-8")
        assert target_text in original, f"Expected pattern missing in {rel_path} for finding #{expected_id}"
        try:
            file_path.write_text(original.replace(target_text, replacement_text, 1), encoding="utf-8")
            mutated_report = verify_ux_audit_fixes(web_copy, scope_id=f"mut-{expected_id}")
            assert mutated_report.all_present is False
            assert mutated_report.verified_count == 8
            assert mutated_report.missing_ids == [expected_id]
            verdict_by_id = {f.finding_id: f for f in mutated_report.findings}
            assert verdict_by_id[expected_id].passed is False
            assert len(verdict_by_id[expected_id].missing_requirements) >= 1
            for other_id in range(1, 10):
                if other_id != expected_id:
                    assert verdict_by_id[other_id].passed is True
        finally:
            file_path.write_text(original, encoding="utf-8")


def test_next_config_csp_extraction_inline_script_audit_and_strict_nonce_builder() -> None:
    prod_csp = extract_next_config_production_csp(WEB_ROOT / "next.config.ts")
    directives = parse_csp_directives(prod_csp)
    assert directives["script-src"] == ["'self'", "'unsafe-inline'"]
    assert "'unsafe-eval'" not in directives["script-src"]

    live_csp_audit = audit_csp_header(prod_csp, scope_id="origin-main", source_label="web/next.config.ts")
    assert live_csp_audit.passed is False
    assert live_csp_audit.high_or_critical_count >= 1
    assert live_csp_audit.has_frame_ancestors_none is True
    assert live_csp_audit.has_object_src_none is True
    assert live_csp_audit.has_base_uri_none is True
    assert live_csp_audit.has_script_nonce is False
    codes = {f.code for f in live_csp_audit.findings}
    assert "unsafe_inline_script" in codes
    assert "unsafe_eval_script" not in codes

    weak_csp = "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' * data:"
    weak_audit = audit_csp_header(weak_csp, scope_id="synthetic-weak")
    weak_codes = {f.code for f in weak_audit.findings}
    assert weak_audit.passed is False
    assert {
        "unsafe_inline_script",
        "unsafe_eval_script",
        "wildcard_script_src",
        "data_uri_script_src",
        "missing_frame_ancestors_none",
        "missing_object_src_none",
        "missing_base_uri_none",
    }.issubset(weak_codes)

    with pytest.raises(WebReadinessError) as exc_short:
        generate_csp_nonce(12)
    assert exc_short.value.status_code == 422

    nonce = generate_csp_nonce(16)
    assert len(base64.b64decode(nonce.encode("ascii"), validate=True)) == 16

    strict_prod_csp = build_strict_csp_header(nonce=nonce, allow_local_voicebox=True, is_dev=False)
    assert "'unsafe-inline'" not in strict_prod_csp
    assert "'unsafe-eval'" not in strict_prod_csp
    assert f"'nonce-{nonce}'" in strict_prod_csp
    assert "'strict-dynamic'" in strict_prod_csp

    strict_audit = audit_csp_header(strict_prod_csp, scope_id="hardened-prod", source_label="strict-builder")
    assert strict_audit.passed is True
    assert strict_audit.score == 100.0
    assert strict_audit.high_or_critical_count == 0
    assert strict_audit.findings == []
    assert strict_audit.has_script_nonce is True
    assert strict_audit.has_strict_dynamic is True
    assert strict_audit.has_frame_ancestors_none is True
    assert strict_audit.has_object_src_none is True
    assert strict_audit.has_base_uri_none is True

    strict_dev_csp = build_strict_csp_header(nonce=nonce, allow_local_voicebox=False, is_dev=True)
    dev_directives = parse_csp_directives(strict_dev_csp)
    assert "'unsafe-eval'" in dev_directives["script-src"]
    assert "'unsafe-inline'" not in dev_directives["script-src"]
    assert dev_directives["connect-src"] == ["'self'"]

    with pytest.raises(WebReadinessError) as exc_bad_nonce:
        build_strict_csp_header(nonce="short")
    assert exc_bad_nonce.value.status_code == 422


def test_core_web_vitals_p75_budget_gate_mobile_and_desktop() -> None:
    good_samples = [
        WebVitalsSample(
            route="/",
            form_factor="mobile",
            lcp_ms=ms_lcp,
            inp_ms=ms_inp,
            cls=cls_val,
            fcp_ms=ms_fcp,
            ttfb_ms=ms_ttfb,
        )
        for ms_lcp, ms_inp, cls_val, ms_fcp, ms_ttfb in [
            (1650.0, 95.0, 0.02, 1100.0, 320.0),
            (1820.0, 120.0, 0.04, 1250.0, 410.0),
            (2100.0, 150.0, 0.06, 1400.0, 520.0),
            (2380.0, 185.0, 0.08, 1650.0, 680.0),
            # Single tail outlier (80th..100th percentile); p75 across 5 samples is index 3 (4th sorted)
            (4600.0, 580.0, 0.31, 3400.0, 1950.0),
        ]
    ] + [
        WebVitalsSample(
            route="/",
            form_factor="desktop",
            lcp_ms=1320.0,
            inp_ms=65.0,
            cls=0.01,
            fcp_ms=840.0,
            ttfb_ms=240.0,
        )
        for _ in range(4)
    ]

    pass_report = evaluate_web_vitals(good_samples, budget=WebVitalsBudget(), scope_id="cwv-pass")
    assert pass_report.passed is True
    assert pass_report.failing_groups == []
    by_ff = {g.form_factor: g for g in pass_report.groups}
    assert by_ff["mobile"].canonical_viewport == "390x844"
    assert by_ff["mobile"].p75_lcp_ms == 2380.0
    assert by_ff["mobile"].p75_inp_ms == 185.0
    assert by_ff["mobile"].p75_cls == 0.08
    assert by_ff["mobile"].overall_rating == "good"
    assert by_ff["desktop"].canonical_viewport == "1440x900"
    assert by_ff["desktop"].overall_rating == "good"

    degraded_samples = [
        WebVitalsSample(
            route="/library",
            form_factor="mobile",
            lcp_ms=3200.0,
            inp_ms=340.0,
            cls=0.15,
            fcp_ms=1700.0,
            ttfb_ms=650.0,
        )
        for _ in range(4)
    ] + [
        WebVitalsSample(
            route="/jobs/[id]",
            form_factor="desktop",
            lcp_ms=4450.0,
            inp_ms=560.0,
            cls=0.30,
            fcp_ms=3200.0,
            ttfb_ms=1950.0,
        )
        for _ in range(4)
    ]

    fail_report = evaluate_web_vitals(degraded_samples, scope_id="cwv-fail")
    assert fail_report.passed is False
    assert set(fail_report.failing_groups) == {"/library:mobile", "/jobs/[id]:desktop"}
    groups_by_route = {g.route: g for g in fail_report.groups}
    assert groups_by_route["/library"].overall_rating == "needs_improvement"
    assert groups_by_route["/library"].ratings["lcp_ms"] == "needs_improvement"
    assert groups_by_route["/library"].ratings["inp_ms"] == "needs_improvement"
    assert groups_by_route["/library"].ratings["cls"] == "needs_improvement"
    assert groups_by_route["/jobs/[id]"].overall_rating == "poor"
    assert groups_by_route["/jobs/[id]"].ratings["lcp_ms"] == "poor"
    assert groups_by_route["/jobs/[id]"].ratings["inp_ms"] == "poor"
    assert groups_by_route["/jobs/[id]"].ratings["cls"] == "poor"

    with pytest.raises(WebReadinessError) as exc_empty:
        evaluate_web_vitals([])
    assert exc_empty.value.status_code == 422


def test_symlink_containment_sqlite_wal_store_scope_isolation_and_ast_guards(tmp_path: Path) -> None:
    sym_web = tmp_path / "sym_web"
    sym_web.symlink_to(WEB_ROOT)
    with pytest.raises(WebReadinessError) as exc_sym_root:
        verify_ux_audit_fixes(sym_web)
    assert exc_sym_root.value.status_code == 422

    sym_cfg = tmp_path / "sym_next.config.ts"
    sym_cfg.symlink_to(WEB_ROOT / "next.config.ts")
    with pytest.raises(WebReadinessError) as exc_sym_cfg:
        extract_next_config_production_csp(sym_cfg)
    assert exc_sym_cfg.value.status_code == 422

    inner_web = tmp_path / "inner_web"
    _copy_web_subset(inner_web)
    inner_target = inner_web / "app/components/CreateForm.tsx"
    inner_target.unlink()
    inner_target.symlink_to(WEB_ROOT / "app/components/CreateForm.tsx")
    with pytest.raises(WebReadinessError) as exc_sym_file:
        verify_ux_audit_fixes(inner_web)
    assert exc_sym_file.value.status_code == 422

    real_db = tmp_path / "real.db"
    real_db.write_bytes(b"")
    sym_db = tmp_path / "sym.db"
    sym_db.symlink_to(real_db)
    with pytest.raises(WebReadinessError) as exc_sym_db:
        WebReadinessStore(sym_db)
    assert exc_sym_db.value.status_code == 422

    store = WebReadinessStore(tmp_path / "web_readiness.sqlite3")
    assert store.wal_mode() == "wal"

    ux_rep = verify_ux_audit_fixes(WEB_ROOT, scope_id="tenant-alpha")
    csp_rep = audit_csp_header(
        build_strict_csp_header(nonce=generate_csp_nonce(16)),
        scope_id="tenant-alpha",
    )
    vitals_rep = evaluate_web_vitals(
        [
            WebVitalsSample(
                route="/",
                form_factor="mobile",
                lcp_ms=1900.0,
                inp_ms=110.0,
                cls=0.03,
                fcp_ms=1150.0,
                ttfb_ms=350.0,
            )
        ],
        scope_id="tenant-alpha",
    )

    store.save_ux_report(ux_rep)
    store.save_csp_report(csp_rep)
    store.save_vitals_report(vitals_rep)

    assert store.get_ux_report(ux_rep.report_id, scope_id="tenant-alpha").verified_count == 9
    assert store.get_csp_report(csp_rep.report_id, scope_id="tenant-alpha").score == 100.0
    assert store.get_vitals_report(vitals_rep.report_id, scope_id="tenant-alpha").passed is True
    assert len(store.list_ux_reports(scope_id="tenant-alpha")) == 1
    assert store.list_ux_reports(scope_id="tenant-beta") == []

    for getter, rep_id in (
        (store.get_ux_report, ux_rep.report_id),
        (store.get_csp_report, csp_rep.report_id),
        (store.get_vitals_report, vitals_rep.report_id),
    ):
        with pytest.raises(WebReadinessNotFoundError) as exc_cross:
            getter(rep_id, scope_id="tenant-beta")
        assert exc_cross.value.status_code == 404

        with pytest.raises(WebReadinessNotFoundError) as exc_missing:
            getter("nonexistent-id", scope_id="tenant-alpha")
        assert exc_missing.value.status_code == 404

    with pytest.raises(WebReadinessNotFoundError) as exc_del_cross:
        store.delete_ux_report(ux_rep.report_id, scope_id="tenant-beta")
    assert exc_del_cross.value.status_code == 404

    store.delete_ux_report(ux_rep.report_id, scope_id="tenant-alpha")
    with pytest.raises(WebReadinessNotFoundError):
        store.get_ux_report(ux_rep.report_id, scope_id="tenant-alpha")

    # AST import boundary guard: stdlib + pydantic ONLY
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"), filename=str(MODULE_PATH))
    allowed_roots = set(sys.stdlib_module_names) | {"pydantic"}
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    assert imported_roots.issubset(allowed_roots), f"Disallowed imports: {imported_roots - allowed_roots}"

    forbidden_env_prefix = "V" + "S_"
    for path in (MODULE_PATH, TEST_PATH):
        content = path.read_text(encoding="utf-8")
        assert forbidden_env_prefix not in content
