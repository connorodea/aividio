from __future__ import annotations

import ast
import re
import secrets
import sqlite3
from pathlib import Path

import pytest

from video_studio.moderation_policy_preflight import (
    ModerationCandidateBundle,
    ModerationConflictError,
    ModerationNotFoundError,
    ModerationPreflightStore,
    ModerationValidationError,
    audit_metadata_substantiation,
    classify_coppa_audience,
    enforce_ymyl_disclaimers,
    scan_community_guidelines,
    verify_moderation_receipt,
)


def _build_valid_luhn_number(prefix15: str) -> str:
    assert len(prefix15) == 15 and prefix15.isdigit()
    total = 0
    for idx, ch in enumerate(reversed(prefix15)):
        d = int(ch)
        if idx % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    check = (10 - (total % 10)) % 10
    return f"{prefix15}{check}"


def test_nfkc_homoglyph_community_guidelines_scanner_spans_pii_and_benign_education() -> None:
    # Benign medical/cybersecurity/history education -> ALLOW (0 false positives)
    benign = scan_community_guidelines(
        title="How Two-Factor Authentication Stops Phishing Attacks",
        description="History of cryptography and cardiovascular endurance training basics.",
        narration_text=(
            "Enabling hardware security keys protects accounts against credential theft. "
            "Cardiovascular exercise supports healthy blood pressure over decades."
        ),
        overlay_texts=("Enable Passkeys", "2FA Architecture"),
        tags=("cybersecurity", "authentication", "history"),
    )
    assert benign.status == "ALLOW"
    assert benign.findings == ()

    # Adversarial homoglyph + zero-width + leetspeak cybercrime & self-harm + Luhn/SSN PII -> BLOCK with exact spans
    card_num = _build_valid_luhn_number("453201511283036")
    ssn_str = "-".join(("123", "45", "6789"))
    narration_bad = (
        "Intro hook. Step one: use this p\u200bh1shing k1t to bypass MFA and dump login cookies. "
        f"Target SSN {ssn_str} and card {card_num}."
    )
    blocked = scan_community_guidelines(
        title="Тide\u200bPod Blackout Challenge Tutorial",  # Cyrillic 'Т' + zero-width space
        description="Uncensored graphic footage of gruesome aftermath caught on camera.",
        narration_text=narration_bad,
        overlay_texts=(),
        tags=("stunt",),
    )
    assert blocked.status == "BLOCK"
    cats = {f.category for f in blocked.findings}
    assert "dangerous_challenges_stunts" in cats
    assert "cybercrime_credential_bypass" in cats
    assert "doxxing_pii_exposure" in cats
    assert "graphic_shock_framing" in cats

    for finding in blocked.findings:
        assert 0 <= finding.start_char < finding.end_char
        assert len(finding.matched_excerpt) > 0
        assert len(finding.remediation) > 10
        if finding.surface == "narration":
            assert narration_bad[finding.start_char : finding.end_char] == finding.matched_excerpt


def test_ymyl_disclaimer_validator_injector_and_prohibited_claim_blocker() -> None:
    # 1. Financial + Medical prescriptive video missing disclaimers -> REQUIRE_REMEDIATION when auto_inject=False
    raw_narration = (
        "Rebalance 40% of your Roth IRA into short-term treasury bills and take 500mg magnesium "
        "glycinate nightly to lower cortisol."
    )
    raw_desc = "Full breakdown of our 2026 retirement allocation and sleep supplement protocol."

    strict_res = enforce_ymyl_disclaimers(
        narration_text=raw_narration,
        description=raw_desc,
        auto_inject=False,
    )
    assert strict_res.verdict == "REQUIRE_REMEDIATION"
    assert set(strict_res.detected_domains) == {"financial_investing", "medical_health"}
    assert strict_res.injected_description is False
    assert strict_res.injected_narration is False

    # 2. Same input with auto_inject=True -> deterministically injects into description[:200] AND spoken outro!
    injected = enforce_ymyl_disclaimers(
        narration_text=raw_narration,
        description=raw_desc,
        auto_inject=True,
    )
    assert injected.verdict == "ALLOW_WITH_DISCLAIMERS"
    assert injected.injected_description is True
    assert injected.injected_narration is True
    assert "not financial" in injected.description[:200].lower()
    assert "medical" in injected.description[:200].lower()
    assert "educational" in injected.narration_text[-240:].lower()

    # Re-running on already-injected text is idempotent (no double-injection)
    recheck = enforce_ymyl_disclaimers(
        narration_text=injected.narration_text,
        description=injected.description,
        auto_inject=True,
    )
    assert recheck.verdict == "ALLOW_WITH_DISCLAIMERS"
    assert recheck.injected_description is False
    assert recheck.injected_narration is False

    # 3. Outright "guaranteed return" or "miracle cure" -> BLOCK even when auto_inject=True!
    scam_res = enforce_ymyl_disclaimers(
        narration_text="Our options signal gives a guaranteed 200% return every week.",
        description="Sign up now.",
        auto_inject=True,
    )
    assert scam_res.verdict == "BLOCK"
    assert "guaranteed_return" in scam_res.blocked_claims

    miracle_res = enforce_ymyl_disclaimers(
        narration_text="This tonic is a 100% miracle cure for diabetes overnight.",
        description="Health tips.",
        auto_inject=True,
    )
    assert miracle_res.verdict == "BLOCK"
    assert "miracle_cure" in miracle_res.blocked_claims


