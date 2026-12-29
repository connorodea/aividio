from __future__ import annotations

import ast
import contextlib
import sqlite3
from pathlib import Path

import pytest

from video_studio.topic_opportunity_scorer import (
    CandidateSlateTopic,
    CatalogVideoRecord,
    CompetitorSerpObservation,
    TopicAlreadyClaimedError,
    TopicOpportunityInput,
    TopicOpportunityStore,
    TopicScorerValidationError,
    TopicSlateConflictError,
    TopicSlateNotFoundError,
    build_ranked_production_slate,
    check_catalog_cannibalization,
    score_topic_opportunity,
    verify_topic_slate_receipt,
)


def _synth_slate_key() -> bytes:
    return "".join(["slate_", "hmac_", "key_", "2026_v1"]).encode("utf-8")


def test_score_topic_opportunity_regimes_outlier_multiplier_and_validation() -> None:
    # 1. rising_breakout + small-channel viral outlier (outlier_ratio >= 3.0) beats mega-channel brand query.
    breakout_small_outlier = score_topic_opportunity(
        TopicOpportunityInput(
            topic_id="top-breakout-01",
            pillar_slug="ai_editing",
            sub_cluster_slug="local_voice_cloning",
            title_hook="Zero-Latency Local Voice Synthesis on Consumer GPUs",
            keywords=("voice synthesis", "local gpu", "audio pipeline"),
            synopsis="How small studios run real-time voice synthesis locally.",
            target_format="longform_16_9",
            weekly_search_interest=(16.0, 18.0, 19.0, 22.0, 48.0, 84.0),
            competitor_serp=(
                CompetitorSerpObservation(video_id="v1", video_views=180_000, channel_median_views=12_000),
                CompetitorSerpObservation(video_id="v2", video_views=95_000, channel_median_views=8_000),
                CompetitorSerpObservation(video_id="v3", video_views=42_000, channel_median_views=6_000),
            ),
            estimated_rpm_usd=14.5,
            format_watch_multiplier=4.0,
            production_cost_usd=20.0,
        )
    )
    assert breakout_small_outlier.trajectory_regime == "rising_breakout"
    assert breakout_small_outlier.z_velocity > 1.75
    assert breakout_small_outlier.ema_slope > 0.12
    assert breakout_small_outlier.competitor_outlier_ratio == pytest.approx(95_000 / 8_000)
    assert breakout_small_outlier.is_small_channel_outlier is True

    mega_channel_query = score_topic_opportunity(
        TopicOpportunityInput(
            topic_id="top-mega-02",
            pillar_slug="camera_news",
            sub_cluster_slug="flagship_keynote",
            title_hook="Official Camera Keynote Recap",
            keywords=("camera keynote", "official recap"),
            synopsis="Recap of mega brand hardware announcement.",
            target_format="longform_16_9",
            weekly_search_interest=(50.0, 51.0, 50.0, 52.0, 51.0, 52.0),
            competitor_serp=(
                CompetitorSerpObservation(video_id="m1", video_views=220_000, channel_median_views=1_500_000),
                CompetitorSerpObservation(video_id="m2", video_views=180_000, channel_median_views=900_000),
                CompetitorSerpObservation(video_id="m3", video_views=90_000, channel_median_views=600_000),
            ),
            estimated_rpm_usd=9.0,
            format_watch_multiplier=2.0,
            production_cost_usd=30.0,
        )
    )
    assert mega_channel_query.trajectory_regime == "evergreen_compounding"
    assert mega_channel_query.competitor_outlier_ratio < 0.30
    assert mega_channel_query.is_small_channel_outlier is False
    assert breakout_small_outlier.opportunity_score > mega_channel_query.opportunity_score

    # 2. Distinguish peaked_fading vs flash_dead_trend.
    peaked = score_topic_opportunity(
        TopicOpportunityInput(
            topic_id="top-peaked-03",
            pillar_slug="codecs",
            sub_cluster_slug="av1_transcode",
            title_hook="Hardware Transcode Benchmarks",
            keywords=("av1", "transcode"),
            synopsis="Gradually fading interest after GPU launch quarter.",
            weekly_search_interest=(42.0, 68.0, 88.0, 74.0, 59.0, 47.0),
            competitor_serp=(
                CompetitorSerpObservation(video_id="p1", video_views=20_000, channel_median_views=10_000),
            ),
            estimated_rpm_usd=10.0,
            format_watch_multiplier=2.5,
            production_cost_usd=15.0,
        )
    )
    assert peaked.trajectory_regime == "peaked_fading"

    flash_dead = score_topic_opportunity(
        TopicOpportunityInput(
            topic_id="top-flash-04",
            pillar_slug="viral_news",
            sub_cluster_slug="one_day_outage",
            title_hook="Cloud Outage Postmortem",
            keywords=("outage", "incident"),
            synopsis="One-week viral spike that collapsed back to baseline.",
            weekly_search_interest=(10.0, 12.0, 96.0, 20.0, 11.0, 9.0),
            competitor_serp=(
                CompetitorSerpObservation(video_id="f1", video_views=15_000, channel_median_views=10_000),
            ),
            estimated_rpm_usd=8.0,
            format_watch_multiplier=1.5,
            production_cost_usd=15.0,
        )
    )
    assert flash_dead.trajectory_regime == "flash_dead_trend"
    assert peaked.opportunity_score > flash_dead.opportunity_score

    # 3. Reject NaN/Inf, negative volumes/RPMs, or empty series with 422 TopicScorerValidationError.
    for bad_kwargs in [
        {"weekly_search_interest": ()},
        {"weekly_search_interest": (10.0, -5.0, 20.0)},
        {"weekly_search_interest": (10.0, float("nan"), 20.0)},
        {"estimated_rpm_usd": -2.0},
        {"estimated_rpm_usd": float("inf")},
        {"competitor_serp": ()},
    ]:
        base = {
            "topic_id": "top-bad",
            "pillar_slug": "p",
            "sub_cluster_slug": "s",
            "title_hook": "Hook",
            "keywords": ("kw",),
            "synopsis": "Synopsis",
            "weekly_search_interest": (20.0, 25.0, 30.0, 35.0),
            "competitor_serp": (CompetitorSerpObservation(video_id="c1", video_views=5000, channel_median_views=1000),),
            "estimated_rpm_usd": 10.0,
            "format_watch_multiplier": 2.0,
            "production_cost_usd": 10.0,
        }
        base.update(bad_kwargs)
        with pytest.raises(TopicScorerValidationError) as exc_val:
            score_topic_opportunity(TopicOpportunityInput(**base))
        assert exc_val.value.status_code == 422


