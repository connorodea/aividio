from __future__ import annotations

import ast
import hashlib
import os
import random
import re
import secrets
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

from video_studio.thumbnail_ab_bandit import (
    ArmDefinition,
    ArmMetrics,
    ArmObservationDelta,
    ThumbnailBanditNotFoundError,
    ThumbnailBanditStore,
    ThumbnailBanditValidationError,
    allocate_bandit_traffic,
    compute_arm_posterior_summary,
    evaluate_ab_experiment,
    verify_bandit_receipt,
)


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def test_arm_validation_wilson_ci_and_clickbait_trap_disqualifier() -> None:
    # Reject HTML brackets in title, >100-char title, clicks > impressions, engaged_views > clicks -> 422
    with pytest.raises(ThumbnailBanditValidationError) as html_exc:
        ArmMetrics(
            arm_id="arm-bad-html",
            title="Shocking <script> Secret",
            thumbnail_sha256=_sha("t1"),
            impressions=1000,
            clicks=100,
            engaged_views=80,
            total_watch_time_s=2400.0,
            video_duration_s=60.0,
        )
    assert html_exc.value.status_code == 422

    with pytest.raises(ThumbnailBanditValidationError):
        ArmMetrics(
            arm_id="arm-long",
            title="X" * 101,
            thumbnail_sha256=_sha("t2"),
            impressions=1000,
            clicks=100,
            engaged_views=80,
            total_watch_time_s=2400.0,
            video_duration_s=60.0,
        )

    with pytest.raises(ThumbnailBanditValidationError):
        ArmMetrics(
            arm_id="arm-inv",
            title="Valid Title",
            thumbnail_sha256=_sha("t3"),
            impressions=500,
            clicks=600,
            engaged_views=100,
            total_watch_time_s=1200.0,
            video_duration_s=60.0,
        )

    with pytest.raises(ThumbnailBanditValidationError):
        ArmMetrics(
            arm_id="arm-eng-inv",
            title="Valid Title Two",
            thumbnail_sha256=_sha("t4"),
            impressions=500,
            clicks=100,
            engaged_views=120,
            total_watch_time_s=1200.0,
            video_duration_s=60.0,
        )

    # Clickbait arm: huge raw CTR (15.0% = 300/2000), awful retention (18.0% < 35.0% floor at 300 >= 50 clicks)
    clickbait_arm = ArmMetrics(
        arm_id="arm-clickbait",
        title="YOU WONT BELIEVE WHAT HAPPENED AT 0:03",
        thumbnail_sha256=_sha("thumb-bait"),
        impressions=2_000,
        clicks=300,
        engaged_views=40,
        total_watch_time_s=300 * 60.0 * 0.18,  # 18% avg view duration
        video_duration_s=60.0,
    )
    bait_summary = compute_arm_posterior_summary(clickbait_arm)
    assert bait_summary.raw_ctr == pytest.approx(0.15)
    assert bait_summary.wilson_95_low < 0.15 < bait_summary.wilson_95_high
    assert bait_summary.avg_retention_pct == pytest.approx(18.0)
    assert bait_summary.clickbait_disqualified is True

    # Honest high-retention arm: 9.5% CTR (190/2000), 68% avg retention, 155 engaged views
    honest_arm = ArmMetrics(
        arm_id="arm-honest",
        title="How 3-Phase Audio Ducking Saves Shorts Retention",
        thumbnail_sha256=_sha("thumb-honest"),
        impressions=2_000,
        clicks=190,
        engaged_views=155,
        total_watch_time_s=190 * 60.0 * 0.68,
        video_duration_s=60.0,
    )
    honest_summary = compute_arm_posterior_summary(honest_arm)
    assert honest_summary.clickbait_disqualified is False
    assert honest_summary.avg_retention_pct == pytest.approx(68.0)
    assert honest_summary.wt_per_1k_impressions_s == pytest.approx((190 * 60.0 * 0.68) / 2.0)


