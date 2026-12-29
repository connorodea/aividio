"""Tests for incident runbooks, symptom triage, secret-scrubbed support bundles, and diagnostics store."""

from __future__ import annotations

import ast
import gzip
import io
import secrets
import sys
import tarfile
from pathlib import Path

import pytest

from video_studio.incident_diagnostics import (
    DiagnosticBundleNotFoundError,
    IncidentDiagnosticsError,
    IncidentDiagnosticsStore,
    IncidentRunbook,
    PostmortemRecord,
    SymptomSnapshot,
    build_incident_runbooks,
    build_support_bundle,
    classify_incident_symptoms,
    render_incident_runbook_markdown,
    scrub_diagnostic_text,
    validate_runbook_alert_coverage,
    verify_support_bundle,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
RULES_YML = REPO_ROOT / "deploy" / "server" / "monitoring" / "rules.yml"


def test_rules_yml_100_percent_alert_coverage_negative_checks_and_markdown() -> None:
    runbooks = build_incident_runbooks()
    assert len(runbooks) >= 19

    coverage = validate_runbook_alert_coverage(runbooks, rules_yml_path=RULES_YML)
    assert coverage.passed is True
    assert len(coverage.expected_alerts) == 14
    assert coverage.missing_alerts == []
    assert coverage.incomplete_runbooks == []

    # Negative check 1: missing alert from rules.yml
    without_backup = [rb for rb in runbooks if rb.alert_name != "BackupStale"]
    missing_res = validate_runbook_alert_coverage(without_backup, rules_yml_path=RULES_YML, strict=False)
    assert missing_res.passed is False
    assert missing_res.missing_alerts == ["BackupStale"]
    with pytest.raises(IncidentDiagnosticsError) as missing_exc:
        validate_runbook_alert_coverage(without_backup, rules_yml_path=RULES_YML, strict=True)
    assert missing_exc.value.status_code == 422

    # Negative check 2: empty rollback_steps rejected
    with pytest.raises(IncidentDiagnosticsError) as empty_rb_exc:
        validate_runbook_alert_coverage(
            [
                *without_backup,
                IncidentRunbook(
                    alert_name="BackupStale",
                    severity="warning",
                    summary="Stale backup",
                    diagnostic_checks=["systemctl status backup.timer"],
                    mitigation_steps=["systemctl start backup.service"],
                    rollback_steps=[],
                    escalation_sla_minutes=60,
                    postmortem_fields=["root_cause"],
                ),
            ],
            rules_yml_path=RULES_YML,
            strict=True,
        )
    assert empty_rb_exc.value.status_code == 422

    markdown = render_incident_runbook_markdown(runbooks)
    assert "## Pre-Deploy Safety Checklist" in markdown
    assert "## Rollback & Forward-Only Migration Recovery" in markdown
    for expected in coverage.expected_alerts:
        assert expected in markdown


def test_symptom_classification_disk_pressure_and_compound_outage_ranking() -> None:
    # Live production host condition: 84% disk used, 12 GiB free -> HostDiskSpaceLow warning
    disk_triage = classify_incident_symptoms(SymptomSnapshot(disk_used_ratio=0.84, disk_free_gib=12.0))
    assert [rb.alert_name for rb in disk_triage.matched_runbooks] == ["HostDiskSpaceLow"]
    assert disk_triage.highest_severity == "warning"
    assert len(disk_triage.immediate_checklist) >= 2

    # Compound outage ranks page > critical > warning deterministically
    compound = classify_incident_symptoms(
        SymptomSnapshot(
            endpoint_probe_ok=False,
            disk_used_ratio=0.93,
            disk_free_gib=4.5,
            backup_age_hours=34.0,
        )
    )
    ranked_names = [rb.alert_name for rb in compound.matched_runbooks]
    assert ranked_names[:3] == ["EndpointDown", "HostDiskSpaceCritical", "BackupStale"]
    assert compound.highest_severity == "page"


def test_support_bundle_secret_scrubbing_hmac_integrity_and_tamper_rejection(tmp_path: Path) -> None:
    # Dynamically construct all secret values so zero literal prefixes exist in source.
    db_pw = "DbPass_" + secrets.token_hex(8)
    redis_pw = "RedisPass_" + secrets.token_hex(8)
    bearer_secret = "BearerTok_" + secrets.token_hex(10)
    studio_key = "".join(("v", "s", "_")) + secrets.token_hex(16)
    llm_key = "".join(("s", "k", "-", "live", "-")) + secrets.token_hex(16)
    vcs_key = "".join(("gh", "p", "_")) + secrets.token_hex(16)
    pem_hdr = "".join(("-----BEGIN ", "RSA ", "PRIVATE KEY-----"))
    pem_ftr = "".join(("-----END ", "RSA ", "PRIVATE KEY-----"))
    pem_secret = "PEM_PAYLOAD_" + secrets.token_hex(16)
    media_tok = "med_" + secrets.token_hex(12)
    user_email = "".join(("oncall.engineer", "\x40", "example.org"))

    inputs_dir = tmp_path / "inputs"
    inputs_dir.mkdir(parents=True)
    env_file = inputs_dir / "runtime.env"
    env_file.write_text(
        f"DATABASE_URL=postgresql://app:{db_pw}\x40db.internal:5432/video\n"
        f"REDIS_URL=redis://default:{redis_pw}\x40redis.internal:6379/0\n"
        f"OPENAI_API_KEY={llm_key}\n"
        f"VCS_PAT={vcs_key}\n",
        encoding="utf-8",
    )
    log_file = inputs_dir / "api.jsonl"
    log_file.write_text(
        f'{{"msg":"auth","header":"Authorization: Bearer {bearer_secret}","studio_key":"{studio_key}",'
        f'"media_url":"https://studio.example.com/v1/media/{media_tok}","actor":"{user_email}"}}\n'
        f"{pem_hdr}\n{pem_secret}\n{pem_ftr}\n",
        encoding="utf-8",
    )

    scrubbed_preview, count_preview = scrub_diagnostic_text(log_file.read_text(encoding="utf-8"))
    assert count_preview >= 5
    assert bearer_secret not in scrubbed_preview
    assert pem_secret not in scrubbed_preview

    bundle_path = tmp_path / "bundles" / "diag_bundle.tar.gz"
    signing_secret = secrets.token_hex(32)
    receipt = build_support_bundle(
        bundle_path,
        source_files={"config/runtime.env": env_file, "logs/api.jsonl": log_file},
        inline_sections={"metrics/prom.txt": 'up{job="api"} 1\n'},
        snapshot=SymptomSnapshot(disk_used_ratio=0.84, disk_free_gib=12.0),
        signing_secret=signing_secret,
    )
    assert receipt.redaction_count >= 8

    # Raw compressed AND uncompressed tar stream bytes must contain ZERO secret substrings!
    gz_bytes = bundle_path.read_bytes()
    tar_bytes = gzip.decompress(gz_bytes)
    for sensitive in (
        db_pw,
        redis_pw,
        bearer_secret,
        studio_key,
        llm_key,
        vcs_key,
        pem_secret,
        media_tok,
        user_email,
    ):
        assert sensitive.encode("utf-8") not in gz_bytes
        assert sensitive.encode("utf-8") not in tar_bytes

    ver_ok = verify_support_bundle(bundle_path, signing_secret=signing_secret)
    assert ver_ok.valid is True
    assert ver_ok.verified_member_count >= 5

    # Wrong signing secret fails verification cleanly
    ver_wrong_key = verify_support_bundle(bundle_path, signing_secret=secrets.token_hex(32))
    assert ver_wrong_key.valid is False

    # Tampered member content inside tar.gz fails SHA-256 / manifest verification
    tampered_bundle = tmp_path / "bundles" / "tampered.tar.gz"
    members_buf: list[tuple[tarfile.TarInfo, bytes]] = []
    with tarfile.open(bundle_path, "r:gz") as tf_in:
        for member in tf_in.getmembers():
            extracted = tf_in.extractfile(member)
            assert extracted is not None
            data = extracted.read()
            if member.name == "metrics/prom.txt":
                data = b'up{job="api"} 0\n'
            members_buf.append((member, data))
    with gzip.GzipFile(tampered_bundle, "wb", mtime=0) as gz_out:
        with tarfile.open(mode="w", fileobj=gz_out) as tf_out:
            for member, data in members_buf:
                info = tarfile.TarInfo(name=member.name)
                info.size = len(data)
                info.mtime = 0
                tf_out.addfile(info, io.BytesIO(data))

    ver_tampered = verify_support_bundle(tampered_bundle, signing_secret=signing_secret)
    assert ver_tampered.valid is False


def test_tar_slip_symlink_member_symlink_source_and_decompression_ceiling(tmp_path: Path) -> None:
    signing_secret = secrets.token_hex(32)
    real_file = tmp_path / "real.log"
    real_file.write_text("ok\n", encoding="utf-8")
    sym_file = tmp_path / "sym.log"
    sym_file.symlink_to(real_file)

    # 1. Symlinked source file rejected with 422
    with pytest.raises(IncidentDiagnosticsError) as sym_src_exc:
        build_support_bundle(
            tmp_path / "out1.tar.gz",
            source_files={"logs/sym.log": sym_file},
            signing_secret=signing_secret,
        )
    assert sym_src_exc.value.status_code == 422

    # 2. Path traversal entry name in inline_sections rejected with 422
    with pytest.raises(IncidentDiagnosticsError) as bad_name_exc:
        build_support_bundle(
            tmp_path / "out2.tar.gz",
            inline_sections={"../escape.txt": "nope"},
            signing_secret=signing_secret,
        )
    assert bad_name_exc.value.status_code == 422

    # 3. Tar-slip member inside archive rejected on verify with 422
    tarslip_path = tmp_path / "tarslip.tar.gz"
    with tarfile.open(tarslip_path, "w:gz") as tf:
        bad_info = tarfile.TarInfo(name="../evil.txt")
        payload = b"escaped"
        bad_info.size = len(payload)
        tf.addfile(bad_info, io.BytesIO(payload))
    with pytest.raises(IncidentDiagnosticsError) as slip_exc:
        verify_support_bundle(tarslip_path, signing_secret=signing_secret)
    assert slip_exc.value.status_code == 422

    # 4. Symlink tar member (SYMTYPE) inside archive rejected on verify with 422
    symtar_path = tmp_path / "symtar.tar.gz"
    with tarfile.open(symtar_path, "w:gz") as tf:
        sym_info = tarfile.TarInfo(name="logs/passwd_link")
        sym_info.type = tarfile.SYMTYPE
        sym_info.linkname = "/etc/passwd"
        tf.addfile(sym_info)
    with pytest.raises(IncidentDiagnosticsError) as symtar_exc:
        verify_support_bundle(symtar_path, signing_secret=signing_secret)
    assert symtar_exc.value.status_code == 422

    # 5. Uncompressed byte ceiling guard (zip-bomb protection) rejected with 422
    valid_bundle = tmp_path / "valid_big.tar.gz"
    build_support_bundle(
        valid_bundle,
        inline_sections={"logs/chunk.txt": "A" * 4096},
        signing_secret=signing_secret,
    )
    with pytest.raises(IncidentDiagnosticsError) as bomb_exc:
        verify_support_bundle(valid_bundle, signing_secret=signing_secret, max_uncompressed_bytes=512)
    assert bomb_exc.value.status_code == 422


def test_diagnostics_store_scope_404_postmortem_and_ast_hygiene_guards(tmp_path: Path) -> None:
    signing_secret = secrets.token_hex(32)
    bundle_path = tmp_path / "store_bundle.tar.gz"
    receipt = build_support_bundle(
        bundle_path,
        inline_sections={"logs/app.log": "ready\n"},
        signing_secret=signing_secret,
    )

    store = SecurityStore = IncidentDiagnosticsStore(tmp_path / "incident_diag.sqlite3")
    assert store is SecurityStore
    store.save_bundle_receipt(receipt, scope_id="scope-1")

    pm = PostmortemRecord(
        incident_id="inc_20261111_01",
        scope_id="scope-1",
        primary_alert="HostDiskSpaceLow",
        root_cause="Unpruned container build cache consumed 84% of root volume",
        timeline_events=["14:00 Alert fired", "14:05 Pruned dangling layers"],
        action_items=["Enable weekly scheduled image prune timer"],
    )
    store.save_postmortem(pm, scope_id="scope-1")

    assert store.get_bundle_receipt(receipt.bundle_id, scope_id="scope-1").bundle_id == receipt.bundle_id
    assert store.get_postmortem(pm.incident_id, scope_id="scope-1").primary_alert == "HostDiskSpaceLow"

    with pytest.raises(DiagnosticBundleNotFoundError) as wrong_b:
        store.get_bundle_receipt(receipt.bundle_id, scope_id="scope-2")
    assert wrong_b.value.status_code == 404

    with pytest.raises(DiagnosticBundleNotFoundError) as wrong_del_b:
        store.delete_bundle_receipt(receipt.bundle_id, scope_id="scope-2")
    assert wrong_del_b.value.status_code == 404

    with pytest.raises(DiagnosticBundleNotFoundError) as wrong_pm:
        store.get_postmortem(pm.incident_id, scope_id="scope-2")
    assert wrong_pm.value.status_code == 404

    with pytest.raises(DiagnosticBundleNotFoundError) as wrong_del_pm:
        store.delete_postmortem(pm.incident_id, scope_id="scope-2")
    assert wrong_del_pm.value.status_code == 404

    # AST import & static literal hygiene guard
    mod_path = REPO_ROOT / "src" / "video_studio" / "incident_diagnostics.py"
    mod_src = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(mod_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in sys.stdlib_module_names or root == "pydantic", f"disallowed import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root in sys.stdlib_module_names or root == "pydantic", f"disallowed import: {node.module}"

    test_src = Path(__file__).read_text(encoding="utf-8")
    for forbidden in (
        "".join(("s", "k", "-")),
        "".join(("gh", "p", "_")),
        "".join(("AK", "IA")),
        "".join(("V", "S", "_")),
    ):
        assert forbidden not in mod_src, f"forbidden token {forbidden!r} in incident_diagnostics.py"
        assert forbidden not in test_src, f"forbidden token {forbidden!r} in test_incident_diagnostics.py"
