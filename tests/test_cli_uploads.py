"""`video-studio uploads list|add|delete` (CLI-07): your uploaded source and voiceover files."""

import pytest

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli
from video_studio.client import ClientError

UP = {
    "id": "8f0c1d2e-0000-4000-8000-000000000001",
    "kind": "video",
    "filename": "talk.mp4",
    "status": "ready",
    "size_bytes": 5_000_000,
    "duration_ms": 61_000,
    "created_at": "2026-11-06T10:00:00",
}


def test_list_shows_uploads_and_passes_limit(use_client, console):  # noqa: F811
    c = use_client(FakeClient(uploads=[UP]))
    assert cli.main(["uploads", "list", "--limit", "5"]) == 0
    assert c.calls == [("uploads", (), {"limit": 5})]
    out = _out(console)
    assert "talk.mp4" in out and UP["id"] in out and "ready" in out


def test_list_default_limit_and_empty(use_client, console):  # noqa: F811
    c = use_client(FakeClient(uploads=[]))
    assert cli.main(["uploads", "list"]) == 0
    assert c.calls == [("uploads", (), {"limit": 20})]
    assert "no uploads" in _out(console)


def test_add_uploads_and_prints_id(use_client, console, tmp_path):  # noqa: F811
    f = tmp_path / "talk.mp4"
    f.write_bytes(b"x" * 10)
    c = use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["uploads", "add", str(f)]) == 0
    assert c.calls[0][0] == "upload" and c.calls[0][1][0] == f
    assert UP["id"] in _out(console)


def test_add_rejected_upload_is_an_error(use_client, console, tmp_path):  # noqa: F811
    f = tmp_path / "bad.mp4"
    f.write_bytes(b"x")
    use_client(FakeClient(upload={**UP, "status": "rejected", "error": "not a video"}))
    assert cli.main(["uploads", "add", str(f)]) == 1
    assert "not a video" in _out(console)


def test_add_missing_file(use_client, console, tmp_path):  # noqa: F811
    c = use_client(FakeClient(upload=UP))
    assert cli.main(["uploads", "add", str(tmp_path / "nope.mp4")]) == 1
    assert "no such file" in _out(console)
    assert c.calls == []


def test_delete_asks_and_declines(use_client, console, monkeypatch):  # noqa: F811
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    c = use_client(FakeClient(delete_upload=UP))
    monkeypatch.setattr("builtins.input", lambda _p: "no")
    assert cli.main(["uploads", "delete", UP["id"]]) == 1
    assert c.calls == []
    assert "not deleted" in _out(console)


def test_delete_confirmed_interactively(use_client, console, monkeypatch):  # noqa: F811
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    c = use_client(FakeClient(delete_upload=UP))
    monkeypatch.setattr("builtins.input", lambda _p: "delete")
    assert cli.main(["uploads", "delete", UP["id"]]) == 0
    assert c.calls == [("delete_upload", (UP["id"],), {})]
    assert "deleted" in _out(console)


def test_delete_yes_skips_prompt(use_client, console, monkeypatch):  # noqa: F811
    monkeypatch.setattr("builtins.input", lambda _p: pytest.fail("must not prompt"))
    c = use_client(FakeClient(delete_upload=UP))
    assert cli.main(["uploads", "delete", UP["id"], "--yes"]) == 0
    assert c.calls == [("delete_upload", (UP["id"],), {})]


def test_client_error_exits_1(use_client, console, capsys):  # noqa: F811
    use_client(FakeClient(delete_upload=ClientError("a job is using this upload", 409)))
    assert cli.main(["uploads", "delete", UP["id"], "--yes"]) == 5
    assert "a job is using this upload" in capsys.readouterr().err


@pytest.mark.parametrize("bad", ["0", "101", "-3", "abc"])
def test_list_limit_is_range_checked(use_client, console, capsys, bad):  # noqa: F811
    c = use_client(FakeClient(uploads=[UP]))
    with pytest.raises(SystemExit) as exc:
        cli.main(["uploads", "list", "--limit", bad])
    assert exc.value.code == 2
    assert "1 and 100" in capsys.readouterr().err
    assert c.calls == []


def test_add_client_error_exits_1_with_message(use_client, console, capsys, tmp_path):  # noqa: F811
    f = tmp_path / "bad.mp4"
    f.write_bytes(b"x")
    use_client(FakeClient(upload=ClientError("not a video", 422)))
    assert cli.main(["uploads", "add", str(f)]) == 7
    assert "not a video" in capsys.readouterr().err


def test_add_reports_progress_through_the_callback(use_client, console, tmp_path):  # noqa: F811
    f = tmp_path / "talk.mp4"
    f.write_bytes(b"x" * 10)
    c = use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["uploads", "add", str(f)]) == 0
    assert callable(c.calls[0][1][1])  # the same progress callback `caption` passes


