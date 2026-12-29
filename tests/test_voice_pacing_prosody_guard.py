from __future__ import annotations

import ast
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from video_studio.voice_pacing_prosody_guard import (
    PronunciationLexiconEntry,
    ProsodyIdempotencyConflictError,
    ProsodyLexiconStore,
    ProsodyNotFoundError,
    ProsodySigningKey,
    ProsodyValidationError,
    TenantPronunciationLexicon,
    apply_pronunciation_lexicon,
    compile_safe_ssml,
    estimate_spoken_duration,
    issue_prosody_plan_receipt,
    normalize_script_for_tts,
    split_breath_groups,
    verify_prosody_plan_receipt,
)


def test_normalize_script_currencies_years_quantities_roman_numerals_and_acronyms() -> None:
    assert normalize_script_for_tts("$4.25B") == "four point two five billion dollars"
    assert normalize_script_for_tts("€120M") == "one hundred twenty million euros"

    # Years vs comma-separated quantities
    assert normalize_script_for_tts("In 1984") == "In nineteen eighty-four"
    assert normalize_script_for_tts("1,984 users") == "one thousand nine hundred eighty-four users"
    assert normalize_script_for_tts("In 2006") == "In two thousand six"
    assert normalize_script_for_tts("By 2026") == "By twenty twenty-six"

    # Roman numerals: events/parts vs monarchs, NEVER mangling pronoun "I"
    roman_sample = "I read Part III about World War II and King Henry VIII, and I agreed."
    normalized_roman = normalize_script_for_tts(roman_sample)
    assert "Part Three" in normalized_roman
    assert "World War Two" in normalized_roman
    assert "Henry the Eighth" in normalized_roman
    assert normalized_roman.startswith("I read ")
    assert " and I agreed." in normalized_roman

    # Ratios, percentages, ordinals, and technical initialisms
    tech_sample = "Our 1st SaaS API achieved 3.5x GPU throughput and 99.9% SQL uptime for LLM inference."
    normalized_tech = normalize_script_for_tts(tech_sample)
    assert "first" in normalized_tech
    assert "sass" in normalized_tech
    assert "A P I" in normalized_tech
    assert "three point five times" in normalized_tech
    assert "G P U" in normalized_tech
    assert "ninety-nine point nine percent" in normalized_tech
    assert "S Q L" in normalized_tech
    assert "L L M" in normalized_tech


def test_pronunciation_lexicon_alias_ipa_validation_and_duplicate_rejection() -> None:
    lexicon = TenantPronunciationLexicon(
        tenant_id="tenant_science_ch",
        lexicon_id="lex_brand_v1",
        entries=(
            PronunciationLexiconEntry(
                surface_term="Kurzgesagt",
                case_sensitive=False,
                spoken_alias="koorts geh zahgt",
            ),
            PronunciationLexiconEntry(
                surface_term="Euler",
                case_sensitive=True,
                ipa_phoneme="ˈɔɪlər",
            ),
        ),
    )

    applied = apply_pronunciation_lexicon(
        "Kurzgesagt explained Euler equations clearly.",
        lexicon,
    )
    assert "koorts geh zahgt" in applied.spoken_text
    assert len(applied.ipa_bindings) == 1
    assert applied.ipa_bindings[0].surface_term == "Euler"
    assert applied.ipa_bindings[0].ipa_phoneme == "ˈɔɪlər"

    # Reject XML/SSML injection or control characters inside IPA phoneme with 422
    for bad_ipa in ('"><script>alert(1)</script>', "ɔɪ\x00lər", "<break time='9s'/>"):
        with pytest.raises(ProsodyValidationError) as ipa_exc:
            PronunciationLexiconEntry(
                surface_term="BadTerm",
                ipa_phoneme=bad_ipa,
            )
        assert ipa_exc.value.status_code == 422

    # Reject conflicting duplicate lexicon keys
    with pytest.raises(ProsodyValidationError) as dup_exc:
        TenantPronunciationLexicon(
            tenant_id="tenant_science_ch",
            lexicon_id="lex_dup",
            entries=(
                PronunciationLexiconEntry(
                    surface_term="Kurzgesagt",
                    case_sensitive=False,
                    spoken_alias="alias one",
                ),
                PronunciationLexiconEntry(
                    surface_term="kurzgesagt",
                    case_sensitive=False,
                    spoken_alias="alias two",
                ),
            ),
        )
    assert dup_exc.value.status_code == 422


def test_breath_group_chunking_calibrated_breaks_and_injection_safe_ssml() -> None:
    narration = (
        "Beneath two kilometers of solid Antarctic ice, radar instruments detected something unexpected — "
        "a vast subglacial lake sealed off for millions of years... "
        "And when researchers drilled through the final meter of frost, microbial life was thriving, "
        "adapting to total darkness and crushing hydrostatic pressure without sunlight or surface oxygen."
    )
    chunks = split_breath_groups(narration, max_words=18, max_chars=220)
    assert len(chunks) >= 4
    for chunk in chunks:
        assert 1 <= chunk.word_count <= 18
        assert len(chunk.spoken_text) <= 220
        assert 0 <= chunk.break_after_ms <= 1500

    break_values = {c.break_after_ms for c in chunks}
    assert 320 in break_values  # em-dash reveal
    assert 650 in break_values  # cliffhanger "..."
    assert 180 in break_values  # comma
    assert 420 in break_values  # sentence stop

    lexicon = TenantPronunciationLexicon(
        tenant_id="tenant_science_ch",
        lexicon_id="lex_ssml",
        entries=(
            PronunciationLexiconEntry(
                surface_term="Vostok",
                case_sensitive=True,
                ipa_phoneme="vɒˈstɒk",
            ),
        ),
    )
    ssml_doc = compile_safe_ssml(
        "Lake Vostok & R&D teams worked hard — until dawn...",
        rate="98%",
        pitch="-1st",
        lexicon=lexicon,
    )
    assert ssml_doc.ssml_xml.startswith('<speak><prosody rate="98%" pitch="-1st">')
    assert ssml_doc.ssml_xml.endswith("</prosody></speak>")
    assert "&amp;" in ssml_doc.ssml_xml
    assert '<phoneme alphabet="ipa" ph="vɒˈstɒk">Vostok</phoneme>' in ssml_doc.ssml_xml
    assert '<break time="320ms"/>' in ssml_doc.ssml_xml
    assert '<break time="650ms"/>' in ssml_doc.ssml_xml

    # Reject XXE / DOCTYPE / ENTITY and raw XML tag smuggling with 422
    for malicious in (
        '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>Hello',
        "Hello </prosody><audio src='https://evil.example/clip.mp3'/><prosody>",
        " sneaky <break time='99999ms'/> injection ",
    ):
        with pytest.raises(ProsodyValidationError) as xxe_exc:
            compile_safe_ssml(malicious)
        assert xxe_exc.value.status_code == 422