def test_bayesian_stopping_rule_clickbait_protection_and_10000_bps_allocator() -> None:
    global_rng_before = random.getstate()

    # 3-arm test:
    # - arm-bait: 16% raw CTR but 20% retention -> DISQUALIFIED (0 bps, never wins!)
    # - arm-control: 4.5% qualified CTR (90 / 2000), 58% retention
    # - arm-challenger: 8.5% qualified CTR (170 / 2000), 64% retention -> clear Bayesian winner!
    arms = [
        ArmMetrics(
            arm_id="arm-bait",
            title="FAKE RED ARROW CLICKBAIT",
            thumbnail_sha256=_sha("b1"),
            impressions=2_000,
            clicks=320,
            engaged_views=50,
            total_watch_time_s=320 * 60.0 * 0.20,
            video_duration_s=60.0,
        ),
        ArmMetrics(
            arm_id="arm-control",
            title="Baseline Studio Lighting Walkthrough",
            thumbnail_sha256=_sha("b2"),
            impressions=2_000,
            clicks=110,
            engaged_views=90,
            total_watch_time_s=110 * 60.0 * 0.58,
            video_duration_s=60.0,
        ),
        ArmMetrics(
            arm_id="arm-challenger",
            title="3 Lighting Mistakes Killing Your Hook Rate",
            thumbnail_sha256=_sha("b3"),
            impressions=2_000,
            clicks=195,
            engaged_views=170,
            total_watch_time_s=195 * 60.0 * 0.64,
            video_duration_s=60.0,
        ),
    ]

    ev1 = evaluate_ab_experiment(arms, seed=20261111, draws=10_000)
    ev2 = evaluate_ab_experiment(arms, seed=20261111, draws=10_000)
    # Deterministic with identical seed and zero global RNG state mutation
    assert random.getstate() == global_rng_before
    assert ev1 == ev2

    assert ev1.status == "WINNER_DECLARED"
    assert ev1.winner_arm_id == "arm-challenger"
    assert ev1.traffic_allocation_bps["arm-bait"] == 0
    assert ev1.traffic_allocation_bps["arm-control"] >= 500
    assert ev1.traffic_allocation_bps["arm-challenger"] > ev1.traffic_allocation_bps["arm-control"]
    assert sum(ev1.traffic_allocation_bps.values()) == 10_000

    # Early experiment (< min_impressions_per_arm=500) stays RUNNING with balanced exploration >= 500 bps
    early_arms = [
        ArmMetrics(
            arm_id="a1",
            title="Option A",
            thumbnail_sha256=_sha("ea1"),
            impressions=200,
            clicks=20,
            engaged_views=15,
            total_watch_time_s=20 * 60.0 * 0.60,
            video_duration_s=60.0,
        ),
        ArmMetrics(
            arm_id="a2",
            title="Option B",
            thumbnail_sha256=_sha("ea2"),
            impressions=200,
            clicks=25,
            engaged_views=19,
            total_watch_time_s=25 * 60.0 * 0.62,
            video_duration_s=60.0,
        ),
    ]
    ev_early = evaluate_ab_experiment(early_arms, seed=7, draws=5_000)
    assert ev_early.status == "RUNNING"
    assert ev_early.winner_arm_id is None
    assert sum(ev_early.traffic_allocation_bps.values()) == 10_000
    assert all(bps >= 500 for bps in ev_early.traffic_allocation_bps.values())

    # Budget exhausted with dead-heat arms -> INCONCLUSIVE, picks highest posterior mean eligible fallback
    tie_arms = [
        ArmMetrics(
            arm_id="tie-a",
            title="Close Variant A",
            thumbnail_sha256=_sha("ta"),
            impressions=5_000,
            clicks=350,
            engaged_views=250,
            total_watch_time_s=350 * 60.0 * 0.55,
            video_duration_s=60.0,
        ),
        ArmMetrics(
            arm_id="tie-b",
            title="Close Variant B",
            thumbnail_sha256=_sha("tb"),
            impressions=5_000,
            clicks=355,
            engaged_views=254,
            total_watch_time_s=355 * 60.0 * 0.56,
            video_duration_s=60.0,
        ),
    ]
    ev_inconc = evaluate_ab_experiment(
        tie_arms,
        max_impressions_budget=10_000,
        seed=99,
        draws=5_000,
    )
    assert ev_inconc.status == "INCONCLUSIVE"
    assert ev_inconc.winner_arm_id is None
    assert ev_inconc.recommended_arm_id == "tie-b"

    # All arms failing retention floor -> ALL_ARMS_DISQUALIFIED
    both_bad = [
        ArmMetrics(
            arm_id="bad-1",
            title="Misleading Hook 1",
            thumbnail_sha256=_sha("bad1"),
            impressions=1_000,
            clicks=100,
            engaged_views=10,
            total_watch_time_s=100 * 60.0 * 0.15,
            video_duration_s=60.0,
        ),
        ArmMetrics(
            arm_id="bad-2",
            title="Misleading Hook 2",
            thumbnail_sha256=_sha("bad2"),
            impressions=1_000,
            clicks=120,
            engaged_views=12,
            total_watch_time_s=120 * 60.0 * 0.20,
            video_duration_s=60.0,
        ),
    ]
    ev_disq = evaluate_ab_experiment(both_bad, seed=11, draws=2_000)
    assert ev_disq.status == "ALL_ARMS_DISQUALIFIED"
    assert ev_disq.winner_arm_id is None
    assert ev_disq.traffic_allocation_bps == {"bad-1": 0, "bad-2": 0}
    with pytest.raises(ThumbnailBanditValidationError):
        allocate_bandit_traffic(ev_disq.arms)


