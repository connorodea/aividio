"""Tests for `video-studio transcript-cuts fillers | show | preview | apply` over mocked HTTP."""

from __future__ import annotations

import json

import httpx
import pytest
from rich.console import Console

from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig

JOB_ID = "11111111-2222-4333-8444-555555555555"
CHILD_ID = "66666666-7777-4888-8999-000000000000"

FILLERS_PAYLOAD = {
    "languages": ["en", "es"],
    "fillers": {
        "en": {"words": ["uh", "um"], "phrases": ["you know"]},
        "es": {"words": ["este"], "phrases": ["o sea"]},
    },
}

TRANSCRIPT_PAYLOAD = {
    "job_id": JOB_ID,
    "source_job_id": None,
    "source_upload_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
    "language": "en",
    "before_duration_ms": 6000,
    "after_duration_ms": 4000,
    "removed_duration_ms": 2000,
    "fps": 30,
    "speakers": 1,
    "words": [
        {
            "index": 0,
            "text": "welcome",
            "start_ms": 150,
            "end_ms": 650,
            "kept": True,
            "removed_reason": None,
            "speaker": 0,
        },
        {
            "index": 1,
            "text": "um",
            "start_ms": 700,
            "end_ms": 950,
            "kept": False,
            "removed_reason": "filler",
            "speaker": 0,
        },
    ],
    "output_words": [{"text": "welcome", "start_ms": 150, "end_ms": 650, "speaker": 0}],
    "turns": [],
    "cut_list": {"segments": [], "removals": [{"start_ms": 700, "end_ms": 950, "reason": "filler"}]},
    "captions": [],
}

PREVIEW_PAYLOAD = {
    "job_id": JOB_ID,
    "language": "es",
    "fps": 30,
    "before_duration_ms": 6000,
    "after_duration_ms": 4000,
    "removed_duration_ms": 2000,
    "max_boundary_drift_ms": 0.0,
    "cut_list": {
        "source_duration_ms": 6000,
        "duration_ms": 4000,
        "removed_ms": 2000,
        "segments": [{"src_start_ms": 0, "src_end_ms": 2000, "out_start_ms": 0}],
        "removals": [{"start_ms": 2000, "end_ms": 4000, "reason": "deleted_words"}],
    },
    "kept_words": [{"text": "welcome", "start_ms": 150, "end_ms": 650}],
    "captions": [],
}

CHILD_JOB = {
    "id": CHILD_ID,
    "topic": "talk.mp4",
    "template": "pop",
    "kind": "transcript_cut",
    "source_job_id": JOB_ID,
    "status": "queued",
}


def _install_http_client(monkeypatch, handler):
    requests: list[tuple[str, str, bytes]] = []

    def _dispatch(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, str(request.url), request.content))
        return handler(request)

    http = httpx.Client(
        base_url="http://testserver",
        headers={"Authorization": "Bearer vs_test"},
        transport=httpx.MockTransport(_dispatch),
    )
    client = Client(ClientConfig("http://testserver", "vs_test"), http=http)
    console = Console(width=120, color_system=None, force_terminal=False)
    monkeypatch.setattr(cli, "_client", lambda: client)
    monkeypatch.setattr(cli, "_console", lambda: console)
    return requests


