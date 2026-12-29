from __future__ import annotations

import ast
import hashlib
import os
import re
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from video_studio.asset_provenance_ledger import (
    AssetProvenanceNotFoundError,
    AssetProvenanceStore,
    AssetProvenanceValidationError,
    ProvenanceAssetInput,
    build_provenance_manifest,
    compute_ed25519_jwk_thumbprint,
    export_content_id_dispute_packet,
    sign_provenance_bundle,
    verify_provenance_bundle,
    verify_publish_rights_clearance,
)


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def test_iptc_eu_ai_act_classification_and_attribution_dedup() -> None:
    # 1. Pure synthetic AI timeline -> trainedAlgorithmicMedia + YouTube disclosure when realistic
    pure_ai_manifest = build_provenance_manifest(
        tenant_id="tenant-alpha",
        project_id="proj-ai-01",
        assets=[
            ProvenanceAssetInput(
                asset_id="vox-1",
                role="voice",
                origin_kind="synthetic_ai",
                provider="deepgram",
                model_id="aura-2-en",
                sha256=_sha("vox-1"),
                timeline_start_s=0.0,
                timeline_end_s=8.5,
                license_spdx_or_kind="commercial_api_terms",
                realistic_depiction=True,
            ),
            ProvenanceAssetInput(
                asset_id="vis-1",
                role="visual",
                origin_kind="synthetic_ai",
                provider="veo",
                model_id="veo-2",
                sha256=_sha("vis-1"),
                timeline_start_s=0.0,
                timeline_end_s=8.5,
                license_spdx_or_kind="commercial_api_terms",
                realistic_depiction=True,
            ),
        ],
    )
    assert (
        pure_ai_manifest.iptc_digital_source_type
        == "http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia"
    )
    assert pure_ai_manifest.requires_youtube_synthetic_disclosure is True
    assert pure_ai_manifest.eu_ai_act_art50_machine_readable["contains_ai_generated_content"] is True
    assert len(pure_ai_manifest.eu_ai_act_art50_machine_readable["ai_providers_and_models"]) == 2

    # 2. Hybrid AI voice + licensed stock B-roll + CC-BY music -> compositeWithTrainedAlgorithmicMedia
    hybrid_manifest = build_provenance_manifest(
        tenant_id="tenant-alpha",
        project_id="proj-hybrid-02",
        assets=[
            ProvenanceAssetInput(
                asset_id="vox-h1",
                role="voice",
                origin_kind="synthetic_ai",
                provider="elevenlabs",
                model_id="eleven_turbo_v2_5",
                sha256=_sha("vox-h1"),
                timeline_start_s=0.0,
                timeline_end_s=12.0,
                license_spdx_or_kind="commercial_api_terms",
                realistic_depiction=False,
            ),
            ProvenanceAssetInput(
                asset_id="broll-1",
                role="visual",
                origin_kind="licensed_stock",
                provider="pexels",
                sha256=_sha("broll-1"),
                timeline_start_s=0.0,
                timeline_end_s=6.0,
                license_spdx_or_kind="CC-BY-4.0",
                requires_attribution=True,
                attribution_line="Footage by Jane Roe (CC-BY 4.0)",
            ),
            ProvenanceAssetInput(
                asset_id="broll-2",
                role="visual",
                origin_kind="licensed_stock",
                provider="pexels",
                sha256=_sha("broll-2"),
                timeline_start_s=6.0,
                timeline_end_s=12.0,
                license_spdx_or_kind="CC-BY-4.0",
                requires_attribution=True,
                attribution_line="Footage by Jane Roe (CC-BY 4.0)",  # duplicate line -> deduplicated
            ),
            ProvenanceAssetInput(
                asset_id="sfx-1",
                role="sfx",
                origin_kind="public_domain",
                provider="freesound",
                sha256=_sha("sfx-1"),
                timeline_start_s=2.0,
                timeline_end_s=2.6,
                license_spdx_or_kind="CC-BY-4.0",
                requires_attribution=True,
                attribution_line="Whoosh SFX by Studio North (CC-BY 4.0)",
            ),
        ],
    )
    assert (
        hybrid_manifest.iptc_digital_source_type
        == "http://cv.iptc.org/newscodes/digitalsourcetype/compositeWithTrainedAlgorithmicMedia"
    )
    assert hybrid_manifest.requires_youtube_synthetic_disclosure is False
    assert hybrid_manifest.attribution_credits_block.splitlines() == [
        "Footage by Jane Roe (CC-BY 4.0)",
        "Whoosh SFX by Studio North (CC-BY 4.0)",
    ]

    # 3. Pure camera/upload capture -> digitalCapture
    camera_manifest = build_provenance_manifest(
        tenant_id="tenant-alpha",
        project_id="proj-cam-03",
        assets=[
            ProvenanceAssetInput(
                asset_id="cam-1",
                role="visual",
                origin_kind="original_upload",
                provider="studio_camera",
                sha256=_sha("cam-1"),
                timeline_start_s=0.0,
                timeline_end_s=10.0,
                license_spdx_or_kind="owned_original",
            )
        ],
    )
    assert camera_manifest.iptc_digital_source_type == "http://cv.iptc.org/newscodes/digitalsourcetype/digitalCapture"


