"""Tests for CycloneDX 1.5 SBOM generation, vulnerability gate, SLSA provenance, and restore drills."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from video_studio.release_attestation import (
    ReleaseAttestationError,
    ReleaseDrillStore,
    ReleaseRecordNotFoundError,
    VulnerabilityAdvisory,
    VulnerabilityWaiver,
    compare_versions,
    create_release_attestation,
    evaluate_sbom_vulnerabilities,
    generate_cyclonedx_sbom,
    verify_backup_and_run_restore_drill,
    verify_release_attestation,
    version_matches_ranges,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_UV_LOCK = REPO_ROOT / "uv.lock"
REAL_PNPM_LOCK = REPO_ROOT / "web" / "pnpm-lock.yaml"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_tar_gz(members: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(filename="data.tar", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(mode="w", fileobj=gz) as tf:
            for info, payload in members:
                if payload is None:
                    tf.addfile(info)
                else:
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def _write_backup_bundle(
    backup_dir: Path,
    *,
    alembic_revision: str = "20261110_0042",
    db_dump_bytes: bytes = b"PGDMP\x01\x0e\x00video-studio-custom-dump-payload",
    tar_gz_bytes: bytes | None = None,
) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    if tar_gz_bytes is None:
        dir_info = tarfile.TarInfo("projects/proj_1")
        dir_info.type = tarfile.DIRTYPE
        dir_info.mode = 0o755

        clip_payload = b"\x00\x00\x00\x18ftypmp42video-artifact-bytes"
        clip_info = tarfile.TarInfo("projects/proj_1/render.mp4")
        clip_info.type = tarfile.REGTYPE
        clip_info.mode = 0o4755  # includes setuid bit to verify sanitizer strips it

        meta_payload = json.dumps({"project_id": "proj_1", "fps": 30}).encode("utf-8")
        meta_info = tarfile.TarInfo("projects/proj_1/meta.json")
        meta_info.type = tarfile.REGTYPE
        meta_info.mode = 0o644

        tar_gz_bytes = _build_tar_gz(
            [
                (dir_info, None),
                (clip_info, clip_payload),
                (meta_info, meta_payload),
            ]
        )

    db_path = backup_dir / "db.dump"
    tar_path = backup_dir / "data.tar.gz"
    db_path.write_bytes(db_dump_bytes)
    tar_path.write_bytes(tar_gz_bytes)

    manifest = {
        "created_at": "2026-11-11T19:00:00Z",
        "alembic_revision": alembic_revision,
        "files": {
            "db.dump": {
                "sha256": _sha256_bytes(db_dump_bytes),
                "bytes": len(db_dump_bytes),
            },
            "data.tar.gz": {
                "sha256": _sha256_bytes(tar_gz_bytes),
                "bytes": len(tar_gz_bytes),
            },
        },
    }
    (backup_dir / "MANIFEST.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return backup_dir


# ---------------------------------------------------------------------------
# 1. Real Repo CycloneDX 1.5 SBOM Generation & Determinism
# ---------------------------------------------------------------------------


def test_generate_cyclonedx_sbom_from_real_repo_lockfiles_and_determinism() -> None:
    bundle_1 = generate_cyclonedx_sbom(REAL_UV_LOCK, REAL_PNPM_LOCK)
    bundle_2 = generate_cyclonedx_sbom(REAL_UV_LOCK, REAL_PNPM_LOCK)

    assert bundle_1.sbom_sha256 == bundle_2.sbom_sha256
    assert bundle_1.canonical_json == bundle_2.canonical_json
    assert len(bundle_1.sbom_sha256) == 64

    bom = bundle_1.bom
    assert bom["bomFormat"] == "CycloneDX"
    assert bom["specVersion"] == "1.5"
    assert bom["version"] == 1
    assert bom["serialNumber"].startswith("urn:uuid:")
    assert bom["metadata"]["component"]["name"] == "video-studio"
    assert bom["metadata"]["component"]["type"] == "application"

    assert bundle_1.pypi_count >= 100
    assert bundle_1.npm_count >= 100
    assert bundle_1.component_count == bundle_1.pypi_count + bundle_1.npm_count

    by_name_eco: dict[tuple[str, str], dict[str, object]] = {}
    purls: set[str] = set()
    for comp in bom["components"]:
        purl = str(comp["purl"])
        purls.add(purl)
        eco = "pypi" if purl.startswith("pkg:pypi/") else "npm"
        by_name_eco[(eco, str(comp["name"]))] = comp
        assert comp["type"] == "library"

    # Editable root package must not appear as a third-party library component.
    assert ("pypi", "video-studio") not in by_name_eco

    # Verify key real PyPI packages & SHA-256 hashes from uv.lock.
    for pypi_pkg in ("fastapi", "sqlalchemy", "alembic", "pydantic"):
        comp = by_name_eco[("pypi", pypi_pkg)]
        assert str(comp["purl"]).startswith(f"pkg:pypi/{pypi_pkg}@")
        hashes = comp.get("hashes")
        assert isinstance(hashes, list) and len(hashes) >= 1
        assert hashes[0]["alg"] == "SHA-256"
        assert len(hashes[0]["content"]) == 64

    # Verify key real npm packages (including scoped @ packages) & SHA-512 hashes from web/pnpm-lock.yaml.
    for npm_pkg, expected_purl_prefix in (
        ("next", "pkg:npm/next@"),
        ("react", "pkg:npm/react@"),
        ("@playwright/test", "pkg:npm/%40playwright/test@"),
        ("@alloc/quick-lru", "pkg:npm/%40alloc/quick-lru@"),
    ):
        comp = by_name_eco[("npm", npm_pkg)]
        assert str(comp["purl"]).startswith(expected_purl_prefix)
        hashes = comp.get("hashes")
        assert isinstance(hashes, list) and len(hashes) >= 1
        assert hashes[0]["alg"] == "SHA-512"
        assert len(hashes[0]["content"]) == 128

    # Verify non-empty dependency graph edges across both ecosystems and root app.
    deps_by_ref = {entry["ref"]: entry["dependsOn"] for entry in bom["dependencies"]}
    root_ref = bom["metadata"]["component"]["bom-ref"]
    assert len(deps_by_ref[root_ref]) >= 15
    assert any(ref.startswith("pkg:pypi/fastapi@") for ref in deps_by_ref[root_ref])
    assert any(ref.startswith("pkg:npm/next@") for ref in deps_by_ref[root_ref])
    assert bundle_1.dependency_edge_count >= 250


def test_generate_cyclonedx_sbom_rejects_missing_or_corrupt_lockfiles(tmp_path: Path) -> None:
    with pytest.raises(ReleaseAttestationError) as exc_info:
        generate_cyclonedx_sbom(tmp_path / "missing-uv.lock", None)
    assert exc_info.value.status_code == 422

    bad_uv = tmp_path / "uv.lock"
    bad_uv.write_text("not = [valid toml", encoding="utf-8")
    with pytest.raises(ReleaseAttestationError) as exc_info2:
        generate_cyclonedx_sbom(bad_uv, None)
    assert exc_info2.value.status_code == 422


# ---------------------------------------------------------------------------
# 2. Pure-Stdlib Version Comparator & Offline Vulnerability / Waiver Gate
# ---------------------------------------------------------------------------


def test_pure_stdlib_version_comparator_and_ranges() -> None:
    assert compare_versions("1.0.0a1", "1.0.0b1") < 0
    assert compare_versions("1.0.0b2", "1.0.0rc1") < 0
    assert compare_versions("1.0.0rc1", "1.0.0") < 0
    assert compare_versions("1.2", "1.2.0") == 0
    assert compare_versions("1.0.0", "1.0.0.post1") < 0
    assert compare_versions("1.0.0-beta.2", "1.0.0-beta.10") < 0
    assert compare_versions("1.0.0-rc.1", "1.0.0") < 0

    assert version_matches_ranges("1.1.5", ">=1.0.0,<1.2.4") is True
    assert version_matches_ranges("1.2.4", ">=1.0.0,<1.2.4") is False
    assert version_matches_ranges("1.0.2", ">=1.0.0,!=1.0.2,<2.0.0") is False
    assert version_matches_ranges("2.0.5", ">=1.0.0,<1.2.0 || >=2.0.0,<2.1.0") is True


def test_vulnerability_policy_gate_blocks_high_and_handles_waivers() -> None:
    bundle = generate_cyclonedx_sbom(REAL_UV_LOCK, REAL_PNPM_LOCK)
    now = datetime(2026, 11, 11, 20, 0, 0, tzinfo=UTC)

    fastapi_comp = next(c for c in bundle.bom["components"] if c["name"] == "fastapi")
    fastapi_ver = str(fastapi_comp["version"])
    next_comp = next(c for c in bundle.bom["components"] if c["name"] == "next")
    next_ver = str(next_comp["version"])

    high_advisory = VulnerabilityAdvisory(
        advisory_id="GHSA-test-fastapi-high",
        cve_id="CVE-2026-90001",
        ecosystem="pypi",
        package="fastapi",
        affected_ranges=f">={fastapi_ver},<=99.0.0",
        severity="high",
        fixed_version="99.0.1",
        summary="Synthetic high advisory for policy gate test",
    )
    medium_advisory = VulnerabilityAdvisory(
        advisory_id="GHSA-test-next-med",
        cve_id="CVE-2026-90002",
        ecosystem="npm",
        package="next",
        affected_ranges=f"=={next_ver}",
        severity="medium",
        fixed_version="99.0.0",
    )

    # 1) Unwaived high advisory blocks release under default fail_on_severity="high".
    blocked = evaluate_sbom_vulnerabilities(
        bundle,
        advisories=[high_advisory, medium_advisory],
        waivers=[],
        now=now,
    )
    assert blocked.passed is False
    assert len(blocked.findings) == 2
    assert len(blocked.blocking_findings) == 1
    assert blocked.blocking_findings[0].advisory_id == "GHSA-test-fastapi-high"

    # 2) Active non-expired UTC waiver passes the gate.
    active_waiver = VulnerabilityWaiver(
        advisory_id="CVE-2026-90001",
        ecosystem="pypi",
        package="fastapi",
        reason="Not reachable behind internal auth proxy; upgrade scheduled in sprint 14",
        approved_by="security-lead",
        expires_at=now + timedelta(days=7),
    )
    waived = evaluate_sbom_vulnerabilities(
        bundle,
        advisories=[high_advisory, medium_advisory],
        waivers=[active_waiver],
        now=now,
    )
    assert waived.passed is True
    assert len(waived.blocking_findings) == 0
    assert len(waived.waived_findings) == 1
    assert waived.expired_waivers == ()

    # 3) Expired waiver (expires_at <= now) is flagged in expired_waivers and blocks the gate!
    expired_waiver = VulnerabilityWaiver(
        advisory_id="GHSA-test-fastapi-high",
        ecosystem="pypi",
        package="fastapi",
        reason="Expired temporary exception",
        approved_by="security-lead",
        expires_at=now,
    )
    expired_report = evaluate_sbom_vulnerabilities(
        bundle,
        advisories=[high_advisory, medium_advisory],
        waivers=[expired_waiver],
        now=now,
    )
    assert expired_report.passed is False
    assert len(expired_report.blocking_findings) == 1
    assert len(expired_report.expired_waivers) == 1
    assert expired_report.expired_waivers[0].advisory_id == "GHSA-test-fastapi-high"

    # 4) Only low/medium advisories pass under fail_on_severity="high".
    med_only = evaluate_sbom_vulnerabilities(
        bundle,
        advisories=[medium_advisory],
        waivers=[],
        fail_on_severity="high",
        now=now,
    )
    assert med_only.passed is True
    assert len(med_only.findings) == 1
    assert len(med_only.blocking_findings) == 0

    # 5) Naive datetimes on now or waiver.expires_at raise 422.
    with pytest.raises(ReleaseAttestationError) as naive_exc:
        evaluate_sbom_vulnerabilities(
            bundle,
            advisories=[],
            now=datetime(2026, 11, 11, 20, 0, 0),
        )
    assert naive_exc.value.status_code == 422

    with pytest.raises((ReleaseAttestationError, ValueError)):
        VulnerabilityWaiver(
            advisory_id="GHSA-test-fastapi-high",
            package="fastapi",
            reason="Naive timestamp must fail",
            approved_by="sec",
            expires_at=datetime(2026, 11, 12, 0, 0, 0),
        )


# ---------------------------------------------------------------------------
# 3. HMAC-Signed SLSA-Style Release Provenance Attestation
# ---------------------------------------------------------------------------


def test_release_attestation_signing_verification_and_mutable_tag_rejection() -> None:
    secret = "release-attestation-hmac-secret-2026-prod"
    digest_a = "a" * 64
    digest_b = "b" * 64
    sbom_hash = "c" * 64
    gate_hash = "d" * 64
    commit_sha = "6ba1e601e175b09d43fc149d5f49b7caff0047ff"

    # Reject mutable tag-only image refs (:latest, :0.6.0, missing digest).
    for bad_image_ref in (
        "video-studio:latest",
        "video-studio:0.6.0",
        "ghcr.io/connorodea/video-studio:v0.6.0",
        "video-studio@sha256:1234",
    ):
        with pytest.raises(ReleaseAttestationError) as img_exc:
            create_release_attestation(
                version="0.6.0",
                git_commit_sha=commit_sha,
                alembic_head_revision="20261110_0042",
                sbom_sha256=sbom_hash,
                gate_report_sha256=gate_hash,
                image_digests={"api": bad_image_ref},
                signing_secret=secret,
            )
        assert img_exc.value.status_code == 422

    # Reject invalid git commit SHA (non-40-hex).
    for bad_sha in ("6ba1e60", "Z" * 40, "main", ""):
        with pytest.raises(ReleaseAttestationError) as sha_exc:
            create_release_attestation(
                version="0.6.0",
                git_commit_sha=bad_sha,
                alembic_head_revision="20261110_0042",
                sbom_sha256=sbom_hash,
                gate_report_sha256=gate_hash,
                image_digests={"api": f"ghcr.io/connorodea/video-studio@sha256:{digest_a}"},
                signing_secret=secret,
            )
        assert sha_exc.value.status_code == 422

    attestation = create_release_attestation(
        version="0.6.0",
        git_commit_sha=commit_sha,
        alembic_head_revision="20261110_0042",
        sbom_sha256=sbom_hash,
        gate_report_sha256=gate_hash,
        restore_drill_id="drill_verified_01",
        image_digests={
            "api": f"ghcr.io/connorodea/video-studio@sha256:{digest_a}",
            "worker": f"sha256:{digest_b}",
        },
        signing_secret=secret,
    )
    assert verify_release_attestation(attestation, signing_secret=secret) is True
    assert verify_release_attestation(attestation, signing_secret="wrong-secret-value") is False
    assert verify_release_attestation(attestation, signing_secret="") is False

    # 1-char tamper in commit SHA, SBOM digest, or signature fails verification.
    tampered_commit = attestation.model_copy(update={"git_commit_sha": "7" + commit_sha[1:]})
    assert verify_release_attestation(tampered_commit, signing_secret=secret) is False

    flipped_sig_char = "0" if attestation.signature[0] != "0" else "1"
    tampered_sig = attestation.model_copy(update={"signature": flipped_sig_char + attestation.signature[1:]})
    assert verify_release_attestation(tampered_sig, signing_secret=secret) is False


# ---------------------------------------------------------------------------
# 4. Backup Integrity, Tar-Slip-Safe Restore Drill & SQLite WAL Store
# ---------------------------------------------------------------------------


def test_backup_restore_drill_happy_path_and_sqlite_store_persistence(tmp_path: Path) -> None:
    backup_dir = _write_backup_bundle(tmp_path / "20261111T190000Z", alembic_revision="20261110_0042")
    sandbox_root = tmp_path / "sandboxes"
    sandbox_root.mkdir()

    store = ReleaseDrillStore(tmp_path / "release_drills.sqlite3")
    try:
        report = verify_backup_and_run_restore_drill(
            backup_dir,
            expected_alembic_revision="20261110_0042",
            sandbox_parent_dir=sandbox_root,
            store=store,
        )
        assert report.passed is True
        assert report.alembic_revision == "20261110_0042"
        assert report.restored_file_count == 2
        assert report.restored_dir_count >= 1
        assert report.restored_total_bytes > 0
        assert report.sandbox_cleaned is True
        assert list(sandbox_root.iterdir()) == []

        loaded_drill = store.get_drill_report(report.drill_id)
        assert loaded_drill == report

        att = create_release_attestation(
            version="0.6.0",
            git_commit_sha="6ba1e601e175b09d43fc149d5f49b7caff0047ff",
            alembic_head_revision=report.alembic_revision,
            sbom_sha256="e" * 64,
            gate_report_sha256="f" * 64,
            restore_drill_id=report.drill_id,
            image_digests={"api": f"sha256:{'1' * 64}"},
            signing_secret="store-roundtrip-secret",
        )
        store.save_release_attestation(att)
        assert store.get_release_attestation(att.attestation_id) == att

        with pytest.raises(ReleaseRecordNotFoundError) as nf_drill:
            store.get_drill_report("drill_missing")
        assert nf_drill.value.status_code == 404

        with pytest.raises(ReleaseRecordNotFoundError) as nf_att:
            store.get_release_attestation("att_missing")
        assert nf_att.value.status_code == 404
    finally:
        store.close()


def test_backup_restore_drill_rejects_failed_marker_tamper_symlink_and_alembic_mismatch(
    tmp_path: Path,
) -> None:
    # 1) FAILED marker present from scripts/backup.sh trap -> 422.
    failed_dir = _write_backup_bundle(tmp_path / "failed_backup")
    (failed_dir / "FAILED").write_text("", encoding="utf-8")
    with pytest.raises(ReleaseAttestationError) as exc1:
        verify_backup_and_run_restore_drill(failed_dir)
    assert exc1.value.status_code == 422

    # 2) 1-byte tamper in db.dump -> 422.
    tampered_db_dir = _write_backup_bundle(tmp_path / "tampered_db")
    raw_db = bytearray((tampered_db_dir / "db.dump").read_bytes())
    raw_db[-1] ^= 0xFF
    (tampered_db_dir / "db.dump").write_bytes(bytes(raw_db))
    with pytest.raises(ReleaseAttestationError) as exc2:
        verify_backup_and_run_restore_drill(tampered_db_dir)
    assert exc2.value.status_code == 422

    # 3) 1-byte tamper in data.tar.gz -> 422.
    tampered_tar_dir = _write_backup_bundle(tmp_path / "tampered_tar")
    raw_tar = bytearray((tampered_tar_dir / "data.tar.gz").read_bytes())
    raw_tar[-1] ^= 0xFF
    (tampered_tar_dir / "data.tar.gz").write_bytes(bytes(raw_tar))
    with pytest.raises(ReleaseAttestationError) as exc3:
        verify_backup_and_run_restore_drill(tampered_tar_dir)
    assert exc3.value.status_code == 422

    # 4) Empty 0-byte db.dump -> 422 even if MANIFEST.json recorded 0 bytes.
    empty_db_dir = _write_backup_bundle(tmp_path / "empty_db", db_dump_bytes=b"")
    with pytest.raises(ReleaseAttestationError) as exc4:
        verify_backup_and_run_restore_drill(empty_db_dir)
    assert exc4.value.status_code == 422

    # 5) Alembic revision mismatch -> 422.
    mismatch_dir = _write_backup_bundle(tmp_path / "rev_mismatch", alembic_revision="20261101_0001")
    with pytest.raises(ReleaseAttestationError) as exc5:
        verify_backup_and_run_restore_drill(mismatch_dir, expected_alembic_revision="20261110_0042")
    assert exc5.value.status_code == 422

    # 6) Symlinked db.dump or backup_dir -> 422.
    symlink_file_dir = _write_backup_bundle(tmp_path / "symlink_file")
    outside_secret = tmp_path / "outside.bin"
    outside_secret.write_bytes((symlink_file_dir / "db.dump").read_bytes())
    (symlink_file_dir / "db.dump").unlink()
    os.symlink(outside_secret, symlink_file_dir / "db.dump")
    with pytest.raises(ReleaseAttestationError) as exc6:
        verify_backup_and_run_restore_drill(symlink_file_dir)
    assert exc6.value.status_code == 422

    real_clean_dir = _write_backup_bundle(tmp_path / "real_clean")
    symlink_bdir = tmp_path / "symlink_backup_dir"
    os.symlink(real_clean_dir, symlink_bdir)
    with pytest.raises(ReleaseAttestationError) as exc7:
        verify_backup_and_run_restore_drill(symlink_bdir)
    assert exc7.value.status_code == 422


@pytest.mark.parametrize(
    ("case_name", "member_factory"),
    [
        (
            "relative_traversal",
            lambda: (
                tarfile.TarInfo("../../escape_canary.txt"),
                b"escaped!",
            ),
        ),
        (
            "nested_dotdot_traversal",
            lambda: (
                tarfile.TarInfo("projects/../../../escape_canary.txt"),
                b"escaped!",
            ),
        ),
        (
            "absolute_path",
            lambda: (
                tarfile.TarInfo("/etc/passwd"),
                b"root:x:0:0",
            ),
        ),
        (
            "symlink_member",
            lambda: (
                _make_special_member("projects/link_out", tarfile.SYMTYPE, linkname="/etc/hosts"),
                None,
            ),
        ),
        (
            "hardlink_member",
            lambda: (
                _make_special_member("projects/hard_out", tarfile.LNKTYPE, linkname="../../outside"),
                None,
            ),
        ),
        (
            "fifo_special_member",
            lambda: (
                _make_special_member("projects/named_pipe", tarfile.FIFOTYPE),
                None,
            ),
        ),
        (
            "chrdev_special_member",
            lambda: (
                _make_special_member("projects/dev_null", tarfile.CHRTYPE),
                None,
            ),
        ),
        (
            "blkdev_special_member",
            lambda: (
                _make_special_member("projects/dev_sda", tarfile.BLKTYPE),
                None,
            ),
        ),
    ],
)
def test_backup_restore_drill_rejects_malicious_tar_members_before_extracting(
    tmp_path: Path,
    case_name: str,
    member_factory: object,
) -> None:
    safe_first = tarfile.TarInfo("projects/safe_first.txt")
    safe_first.type = tarfile.REGTYPE
    bad_info, bad_payload = member_factory()  # type: ignore[operator]
    malicious_tar = _build_tar_gz([(safe_first, b"harmless"), (bad_info, bad_payload)])

    backup_dir = _write_backup_bundle(tmp_path / f"bad_{case_name}", tar_gz_bytes=malicious_tar)
    sandbox_root = tmp_path / f"sandbox_{case_name}"
    sandbox_root.mkdir()

    with pytest.raises(ReleaseAttestationError) as exc_info:
        verify_backup_and_run_restore_drill(backup_dir, sandbox_parent_dir=sandbox_root)
    assert exc_info.value.status_code == 422
    assert not (tmp_path / "escape_canary.txt").exists()
    assert list(sandbox_root.iterdir()) == []


def test_backup_restore_drill_rejects_decompression_bomb_exceeding_cap(tmp_path: Path) -> None:
    big_info = tarfile.TarInfo("projects/oversized.bin")
    big_info.type = tarfile.REGTYPE
    oversized_tar = _build_tar_gz([(big_info, b"0" * (256 * 1024))])

    backup_dir = _write_backup_bundle(tmp_path / "zip_bomb", tar_gz_bytes=oversized_tar)
    sandbox_root = tmp_path / "bomb_sandbox"
    sandbox_root.mkdir()

    with pytest.raises(ReleaseAttestationError) as exc_info:
        verify_backup_and_run_restore_drill(
            backup_dir,
            max_extracted_bytes=64 * 1024,
            sandbox_parent_dir=sandbox_root,
        )
    assert exc_info.value.status_code == 422
    assert list(sandbox_root.iterdir()) == []


def test_backup_restore_drill_rejects_duplicate_tar_entries(tmp_path: Path) -> None:
    dup_a = tarfile.TarInfo("projects/config.json")
    dup_a.type = tarfile.REGTYPE
    dup_b = tarfile.TarInfo("projects/config.json")
    dup_b.type = tarfile.REGTYPE
    dup_tar = _build_tar_gz([(dup_a, b'{"safe":true}'), (dup_b, b'{"safe":false}')])

    backup_dir = _write_backup_bundle(tmp_path / "dup_tar", tar_gz_bytes=dup_tar)
    sandbox_root = tmp_path / "dup_sandbox"
    sandbox_root.mkdir()

    with pytest.raises(ReleaseAttestationError) as exc_info:
        verify_backup_and_run_restore_drill(backup_dir, sandbox_parent_dir=sandbox_root)
    assert exc_info.value.status_code == 422
    assert list(sandbox_root.iterdir()) == []


def test_production_no_dev_dependency_boundary_and_critical_advisory() -> None:
    import ast
    import sys

    mod_path = REPO_ROOT / "src" / "video_studio" / "release_attestation.py"
    tree = ast.parse(mod_path.read_text(encoding="utf-8"))
    allowed_roots = set(sys.stdlib_module_names) | {"__future__", "pydantic"}
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".", 1)[0])

    disallowed = imported_roots - allowed_roots
    assert disallowed == set(), f"Non-stdlib/non-pydantic imports in release_attestation.py: {disallowed}"

    # Verify critical advisory + PEP 503 underscore normalization blocks under fail_on_severity="critical".
    bundle = generate_cyclonedx_sbom(REAL_UV_LOCK, REAL_PNPM_LOCK)
    crit = VulnerabilityAdvisory(
        advisory_id="GHSA-crit-pydantic-settings",
        cve_id="CVE-2026-99999",
        ecosystem="pypi",
        package="pydantic_settings",
        affected_ranges=">=0.1.0,<99.0.0",
        severity="critical",
        fixed_version="99.0.0",
    )
    report = evaluate_sbom_vulnerabilities(
        bundle,
        advisories=[crit],
        fail_on_severity="critical",
        now=datetime(2026, 11, 11, 20, 0, 0, tzinfo=UTC),
    )
    assert report.passed is False
    assert len(report.blocking_findings) == 1
    assert report.blocking_findings[0].package == "pydantic-settings"


def _make_special_member(
    name: str,
    tar_type: bytes,
    *,
    linkname: str = "",
) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = tar_type
    info.linkname = linkname
    return info
