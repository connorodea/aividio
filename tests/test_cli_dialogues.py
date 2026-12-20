"""CLI tests for `video-studio dialogues` (VS-10-011): mocked HTTP, --json stdout purity, --yes, error exit codes."""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest

from video_studio import cli
from video_studio.client import Client

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

SAMPLE_DIALOGUE = {
    "id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
    "mode": "news",
    "topic": "Solid-state battery progress",
    "title": "Solid-state battery progress — News Briefing",
    "speakers": [
        {
            "id": "anchor",
            "name": "Maya",
            "voice": "en-us+f3",
            "speed": 1.0,
            "role": "anchor",
            "accent_color": "#38BDF8",
        },
        {
            "id": "analyst",
            "name": "Liam",
            "voice": "en-gb+m3",
            "speed": 1.0,
            "role": "analyst",
            "accent_color": "#F59E0B",
        },
    ],
    "turns": [
        {
            "speaker": "anchor",
            "text": "Battery labs hit 500 Wh/kg.",
            "visual_note": "lab",
            "pause_ms": 0,
            "source_ids": ["S1"],
        },
        {
            "speaker": "analyst",
            "text": "Grid costs fell 28 percent.",
            "visual_note": "grid",
            "pause_ms": 0,
            "source_ids": ["S2"],
        },
    ],
    "sources": [
        {
            "id": "S1",
            "title": "Solid-State 500 Wh/kg",
            "url": "https://news.example.com/articles/solid-state-500",
            "publisher": "Global Science Wire",
            "published_at": "2026-11-10",
            "summary": "Confirmed milestone.",
            "retrieved_at": None,
            "sha256": "a" * 64,
        }
    ],
    "description": (
        "Solid-state battery progress\n\nSources:\n"
        "- [1] Global Science Wire (2026-11-10): Solid-State 500 Wh/kg"
        " — https://news.example.com/articles/solid-state-500\n"
    ),
    "provider": "news_briefing",
    "job_id": None,
    "created_at": "2026-11-11T00:00:00Z",
    "updated_at": "2026-11-11T00:00:00Z",
}

SAMPLE_VOICES = {
    "tts_provider": "espeak",
    "default_dialogue_speakers": SAMPLE_DIALOGUE["speakers"],
    "default_news_speakers": SAMPLE_DIALOGUE["speakers"],
    "voices": [
        {
            "id": "en-us+f3",
            "name": "US Female (Host)",
            "language": "en-us",
            "language_name": "American English",
            "gender": "female",
        },
        {
            "id": "en-gb+m3",
            "name": "UK Male (Guest)",
            "language": "en-gb",
            "language_name": "British English",
            "gender": "male",
        },
    ],
    "consent_required_prefixes": ["voicebox:"],
}

SAMPLE_JOB = {
    "id": "11111111-1111-4111-8111-111111111111",
    "topic": SAMPLE_DIALOGUE["title"],
    "template": "bold",
    "status": "succeeded",
    "stage": None,
    "progress": 1.0,
    "detail": "done",
    "attempts": 1,
    "error": None,
    "result": {"dialogue": {"mode": "news", "sources": 1}},
    "created_at": "2026-11-11T00:00:00Z",
    "started_at": "2026-11-11T00:00:01Z",
    "finished_at": "2026-11-11T00:00:05Z",
}


def _assert_single_json(stdout: str):
    assert not ANSI_RE.search(stdout), f"ANSI leak: {stdout!r}"
    text = stdout.strip()
    assert text
    doc, end = json.JSONDecoder().raw_decode(text)
    assert not text[end:].strip(), f"trailing stdout: {text[end:]!r}"
    return doc


@pytest.fixture
def mock_http(monkeypatch):
    recorded: list[tuple[str, str, dict | None]] = []

    def install(handler):
        real_init = Client.__init__
        transport = httpx.MockTransport(handler)

        def patched_init(self, cfg, http=None, **kwargs):
            if http is None:
                http = httpx.Client(
                    base_url=cfg.url,
                    headers={"Authorization": f"Bearer {cfg.api_key}"},
                    transport=transport,
                )
            real_init(self, cfg, http=http, **kwargs)

        monkeypatch.setattr(Client, "__init__", patched_init)
        monkeypatch.setenv("VS_API_URL", "https://api.example.test")
        monkeypatch.setenv("VS_API_KEY", "vs_test_key")
        monkeypatch.setenv("NO_COLOR", "1")
        return recorded

    return install


def _default_handler(recorded: list):
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        recorded.append((req.method, req.url.path, body))
        p = req.url.path
        if p == "/v1/dialogues/voices":
            return httpx.Response(200, json=SAMPLE_VOICES)
        if p == "/v1/dialogues":
            if req.method == "POST":
                return httpx.Response(201, json=SAMPLE_DIALOGUE)
            return httpx.Response(200, json=[SAMPLE_DIALOGUE])
        if p == f"/v1/dialogues/{SAMPLE_DIALOGUE['id']}":
            if req.method == "DELETE":
                return httpx.Response(204)
            return httpx.Response(200, json=SAMPLE_DIALOGUE)
        if p == f"/v1/dialogues/{SAMPLE_DIALOGUE['id']}/render":
            return httpx.Response(202, json=SAMPLE_JOB)
        if p == f"/v1/jobs/{SAMPLE_JOB['id']}":
            return httpx.Response(200, json=SAMPLE_JOB)
        return httpx.Response(404, json={"detail": "not found"})

    return handler