def test_pre_publish_rights_clearance_gate_catches_all_five_hazards() -> None:
    publish_time = datetime(2026, 11, 12, 12, 0, 0, tzinfo=UTC)
    risky_manifest = build_provenance_manifest(
        tenant_id="tenant-alpha",
        project_id="proj-risky",
        assets=[
            ProvenanceAssetInput(
                asset_id="nc-clip",
                role="visual",
                origin_kind="licensed_stock",
                provider="archive",
                sha256=_sha("nc"),
                timeline_start_s=0.0,
                timeline_end_s=3.0,
                license_spdx_or_kind="CC-BY-NC-4.0",
                commercial_use_allowed=False,
                requires_attribution=True,
                attribution_line="Clip A by Author NC",
            ),
            ProvenanceAssetInput(
                asset_id="uncleared-music",
                role="music",
                origin_kind="licensed_stock",
                provider="indie-catalog",
                sha256=_sha("music"),
                timeline_start_s=0.0,
                timeline_end_s=10.0,
                license_spdx_or_kind="personal_stream_only",
                youtube_monetization_cleared=False,
            ),
            ProvenanceAssetInput(
                asset_id="nd-photo",
                role="visual",
                origin_kind="licensed_stock",
                provider="flickr",
                sha256=_sha("nd"),
                timeline_start_s=3.0,
                timeline_end_s=6.0,
                license_spdx_or_kind="CC-BY-ND-4.0",
                allows_derivatives=False,
                is_cropped_or_edited=True,
                requires_attribution=True,
                attribution_line="Photo ND by Lens Crew",
            ),
            ProvenanceAssetInput(
                asset_id="expired-track",
                role="sfx",
                origin_kind="licensed_stock",
                provider="soundbank",
                sha256=_sha("exp"),
                timeline_start_s=6.0,
                timeline_end_s=8.0,
                license_spdx_or_kind="annual_sync_seat",
                license_id="LIC-2025-EXP",
                license_expires_at="2026-10-01T00:00:00Z",
            ),
        ],
    )

    failed_gate = verify_publish_rights_clearance(
        risky_manifest,
        publish_at=publish_time,
        video_description="Best Buy studio gear review — watch till the end!",  # missing attributions too
    )
    assert failed_gate.cleared is False
    codes = {v.code for v in failed_gate.violations}
    assert {
        "non_commercial_license",
        "youtube_monetization_uncleared",
        "derivatives_prohibited",
        "license_expired",
        "missing_attribution",
    }.issubset(codes)

    # Clean commercial + monetization-cleared manifest with proper attribution passes cleanly
    clean_manifest = build_provenance_manifest(
        tenant_id="tenant-alpha",
        project_id="proj-clean",
        assets=[
            ProvenanceAssetInput(
                asset_id="bgm-clean",
                role="music",
                origin_kind="licensed_stock",
                provider="epidemic_partner",
                sha256=_sha("bgm-clean"),
                timeline_start_s=0.0,
                timeline_end_s=15.0,
                license_spdx_or_kind="CC-BY-4.0",
                license_id="SYNC-OK-9912",
                license_expires_at="2028-01-01T00:00:00Z",
                commercial_use_allowed=True,
                youtube_monetization_cleared=True,
                allows_derivatives=True,
                requires_attribution=True,
                attribution_line="Music: Horizon Pulse by Studio Wave (CC-BY 4.0)",
            )
        ],
    )
    passed_gate = verify_publish_rights_clearance(
        clean_manifest,
        publish_at=publish_time,
        video_description=f"Full breakdown!\n\n{clean_manifest.attribution_credits_block}",
    )
    assert passed_gate.cleared is True
    assert passed_gate.violations == []


