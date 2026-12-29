from __future__ import annotations

import ast
import json
import secrets
import sqlite3
import sys
from pathlib import Path

import pytest

from video_studio.prod_preflight import (
    OperationalEvidence,
    PreflightConfigSnapshot,
    ProdPreflightNotFoundError,
    ProdPreflightStore,
    ProdPreflightValidationError,
    audit_production_config,
    build_signed_preflight_receipt,
    evaluate_readiness_scorecard,
    parse_baseline_audit_json,
    shannon_entropy_bits_per_char,
    verify_preflight_receipt,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "src" / "video_studio" / "prod_preflight.py"
TEST_PATH = Path(__file__).resolve()
LIVE_AUDIT_JSON = Path("/Volumes/GDriveODEA/FilmFusion-audits/prod-readiness-2026-11-11.json")


def _live_billing_key() -> str:
    prefix = "".join(("s", "k", "_live_"))
    return f"{prefix}{secrets.token_urlsafe(24)}"


def _test_billing_key() -> str:
    prefix = "".join(("s", "k", "_test_"))
    return f"{prefix}{secrets.token_urlsafe(24)}"


def _webhook_secret() -> str:
    prefix = "".join(("wh", "sec_"))
    return f"{prefix}{secrets.token_urlsafe(24)}"


def _valid_prod_config(*, secret_override: str | None = None) -> PreflightConfigSnapshot:
    db_pw = secrets.token_urlsafe(18)
    redis_pw = secrets.token_urlsafe(18)
    sentry_key = secrets.token_hex(16)
    signing = secret_override if secret_override is not None else secrets.token_urlsafe(42)
    return PreflightConfigSnapshot(
        environment="production",
        signing_secret=signing,
        database_url=f"postgresql+psycopg://ff_app:{db_pw}@db.internal.example.com:5432/filmfusion?sslmode=require",
        redis_url=f"rediss://default:{redis_pw}@cache.internal.example.com:6379/0",
        public_base_url="https://studio.example.com",
        sentry_dsn=f"https://{sentry_key}@o450000.ingest.sentry.io/450001",
        object_store_bucket="filmfusion-prod-media",
        object_store_endpoint_url="https://s3.us-east-1.amazonaws.com",
        billing_secret_key=_live_billing_key(),
        billing_webhook_secret=_webhook_secret(),
        rate_limit_fail_closed=True,
    )


def test_zero_echo_production_config_and_secret_entropy_gate() -> None:
    strong_secret = f"CANARY-{secrets.token_urlsafe(40)}-OMEGA"
    assert shannon_entropy_bits_per_char(strong_secret) >= 4.0

    good_cfg = _valid_prod_config(secret_override=strong_secret)
    good_report = audit_production_config(good_cfg)
    assert good_report.passed is True
    assert good_report.critical_count == 0
    assert len(good_report.signing_secret_sha256) == 64

    # Zero-echo check on repr(), str(), and serialized JSON for valid config:
    for rendered in (repr(good_cfg), str(good_cfg), good_report.model_dump_json()):
        assert strong_secret not in rendered
        assert "CANARY-" not in rendered
        assert good_cfg.billing_secret_key not in rendered
        assert good_cfg.billing_webhook_secret not in rendered

    # Weak/misconfigured snapshot: placeholder secret, dev env, HTTP localhost URL,
    # non-SSL remote Postgres with default password, test billing key in prod check:
    weak_marker = "changeme-canary-778899"
    bad_cfg = PreflightConfigSnapshot(
        environment="development",
        signing_secret=weak_marker,
        database_url="postgresql://postgres:postgres@db.example.com:5432/filmfusion",
        redis_url="redis://cache.example.com:6379/0",
        public_base_url="http://localhost:3000",
        sentry_dsn="http://bad-dsn",
        object_store_bucket="",
        object_store_endpoint_url="http://127.0.0.1:9000",
        billing_secret_key=_test_billing_key(),
        billing_webhook_secret="short",
        rate_limit_fail_closed=False,
    )
    bad_report = audit_production_config(bad_cfg)
    assert bad_report.passed is False
    assert bad_report.critical_count >= 7
    codes = {f.code for f in bad_report.findings}
    assert "env_not_production" in codes
    assert "signing_secret_weak" in codes
    assert "database_url_insecure" in codes
    assert "redis_url_insecure" in codes
    assert "public_base_url_insecure" in codes
    assert "sentry_dsn_invalid" in codes
    assert "rate_limit_fails_open" in codes

    # Zero-echo guarantee on failure report too:
    bad_json = bad_report.model_dump_json()
    assert weak_marker not in bad_json
    assert "778899" not in bad_json
    assert bad_cfg.billing_secret_key not in bad_json

    # Staging config accidentally holding a LIVE billing key must fail!
    staging_live_leak = _valid_prod_config().model_copy(update={"environment": "staging"})
    staging_report = audit_production_config(staging_live_leak, require_production_env=False)
    assert staging_report.passed is False
    assert any(f.code == "live_billing_key_in_non_prod" for f in staging_report.findings)

    # Production config holding a TEST billing key must fail!
    prod_with_test_billing = _valid_prod_config().model_copy(update={"billing_secret_key": _test_billing_key()})
    prod_test_key_report = audit_production_config(prod_with_test_billing)
    assert prod_test_key_report.passed is False
    assert any(f.code == "billing_key_not_live" for f in prod_test_key_report.findings)


def test_eight_pillar_readiness_scorer_no_go_to_go_and_ci_portable_baseline(
    tmp_path: Path,
) -> None:
    portable_baseline = {
        "commit": "a62beaa",
        "version": "0.6.0",
        "date": "2026-11-11",
        "overall": 48,
        "target": 80,
        "verdict": "NO_GO",
        "pillars": {
            "observability": 74,
            "deploy": 72,
            "tests": 68,
            "security": 60,
            "reliability": 55,
            "performance": 48,
            "data": 42,
            "ux": 35,
        },
        "top_blockers": [
            "Customer cannot sign up or pay without an operator",
            "Customer data has one home and no off-site copy",
            "Stale worker can overwrite a newer job attempt",
            "Host disk is 84% used with low-disk alert firing",
        ],
    }
    baseline_file = tmp_path / "baseline-audit.json"
    baseline_file.write_text(json.dumps(portable_baseline, indent=2), encoding="utf-8")

    parsed_base = parse_baseline_audit_json(baseline_file)
    assert parsed_base.target == 80
    assert parsed_base.pillar_scores["observability"] == 74.0
    assert parsed_base.pillar_scores["ux"] == 35.0

    # 1) Raw 48/80 baseline with 84% disk, unrouted alerts, missing offsite media backup,
    # and unmeasured tests -> strict NO_GO
    raw_evidence = OperationalEvidence(
        alertmanager_routed=False,
        offsite_db_backup_age_hours=None,
        offsite_media_backup_age_hours=None,
        restore_drill_age_days=None,
        disk_used_pct=84.0,
        blue_green_drain_verified=False,
        gate_pass_rate_pct=None,
        diff_coverage_pct=None,
        flake_rate_pct=None,
        rate_limit_fail_closed=False,
        attempt_fencing_enabled=False,
        ux_audit_fixes_verified=False,
        csp_nonce_enforced=False,
    )
    no_go_card = evaluate_readiness_scorecard(parsed_base, raw_evidence)
    assert no_go_card.verdict == "NO_GO"
    assert no_go_card.overall < 80.0
    assert no_go_card.critical_blocker_count >= 6

    # 2) Partial remediation (all critical blockers closed, but target=96 above score) -> CONDITIONAL
    remediated_evidence = OperationalEvidence(
        alertmanager_routed=True,
        offsite_db_backup_age_hours=2.0,
        offsite_media_backup_age_hours=2.5,
        restore_drill_age_days=4.0,
        disk_used_pct=41.0,
        blue_green_drain_verified=True,
        gate_pass_rate_pct=100.0,
        diff_coverage_pct=91.5,
        flake_rate_pct=0.0,
        rate_limit_fail_closed=True,
        attempt_fencing_enabled=True,
        ux_audit_fixes_verified=True,
        csp_nonce_enforced=True,
    )
    good_cfg_report = audit_production_config(_valid_prod_config())
    high_bar_base = parsed_base.model_copy(update={"target": 98})
    conditional_card = evaluate_readiness_scorecard(
        high_bar_base,
        remediated_evidence,
        config_report=good_cfg_report,
    )
    assert conditional_card.verdict == "CONDITIONAL"

    # 3) Full remediation against target=80 -> GO (>= 85/80, 0 critical blockers, all pillars >= 65)
    go_card = evaluate_readiness_scorecard(
        parsed_base,
        remediated_evidence,
        config_report=good_cfg_report,
    )
    assert go_card.verdict == "GO"
    assert go_card.overall >= 85.0
    assert go_card.critical_blocker_count == 0
    assert all(score >= 65.0 for score in go_card.pillar_scores.values())

    # Optional live G-Drive audit file verification when mounted locally (CI-safe guard):
    if LIVE_AUDIT_JSON.is_file():
        live_base = parse_baseline_audit_json(LIVE_AUDIT_JSON)
        assert live_base.target == 80
        live_no_go = evaluate_readiness_scorecard(live_base, OperationalEvidence())
        assert live_no_go.verdict == "NO_GO"
        live_go = evaluate_readiness_scorecard(
            live_base,
            remediated_evidence,
            config_report=good_cfg_report,
        )
        assert live_go.verdict == "GO"
        assert live_go.overall >= 85.0


def test_symlink_guards_hmac_receipt_tamper_and_sqlite_wal_tenant_isolation(
    tmp_path: Path,
) -> None:
    real_json = tmp_path / "real-audit.json"
    real_json.write_text(
        json.dumps(
            {
                "target": 80,
                "pillars": {
                    "observability": 80,
                    "deploy": 80,
                    "tests": 80,
                    "security": 80,
                    "reliability": 80,
                    "performance": 80,
                    "data": 80,
                    "ux": 80,
                },
            }
        ),
        encoding="utf-8",
    )
    sym_json = tmp_path / "sym-audit.json"
    sym_json.symlink_to(real_json)
    with pytest.raises(ProdPreflightValidationError) as exc_sym_json:
        parse_baseline_audit_json(sym_json)
    assert exc_sym_json.value.status_code == 422

    store_secret = secrets.token_urlsafe(32)
    real_db = tmp_path / "real.sqlite3"
    real_db.write_bytes(b"")
    sym_db = tmp_path / "sym.sqlite3"
    sym_db.symlink_to(real_db)
    with pytest.raises(ProdPreflightValidationError) as exc_sym_db:
        ProdPreflightStore(sym_db, signing_secret=store_secret)
    assert exc_sym_db.value.status_code == 422

    db_path = tmp_path / "preflight.sqlite3"
    store = ProdPreflightStore(db_path, signing_secret=store_secret)
    assert store.wal_mode() == "wal"

    canary_secret = f"SECRET-NEVER-STORED-{secrets.token_urlsafe(36)}"
    cfg_report = audit_production_config(_valid_prod_config(secret_override=canary_secret))
    base = parse_baseline_audit_json(real_json)
    evidence = OperationalEvidence(
        alertmanager_routed=True,
        offsite_db_backup_age_hours=1.0,
        offsite_media_backup_age_hours=1.5,
        restore_drill_age_days=3.0,
        disk_used_pct=38.0,
        blue_green_drain_verified=True,
        gate_pass_rate_pct=100.0,
        diff_coverage_pct=94.0,
        flake_rate_pct=0.0,
        rate_limit_fail_closed=True,
        attempt_fencing_enabled=True,
        ux_audit_fixes_verified=True,
        csp_nonce_enforced=True,
    )
    scorecard = evaluate_readiness_scorecard(base, evidence, config_report=cfg_report)
    receipt = build_signed_preflight_receipt(
        tenant_id="tenant-alpha",
        commit_sha="6ba1e601e175b09d43fc149d5f49b7caff0047ff",
        signing_secret=store_secret,
        scorecard=scorecard,
        config_report=cfg_report,
    )
    assert receipt.verdict == "GO"
    assert verify_preflight_receipt(receipt, signing_secret=store_secret) is True

    # Tampered receipt or wrong signing key -> 422 ProdPreflightValidationError:
    tampered_receipt = receipt.model_copy(update={"verdict": "NO_GO"})
    with pytest.raises(ProdPreflightValidationError) as exc_tamp:
        verify_preflight_receipt(tampered_receipt, signing_secret=store_secret)
    assert exc_tamp.value.status_code == 422

    with pytest.raises(ProdPreflightValidationError) as exc_wrong_key:
        verify_preflight_receipt(receipt, signing_secret=secrets.token_urlsafe(32))
    assert exc_wrong_key.value.status_code == 422

    store.save_receipt(receipt)
    loaded = store.get_receipt(receipt.receipt_id, tenant_id="tenant-alpha")
    assert loaded.verdict == "GO"
    assert len(store.list_receipts(tenant_id="tenant-alpha")) == 1
    assert store.list_receipts(tenant_id="tenant-beta") == []

    # Verify raw SQLite database never stores canary_secret:
    with sqlite3.connect(db_path) as raw_conn:
        raw_dump = "\n".join(raw_conn.iterdump())
    assert canary_secret not in raw_dump
    assert "SECRET-NEVER-STORED-" not in raw_dump

    # Cross-tenant 404 isolation:
    with pytest.raises(ProdPreflightNotFoundError) as exc_cross_get:
        store.get_receipt(receipt.receipt_id, tenant_id="tenant-beta")
    assert exc_cross_get.value.status_code == 404

    with pytest.raises(ProdPreflightNotFoundError) as exc_cross_del:
        store.delete_receipt(receipt.receipt_id, tenant_id="tenant-beta")
    assert exc_cross_del.value.status_code == 404

    # On-disk tamper detection on get_receipt -> 422:
    with sqlite3.connect(db_path) as raw_conn:
        row = raw_conn.execute(
            "SELECT payload_json FROM prod_preflight_receipts WHERE receipt_id = ?",
            (receipt.receipt_id,),
        ).fetchone()
        obj = json.loads(row[0])
        obj["verdict"] = "NO_GO"
        raw_conn.execute(
            "UPDATE prod_preflight_receipts SET payload_json = ? WHERE receipt_id = ?",
            (json.dumps(obj), receipt.receipt_id),
        )
    with pytest.raises(ProdPreflightValidationError) as exc_db_tamper:
        store.get_receipt(receipt.receipt_id, tenant_id="tenant-alpha")
    assert exc_db_tamper.value.status_code == 422

    store.delete_receipt(receipt.receipt_id, tenant_id="tenant-alpha")
    with pytest.raises(ProdPreflightNotFoundError):
        store.get_receipt(receipt.receipt_id, tenant_id="tenant-alpha")


def test_ast_import_boundary_and_static_prefix_hygiene() -> None:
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

    forbidden_tokens = (
        "".join(("V", "S_")),
        "".join(("s", "k-")),
        "".join(("gh", "p_")),
        "".join(("AK", "IA")),
        "".join(("s", "k_live_")),
        "".join(("s", "k_test_")),
        "".join(("wh", "sec_")),
    )
    for path in (MODULE_PATH, TEST_PATH):
        text = path.read_text(encoding="utf-8")
        for tok in forbidden_tokens:
            assert tok not in text, f"Static token {tok!r} leaked in {path.name}"
