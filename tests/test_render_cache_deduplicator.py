from __future__ import annotations

import ast
import re
import secrets
import sqlite3
from pathlib import Path

import pytest

from video_studio.render_cache_deduplicator import (
    RenderCacheConflictError,
    RenderCacheNotFoundError,
    RenderCacheValidationError,
    RenderStageCacheStore,
    compute_stage_cache_key,
    verify_cache_savings_report,
)


def test_merkle_stage_cache_key_nfc_float_volatile_strip_and_invalidation() -> None:
    upstream_a = "a" * 64
    upstream_b = "b" * 64

    # Decomposed Unicode ("cafe\u0301"), -0.0, unsorted nested keys, and volatile transport fields
    key_1 = compute_stage_cache_key(
        tenant_id="tenant_alpha",
        stage_kind="tts_synthesis",
        schema_version=1,
        provider_id="deepgram_aura",
        model_version="aura-2-en",
        params={
            "voice_label": "cafe\u0301_narrator",
            "gain_db": -0.0,
            "speaking_rate": 1.1250003,
            "nested": {"b_param": 2, "a_param": [1.0, -0.0]},
            "request_id": "req_volatile_111",
            "trace_id": "tr_volatile_222",
            "submitted_at": "2026-11-11T20:00:00Z",
        },
        upstream_artifact_sha256s=(upstream_a, upstream_b),
    )

    # Precomposed NFC ("caf\u00e9"), +0.0, reordered dict keys, and completely different volatile IDs
    key_2 = compute_stage_cache_key(
        tenant_id="tenant_alpha",
        stage_kind="tts_synthesis",
        schema_version=1,
        provider_id="deepgram_aura",
        model_version="aura-2-en",
        params={
            "nested": {"a_param": [1.000000, 0.0], "b_param": 2},
            "speaking_rate": 1.1250004,
            "gain_db": 0.0,
            "voice_label": "caf\u00e9_narrator",
            "request_id": "req_volatile_999",
            "trace_id": "tr_other_888",
        },
        upstream_artifact_sha256s=(upstream_a, upstream_b),
    )

    assert key_1 == key_2
    assert len(key_1) == 64

    # Merkle invalidation when upstream artifact SHA-256 or schema_version changes
    key_new_parent = compute_stage_cache_key(
        tenant_id="tenant_alpha",
        stage_kind="tts_synthesis",
        schema_version=1,
        provider_id="deepgram_aura",
        model_version="aura-2-en",
        params={"voice_label": "caf\u00e9_narrator", "gain_db": 0.0, "speaking_rate": 1.125},
        upstream_artifact_sha256s=(upstream_a, "c" * 64),
    )
    key_new_schema = compute_stage_cache_key(
        tenant_id="tenant_alpha",
        stage_kind="tts_synthesis",
        schema_version=2,
        provider_id="deepgram_aura",
        model_version="aura-2-en",
        params={"voice_label": "caf\u00e9_narrator", "gain_db": 0.0, "speaking_rate": 1.125},
        upstream_artifact_sha256s=(upstream_a, upstream_b),
    )
    key_other_tenant = compute_stage_cache_key(
        tenant_id="tenant_bravo",
        stage_kind="tts_synthesis",
        schema_version=1,
        provider_id="deepgram_aura",
        model_version="aura-2-en",
        params={
            "nested": {"a_param": [1.0, 0.0], "b_param": 2},
            "speaking_rate": 1.125,
            "gain_db": 0.0,
            "voice_label": "caf\u00e9_narrator",
        },
        upstream_artifact_sha256s=(upstream_a, upstream_b),
    )
    assert key_new_parent != key_1
    assert key_new_schema != key_1
    assert key_other_tenant != key_1

    # NaN / Inf floats and malformed upstream SHA-256 rejected with 422
    for bad_float in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(RenderCacheValidationError) as exc_f:
            compute_stage_cache_key(
                tenant_id="tenant_alpha",
                stage_kind="tts_synthesis",
                schema_version=1,
                provider_id="deepgram_aura",
                model_version="aura-2-en",
                params={"gain_db": bad_float},
            )
        assert exc_f.value.status_code == 422

    with pytest.raises(RenderCacheValidationError) as exc_hash:
        compute_stage_cache_key(
            tenant_id="tenant_alpha",
            stage_kind="tts_synthesis",
            schema_version=1,
            provider_id="deepgram_aura",
            model_version="aura-2-en",
            params={},
            upstream_artifact_sha256s=("not_a_sha256",),
        )
    assert exc_hash.value.status_code == 422


