from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
RENDER_SCRIPT = REPO_ROOT / "deploy" / "server" / "monitoring" / "render-alertmanager.sh"
TEMPLATE_PATH = REPO_ROOT / "deploy" / "server" / "monitoring" / "alertmanager.yml.tmpl"

BASE_ENV = {
    "RESEND_API_KEY": "re_dummy_api_key_for_test",
    "VS_ALERT_EMAIL_TO": "ops@example.com",
    "VS_ALERT_EMAIL_FROM": "alerts@example.com",
    "VS_HEARTBEAT_URL": "https://uptime.example.com/heartbeat",
    "VS_HEARTBEAT_TOKEN": "hb_dummy_token_123",
    "VS_METRICS_TOKEN": "metrics_dummy_token_456",
}


def _run_render(
    tmp_path: Path, env_kv: dict[str, str], *, output_path: Path | None = None
) -> subprocess.CompletedProcess[str]:
    env_file = tmp_path / ".env"
    env_lines = [f"{k}={v}" for k, v in env_kv.items()]
    env_file.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    env_file.chmod(0o600)

    out_file = output_path or (tmp_path / "alertmanager.yml")
    token_file = tmp_path / "metrics_token"

    proc_env = os.environ.copy()
    for key in list(proc_env):
        if key.startswith(("VS_ALERTMANAGER_", "VS_PAGER", "VS_METRICS_TOKEN_OUT")):
            del proc_env[key]
    proc_env.update(
        {
            "VS_ALERTMANAGER_ENV_FILE": str(env_file),
            "VS_ALERTMANAGER_TEMPLATE": str(TEMPLATE_PATH),
            "VS_ALERTMANAGER_OUTPUT": str(out_file),
            "VS_METRICS_TOKEN_OUT": str(token_file),
            "VS_ALERTMANAGER_SKIP_CHOWN": "1",
        }
    )
    return subprocess.run(
        ["bash", str(RENDER_SCRIPT)],
        env=proc_env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_render_alertmanager_without_pager_vars_is_backward_compatible(tmp_path: Path) -> None:
    out_file = tmp_path / "alertmanager.yml"
    token_file = tmp_path / "metrics_token"

    res = _run_render(tmp_path, BASE_ENV, output_path=out_file)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"

    rendered = out_file.read_text(encoding="utf-8")
    assert "${" not in rendered
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o400
    assert token_file.read_text(encoding="utf-8") == "metrics_dummy_token_456"

    cfg = yaml.safe_load(rendered)
    assert [r["name"] for r in cfg["receivers"]] == ["heartbeat", "email"]
    assert cfg["route"]["receiver"] == "email"

    page_routes = [r for r in cfg["route"]["routes"] if r.get("matchers") == ['severity =~ "page|critical"']]
    assert page_routes == [{"matchers": ['severity =~ "page|critical"'], "repeat_interval": "1h"}]


def test_render_alertmanager_with_pagerduty_routes_page_and_critical_to_pager_and_email(tmp_path: Path) -> None:
    out_file = tmp_path / "alertmanager.yml"
    res = _run_render(
        tmp_path,
        {**BASE_ENV, "VS_PAGERDUTY_ROUTING_KEY": "pd_routing_key_abc123"},
        output_path=out_file,
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"

    rendered = out_file.read_text(encoding="utf-8")
    assert "${" not in rendered
    cfg = yaml.safe_load(rendered)

    receivers_by_name = {r["name"]: r for r in cfg["receivers"]}
    assert set(receivers_by_name) == {"heartbeat", "email", "pager"}
    pager = receivers_by_name["pager"]
    assert pager["pagerduty_configs"] == [{"routing_key": "pd_routing_key_abc123", "send_resolved": True}]
    assert "webhook_configs" not in pager

    page_routes = [r for r in cfg["route"]["routes"] if r.get("matchers") == ['severity =~ "page|critical"']]
    assert page_routes == [
        {
            "matchers": ['severity =~ "page|critical"'],
            "receiver": "pager",
            "repeat_interval": "1h",
            "continue": True,
        },
        {
            "matchers": ['severity =~ "page|critical"'],
            "receiver": "email",
            "repeat_interval": "1h",
        },
    ]


def test_render_alertmanager_with_webhook_and_optional_bearer_token(tmp_path: Path) -> None:
    # 1. With Bearer token
    auth_dir = tmp_path / "with_bearer"
    auth_dir.mkdir()
    out_auth = auth_dir / "alertmanager.yml"
    res_auth = _run_render(
        auth_dir,
        {
            **BASE_ENV,
            "VS_PAGER_WEBHOOK_URL": "https://oncall.example.com/v1/alerts",
            "VS_PAGER_BEARER_TOKEN": "pager_bearer_secret_789",
        },
        output_path=out_auth,
    )
    assert res_auth.returncode == 0, res_auth.stderr
    cfg_auth = yaml.safe_load(out_auth.read_text(encoding="utf-8"))
    pager_auth = next(r for r in cfg_auth["receivers"] if r["name"] == "pager")
    assert "pagerduty_configs" not in pager_auth
    assert pager_auth["webhook_configs"] == [
        {
            "url": "https://oncall.example.com/v1/alerts",
            "send_resolved": True,
            "http_config": {
                "authorization": {
                    "type": "Bearer",
                    "credentials": "pager_bearer_secret_789",
                }
            },
        }
    ]

    # 2. Without Bearer token
    noauth_dir = tmp_path / "without_bearer"
    noauth_dir.mkdir()
    out_noauth = noauth_dir / "alertmanager.yml"
    res_noauth = _run_render(
        noauth_dir,
        {
            **BASE_ENV,
            "VS_PAGER_WEBHOOK_URL": "https://oncall.example.com/v1/public-hook",
        },
        output_path=out_noauth,
    )
    assert res_noauth.returncode == 0, res_noauth.stderr
    cfg_noauth = yaml.safe_load(out_noauth.read_text(encoding="utf-8"))
    pager_noauth = next(r for r in cfg_noauth["receivers"] if r["name"] == "pager")
    assert pager_noauth["webhook_configs"] == [
        {
            "url": "https://oncall.example.com/v1/public-hook",
            "send_resolved": True,
        }
    ]


def test_render_alertmanager_with_both_pagerduty_and_webhook_simultaneously(tmp_path: Path) -> None:
    out_file = tmp_path / "alertmanager.yml"
    res = _run_render(
        tmp_path,
        {
            **BASE_ENV,
            "VS_PAGERDUTY_ROUTING_KEY": "pd_dual_key",
            "VS_PAGER_WEBHOOK_URL": "https://oncall.example.com/v1/dual",
            "VS_PAGER_BEARER_TOKEN": "dual_bearer",
        },
        output_path=out_file,
    )
    assert res.returncode == 0, res.stderr
    rendered = out_file.read_text(encoding="utf-8")
    assert "${" not in rendered
    cfg = yaml.safe_load(rendered)

    pager = next(r for r in cfg["receivers"] if r["name"] == "pager")
    assert pager["pagerduty_configs"][0]["routing_key"] == "pd_dual_key"
    assert pager["webhook_configs"][0]["url"] == "https://oncall.example.com/v1/dual"
    assert pager["webhook_configs"][0]["http_config"]["authorization"]["credentials"] == "dual_bearer"


def test_render_alertmanager_rejects_invalid_webhook_scheme_without_clobbering_existing_output(tmp_path: Path) -> None:
    out_file = tmp_path / "alertmanager.yml"
    out_file.write_text("existing: preserved\n", encoding="utf-8")

    res = _run_render(
        tmp_path,
        {**BASE_ENV, "VS_PAGER_WEBHOOK_URL": "ftp://bad.example.com/hook"},
        output_path=out_file,
    )
    assert res.returncode != 0
    assert "VS_PAGER_WEBHOOK_URL" in res.stderr
    assert out_file.read_text(encoding="utf-8") == "existing: preserved\n"
    assert list(tmp_path.glob("alertmanager.yml.tmp.*")) == []
