from __future__ import annotations

import ast
import os
import re
import secrets
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

from video_studio.retention_hook_scorer import (
    RetentionSceneInput,
    RetentionScoreNotFoundError,
    RetentionScorerValidationError,
    RetentionScoreStore,
    VisualBeatCue,
    audit_pacing_cadence,
    evaluate_script_retention,
    score_opening_hook,
    score_short_loop_seam,
    verify_retention_receipt,
)


def test_validation_guards_negative_nan_empty_and_non_monotonic_scenes() -> None:
    with pytest.raises(RetentionScorerValidationError) as empty_exc:
        score_opening_hook([])
    assert empty_exc.value.status_code == 422

    with pytest.raises(RetentionScorerValidationError) as neg_exc:
        score_opening_hook(
            [
                RetentionSceneInput(
                    scene_index=0,
                    start_s=-0.5,
                    end_s=2.0,
                    narration_text="You lose half your audience here.",
                )
            ]
        )
    assert neg_exc.value.status_code == 422

    with pytest.raises(RetentionScorerValidationError) as nan_exc:
        score_opening_hook(
            [
                RetentionSceneInput(
                    scene_index=0,
                    start_s=0.0,
                    end_s=float("nan"),
                    narration_text="Broken timestamp scene.",
                )
            ]
        )
    assert nan_exc.value.status_code == 422

    with pytest.raises(RetentionScorerValidationError) as overlap_exc:
        audit_pacing_cadence(
            [
                RetentionSceneInput(
                    scene_index=0,
                    start_s=0.0,
                    end_s=3.0,
                    narration_text="First scene.",
                ),
                RetentionSceneInput(
                    scene_index=1,
                    start_s=2.5,
                    end_s=5.0,
                    narration_text="Overlapping second scene.",
                ),
            ],
            format_kind="short",
        )
    assert overlap_exc.value.status_code == 422


def test_sluggish_anti_intro_static_short_scores_below_45_needs_rewrite() -> None:
    sluggish_scenes = [
        RetentionSceneInput(
            scene_index=0,
            start_s=0.0,
            end_s=9.5,  # > 4.5s static stretch with zero visual beats
            narration_text=(
                "Hey guys, welcome back to my channel! In today's video my name is Alex "
                "and like and subscribe before we examine the multifaceted epistemological "
                "ramifications of asynchronous post-production parameterization."
            ),
            visual_beats=[],
        ),
        RetentionSceneInput(
            scene_index=1,
            start_s=9.5,
            end_s=15.5,  # > 4.5s static stretch + swipe-away outro
            narration_text=(
                "Furthermore the organizational institutionalization of rendering pipelines "
                "necessitates comprehensive reconfiguration. Thanks for watching, see you next time, bye!"
            ),
            visual_beats=[],
        ),
    ]

    hook = score_opening_hook(sluggish_scenes)
    assert hook.score < 35.0
    assert "hey guys" in hook.matched_anti_intro_phrases
    assert "welcome back" in hook.matched_anti_intro_phrases
    assert hook.has_early_visual_interrupt is False

    pacing = audit_pacing_cadence(sluggish_scenes, format_kind="short")
    assert len(pacing.dead_air_findings) >= 2
    assert pacing.flesch_kincaid_grade > 10.0

    seam = score_short_loop_seam(
        sluggish_scenes,
        format_kind="short",
        clip_total_duration_s=16.20,  # 700ms > 150ms trailing silence
    )
    assert seam.score < 35.0
    assert seam.trailing_silence_s == pytest.approx(0.70, abs=1e-6)
    assert seam.matched_hard_outros

    report = evaluate_script_retention(
        sluggish_scenes,
        format_kind="short",
        clip_total_duration_s=16.20,
        min_overall_score=75.0,
    )
    assert report.overall_score < 45.0
    assert report.verdict == "NEEDS_REWRITE"
    categories = {p.category for p in report.prescriptions}
    assert {"hook", "pacing", "readability", "loop_seam"}.issubset(categories)


def test_viral_paradox_paced_loop_bridged_short_scores_above_85_pass() -> None:
    viral_scenes = [
        RetentionSceneInput(
            scene_index=0,
            start_s=0.0,
            end_s=2.8,
            narration_text="Stop burning 80% of your budget on slow intros.",
            visual_beats=[
                VisualBeatCue(timestamp_s=0.65, kind="zoom", label="punch-in"),
                VisualBeatCue(timestamp_s=1.75, kind="graphic", label="budget-meter"),
            ],
        ),
        RetentionSceneInput(
            scene_index=1,
            start_s=2.8,
            end_s=5.9,
            narration_text="You keep viewers glued when every shot moves fast.",
            visual_beats=[
                VisualBeatCue(timestamp_s=4.20, kind="broll", label="timeline-cut"),
            ],
        ),
        RetentionSceneInput(
            scene_index=2,
            start_s=5.9,
            end_s=8.9,
            narration_text="Bridge your last beat straight to frame one, and that's why",
            visual_beats=[
                VisualBeatCue(timestamp_s=7.30, kind="caption_pop", label="loop-cue"),
            ],
        ),
    ]

    report = evaluate_script_retention(
        viral_scenes,
        format_kind="short",
        clip_total_duration_s=8.98,  # 80ms <= 150ms seamless replay gap
        min_overall_score=75.0,
    )
    assert report.overall_score >= 85.0
    assert report.verdict == "PASS"
    assert report.hook.has_early_visual_interrupt is True
    assert 2.2 <= report.hook.opening_words_per_sec <= 3.8
    assert report.pacing.dead_air_findings == []
    assert report.pacing.flesch_kincaid_grade <= 8.0
    assert report.loop_seam.has_open_connector is True
    assert report.loop_seam.trailing_silence_s <= 0.150

    # Longform pacing threshold allows > 4.5s up to 12.0s without false dead-air alarm,
    # while flagging > 12.0s static stretches.
    longform_scenes = [
        RetentionSceneInput(
            scene_index=0,
            start_s=0.0,
            end_s=9.0,  # <= 12.0s allowed in longform
            narration_text="Why do 95% of studio renders stall right before delivery?",
            visual_beats=[VisualBeatCue(timestamp_s=1.1, kind="cut")],
        ),
        RetentionSceneInput(
            scene_index=1,
            start_s=9.0,
            end_s=24.0,  # 15.0s > 12.0s static stretch in longform -> flagged!
            narration_text="Let us walk step by step through the queue bottleneck.",
            visual_beats=[],
        ),
    ]
    lf_pacing = audit_pacing_cadence(longform_scenes, format_kind="longform")
    assert len(lf_pacing.dead_air_findings) == 1
    assert lf_pacing.dead_air_findings[0].scene_index == 1


