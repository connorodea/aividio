"""CLI tests for `video-studio custom-templates`, `video-studio presets save-from-job`,
`video-studio presets create --music`, `video-studio batch --preset-id`, and `video-studio make --music`.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import httpx
import pytest

from video_studio import cli
from video_studio.client import Client, ClientConfig

JOB_ID = str(uuid.uuid4())
PRESET_ID = str(uuid.uuid4())
BATCH_ID = str(uuid.uuid4())

BUILTIN_TPL = {
    "id": "bold",
    "origin": "builtin",
    "name": "Bold",
    "description": "High-impact default.",
    "caption_style": {"font_size": 68, "text_color": "#FFFFFF"},
    "voice": None,
    "preview_url": "/v1/templates/bold/preview.png",
    "preview_sha256": "a" * 64,
    "preview_dimensions": [540, 960],
}

CUSTOM_TPL = {
    "id": "solaris-editorial",
    "origin": "tenant",
    "name": "Solaris Editorial",
    "description": "Gold captions on indigo pill.",
    "caption_style": {"font_size": 76, "text_color": "#FFD166", "box_color": "#1D1E4EE0"},
    "voice": "af_heart",
    "transition": "wipeleft",
    "motion_pattern": ["zoom_in", "zoom_out"],
    "words_per_caption": 4,
    "tts_words_per_minute": 165,
    "tail_ms": 500,
    "preview_url": "/v1/templates/solaris-editorial/preview.png",
    "preview_sha256": "b" * 64,
    "preview_dimensions": [540, 960],
}

SAVED_PRESET = {
    "id": PRESET_ID,
    "kind": "preset",
    "name": "Solaris Preset",
    "config": {
        "template": "solaris-editorial",
        "voice": "af_heart",
        "music": "music-dark-meditations",
        "effects": True,
        "transition": "wipeleft",
        "caption_style": "pop",
    },
    "created_at": "2026-12-13T00:00:00Z",
    "updated_at": "2026-12-13T00:00:00Z",
}

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.fixture
def mock_http(monkeypatch):
    calls: list[tuple[str, str, dict | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8")) if req.content else None
        calls.append((req.method, req.url.path, body))
        path = req.url.path
        if req.method == "GET" and path == "/v1/templates":
            return httpx.Response(200, json=[BUILTIN_TPL, CUSTOM_TPL])
        if req.method == "POST" and path == "/v1/templates":
            return httpx.Response(201, json={**CUSTOM_TPL, **(body or {})})
        if req.method == "GET" and path == "/v1/templates/solaris-editorial":
            return httpx.Response(200, json=CUSTOM_TPL)
        if req.method == "PATCH" and path == "/v1/templates/solaris-editorial":
            return httpx.Response(200, json={**CUSTOM_TPL, **(body or {})})
        if req.method == "DELETE" and path == "/v1/templates/solaris-editorial":
            return httpx.Response(200, json=CUSTOM_TPL)
        if req.method == "GET" and path == "/v1/templates/solaris-editorial/preview.png":
            return httpx.Response(200, content=PNG_BYTES, headers={"content-type": "image/png"})
        if req.method == "GET" and path == "/v1/templates/missing-tpl":
            return httpx.Response(404, json={"detail": "template not found"})
        if req.method == "POST" and path == f"/v1/jobs/{JOB_ID}/preset":
            return httpx.Response(201, json={**SAVED_PRESET, "name": (body or {}).get("name", "Solaris Preset")})
        if req.method == "POST" and path == "/v1/presets":
            return httpx.Response(201, json={**SAVED_PRESET, "config": (body or {}).get("config", {})})
        if req.method == "POST" and path == "/v1/batches":
            return httpx.Response(
                202,
                json={
                    "id": BATCH_ID,
                    "name": (body or {}).get("name", "b"),
                    "template": "solaris-editorial",
                    "created_at": "2026-12-13T00:00:00Z",
                    "counts": {"queued": 2, "running": 0, "succeeded": 0, "failed": 0, "cancelled": 0},
                    "progress": 0.0,
                    "jobs": [
                        {"id": JOB_ID, "topic": "Topic one", "template": "solaris-editorial", "status": "queued"},
                        {
                            "id": str(uuid.uuid4()),
                            "topic": "Topic two",
                            "template": "solaris-editorial",
                            "status": "queued",
                        },
                    ],
                },
            )
        if req.method == "POST" and path == "/v1/jobs":
            return httpx.Response(
                202,
                json={
                    "id": JOB_ID,
                    "topic": (body or {}).get("topic", "t"),
                    "template": (body or {}).get("template", "bold"),
                    "status": "queued",
                    "options": {"music": (body or {}).get("music")},
                },
            )
        return httpx.Response(404, json={"detail": f"unhandled {req.method} {path}"})

    client = Client(
        ClientConfig(url="http://testserver", api_key="test-key"),
        http=httpx.Client(base_url="http://testserver", transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(cli, "_client", lambda: client)
    return calls


def test_custom_templates_list_and_origin_filter(mock_http, capsys):
    assert cli.main(["custom-templates", "list", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in rows] == ["bold", "solaris-editorial"]

    assert cli.main(["custom-templates", "list", "--origin", "tenant", "--json"]) == 0
    tenant_rows = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in tenant_rows] == ["solaris-editorial"]

    # Human table mode
    assert cli.main(["custom-templates", "list"]) == 0
    assert "solaris-editorial" in capsys.readouterr().out


def test_custom_templates_show_create_update_delete_preview(mock_http, capsys, tmp_path: Path):
    # Show
    assert cli.main(["custom-templates", "show", "solaris-editorial", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["id"] == "solaris-editorial" and shown["origin"] == "tenant"

    # Create via flags
    rc = cli.main(
        [
            "custom-templates",
            "create",
            "solaris-editorial",
            "--name",
            "Solaris Editorial",
            "--description",
            "Gold captions on indigo pill.",
            "--text-color",
            "#FFD166",
            "--box-color",
            "#1D1E4EE0",
            "--transition",
            "wipeleft",
            "--motion",
            "zoom_in,zoom_out",
            "--voice",
            "af_heart",
            "--json",
        ]
    )
    assert rc == 0
    created = json.loads(capsys.readouterr().out)
    assert created["id"] == "solaris-editorial"
    assert mock_http[-1][0] == "POST" and mock_http[-1][1] == "/v1/templates"
    assert mock_http[-1][2]["motion_pattern"] == ["zoom_in", "zoom_out"]
    assert mock_http[-1][2]["caption_style"]["text_color"] == "#FFD166"

    # Update via flags
    rc = cli.main(["custom-templates", "update", "solaris-editorial", "--name", "Solaris Pro", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["name"] == "Solaris Pro"
    assert mock_http[-1] == ("PATCH", "/v1/templates/solaris-editorial", {"name": "Solaris Pro"})

    # Preview downloads PNG
    out_png = tmp_path / "preview.png"
    rc = cli.main(["custom-templates", "preview", "solaris-editorial", "--out", str(out_png), "--json"])
    assert rc == 0
    prev = json.loads(capsys.readouterr().out)
    assert prev["template_id"] == "solaris-editorial"
    assert out_png.read_bytes() == PNG_BYTES

    # Delete never prompts with --yes / --json
    rc = cli.main(["custom-templates", "delete", "solaris-editorial", "--yes", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["id"] == "solaris-editorial"
    assert mock_http[-1][0] == "DELETE"


def test_custom_templates_negative_and_404_exit_nonzero(mock_http, capsys):
    # Missing required name/description on create -> exit 2
    assert cli.main(["custom-templates", "create", "bad-tpl"]) == 2
    assert "requires --name and --description" in capsys.readouterr().err

    # Empty update -> exit 2
    assert cli.main(["custom-templates", "update", "solaris-editorial"]) == 2
    assert "nothing to update" in capsys.readouterr().err

    # 404 from API -> non-zero exit code (4 = not found)
    rc = cli.main(["custom-templates", "show", "missing-tpl", "--json"])
    assert rc != 0


def test_presets_save_from_job_and_music_and_batch_preset_cli(mock_http, capsys, tmp_path: Path):
    # presets save-from-job
    rc = cli.main(
        [
            "presets",
            "save-from-job",
            JOB_ID,
            "My Saved Preset",
            "--music",
            "music-dark-meditations",
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["id"] == PRESET_ID
    assert mock_http[-1] == (
        "POST",
        f"/v1/jobs/{JOB_ID}/preset",
        {"name": "My Saved Preset", "overrides": {"music": "music-dark-meditations"}},
    )

    # presets create --music
    rc = cli.main(
        [
            "presets",
            "create",
            "With Music",
            "--template",
            "solaris-editorial",
            "--music",
            "music-dark-meditations",
            "--json",
        ]
    )
    assert rc == 0
    capsys.readouterr()
    assert mock_http[-1][2]["config"]["music"] == "music-dark-meditations"

    # batch --preset-id --music --no-wait --json
    topics_file = tmp_path / "topics.txt"
    topics_file.write_text("Topic one\nTopic two\n", encoding="utf-8")
    rc = cli.main(
        [
            "batch",
            str(topics_file),
            "--name",
            "Campaign",
            "--preset-id",
            PRESET_ID,
            "--music",
            "music-dark-meditations",
            "--no-wait",
            "--json",
        ]
    )
    assert rc == 0
    batch_out = json.loads(capsys.readouterr().out)
    assert batch_out["id"] == BATCH_ID
    assert mock_http[-1][0] == "POST" and mock_http[-1][1] == "/v1/batches"
    assert mock_http[-1][2]["preset_id"] == PRESET_ID
    assert mock_http[-1][2]["music"] == "music-dark-meditations"
    assert "template" not in mock_http[-1][2], "default template should be omitted so preset template wins"

    # make --music --no-wait --json
    rc = cli.main(["make", "Music test topic", "--music", "music-dark-meditations", "--no-wait", "--json"])
    assert rc == 0
    job_out = json.loads(capsys.readouterr().out)
    assert job_out["id"] == JOB_ID
    assert mock_http[-1][2]["music"] == "music-dark-meditations"
