from __future__ import annotations

import ast
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from video_studio.script_citation_verifier import (
    CitationIdempotencyConflictError,
    CitationRecordNotFoundError,
    GroundedSourceCorpus,
    GroundedSourceDocument,
    ScriptCitationStore,
    ScriptCitationTamperError,
    ScriptCitationValidationError,
    ScriptNarrationSegment,
    SigningKeyMaterial,
    SourcePassage,
    build_source_citation_appendix,
    extract_verifiable_script_claims,
    issue_grounding_clearance_receipt,
    verify_claims_against_sources,
    verify_grounding_clearance_receipt,
)


def _sample_corpus() -> GroundedSourceCorpus:
    return GroundedSourceCorpus(
        tenant_id="tenant_docu_alpha",
        project_id="proj_europa_clipper",
        corpus_id="corpus_nasa_2024",
        sources=(
            GroundedSourceDocument(
                source_id="src_nasa_jpl_2024",
                title="Europa Clipper Mission Fact Sheet and Launch Telemetry",
                short_publisher="NASAJPL",
                url="https://science.nasa.gov/mission/europa-clipper/fact-sheet#overview",
                published_year=2024,
                trust_tier="peer_reviewed_or_primary",
                authors_or_entities=("NASAJPL", "Dr. Laurie Leshin", "Jet Propulsion Laboratory"),
                passages=(
                    SourcePassage(
                        passage_id="p_budget",
                        text=(
                            "Total lifecycle mission cost for Europa Clipper reached $5,200,000,000 "
                            "across development and launch operations, while solar array surface area "
                            "increased by 18% compared with earlier outer-planet concepts."
                        ),
                    ),
                    SourcePassage(
                        passage_id="p_launch_quote",
                        text=(
                            "Europa Clipper launched on October 14, 2024 aboard a Falcon Heavy rocket. "
                            'Dr. Laurie Leshin stated, "Europa Clipper carries the largest planetary '
                            'solar arrays ever flown by NASA to explore an ocean world."'
                        ),
                    ),
                    SourcePassage(
                        passage_id="p_ratio",
                        text=(
                            "Mission telemetry confirmed that 0.42 of total propellant mass was "
                            "allocated to the Mars and Earth flyby trajectory correction maneuvers, "
                            "achieving a 3.5 times payload mass advantage."
                        ),
                    ),
                ),
            ),
            GroundedSourceDocument(
                source_id="src_rumor_blog",
                title="Unverified Space Forum Speculation Post",
                short_publisher="SpaceRumorBlog",
                url="https://spacerumor.example.org/posts/secret-reactor",
                published_year=2024,
                trust_tier="untrusted_blog_rumor",
                authors_or_entities=("AnonPoster",),
                passages=(
                    SourcePassage(
                        passage_id="p_rumor_1",
                        text=(
                            "Anonymous forum posts claim 87% of ice-penetrating radar channels "
                            "failed during acoustic chamber testing."
                        ),
                    ),
                ),
            ),
        ),
    )


def test_extract_verifiable_script_claims_four_classes_and_exact_offsets() -> None:
    seg1 = ScriptNarrationSegment(
        scene_id="scene_01",
        start_sec=12.0,
        duration_sec=14.0,
        narration_text=(
            "On October 14, 2024, NASA launched its flagship probe toward Jupiter. "
            "Total lifecycle investment reached nearly $5.15 billion, while array area increased by 18%. "
            'Dr. Laurie Leshin stated, "Europa Clipper carries the largest planetary '
            'solar arrays ever flown by NASA to explore an ocean world."'
        ),
    )
    seg2 = ScriptNarrationSegment(
        scene_id="scene_02",
        start_sec=26.0,
        duration_sec=10.0,
        narration_text="It became the first mission dedicated solely to studying an icy moon ocean.",
    )

    claims = extract_verifiable_script_claims([seg1, seg2])
    classes = {c.claim_class for c in claims}
    assert classes == {
        "quantitative_statistic",
        "temporal_date_event",
        "direct_attribution_quote",
        "superlative_first_record",
    }

    by_scene = {"scene_01": seg1.narration_text, "scene_02": seg2.narration_text}
    for claim in claims:
        src_text = by_scene[claim.scene_id]
        assert 0 <= claim.char_start < claim.char_end <= len(src_text)
        assert src_text[claim.char_start : claim.char_end] == claim.sentence_text

    quant_claims = [c for c in claims if c.claim_class == "quantitative_statistic"]
    hedged_billions = [c for c in quant_claims if c.canonical_numeric_value == pytest.approx(5_150_000_000.0)]
    assert len(hedged_billions) == 1
    assert hedged_billions[0].is_hedged is True

    pct_claims = [c for c in quant_claims if c.canonical_numeric_value == pytest.approx(0.18)]
    assert len(pct_claims) == 1
    assert pct_claims[0].polarity == "increase"