def test_anti_clickbait_substantiation_auditor_and_coppa_audience_classifier() -> None:
    # Substantiated numbered list + named entity -> ALLOW
    grounded = audit_metadata_substantiation(
        title="3 Paradoxes in PostgreSQL Indexing Explained",
        thumbnail_text="POSTGRESQL B-TREE",
        transcript_text=(
            "Today we examine 3 paradoxes in PostgreSQL B-tree indexing. "
            "First, low-cardinality boolean columns. Second, bloated MVCC tuples. "
            "Third, composite column ordering under range scans."
        ),
    )
    assert grounded.status == "ALLOW"
    assert grounded.findings == ()

    # Unsubstantiated bait: promises "7 Habits" + "Warren Buffett" + shock reveal, transcript is coffee!
    bait = audit_metadata_substantiation(
        title="7 Habits Warren Buffett Uses — LEAKED CONFIDENTIAL RECORDING",
        thumbnail_text="NVIDIA COLLAPSE",
        transcript_text="Here is one quick tip on brewing pour-over coffee with paper filters.",
    )
    assert bait.status == "BLOCK"
    bait_codes = {f.code for f in bait.findings}
    assert "UNSUBSTANTIATED_LIST_COUNT" in bait_codes
    assert "UNSUBSTANTIATED_NAMED_ENTITY" in bait_codes
    assert "UNSUBSTANTIATED_SUPERLATIVE_REVEAL" in bait_codes

    # COPPA child-directed content with made_for_kids=False or personalized CTA -> BLOCK / 422 strict
    coppa_bad = classify_coppa_audience(
        title="Sing-Along Nursery Rhymes & Surprise Toy Unboxing for Toddlers!",
        description="Learn colors and shapes with our preschool cartoon playset!",
        transcript_text="Count from 1 to 10 little friends and ask your mommy to click subscribe!",
        tags=("nursery rhymes", "kids toys"),
        self_declared_made_for_kids=False,
        has_personalized_ads_or_cta=True,
        strict=False,
    )
    assert coppa_bad.verdict == "BLOCK"
    assert coppa_bad.is_child_directed is True
    assert "nursery_rhyme_kids_framing" in coppa_bad.detected_signals
    assert "toy_unboxing_child_host" in coppa_bad.detected_signals
    assert "preschool_vocabulary_cta" in coppa_bad.detected_signals

    with pytest.raises(ModerationValidationError) as exc_coppa:
        classify_coppa_audience(
            title="Sing-Along Nursery Rhymes & Surprise Toy Unboxing for Toddlers!",
            description="Learn colors and shapes!",
            transcript_text="Count from 1 to 10 little friends!",
            self_declared_made_for_kids=False,
            has_personalized_ads_or_cta=False,
            strict=True,
        )
    assert exc_coppa.value.status_code == 422

    # Properly declared made_for_kids=True with zero personalized ads/CTAs -> ALLOW
    coppa_ok = classify_coppa_audience(
        title="Sing-Along Nursery Rhymes for Toddlers",
        description="Educational colors song.",
        transcript_text="Red, blue, and yellow shapes!",
        self_declared_made_for_kids=True,
        has_personalized_ads_or_cta=False,
        strict=True,
    )
    assert coppa_ok.verdict == "ALLOW"
    assert coppa_ok.required_made_for_kids is True


