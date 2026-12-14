"""CLI tests for `video-studio templates from-url*` and backward-compatible `video-studio templates`."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import httpx
import pytest

from video_studio import cli
from video_studio.client import Client, ClientConfig

STYLE_ID = str(uuid.uuid4())
JOB_ID = str(uuid.uuid4())


def _sample_style_job(*, status: str = "succeeded") -> dict:
    return {
        "id": STYLE_ID,
        "job_id": JOB_ID,
        "source_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "platform": "youtube",
        "requested_name": "Punchy Explainer",
        "status": status,
        "completeness": "full",
        "current_stage": "preview" if status == "succeeded" else "analyze",
        "progress": 1.0 if status == "succeeded" else 0.4,
        "fallback_reason": None,
        "error": None,
        "tier": "draft",
        "paid_model_calls": 0,
        "provenance": "reference-analysis-only",
        "stages": {
            "fetch": {"stage": "fetch", "status": "succeeded"},
            "analyze": {"stage": "analyze", "status": "succeeded"},
            "synthesize": {"stage": "synthesize", "status": "succeeded"},
            "preview": {"stage": "preview", "status": status},
        },
        "template_draft": {
            "id": "punchy-explainer",
            "name": "Punchy Explainer",
            "description": "Extracted from youtube URL.",
            "caption_style": {
                "font_size": 72,
                "text_color": "#FFE600",
                "stroke_color": "#000000",
                "stroke_width": 6,
                "box_color": "#000000CC",
                "max_width_ratio": 0.86,
                "y_ratio": 0.72,
            },
            "motion_pattern": ["zoom_in"],
            "words_per_caption": 3,
            "tts_words_per_minute": 170,
            "tail_ms": 500,
            "transition": "fade",
        },
        "storyboard_skeleton": [
            {
                "index": 0,
                "role": "hook",
                "label": "Opening Hook",
                "start_s": 0.0,
                "duration_s": 3.0,
                "target_shots": 1,
                "motion": "zoom_in",
                "overlay_types": [],
                "audio_cues": [],
            }
        ],
        "field_citations": [],
        "unmeasured_defaults": ["voice"],
        "saved_template_id": None,
        "preview_url": f"/v1/templates/from-url/{STYLE_ID}/preview.png",
        "sample_video_url": f"/v1/templates/from-url/{STYLE_ID}/sample.mp4",
    }


def _mock_client(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    transport = httpx.MockTransport(handler)
    client = Client(
        ClientConfig("http://testserver", "vs_test_key"),
        http=httpx.Client(base_url="http://testserver", transport=transport),
    )
    monkeypatch.setattr(cli, "_client", lambda: client)


def test_templates_bare_command_still_lists_templates(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    _mock_client(
        monkeypatch,
        lambda req: (
            httpx.Response(200, json=[{"id": "bold", "name": "Bold", "description": "Default"}])
            if req.url.path == "/v1/templates"
            else httpx.Response(404)
        ),
    )
    rc = cli.main(["templates", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out[0]["id"] == "bold"


def test_templates_from_url_create_wait_and_subcommands(
    monkeypatch: pytest.MonkeyPatch, capsys, tmp_path: Path
) -> None:
    poll_calls = {"n": 0}
    seen: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        p = req.url.path
        if req.method == "POST" and p == "/v1/templates/from-url":
            return httpx.Response(202, json=_sample_style_job(status="queued"))
        if req.method == "GET" and p == "/v1/templates/from-url":
            return httpx.Response(200, json=[_sample_style_job()])
        if req.method == "GET" and p == f"/v1/templates/from-url/{STYLE_ID}":
            poll_calls["n"] += 1
            st = "running" if poll_calls["n"] == 1 else "succeeded"
            return httpx.Response(200, json=_sample_style_job(status=st))
        if req.method == "GET" and p == f"/v1/templates/from-url/{STYLE_ID}/events":
            return httpx.Response(
                200,
                json={
                    "id": STYLE_ID,
                    "status": "succeeded",
                    "events": [{"seq": 1, "stage": "fetch", "status": "succeeded", "progress": 0.25, "detail": "ok"}],
                },
            )
        if req.method == "GET" and p == f"/v1/templates/from-url/{STYLE_ID}/report":
            return httpx.Response(
                200,
                json={
                    "id": STYLE_ID,
                    "completeness": "full",
                    "report_markdown": "# Style Report: Punchy Explainer\n",
                    "field_citations": [],
                },
            )
        if req.method == "PATCH" and p == f"/v1/templates/from-url/{STYLE_ID}":
            body = json.loads(req.content)
            row = _sample_style_job()
            row["template_draft"]["name"] = body.get("name", row["template_draft"]["name"])
            return httpx.Response(200, json=row)
        if req.method == "POST" and p == f"/v1/templates/from-url/{STYLE_ID}/save":
            return httpx.Response(
                201, json={"style_job_id": STYLE_ID, "saved_template_id": "my-look", "template": {"id": "my-look"}}
            )
        if req.method == "POST" and p == f"/v1/templates/from-url/{STYLE_ID}/rerun":
            return httpx.Response(202, json=_sample_style_job(status="succeeded"))
        if req.method == "GET" and p == f"/v1/templates/from-url/{STYLE_ID}/preview.png":
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nfake", headers={"content-type": "image/png"})
        if req.method == "GET" and p == f"/v1/templates/from-url/{STYLE_ID}/sample.mp4":
            return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42", headers={"content-type": "video/mp4"})
        if req.method == "DELETE" and p == f"/v1/templates/from-url/{STYLE_ID}":
            return httpx.Response(200, json=_sample_style_job())
        return httpx.Response(404, json={"detail": "not found"})

    _mock_client(monkeypatch, handler)

    # 1. create with --wait --json
    assert (
        cli.main(
            [
                "templates",
                "from-url",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "--name",
                "Punchy Explainer",
                "--wait",
                "--json",
            ]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)
    assert created["id"] == STYLE_ID and created["status"] == "succeeded"

    # 2. list
    assert cli.main(["templates", "from-url-list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == STYLE_ID

    # 3. status & --events
    assert cli.main(["templates", "from-url-status", STYLE_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"
    assert cli.main(["templates", "from-url-status", STYLE_ID, "--events", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["events"][0]["stage"] == "fetch"

    # 4. report
    assert cli.main(["templates", "from-url-report", STYLE_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["completeness"] == "full"

    # 5. edit
    assert (
        cli.main(["templates", "from-url-edit", STYLE_ID, "--name", "Edited Name", "--text-color", "#00FFAA", "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["template_draft"]["name"] == "Edited Name"

    # 6. save
    assert cli.main(["templates", "from-url-save", STYLE_ID, "--id", "my-look", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["saved_template_id"] == "my-look"

    # 7. rerun
    assert cli.main(["templates", "from-url-rerun", STYLE_ID, "--from-stage", "synthesize", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == STYLE_ID

    # 8. preview PNG & sample MP4
    out_png = tmp_path / "preview.png"
    assert cli.main(["templates", "from-url-preview", STYLE_ID, "--out", str(out_png), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["kind"] == "preview_png"
    assert out_png.read_bytes().startswith(b"\x89PNG")

    out_mp4 = tmp_path / "sample.mp4"
    assert cli.main(["templates", "from-url-preview", STYLE_ID, "--sample", "--out", str(out_mp4), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["kind"] == "sample_mp4"
    assert out_mp4.is_file()

    # 9. delete (--yes never prompts)
    assert cli.main(["templates", "from-url-delete", STYLE_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == STYLE_ID


def test_templates_from_url_returns_nonzero_on_http_error(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    _mock_client(
        monkeypatch,
        lambda req: httpx.Response(404, json={"detail": "style-from-url job not found"}),
    )
    rc = cli.main(["templates", "from-url-status", STYLE_ID, "--json"])
    assert rc != 0