def test_verify_claims_grounded_hedging_magnitude_swap_polarity_flip_and_quotes() -> None:
    corpus = _sample_corpus()

    # 1. Clean grounded script: hedged ~$5.15B within 2% of $5.2B (0.96% diff), 42% == 0.42 ratio,
    #    3.5x == 3.5 times, exact 18% increase, exact October 14, 2024 date, exact quote & superlative.
    good_segments = [
        ScriptNarrationSegment(
            scene_id="scene_a",
            start_sec=5.0,
            duration_sec=15.0,
            narration_text=(
                "Europa Clipper launched on October 14, 2024 with lifecycle mission cost of nearly $5.15 billion. "
                "Solar array surface area increased by 18%, and 42% of total propellant mass supported flyby "
                "maneuvers for a 3.5x payload mass advantage."
            ),
        ),
        ScriptNarrationSegment(
            scene_id="scene_b",
            start_sec=20.0,
            duration_sec=12.0,
            narration_text=(
                'Dr. Laurie Leshin stated, "Europa Clipper carries the largest planetary '
                'solar arrays ever flown by NASA to explore an ocean world."'
            ),
        ),
    ]
    good_claims = extract_verifiable_script_claims(good_segments)
    good_report = verify_claims_against_sources(
        good_claims,
        corpus,
        min_trust_tier="peer_reviewed_or_primary",
        script_id="script_good_v1",
    )
    assert good_report.gate_action == "ALLOW"
    assert good_report.blocked_claim_count == 0
    assert all(r.verdict == "GROUNDED" for r in good_report.results)

    # 2. Unhedged rounding breach ($5.15B vs $5.2B is 0.96% > 0.5% unhedged rel_tol)
    #    PLUS 10x million-vs-billion swap ($5.2 million vs $5.2 billion)
    #    PLUS polarity flip ("decreased by 18%" vs "increased by 18%").
    contradicted_segments = [
        ScriptNarrationSegment(
            scene_id="scene_bad_num",
            start_sec=0.0,
            duration_sec=12.0,
            narration_text=(
                "Total lifecycle mission cost for Europa Clipper reached $5.2 million, "
                "while solar array surface area decreased by 18%."
            ),
        ),
    ]
    bad_num_claims = extract_verifiable_script_claims(contradicted_segments)
    bad_num_report = verify_claims_against_sources(
        bad_num_claims,
        corpus,
        min_trust_tier="peer_reviewed_or_primary",
        script_id="script_bad_num",
    )
    assert bad_num_report.gate_action == "BLOCK"
    verdicts_by_kind = [r.verdict for r in bad_num_report.results]
    assert verdicts_by_kind == ["CONTRADICTED_BY_SOURCE", "CONTRADICTED_BY_SOURCE"]

    unhedged_breach_claims = extract_verifiable_script_claims(
        [
            ScriptNarrationSegment(
                scene_id="scene_unhedged",
                start_sec=0.0,
                duration_sec=8.0,
                narration_text="Total lifecycle mission cost for Europa Clipper reached $5.15 billion.",
            )
        ]
    )
    unhedged_rep = verify_claims_against_sources(
        unhedged_breach_claims,
        corpus,
        min_trust_tier="peer_reviewed_or_primary",
        script_id="script_unhedged",
    )
    assert unhedged_rep.gate_action == "BLOCK"
    assert unhedged_rep.results[0].verdict == "CONTRADICTED_BY_SOURCE"

    misattrib_claims = extract_verifiable_script_claims(
        [
            ScriptNarrationSegment(
                scene_id="scene_misattrib",
                start_sec=10.0,
                duration_sec=8.0,
                narration_text=(
                    'Dr. Marcus Vance stated, "Europa Clipper carries the largest planetary '
                    'solar arrays ever flown by NASA to explore an ocean world."'
                ),
            )
        ]
    )
    misattrib_rep = verify_claims_against_sources(
        misattrib_claims,
        corpus,
        min_trust_tier="peer_reviewed_or_primary",
        script_id="script_misattrib",
    )
    assert misattrib_rep.gate_action == "BLOCK"
    mis_q = [r for r in misattrib_rep.results if r.claim.claim_class == "direct_attribution_quote"]
    assert len(mis_q) == 1 and mis_q[0].verdict == "UNVERIFIED_QUOTE"
    assert mis_q[0].failure_reason == "misattributed_quote"

    # 3. Fabricated quote + untrusted rumor-only statistic when min_trust_tier="peer_reviewed_or_primary"
    quote_and_rumor_segments = [
        ScriptNarrationSegment(
            scene_id="scene_bad_quote",
            start_sec=30.0,
            duration_sec=10.0,
            narration_text=(
                'Dr. Laurie Leshin stated, "We discovered hydrothermal vents on Europa last week." '
                "Anonymous forum posts report 87% of ice-penetrating radar channels failed during testing."
            ),
        ),
    ]
    qr_claims = extract_verifiable_script_claims(quote_and_rumor_segments)
    qr_report = verify_claims_against_sources(
        qr_claims,
        corpus,
        min_trust_tier="peer_reviewed_or_primary",
        script_id="script_bad_qr",
    )
    assert qr_report.gate_action == "BLOCK"
    quote_res = [r for r in qr_report.results if r.claim.claim_class == "direct_attribution_quote"]
    rumor_res = [r for r in qr_report.results if r.claim.claim_class == "quantitative_statistic"]
    assert len(quote_res) == 1 and quote_res[0].verdict == "UNVERIFIED_QUOTE"
    assert len(rumor_res) == 1 and rumor_res[0].verdict == "UNSUPPORTED_HALLUCINATION"
    assert rumor_res[0].failure_reason == "insufficient_source_trust_tier"