def test_check_catalog_cannibalization_tfidf_shingle_thresholds_and_cooldown() -> None:
    catalog = [
        CatalogVideoRecord(
            video_id="cat-001",
            title_hook="PostgreSQL WAL Tuning for High-Throughput Video Pipelines",
            keywords=("postgresql", "wal tuning", "checkpoint", "video pipeline"),
            synopsis="Deep dive into PostgreSQL write-ahead log checkpoint tuning for studio ingest.",
            published_days_ago=12,
            status="published",
        ),
        CatalogVideoRecord(
            video_id="cat-002",
            title_hook="Color Space Management in ACEScg Workflows",
            keywords=("acescg", "color grading", "gamut mapping"),
            synopsis="Managing wide-gamut cinema camera footage in ACEScg.",
            published_days_ago=240,
            status="published",
        ),
    ]

    # 1. Near-duplicate within cooldown_days -> CANNIBALIZES_EXISTING (blocked=True unless allow_explicit_remake).
    dup_res = check_catalog_cannibalization(
        topic_id="cand-dup",
        title_hook="PostgreSQL WAL Tuning for High-Throughput Video Pipelines",
        keywords=("postgresql", "wal tuning", "checkpoint", "video pipeline"),
        synopsis="Deep dive into PostgreSQL write-ahead log checkpoint tuning for studio ingest.",
        catalog=catalog,
        cooldown_days=90,
    )
    assert dup_res.classification == "CANNIBALIZES_EXISTING"
    assert dup_res.blocked is True
    assert dup_res.effective_similarity > 0.72
    assert dup_res.nearest_catalog_video_id == "cat-001"

    remake_ok = check_catalog_cannibalization(
        topic_id="cand-remake",
        title_hook="PostgreSQL WAL Tuning for High-Throughput Video Pipelines",
        keywords=("postgresql", "wal tuning", "checkpoint", "video pipeline"),
        synopsis="Deep dive into PostgreSQL write-ahead log checkpoint tuning for studio ingest.",
        catalog=catalog,
        cooldown_days=90,
        allow_explicit_remake=True,
    )
    assert remake_ok.classification == "CANNIBALIZES_EXISTING"
    assert remake_ok.blocked is False

    # 2. Moderate topical overlap (0.45..0.72) within cooldown -> SEQUEL_REFRAME_REQUIRED with angle suggestions.
    sequel_res = check_catalog_cannibalization(
        topic_id="cand-sequel",
        title_hook="PostgreSQL Autovacuum and WAL Bloat Debugging for Video Pipelines",
        keywords=("postgresql", "wal tuning", "autovacuum", "replica lag"),
        synopsis="Fixing PostgreSQL write-ahead log bloat and replica lag on studio ingest servers.",
        catalog=catalog,
        cooldown_days=90,
    )
    assert sequel_res.classification == "SEQUEL_REFRAME_REQUIRED"
    assert sequel_res.blocked is False
    assert 0.45 <= sequel_res.effective_similarity <= 0.72
    assert len(sequel_res.distinct_angle_suggestions) >= 2

    # 3. Old video well past cooldown (240d > 90d) decays cleanly, and distinct topics return CLEAR (<0.45).
    clear_res = check_catalog_cannibalization(
        topic_id="cand-clear",
        title_hook="Rust WebAssembly Audio Loudness Metering in Browsers",
        keywords=("rust", "webassembly", "lufs", "webaudio"),
        synopsis="Compiling EBU R128 loudness meters to WebAssembly SIMD.",
        catalog=catalog,
        cooldown_days=90,
    )
    assert clear_res.classification == "CLEAR"
    assert clear_res.blocked is False
    assert clear_res.effective_similarity < 0.45