def test_sqlite_wal_store_hmac_tamper_tenant_isolation_and_ast_hygiene(tmp_path: Path) -> None:
    db_path = tmp_path / "retention_scores.sqlite3"
    signing_secret = secrets.token_urlsafe(32)
    store = RetentionScoreStore(db_path=db_path, signing_secret=signing_secret)
    assert store.inspect_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }
    assert signing_secret not in repr(store)

    scenes = [
        RetentionSceneInput(
            scene_index=0,
            start_s=0.0,
            end_s=2.7,
            narration_text="Never ship a Best Buy product clip without a 1 second hook.",
            visual_beats=[VisualBeatCue(timestamp_s=0.8, kind="zoom")],
        ),
        RetentionSceneInput(
            scene_index=1,
            start_s=2.7,
            end_s=5.6,
            narration_text="Cut tight and bridge the end right back, which means",
            visual_beats=[VisualBeatCue(timestamp_s=4.1, kind="broll")],
        ),
    ]
    report = evaluate_script_retention(
        scenes,
        format_kind="short",
        clip_total_duration_s=5.68,
    )
    receipt = store.save_evaluation(
        tenant_id="tenant-alpha",
        project_id="proj-short-50",
        script_id="scr-001",
        report=report,
    )
    assert verify_retention_receipt(receipt, signing_secret=signing_secret) is True

    # Tampered in-memory receipt -> 422
    tampered_receipt = receipt.model_copy(update={"overall_score": 99.9})
    with pytest.raises(RetentionScorerValidationError) as tamp_exc:
        verify_retention_receipt(tampered_receipt, signing_secret=signing_secret)
    assert tamp_exc.value.status_code == 422

    loaded = store.get_receipt("tenant-alpha", receipt.receipt_id)
    assert loaded.receipt_id == receipt.receipt_id
    assert len(store.list_receipts("tenant-alpha")) == 1

    # Cross-tenant isolation -> 404
    with pytest.raises(RetentionScoreNotFoundError) as nf_exc:
        store.get_receipt("tenant-bravo", receipt.receipt_id)
    assert nf_exc.value.status_code == 404

    # Symlink DB rejection -> 422; standard OS TemporaryDirectory portable check
    sym_db = tmp_path / "sym_retention.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(RetentionScorerValidationError) as sym_exc:
        RetentionScoreStore(db_path=sym_db, signing_secret=signing_secret)
    assert sym_exc.value.status_code == 422

    with tempfile.TemporaryDirectory() as std_tmp:
        portable_store = RetentionScoreStore(
            db_path=Path(std_tmp) / "portable.sqlite3",
            signing_secret=signing_secret,
        )
        assert portable_store.inspect_pragmas()["journal_mode"] == "wal"

    # SQLite row tamper -> 422
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE retention_score_receipts SET verdict = 'NEEDS_REWRITE' WHERE receipt_id = ?",
            (receipt.receipt_id,),
        )
        conn.commit()
    with pytest.raises(RetentionScorerValidationError) as db_tamp_exc:
        store.get_receipt("tenant-alpha", receipt.receipt_id)
    assert db_tamp_exc.value.status_code == 422

    # AST & repository hygiene checks
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "retention_hook_scorer.py"
    test_path = Path(__file__).resolve()

    mod_tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
    allowed_roots = set(sys.stdlib_module_names) | {"pydantic"}
    for node in ast.walk(mod_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_roots, f"Disallowed import in retention_hook_scorer.py: {root}"
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            root = node.module.split(".")[0]
            assert root in allowed_roots, f"Disallowed from-import in retention_hook_scorer.py: {root}"

    env_pat = re.compile("V" + "S_[A-Z0-9_]+")
    banned_tokens = [
        "quick" + "lotz",
        "quick" + "bidz",
        "buy" + "lotz",
        "upscaled" + "inc",
        "cpodea" + "5",
        "tech" + "liquidators",
    ]
    secret_prefixes = [
        "sk" + "_live_",
        "sk" + "_test_",
        "wh" + "sec_",
        "gh" + "p_",
        "AK" + "IA",
    ]
    for path in (mod_path, test_path):
        txt = path.read_text(encoding="utf-8")
        assert env_pat.search(txt) is None, f"Forbidden env token in {path.name}"
        low = txt.lower()
        for tok in banned_tokens:
            assert tok not in low, f"Forbidden token in {path.name}"
        for pref in secret_prefixes:
            assert pref not in txt, f"Forbidden static secret prefix in {path.name}"

    evidence_dir = Path("/Volumes/GDriveODEA/lanes/ff-agy-24h/evidence")
    if evidence_dir.is_dir():
        assert os.access(evidence_dir, os.R_OK)
