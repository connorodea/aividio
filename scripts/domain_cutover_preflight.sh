#!/usr/bin/env bash
# Strictly read-only preflight checker for the studio.medicalrxlab.com -> studio.aividio.com cutover.
#
# Usage:
#   scripts/domain_cutover_preflight.sh [--json] [--root <dir>]
#   scripts/domain_cutover_preflight.sh --check-host [--ssh-host <host>] [--ssh-bin <cmd>] [--json]
#
# Local mode (default) performs ZERO network or SSH calls and modifies ZERO files.
# Optional --check-host runs a strictly read-only SSH probe confirming host prerequisites
# (including /etc/nginx/snippets/vs-security.conf) on HetznerVS without mutating state.
set -euo pipefail

CHECK_HOST=0
JSON_OUT=0
SSH_HOST="${VS_SSH_HOST:-HetznerVS}"
SSH_BIN="ssh"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

usage() {
  cat <<'EOF'
Usage: scripts/domain_cutover_preflight.sh [OPTIONS]

Read-only preflight for the studio.aividio.com domain cutover.

Options:
  --check-host         Run an optional read-only SSH probe on the target host
                       to verify /etc/nginx/snippets/vs-security.conf and nginx/certbot prerequisites.
  --ssh-host <host>    SSH host alias for --check-host (default: $VS_SSH_HOST or HetznerVS).
  --ssh-bin <cmd>      SSH binary to invoke for --check-host (default: ssh).
  --root <dir>         Repository root to inspect (default: parent of scripts/).
  --json               Emit a single JSON report document on stdout.
  -h, --help           Show this help message and exit.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check-host)
      CHECK_HOST=1
      shift
      ;;
    --ssh-host)
      [[ $# -ge 2 ]] || { echo "missing value for --ssh-host" >&2; exit 2; }
      SSH_HOST="$2"
      shift 2
      ;;
    --ssh-bin)
      [[ $# -ge 2 ]] || { echo "missing value for --ssh-bin" >&2; exit 2; }
      SSH_BIN="$2"
      shift 2
      ;;
    --root)
      [[ $# -ge 2 ]] || { echo "missing value for --root" >&2; exit 2; }
      ROOT="$2"
      shift 2
      ;;
    --json)
      JSON_OUT=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

HOST_PROBE_STATUS="skipped"
HOST_PROBE_OUTPUT=""
if (( CHECK_HOST )); then
  # Strictly read-only remote probe: checks file existence/readability and binaries only.
  # Never writes files, never prints secrets, never reloads nginx or invokes certbot.
  REMOTE_CMD='
    check_r() { if test -r "$2"; then printf "%s=ok\n" "$1"; else printf "%s=missing\n" "$1"; fi; }
    check_e() { if test -e "$2"; then printf "%s=ok\n" "$1"; else printf "%s=missing\n" "$1"; fi; }
    check_bin() { if command -v "$2" >/dev/null 2>&1; then printf "%s=ok\n" "$1"; else printf "%s=missing\n" "$1"; fi; }
    check_r VS_SECURITY_SNIPPET /etc/nginx/snippets/vs-security.conf
    check_r VS_LOGGING_CONF /etc/nginx/conf.d/vs-logging.conf
    check_r VS_RATELIMIT_CONF /etc/nginx/conf.d/vs-ratelimit.conf
    check_e NGINX_DEFAULT_SERVER /etc/nginx/sites-enabled/00-default
    check_bin NGINX_BIN nginx
    check_bin CERTBOT_BIN certbot
    check_e PROD_ENV_FILE /opt/video-studio/.env
    check_e RENDER_ALERTMANAGER /opt/video-studio/monitoring/render-alertmanager.sh
  '
  if HOST_PROBE_OUTPUT="$("$SSH_BIN" -o BatchMode=yes -o ConnectTimeout=10 "$SSH_HOST" "$REMOTE_CMD" 2>&1)"; then
    HOST_PROBE_STATUS="ok"
  else
    HOST_PROBE_STATUS="ssh_failed"
  fi
fi

PREFLIGHT_ROOT="$ROOT" \
PREFLIGHT_JSON="$JSON_OUT" \
PREFLIGHT_CHECK_HOST="$CHECK_HOST" \
PREFLIGHT_SSH_HOST="$SSH_HOST" \
PREFLIGHT_HOST_STATUS="$HOST_PROBE_STATUS" \
PREFLIGHT_HOST_OUTPUT="$HOST_PROBE_OUTPUT" \
python3 - <<'PY'
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

PRIMARY_HOST = "studio.aividio.com"
PRIMARY_URL = f"https://{PRIMARY_HOST}"
LEGACY_HOST = "studio.medicalrxlab.com"
EXPECTED_READY_URL = f"{PRIMARY_URL}/ready"
EXPECTED_ALERT_EMAIL = "studio@aividio.com"

root = Path(os.environ["PREFLIGHT_ROOT"]).resolve()
json_out = os.environ["PREFLIGHT_JSON"] == "1"
check_host = os.environ["PREFLIGHT_CHECK_HOST"] == "1"
ssh_host = os.environ["PREFLIGHT_SSH_HOST"]
host_status = os.environ["PREFLIGHT_HOST_STATUS"]
host_output = os.environ["PREFLIGHT_HOST_OUTPUT"]

checks: list[dict[str, object]] = []


def record(name: str, ok: bool, detail: str) -> None:
    checks.append({"name": name, "ok": ok, "detail": detail})


def read_text(rel: str) -> str | None:
    p = root / rel
    if not p.is_file():
        return None
    return p.read_text(encoding="utf-8", errors="replace")


def strip_nginx_comments(text: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def extract_nginx_server_blocks(stripped_text: str) -> list[str]:
    blocks: list[str] = []
    idx = 0
    pattern = re.compile(r"\bserver\s*\{")
    while True:
        match = pattern.search(stripped_text, idx)
        if not match:
            break
        start = match.start()
        depth = 0
        pos = match.end() - 1
        while pos < len(stripped_text):
            ch = stripped_text[pos]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    blocks.append(stripped_text[start : pos + 1])
                    idx = pos + 1
                    break
            pos += 1
        else:
            break
    return blocks


# 1. scripts/release.sh
release_txt = read_text("scripts/release.sh")
if release_txt is None:
    record("release_script", False, "scripts/release.sh is missing")
else:
    default_match = re.search(
        r'^SERVER_URL="\$\{VS_SERVER_URL:-(https://[^}]+)\}"',
        release_txt,
        re.M,
    )
    release_url = default_match.group(1) if default_match else ""
    has_legacy = "medicalrxlab" in release_txt.lower()
    if release_url == PRIMARY_URL and not has_legacy:
        record("release_script", True, f"SERVER_URL defaults to {release_url} (no legacy host)")
    else:
        record(
            "release_script",
            False,
            f"expected SERVER_URL default {PRIMARY_URL} without medicalrxlab (got {release_url!r}, legacy={has_legacy})",
        )

# 2. nginx snippets & 3. nginx primary + explicit 301 block
nginx_txt = read_text("deploy/server/nginx-video-studio.conf")
if nginx_txt is None:
    record("nginx_snippets", False, "deploy/server/nginx-video-studio.conf is missing")
    record("nginx_primary_and_301_redirect", False, "deploy/server/nginx-video-studio.conf is missing")
else:
    stripped_nginx = strip_nginx_comments(nginx_txt)
    snippet_refs = sorted(set(re.findall(r"include\s+snippets/([A-Za-z0-9_.-]+)\s*;", stripped_nginx)))
    missing_snippets = [
        name
        for name in snippet_refs
        if not (root / "deploy" / "server" / "nginx" / name).is_file()
        or not (root / "deploy" / "server" / "nginx" / name).read_text(encoding="utf-8").strip()
    ]
    if "vs-security.conf" in snippet_refs and not missing_snippets:
        record(
            "nginx_snippets",
            True,
            f"all referenced nginx snippets exist locally ({', '.join(snippet_refs)})",
        )
    else:
        record(
            "nginx_snippets",
            False,
            f"referenced={snippet_refs}, missing_local_sources={missing_snippets}",
        )

    blocks = extract_nginx_server_blocks(stripped_nginx)
    primary_blocks = [b for b in blocks if re.search(r"server_name\s+__DOMAIN__\s*;", b)]
    legacy_redirect_blocks = [
        b
        for b in blocks
        if re.search(r"server_name\s+studio\.medicalrxlab\.com\s*;", b)
        and re.search(
            r"location\s+/\s*\{\s*return\s+301\s+https://studio\.aividio\.com\$request_uri\s*;\s*\}",
            b,
            re.S,
        )
    ]
    outside_legacy_blocks = stripped_nginx
    for b in legacy_redirect_blocks:
        outside_legacy_blocks = outside_legacy_blocks.replace(b, "")
    stray_legacy_in_nginx = "medicalrxlab" in outside_legacy_blocks.lower()
    if len(primary_blocks) == 1 and len(legacy_redirect_blocks) == 1 and not stray_legacy_in_nginx:
        record(
            "nginx_primary_and_301_redirect",
            True,
            "primary __DOMAIN__ block intact; studio.medicalrxlab.com confined to explicit location / 301 block",
        )
    else:
        record(
            "nginx_primary_and_301_redirect",
            False,
            f"primary_blocks={len(primary_blocks)}, legacy_301_blocks={len(legacy_redirect_blocks)}, "
            f"stray_legacy_directives={stray_legacy_in_nginx}",
        )

# 4. Cloudflare uptime worker wrangler.toml
wrangler_txt = read_text("deploy/uptime-worker/wrangler.toml")
wrangler_target = ""
wrangler_alert_from = ""
if wrangler_txt is None:
    record("uptime_worker_wrangler", False, "deploy/uptime-worker/wrangler.toml is missing")
else:
    t_match = re.search(r'^\s*TARGET_URL\s*=\s*"([^"]+)"', wrangler_txt, re.M)
    f_match = re.search(r'^\s*ALERT_FROM\s*=\s*"([^"]+)"', wrangler_txt, re.M)
    wrangler_target = t_match.group(1) if t_match else ""
    wrangler_alert_from = f_match.group(1) if f_match else ""
    has_legacy = "medicalrxlab" in wrangler_txt.lower()
    ok = (
        wrangler_target == EXPECTED_READY_URL
        and EXPECTED_ALERT_EMAIL in wrangler_alert_from
        and not has_legacy
    )
    record(
        "uptime_worker_wrangler",
        ok,
        f"TARGET_URL={wrangler_target!r}, ALERT_FROM={wrangler_alert_from!r}, legacy={has_legacy}",
    )

# 5. blackbox.yml
blackbox_txt = read_text("deploy/server/monitoring/blackbox.yml")
if blackbox_txt is None:
    record("monitoring_blackbox", False, "deploy/server/monitoring/blackbox.yml is missing")
else:
    has_login_regex = bool(re.search(r'\^https://studio\\+\.aividio\\+\.com/login\$', blackbox_txt))
    has_legacy = "medicalrxlab" in blackbox_txt.lower()
    record(
        "monitoring_blackbox",
        has_login_regex and not has_legacy,
        f"login_redirect_regexp={has_login_regex}, legacy={has_legacy}",
    )

# 6. prometheus.yml, rules.yml, deploy/prometheus/alerts.yml
prom_txt = read_text("deploy/server/monitoring/prometheus.yml")
rules_txt = read_text("deploy/server/monitoring/rules.yml")
alerts_txt = read_text("deploy/prometheus/alerts.yml")
missing_mon = [
    rel
    for rel, txt in (
        ("deploy/server/monitoring/prometheus.yml", prom_txt),
        ("deploy/server/monitoring/rules.yml", rules_txt),
        ("deploy/prometheus/alerts.yml", alerts_txt),
    )
    if txt is None
]
if missing_mon:
    record("monitoring_prometheus_and_alerts", False, f"missing files: {', '.join(missing_mon)}")
else:
    assert prom_txt is not None and rules_txt is not None and alerts_txt is not None
    expected_targets = [f"{PRIMARY_URL}/", EXPECTED_READY_URL, f"{PRIMARY_URL}/login"]
    missing_targets = [t for t in expected_targets if t not in prom_txt]
    rules_has_host = PRIMARY_HOST in rules_txt
    legacy_hits = [
        name
        for name, txt in (
            ("prometheus.yml", prom_txt),
            ("rules.yml", rules_txt),
            ("alerts.yml", alerts_txt),
        )
        if "medicalrxlab" in txt.lower()
    ]
    ok = not missing_targets and rules_has_host and not legacy_hits
    record(
        "monitoring_prometheus_and_alerts",
        ok,
        f"missing_targets={missing_targets}, rules_has_host={rules_has_host}, legacy_hits={legacy_hits}",
    )

# 7. Alertmanager sender domain + Uptime Worker target alignment
am_tmpl = read_text("deploy/server/monitoring/alertmanager.yml.tmpl")
am_render = read_text("deploy/server/monitoring/render-alertmanager.sh")
env_ex = read_text(".env.example")
env_prod_ex = read_text(".env.production.example")
if None in (am_tmpl, am_render, env_ex, env_prod_ex):
    record(
        "alertmanager_and_uptime_alignment",
        False,
        "missing one of alertmanager.yml.tmpl, render-alertmanager.sh, .env.example, .env.production.example",
    )
else:
    assert am_tmpl is not None and am_render is not None and env_ex is not None and env_prod_ex is not None
    am_uses_resend = "smtp.resend.com:587" in am_tmpl and "${VS_ALERT_EMAIL_FROM}" in am_tmpl
    render_reads_sender = "read_env_value VS_ALERT_EMAIL_FROM" in am_render and "read_env_value RESEND_API_KEY" in am_render
    env_ex_sender = EXPECTED_ALERT_EMAIL in (
        next((line for line in env_ex.splitlines() if "VS_ALERT_EMAIL_FROM=" in line), "")
    )
    env_prod_lines = env_prod_ex.splitlines()
    prod_sender_idx = next((i for i, line in enumerate(env_prod_lines) if line.strip().startswith("VS_ALERT_EMAIL_FROM=")), -1)
    prod_sender_context = "\n".join(env_prod_lines[max(0, prod_sender_idx - 2) : prod_sender_idx + 1]) if prod_sender_idx >= 0 else ""
    env_prod_sender = EXPECTED_ALERT_EMAIL in prod_sender_context
    ready_targets_match = (
        wrangler_target == EXPECTED_READY_URL
        and (prom_txt is not None and EXPECTED_READY_URL in prom_txt)
        and (release_txt is not None and PRIMARY_URL in release_txt)
    )
    legacy_hits = [
        name
        for name, txt in (
            ("alertmanager.yml.tmpl", am_tmpl),
            ("render-alertmanager.sh", am_render),
            (".env.example", env_ex),
            (".env.production.example", env_prod_ex),
        )
        if "medicalrxlab" in txt.lower()
    ]
    ok = am_uses_resend and render_reads_sender and env_ex_sender and env_prod_sender and ready_targets_match and not legacy_hits
    record(
        "alertmanager_and_uptime_alignment",
        ok,
        f"resend_smtp={am_uses_resend}, render_reads={render_reads_sender}, "
        f"env_example_sender={env_ex_sender}, env_prod_sender={env_prod_sender}, "
        f"ready_targets_match={ready_targets_match}, legacy_hits={legacy_hits}",
    )

# 8. Split cutover docs check
index_doc = read_text("docs/DOMAIN_CUTOVER.md")
preflight_doc = read_text("docs/DOMAIN_CUTOVER_PREFLIGHT.md")
live_doc = read_text("docs/DOMAIN_CUTOVER_LIVE.md")
if None in (index_doc, preflight_doc, live_doc):
    record(
        "cutover_docs_split",
        False,
        "expected docs/DOMAIN_CUTOVER.md, docs/DOMAIN_CUTOVER_PREFLIGHT.md, and docs/DOMAIN_CUTOVER_LIVE.md",
    )
else:
    assert index_doc is not None and preflight_doc is not None and live_doc is not None
    index_links_both = "DOMAIN_CUTOVER_PREFLIGHT.md" in index_doc and "DOMAIN_CUTOVER_LIVE.md" in index_doc
    preflight_has_writes = any(
        bad in preflight_doc
        for bad in ("systemctl reload nginx", "[WRITE", "docker compose -f compose.prod.yaml up -d")
    )
    live_has_gates = live_doc.count("[WRITE — owner approval required]") >= 10
    live_has_443 = "443" in live_doc and "certbot --nginx" in live_doc
    live_has_rollbacks = all(
        section in live_doc for section in ("DNS Rollback", "Nginx Rollback", "TLS / Certbot Rollback")
    )
    ok = index_links_both and not preflight_has_writes and live_has_gates and live_has_443 and live_has_rollbacks
    record(
        "cutover_docs_split",
        ok,
        f"index_links_both={index_links_both}, preflight_clean={not preflight_has_writes}, "
        f"live_gated={live_has_gates}, live_443={live_has_443}, live_rollbacks={live_has_rollbacks}",
    )

# 9. Active legacy target scan outside the explicit 301 block and docs
exempt_rels = {
    "deploy/server/nginx-video-studio.conf",  # structurally verified in check #3
    "deploy/server/README.md",  # documents legacy 301 redirect behavior
    "scripts/domain_cutover_preflight.sh",  # this script's own legacy-host matcher
}
scan_paths: list[Path] = []
for base_dir in ("deploy", "scripts"):
    d = root / base_dir
    if d.is_dir():
        for p in sorted(d.rglob("*")):
            if p.is_file():
                scan_paths.append(p)
for top_file in (".env.example", ".env.production.example"):
    p = root / top_file
    if p.is_file():
        scan_paths.append(p)

stray_files: list[str] = []
for p in scan_paths:
    rel = p.relative_to(root).as_posix()
    if rel in exempt_rels:
        continue
    try:
        content = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        continue
    if LEGACY_HOST in content.lower() or "medicalrxlab.com" in content.lower():
        stray_files.append(rel)

record(
    "no_active_legacy_targets",
    len(stray_files) == 0,
    "zero active studio.medicalrxlab.com targets outside explicit 301 block"
    if not stray_files
    else f"unexpected legacy host references in: {', '.join(stray_files)}",
)

# 10. Optional read-only host probe (--check-host)
if check_host:
    if host_status != "ok":
        record(
            "host_ssh_probe",
            False,
            f"read-only SSH probe to {ssh_host} failed: {host_output.strip() or host_status}",
        )
    else:
        parsed: dict[str, str] = {}
        for line in host_output.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                parsed[k.strip()] = v.strip()
        required_host_keys = [
            "VS_SECURITY_SNIPPET",
            "VS_LOGGING_CONF",
            "VS_RATELIMIT_CONF",
            "NGINX_DEFAULT_SERVER",
            "NGINX_BIN",
            "CERTBOT_BIN",
            "PROD_ENV_FILE",
            "RENDER_ALERTMANAGER",
        ]
        missing_host = [k for k in required_host_keys if parsed.get(k) != "ok"]
        if not missing_host:
            record(
                "host_ssh_probe",
                True,
                f"read-only probe on {ssh_host} verified /etc/nginx/snippets/vs-security.conf and all host prerequisites",
            )
        else:
            record(
                "host_ssh_probe",
                False,
                f"missing prerequisites on {ssh_host}: {', '.join(missing_host)}",
            )

passed = sum(1 for c in checks if c["ok"])
failed = len(checks) - passed
all_ok = failed == 0

report = {
    "ok": all_ok,
    "mode": "local+host" if check_host else "local",
    "root": str(root),
    "ssh_host": ssh_host if check_host else None,
    "passed": passed,
    "failed": failed,
    "checks": checks,
}

if json_out:
    print(json.dumps(report, indent=2))
else:
    print(f"domain_cutover_preflight ({report['mode']}): root={root}")
    for c in checks:
        status = "PASS" if c["ok"] else "FAIL"
        print(f"  [{status}] {c['name']}: {c['detail']}")
    print(f"Summary: {passed}/{len(checks)} passed, {failed} failed")

sys.exit(0 if all_ok else 1)
PY