def test_build_ranked_production_slate_budget_pillar_cap_adjacency_and_evergreen_ratio() -> None:
    def _make_cand(
        tid: str,
        pillar: str,
        sub: str,
        fmt: str,
        series: tuple[float, ...],
        outlier_views: int,
        cost: float,
    ) -> CandidateSlateTopic:
        scored = score_topic_opportunity(
            TopicOpportunityInput(
                topic_id=tid,
                pillar_slug=pillar,
                sub_cluster_slug=sub,
                title_hook=f"Topic {tid}",
                keywords=(pillar, sub),
                synopsis=f"Detailed breakdown for {tid}.",
                target_format=fmt,  # type: ignore[arg-type]
                weekly_search_interest=series,
                competitor_serp=(
                    CompetitorSerpObservation(
                        video_id=f"serp-{tid}",
                        video_views=outlier_views,
                        channel_median_views=5_000,
                    ),
                ),
                estimated_rpm_usd=14.0 if fmt == "longform_16_9" else 4.0,
                format_watch_multiplier=4.0 if fmt == "longform_16_9" else 8.0,
                production_cost_usd=cost,
            )
        )
        return CandidateSlateTopic(scored=scored, production_cost_usd=cost)

    breakout_series = (15.0, 17.0, 18.0, 22.0, 46.0, 82.0)
    evergreen_series = (50.0, 52.0, 54.0, 55.0, 57.0, 60.0)

    pool = [
        # Three high-scoring ai_editing candidates (pillar cap <= 0.40 for K=5 means max 2 from ai_editing!)
        _make_cand("t-ai-1", "ai_editing", "voice_clone", "longform_16_9", breakout_series, 90_000, 30.0),
        _make_cand("t-ai-2", "ai_editing", "voice_clone", "shorts_9_16", breakout_series, 85_000, 15.0),
        _make_cand("t-ai-3", "ai_editing", "auto_captions", "longform_16_9", breakout_series, 80_000, 30.0),
        # Evergreen candidates across storage_infra and audio_mastering pillars
        _make_cand("t-st-1", "storage_infra", "nvme_raid", "longform_16_9", evergreen_series, 65_000, 25.0),
        _make_cand("t-st-2", "storage_infra", "cloud_tiering", "shorts_9_16", evergreen_series, 55_000, 15.0),
        _make_cand("t-au-1", "audio_mastering", "lufs_metering", "longform_16_9", evergreen_series, 60_000, 25.0),
        _make_cand("t-au-2", "audio_mastering", "dialogue_denoise", "shorts_9_16", evergreen_series, 50_000, 15.0),
    ]

    slate = build_ranked_production_slate(
        slate_id="slate-2026-w46",
        candidates=pool,
        k=5,
        production_budget_usd=120.0,
        max_share_per_pillar=0.40,
        evergreen_min_ratio=0.50,
    )

    assert len(slate.slots) == 5
    assert slate.total_production_cost_usd <= 120.0
    assert slate.evergreen_ratio >= 0.50
    for pillar_count in slate.pillar_counts.values():
        assert pillar_count <= 2  # 2 / 5 == 0.40 <= max_share_per_pillar
    for left, right in zip(slate.slots, slate.slots[1:], strict=False):
        assert left.sub_cluster_slug != right.sub_cluster_slug
    assert slate.format_counts.get("longform_16_9", 0) >= 1
    assert slate.format_counts.get("shorts_9_16", 0) >= 1


