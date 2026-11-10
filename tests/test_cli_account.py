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


def test_account_json_prints_raw_body(use_client, console):  # noqa: F811
    use_client(FakeClient(account=ACCOUNT))
    assert cli.main(["account", "--json"]) == 0
    assert json.loads(_out(console)) == ACCOUNT


def test_account_client_error_exits_one(use_client, console, capsys):  # noqa: F811
    use_client(FakeClient(account=ClientError("bad key", 401)))
    assert cli.main(["account"]) == 1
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
