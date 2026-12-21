"""`video-studio account` and `video-studio doctor` (CLI-09): plan, limits, usage; PASS/FAIL readiness."""

import json
from datetime import UTC, datetime
from email.utils import format_datetime

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli
from video_studio.client import ClientError
from video_studio.menu import logic

ACCOUNT = {
    "tenant_id": "t-1",
    "name": "Acme Studio",
    "plan": "pro",
    "limits": {
        "monthly_render_seconds": 3600,
        "max_concurrent_jobs": 3,
        "max_video_seconds": 90,
        "max_upload_bytes": 500_000_000,
        "max_upload_seconds": 600,
        "max_upload_storage_bytes": 5_000_000_000,
    },
    "usage": {
        "period_start": "2026-11-01T00:00:00",
        "period_end": "2026-12-01T00:00:00",
        "render_seconds_used": 1234.5,
        "jobs_running": 1,
    },
}


def test_account_prints_every_field(use_client, console):  # noqa: F811
    use_client(FakeClient(account=ACCOUNT))
    assert cli.main(["account"]) == 0
    out = _out(console)
    for text in ("Acme Studio", "pro", "t-1"):
        assert text in out
    for key in (*ACCOUNT["limits"], *ACCOUNT["usage"]):
        assert key in out, f"{key} missing from account output"
    assert "2026-11-01" in out and "2026-12-01" in out


def test_account_humanizes_sizes_and_durations_and_pairs_usage_with_limits(use_client, console):  # noqa: F811
    use_client(FakeClient(account=ACCOUNT))
    cli.main(["account"])
    out = _out(console)
    assert "476.8 MB" in out  # max_upload_bytes 500_000_000
    assert "4.7 GB" in out  # max_upload_storage_bytes 5_000_000_000
    assert "1.0 h" in out  # monthly_render_seconds 3600
    assert "10.0 min" in out  # max_upload_seconds 600
    assert "90 s" in out  # small durations stay in seconds
    assert "20.6 min / 1.0 h" in out  # render_seconds_used 1234.5 against its monthly limit
    assert "1 / 3" in out  # jobs_running against max_concurrent_jobs


def test_account_unknown_fields_print_as_is(use_client, console):  # noqa: F811
    acct = {**ACCOUNT, "limits": {**ACCOUNT["limits"], "max_widgets": 7}, "usage": {**ACCOUNT["usage"], "gizmos": "x"}}
    use_client(FakeClient(account=acct))
    cli.main(["account"])
    out = _out(console)
    assert "max_widgets" in out and "7" in out and "gizmos" in out


