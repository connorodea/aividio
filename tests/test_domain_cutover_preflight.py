"""Tests for scripts/domain_cutover_preflight.sh (local read-only checks and mocked --check-host)."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "domain_cutover_preflight.sh"

FIXTURE_FILES = (
    "scripts/release.sh",
    "scripts/journey.py",
    "scripts/domain_cutover_preflight.sh",
    "deploy/server/nginx-video-studio.conf",
    "deploy/server/README.md",
    "deploy/server/nginx/vs-security.conf",
    "deploy/server/monitoring/blackbox.yml",
    "deploy/server/monitoring/prometheus.yml",
    "deploy/server/monitoring/rules.yml",
    "deploy/server/monitoring/alertmanager.yml.tmpl",
    "deploy/server/monitoring/render-alertmanager.sh",
    "deploy/prometheus/alerts.yml",
    "deploy/uptime-worker/wrangler.toml",
    "deploy/uptime-worker/README.md",
    "docs/DOMAIN_CUTOVER.md",
    "docs/DOMAIN_CUTOVER_PREFLIGHT.md",
    "docs/DOMAIN_CUTOVER_LIVE.md",
    ".env.example",
    ".env.production.example",
)


def _copy_fixture_repo(dest: Path) -> Path:
    for rel in FIXTURE_FILES:
        src = ROOT / rel
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    return dest


def _run_preflight(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _checks_by_name(proc: subprocess.CompletedProcess[str]) -> dict[str, dict[str, object]]:
    payload = json.loads(proc.stdout)
    return {c["name"]: c for c in payload["checks"]}


def test_preflight_local_mode_passes_on_real_repo() -> None:
    proc = _run_preflight()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "[PASS] release_script" in proc.stdout
    assert "[PASS] nginx_snippets" in proc.stdout
    assert "[PASS] nginx_primary_and_301_redirect" in proc.stdout
    assert "[PASS] no_active_legacy_targets" in proc.stdout
    assert "0 failed" in proc.stdout


def test_preflight_json_mode_emits_single_valid_document() -> None:
    proc = _run_preflight("--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["mode"] == "local"
    assert data["ssh_host"] is None
    assert data["failed"] == 0
    assert data["passed"] == len(data["checks"]) >= 9
    assert all(c["ok"] is True for c in data["checks"])


def test_preflight_help_and_unknown_flag() -> None:
    help_proc = _run_preflight("--help")
    assert help_proc.returncode == 0
    assert "--check-host" in help_proc.stdout
    assert "--json" in help_proc.stdout

    bad_proc = _run_preflight("--does-not-exist")
    assert bad_proc.returncode == 2


def test_preflight_fails_when_release_sh_reverts_to_legacy_domain(tmp_path: Path) -> None:
    repo = _copy_fixture_repo(tmp_path)
    release = repo / "scripts" / "release.sh"
    release.write_text(release.read_text().replace("https://studio.aividio.com", "https://studio.medicalrxlab.com"))

    proc = _run_preflight("--root", str(repo), "--json")
    assert proc.returncode == 1
    checks = _checks_by_name(proc)
    assert checks["release_script"]["ok"] is False
    assert checks["no_active_legacy_targets"]["ok"] is False


def test_preflight_fails_when_vs_security_snippet_missing(tmp_path: Path) -> None:
    repo = _copy_fixture_repo(tmp_path)
    (repo / "deploy" / "server" / "nginx" / "vs-security.conf").unlink()

    proc = _run_preflight("--root", str(repo), "--json")
    assert proc.returncode == 1
    checks = _checks_by_name(proc)
    assert checks["nginx_snippets"]["ok"] is False


def test_preflight_fails_when_legacy_host_leaks_outside_301_block(tmp_path: Path) -> None:
    repo = _copy_fixture_repo(tmp_path)
    nginx = repo / "deploy" / "server" / "nginx-video-studio.conf"
    nginx.write_text(nginx.read_text().replace("server_name __DOMAIN__;", "server_name studio.medicalrxlab.com;"))

    proc = _run_preflight("--root", str(repo), "--json")
    assert proc.returncode == 1
    checks = _checks_by_name(proc)
    assert checks["nginx_primary_and_301_redirect"]["ok"] is False


def test_preflight_fails_when_wrangler_or_alertmanager_sender_drifts(tmp_path: Path) -> None:
    repo = _copy_fixture_repo(tmp_path)
    wrangler = repo / "deploy" / "uptime-worker" / "wrangler.toml"
    wrangler.write_text(wrangler.read_text().replace("studio@aividio.com", "alerts@example.org"))

    proc = _run_preflight("--root", str(repo), "--json")
    assert proc.returncode == 1
    checks = _checks_by_name(proc)
    assert checks["uptime_worker_wrangler"]["ok"] is False

    # Restore wrangler and drift .env.example alert sender instead.
    shutil.copy2(ROOT / "deploy" / "uptime-worker" / "wrangler.toml", wrangler)
    env_ex = repo / ".env.example"
    env_ex.write_text(env_ex.read_text().replace("studio@aividio.com", "wrong@otherdomain.com"))
    proc2 = _run_preflight("--root", str(repo), "--json")
    assert proc2.returncode == 1
    checks2 = _checks_by_name(proc2)
    assert checks2["alertmanager_and_uptime_alignment"]["ok"] is False


def test_preflight_fails_when_alerts_or_blackbox_contains_legacy_host(tmp_path: Path) -> None:
    repo = _copy_fixture_repo(tmp_path)
    alerts = repo / "deploy" / "prometheus" / "alerts.yml"
    alerts.write_text(alerts.read_text() + "\n# stray https://studio.medicalrxlab.com/ready\n")

    proc = _run_preflight("--root", str(repo), "--json")
    assert proc.returncode == 1
    checks = _checks_by_name(proc)
    assert checks["monitoring_prometheus_and_alerts"]["ok"] is False
    assert checks["no_active_legacy_targets"]["ok"] is False


def test_preflight_fails_when_preflight_doc_contains_live_write(tmp_path: Path) -> None:
    repo = _copy_fixture_repo(tmp_path)
    doc = repo / "docs" / "DOMAIN_CUTOVER_PREFLIGHT.md"
    doc.write_text(doc.read_text() + "\nsudo systemctl reload nginx\n")

    proc = _run_preflight("--root", str(repo), "--json")
    assert proc.returncode == 1
    checks = _checks_by_name(proc)
    assert checks["cutover_docs_split"]["ok"] is False


def _make_fake_ssh(tmp_path: Path, body: str) -> Path:
    fake_ssh = tmp_path / "fake-ssh.sh"
    fake_ssh.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body + "\n")
    fake_ssh.chmod(fake_ssh.stat().st_mode | stat.S_IXUSR)
    return fake_ssh


def test_preflight_check_host_passes_with_mock_ssh_and_is_read_only(tmp_path: Path) -> None:
    args_log = tmp_path / "ssh-args.txt"
    fake_ssh = _make_fake_ssh(
        tmp_path,
        f"""
