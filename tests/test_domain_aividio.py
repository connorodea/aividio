"""Regression tests for the primary domain migration to studio.aividio.com."""

from __future__ import annotations

import re
from pathlib import Path

from video_studio import cli, llms, openapi_doc
from video_studio.api import app
from video_studio.config import PRODUCTION_PUBLIC_BASE_URL, Settings, get_settings
from video_studio.fish_agent import DEFAULT_STUDIO_PUBLIC_URL, resolve_studio_base_url
from video_studio.menu.logic import PRODUCTION_URL

ROOT = Path(__file__).resolve().parents[1]


def test_dashboard_title_navigation_and_breadcrumb_name_aividio():
    layout = (ROOT / "web/app/layout.tsx").read_text()
    assert 'default: "Aividio"' in layout and 'template: "%s · Aividio"' in layout
    shell = (ROOT / "web/app/components/AppShell.tsx").read_text()
    assert len(re.findall(r">\s*Aividio\s*</span>", shell)) == 3
    assert "Video Studio" not in shell


def test_canonical_production_domain_constants() -> None:
    assert PRODUCTION_PUBLIC_BASE_URL == "https://studio.aividio.com"
    assert DEFAULT_STUDIO_PUBLIC_URL == "https://studio.aividio.com"
    assert PRODUCTION_URL == "https://studio.aividio.com"


def test_fish_agent_default_studio_url_uses_aividio() -> None:
    local = Settings(_env_file=None, public_base_url="http://localhost:8080")
    assert resolve_studio_base_url(None, local) == "https://studio.aividio.com"


def test_production_settings_accept_studio_aividio_and_derive_urls() -> None:
    s = Settings(
        _env_file=None,
        vs_env="production",
        signing_secret="s" * 32,
        public_base_url=PRODUCTION_PUBLIC_BASE_URL,
        metrics_token="metrics-token",
        resend_api_key="re_prod_example_key",
        auth_email_from="no-reply@aividio.com",
    )
    assert s.public_base_url == "https://studio.aividio.com"
    assert s.web_origin == "https://studio.aividio.com"
    assert s.billing_success_url == "https://studio.aividio.com/?billing=success"
    assert s.billing_cancel_url == "https://studio.aividio.com/?billing=cancelled"


def test_cli_fish_agent_setup_help_names_studio_aividio() -> None:
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if hasattr(a, "choices") and "fish-agent" in (a.choices or {}))
    fish_parser = sub.choices["fish-agent"]
    fish_sub = next(a for a in fish_parser._actions if hasattr(a, "choices") and "setup" in (a.choices or {}))
    setup_help = fish_sub.choices["setup"].format_help()
    assert "https://studio.aividio.com" in setup_help
    assert "medicalrxlab" not in setup_help


def test_openapi_servers_advertise_studio_aividio(monkeypatch) -> None:
    # Default loopback settings include both configured local server and production studio.aividio.com.
    local_settings = Settings(_env_file=None, public_base_url="http://localhost:8080")
    monkeypatch.setattr(openapi_doc, "get_settings", lambda: local_settings)
    local_schema = openapi_doc.build(app)
    urls = [entry["url"] for entry in local_schema["servers"]]
    assert urls == ["http://localhost:8080", "https://studio.aividio.com"]

    # Production settings advertise studio.aividio.com once without duplicating it.
    prod_settings = Settings(
        _env_file=None,
        vs_env="production",
        signing_secret="s" * 32,
        public_base_url="https://studio.aividio.com",
        metrics_token="tok",
        resend_api_key="re_prod_example_key",
        auth_email_from="no-reply@aividio.com",
    )
    monkeypatch.setattr(openapi_doc, "get_settings", lambda: prod_settings)
    prod_schema = openapi_doc.build(app)
    assert prod_schema["servers"] == [{"url": "https://studio.aividio.com", "description": "Production"}]
    get_settings.cache_clear()


def test_llms_txt_renders_studio_aividio_origin() -> None:
    rendered = llms.render(PRODUCTION_PUBLIC_BASE_URL)
    assert "Base URL: https://studio.aividio.com" in rendered


def test_nginx_keeps_legacy_medicalrxlab_301_redirect_for_cutover() -> None:
    conf = (ROOT / "deploy" / "server" / "nginx-video-studio.conf").read_text()
    assert "studio.aividio.com" in conf
    # Dedicated legacy redirect block for studio.medicalrxlab.com -> 301 https://studio.aividio.com$request_uri
    match = re.search(
        r"server\s*\{[^}]*server_name\s+studio\.medicalrxlab\.com\s*;.*?location\s+/\s*\{\s*"
        r"return\s+301\s+https://studio\.aividio\.com\$request_uri\s*;\s*\}\s*\}",
        conf,
        re.S,
    )
    assert match is not None, "nginx-video-studio.conf must retain a 301 redirect block for studio.medicalrxlab.com"