def test_ed25519_attestation_and_content_id_dispute_packet() -> None:
    # Runtime-generated ephemeral Ed25519 keys (zero static key literals)
    signer_priv = Ed25519PrivateKey.generate()
    signer_pub = signer_priv.public_key()
    wrong_pub = Ed25519PrivateKey.generate().public_key()

    manifest = build_provenance_manifest(
        tenant_id="tenant-alpha",
        project_id="proj-dispute-01",
        assets=[
            ProvenanceAssetInput(
                asset_id="intro-vox",
                role="voice",
                origin_kind="synthetic_ai",
                provider="deepgram",
                model_id="aura-2-en",
                sha256=_sha("intro-vox"),
                timeline_start_s=0.0,
                timeline_end_s=10.0,
                license_spdx_or_kind="commercial_api_terms",
            ),
            ProvenanceAssetInput(
                asset_id="licensed-bgm",
                role="music",
                origin_kind="licensed_stock",
                provider="artlist_catalog",
                sha256=_sha("licensed-bgm"),
                timeline_start_s=5.0,
                timeline_end_s=28.0,
                license_spdx_or_kind="royalty_free_sync",
                license_id="CERT-AL-884210",
                commercial_use_allowed=True,
                youtube_monetization_cleared=True,
            ),
            ProvenanceAssetInput(
                asset_id="outro-sfx",
                role="sfx",
                origin_kind="public_domain",
                provider="cc0_vault",
                sha256=_sha("outro-sfx"),
                timeline_start_s=29.0,
                timeline_end_s=31.0,
                license_spdx_or_kind="CC0-1.0",
            ),
        ],
    )

    video_hash = _sha("rendered-master.mp4")
    bundle = sign_provenance_bundle(
        manifest,
        output_video_sha256=video_hash,
        private_key=signer_priv,
    )
    assert bundle.key_thumbprint_sha256 == compute_ed25519_jwk_thumbprint(signer_pub)
    assert verify_provenance_bundle(bundle, public_key=signer_pub) is True

    # Ensure zero private key material exists in serialized bundle
    bundle_json = bundle.model_dump_json()
    assert "PRIVATE" not in bundle_json

    # Wrong public key must fail with 422
    with pytest.raises(AssetProvenanceValidationError) as wrong_key_exc:
        verify_provenance_bundle(bundle, public_key=wrong_pub)
    assert wrong_key_exc.value.status_code == 422

    # Tampered output_video_sha256 must fail with 422
    tampered = bundle.model_copy(update={"output_video_sha256": _sha("tampered.mp4")})
    with pytest.raises(AssetProvenanceValidationError) as tamp_exc:
        verify_provenance_bundle(tampered, public_key=signer_pub)
    assert tamp_exc.value.status_code == 422

    # Content-ID dispute packet for [12.0s, 22.0s] extracts ONLY overlapping `licensed-bgm`
    packet = export_content_id_dispute_packet(
        manifest,
        claim_start_s=12.0,
        claim_end_s=22.0,
        video_id="yt_vid_9901",
    )
    assert [a.asset_id for a in packet.overlapping_assets] == ["licensed-bgm"]
    assert packet.overlapping_assets[0].overlap_duration_s == pytest.approx(10.0, abs=1e-6)
    assert "CERT-AL-884210" in packet.dispute_statement
    assert _sha("licensed-bgm") in packet.dispute_statement