def test_show_upload_table_and_json(use_client, console, capsys):  # noqa: F811
    full = {**UP, "received_bytes": 5_000_000, "sha256": "ab" * 32, "width": 1080, "height": 1920}
    c = use_client(FakeClient(get_upload=full))
    assert cli.main(["uploads", "show", UP["id"]]) == 0
    assert c.calls == [("get_upload", (UP["id"],), {})]
    out = _out(console)
    assert UP["id"] in out and "talk.mp4" in out and "5000000" in out
    capsys.readouterr()

    assert cli.main(["uploads", "show", UP["id"], "--json"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    import json

    assert json.loads(captured.out)["sha256"] == "ab" * 32


def test_list_and_delete_json(use_client, console, capsys, monkeypatch):  # noqa: F811
    import json

    use_client(FakeClient(uploads=[UP], delete_upload={**UP, "status": "deleted"}))
    assert cli.main(["uploads", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [UP]

    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert cli.main(["uploads", "delete", UP["id"], "--json"]) == 2
    assert "--yes" in capsys.readouterr().err

    assert cli.main(["uploads", "delete", UP["id"], "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "deleted"


def test_add_resume_and_direct_put_via_http(tmp_path, monkeypatch, capsys):
    import json

    import httpx

    from video_studio.client import Client, ClientConfig

    monkeypatch.setattr("video_studio.cli.time.sleep", lambda _s: None)
    f = tmp_path / "clip.mp4"
    payload = b"0123456789"
    f.write_bytes(payload)

    # 1. Resumable chunked upload via --resume
    seen = []

    def handle_resume(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("upload-offset"), request.read()))
        if request.method == "GET" and request.url.path == f"/v1/uploads/{UP['id']}":
            return httpx.Response(
                200,
                json={**UP, "status": "pending", "size_bytes": 10, "received_bytes": 4, "chunk_size": 4},
            )
        if request.method == "PATCH" and request.url.path == f"/v1/uploads/{UP['id']}":
            off = int(request.headers["upload-offset"])
            body = request.content
            return httpx.Response(
                200, json={**UP, "status": "pending", "size_bytes": 10, "received_bytes": off + len(body)}
            )
        if request.method == "POST" and request.url.path == f"/v1/uploads/{UP['id']}/complete":
            return httpx.Response(200, json={**UP, "status": "ready", "size_bytes": 10, "received_bytes": 10})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    cfg = ClientConfig("https://studio.example", "secret-key")
    with httpx.Client(base_url=cfg.url, transport=httpx.MockTransport(handle_resume)) as http:
        monkeypatch.setattr(cli, "_client", lambda: Client(cfg, http=http))
        assert cli.main(["uploads", "add", str(f), "--resume", UP["id"], "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ready"
    assert [(m, p, o, b) for m, p, o, b in seen] == [
        ("GET", f"/v1/uploads/{UP['id']}", None, b""),
        ("PATCH", f"/v1/uploads/{UP['id']}", "4", b"4567"),
        ("PATCH", f"/v1/uploads/{UP['id']}", "8", b"89"),
        ("POST", f"/v1/uploads/{UP['id']}/complete", None, b""),
    ]

    # 2. Direct PUT upload: retries transient 503 and 409 interrupted, strips Authorization header
    put_attempts = []

    def handle_put(request: httpx.Request) -> httpx.Response:
        body = request.read()
        put_attempts.append(
            (
                request.method,
                str(request.url),
                request.headers.get("content-type"),
                request.headers.get("content-length"),
                "authorization" in request.headers,
                body,
            )
        )
        if len(put_attempts) == 1:
            return httpx.Response(503, json={"error": "service_unavailable", "message": "Retry the PUT."})
        if len(put_attempts) == 2:
            return httpx.Response(409, json={"error": "conflict", "message": "Upload interrupted. Retry the PUT."})
        return httpx.Response(204)

    signed_url = "https://studio.example/v1/studio/import-uploads/j1/a1?signature=vs_put_abc"
    monkeypatch.setattr("video_studio.client.time.sleep", lambda _s: None)
    with httpx.Client(
        base_url=cfg.url, headers={"Authorization": "Bearer secret-key"}, transport=httpx.MockTransport(handle_put)
    ) as http:
        monkeypatch.setattr(cli, "_client", lambda: Client(cfg, http=http))
        assert cli.main(["uploads", "put", signed_url, str(f), "--retries", "3", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res == {"ok": True, "status": 204, "filename": "clip.mp4", "size_bytes": 10, "attempts": 3}
    assert len(put_attempts) == 3
    for method, url, ctype, clen, has_auth, body in put_attempts:
        assert method == "PUT"
        assert url == signed_url
        assert ctype == "application/octet-stream"
        assert clen == "10"
        assert has_auth is False
        assert body == payload

    # Missing file returns 1
    assert cli.main(["uploads", "put", signed_url, str(tmp_path / "missing.mp4"), "--json"]) == 1
    assert "no such file" in capsys.readouterr().err