def test_topic_opportunity_store_wal_parallel_claim_409_receipt_tamper_and_symlink_guards(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "topic_opportunity.sqlite3"
    key = _synth_slate_key()
    store = TopicOpportunityStore(db_path, signing_key=key)

    assert key.decode("utf-8") not in repr(store)
    assert key.decode("utf-8") not in str(store)
    assert "[REDACTED]" in repr(store)

    sym_db = tmp_path / "symlink_topics.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(TopicScorerValidationError) as exc_sym:
        TopicOpportunityStore(sym_db, signing_key=key)
    assert exc_sym.value.status_code == 422

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        disk_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(disk_mode).lower() == "wal"
    assert store.inspect_connection_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }

    # Persist catalog video and scored topics.
    store.upsert_catalog_video(
        tenant_id="tenant-alpha",
        channel_id="ch-faceless-01",
        record=CatalogVideoRecord(
            video_id="cat-v1",
            title_hook="NVMe Scratch Disk Benchmarks",
            keywords=("nvme", "benchmarks"),
            synopsis="Studio scratch storage speed tests.",
            published_days_ago=15,
        ),
    )
    assert len(store.list_catalog_videos(tenant_id="tenant-alpha", channel_id="ch-faceless-01")) == 1

    s1 = score_topic_opportunity(
        TopicOpportunityInput(
            topic_id="top-101",
            pillar_slug="ai_editing",
            sub_cluster_slug="scene_cut_ai",
            title_hook="Automated Scene Cut Detection",
            keywords=("scene cut", "automation"),
            synopsis="Fast editorial cut detection.",
            target_format="longform_16_9",
            weekly_search_interest=(20.0, 22.0, 24.0, 28.0, 52.0, 88.0),
            competitor_serp=(CompetitorSerpObservation(video_id="v1", video_views=80_000, channel_median_views=8_000),),
            estimated_rpm_usd=13.0,
            format_watch_multiplier=3.5,
            production_cost_usd=25.0,
        )
    )
    s2 = score_topic_opportunity(
        TopicOpportunityInput(
            topic_id="top-102",
            pillar_slug="audio_ops",
            sub_cluster_slug="loudness_norm",
            title_hook="True Peak Loudness Normalization",
            keywords=("loudness", "true peak"),
            synopsis="Preventing clipping on streaming exports.",
            target_format="shorts_9_16",
            weekly_search_interest=(50.0, 52.0, 53.0, 55.0, 57.0, 59.0),
            competitor_serp=(CompetitorSerpObservation(video_id="v2", video_views=45_000, channel_median_views=7_000),),
            estimated_rpm_usd=5.0,
            format_watch_multiplier=6.0,
            production_cost_usd=15.0,
        )
    )
    store.save_scored_topic(
        tenant_id="tenant-alpha",
        channel_id="ch-faceless-01",
        scored=s1,
        production_cost_usd=25.0,
    )
    store.save_scored_topic(
        tenant_id="tenant-alpha",
        channel_id="ch-faceless-01",
        scored=s2,
        production_cost_usd=15.0,
    )

    slate_1 = build_ranked_production_slate(
        slate_id="slate-101",
        candidates=[
            CandidateSlateTopic(scored=s1, production_cost_usd=25.0),
            CandidateSlateTopic(scored=s2, production_cost_usd=15.0),
        ],
        k=2,
        production_budget_usd=60.0,
        evergreen_min_ratio=0.50,
    )

    idem_a = "lock101"
    idem_b = "lock102"

    locked_1 = store.lock_production_slate(
        tenant_id="tenant-alpha",
        channel_id="ch-faceless-01",
        slate_id="slate-101",
        idempotency_key=idem_a,
        worker_id="script-worker-1",
        slate=slate_1,
    )
    assert verify_topic_slate_receipt(locked_1.receipt, signing_key=key) is True

    # Idempotent replay returns identical receipt; mutated worker/slate on same idempotency_key -> 409.
    replayed_1 = store.lock_production_slate(
        tenant_id="tenant-alpha",
        channel_id="ch-faceless-01",
        slate_id="slate-101",
        idempotency_key=idem_a,
        worker_id="script-worker-1",
        slate=slate_1,
    )
    assert replayed_1.receipt.hmac_sha256 == locked_1.receipt.hmac_sha256

    with pytest.raises(TopicSlateConflictError) as exc_idem_conflict:
        store.lock_production_slate(
            tenant_id="tenant-alpha",
            channel_id="ch-faceless-01",
            slate_id="slate-101",
            idempotency_key=idem_a,
            worker_id="different-worker-9",
            slate=slate_1,
        )
    assert exc_idem_conflict.value.status_code == 409

    # Parallel worker attempting to lock an overlapping topic/sub-cluster -> 409 TopicAlreadyClaimedError!
    s1_dup_cluster = score_topic_opportunity(
        TopicOpportunityInput(
            topic_id="top-999",
            pillar_slug="ai_editing",
            sub_cluster_slug="scene_cut_ai",  # already claimed by slate-101!
            title_hook="Another Scene Cut Video",
            keywords=("scene cut",),
            synopsis="Competing script worker claim.",
            target_format="longform_16_9",
            weekly_search_interest=(50.0, 52.0, 53.0, 55.0, 57.0, 59.0),
            competitor_serp=(CompetitorSerpObservation(video_id="v9", video_views=40_000, channel_median_views=8_000),),
            estimated_rpm_usd=10.0,
            format_watch_multiplier=3.0,
            production_cost_usd=20.0,
        )
    )
    competing_slate = build_ranked_production_slate(
        slate_id="slate-102",
        candidates=[CandidateSlateTopic(scored=s1_dup_cluster, production_cost_usd=20.0)],
        k=1,
        production_budget_usd=50.0,
        evergreen_min_ratio=0.50,
    )
    with pytest.raises(TopicAlreadyClaimedError) as exc_claimed:
        store.lock_production_slate(
            tenant_id="tenant-alpha",
            channel_id="ch-faceless-01",
            slate_id="slate-102",
            idempotency_key=idem_b,
            worker_id="script-worker-2",
            slate=competing_slate,
        )
    assert exc_claimed.value.status_code == 409

    # Cross-tenant isolation -> 404 TopicSlateNotFoundError.
    with pytest.raises(TopicSlateNotFoundError) as exc_404:
        store.get_locked_slate(tenant_id="tenant-bravo", slate_id="slate-101")
    assert exc_404.value.status_code == 404

    # Direct & SQLite row tamper -> 422 TopicScorerValidationError.
    tampered_mem = locked_1.receipt.model_copy(update={"total_opportunity_score": 999.0})
    with pytest.raises(TopicScorerValidationError) as exc_tamper_mem:
        verify_topic_slate_receipt(tampered_mem, signing_key=key)
    assert exc_tamper_mem.value.status_code == 422

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "UPDATE locked_topic_slates SET total_opportunity_score = ? WHERE slate_id = ?",
            (777.77, "slate-101"),
        )
        conn.commit()

    with pytest.raises(TopicScorerValidationError) as exc_tamper_db:
        store.get_locked_slate(tenant_id="tenant-alpha", slate_id="slate-101")
    assert exc_tamper_db.value.status_code == 422


def test_module_ast_stdlib_and_pydantic_only() -> None:
    module_path = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "topic_opportunity_scorer.py"
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))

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
    allowed_non_stdlib = {"pydantic"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in banned_roots
                assert root in allowed_non_stdlib or root in _STDLIB_NAMES
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root not in banned_roots
            assert not node.module.startswith("video_studio.anim")
            assert root in allowed_non_stdlib or root in _STDLIB_NAMES


_STDLIB_NAMES = set(__import__("sys").stdlib_module_names)