def test_hash_chained_sqlite_wal_ledger_tamper_tenant_isolation_and_ast_hygiene(tmp_path: Path) -> None:
    db_path = tmp_path / "provenance_ledger.sqlite3"
    store = AssetProvenanceStore(db_path=db_path)
    assert store.inspect_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }

    priv_key = Ed25519PrivateKey.generate()
    pub_key = priv_key.public_key()

    b1 = sign_provenance_bundle(
        build_provenance_manifest(
            tenant_id="tenant-ledger-1",
            project_id="proj-1",
            assets=[
                ProvenanceAssetInput(
                    asset_id="a-1",
                    role="visual",
                    origin_kind="original_upload",
                    provider="camera",
                    sha256=_sha("a-1"),
                    timeline_start_s=0.0,
                    timeline_end_s=4.0,
                    license_spdx_or_kind="owned",
                )
            ],
        ),
        output_video_sha256=_sha("vid-1"),
        private_key=priv_key,
    )
    b2 = sign_provenance_bundle(
        build_provenance_manifest(
            tenant_id="tenant-ledger-1",
            project_id="proj-2",
            assets=[
                ProvenanceAssetInput(
                    asset_id="a-2",
                    role="voice",
                    origin_kind="synthetic_ai",
                    provider="deepgram",
                    model_id="aura-2-en",
                    sha256=_sha("a-2"),
                    timeline_start_s=0.0,
                    timeline_end_s=5.0,
                    license_spdx_or_kind="commercial_api_terms",
                )
            ],
        ),
        output_video_sha256=_sha("vid-2"),
        private_key=priv_key,
    )

    e1 = store.append_bundle(b1)
    e2 = store.append_bundle(b2)
    assert e1.seq_no == 1
    assert e1.prev_entry_hash == "0" * 64
    assert e2.seq_no == 2
    assert e2.prev_entry_hash == e1.entry_hash

    chain_audit = store.verify_tenant_ledger_chain("tenant-ledger-1", public_key=pub_key)
    assert chain_audit.valid is True
    assert chain_audit.entry_count == 2

    # Cross-tenant isolation -> 404
    with pytest.raises(AssetProvenanceNotFoundError) as nf_exc:
        store.get_entry("tenant-ledger-2", b1.bundle_id)
    assert nf_exc.value.status_code == 404

    # Symlink DB rejection -> 422; standard OS TemporaryDirectory portable check
    sym_db = tmp_path / "sym_ledger.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(AssetProvenanceValidationError) as sym_exc:
        AssetProvenanceStore(db_path=sym_db)
    assert sym_exc.value.status_code == 422

    with tempfile.TemporaryDirectory() as std_tmp:
        portable_store = AssetProvenanceStore(db_path=Path(std_tmp) / "portable.sqlite3")
        assert portable_store.inspect_pragmas()["journal_mode"] == "wal"

    # Mutating a row in SQLite breaks the hash chain -> 422
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE provenance_ledger_entries SET output_video_sha256 = ? WHERE seq_no = 1",
            (_sha("forged-video"),),
        )
        conn.commit()
    with pytest.raises(AssetProvenanceValidationError) as chain_tamp_exc:
        store.verify_tenant_ledger_chain("tenant-ledger-1")
    assert chain_tamp_exc.value.status_code == 422

    # Deleting a row also breaks contiguous seq_no / prev_entry_hash -> 422
    db_del_path = tmp_path / "ledger_delete_check.sqlite3"
    del_store = AssetProvenanceStore(db_path=db_del_path)
    del_store.append_bundle(b1)
    del_store.append_bundle(b2)
    with sqlite3.connect(db_del_path) as conn:
        conn.execute("DELETE FROM provenance_ledger_entries WHERE seq_no = 1")
        conn.commit()
    with pytest.raises(AssetProvenanceValidationError) as del_exc:
        del_store.verify_tenant_ledger_chain("tenant-ledger-1")
    assert del_exc.value.status_code == 422

    # AST & repository hygiene checks
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "asset_provenance_ledger.py"
    test_path = Path(__file__).resolve()

    mod_tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
    allowed_roots = set(sys.stdlib_module_names) | {"pydantic", "cryptography"}
    for node in ast.walk(mod_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_roots, f"Disallowed import in asset_provenance_ledger.py: {root}"
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            root = node.module.split(".")[0]
            assert root in allowed_roots, f"Disallowed from-import in asset_provenance_ledger.py: {root}"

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
        "BEGIN " + "PRIVATE KEY",
    ]
    for path in (mod_path, test_path):
        txt = path.read_text(encoding="utf-8")
        assert env_pat.search(txt) is None, f"Forbidden env token in {path.name}"
        low = txt.lower()
        for tok in banned_tokens:
            assert tok not in low, f"Forbidden token in {path.name}"
        for pref in secret_prefixes:
            assert pref not in txt, f"Forbidden static secret/key prefix in {path.name}"

    evidence_dir = Path("/Volumes/GDriveODEA/lanes/ff-agy-24h/evidence")
    if evidence_dir.is_dir():
        assert os.access(evidence_dir, os.R_OK)