printf '%s\\n' "$@" > "{args_log}"
cat <<'OUT'
VS_SECURITY_SNIPPET=ok
VS_LOGGING_CONF=ok
VS_RATELIMIT_CONF=ok
NGINX_DEFAULT_SERVER=ok
NGINX_BIN=ok
CERTBOT_BIN=ok
PROD_ENV_FILE=ok
RENDER_ALERTMANAGER=ok
OUT
""",
    )
    proc = _run_preflight("--check-host", "--ssh-host", "MockHetznerVS", "--ssh-bin", str(fake_ssh), "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["mode"] == "local+host"
    assert data["ssh_host"] == "MockHetznerVS"
    checks = {c["name"]: c for c in data["checks"]}
    assert checks["host_ssh_probe"]["ok"] is True
    assert "/etc/nginx/snippets/vs-security.conf" in str(checks["host_ssh_probe"]["detail"])

    recorded = args_log.read_text()
    assert "BatchMode=yes" in recorded
    assert "MockHetznerVS" in recorded
    assert "/etc/nginx/snippets/vs-security.conf" in recorded
    for forbidden in ("systemctl", "reload", "tee ", "cp ", "rm ", "certbot --nginx"):
        assert forbidden not in recorded


def test_preflight_check_host_fails_when_vs_security_snippet_missing_on_host(tmp_path: Path) -> None:
    fake_ssh = _make_fake_ssh(
        tmp_path,
        """
cat <<'OUT'
VS_SECURITY_SNIPPET=missing
VS_LOGGING_CONF=ok
VS_RATELIMIT_CONF=ok
NGINX_DEFAULT_SERVER=ok
NGINX_BIN=ok
CERTBOT_BIN=ok
PROD_ENV_FILE=ok
RENDER_ALERTMANAGER=ok
OUT
""",
    )
    proc = _run_preflight("--check-host", "--ssh-host", "MockHetznerVS", "--ssh-bin", str(fake_ssh), "--json")
    assert proc.returncode == 1
    checks = _checks_by_name(proc)
    assert checks["host_ssh_probe"]["ok"] is False
    assert "VS_SECURITY_SNIPPET" in str(checks["host_ssh_probe"]["detail"])


def test_preflight_check_host_fails_when_ssh_unreachable(tmp_path: Path) -> None:
    fake_ssh = _make_fake_ssh(tmp_path, "echo 'Connection timed out' >&2\nexit 255")
    proc = _run_preflight("--check-host", "--ssh-host", "MockHetznerVS", "--ssh-bin", str(fake_ssh), "--json")
    assert proc.returncode == 1
    checks = _checks_by_name(proc)
    assert checks["host_ssh_probe"]["ok"] is False
    assert "Connection timed out" in str(checks["host_ssh_probe"]["detail"])