def test_singleflight_stampede_coalescer_stale_lease_takeover_and_tenant_isolation(
    tmp_path: Path,
) -> None:
    hmac_mat = secrets.token_bytes(32)
    store = RenderStageCacheStore(
        db_path=tmp_path / "cache.sqlite3",
        cas_root=tmp_path / "cas_blobs",
        signing_material=hmac_mat,
    )

    key_alpha = compute_stage_cache_key(
        tenant_id="tenant_alpha",
        stage_kind="image_gen",
        schema_version=1,
        provider_id="flux_pro",
        model_version="flux-1.1",
        params={"prompt": "Dramatic studio rim light", "seed": 42},
    )
    key_bravo = compute_stage_cache_key(
        tenant_id="tenant_bravo",
        stage_kind="image_gen",
        schema_version=1,
        provider_id="flux_pro",
        model_version="flux-1.1",
        params={"prompt": "Dramatic studio rim light", "seed": 42},
    )

    # Worker 1 in tenant_alpha claims compute
    claim_1 = store.lookup_or_claim_inflight(
        tenant_id="tenant_alpha",
        cache_key=key_alpha,
        stage_kind="image_gen",
        now_ts=1000,
        lease_ttl_s=60,
    )
    assert claim_1.decision == "claim_compute"
    assert claim_1.lease_token is not None

    # Concurrent Worker 2 in tenant_alpha within lease window -> await_inflight (zero duplicate API call!)
    coalesced = store.lookup_or_claim_inflight(
        tenant_id="tenant_alpha",
        cache_key=key_alpha,
        stage_kind="image_gen",
        now_ts=1020,
        lease_ttl_s=60,
    )
    assert coalesced.decision == "await_inflight"
    assert coalesced.lease_token is None

    # Different tenant (tenant_bravo) with identical inputs NEVER coalesces with tenant_alpha!
    bravo_claim = store.lookup_or_claim_inflight(
        tenant_id="tenant_bravo",
        cache_key=key_bravo,
        stage_kind="image_gen",
        now_ts=1020,
        lease_ttl_s=60,
    )
    assert bravo_claim.decision == "claim_compute"
    assert bravo_claim.entry_id != claim_1.entry_id

    # Simulate Worker 1 crashing past t=1060 -> Worker 3 takes over stale lease at t=1065!
    takeover = store.lookup_or_claim_inflight(
        tenant_id="tenant_alpha",
        cache_key=key_alpha,
        stage_kind="image_gen",
        now_ts=1065,
        lease_ttl_s=60,
    )
    assert takeover.decision == "claim_compute"
    assert takeover.lease_token is not None
    assert takeover.lease_token != claim_1.lease_token

    # Zombie Worker 1 waking up with superseded lease_token is fenced out with 409 Conflict!
    with pytest.raises(RenderCacheConflictError) as exc_zombie:
        store.complete_inflight_render(
            tenant_id="tenant_alpha",
            entry_id=claim_1.entry_id,
            lease_token=claim_1.lease_token,
            artifact_bytes=b"zombie_png_bytes",
            media_type="image/png",
            recompute_cost_microdollars=40_000,
            compute_duration_ms=2800,
            ttl_s=3600,
            now_ts=1070,
        )
    assert exc_zombie.value.status_code == 409

    # Active Worker 3 commits rendered artifact
    payload_bytes = b"\x89PNG\r\n\x1a\nsimulated_frame_data_alpha"
    committed = store.complete_inflight_render(
        tenant_id="tenant_alpha",
        entry_id=takeover.entry_id,
        lease_token=takeover.lease_token,
        artifact_bytes=payload_bytes,
        media_type="image/png",
        recompute_cost_microdollars=45_000,
        compute_duration_ms=3100,
        ttl_s=3600,
        now_ts=1075,
    )
    assert committed.status == "ready"

    # Subsequent lookup in tenant_alpha hits cache and records saved cost & compute ms
    hit = store.lookup_or_claim_inflight(
        tenant_id="tenant_alpha",
        cache_key=key_alpha,
        stage_kind="image_gen",
        now_ts=1100,
        lease_ttl_s=60,
    )
    assert hit.decision == "cache_hit"
    assert hit.saved_cost_microdollars == 45_000
    assert hit.saved_compute_ms == 3100

    # Wrong tenant direct lookup by entry_id -> strict 404 RenderCacheNotFoundError
    with pytest.raises(RenderCacheNotFoundError) as exc_iso:
        store.get_entry(tenant_id="tenant_bravo", entry_id=committed.entry_id)
    assert exc_iso.value.status_code == 404
    with pytest.raises(RenderCacheNotFoundError) as exc_read_iso:
        store.read_cached_artifact(tenant_id="tenant_bravo", entry_id=committed.entry_id)
    assert exc_read_iso.value.status_code == 404


