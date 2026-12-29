"""Tests for git history secret scanning, supply-chain license/AST compliance, and scan attestations."""

from __future__ import annotations

import ast
import hashlib
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from video_studio.security_scanner import (
    PackageLicenseInput,
    SecurityScanError,
    SecurityScanNotFoundError,
    SecurityScanStore,
    audit_supply_chain_compliance,
    classify_license_policy,
    parse_gitleaksignore,
    scan_git_history_secrets,
    scan_working_tree_secrets,
    sign_security_scan_attestation,
    verify_security_scan_attestation,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def test_git_history_catches_deleted_secret_with_zero_raw_secret_echo(tmp_path: Path) -> None:
    repo = tmp_path / "hist_repo"
    repo.mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test Runner")
    _git(repo, "config", "user.email", "runner@example.invalid")

    # Assemble synthetic credentials dynamically at runtime so static grep sees 0 prefixes.
    tok_prefix = "".join(("s", "k", "-", "live", "-"))
    raw_api_secret = tok_prefix + "Q9mRt7Vx2Lp8Kz4Nw6Yb3Jc5Hd8Fg1Zx"
    pem_begin = "".join(("-----BEGIN ", "RSA ", "PRIVATE KEY-----"))
    pem_end = "".join(("-----END ", "RSA ", "PRIVATE KEY-----"))
    pem_material = "MIIEpAIBAAKCAQEA7V9xRt2Lp8Kz4Nw6Yb3Jc5Hd8Fg1Qw9Er4Ty7Ui2Op5As8Df"

    env_dir = repo / "config"
    env_dir.mkdir(parents=True)
    (env_dir / "credentials.env").write_text(
        f"# Service config\nPROVIDER_KEY={raw_api_secret}\n",
        encoding="utf-8",
    )
    certs_dir = repo / "certs"
    certs_dir.mkdir(parents=True)
    (certs_dir / "service.pem").write_text(
        f"{pem_begin}\n{pem_material}\n{pem_end}\n",
        encoding="utf-8",
    )
    _git(repo, "add", "config/credentials.env", "certs/service.pem")
    _git(repo, "commit", "-m", "feat: initial service config")
    commit_1 = _git(repo, "rev-parse", "HEAD")

    # Commit #2 removes the PEM file and scrubs the credential from the working tree.
    (certs_dir / "service.pem").unlink()
    (env_dir / "credentials.env").write_text("# Service config\nPROVIDER_KEY=\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "fix: remove leaked credentials from working tree")
    commit_2 = _git(repo, "rev-parse", "HEAD")
    assert commit_1 != commit_2

    wt_report = scan_working_tree_secrets(repo)
    assert wt_report.passed is True
    assert wt_report.findings == []

    hist_report = scan_git_history_secrets(repo)
    assert hist_report.passed is False
    assert hist_report.commits_scanned == 2

    expected_sha256 = hashlib.sha256(raw_api_secret.encode("utf-8")).hexdigest()
    env_findings = [f for f in hist_report.findings if f.file_path == "config/credentials.env"]
    assert len(env_findings) == 1
    assert env_findings[0].commit_sha == commit_1
    assert env_findings[0].line_number == 2
    assert env_findings[0].secret_sha256 == expected_sha256

    pem_findings = [f for f in hist_report.findings if f.file_path == "certs/service.pem"]
    assert len(pem_findings) >= 1
    assert pem_findings[0].commit_sha == commit_1
    assert pem_findings[0].line_number == 1

    # Zero raw secret bytes in JSON or SQLite database + WAL files!
    serialized_json = hist_report.model_dump_json()
    assert raw_api_secret not in serialized_json
    assert pem_material not in serialized_json

    db_path = tmp_path / "scan_store.sqlite3"
    store = SecurityScanStore(db_path)
    store.save_history_report(hist_report, scope_id="sec-audit")

    for candidate_db in tmp_path.glob("scan_store.sqlite3*"):
        raw_bytes = candidate_db.read_bytes()
        assert raw_api_secret.encode("utf-8") not in raw_bytes
        assert pem_material.encode("utf-8") not in raw_bytes


def test_gitleaksignore_suppression_stale_tracking_and_symlink_rejection(tmp_path: Path) -> None:
    repo = tmp_path / "ignore_repo"
    repo.mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test Runner")
    _git(repo, "config", "user.email", "runner@example.invalid")

    gh_tok = "".join(("gh", "p", "_")) + "A7b9C2d4E6f8G1h3J5k7L9m2N4p6Q8r1S3t5"
    (repo / "deploy.sh").write_text(f"#!/bin/sh\nexport VCS_TOKEN={gh_tok}\n", encoding="utf-8")
    _git(repo, "add", "deploy.sh")
    _git(repo, "commit", "-m", "chore: add deploy script")
    commit_sha = _git(repo, "rev-parse", "HEAD")

    initial = scan_git_history_secrets(repo)
    assert initial.passed is False
    assert len(initial.findings) == 1
    finding = initial.findings[0]
    assert finding.fingerprint == f"{commit_sha}:deploy.sh:{finding.rule_id}:2"

    ignore_path = tmp_path / ".gitleaksignore"
    stale_fp = f"{commit_sha}:deploy.sh:nonexistent-rule:99"
    ignore_path.write_text(
        f"# Audited historical false positives\n{finding.fingerprint}\n{stale_fp}\n",
        encoding="utf-8",
    )

    suppressed = scan_git_history_secrets(repo, gitleaksignore_path=ignore_path)
    assert suppressed.passed is True
    assert suppressed.findings == []
    assert suppressed.ignored_fingerprint_count == 1
    assert stale_fp in suppressed.stale_ignore_entries

    # Symlinked .gitleaksignore and symlinked root_dir must fail closed with 422!
    sym_ignore = tmp_path / "symlink_gitleaksignore"
    sym_ignore.symlink_to(ignore_path)
    with pytest.raises(SecurityScanError) as sym_ign_exc:
        parse_gitleaksignore(sym_ignore)
    assert sym_ign_exc.value.status_code == 422

    sym_root = tmp_path / "symlink_root"
    sym_root.symlink_to(repo)
    with pytest.raises(SecurityScanError) as sym_root_exc:
        scan_working_tree_secrets(sym_root)
    assert sym_root_exc.value.status_code == 422


def test_live_filmfusion_worktree_secret_and_supply_chain_compliance() -> None:
    for subdir in ("src", "deploy", "scripts"):
        wt = scan_working_tree_secrets(REPO_ROOT / subdir)
        assert wt.passed is True, f"unexpected working-tree secret in {subdir}: {wt.findings}"

    hist = scan_git_history_secrets(
        REPO_ROOT,
        max_commits=40,
        gitleaksignore_path=REPO_ROOT / ".gitleaksignore",
    )
    assert hist.passed is True, f"unexpected history secret finding: {hist.findings}"
    assert hist.commits_scanned == 40

    compliance = audit_supply_chain_compliance(REPO_ROOT)
    assert compliance.passed is True, f"supply chain violations: {compliance.violations}"
    assert compliance.ast_copyleft_violations == []
    assert compliance.attribution_violations == []
    assert compliance.frontend_violations == []


def test_supply_chain_negative_fixtures_licenses_ast_attribution_and_pnpm(tmp_path: Path) -> None:
    # 1. License classifier policy checks
    assert classify_license_policy("AGPL-3.0-only", name="bad-agpl")[1] == "DENY"
    assert classify_license_policy("CC-BY-NC-4.0", name="bad-nc")[1] == "DENY"
    assert classify_license_policy("PolyForm-Noncommercial-1.0.0", name="bad-poly")[1] == "DENY"
    assert classify_license_policy("GPL-3.0-or-later", name="bad-gpl")[1] == "DENY"
    assert classify_license_policy("LGPL-3.0-only", name="ok-lgpl")[1] == "ALLOW"
    assert (
        classify_license_policy(
            "GPL-3.0-only",
            name="external-gpl-cli",
            allow_subprocess_only={"external-gpl-cli"},
        )[1]
        == "ALLOW"
    )

    # 2. Negative synthetic repository catching AST copyleft, missing attribution, denied Python dep, & HTTP tarball
    bad_repo = tmp_path / "bad_repo"
    (bad_repo / "src" / "video_studio" / "providers").mkdir(parents=True)
    (bad_repo / "web").mkdir(parents=True)

    (bad_repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\ndependencies = ["agpl-lib>=1.0"]\n',
        encoding="utf-8",
    )
    (bad_repo / "THIRD_PARTY_NOTICES.md").write_text(
        "# Third-party notices\nAnthropic, Strawberry, Voicebox included.\n",
        encoding="utf-8",
    )  # Missing MoneyPrinterTurbo!
    (bad_repo / "src" / "video_studio" / "script_text.py").write_text(
        '"""Missing attribution header comment."""\n',
        encoding="utf-8",
    )
    (bad_repo / "src" / "video_studio" / "providers" / "pixabay.py").write_text(
        "# Adapted from MoneyPrinterTurbo; full notice in THIRD_PARTY_NOTICES.md.\n",
        encoding="utf-8",
    )
    (bad_repo / "src" / "video_studio" / "bad_tts.py").write_text(
        "import phonemizer\n",
        encoding="utf-8",
    )
    (bad_repo / "web" / "package.json").write_text(
        '{"name": "web", "license": "MIT", "dependencies": {"evil-pkg": "http://insecure.example.com/evil.tgz"}}',
        encoding="utf-8",
    )
    (bad_repo / "web" / "pnpm-lock.yaml").write_text(
        "lockfileVersion: '9.0'\npackages:\n"
        "  evil-pkg@1.0.0:\n"
        "    resolution: {tarball: http://insecure.example.com/evil-1.0.0.tgz}\n",
        encoding="utf-8",
    )

    report = audit_supply_chain_compliance(
        bad_repo,
        python_packages=[
            PackageLicenseInput(name="agpl-lib", version="1.0.0", license_expression="AGPL-3.0-only"),
        ],
    )
    assert report.passed is False
    assert any(p.name == "agpl-lib" and p.verdict == "DENY" for p in report.python_packages)
    assert any("phonemizer" in v for v in report.ast_copyleft_violations)
    assert any("MoneyPrinterTurbo" in v for v in report.attribution_violations)
    assert any("script_text.py" in v for v in report.attribution_violations)
    assert any("http://" in v for v in report.frontend_violations)


def test_hmac_attestation_tamper_detection_scope_404_and_ast_hygiene_guards(tmp_path: Path) -> None:
    wt = scan_working_tree_secrets(REPO_ROOT / "scripts")
    hist = scan_git_history_secrets(
        REPO_ROOT,
        max_commits=5,
        gitleaksignore_path=REPO_ROOT / ".gitleaksignore",
    )
    comp = audit_supply_chain_compliance(REPO_ROOT)

    signing_key = secrets.token_hex(32)
    attestation = sign_security_scan_attestation(
        history_report=hist,
        working_tree_report=wt,
        compliance_report=comp,
        signing_key=signing_key,
        scope_id="scope-alpha",
    )
    assert verify_security_scan_attestation(attestation, signing_key=signing_key) is True

    tampered = attestation.model_copy(update={"overall_passed": False})
    assert verify_security_scan_attestation(tampered, signing_key=signing_key) is False

    store = SecurityScanStore(tmp_path / "attestations.sqlite3")
    store.save_attestation(attestation, scope_id="scope-alpha")
    loaded = store.get_attestation(attestation.attestation_id, scope_id="scope-alpha")
    assert loaded.signature_hex == attestation.signature_hex

    with pytest.raises(SecurityScanNotFoundError) as wrong_scope_exc:
        store.get_attestation(attestation.attestation_id, scope_id="scope-beta")
    assert wrong_scope_exc.value.status_code == 404

    with pytest.raises(SecurityScanNotFoundError) as del_scope_exc:
        store.delete_attestation(attestation.attestation_id, scope_id="scope-beta")
    assert del_scope_exc.value.status_code == 404

    with pytest.raises(SecurityScanNotFoundError) as hist_scope_exc:
        store.get_history_report(hist.scan_id, scope_id="scope-alpha")
    assert hist_scope_exc.value.status_code == 404

    # AST import guard (Python 3.13 stdlib + pydantic ONLY; zero packaging/cv2/sqlalchemy!)
    scanner_path = REPO_ROOT / "src" / "video_studio" / "security_scanner.py"
    scanner_src = scanner_path.read_text(encoding="utf-8")
    tree = ast.parse(scanner_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root != "packaging"
                assert root in sys.stdlib_module_names or root == "pydantic", f"disallowed import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert root != "packaging"
            assert root in sys.stdlib_module_names or root == "pydantic", f"disallowed import: {node.module}"

    # Static literal hygiene guard across BOTH files!
    test_src = Path(__file__).read_text(encoding="utf-8")
    forbidden_literals = (
        "".join(("s", "k", "-")),
        "".join(("gh", "p", "_")),
        "".join(("AK", "IA")),
        "".join(("V", "S", "_")),
    )
    for tok in forbidden_literals:
        assert tok not in scanner_src, f"forbidden literal token {tok!r} in security_scanner.py"
        assert tok not in test_src, f"forbidden literal token {tok!r} in test_security_scanner.py"
