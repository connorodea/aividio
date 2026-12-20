"""CLI tests for `video-studio magic-clips create | list | show` (HTTP mocked)."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest

from video_studio import cli
from video_studio.client import Client, ClientConfig

UPLOAD_ID = str(uuid.uuid4())
BATCH_ID = str(uuid.uuid4())
JOB_1 = str(uuid.uuid4())
JOB_2 = str(uuid.uuid4())

CLIP_TOP = {
    "job_id": JOB_1,
    "batch_id": BATCH_ID,
    "upload_id": UPLOAD_ID,
    "clip_index": 1,
    "status": "queued",
    "progress": 0.0,
    "stage": None,
    "error": None,
    "start_ms": 0,
    "end_ms": 21000,
    "duration_ms": 21000,
    "render_seconds": 21,
    "score": 12.55,
    "reasons": ["hook:question", "completeness:sentence-final"],
    "title": "Why do 90% of creators fail?",
    "virality": {
        "total": 93,
        "shareability": 88,
        "hook_strength": 98,
        "story_quality": 92,
        "emotional_impact": 85,
    },
    "hook_preview": "Why do 90% of creators fail?",
    "transcript_text": "Why do 90% of creators fail?",
    "caption_style": "pop",
    "created_at": "2026-12-13T00:00:00Z",
    "finished_at": None,
    "result": None,
}

CLIP_SECOND = {
    **CLIP_TOP,
    "job_id": JOB_2,
    "clip_index": 2,
    "start_ms": 52000,
    "end_ms": 72000,
    "duration_ms": 20000,
    "render_seconds": 20,
    "score": 7.25,
    "reasons": ["hook:word(how)", "completeness:sentence-final"],
    "title": "How to fix thumbnails in 3 minutes",
    "virality": {
        "total": 72,
        "shareability": 70,
        "hook_strength": 75,
        "story_quality": 74,
        "emotional_impact": 65,
    },
}

BATCH_RESP = {
    "batch_id": BATCH_ID,
    "upload_id": UPLOAD_ID,
    "name": "Keynote Shorts",
    "source_duration_ms": 75000,
    "planned_render_seconds": 41,
    "clip_count": 2,
    "counts": {"queued": 2, "running": 0, "succeeded": 0, "failed": 0, "cancelled": 0},
    "progress": 0.0,
    "created_at": "2026-12-13T00:00:00Z",
    "clips": [CLIP_TOP, CLIP_SECOND],
}


def _mock_client(monkeypatch, handler):
    calls: list[tuple[str, str, dict | None, dict]] = []

    def _wrapped(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        calls.append((request.method, request.url.path, body, dict(request.url.params)))
        return handler(request)

    http = httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(_wrapped))
    client = Client(ClientConfig("http://api.test", "vs_test"), http=http)
    monkeypatch.setattr(cli, "_client", lambda: client)
    return calls


def test_magic_clips_create_json_and_table(monkeypatch, tmp_path, capsys):
    calls = _mock_client(monkeypatch, lambda _req: httpx.Response(202, json=BATCH_RESP))
    srt = tmp_path / "talk.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:21,000\nWhy do 90% of creators fail?\n", encoding="utf-8")

    rc = cli.main(
        [
            "magic-clips",
            "create",
            UPLOAD_ID,
            "--count",
            "2",
            "--min",
            "15",
            "--max",
            "25",
            "--srt-file",
            str(srt),
            "--caption-style",
            "pop",
            "--language",
            "en",
            "--name",
            "Keynote Shorts",
            "--yes",
            "--json",
        ]
    )
    assert rc == 0
    out = capsys.readouterr()
    data = json.loads(out.out)
    assert data["batch_id"] == BATCH_ID
    assert len(data["clips"]) == 2
    assert calls[-1][0] == "POST"
    assert calls[-1][1] == "/v1/clips"
    assert calls[-1][2]["upload_id"] == UPLOAD_ID
    assert calls[-1][2]["caption_style"] == "pop"
    assert calls[-1][2]["name"] == "Keynote Shorts"

    # Table mode prints human summary + score-sorted clips
    rc_tbl = cli.main(["magic-clips", "create", UPLOAD_ID, "--srt", "1\n00:00:00,000 --> 00:00:21,000\nHi\n"])
    assert rc_tbl == 0
    tbl_out = capsys.readouterr().out
    assert BATCH_ID in tbl_out
    assert "41s billed" in tbl_out


def test_magic_clips_create_segments_file_and_jsonl(monkeypatch, tmp_path, capsys):
    calls = _mock_client(monkeypatch, lambda _req: httpx.Response(202, json=BATCH_RESP))
    seg_file = tmp_path / "segs.json"
    seg_file.write_text(json.dumps([{"start_ms": 0, "end_ms": 21000, "text": "Why do 90% fail?"}]), encoding="utf-8")

    rc = cli.main(["magic-clips", "create", UPLOAD_ID, "--segments-file", str(seg_file), "--format", "jsonl"])
    assert rc == 0
    lines = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert len(lines) == 2
    assert lines[0]["job_id"] == JOB_1
    assert calls[-1][2]["segments"][0]["text"] == "Why do 90% fail?"


def test_magic_clips_create_rejects_conflicting_transcript_flags(monkeypatch, capsys):
    _mock_client(monkeypatch, lambda _req: httpx.Response(202, json=BATCH_RESP))
    rc = cli.main(
        [
            "magic-clips",
            "create",
            UPLOAD_ID,
            "--srt",
            "1\n00:00:00,000 --> 00:00:20,000\nHi\n",
            "--segments-file",
            '[{"start_ms":0,"end_ms":20000,"text":"Hi"}]',
            "--json",
        ]
    )
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    err = json.loads([ln for ln in captured.err.splitlines() if ln.strip()][-1])
    assert err["exitCode"] == 2


def test_magic_clips_list_and_show(monkeypatch, capsys):
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/clips":
            return httpx.Response(200, json={"clips": [CLIP_TOP, CLIP_SECOND], "total": 2})
        if request.url.path == f"/v1/clips/{BATCH_ID}":
            return httpx.Response(200, json=BATCH_RESP)
        return httpx.Response(404, json={"detail": "clip batch not found"})

    calls = _mock_client(monkeypatch, _handler)

    rc = cli.main(["magic-clips", "list", "--upload-id", UPLOAD_ID, "--limit", "10", "--json"])
    assert rc == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["total"] == 2
    assert listed["clips"][0]["score"] > listed["clips"][1]["score"]
    assert calls[-1][0] == "GET" and calls[-1][1] == "/v1/clips"
    assert calls[-1][3] == {"limit": "10", "upload_id": UPLOAD_ID}

    rc_show = cli.main(["magic-clips", "show", BATCH_ID, "--json"])
    assert rc_show == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["batch_id"] == BATCH_ID
    assert calls[-1][1] == f"/v1/clips/{BATCH_ID}"


def test_magic_clips_errors_return_semantic_exit_codes(monkeypatch, capsys):
    # 429 quota exceeded -> exit 6
    _mock_client(
        monkeypatch,
        lambda _req: httpx.Response(
            429,
            json={"detail": "source video length (3600s) exceeds the free plan's 900s Magic Clips limit"},
            headers={"Retry-After": "30"},
        ),
    )
    rc_429 = cli.main(["magic-clips", "create", UPLOAD_ID, "--json"])
    assert rc_429 == 6
    cap = capsys.readouterr()
    assert cap.out == ""
    err_doc = json.loads([ln for ln in cap.err.splitlines() if ln.strip()][-1])
    assert err_doc["status"] == 429

    # 404 cross-tenant / missing -> exit 4
    _mock_client(monkeypatch, lambda _req: httpx.Response(404, json={"detail": "clip batch not found"}))
    rc_404 = cli.main(["magic-clips", "show", BATCH_ID, "--json"])
    assert rc_404 == 4
    cap404 = capsys.readouterr()
    assert cap404.out == ""
    assert json.loads([ln for ln in cap404.err.splitlines() if ln.strip()][-1])["status"] == 404


def test_magic_clips_whop_style_help(capsys, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["magic-clips", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "video-studio magic-clips" in out
    assert "create" in out and "list" in out and "show" in out
    assert "Global Options:" in out
