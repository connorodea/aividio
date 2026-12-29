from __future__ import annotations

import ast
import json
import secrets
import sqlite3
import sys
from pathlib import Path

import pytest

from video_studio.test_health_auditor import (
    TestHealthNotFoundError,
    TestHealthStore,
    TestHealthValidationError,
    analyze_test_runs,
    audit_test_suite_hygiene,
    build_signed_test_health_receipt,
    evaluate_diff_coverage,
    parse_junit_xml,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_TESTS_DIR = REPO_ROOT / "tests"
MODULE_PATH = REPO_ROOT / "src" / "video_studio" / "test_health_auditor.py"
TEST_PATH = Path(__file__).resolve()


def test_xxe_safe_junit_parser_and_flake_order_dependency_classifier() -> None:
    xxe_doctype = (
        '<?xml version="1.0"?>\n'
        '<!dOcTyPe foo [<!ELEMENT foo ANY><!ENTITY xxe SYSTEM "file:///etc/passwd">]>\n'
        '<testsuite name="pytest"><testcase classname="t" name="test_x" time="0.01"/></testsuite>'
    )
    with pytest.raises(TestHealthValidationError) as exc_xxe:
        parse_junit_xml(xxe_doctype)
    assert exc_xxe.value.status_code == 422

    entity_bomb = '<!EnTiTy lol "lol"><testsuite><testcase classname="t" name="test_x" time="0.01"/></testsuite>'
    with pytest.raises(TestHealthValidationError) as exc_ent:
        parse_junit_xml(entity_bomb)
    assert exc_ent.value.status_code == 422

    oversized_xml = (
        '<testsuite name="pytest"><testcase classname="t" name="' + ("x" * 512) + '" time="0.01"/></testsuite>'
    )
    with pytest.raises(TestHealthValidationError) as exc_big:
        parse_junit_xml(oversized_xml, max_xml_bytes=256)
    assert exc_big.value.status_code == 422

    run_1_xml = """<?xml version="1.0" encoding="utf-8"?>
    <testsuites>
      <testsuite name="pytest">
        <testcase classname="tests.test_state" name="test_polluted_cache" time="0.12"/>
        <testcase classname="tests.test_net" name="test_timing_jitter" time="0.45"/>
        <testcase classname="tests.test_core" name="test_stable_ok" time="0.05"/>
        <testcase classname="tests.test_core" name="test_always_broken" time="0.20">
          <failure message="AssertionError: 1 != 2" type="AssertionError">trace</failure>
        </testcase>
        <testcase classname="tests.test_render" name="test_ffmpeg_encode" time="0.00">
          <skipped message="requires ffmpeg binary installed on host" type="pytest.skip"/>
        </testcase>
        <testcase classname="tests.test_misc" name="test_mystery_skip" time="0.00">
          <skipped message="" type="pytest.skip"/>
        </testcase>
      </testsuite>
    </testsuites>
    """

    # In Run 2 & Run 3:
    # - test_timing_jitter stays at execution_index=1 (flaky, order_dependent=False)
    # - test_polluted_cache shifts to execution_index=3 (flaky, order_dependent=True)
    run_2_xml = """<?xml version="1.0" encoding="utf-8"?>
    <testsuite name="pytest">
      <testcase classname="tests.test_core" name="test_stable_ok" time="0.06"/>
      <testcase classname="tests.test_net" name="test_timing_jitter" time="1.80">
        <error message="TimeoutError" type="TimeoutError">timeout</error>
      </testcase>
      <testcase classname="tests.test_core" name="test_always_broken" time="0.22">
        <failure message="AssertionError: 1 != 2" type="AssertionError">trace</failure>
      </testcase>
      <testcase classname="tests.test_state" name="test_polluted_cache" time="0.15">
        <failure message="stale global state" type="AssertionError">polluted</failure>
      </testcase>
      <testcase classname="tests.test_render" name="test_ffmpeg_encode" time="0.00">
        <skipped message="requires ffmpeg binary installed on host" type="pytest.skip"/>
      </testcase>
      <testcase classname="tests.test_misc" name="test_mystery_skip" time="0.00">
        <skipped message="TODO" type="pytest.skip"/>
      </testcase>
    </testsuite>
    """

    run_3_xml = """<?xml version="1.0" encoding="utf-8"?>
    <testsuite name="pytest">
      <testcase classname="tests.test_core" name="test_stable_ok" time="0.04"/>
      <testcase classname="tests.test_net" name="test_timing_jitter" time="0.40"/>
      <testcase classname="tests.test_core" name="test_always_broken" time="0.19">
        <failure message="AssertionError: 1 != 2" type="AssertionError">trace</failure>
      </testcase>
      <testcase classname="tests.test_state" name="test_polluted_cache" time="0.14">
        <failure message="stale global state" type="AssertionError">polluted</failure>
      </testcase>
      <testcase classname="tests.test_render" name="test_ffmpeg_encode" time="0.00">
        <skipped message="requires ffmpeg binary installed on host" type="pytest.skip"/>
      </testcase>
      <testcase classname="tests.test_misc" name="test_mystery_skip" time="0.00">
        <skipped message="" type="pytest.skip"/>
      </testcase>
    </testsuite>
    """

    parsed_r1 = parse_junit_xml(run_1_xml, run_id="run-1")
    assert parsed_r1.total_cases == 6
    assert parsed_r1.passed_count == 3
    assert parsed_r1.failed_count == 1
    assert parsed_r1.skipped_count == 2

    analysis = analyze_test_runs(
        [parsed_r1, run_2_xml, run_3_xml],
        commit_sha="6ba1e601e175b09d43fc149d5f49b7caff0047ff",
    )
    assert analysis.run_count == 3
    assert analysis.passed_gate is False
    assert analysis.deterministic_pass_count == 1
    assert analysis.deterministic_fail_count == 1
    assert analysis.flaky_count == 2
    assert analysis.tool_gated_skip_count == 1
    assert analysis.unguarded_skip_count == 1
    # 12 non-skipped executions: 6 passed (3 stable + 2 jitter + 1 polluted), 6 failed/errored -> 50.0%
    assert analysis.pass_rate_pct == 50.0
    # 2 flaky out of 4 executed unique cases -> 50.0%
    assert analysis.flake_rate_pct == 50.0
    assert analysis.p95_duration_s == 1.80

    by_id = {c.test_id: c for c in analysis.cases}
    assert by_id["tests.test_core::test_stable_ok"].classification == "deterministic_pass"
    assert by_id["tests.test_core::test_always_broken"].classification == "deterministic_fail"
    assert by_id["tests.test_net::test_timing_jitter"].classification == "flaky"
    assert by_id["tests.test_net::test_timing_jitter"].order_dependent is False
    assert by_id["tests.test_state::test_polluted_cache"].classification == "flaky"
    assert by_id["tests.test_state::test_polluted_cache"].order_dependent is True
    assert by_id["tests.test_render::test_ffmpeg_encode"].classification == "tool_gated_skip"
    assert by_id["tests.test_misc::test_mystery_skip"].classification == "unguarded_skip"

    clean_xml = """<?xml version="1.0" encoding="utf-8"?>
    <testsuite name="pytest">
      <testcase classname="tests.test_a" name="test_one" time="0.02"/>
      <testcase classname="tests.test_a" name="test_two" time="0.03"/>
      <testcase classname="tests.test_a" name="test_docker" time="0.00">
        <skipped message="docker daemon unavailable in sandbox"/>
      </testcase>
    </testsuite>
    """
    clean_analysis = analyze_test_runs([clean_xml, clean_xml], commit_sha="6ba1e601e175")
    assert clean_analysis.passed_gate is True
    assert clean_analysis.pass_rate_pct == 100.0
    assert clean_analysis.flake_rate_pct == 0.0
    assert clean_analysis.unguarded_skip_count == 0


def test_coverage_json_cobertura_xml_and_unified_git_diff_gate() -> None:
    sample_diff = "\n".join(
        [
            "diff --git a/src/video_studio/sample_mod.py b/src/video_studio/sample_mod.py",
            "new file mode 100644",
            "--- /dev/null",
            "+++ b/src/video_studio/sample_mod.py",
            "@@ -0,0 +1,16 @@",
            '+"""Module docstring header.',
            "+",
            "+Continues across lines.",
            '+"""',
            "+",
            "+# Pure comment line ignored",
            "+def compute_score(x: int) -> int:",
            "+    if x < 0:  # pragma: no cover",
            "+        raise ValueError('neg')  # pragma: no cover",
            "+    total = x * 2",
            "+    bonus = 5",
            "+    if total > 100:",
            "+        bonus = 10",
            "+    return total + bonus",
            "+",
            "+def helper(v: int) -> int:",
            "+    return v + 1",
        ]
    )
    # Executable non-excluded added lines in sample_mod.py are:
    # 7 (def compute_score), 10 (total = x * 2), 11 (bonus = 5), 12 (if total > 100:),
    # 13 (bonus = 10), 14 (return total + bonus), 16 (def helper), 17 (return v + 1) -> 8 lines total.
    cov_json_fail = {
        "files": {
            "src/video_studio/sample_mod.py": {
                "executed_lines": [7, 10, 11, 12, 14, 16],
                "missing_lines": [13, 17],
                "excluded_lines": [8, 9],
            },
            "src/video_studio/existing.py": {
                "executed_lines": list(range(1, 91)),
                "missing_lines": list(range(91, 101)),
                "excluded_lines": [],
            },
        },
        "totals": {"percent_covered": 88.89},
    }
    fail_cov = evaluate_diff_coverage(
        json.dumps(cov_json_fail),
        sample_diff,
        min_total_coverage_pct=80.0,
        min_diff_coverage_pct=85.0,
    )
    assert fail_cov.total_passed is True
    # 6 of 8 diff lines covered = 75.0% < 85.0%
    assert fail_cov.diff_executable_lines == 8
    assert fail_cov.diff_covered_lines == 6
    assert fail_cov.diff_coverage_pct == 75.0
    assert fail_cov.diff_passed is False
    assert fail_cov.passed is False
    assert fail_cov.uncovered_diff_locations == [
        "src/video_studio/sample_mod.py:13",
        "src/video_studio/sample_mod.py:17",
    ]

    cobertura_pass_xml = """<?xml version="1.0" ?>
    <coverage line-rate="0.92">
      <sources><source>src</source></sources>
      <packages>
        <package name="video_studio">
          <classes>
            <class name="sample_mod.py" filename="video_studio/sample_mod.py">
              <lines>
                <line number="7" hits="4"/>
                <line number="10" hits="4"/>
                <line number="11" hits="4"/>
                <line number="12" hits="4"/>
                <line number="13" hits="0"/>
                <line number="14" hits="4"/>
                <line number="16" hits="2"/>
                <line number="17" hits="2"/>
              </lines>
            </class>
            <class name="existing.py" filename="src/video_studio/existing.py">
              <lines>
                <line number="1" hits="10"/>
                <line number="2" hits="10"/>
                <line number="3" hits="10"/>
                <line number="4" hits="10"/>
              </lines>
            </class>
          </classes>
        </package>
      </packages>
    </coverage>
    """
    pass_cov = evaluate_diff_coverage(
        cobertura_pass_xml,
        sample_diff,
        min_total_coverage_pct=80.0,
        min_diff_coverage_pct=85.0,
    )
    # 7 of 8 diff lines covered = 87.5% >= 85.0%; total 11 of 12 = 91.67% >= 80.0%
    assert pass_cov.diff_executable_lines == 8
    assert pass_cov.diff_covered_lines == 7
    assert pass_cov.diff_coverage_pct == 87.5
    assert pass_cov.total_coverage_pct == 91.67
    assert pass_cov.passed is True
    assert pass_cov.uncovered_diff_locations == ["src/video_studio/sample_mod.py:13"]

    with pytest.raises(TestHealthValidationError) as exc_cob_xxe:
        evaluate_diff_coverage('<!DOCTYPE cov SYSTEM "http://evil"><coverage/>', sample_diff)
    assert exc_cob_xxe.value.status_code == 422


def test_live_origin_main_ast_test_suite_hygiene_and_synthetic_hazard_detection(tmp_path: Path) -> None:
    live_hygiene = audit_test_suite_hygiene(REAL_TESTS_DIR)
    assert live_hygiene.total_test_files >= 195
    assert live_hygiene.total_test_functions >= 2750
    assert live_hygiene.empty_test_count == 0
    assert live_hygiene.reasonless_skip_count == 0
    assert live_hygiene.error_count == 0
    assert live_hygiene.passed is True

    syn_dir = tmp_path / "synthetic_tests"
    syn_dir.mkdir()
    sleep_call = "time." + "sleep(1.5)"
    (syn_dir / "test_hazards.py").write_text(
        "\n".join(
            [
                "import time",
                "import pytest",
                "",
                "@pytest.mark.skip",
                "def test_unexplained_skip():",
                "    assert True",
                "",
                "@pytest.mark.xfail()",
                "def test_unexplained_xfail():",
                "    assert 1 == 2",
                "",
                "@pytest.mark.skip(reason='requires local GPU driver')",
                "def test_guarded_skip():",
                "    assert True",
                "",
                "def test_flaky_sleeper():",
                f"    {sleep_call}",
                "    assert True",
                "",
                "def test_empty_pass():",
                "    pass",
                "",
                "async def test_empty_docstring_ellipsis():",
                '    """Placeholder async test."""',
                "    ...",
                "",
                "def test_real_assertion():",
                "    assert 2 + 2 == 4",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    syn_report = audit_test_suite_hygiene(syn_dir)
    assert syn_report.total_test_files == 1
    assert syn_report.total_test_functions == 7
    assert syn_report.reasonless_skip_count == 2
    assert syn_report.empty_test_count == 2
    assert syn_report.bare_sleep_count == 1
    assert syn_report.error_count == 4
    assert syn_report.passed is False
    flagged_names = {(f.category, f.test_name) for f in syn_report.findings}
    assert ("reasonless_skip_or_xfail", "test_unexplained_skip") in flagged_names
    assert ("reasonless_skip_or_xfail", "test_unexplained_xfail") in flagged_names
    assert ("bare_time_sleep", "test_flaky_sleeper") in flagged_names
    assert ("empty_test_body", "test_empty_pass") in flagged_names
    assert ("empty_test_body", "test_empty_docstring_ellipsis") in flagged_names
    assert all(f.test_name not in ("test_guarded_skip", "test_real_assertion") for f in syn_report.findings)


def test_symlink_containment_sqlite_wal_store_hmac_tamper_and_tenant_isolation(tmp_path: Path) -> None:
    sym_tests = tmp_path / "sym_tests"
    sym_tests.symlink_to(REAL_TESTS_DIR)
    with pytest.raises(TestHealthValidationError) as exc_sym_root:
        audit_test_suite_hygiene(sym_tests)
    assert exc_sym_root.value.status_code == 422

    nested = tmp_path / "nested_tests"
    nested.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("def test_x():\n    assert True\n", encoding="utf-8")
    (nested / "test_link.py").symlink_to(outside)
    with pytest.raises(TestHealthValidationError) as exc_sym_file:
        audit_test_suite_hygiene(nested)
    assert exc_sym_file.value.status_code == 422

    sign_secret = secrets.token_hex(24)
    real_db = tmp_path / "real.db"
    real_db.write_bytes(b"")
    sym_db = tmp_path / "sym.db"
    sym_db.symlink_to(real_db)
    with pytest.raises(TestHealthValidationError) as exc_sym_db:
        TestHealthStore(sym_db, signing_secret=sign_secret)
    assert exc_sym_db.value.status_code == 422

    db_file = tmp_path / "test_health.sqlite3"
    store = TestHealthStore(db_file, signing_secret=sign_secret)
    assert store.wal_mode() == "wal"

    run_analysis = analyze_test_runs(
        ['<testsuite name="pytest"><testcase classname="t" name="test_ok" time="0.01"/></testsuite>'],
        commit_sha="6ba1e601e175b09d43fc149d5f49b7caff0047ff",
    )
    receipt = build_signed_test_health_receipt(
        tenant_id="tenant-alpha",
        commit_sha="6ba1e601e175b09d43fc149d5f49b7caff0047ff",
        signing_secret=sign_secret,
        run_analysis=run_analysis,
    )
    assert receipt.overall_passed is True
    store.save_receipt(receipt)

    loaded = store.get_receipt(receipt.receipt_id, tenant_id="tenant-alpha")
    assert loaded.overall_passed is True
    assert len(store.list_receipts(tenant_id="tenant-alpha")) == 1
    assert store.list_receipts(tenant_id="tenant-beta") == []

    # Cross-tenant & unknown-ID 404 isolation:
    with pytest.raises(TestHealthNotFoundError) as exc_cross:
        store.get_receipt(receipt.receipt_id, tenant_id="tenant-beta")
    assert exc_cross.value.status_code == 404

    with pytest.raises(TestHealthNotFoundError) as exc_del_cross:
        store.delete_receipt(receipt.receipt_id, tenant_id="tenant-beta")
    assert exc_del_cross.value.status_code == 404

    # Forged HMAC rejected on save_receipt (422):
    forged = receipt.model_copy(update={"receipt_hmac": "0" * 64})
    with pytest.raises(TestHealthValidationError) as exc_forged:
        store.save_receipt(forged)
    assert exc_forged.value.status_code == 422

    # Direct on-disk SQLite tampering rejected on get_receipt (422):
    with sqlite3.connect(db_file) as raw_conn:
        row = raw_conn.execute(
            "SELECT payload_json FROM test_health_receipts WHERE receipt_id = ?",
            (receipt.receipt_id,),
        ).fetchone()
        tampered_obj = json.loads(row[0])
        tampered_obj["overall_passed"] = False
        raw_conn.execute(
            "UPDATE test_health_receipts SET payload_json = ? WHERE receipt_id = ?",
            (json.dumps(tampered_obj), receipt.receipt_id),
        )
    with pytest.raises(TestHealthValidationError) as exc_tampered_db:
        store.get_receipt(receipt.receipt_id, tenant_id="tenant-alpha")
    assert exc_tampered_db.value.status_code == 422

    store.delete_receipt(receipt.receipt_id, tenant_id="tenant-alpha")
    with pytest.raises(TestHealthNotFoundError):
        store.get_receipt(receipt.receipt_id, tenant_id="tenant-alpha")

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