def test_cas_read_time_sha256_integrity_verification_and_self_healing_quarantine(
    tmp_path: Path,
) -> None:
    hmac_mat = secrets.token_bytes(32)
    cas_dir = tmp_path / "cas_integrity"
    store = RenderStageCacheStore(
        db_path=tmp_path / "integrity.sqlite3",
        cas_root=cas_dir,
        signing_material=hmac_mat,
    )

    ckey = compute_stage_cache_key(
        tenant_id="tenant_media",
        stage_kind="tts_synthesis",
        schema_version=1,
        provider_id="deepgram_aura",
        model_version="aura-2",
        params={"text": "Integrity verified voiceover"},
    )
    claim = store.lookup_or_claim_inflight(
        tenant_id="tenant_media",
        cache_key=ckey,
        stage_kind="tts_synthesis",
        now_ts=500,
    )
    assert claim.lease_token is not None

    audio_bytes = b"RIFF_WAVE_PCM_PAYLOAD_EXACT_BYTES_0123456789"
    entry = store.complete_inflight_render(
        tenant_id="tenant_media",
        entry_id=claim.entry_id,
        lease_token=claim.lease_token,
        artifact_bytes=audio_bytes,
        media_type="audio/wav",
        recompute_cost_microdollars=18_000,
        compute_duration_ms=950,
        ttl_s=3600,
        now_ts=505,
    )

    # Intact read succeeds with exact bytes
    intact = store.read_cached_artifact(
        tenant_id="tenant_media",
        entry_id=entry.entry_id,
        verify_on_read=True,
        now_ts=510,
    )
    assert intact.status == "cache_hit"
    assert intact.data == audio_bytes

    # Corrupt (bit-flip) the underlying CAS blob on disk
    blob_files = list(cas_dir.rglob("*.blob"))
    assert len(blob_files) == 1
    corrupted_bytes = bytearray(blob_files[0].read_bytes())
    corrupted_bytes[0] ^= 0xFF
    blob_files[0].write_bytes(bytes(corrupted_bytes))

    # Read-time verification detects corruption, quarantines entry as corrupted_invalidated, returns clean cache_miss!
    after_flip = store.read_cached_artifact(
        tenant_id="tenant_media",
        entry_id=entry.entry_id,
        verify_on_read=True,
        now_ts=520,
    )
    assert after_flip.status == "cache_miss"
    assert after_flip.reason == "corrupted_invalidated"
    assert after_flip.data is None

    inspected = store.get_entry(tenant_id="tenant_media", entry_id=entry.entry_id)
    assert inspected.status == "corrupted_invalidated"

    # Next pipeline run self-heals by claiming fresh compute instead of serving bad media
    reclaim = store.lookup_or_claim_inflight(
        tenant_id="tenant_media",
        cache_key=ckey,
        stage_kind="tts_synthesis",
        now_ts=525,
    )
    assert reclaim.decision == "claim_compute"