def test_deploy_monitoring_uptime_and_scripts_target_studio_aividio() -> None:
    files = [
        ROOT / "deploy" / "server" / "monitoring" / "blackbox.yml",
        ROOT / "deploy" / "server" / "monitoring" / "prometheus.yml",
        ROOT / "deploy" / "server" / "monitoring" / "rules.yml",
        ROOT / "deploy" / "uptime-worker" / "wrangler.toml",
        ROOT / "deploy" / "uptime-worker" / "README.md",
        ROOT / "scripts" / "release.sh",
        ROOT / "scripts" / "journey.py",
        ROOT / ".env.example",
    ]
    for path in files:
        text = path.read_text()
        assert "medicalrxlab" not in text.lower(), f"stale medicalrxlab reference in {path}"
        assert "studio.aividio.com" in text or r"studio\\.aividio\\.com" in text, (
            f"missing studio.aividio.com in {path}"
        )

    wrangler = (ROOT / "deploy" / "uptime-worker" / "wrangler.toml").read_text()
    assert 'TARGET_URL = "https://studio.aividio.com/ready"' in wrangler
    assert "studio@aividio.com" in wrangler
    assert "studio@aividio.com" in (ROOT / ".env.example").read_text()
    assert "studio@aividio.com" in (ROOT / ".env.production.example").read_text()


def test_operator_docs_have_no_stale_legacy_host_or_contact_emails() -> None:
    for rel in ("docs/CLI.md", "docs/STATUS-2026-10-23.md"):
        text = (ROOT / rel).read_text()
        assert "medicalrxlab" not in text.lower(), f"stale medicalrxlab reference in {rel}"
        assert not re.search(r"[\w.+-]+@(?!example\.)[\w-]+\.(com|org|net)", text), f"contact email left in {rel}"
    assert "https://studio.aividio.com" in (ROOT / "docs" / "CLI.md").read_text()


def test_domain_cutover_runbooks_are_cleanly_split_into_preflight_and_live() -> None:
    index_doc = (ROOT / "docs" / "DOMAIN_CUTOVER.md").read_text()
    assert "DOMAIN_CUTOVER_PREFLIGHT.md" in index_doc
    assert "DOMAIN_CUTOVER_LIVE.md" in index_doc
    assert "systemctl reload nginx" not in index_doc

    preflight_doc = (ROOT / "docs" / "DOMAIN_CUTOVER_PREFLIGHT.md").read_text()
    for required in (
        "100% READ-ONLY",
        "scripts/domain_cutover_preflight.sh",
        "--check-host",
        "vs-security.conf",
        "promtool",
        "wrangler deploy --dry-run",
        "certbot certonly --staging --dry-run",
        "studio@aividio.com",
    ):
        assert required in preflight_doc, f"docs/DOMAIN_CUTOVER_PREFLIGHT.md missing {required!r}"
    for forbidden in (
        "[WRITE",
        "systemctl reload nginx",
        "docker compose -f compose.prod.yaml up -d",
    ):
        assert forbidden not in preflight_doc, f"docs/DOMAIN_CUTOVER_PREFLIGHT.md must not contain {forbidden!r}"

    live_doc = (ROOT / "docs" / "DOMAIN_CUTOVER_LIVE.md").read_text()
    for required in (
        "studio.aividio.com",
        "studio.medicalrxlab.com",
        "aividio.com",
        "301",
        "443",
        "certbot --nginx",
        "nginx -t",
        "VS_RESEND_API_KEY",
        "VS_AUTH_EMAIL_FROM",
        "VS_ALERT_EMAIL_FROM",
        "DNS Rollback",
        "Nginx Rollback",
        "TLS / Certbot Rollback",
    ):
        assert required in live_doc, f"docs/DOMAIN_CUTOVER_LIVE.md missing {required!r}"


def test_domain_cutover_live_runbook_gates_every_live_write_step() -> None:
    doc = (ROOT / "docs" / "DOMAIN_CUTOVER_LIVE.md").read_text()
    assert doc.count("[WRITE — owner approval required]") >= 12
    write_verb = re.compile(
        r"^\s*\d+\. (\*\*)?(Add|Create|Install|Update|Copy|Deploy|Issue|Delete|Remove|Reissue|Recreate|Re-run|"
        r"Re-render|Stage|Snapshot|Ensure|Restore|Run|Once residual|Rollback|If the Cloudflare)"
    )
    for line in doc.splitlines():
        if write_verb.match(line):
            assert "[WRITE" in line, f"unmarked write step: {line.strip()}"