def test_dialogues_voices_json_and_human(mock_http, capsys):
    rec = []
    mock_http(_default_handler(rec))

    assert cli.main(["dialogues", "voices", "--json"]) == 0
    doc = _assert_single_json(capsys.readouterr().out)
    assert doc["tts_provider"] == "espeak"
    assert len(doc["voices"]) == 2

    assert cli.main(["dialogues", "voices"]) == 0
    out = capsys.readouterr().out
    assert "en-us+f3" in out


def test_dialogues_create_with_files_and_feeds(mock_http, tmp_path: Path, capsys):
    rec = []
    mock_http(_default_handler(rec))

    sources_file = tmp_path / "sources.json"
    sources_file.write_text(json.dumps(SAMPLE_DIALOGUE["sources"]), encoding="utf-8")
    speakers_file = tmp_path / "speakers.json"
    speakers_file.write_text(json.dumps(SAMPLE_DIALOGUE["speakers"]), encoding="utf-8")

    rc = cli.main(
        [
            "dialogues",
            "create",
            "Solid-state battery progress",
            "--mode",
            "news",
            "--speakers-file",
            str(speakers_file),
            "--sources-file",
            str(sources_file),
            "--feed-url",
            "https://news.example.com/rss.xml",
            "--json",
        ]
    )
    assert rc == 0
    doc = _assert_single_json(capsys.readouterr().out)
    assert doc["id"] == SAMPLE_DIALOGUE["id"]
    method, path, payload = rec[-1]
    assert (method, path) == ("POST", "/v1/dialogues")
    assert payload["mode"] == "news"
    assert payload["feed_urls"] == ["https://news.example.com/rss.xml"]
    assert len(payload["speakers"]) == 2
    assert len(payload["sources"]) == 1


def test_dialogues_list_show_edit_delete_render(mock_http, tmp_path: Path, capsys):
    rec = []
    mock_http(_default_handler(rec))

    # list
    assert cli.main(["dialogues", "list", "--mode", "news", "--limit", "10", "--json"]) == 0
    rows = _assert_single_json(capsys.readouterr().out)
    assert len(rows) == 1

    # show
    assert cli.main(["dialogues", "show", SAMPLE_DIALOGUE["id"], "--json"]) == 0
    shown = _assert_single_json(capsys.readouterr().out)
    assert "Sources:" in shown["description"]

    # edit
    markup_file = tmp_path / "script.txt"
    markup_file.write_text("Maya: Updated headline.\nLiam: Updated analysis.\n", encoding="utf-8")
    assert (
        cli.main(
            [
                "dialogues",
                "edit",
                SAMPLE_DIALOGUE["id"],
                "--title",
                "Updated Title",
                "--markup-file",
                str(markup_file),
                "--json",
            ]
        )
        == 0
    )
    _assert_single_json(capsys.readouterr().out)
    assert rec[-1][0] == "PATCH"
    assert rec[-1][2]["title"] == "Updated Title"
    assert "Updated headline" in rec[-1][2]["markup"]

    # render (--no-wait)
    assert (
        cli.main(
            [
                "dialogues",
                "render",
                SAMPLE_DIALOGUE["id"],
                "--template",
                "bold",
                "--no-speaker-labels",
                "--no-wait",
                "--json",
            ]
        )
        == 0
    )
    job_doc = _assert_single_json(capsys.readouterr().out)
    assert job_doc["id"] == SAMPLE_JOB["id"]
    assert rec[-1][2]["show_speaker_labels"] is False

    # delete with --yes (never prompts)
    assert cli.main(["dialogues", "delete", SAMPLE_DIALOGUE["id"], "--yes", "--json"]) == 0
    deleted = _assert_single_json(capsys.readouterr().out)
    assert deleted == {"id": SAMPLE_DIALOGUE["id"], "deleted": True}


def test_dialogues_errors_return_nonzero_and_json_envelope(mock_http, capsys):
    def err_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={
                "detail": "dialogue script not found",
                "error": {
                    "code": "not_found",
                    "message": "dialogue script not found",
                    "status": 404,
                    "retryable": False,
                    "request_id": "req-12345678",
                },
            },
        )

    mock_http(err_handler)
    rc = cli.main(["dialogues", "show", "00000000-0000-4000-8000-000000000000", "--json"])
    assert rc != 0
    captured = capsys.readouterr()
    assert captured.out.strip() == ""
    err_lines = [line for line in captured.err.splitlines() if line.strip()]
    err_doc = json.loads(err_lines[-1])
    assert err_doc["error"]["status"] == 404

    # edit with no flags returns non-zero without hitting network
    rc2 = cli.main(["dialogues", "edit", SAMPLE_DIALOGUE["id"], "--json"])
    assert rc2 != 0


def test_dialogues_whop_style_help(capsys, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["dialogues", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "video-studio dialogues —" in out
    assert "Commands:" in out
    for subcmd in ("create", "delete", "edit", "list", "render", "show", "voices"):
        assert f"  {subcmd}" in out
