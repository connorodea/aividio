"""Unit tests for `video-studio scene-editor` CLI group (VS-08-004)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import httpx
import pytest

from video_studio import cli
from video_studio.client import Client

JOB_ID = "11111111-1111-4111-8111-111111111111"
CHILD_ID = "22222222-2222-4222-8222-222222222222"
UPLOAD_ID = "33333333-3333-4333-8333-333333333333"

SCENES_PAYLOAD = {
    "job_id": JOB_ID,
    "duration_ms": 6000,
    "width": 1080,
    "height": 1920,
    "fps": 30,
    "scenes": [
        {
            "index": 0,
            "asset_id": "visual_00",
            "kind": "image",
            "path": "media/scene_00.png",
            "sha256": "a" * 64,
            "start_ms": 0,
            "duration_ms": 2000,
            "motion": "zoom_in",
            "provenance": {"source": "procedural", "license": "generated"},
            "captions": ["Alpha scene"],
        },
        {
            "index": 1,
            "asset_id": "visual_01",
            "kind": "image",
            "path": "media/scene_01.png",
            "sha256": "b" * 64,
            "start_ms": 2000,
            "duration_ms": 2000,
            "motion": "zoom_out",
            "provenance": {"source": "procedural", "license": "generated"},
            "captions": ["Bravo scene"],
        },
        {
            "index": 2,
            "asset_id": "visual_02",
            "kind": "image",
            "path": "media/scene_02.png",
            "sha256": "c" * 64,
            "start_ms": 4000,
            "duration_ms": 2000,
            "motion": "zoom_in",
            "provenance": {"source": "procedural", "license": "generated"},
            "captions": ["Charlie scene"],
        },
    ],
}

CHILD_JOB_PAYLOAD = {
    "id": CHILD_ID,
    "topic": "Ocean tides",
    "template": "bold",
    "kind": "video",
    "source_job_id": JOB_ID,
    "status": "succeeded",
    "stage": None,
    "progress": 1.0,
    "detail": "done",
    "attempts": 1,
    "error": None,
    "options": {
        "scene_edit": {
            "version_number": 2,
            "parent_job_id": JOB_ID,
            "root_job_id": JOB_ID,
            "edit_summary": ["reorder:2,0,1"],
            "reused_asset_ids": ["narration", "visual_00", "visual_01", "visual_02"],
            "created_asset_ids": [],
            "timeline_sha256": "d" * 64,
            "entry_hash": "e" * 64,
        }
    },
    "result": {"duration_ms": 6000, "scenes": 3},
    "created_at": "2026-12-13T00:00:00Z",
    "started_at": "2026-12-13T00:00:01Z",
    "finished_at": "2026-12-13T00:00:05Z",
}

VERSIONS_PAYLOAD = {
    "job_id": CHILD_ID,
    "root_job_id": JOB_ID,
    "hash_chain_verified": True,
    "versions": [
        {
            "version_number": 1,
            "job_id": JOB_ID,
            "parent_job_id": None,
            "root_job_id": JOB_ID,
            "status": "succeeded",
            "edit_summary": ["initial"],
            "reused_asset_ids": [],
            "created_asset_ids": ["narration", "visual_00", "visual_01", "visual_02"],
            "timeline_sha256": "1" * 64,
            "entry_hash": "2" * 64,
            "prev_entry_hash": "GENESIS",
            "created_at": "2026-12-13T00:00:00Z",
        },
        {
            "version_number": 2,
            "job_id": CHILD_ID,
            "parent_job_id": JOB_ID,
            "root_job_id": JOB_ID,
            "status": "succeeded",
            "edit_summary": ["reorder:2,0,1"],
            "reused_asset_ids": ["narration", "visual_00", "visual_01", "visual_02"],
            "created_asset_ids": [],
            "timeline_sha256": "d" * 64,
            "entry_hash": "e" * 64,
            "prev_entry_hash": "2" * 64,
            "created_at": "2026-12-13T00:00:10Z",
        },
    ],
}


def _mock_http(monkeypatch, handler):
    monkeypatch.setenv("VS_API_URL", "https://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_test_key")
    transport = httpx.MockTransport(handler)
    real_init = Client.__init__

    def _patched_init(self, cfg, http=None, **kwargs):
        if http is None:
            http = httpx.Client(
                base_url=cfg.url,
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                transport=transport,
            )
        real_init(self, cfg, http=http, **kwargs)

    monkeypatch.setattr(Client, "__init__", _patched_init)


def test_scene_editor_list_json_and_table(monkeypatch, capsys):
    seen: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        return httpx.Response(200, json=SCENES_PAYLOAD)

    _mock_http(monkeypatch, handler)

    assert cli.main(["scene-editor", "list", JOB_ID, "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["job_id"] == JOB_ID
    assert len(doc["scenes"]) == 3
    assert seen == [("GET", f"/v1/jobs/{JOB_ID}/scenes")]

    assert cli.main(["scene-editor", "list", JOB_ID]) == 0
    out = capsys.readouterr().out
    assert "visual_00" in out and "Alpha scene" in out


def test_scene_editor_reorder_replace_regenerate_edit_json(monkeypatch, capsys, tmp_path: Path):
    bodies: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == f"/v1/jobs/{JOB_ID}/scenes":
            bodies.append(json.loads(req.content))
            return httpx.Response(202, json=CHILD_JOB_PAYLOAD)
        if req.method == "GET" and req.url.path == f"/v1/jobs/{CHILD_ID}":
            return httpx.Response(200, json=CHILD_JOB_PAYLOAD)
        return httpx.Response(404, json={"detail": "not found"})

    _mock_http(monkeypatch, handler)

    # reorder
    assert cli.main(["scene-editor", "reorder", JOB_ID, "--order", "2,0,1", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == CHILD_ID
    assert bodies[-1] == {"ops": [{"op": "reorder", "order": [2, 0, 1]}]}

    # replace
    assert (
        cli.main(
            [
                "scene-editor",
                "replace",
                JOB_ID,
                "--scene",
                "1",
                "--upload-id",
                UPLOAD_ID,
                "--motion",
                "zoom_out",
                "--yes",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["id"] == CHILD_ID
    assert bodies[-1] == {"ops": [{"op": "replace", "scene_index": 1, "upload_id": UPLOAD_ID, "motion": "zoom_out"}]}

    # regenerate with --wait
    assert (
        cli.main(
            [
                "scene-editor",
                "regenerate",
                JOB_ID,
                "--scene",
                "2",
                "--prompt",
                "Neon   horizon  grid",
                "--motion",
                "zoom_in",
                "--wait",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"
    assert bodies[-1] == {
        "ops": [{"op": "regenerate", "scene_index": 2, "prompt": "Neon horizon grid", "motion": "zoom_in"}]
    }

    # edit via @file
    ops_file = tmp_path / "ops.json"
    ops_file.write_text(
        json.dumps(
            {
                "ops": [
                    {"op": "reorder", "order": [1, 0, 2]},
                    {"op": "regenerate", "scene_index": 0, "prompt": "Sunset lighthouse"},
                ]
            }
        ),
        encoding="utf-8",
    )
    assert cli.main(["scene-editor", "edit", JOB_ID, "--ops", f"@{ops_file}", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == CHILD_ID
    assert len(bodies[-1]["ops"]) == 2


def test_scene_editor_versions_json_and_table(monkeypatch, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "GET" and req.url.path == f"/v1/jobs/{CHILD_ID}/versions"
        return httpx.Response(200, json=VERSIONS_PAYLOAD)

    _mock_http(monkeypatch, handler)

    assert cli.main(["scene-editor", "versions", CHILD_ID, "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["hash_chain_verified"] is True
    assert [v["version_number"] for v in doc["versions"]] == [1, 2]

    assert cli.main(["scene-editor", "versions", CHILD_ID]) == 0
    out = capsys.readouterr().out
    assert "v1" in out and "v2" in out and "verified" in out


def test_scene_editor_error_exit_codes_and_help(monkeypatch, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        if "404" in req.url.path:
            return httpx.Response(404, json={"detail": "job not found", "error": {"code": "not_found"}})
        return httpx.Response(422, json={"detail": "invalid order", "error": {"code": "validation_error"}})

    _mock_http(monkeypatch, handler)

    # 404 -> semantic exit code 4, structured JSON error on stderr, empty stdout
    missing_id = f"00000404-{str(uuid.uuid4())[9:]}"
    rc = cli.main(["scene-editor", "list", missing_id, "--json"])
    assert rc == 4
    cap = capsys.readouterr()
    assert cap.out == ""
    err_doc = json.loads(cap.err)
    assert err_doc["status"] == 404 and err_doc["exitCode"] == 4

    # Bad local CLI arguments -> exit code 2
    rc_bad = cli.main(["scene-editor", "reorder", JOB_ID, "--order", "0,0,1", "--json"])
    assert rc_bad == 2
    cap_bad = capsys.readouterr()
    assert cap_bad.out == ""
    assert json.loads(cap_bad.err)["exitCode"] == 2

    rc_empty_prompt = cli.main(["scene-editor", "regenerate", JOB_ID, "--scene", "0", "--prompt", "   ", "--json"])
    assert rc_empty_prompt == 2

    # Whop-style group help
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["scene-editor", "--help"])
    assert exc.value.code == 0
    help_out = capsys.readouterr().out
    assert "video-studio scene-editor —" in help_out
    for cmd in ("list", "reorder", "replace", "regenerate", "edit", "versions"):
        assert f"  {cmd}" in help_out