def test_build_source_citation_appendix_footnotes_badges_and_url_security() -> None:
    corpus = _sample_corpus()
    segments = [
        ScriptNarrationSegment(
            scene_id="scene_intro",
            start_sec=75.0,
            duration_sec=15.0,
            narration_text=("Europa Clipper launched on October 14, 2024 with lifecycle mission cost of $5.2 billion."),
        ),
    ]
    claims = extract_verifiable_script_claims(segments)
    report = verify_claims_against_sources(
        claims,
        corpus,
        min_trust_tier="peer_reviewed_or_primary",
        script_id="script_appendix",
    )
    appendix = build_source_citation_appendix(segments, report, corpus)
    assert len(appendix.footnotes) == 1
    fn = appendix.footnotes[0]
    assert fn.footnote_number == 1
    assert fn.first_timestamp_mm_ss == "01:15"
    # Fragment stripped in canonical https URL
    assert fn.canonical_https_url == "https://science.nasa.gov/mission/europa-clipper/fact-sheet"
    assert fn.lower_third_badge == "Source: NASAJPL (2024)"
    assert len(fn.lower_third_badge) <= 45
    assert "Sources & Further Reading:" in appendix.youtube_description_block
    assert "[1] 01:15" in appendix.youtube_description_block

    # Reject javascript:, http://, and loopback URLs with 422
    for bad_url in (
        "javascript:alert(1)",
        "http://science.nasa.gov/insecure",
        "https://127.0.0.1/internal",
        "https://localhost:8443/metadata",
    ):
        with pytest.raises(ScriptCitationValidationError) as exc_info:
            GroundedSourceDocument(
                source_id="src_bad",
                title="Bad URL Doc",
                url=bad_url,
                published_year=2024,
                trust_tier="established_editorial",
                passages=(SourcePassage(passage_id="p1", text="Sample passage text."),),
            )
        assert exc_info.value.status_code == 422