def test_transcript_cuts_fillers_human_json_and_error(monkeypatch, capsys) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v1/transcript-cuts/fillers"
        if request.url.params.get("language") == "zz":
            return httpx.Response(404, json={"detail": "unsupported filler language"})
        return httpx.Response(200, json=FILLERS_PAYLOAD)

    reqs = _install_http_client(monkeypatch, handler)

    assert cli.main(["transcript-cuts", "fillers"]) == 0
    out = capsys.readouterr().out
    assert "Configurable Filler Lexicons" in out
    assert "o sea" in out

    assert cli.main(["transcript-cuts", "fillers", "--language", "es", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == FILLERS_PAYLOAD
    assert len(captured.out.strip().splitlines()) == 1
    assert "language=es" in reqs[-1][1]

    assert cli.main(["transcript-cuts", "fillers", "--language", "zz", "--json"]) == cli_output.EXIT_NOT_FOUND
    err = capsys.readouterr()
    assert err.out == ""
    assert "404" in err.err


def test_transcript_cuts_show_human_json_and_404(monkeypatch, capsys) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path == f"/v1/jobs/{JOB_ID}/transcript":
            return httpx.Response(200, json=TRANSCRIPT_PAYLOAD)
        return httpx.Response(404, json={"detail": "job not found"})

    _install_http_client(monkeypatch, handler)

    assert cli.main(["transcript-cuts", "show", JOB_ID]) == 0
    out = capsys.readouterr().out
    assert "Transcript Words" in out
    assert "welcome" in out
    assert "cut (filler)" in out

    assert cli.main(["transcript-cuts", "show", JOB_ID, "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == TRANSCRIPT_PAYLOAD

    assert cli.main(["transcript-cuts", "show", CHILD_ID, "--json"]) == cli_output.EXIT_NOT_FOUND
    err = capsys.readouterr()
    assert err.out == ""
    assert "404" in err.err


def test_transcript_cuts_preview_parses_ranges_and_flags(monkeypatch, capsys) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/v1/jobs/{JOB_ID}/transcript/cuts/preview"
        body = json.loads(request.content.decode("utf-8"))
        assert body["deleted_word_indices"] == [3, 4, 5, 6]
        assert body["deleted_time_ranges_ms"] == [[2000, 4000]]
        assert body["remove_fillers"] is True
        assert body["filler_language"] == "es"
        assert body["filler_words"] == ["básicamente"]
        assert body["replace_default_fillers"] is True
        assert body["remove_retakes"] is True
        assert body["remove_silences"] is True
        assert body["min_silence_ms"] == 500
        assert body["keep_pad_ms"] == 60
        assert body["fps"] == 30
        return httpx.Response(200, json=PREVIEW_PAYLOAD)

    _install_http_client(monkeypatch, handler)

    rc = cli.main(
        [
            "transcript-cuts",
            "preview",
            JOB_ID,
            "--delete-words",
            "3,4-6",
            "--delete-range",
            "2000:4000",
            "--filler-language",
            "es",
            "--filler-word",
            "básicamente",
            "--replace-default-fillers",
            "--remove-retakes",
            "--remove-silences",
            "--min-silence-ms",
            "500",
            "--keep-pad-ms",
            "60",
            "--fps",
            "30",
            "--json",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == PREVIEW_PAYLOAD

    # Missing any cut option -> usage exit code 2 without hitting HTTP
    assert cli.main(["transcript-cuts", "preview", JOB_ID, "--json"]) == cli_output.EXIT_USAGE
    err = capsys.readouterr()
    assert err.out == ""
    assert "specify at least one cut option" in err.err


def test_transcript_cuts_apply_wait_and_error(monkeypatch, capsys) -> None:
    calls = {"poll": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == f"/v1/jobs/{JOB_ID}/transcript/cuts":
            body = json.loads(request.content.decode("utf-8"))
            assert body["deleted_word_indices"] == [4, 5, 6]
            assert body["burn_captions"] is False
            assert body["style"] == "pop"
            return httpx.Response(202, json=CHILD_JOB)
        if request.method == "GET" and request.url.path == f"/v1/jobs/{CHILD_ID}":
            calls["poll"] += 1
            return httpx.Response(200, json={**CHILD_JOB, "status": "succeeded"})
        return httpx.Response(422, json={"detail": "bad request"})

    _install_http_client(monkeypatch, handler)

    assert (
        cli.main(
            [
                "transcript-cuts",
                "apply",
                JOB_ID,
                "--delete-words",
                "4,5,6",
                "--no-captions",
                "--style",
                "pop",
                "--wait",
                "--yes",
                "--json",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["id"] == CHILD_ID
    assert data["status"] == "succeeded"
    assert calls["poll"] == 1


def test_transcript_cuts_whop_help(monkeypatch, capsys) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["transcript-cuts", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "video-studio transcript-cuts" in out
    assert "fillers" in out and "show" in out and "preview" in out and "apply" in out