def test_pinned_safe_weighted_lru_ttl_evictor_cas_refcount_and_signed_savings_report(
    tmp_path: Path,
) -> None:
    hmac_mat = secrets.token_bytes(32)
    db_file = tmp_path / "evict.sqlite3"
    cas_dir = tmp_path / "cas_evict"
    store = RenderStageCacheStore(
        db_path=db_file,
        cas_root=cas_dir,
        signing_material=hmac_mat,
    )

    assert hmac_mat.hex() not in repr(store)
    assert hmac_mat.hex() not in str(store)

    pragmas = store.inspect_pragmas()
    assert str(pragmas["journal_mode"]).lower() == "wal"
    assert int(pragmas["busy_timeout"]) == 5000
    assert int(pragmas["foreign_keys"]) == 1

    def _seed_entry(
        name: str,
        blob: bytes,
        *,
        cost_micro: int,
        ttl_s: int,
        created_ts: int,
        pin_job: str | None = None,
    ) -> str:
        k = compute_stage_cache_key(
            tenant_id="tenant_evict",
            stage_kind="image_gen",
            schema_version=1,
            provider_id="flux",
            model_version="v1",
            params={"slot": name},
        )
        c = store.lookup_or_claim_inflight(
            tenant_id="tenant_evict",
            cache_key=k,
            stage_kind="image_gen",
            now_ts=created_ts,
        )
        assert c.lease_token is not None
        ent = store.complete_inflight_render(
            tenant_id="tenant_evict",
            entry_id=c.entry_id,
            lease_token=c.lease_token,
            artifact_bytes=blob,
            media_type="application/octet-stream",
            recompute_cost_microdollars=cost_micro,
            compute_duration_ms=1000,
            ttl_s=ttl_s,
            now_ts=created_ts,
            pin_job_id=pin_job,
        )
        return ent.entry_id

    shared_blob = b"S" * 1000
    # 1. Expired entry (1000B, expires at t=150)
    id_expired = _seed_entry("expired", b"E" * 1000, cost_micro=90_000, ttl_s=50, created_ts=100)
    # 2. Oldest pinned entry (1000B, pinned to job_active_render -> MUST survive eviction!)
    id_pinned = _seed_entry(
        "pinned_old",
        b"P" * 1000,
        cost_micro=5_000,
        ttl_s=3600,
        created_ts=110,
        pin_job="job_active_render",
    )
    # 3 & 4. Two entries sharing identical CAS blob `shared_blob` (1000B physical refcount=2):
    #    - id_shared_cheap at t=120, cost=10_000
    #    - id_shared_expensive at t=120, cost=80_000
    id_shared_cheap = _seed_entry("shared_cheap", shared_blob, cost_micro=10_000, ttl_s=3600, created_ts=120)
    id_shared_exp = _seed_entry("shared_exp", shared_blob, cost_micro=80_000, ttl_s=3600, created_ts=120)
    # 5. Standalone unpinned cheap entry at t=120 (1000B, cost=12_000)
    id_unpinned_cheap = _seed_entry("unpinned_cheap", b"U" * 1000, cost_micro=12_000, ttl_s=3600, created_ts=120)

    # Physical CAS bytes before eviction: 1000 (expired) + 1000 (pinned) + 1000 (shared ref=2) + 1000 (unpinned) = 4000B
    # Evict at now_ts=200 down to max_bytes=2000:
    # - Phase 1 evicts id_expired -> 3000B remaining
    # - Phase 2 skips id_pinned, evicts id_shared_cheap (cost=10k; refcount 2->1 -> still 3000B),
    #   then evicts id_unpinned_cheap (t=120, cost=12k < 80k) -> unlinks U*1000 -> 2000B remaining <= 2000B!
    #   id_shared_exp (cost=80k) and shared_blob survive intact!
    summary = store.evict_to_byte_budget(
        tenant_id="tenant_evict",
        max_bytes=2000,
        now_ts=200,
    )
    assert summary.bytes_before == 4000
    assert summary.bytes_after == 2000
    assert summary.expired_evicted_count == 1
    assert id_expired in summary.evicted_entry_ids
    assert id_pinned not in summary.evicted_entry_ids
    assert id_shared_cheap in summary.evicted_entry_ids
    assert id_unpinned_cheap in summary.evicted_entry_ids
    assert id_shared_exp not in summary.evicted_entry_ids

    # Verify shared_blob is STILL readable via id_shared_exp (refcount dropped 2 -> 1, NOT unlinked!)
    still_ok = store.read_cached_artifact(
        tenant_id="tenant_evict",
        entry_id=id_shared_exp,
        now_ts=205,
    )
    assert still_ok.status == "cache_hit"
    assert still_ok.data == shared_blob

    # Signed CacheSavingsReport + tamper detection -> 422
    report = store.generate_savings_report(tenant_id="tenant_evict")
    assert verify_cache_savings_report(report, signing_material=hmac_mat) is True

    tampered_report = report.model_copy(update={"saved_cost_microdollars": 999_999_999})
    with pytest.raises(RenderCacheValidationError) as exc_tamper:
        verify_cache_savings_report(tampered_report, signing_material=hmac_mat)
    assert exc_tamper.value.status_code == 422

    # Symlink DB or CAS root rejected with 422
    sym_db = tmp_path / "sym.sqlite3"
    sym_db.symlink_to(db_file)
    with pytest.raises(RenderCacheValidationError) as exc_sym_db:
        RenderStageCacheStore(
            db_path=sym_db,
            cas_root=tmp_path / "cas_other",
            signing_material=hmac_mat,
        )
    assert exc_sym_db.value.status_code == 422

    sym_cas = tmp_path / "sym_cas"
    sym_cas.symlink_to(cas_dir)
    with pytest.raises(RenderCacheValidationError) as exc_sym_cas:
        RenderStageCacheStore(
            db_path=tmp_path / "clean.sqlite3",
            cas_root=sym_cas,
            signing_material=hmac_mat,
        )
    assert exc_sym_cas.value.status_code == 422

    # Verify foreign_keys integrity with raw sqlite3 check
    with sqlite3.connect(db_file) as conn:
        fk_errors = conn.execute("PRAGMA foreign_key_check;").fetchall()
    assert fk_errors == []


def test_module_ast_and_guardrail_invariants() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "render_cache_deduplicator.py"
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