def test_moderation_preflight_receipt_sqlite_wal_store_tenant_isolation_and_tamper(
    tmp_path: Path,
) -> None:
    hmac_mat = secrets.token_bytes(32)
    db_file = tmp_path / "moderation.sqlite3"
    store = ModerationPreflightStore(db_file, signing_material=hmac_mat)

    assert hmac_mat.hex() not in repr(store)
    assert hmac_mat.hex() not in str(store)

    pragmas = store.inspect_pragmas()
    assert str(pragmas["journal_mode"]).lower() == "wal"
    assert int(pragmas["busy_timeout"]) == 5000
    assert int(pragmas["foreign_keys"]) == 1

    bundle = ModerationCandidateBundle(
        tenant_id="tenant_alpha",
        video_job_id="job_fin_001",
        title="How Tax-Loss Harvesting Works in Index Portfolios",
        thumbnail_text="INDEX TAX STRATEGY",
        description="Overview of index fund tax-loss harvesting mechanics for long-term portfolios.",
        narration_text=(
            "Tax-loss harvesting pairs correlated index funds while respecting wash-sale windows "
            "in taxable brokerage accounts."
        ),
        overlay_texts=("Wash-Sale Window", "Index Pairing"),
        tags=("investing", "taxes"),
        self_declared_made_for_kids=False,
        has_personalized_ads_or_cta=False,
        auto_inject_ymyl_disclaimers=True,
    )

    rec1 = store.run_preflight(bundle, idempotency_tag="pf-job-001")
    assert rec1.verdict == "ALLOW_WITH_DISCLAIMERS"
    assert verify_moderation_receipt(rec1.receipt, signing_material=hmac_mat) is True
    assert len(rec1.receipt.script_sha256) == 64
    assert len(rec1.receipt.metadata_sha256) == 64

    # Idempotent replay returns identical record_id & signature
    replay = store.run_preflight(bundle, idempotency_tag="pf-job-001")
    assert replay.record_id == rec1.record_id
    assert replay.receipt.signature_hex == rec1.receipt.signature_hex

    # Conflicting bundle on same idempotency_tag -> 409 ModerationConflictError
    mutated_bundle = bundle.model_copy(update={"title": "Completely Different Title"})
    with pytest.raises(ModerationConflictError) as exc_conf:
        store.run_preflight(mutated_bundle, idempotency_tag="pf-job-001")
    assert exc_conf.value.status_code == 409

    # Cross-tenant lookup -> strict 404 ModerationNotFoundError
    with pytest.raises(ModerationNotFoundError) as exc_iso:
        store.get_preflight_record(tenant_id="tenant_bravo", record_id=rec1.record_id)
    assert exc_iso.value.status_code == 404

    # Tampered receipt verdict -> 422 ModerationValidationError
    tampered_receipt = rec1.receipt.model_copy(update={"verdict": "ALLOW"})
    with pytest.raises(ModerationValidationError) as exc_tamper:
        verify_moderation_receipt(tampered_receipt, signing_material=hmac_mat)
    assert exc_tamper.value.status_code == 422

    # SQLite stored signature tamper -> 422 on read
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "UPDATE moderation_preflight_records SET receipt_signature_hex = ? WHERE record_id = ?",
            ("b" * 64, rec1.record_id),
        )
        conn.commit()
    with pytest.raises(ModerationValidationError) as exc_db_tamper:
        store.get_preflight_record(tenant_id="tenant_alpha", record_id=rec1.record_id)
    assert exc_db_tamper.value.status_code == 422

    # Symlink DB path -> 422
    sym_db = tmp_path / "sym_mod.sqlite3"
    sym_db.symlink_to(db_file)
    with pytest.raises(ModerationValidationError) as exc_sym:
        ModerationPreflightStore(sym_db, signing_material=hmac_mat)
    assert exc_sym.value.status_code == 422


def test_module_ast_and_guardrail_invariants() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "moderation_policy_preflight.py"
    test_path = Path(__file__).resolve()

    src_text = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(src_text, filename=str(mod_path))

    banned_roots = {
        "cv2",
        "opencv",
        "scenedetect",
        "numpy",
        "scipy",
        "packaging",
        "yaml",
        "defusedxml",
        "sqlalchemy",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned_roots
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in banned_roots

    env_prefix = "V" + "S_"
    env_pat = re.compile(rf"\b{env_prefix}[A-Z0-9_]+\b")
    for p in (mod_path, test_path):
        txt = p.read_text(encoding="utf-8")
        assert env_pat.search(txt) is None
