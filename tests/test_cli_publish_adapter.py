"""Tests for `video-studio publish-adapter ...` covering every compatibility adapter route via mocked HTTP."""

from __future__ import annotations

import json

import httpx

from video_studio import cli
from video_studio.client import Client, ClientConfig


def _mock_client(monkeypatch, handler):
    cfg = ClientConfig("https://studio.example", "test-key")
    http = httpx.Client(
        base_url=cfg.url,
        headers={"Authorization": f"Bearer {cfg.api_key}"},
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr(cli, "_client", lambda: Client(cfg, http=http))
    return http


def test_descript_status_projects_and_search(monkeypatch, capsys):
    calls: list[httpx.Request] = []

    def reply(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if req.url.path == "/v1/descript/status":
            return httpx.Response(200, json={"drive_id": "d1", "drive_name": "Acme", "api_version": "1.2"})
        if req.url.path == "/v1/descript/projects":
            return httpx.Response(
                200,
                json={
                    "data": [{"id": "p1", "name": "Demo", "updated_at": "2026-12-01T00:00:00Z"}],
                    "pagination": {"next_cursor": "cur-2"},
                },
            )
        if req.url.path == "/v1/descript/projects/p1":
            return httpx.Response(
                200,
                json={
                    "id": "p1",
                    "name": "Demo",
                    "drive_id": "d1",
                    "media_files": {},
                    "compositions": [],
                    "publishes": [],
                },
            )
        if req.url.path == "/v1/descript/search":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "type": "project",
                            "project_id": "p1",
                            "name": "Demo",
                            "updated_at": "2026-12-01T00:00:00Z",
                            "url": "https://app/projects/p1",
                        }
                    ]
                },
            )
        raise AssertionError(f"unexpected {req.method} {req.url}")

    with _mock_client(monkeypatch, reply):
        assert cli.main(["publish-adapter", "status", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["drive_name"] == "Acme"

        assert (
            cli.main(
                [
                    "publish-adapter",
                    "projects",
                    "list",
                    "--name",
                    "Demo",
                    "--folder-path",
                    "/calls",
                    "--sort",
                    "updated_at",
                    "--direction",
                    "asc",
                    "--cursor",
                    "cur-1",
                    "--limit",
                    "10",
                    "--json",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["pagination"]["next_cursor"] == "cur-2"
        assert dict(calls[-1].url.params) == {
            "name": "Demo",
            "folder_path": "/calls",
            "sort": "updated_at",
            "direction": "asc",
            "cursor": "cur-1",
            "limit": "10",
        }

        assert cli.main(["publish-adapter", "projects", "show", "p1", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["id"] == "p1"

        assert (
            cli.main(
                [
                    "publish-adapter",
                    "search",
                    "demo",
                    "--type",
                    "project",
                    "--type",
                    "video",
                    "--match",
                    "name",
                    "--match",
                    "content",
                    "--updated-after",
                    "2026-12-01",
                    "--sort",
                    "newest",
                    "--limit",
                    "5",
                    "--json",
                ]
            )
            == 0
        )
        assert len(json.loads(capsys.readouterr().out)["results"]) == 1
        assert calls[-1].url.params.get_list("type") == ["project", "video"]
        assert calls[-1].url.params.get_list("match") == ["name", "content"]
        assert calls[-1].url.params["query"] == "demo"

    assert [(r.method, r.url.path) for r in calls] == [
        ("GET", "/v1/descript/status"),
        ("GET", "/v1/descript/projects"),
        ("GET", "/v1/descript/projects/p1"),
        ("GET", "/v1/descript/search"),
    ]


def test_descript_jobs_list_show_wait_and_cancel(monkeypatch, capsys):
    monkeypatch.setattr("video_studio.cli.time.sleep", lambda _s: None)
    calls: list[httpx.Request] = []
    polls = [
        {
            "job_id": "j1",
            "job_type": "import/project_media",
            "job_state": "running",
            "progress": {"label": "Transcribing media", "percent": 50},
        },
        {"job_id": "j1", "job_type": "import/project_media", "job_state": "stopped", "result": {"status": "success"}},
    ]

    def reply(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if req.method == "GET" and req.url.path == "/v1/descript/jobs":
            return httpx.Response(
                200,
                json={
                    "data": [{"job_id": "j1", "job_type": "agent", "job_state": "stopped"}],
                    "pagination": {"next_cursor": None},
                },
            )
        if req.method == "GET" and req.url.path == "/v1/descript/jobs/j1":
            return httpx.Response(
                200,
                json=polls.pop(0)
                if polls
                else {"job_id": "j1", "job_state": "stopped", "result": {"status": "success"}},
            )
        if req.method == "DELETE" and req.url.path == "/v1/descript/jobs/j1":
            return httpx.Response(204)
        raise AssertionError(f"unexpected {req.method} {req.url}")

    with _mock_client(monkeypatch, reply):
        assert (
            cli.main(
                ["publish-adapter", "jobs", "list", "--project-id", "p1", "--type", "agent", "--limit", "5", "--json"]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["data"][0]["job_id"] == "j1"
        assert dict(calls[-1].url.params) == {"project_id": "p1", "type": "agent", "limit": "5"}

        assert cli.main(["publish-adapter", "jobs", "show", "j1", "--wait", "--poll-interval", "0", "--json"]) == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        assert [line["event"] for line in lines] == ["progress", "final"]
        assert lines[-1]["result"]["status"] == "success"

        assert cli.main(["publish-adapter", "jobs", "cancel", "j1", "--yes", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == {"job_id": "j1", "cancelled": True}

    assert [(r.method, r.url.path) for r in calls] == [
        ("GET", "/v1/descript/jobs"),
        ("GET", "/v1/descript/jobs/j1"),
        ("GET", "/v1/descript/jobs/j1"),
        ("DELETE", "/v1/descript/jobs/j1"),
    ]


def test_descript_import_project_and_drive_with_direct_put(tmp_path, monkeypatch, capsys):
    calls: list[tuple[str, str, dict, bytes]] = []
    media = tmp_path / "interview.mp4"
    media.write_bytes(b"mp4-content-1234")

    def reply(req: httpx.Request) -> httpx.Response:
        body = req.read()
        calls.append((req.method, str(req.url), dict(req.headers), body))
        if req.url.path == "/v1/descript/jobs/import/project_media":
            return httpx.Response(
                201,
                json={
                    "job_id": "imp-1",
                    "drive_id": "d1",
                    "drive_name": "Acme",
                    "project_id": "p1",
                    "project_url": "https://app/projects/p1",
                    "upload_urls": {
                        "interview.mp4": {
                            "asset_id": "a1",
                            "artifact_id": "art1",
                            "upload_url": "https://studio.example/v1/studio/import-uploads/imp-1/art1?signature=vs_put_1",
                        }
                    },
                },
            )
        if req.url.path == "/v1/descript/jobs/import/drive_media":
            return httpx.Response(
                201,
                json={
                    "job_id": "drv-1",
                    "drive_id": "d1",
                    "drive_name": "Acme",
                    "folder_id": "root",
                    "upload_urls": {
                        "clips/interview.mp4": {
                            "asset_id": "a2",
                            "artifact_id": "art2",
                            "upload_url": "https://studio.example/v1/studio/drive-media/uploads/drv-1/art2?signature=vs_put_2",
                        }
                    },
                },
            )
        if req.method == "PUT":
            return httpx.Response(204)
        raise AssertionError(f"unexpected {req.method} {req.url}")

    with _mock_client(monkeypatch, reply):
        assert (
            cli.main(
                [
                    "publish-adapter",
                    "import",
                    "project",
                    "--project-name",
                    "Field study",
                    "--file",
                    f"interview.mp4={media}",
                    "--language",
                    "en",
                    "--idempotency-key",
                    "idem-p1",
                    "--upload",
                    "--json",
                ]
            )
            == 0
        )
        proj_out = json.loads(capsys.readouterr().out)
        assert proj_out["job_id"] == "imp-1"
        assert proj_out["uploaded"]["interview.mp4"]["status"] == 204
        assert json.loads(calls[0][3]) == {
            "project_name": "Field study",
            "add_media": {"interview.mp4": {"content_type": "video/mp4", "file_size": 16, "language": "en"}},
        }
        assert calls[0][2]["idempotency-key"] == "idem-p1"
        assert calls[1][0] == "PUT"
        assert "authorization" not in calls[1][2]
        assert calls[1][3] == b"mp4-content-1234"

        assert (
            cli.main(
                [
                    "publish-adapter",
                    "import",
                    "drive",
                    "--rights",
                    "customer-owned",
                    "--folder-id",
                    "root",
                    "--file",
                    f"clips/interview.mp4={media}",
                    "--idempotency-key",
                    "idem-d1",
                    "--upload",
                    "--json",
                ]
            )
            == 0
        )
        drv_out = json.loads(capsys.readouterr().out)
        assert drv_out["job_id"] == "drv-1"
        assert drv_out["uploaded"]["clips/interview.mp4"]["status"] == 204
        assert calls[2][2]["x-studio-media-rights"] == "customer-owned"
        assert calls[2][2]["idempotency-key"] == "idem-d1"
        assert calls[3][0] == "PUT"
        assert "authorization" not in calls[3][2]


def test_descript_drive_inspection_and_download(tmp_path, monkeypatch, capsys):
    calls: list[httpx.Request] = []

    def reply(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if req.url.path == "/v1/studio/drive-media/folders/f1":
            return httpx.Response(200, json={"folder_id": "f1", "path": "clips", "assets": []})
        if req.url.path == "/v1/studio/drive-media/imports/j1/assets":
            return httpx.Response(
                200, json=[{"reference": "a.wav", "folder_id": "root", "state": "success", "asset_id": "a1"}]
            )
        if req.url.path == "/v1/studio/drive-media/assets/a1":
            return httpx.Response(200, json={"asset_id": "a1", "filename": "a.wav", "size_bytes": 4})
        if req.url.path == "/v1/studio/drive-media/assets/a1/content":
            return httpx.Response(200, content=b"RIFF", headers={"content-type": "audio/wav"})
        raise AssertionError(f"unexpected {req.method} {req.url}")

    dest = tmp_path / "downloaded.wav"
    with _mock_client(monkeypatch, reply):
        assert cli.main(["publish-adapter", "drive", "folder", "f1", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["folder_id"] == "f1"

        assert cli.main(["publish-adapter", "drive", "import-assets", "j1", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)[0]["asset_id"] == "a1"

        assert cli.main(["publish-adapter", "drive", "asset", "a1", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["filename"] == "a.wav"

        assert cli.main(["publish-adapter", "drive", "download", "a1", "--out", str(dest), "--json"]) == 0
        info = json.loads(capsys.readouterr().out)
        assert info["bytes"] == 4
        assert dest.read_bytes() == b"RIFF"

    assert [(r.method, r.url.path) for r in calls] == [
        ("GET", "/v1/studio/drive-media/folders/f1"),
        ("GET", "/v1/studio/drive-media/imports/j1/assets"),
        ("GET", "/v1/studio/drive-media/assets/a1"),
        ("GET", "/v1/studio/drive-media/assets/a1/content"),
    ]


def test_descript_agent_and_export_transcript(tmp_path, monkeypatch, capsys):
    calls: list[httpx.Request] = []

    def reply(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if req.url.path == "/v1/descript/agent/models":
            return httpx.Response(
                200,
                json={"availableModels": [{"id": "auto", "cost": "medium"}], "aliases": []},
            )
        if req.url.path == "/v1/descript/jobs/agent":
            return httpx.Response(
                201,
                json={
                    "job_id": "ag-1",
                    "project_id": "p1",
                    "project_url": "https://app/projects/p1",
                    "drive_id": "d1",
                    "drive_name": "Acme",
                    "conversation_id": "c1",
                    "resolved_model": "auto",
                },
            )
        if req.url.path == "/v1/descript/export/transcript":
            return httpx.Response(
                200,
                content=b"1\n00:00:00,000 --> 00:00:01,000\nHello\n",
                headers={"content-type": "application/x-subrip", "x-composition-id": "comp-1"},
            )
        raise AssertionError(f"unexpected {req.method} {req.url}")

    with _mock_client(monkeypatch, reply):
        assert cli.main(["publish-adapter", "agent", "models", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["availableModels"][0]["id"] == "auto"

        # Validation: cannot omit both --project-id and --project-name
        assert cli.main(["publish-adapter", "agent", "run", "--prompt", "Trim intro"]) == 1
        assert "exactly one" in capsys.readouterr().err

        assert (
            cli.main(
                [
                    "publish-adapter",
                    "agent",
                    "run",
                    "--project-id",
                    "p1",
                    "--prompt",
                    "Trim intro",
                    "--model",
                    "auto",
                    "--idempotency-key",
                    "ag-key",
                    "--json",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["job_id"] == "ag-1"
        assert calls[-1].headers["idempotency-key"] == "ag-key"

        # Export transcript to stdout JSON
        assert (
            cli.main(
                [
                    "publish-adapter",
                    "export",
                    "transcript",
                    "p1",
                    "--format",
                    "srt",
                    "--timecodes-paragraphs",
                    "--include-markers",
                    "--json",
                ]
            )
            == 0
        )
        exp = json.loads(capsys.readouterr().out)
        assert exp["composition_id"] == "comp-1"
        assert "Hello" in exp["content"]
        assert json.loads(calls[-1].content)["timecodes"] == {"on_paragraphs": True}

        # Binary docx requires --out
        assert cli.main(["publish-adapter", "export", "transcript", "p1", "--format", "docx"]) == 1
        assert "--out" in capsys.readouterr().err

        out_file = tmp_path / "transcript.srt"
        assert (
            cli.main(
                ["publish-adapter", "export", "transcript", "p1", "--format", "srt", "--out", str(out_file), "--json"]
            )
            == 0
        )
        assert out_file.read_text().startswith("1\n")
        assert json.loads(capsys.readouterr().out)["path"] == str(out_file)


def test_descript_publish_and_handoff_routes(tmp_path, monkeypatch, capsys):
    calls: list[httpx.Request] = []
    slug = "a" * 32
    rev = "b" * 32
    shared_rev = "c" * 64

    def reply(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if req.url.path == "/v1/descript/jobs/publish":
            return httpx.Response(
                201,
                json={
                    "job_id": "pub-1",
                    "project_id": "p1",
                    "drive_id": "d1",
                    "drive_name": "Acme",
                    "project_url": "https://app/p1",
                },
            )
        if req.url.path == "/v1/studio/projects/p1/private-publications":
            return httpx.Response(201, json={"slug": slug, "share_url": f"https://app/published/{slug}"})
        if req.url.path == f"/v1/descript/published_projects/{slug}":
            return httpx.Response(
                200,
                json={"project_id": "p1", "privacy": "private", "publish_type": "video"},
                headers={"x-studio-playback-revision": rev},
            )
        if req.url.path == f"/v1/studio/shared/{slug}":
            assert "authorization" not in req.headers
            return httpx.Response(
                200,
                json={"title": "Demo", "privacy": "unlisted", "publish_type": "video"},
                headers={"x-studio-playback-revision": shared_rev},
            )
        if req.url.path.endswith("/media/tok1"):
            if "/shared/" in req.url.path:
                assert "authorization" not in req.headers
            else:
                assert "authorization" in req.headers
            return httpx.Response(200, content=b"WEBVTT\n\n", headers={"content-type": "text/vtt"})
        if "/playback/" in req.url.path:
            if "/shared/" in req.url.path:
                assert "authorization" not in req.headers
            else:
                assert "authorization" in req.headers
            return httpx.Response(200, content=b"MP4BYTES", headers={"content-type": "video/mp4"})
        if req.url.path == "/v1/descript/edit_in_descript/schema":
            return httpx.Response(201, json={"url": "https://app/partner-import#partner_import=abc"})
        if req.url.path == "/v1/studio/partner-handoffs/preview":
            return httpx.Response(200, json={"name": "clip.mp4", "drive_id": "d1", "drive_name": "Acme"})
        if req.url.path == "/v1/studio/partner-handoffs/import":
            return httpx.Response(201, json={"project_id": "p2"})
        raise AssertionError(f"unexpected {req.method} {req.url}")

    with _mock_client(monkeypatch, reply):
        assert (
            cli.main(
                [
                    "publish-adapter",
                    "publish",
                    "create",
                    "p1",
                    "--media-type",
                    "Video",
                    "--resolution",
                    "1080p",
                    "--access-level",
                    "unlisted",
                    "--json",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["job_id"] == "pub-1"

        assert cli.main(["publish-adapter", "publish", "private", "p1", "--render-job-id", "rj-1", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["slug"] == slug

        assert cli.main(["publish-adapter", "publish", "show", slug, "--json"]) == 0
        show_out = json.loads(capsys.readouterr().out)
        assert show_out["playback_revision"] == rev

        assert cli.main(["publish-adapter", "publish", "shared", slug, "--json"]) == 0
        shared_out = json.loads(capsys.readouterr().out)
        assert shared_out["playback_revision"] == shared_rev

        vtt_priv = tmp_path / "priv.vtt"
        assert (
            cli.main(
                [
                    "publish-adapter",
                    "publish",
                    "download",
                    slug,
                    "--token",
                    "tok1",
                    "--captions",
                    "--out",
                    str(vtt_priv),
                    "--json",
                ]
            )
            == 0
        )
        assert vtt_priv.read_bytes() == b"WEBVTT\n\n"
        assert calls[-1].url.params["captions"] == "true"
        capsys.readouterr()

        vtt_shared = tmp_path / "shared.vtt"
        assert (
            cli.main(
                [
                    "publish-adapter",
                    "publish",
                    "download",
                    slug,
                    "--token",
                    "tok1",
                    "--shared",
                    "--captions",
                    "--out",
                    str(vtt_shared),
                    "--json",
                ]
            )
            == 0
        )
        assert vtt_shared.read_bytes() == b"WEBVTT\n\n"
        capsys.readouterr()

        mp4_priv = tmp_path / "priv.mp4"
        assert cli.main(["publish-adapter", "publish", "playback", slug, rev, "--out", str(mp4_priv), "--json"]) == 0
        assert mp4_priv.read_bytes() == b"MP4BYTES"
        capsys.readouterr()

        mp4_shared = tmp_path / "shared.mp4"
        assert (
            cli.main(
                [
                    "publish-adapter",
                    "publish",
                    "playback",
                    slug,
                    shared_rev,
                    "--shared",
                    "--out",
                    str(mp4_shared),
                    "--json",
                ]
            )
            == 0
        )
        assert mp4_shared.read_bytes() == b"MP4BYTES"
        capsys.readouterr()

        assert (
            cli.main(
                [
                    "publish-adapter",
                    "handoff",
                    "issue",
                    "--partner-drive-id",
                    "d1",
                    "--uri",
                    "https://media.example.com/clip.mp4",
                    "--name",
                    "clip.mp4",
                    "--start-offset",
                    "0",
                    "--json",
                ]
            )
            == 0
        )
        assert "partner_import=" in json.loads(capsys.readouterr().out)["url"]

        nonce = "A" * 43
        assert cli.main(["publish-adapter", "handoff", "preview", nonce, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["name"] == "clip.mp4"

        assert (
            cli.main(
                ["publish-adapter", "handoff", "redeem", nonce, "--drive-id", "d1", "--folder", "/inbox", "--json"]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["project_id"] == "p2"

    assert [(r.method, r.url.path) for r in calls] == [
        ("POST", "/v1/descript/jobs/publish"),
        ("POST", "/v1/studio/projects/p1/private-publications"),
        ("GET", f"/v1/descript/published_projects/{slug}"),
        ("GET", f"/v1/studio/shared/{slug}"),
        ("GET", f"/v1/studio/published/{slug}/media/tok1"),
        ("GET", f"/v1/studio/shared/{slug}/media/tok1"),
        ("GET", f"/v1/studio/published/{slug}/playback/{rev}"),
        ("GET", f"/v1/studio/shared/{slug}/playback/{shared_rev}"),
        ("POST", "/v1/descript/edit_in_descript/schema"),
        ("POST", "/v1/studio/partner-handoffs/preview"),
        ("POST", "/v1/studio/partner-handoffs/import"),
    ]


def test_publish_adapter_error_body_surfaces_message_and_exits_4(monkeypatch, capsys):
    def reply(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "not_found", "message": "Job not found."})

    with _mock_client(monkeypatch, reply):
        assert cli.main(["publish-adapter", "jobs", "show", "missing", "--json"]) == 4
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "HTTP 404: Job not found." in captured.err


def test_cli_help_and_docs_have_no_competitor_named_top_level_group():
    from pathlib import Path

    parser = cli.build_parser()
    root_help = parser.format_help()
    assert "publish-adapter" in root_help
    assert "descript" not in root_help.lower()

    sub = next(a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
    assert "publish-adapter" in sub.choices
    assert "descript" not in sub.choices

    group_parser = sub.choices["publish-adapter"]
    assert "descript" not in group_parser.format_help().lower()

    for sub_name, sub_parser in group_parser._subparsers._group_actions[0].choices.items():
        text = sub_parser.format_help()
        assert "descript" not in text.lower(), f"competitor name leaked into publish-adapter {sub_name} --help"

    cli_doc = Path(__file__).resolve().parents[1] / "docs" / "CLI.md"
    doc_text = cli_doc.read_text(encoding="utf-8")
    assert "## Studio publish & media adapter (`publish-adapter`)" in doc_text
    assert "Descript-compatible" not in doc_text
    assert "video-studio descript" not in doc_text