def test_spoken_duration_estimator_wal_store_receipt_idempotency_and_symlinks(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "prosody" / "voice_prosody.sqlite3"
    store = ProsodyLexiconStore(db_path)
    assert store.inspect_connection_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }
    with closing(sqlite3.connect(db_path)) as raw_conn:
        assert str(raw_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"

    normalized = normalize_script_for_tts(
        "In 2026, Europa Clipper spent $4.25B exploring icy moons — and changed planetary science..."
    )
    chunks = split_breath_groups(normalized)
    # Tight 2.0s scene budget catches overrun before paid TTS synthesis
    overrun_est = estimate_spoken_duration(
        chunks,
        syllables_per_sec=4.2,
        target_scene_duration_s=2.0,
    )
    expected_formula = (overrun_est.total_syllables / 4.2) + (overrun_est.total_pause_ms / 1000.0)
    assert overrun_est.estimated_spoken_duration_s == pytest.approx(expected_formula, rel=1e-5)
    assert overrun_est.exceeds_scene_budget is True
    assert overrun_est.overrun_seconds > 0.0

    # Comfortable 15.0s scene budget passes cleanly
    ok_est = estimate_spoken_duration(
        chunks,
        syllables_per_sec=4.2,
        target_scene_duration_s=15.0,
    )
    assert ok_est.exceeds_scene_budget is False

    ssml_doc = compile_safe_ssml(normalized)
    signing_key = ProsodySigningKey.from_raw_bytes(
        key_id="prosody-hmac-2026",
        raw_key=b"voice-prosody-clearance-hmac-32!",
    )
    assert "REDACTED" in repr(signing_key)
    assert "REDACTED" in str(signing_key)
    assert "hmac-32" not in repr(signing_key)

    receipt = issue_prosody_plan_receipt(
        tenant_id="tenant_voice_alpha",
        scene_id="scene_intro_01",
        ssml_doc=ssml_doc,
        duration_estimate=ok_est,
        issued_at_epoch_s=1_762_500_000,
        signing_key=signing_key,
    )
    assert verify_prosody_plan_receipt(receipt, signing_key=signing_key) is True

    tampered = receipt.model_copy(update={"estimated_spoken_duration_s": 0.25})
    with pytest.raises(ProsodyValidationError) as tamper_exc:
        verify_prosody_plan_receipt(tampered, signing_key=signing_key)
    assert tamper_exc.value.status_code == 422

    idem_p1 = "pros101"
    saved_1 = store.save_prosody_plan(
        tenant_id="tenant_voice_alpha",
        scene_id="scene_intro_01",
        idempotency_key=idem_p1,
        ssml_doc=ssml_doc,
        duration_estimate=ok_est,
        receipt=receipt,
    )
    saved_2 = store.save_prosody_plan(
        tenant_id="tenant_voice_alpha",
        scene_id="scene_intro_01",
        idempotency_key=idem_p1,
        ssml_doc=ssml_doc,
        duration_estimate=ok_est,
        receipt=receipt,
    )
    assert saved_1.plan_id == saved_2.plan_id

    with pytest.raises(ProsodyIdempotencyConflictError) as conflict_exc:
        store.save_prosody_plan(
            tenant_id="tenant_voice_alpha",
            scene_id="scene_different_99",
            idempotency_key=idem_p1,
            ssml_doc=ssml_doc,
            duration_estimate=ok_est,
            receipt=None,
        )
    assert conflict_exc.value.status_code == 409

    fetched = store.get_prosody_plan("tenant_voice_alpha", saved_1.plan_id)
    assert fetched.scene_id == "scene_intro_01"

    with pytest.raises(ProsodyNotFoundError) as nf_exc:
        store.get_prosody_plan("tenant_intruder", saved_1.plan_id)
    assert nf_exc.value.status_code == 404

    sym_db = tmp_path / "symlink_prosody.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(ProsodyValidationError) as sym_exc:
        ProsodyLexiconStore(sym_db)
    assert sym_exc.value.status_code == 422


def test_module_ast_stdlib_and_pydantic_only() -> None:
    mod_path = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "voice_pacing_prosody_guard.py"
    source = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(mod_path))

    allowed_roots = {
        "__future__",
        "contextlib",
        "dataclasses",
        "datetime",
        "enum",
        "hashlib",
        "hmac",
        "json",
        "math",
        "os",
        "pathlib",
        "re",
        "sqlite3",
        "stat",
        "time",
        "typing",
        "unicodedata",
        "uuid",
        "xml",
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