def test_idempotent_batch_ingestion_and_signed_receipt_store(tmp_path: Path) -> None:
    secret = secrets.token_urlsafe(32)
    db_path = tmp_path / "bandit.sqlite3"
    store = ThumbnailBanditStore(db_path=db_path, signing_secret=secret)
    assert store.inspect_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }
    assert secret not in repr(store)

    store.create_experiment(
        tenant_id="tenant-alpha",
        experiment_id="exp-vid-84",
        video_id="vid-84",
        video_duration_s=45.0,
        arms=[
            ArmDefinition(arm_id="v1", title="Original Packaging", thumbnail_sha256=_sha("v1")),
            ArmDefinition(arm_id="v2", title="Curiosity Gap Packaging", thumbnail_sha256=_sha("v2")),
        ],
    )

    deltas = [
        ArmObservationDelta(
            arm_id="v1",
            impressions_delta=1_200,
            clicks_delta=72,
            engaged_views_delta=50,
            watch_time_delta_s=72 * 45.0 * 0.55,
        ),
        ArmObservationDelta(
            arm_id="v2",
            impressions_delta=1_200,
            clicks_delta=135,
            engaged_views_delta=112,
            watch_time_delta_s=135 * 45.0 * 0.68,
        ),
    ]

    first = store.record_observation_batch(
        tenant_id="tenant-alpha",
        experiment_id="exp-vid-84",
        batch_id="yt-sync-20261111T18Z",
        arm_deltas=deltas,
    )
    assert first.deduplicated is False

    # Retrying identical YouTube Analytics batch_id is idempotent (zero double counting!)
    retry = store.record_observation_batch(
        tenant_id="tenant-alpha",
        experiment_id="exp-vid-84",
        batch_id="yt-sync-20261111T18Z",
        arm_deltas=deltas,
    )
    assert retry.deduplicated is True

    current_arms = store.get_experiment_arms("tenant-alpha", "exp-vid-84")
    by_id = {a.arm_id: a for a in current_arms}
    assert by_id["v1"].impressions == 1_200
    assert by_id["v2"].engaged_views == 112

    # Conflicting payload under same batch_id rejected with 422
    with pytest.raises(ThumbnailBanditValidationError) as conflict_exc:
        store.record_observation_batch(
            tenant_id="tenant-alpha",
            experiment_id="exp-vid-84",
            batch_id="yt-sync-20261111T18Z",
            arm_deltas=[
                ArmObservationDelta(
                    arm_id="v1",
                    impressions_delta=9999,
                    clicks_delta=90,
                    engaged_views_delta=60,
                    watch_time_delta_s=2000.0,
                )
            ],
        )
    assert conflict_exc.value.status_code == 422

    receipt = store.evaluate_and_save_receipt(
        tenant_id="tenant-alpha",
        experiment_id="exp-vid-84",
        seed=12345,
        draws=10_000,
    )
    assert verify_bandit_receipt(receipt, signing_secret=secret) is True
    assert receipt.status == "WINNER_DECLARED"
    assert receipt.winner_arm_id == "v2"

    loaded = store.get_decision_receipt("tenant-alpha", receipt.receipt_id)
    assert loaded.receipt_id == receipt.receipt_id


