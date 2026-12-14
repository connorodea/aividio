"""CLI tests for `video-studio link-imports` (VS-09-007)."""

from __future__ import annotations

import json

import httpx

from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig

IMPORT_ID = "11111111-1111-4111-8111-111111111111"
JOB_ID = "22222222-2222-4222-8222-222222222222"
UPLOAD_ID = "33333333-3333-4333-8333-333333333333"
STATEMENT = "I own the copyright to this video and authorize Video Studio to import it."

SAMPLE_ITEM = {
    "id": IMPORT_ID,
    "job_id": JOB_ID,
    "upload_id": UPLOAD_ID,
    "project_id": None,
    "platform": "youtube",
    "source_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "external_video_id": "dQw4w9WgXcQ",
    "source_title": "Owner Demo",
    "source_author": "Creator",
    "filename": "youtube_dQw4w9WgXcQ.mp4",
    "downloader": "yt-dlp",
    "rights_attested": True,
    "rights_statement": STATEMENT,
    "license_basis": "owner",
    "attested_by": "creator@example.com",
    "attested_at": "2026-12-13T00:00:00Z",
    "attribution": "Creator",
    "provenance": {"source": "link_import:youtube", "rights_statement": STATEMENT, "rights_attested": True},
    "status": "succeeded",
    "error": None,
    "size_bytes": 123456,
    "duration_ms": 4000,
    "width": 1080,
    "height": 1920,
    "sha256": "a" * 64,
    "created_at": "2026-12-13T00:00:00Z",
    "completed_at": "2026-12-13T00:00:03Z",
}


def _mount(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    client = Client(
        ClientConfig("https://api.example", "vs_test_key"),
        http=httpx.Client(base_url="https://api.example", transport=transport),
    )
    monkeypatch.setattr(cli, "_client", lambda: client)


def test_cli_link_imports_all_commands_json_and_human(monkeypatch, capsys):
    seen: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        if req.url.path == "/v1/link-imports/platforms":
            return httpx.Response(
                200,
                json={
                    "platforms": [
                        {
                            "id": "youtube",
                            "label": "YouTube",
                            "hosts": ["youtube.com"],
                            "downloader": "yt-dlp",
                            "requires_rights_attestation": True,
                            "drm_circumvention_allowed": False,
                            "notes": "Owner-attested YouTube links.",
                        }
                    ],
                    "license_bases": ["owner", "authorized-license", "public-domain", "creative-commons"],
                    "rights_attestation_required": True,
                    "drm_circumvention_allowed": False,
                    "ssrf_guard_enabled": True,
                    "limits": {"plan": "pro", "max_video_bytes": 536870912, "max_video_seconds": 600},
                },
            )
        if req.url.path == "/v1/link-imports/inspect":
            return httpx.Response(
                200,
                json={
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "platform": "youtube",
                    "downloader": "yt-dlp",
                    "external_video_id": "dQw4w9WgXcQ",
                    "ssrf_checked": True,
                    "rights_attestation_required": True,
                    "drm_circumvention_allowed": False,
                    "limits": {"plan": "pro", "max_video_bytes": 536870912, "max_video_seconds": 600},
                },
            )
        if req.url.path == "/v1/link-imports" and req.method == "POST":
            body = json.loads(req.content)
            assert body["rights_attested"] is True
            assert body["rights_statement"] == STATEMENT
            return httpx.Response(202, json=SAMPLE_ITEM)
        if req.url.path == "/v1/link-imports" and req.method == "GET":
            return httpx.Response(200, json=[SAMPLE_ITEM])
        if req.url.path == f"/v1/link-imports/{IMPORT_ID}" and req.method == "GET":
            return httpx.Response(200, json=SAMPLE_ITEM)
        if req.url.path == f"/v1/link-imports/{IMPORT_ID}/provenance":
            return httpx.Response(
                200,
                json={
                    "link_import_id": IMPORT_ID,
                    "upload_id": UPLOAD_ID,
                    "platform": "youtube",
                    "source_url": SAMPLE_ITEM["source_url"],
                    "external_video_id": "dQw4w9WgXcQ",
                    "downloader": "yt-dlp",
                    "drm_checked": True,
                    "rights_attested": True,
                    "rights_statement": STATEMENT,
                    "license_basis": "owner",
                    "attested_by": "creator@example.com",
                    "attested_at": "2026-12-13T00:00:00Z",
                    "sha256": "a" * 64,
                    "provenance": SAMPLE_ITEM["provenance"],
                },
            )
        if req.url.path == f"/v1/link-imports/{IMPORT_ID}/caption":
            return httpx.Response(
                202,
                json={"id": JOB_ID, "status": "succeeded", "source_upload_id": UPLOAD_ID},
            )
        if req.url.path == f"/v1/link-imports/{IMPORT_ID}" and req.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404, json={"detail": "not found"})

    _mount(monkeypatch, handler)

    # platforms
    assert cli.main(["link-imports", "platforms", "--json"]) == cli_output.EXIT_OK
    assert json.loads(capsys.readouterr().out)["rights_attestation_required"] is True
    assert cli.main(["link-imports", "platforms"]) == cli_output.EXIT_OK
    capsys.readouterr()

    # inspect
    assert cli.main(["link-imports", "inspect", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["platform"] == "youtube"
    assert cli.main(["link-imports", "inspect", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"]) == 0
    capsys.readouterr()

    # create
    assert (
        cli.main(
            [
                "link-imports",
                "create",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "--rights-attested",
                "--rights-statement",
                STATEMENT,
                "--attested-by",
                "creator@example.com",
                "--idempotency-key",
                "k1",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["id"] == IMPORT_ID

    # list
    assert cli.main(["link-imports", "list", "--status", "succeeded", "--platform", "youtube", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == IMPORT_ID

    # show
    assert cli.main(["link-imports", "show", IMPORT_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["rights_statement"] == STATEMENT
    assert cli.main(["link-imports", "show", IMPORT_ID]) == 0
    capsys.readouterr()

    # provenance
    assert cli.main(["link-imports", "provenance", IMPORT_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["drm_checked"] is True
    assert cli.main(["link-imports", "provenance", IMPORT_ID]) == 0
    capsys.readouterr()

    # caption
    assert cli.main(["link-imports", "caption", IMPORT_ID, "--style", "pop", "--aspect", "9:16", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == JOB_ID

    # delete (--yes skips prompt)
    assert cli.main(["link-imports", "delete", IMPORT_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["deleted"] is True


def test_cli_link_imports_negative_paths(monkeypatch, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == f"/v1/link-imports/{IMPORT_ID}":
            return httpx.Response(404, json={"detail": "link import not found"})
        return httpx.Response(422, json={"detail": "rights_attested must be true"})

    _mount(monkeypatch, handler)

    # Missing --rights-attested fails locally with non-zero and JSON error on stderr
    rc = cli.main(
        [
            "link-imports",
            "create",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "--rights-statement",
            STATEMENT,
            "--attested-by",
            "creator@example.com",
            "--json",
        ]
    )
    assert rc != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "rights attestation" in captured.err.lower()

    # 404 maps to EXIT_NOT_FOUND (4)
    rc_404 = cli.main(["link-imports", "show", IMPORT_ID, "--json"])
    assert rc_404 == cli_output.EXIT_NOT_FOUND
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err)["status"] == 404