def test_account_json_prints_raw_body(use_client, console, capsys):  # noqa: F811
    use_client(FakeClient(account=ACCOUNT))
    assert cli.main(["account", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == ACCOUNT


def test_account_client_error_exits_one(use_client, console, capsys):  # noqa: F811
    use_client(FakeClient(account=ClientError("bad key", 401)))
    assert cli.main(["account"]) == 3
    assert "bad key" in capsys.readouterr().err


def _doctor_client(ready=None):
    return FakeClient(
        probe=({"status": "ok", "version": "1"}, 0.01, format_datetime(datetime.now(UTC), usegmt=True)),
        ready=ready or {"status": "ok", "database": "ok", "redis": "ok", "storage": "ok"},
        account=ACCOUNT,
    )


def _tools(monkeypatch, present=True):
    monkeypatch.setattr(logic.shutil, "which", lambda t: f"/bin/{t}" if present else None)


def test_doctor_all_pass_exits_zero(use_client, console, monkeypatch):  # noqa: F811
    _tools(monkeypatch)
    use_client(_doctor_client())
    assert cli.main(["doctor"]) == 0
    out = _out(console)
    assert "PASS" in out and "FAIL" not in out
    assert "dependencies (/ready)" in out and "ffmpeg installed" in out


def test_doctor_failing_check_exits_one(use_client, console, monkeypatch):  # noqa: F811
    _tools(monkeypatch)
    use_client(_doctor_client(ready={"status": "degraded", "database": "ok", "redis": "down", "storage": "ok"}))
    assert cli.main(["doctor"]) == 1
    out = _out(console)
    assert "FAIL" in out and "redis down" in out


def test_doctor_missing_local_tool_fails(use_client, console, monkeypatch):  # noqa: F811
    _tools(monkeypatch, present=False)
    use_client(_doctor_client())
    assert cli.main(["doctor"]) == 1
    assert "FAIL" in _out(console)


def test_doctor_not_logged_in_fails_without_traceback(monkeypatch, console):  # noqa: F811
    _tools(monkeypatch)

    def _no_login():
        raise ClientError("not logged in")

    monkeypatch.setattr(cli, "_client", _no_login)
    assert cli.main(["doctor"]) == 1
    assert "logged in" in _out(console)


def test_doctor_client_error_exits_one(use_client, console, monkeypatch):  # noqa: F811
    _tools(monkeypatch)
    use_client(
        FakeClient(
            probe=ClientError("down", 500),
            ready=ClientError("down", 500),
            account=ClientError("down", 500),
        )
    )
    assert cli.main(["doctor"]) == 1
    assert "FAIL" in _out(console)


SPEND_SUMMARY = {
    "tenant_id": "t-1",
    "plan": "pro",
    "month": "2026-12",
    "period_start": "2026-12-01T00:00:00+00:00",
    "period_end": "2027-01-01T00:00:00+00:00",
    "enforcement_mode": "enforce",
    "cap": {
        "monthly_usd": 25.0,
        "reason": None,
        "provider_cap_usd": None,
        "agent_cap_usd": None,
    },
    "totals": {
        "settled_usd": 1.25,
        "reserved_usd": 0.1,
        "uncertain_usd": 0.0,
        "charged_usd": 1.35,
        "remaining_usd": 23.65,
        "utilization_pct": 5.4,
        "over_cap": False,
        "blocked": False,
    },
    "sources": {
        "provider": {
            "settled_usd": 1.0,
            "reserved_usd": 0.1,
            "uncertain_usd": 0.0,
            "charged_usd": 1.1,
            "entries": 4,
            "unresolved": 1,
        },
        "agent": {
            "settled_usd": 0.15,
            "reserved_usd": 0.0,
            "uncertain_usd": 0.0,
            "charged_usd": 0.15,
            "entries": 2,
            "unresolved": 0,
        },
        "studio": {
            "settled_usd": 0.1,
            "reserved_usd": 0.0,
            "uncertain_usd": 0.0,
            "charged_usd": 0.1,
            "entries": 1,
            "unresolved": 0,
            "usage": {},
            "unpriced_kinds": [],
        },
    },
    "compute_quota": {
        "max_concurrent_cpu_ops": 2,
        "active_cpu_ops": 1,
    },
}


def test_account_spend_human_and_json(use_client, console, capsys):  # noqa: F811
    fake = use_client(FakeClient(account_spend=SPEND_SUMMARY))
    assert cli.main(["account", "spend", "--month", "2026-12"]) == 0
    assert fake.calls == [("account_spend", (), {"month": "2026-12"})]
    out = _out(console)
    assert "2026-12" in out and "pro" in out and "$25.0000 USD" in out
    assert "1.350000" in out and "1 / 2" in out

    capsys.readouterr()
    assert cli.main(["account", "spend", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == SPEND_SUMMARY


def test_account_spend_error_exits_nonzero(use_client, capsys):  # noqa: F811
    use_client(FakeClient(account_spend=ClientError("month must look like 2026-10", 422)))
    assert cli.main(["account", "spend", "--month", "bad", "--json"]) == 7
    assert "2026-10" in capsys.readouterr().err


def test_client_account_spend_http_roundtrip():
    import httpx

    from video_studio.client import Client, ClientConfig

    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url)))
        if request.url.path == "/v1/account/spend":
            return httpx.Response(200, json=SPEND_SUMMARY)
        return httpx.Response(404, json={"detail": "not found"})

    c = Client(ClientConfig("http://api.test", "vs_test"))
    c.http = httpx.Client(
        base_url="http://api.test",
        headers={"Authorization": "Bearer vs_test"},
        transport=httpx.MockTransport(handler),
    )
    try:
        assert c.account_spend(month="2026-12") == SPEND_SUMMARY
        assert c.account_spend() == SPEND_SUMMARY
    finally:
        c.http.close()

    assert seen == [
        ("GET", "http://api.test/v1/account/spend?month=2026-12"),
        ("GET", "http://api.test/v1/account/spend"),
    ]


def test_doctor_local_never_reads_account_or_calls_server(monkeypatch, capsys):
    from video_studio import media_precheck

    def forbidden(*args, **kwargs):
        raise AssertionError("local setup must not require an account or server")

    monkeypatch.setattr(cli, "_client", forbidden)
    monkeypatch.setattr(logic, "run_doctor", forbidden)
    report = media_precheck.media_dependency_report(which=lambda _: None)
    monkeypatch.setattr(media_precheck, "media_dependency_report", lambda: report)
    assert cli.aividio_main(["--json", "doctor", "--local"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["checks"] == []
    assert result["media"]["ok"] is False
    assert result["ok"] is False


def test_doctor_local_passes_with_core_media_tools(monkeypatch, capsys):
    from video_studio import media_precheck

    report = media_precheck.MediaDependencyReport(
        tools={
            name: media_precheck.ToolStatus(name, name, True, True, f"/bin/{name}", "test")
            for name in ("ffmpeg", "ffprobe")
        }
    )
    monkeypatch.setattr(media_precheck, "media_dependency_report", lambda: report)
    assert cli.aividio_main(["--json", "doctor", "--local"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