def test_script_citation_store_wal_idempotency_tenant_isolation_receipt_and_symlinks(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "citations" / "grounding.sqlite3"
    store = ScriptCitationStore(db_path)
    pragmas = store.inspect_connection_pragmas()
    assert pragmas == {"journal_mode": "wal", "busy_timeout": 5000, "foreign_keys": 1}

    with closing(sqlite3.connect(db_path)) as raw_conn:
        mode = raw_conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"

    key_mat = SigningKeyMaterial.from_raw_bytes(
        key_id="grounding-hmac-v1",
        raw_key=b"test-grounding-hmac-material-32bytes!!",
    )
    assert "REDACTED" in repr(key_mat)
    assert "REDACTED" in str(key_mat)
    assert "32bytes" not in repr(key_mat)

    corpus = _sample_corpus()
    segments = [
        ScriptNarrationSegment(
            scene_id="scene_store",
            start_sec=18.0,
            duration_sec=10.0,
            narration_text="Solar array surface area increased by 18% during mission design.",
        )
    ]
    claims = extract_verifiable_script_claims(segments)
    report = verify_claims_against_sources(
        claims,
        corpus,
        min_trust_tier="peer_reviewed_or_primary",
        script_id="script_store_01",
    )
    appendix = build_source_citation_appendix(segments, report, corpus)
    receipt = issue_grounding_clearance_receipt(
        tenant_id="tenant_docu_alpha",
        project_id="proj_europa_clipper",
        report=report,
        appendix=appendix,
        signing_key=key_mat,
        issued_at_epoch_s=1_762_000_000,
    )
    assert verify_grounding_clearance_receipt(receipt, signing_key=key_mat) is True

    # Tampered signature or claim count must raise 422 ScriptCitationTamperError
    tampered_receipt = receipt.model_copy(update={"grounded_claim_count": 999})
    with pytest.raises(ScriptCitationTamperError) as tamper_exc:
        verify_grounding_clearance_receipt(tampered_receipt, signing_key=key_mat)
    assert tamper_exc.value.status_code == 422

    idem_ok = "cite100"
    saved_1 = store.save_grounding_evaluation(
        tenant_id="tenant_docu_alpha",
        project_id="proj_europa_clipper",
        idempotency_key=idem_ok,
        report=report,
        appendix=appendix,
        receipt=receipt,
    )
    saved_2 = store.save_grounding_evaluation(
        tenant_id="tenant_docu_alpha",
        project_id="proj_europa_clipper",
        idempotency_key=idem_ok,
        report=report,
        appendix=appendix,
        receipt=receipt,
    )
    assert saved_1.evaluation_id == saved_2.evaluation_id

    # Conflicting payload on same idempotency_key -> 409
    other_report = report.model_copy(update={"script_id": "script_store_different"})
    with pytest.raises(CitationIdempotencyConflictError) as conflict_exc:
        store.save_grounding_evaluation(
            tenant_id="tenant_docu_alpha",
            project_id="proj_europa_clipper",
            idempotency_key=idem_ok,
            report=other_report,
            appendix=appendix,
            receipt=None,
        )
    assert conflict_exc.value.status_code == 409

    # Cross-tenant read -> 404 CitationRecordNotFoundError
    fetched = store.get_grounding_evaluation("tenant_docu_alpha", saved_1.evaluation_id)
    assert fetched.script_id == "script_store_01"
    with pytest.raises(CitationRecordNotFoundError) as not_found_exc:
        store.get_grounding_evaluation("tenant_other_intruder", saved_1.evaluation_id)
    assert not_found_exc.value.status_code == 404

    # Symlink db_path must fail with 422
    symlink_db = tmp_path / "symlink_grounding.sqlite3"
    symlink_db.symlink_to(db_path)
    with pytest.raises(ScriptCitationValidationError) as sym_exc:
        ScriptCitationStore(symlink_db)
    assert sym_exc.value.status_code == 422


def test_module_ast_stdlib_and_pydantic_only() -> None:
    mod_path = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "script_citation_verifier.py"
    source = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(mod_path))

    allowed_roots = {
        "__future__",
        "contextlib",
        "dataclasses",
        "datetime",
        " decimal".strip(),
        "enum",
        "hashlib",
        "hmac",
        "ipaddress",
        "json",
        "math",
        "os",
        "pathlib",
        "re",
        "sqlite3",
        "stat",
        "time",
        "typing",
        "urllib",
        "uuid",
        "pydantic",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_roots, f"Disallowed import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            root = node.module.split(".")[0]
            assert root in allowed_roots, f"Disallowed from-import: {node.module}"