def test_tenant_isolation_tamper_symlink_and_ast_hygiene(tmp_path: Path) -> None:
    secret = secrets.token_urlsafe(32)
    db_path = tmp_path / "bandit_iso.sqlite3"
    store = ThumbnailBanditStore(db_path=db_path, signing_secret=secret)
    store.create_experiment(
        tenant_id="tenant-one",
        experiment_id="exp-iso",
        video_id="vid-iso",
        video_duration_s=60.0,
        arms=[
            ArmDefinition(arm_id="a", title="Title A", thumbnail_sha256=_sha("a")),
            ArmDefinition(arm_id="b", title="Title B", thumbnail_sha256=_sha("b")),
        ],
    )
    rec = store.evaluate_and_save_receipt(
        tenant_id="tenant-one",
        experiment_id="exp-iso",
        seed=1,
        draws=2_000,
    )

    # Cross-tenant isolation -> 404 ThumbnailBanditNotFoundError
    with pytest.raises(ThumbnailBanditNotFoundError) as nf_exc:
        store.get_decision_receipt("tenant-two", rec.receipt_id)
    assert nf_exc.value.status_code == 404

    with pytest.raises(ThumbnailBanditNotFoundError):
        store.get_experiment_arms("tenant-two", "exp-iso")

    # Tampered receipt rejected both directly and on SQLite load -> 422
    tampered = rec.model_copy(update={"status": "WINNER_DECLARED", "winner_arm_id": "a"})
    with pytest.raises(ThumbnailBanditValidationError) as tamp_exc:
        verify_bandit_receipt(tampered, signing_secret=secret)
    assert tamp_exc.value.status_code == 422

    with sqlite3.connect(db_path) as raw_conn:
        raw_conn.execute(
            "UPDATE bandit_decision_receipts SET status = 'WINNER_DECLARED' WHERE receipt_id = ?",
            (rec.receipt_id,),
        )
        raw_conn.commit()
    with pytest.raises(ThumbnailBanditValidationError):
        store.get_decision_receipt("tenant-one", rec.receipt_id)

    # Symlink DB rejected with 422; standard OS TemporaryDirectory portable check
    sym_db = tmp_path / "sym_bandit.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(ThumbnailBanditValidationError):
        ThumbnailBanditStore(db_path=sym_db, signing_secret=secret)

    with tempfile.TemporaryDirectory() as std_tmp:
        portable_store = ThumbnailBanditStore(db_path=Path(std_tmp) / "ok.sqlite3", signing_secret=secret)
        assert portable_store.inspect_pragmas()["journal_mode"] == "wal"

    # AST & token hygiene scan across module + test file
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "thumbnail_ab_bandit.py"
    this_path = Path(__file__).resolve()
    allowed_external = {"pydantic", "pytest"}
    banned_roots = {
        "cv2",
        "scenedetect",
        "numpy",
        "scipy",
        "packaging",
        "yaml",
        "defusedxml",
        "sqlalchemy",
    }
    env_token_re = re.compile(r"\b" + "VS" + r"_[A-Z0-9_]+\b")

    for target in (mod_path, this_path):
        src_text = target.read_text(encoding="utf-8")
        assert env_token_re.search(src_text) is None
        tree = ast.parse(src_text, filename=str(target))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots = [node.module.split(".")[0]]
            else:
                continue
            for root in roots:
                assert root not in banned_roots
                if target == mod_path:
                    assert root in sys.stdlib_module_names or root in {"pydantic", "video_studio"}
                else:
                    assert root in sys.stdlib_module_names or root in allowed_external | {"video_studio"}
    assert os.path.exists(mod_path)
