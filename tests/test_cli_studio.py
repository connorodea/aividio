"""Tests for `video-studio studio` (src/video_studio/cli_studio.py).

Every command is exercised through `cli.main()` against a real `Client` backed by `httpx.MockTransport`, verifying
HTTP method, path, query parameters, JSON/multipart body, headers, `--json` machine output, non-TTY safety, and
non-zero error exit codes across all 34 routes in studio_api.py and studio_workflow_api.py.
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from video_studio import cli
from video_studio.client import Client, ClientConfig

PID = "11111111-1111-4111-8111-111111111111"
PID2 = "22222222-2222-4222-8222-222222222222"
UID = "33333333-3333-4333-8333-333333333333"
JID = "44444444-4444-4444-8444-444444444444"
FID = "55555555-5555-4555-8555-555555555555"
CID = "66666666-6666-4666-8666-666666666666"
AID = "77777777-7777-4777-8777-777777777777"
WID = "88888888-8888-4888-8888-888888888888"
REV_HASH = "a" * 64
SHA_HASH = "b" * 64

PROJECT = {
    "id": PID,
    "name": "Interview",
    "folder": "/calls",
    "kind": "media",
    "status": "ready",
    "duration_ms": 60_000,
    "edited_duration_ms": 52_000,
    "words": 120,
    "active_edits": 1,
    "upload_id": UID,
    "source_job_id": None,
    "tts_voice": None,
    "created_at": "2026-12-01T10:00:00Z",
    "updated_at": "2026-12-01T10:05:00Z",
}

EDIT_OUT = {
    "id": "99999999-9999-4999-8999-999999999999",
    "seq": 1,
    "label": "tighten",
    "actor": "api",
    "ops": [{"op": "delete_words", "from_word": 0, "to_word": 3}],
    "diff": {"duration_ms_before": 60_000, "duration_ms_after": 52_000, "changed_ms": -8_000},
    "undone": False,
    "created_at": "2026-12-01T10:02:00Z",
}

EDIT_APPLIED = {"edit": EDIT_OUT, "project": PROJECT}

WORKFLOW = {
    "id": WID,
    "project_id": PID,
    "brief": "Tight 60-second explainer with pop captions.",
    "revision": 2,
    "stages": [
        {"stage": "cut", "state": "complete", "record": {"sha256": SHA_HASH}, "previews": []},
        {"stage": "beat_plan", "state": "complete", "record": {"sha256": SHA_HASH}, "previews": []},
        {
            "stage": "look",
            "state": "needs_review",
            "record": {"sha256": SHA_HASH},
            "previews": [{"name": "title", "time_ms": 1000, "sha256": REV_HASH}],
        },
        {"stage": "motion", "state": "blocked", "record": None, "previews": []},
        {"stage": "media_sound", "state": "blocked", "record": None, "previews": []},
        {"stage": "qa", "state": "blocked", "record": None, "previews": []},
    ],
    "next_action": "review_look",
    "publication_authorized": False,
}


def _job(job_id: str = JID, status: str = "queued", kind: str = "studio_render", **extra) -> dict:
    return {
        "id": job_id,
        "topic": "Interview",
        "kind": kind,
        "template": "bold",
        "status": status,
        "stage": None,
        "progress": 1.0 if status == "succeeded" else 0.0,
        "detail": None,
        "error": None,
        "created_at": "2026-12-01T10:00:00Z",
        "result": {"project_id": PID, "file": "output.mp4"} if status == "succeeded" else None,
        **extra,
    }


class RecordedHTTP:
    """Install a real Client wired to httpx.MockTransport and record every request."""

    def __init__(self, handler):
        self.requests: list[httpx.Request] = []
        self._handler = handler
        self.http = httpx.Client(
            base_url="http://api.test",
            headers={"Authorization": "Bearer vs_test"},
            transport=httpx.MockTransport(self._dispatch),
        )
        self.client = Client(ClientConfig("http://api.test", "vs_test"), http=self.http)

    def _dispatch(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)


@pytest.fixture
def studio_env(monkeypatch):
    con = Console(width=400, color_system=None, force_terminal=False, record=True)
    monkeypatch.setattr(cli, "_console", lambda: con)

    def _install(handler):
        rec = RecordedHTTP(handler)
        monkeypatch.setattr(cli, "_client", lambda: rec.client)
        return rec, con

    return _install


def _json_stdout(capsys) -> object:
    captured = capsys.readouterr()
    assert captured.out.strip(), f"expected JSON on stdout, stderr was: {captured.err}"
    return json.loads(captured.out)


# ---------- projects & folders ----------


def test_projects_list_and_json(studio_env, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "GET"
        assert req.url.path == "/v1/studio/projects"
        assert req.url.params["folder"] == "/calls"
        assert req.url.params["recursive"] == "true"
        assert req.url.params["q"] == "honey"
        assert req.url.params["limit"] == "10"
        assert req.url.params["before"] == "2026-12-02T00:00:00Z"
        return httpx.Response(200, json=[PROJECT])

    rec, con = studio_env(handler)
    rc = cli.main(
        [
            "studio",
            "projects",
            "list",
            "--folder",
            "/calls",
            "--recursive",
            "--query",
            "honey",
            "--limit",
            "10",
            "--before",
            "2026-12-02T00:00:00Z",
            "--json",
        ]
    )
    assert rc == 0
    assert _json_stdout(capsys) == [PROJECT]
    assert len(rec.requests) == 1

    # Human table mode also works
    rc2 = cli.main(
        [
            "studio",
            "projects",
            "list",
            "--folder",
            "/calls",
            "--recursive",
            "--query",
            "honey",
            "--limit",
            "10",
            "--before",
            "2026-12-02T00:00:00Z",
        ]
    )
    assert rc2 == 0
    assert "Interview" in con.export_text()


def test_studio_top_level_json_flag_applies_to_subcommands(studio_env, capsys):
    studio_env(lambda req: httpx.Response(200, json=[PROJECT]))
    assert cli.main(["studio", "--json", "projects", "list"]) == 0
    assert _json_stdout(capsys) == [PROJECT]


def test_projects_create_show_update(studio_env, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/v1/studio/projects":
            assert json.loads(req.content) == {"upload_id": UID, "name": "Demo", "folder": "/calls"}
            return httpx.Response(201, json=PROJECT)
        if req.method == "GET" and req.url.path == f"/v1/studio/projects/{PID}":
            return httpx.Response(200, json=PROJECT)
        if req.method == "PATCH" and req.url.path == f"/v1/studio/projects/{PID}":
            assert json.loads(req.content) == {"name": "Renamed", "folder": "/archive"}
            return httpx.Response(200, json={**PROJECT, "name": "Renamed", "folder": "/archive"})
        raise AssertionError(f"unexpected {req.method} {req.url}")

    studio_env(handler)
    assert (
        cli.main(["studio", "projects", "create", "--upload-id", UID, "--name", "Demo", "--folder", "/calls", "--json"])
        == 0
    )
    assert _json_stdout(capsys)["id"] == PID

    assert cli.main(["studio", "projects", "show", PID, "--json"]) == 0
    assert _json_stdout(capsys)["name"] == "Interview"

    assert cli.main(["studio", "projects", "update", PID, "--name", "Renamed", "--folder", "/archive", "--json"]) == 0
    assert _json_stdout(capsys)["name"] == "Renamed"

    # Empty update returns exit 1 without HTTP call
    assert cli.main(["studio", "projects", "update", PID]) == 1
    assert "nothing to update" in capsys.readouterr().err


def test_projects_delete_yes_and_non_tty_safety(studio_env, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("must not prompt"))
    rec, _ = studio_env(lambda req: httpx.Response(200, json=PROJECT))

    # Non-TTY without --yes refuses without prompting or calling HTTP
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert cli.main(["studio", "projects", "delete", PID]) == 1
    assert "non-interactive" in capsys.readouterr().err
    assert rec.requests == []

    # With --yes deletes cleanly without prompting
    assert cli.main(["studio", "projects", "delete", PID, "--yes", "--json"]) == 0
    assert _json_stdout(capsys)["id"] == PID
    assert len(rec.requests) == 1
    assert rec.requests[0].method == "DELETE"
    assert rec.requests[0].url.path == f"/v1/studio/projects/{PID}"


def test_projects_delete_tty_confirmation(studio_env, monkeypatch):
    rec, con = studio_env(lambda req: httpx.Response(200, json=PROJECT))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: "no")
    assert cli.main(["studio", "projects", "delete", PID]) == 1
    assert rec.requests == []

    monkeypatch.setattr("builtins.input", lambda *_: "delete")
    assert cli.main(["studio", "projects", "delete", PID]) == 0
    assert len(rec.requests) == 1
    assert "deleted" in con.export_text().lower()


def test_folders_list_and_show(studio_env, capsys):
    page = {
        "id": FID,
        "name": "calls",
        "path": "/calls",
        "folders": [],
        "projects": [{"id": PID, "name": "Interview"}],
        "next_cursor": "cur_2",
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/studio/folders":
            return httpx.Response(200, json=[{"folder": "/calls", "projects": 1}])
        if req.url.path == f"/v1/studio/project-folders/{FID}":
            assert req.url.params["cursor"] == "cur_1"
            assert req.url.params["limit"] == "25"
            return httpx.Response(200, json=page)
        raise AssertionError(req.url)

    studio_env(handler)
    assert cli.main(["studio", "folders", "list", "--json"]) == 0
    assert _json_stdout(capsys) == [{"folder": "/calls", "projects": 1}]

    assert cli.main(["studio", "folders", "show", FID, "--cursor", "cur_1", "--limit", "25", "--json"]) == 0
    assert _json_stdout(capsys)["next_cursor"] == "cur_2"


# ---------- media ----------


def test_media_add_import_list_and_source(studio_env, tmp_path, capsys):
    clip = tmp_path / "interview.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    source_obj = {"asset_id": AID, "name": "interview.mp4", "type": "video", "duration": 60.0}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/v1/studio/media":
            assert b"interview.mp4" in req.content
            return httpx.Response(201, json=PROJECT)
        if req.method == "POST" and req.url.path == "/v1/studio/media/import":
            assert req.headers.get("Idempotency-Key") == "imp-1"
            assert json.loads(req.content) == {
                "url": "https://media.example.com/interview.mp4",
                "filename": "interview.mp4",
                "name": "Remote",
                "folder": "/calls",
            }
            return httpx.Response(202, json=_job(kind="studio_import", status="queued"))
        if req.method == "GET" and req.url.path == f"/v1/jobs/{JID}":
            return httpx.Response(200, json=_job(kind="studio_import", status="succeeded"))
        if req.method == "GET" and req.url.path == "/v1/studio/projects":
            return httpx.Response(200, json=[PROJECT, {**PROJECT, "id": PID2, "kind": "animated"}])
        if req.method == "GET" and req.url.path == f"/v1/studio/projects/{PID}/sources/{AID}":
            return httpx.Response(200, json=source_obj)
        raise AssertionError(f"{req.method} {req.url}")

    studio_env(handler)
    assert cli.main(["studio", "media", "add", str(clip), "--name", "Interview", "--folder", "/calls", "--json"]) == 0
    assert _json_stdout(capsys)["id"] == PID

    # Missing file fails before HTTP
    assert cli.main(["studio", "media", "add", str(tmp_path / "missing.mp4")]) == 1
    assert "file not found" in capsys.readouterr().err

    assert (
        cli.main(
            [
                "studio",
                "media",
                "import",
                "https://media.example.com/interview.mp4",
                "--filename",
                "interview.mp4",
                "--name",
                "Remote",
                "--folder",
                "/calls",
                "--idempotency-key",
                "imp-1",
                "--wait",
                "--json",
            ]
        )
        == 0
    )
    assert _json_stdout(capsys)["status"] == "succeeded"

    assert cli.main(["studio", "media", "list", "--kind", "media", "--json"]) == 0
    listed = _json_stdout(capsys)
    assert len(listed) == 1 and listed[0]["id"] == PID

    assert cli.main(["studio", "media", "source", PID, AID, "--json"]) == 0
    assert _json_stdout(capsys) == source_obj


# ---------- transcribe & transcript ----------


def test_transcribe_and_transcript_show_export(studio_env, tmp_path, capsys):
    ref_file = tmp_path / "script.txt"
    ref_file.write_text("Hello studio world", encoding="utf-8")
    transcript_json = {"language": "en", "words": [{"i": 0, "word": "Hello", "start_ms": 0, "end_ms": 400}]}
    srt_text = "1\n00:00:00,000 --> 00:00:00,400\nHello\n"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == f"/v1/studio/projects/{PID}/transcribe":
            assert req.headers.get("Idempotency-Key") == "tr-1"
            assert json.loads(req.content) == {
                "model": "small",
                "language": "en",
                "reference_text": "Hello studio world",
            }
            return httpx.Response(202, json=_job(kind="studio_transcribe", status="queued"))
        if req.method == "GET" and req.url.path == f"/v1/studio/projects/{PID}/transcript":
            if req.url.params["format"] == "json":
                assert req.url.params["edited"] == "false"
                return httpx.Response(
                    200, text=json.dumps(transcript_json), headers={"Content-Type": "application/json"}
                )
            if req.url.params["format"] == "srt":
                assert req.url.params["edited"] == "true"
                return httpx.Response(200, text=srt_text, headers={"Content-Type": "text/plain"})
        raise AssertionError(f"{req.method} {req.url}")

    studio_env(handler)
    assert (
        cli.main(
            [
                "studio",
                "transcribe",
                PID,
                "--model",
                "small",
                "--language",
                "en",
                "--reference-file",
                str(ref_file),
                "--idempotency-key",
                "tr-1",
                "--json",
            ]
        )
        == 0
    )
    assert _json_stdout(capsys)["kind"] == "studio_transcribe"

    assert cli.main(["studio", "transcript", "show", PID, "--format", "json", "--json"]) == 0
    assert _json_stdout(capsys) == transcript_json

    out_srt = tmp_path / "out" / "captions.srt"
    assert (
        cli.main(
            ["studio", "transcript", "export", PID, "--format", "srt", "--edited", "--output", str(out_srt), "--json"]
        )
        == 0
    )
    meta = _json_stdout(capsys)
    assert meta["output"] == str(out_srt)
    assert out_srt.read_text(encoding="utf-8") == srt_text


# ---------- edits (apply, list, undo, redo) ----------


def test_edits_apply_flags_and_json_file(studio_env, tmp_path, capsys):
    seen_bodies: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "POST" and req.url.path == f"/v1/studio/projects/{PID}/edits"
        seen_bodies.append(json.loads(req.content))
        return httpx.Response(200, json=EDIT_APPLIED)

    studio_env(handler)
    rc = cli.main(
        [
            "studio",
            "edits",
            "apply",
            PID,
            "--delete-words",
            "0:3",
            "--keep-words",
            "4:20",
            "--delete-range",
            "100:500",
            "--keep-range",
            "0:50000",
            "--move-words",
            "10:12:5",
            "--remove-fillers",
            "--filler-word",
            "like",
            "--remove-silences",
            "--min-silence-ms",
            "800",
            "--keep-ms",
            "200",
            "--label",
            "full-pass",
            "--json",
        ]
    )
    assert rc == 0
    assert _json_stdout(capsys) == EDIT_APPLIED
    assert seen_bodies[0] == {
        "label": "full-pass",
        "ops": [
            {"op": "delete_words", "from_word": 0, "to_word": 3},
            {"op": "keep_words", "from_word": 4, "to_word": 20},
            {"op": "delete_range", "start_ms": 100, "end_ms": 500},
            {"op": "keep_range", "start_ms": 0, "end_ms": 50000},
            {"op": "move_words", "from_word": 10, "to_word": 12, "before_word": 5},
            {"op": "remove_fillers", "words": ["like"]},
            {"op": "remove_silences", "min_silence_ms": 800, "keep_ms": 200},
        ],
    }

    ops_file = tmp_path / "ops.json"
    ops_file.write_text(json.dumps({"label": "from-file", "ops": [{"op": "reset"}]}), encoding="utf-8")
    assert cli.main(["studio", "edits", "apply", PID, "--ops-file", str(ops_file), "--json"]) == 0
    assert _json_stdout(capsys) == EDIT_APPLIED
    assert seen_bodies[1] == {"label": "from-file", "ops": [{"op": "reset"}]}

    # No ops fails locally
    assert cli.main(["studio", "edits", "apply", PID]) == 1
    assert "no edit operations" in capsys.readouterr().err


def test_edits_list_undo_and_redo(studio_env, capsys):
    history = [
        {**EDIT_OUT, "seq": 1, "label": "first", "undone": False},
        {
            **EDIT_OUT,
            "seq": 2,
            "label": "second",
            "undone": True,
            "ops": [{"op": "delete_words", "from_word": 5, "to_word": 8}],
        },
        {**EDIT_OUT, "seq": 3, "label": "third", "undone": True, "ops": [{"op": "remove_fillers", "words": []}]},
    ]
    posted: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == f"/v1/studio/projects/{PID}/edits":
            return httpx.Response(200, json=history)
        if req.method == "POST" and req.url.path == f"/v1/studio/projects/{PID}/edits/undo":
            return httpx.Response(200, json=EDIT_APPLIED)
        if req.method == "POST" and req.url.path == f"/v1/studio/projects/{PID}/edits":
            posted.append(json.loads(req.content))
            return httpx.Response(200, json=EDIT_APPLIED)
        raise AssertionError(f"{req.method} {req.url}")

    studio_env(handler)
    assert cli.main(["studio", "edits", "list", PID, "--json"]) == 0
    assert len(_json_stdout(capsys)) == 3

    assert cli.main(["studio", "edits", "undo", PID, "--json"]) == 0
    assert _json_stdout(capsys) == EDIT_APPLIED

    # Default redo picks earliest undone edit after last active (seq 2)
    assert cli.main(["studio", "edits", "redo", PID, "--json"]) == 0
    assert _json_stdout(capsys) == EDIT_APPLIED
    assert posted[0] == {"ops": [{"op": "delete_words", "from_word": 5, "to_word": 8}], "label": "redo: second"}

    # Explicit --seq picks that undone edit
    assert cli.main(["studio", "edits", "redo", PID, "--seq", "3", "--label", "reapply-fillers", "--json"]) == 0
    assert _json_stdout(capsys) == EDIT_APPLIED
    assert posted[1] == {"ops": [{"op": "remove_fillers", "words": []}], "label": "reapply-fillers"}

    # Nothing to redo returns exit 1
    history.clear()
    assert cli.main(["studio", "edits", "redo", PID]) == 1
    assert "no undone edit" in capsys.readouterr().err


# ---------- render (start, status, --wait, download) ----------


def test_render_start_status_wait_and_download(studio_env, monkeypatch, tmp_path, capsys):
    def fake_stream(method: str, url: str, timeout: int = 120):
        class _Resp:
            is_error = False
            status_code = 200

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def iter_bytes(self):
                yield b"mp4-content" if "output.mp4" in url else b"otio-content"

        return _Resp()

    monkeypatch.setattr(httpx, "stream", fake_stream)
    polls = [_job(status="running"), _job(status="succeeded")]

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == f"/v1/studio/projects/{PID}/render":
            assert req.headers.get("Idempotency-Key") == "rnd-1"
            body = json.loads(req.content)
            assert body == {
                "aspect": "9:16",
                "normalize": False,
                "caption_style": "pop",
                "soundtrack": {"music_id": "calm_01", "cues": []},
                "broll": [{"asset_name": "ocean.mp4", "start_ms": 0, "end_ms": 2000, "layout": "full"}],
                "editing_look_sha256": SHA_HASH,
                "editing_workflow_project_id": PID2,
            }
            return httpx.Response(202, json=_job(status="queued"))
        if req.method == "GET" and req.url.path == f"/v1/jobs/{JID}":
            return httpx.Response(200, json=polls.pop(0) if len(polls) > 1 else polls[0])
        if req.method == "GET" and req.url.path == f"/v1/jobs/{JID}/files":
            return httpx.Response(
                200,
                json={
                    "files": {"output.mp4": "https://cdn.test/output.mp4", "edit.otio": "https://cdn.test/edit.otio"}
                },
            )
        raise AssertionError(f"{req.method} {req.url}")

    studio_env(handler)
    dl_dir = tmp_path / "render-out"
    rc = cli.main(
        [
            "studio",
            "render",
            "start",
            PID,
            "--aspect",
            "9:16",
            "--caption-style",
            "pop",
            "--no-normalize",
            "--soundtrack-json",
            '{"music_id":"calm_01","cues":[]}',
            "--broll-json",
            '[{"asset_name":"ocean.mp4","start_ms":0,"end_ms":2000,"layout":"full"}]',
            "--editing-look-sha256",
            SHA_HASH,
            "--editing-workflow-project-id",
            PID2,
            "--idempotency-key",
            "rnd-1",
            "--download",
            str(dl_dir),
            "--json",
        ]
    )
    assert rc == 0
    out = _json_stdout(capsys)
    assert out["status"] == "succeeded"
    assert (dl_dir / "output.mp4").read_bytes() == b"mp4-content"
    assert (dl_dir / "edit.otio").read_bytes() == b"otio-content"

    # render status
    assert cli.main(["studio", "render", "status", JID, "--json"]) == 0
    assert _json_stdout(capsys)["status"] == "succeeded"

    # render status --wait
    assert cli.main(["studio", "render", "status", JID, "--wait", "--json"]) == 0
    assert _json_stdout(capsys)["status"] == "succeeded"

    # render download single file
    single_dir = tmp_path / "single"
    assert (
        cli.main(["studio", "render", "download", JID, "--out", str(single_dir), "--file", "output.mp4", "--json"]) == 0
    )
    dl = _json_stdout(capsys)
    assert list(dl["files"].keys()) == ["output.mp4"]
    assert (single_dir / "output.mp4").read_bytes() == b"mp4-content"

    # render download unknown file fails
    assert cli.main(["studio", "render", "download", JID, "--out", str(single_dir), "--file", "nope.mp4"]) == 1
    assert "not found" in capsys.readouterr().err


def test_render_wait_failed_job_exits_1(studio_env, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(202, json=_job(status="queued"))
        return httpx.Response(200, json=_job(status="failed", error="codec failure"))

    studio_env(handler)
    assert cli.main(["studio", "render", "start", PID, "--wait", "--json"]) == 1
    assert _json_stdout(capsys)["status"] == "failed"


# ---------- clips, cleanup, revoice, timeline, instructions ----------


def test_clips_and_cleanup_commands(studio_env, capsys):
    calls: list[tuple[str, str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append((req.method, req.url.path, body))
        if req.url.path.endswith("/edits"):
            return httpx.Response(200, json=EDIT_APPLIED)
        return httpx.Response(202, json=_job(kind="studio_clips", status="queued"))

    studio_env(handler)
    assert (
        cli.main(
            [
                "studio",
                "clips",
                PID,
                "--count",
                "4",
                "--min-seconds",
                "15",
                "--max-seconds",
                "45",
                "--no-captions",
                "--json",
            ]
        )
        == 0
    )
    assert _json_stdout(capsys)["id"] == JID
    assert calls[0] == (
        "POST",
        f"/v1/studio/projects/{PID}/clips",
        {"count": 4, "min_seconds": 15, "max_seconds": 45, "caption_style": None},
    )

    assert cli.main(["studio", "cleanup", "audio", PID, "--no-denoise", "--target-lufs", "-14.0", "--json"]) == 0
    assert _json_stdout(capsys)["id"] == JID
    assert calls[1] == (
        "POST",
        f"/v1/studio/projects/{PID}/cleanup",
        {"denoise": False, "eq": True, "target_lufs": -14.0},
    )

    assert cli.main(["studio", "cleanup", "fillers", PID, "--word", "like", "--word", "basically", "--json"]) == 0
    assert _json_stdout(capsys) == EDIT_APPLIED
    assert calls[2][2] == {"ops": [{"op": "remove_fillers", "words": ["like", "basically"]}]}

    assert cli.main(["studio", "cleanup", "silence", PID, "--min-silence-ms", "600", "--keep-ms", "150", "--json"]) == 0
    assert _json_stdout(capsys) == EDIT_APPLIED
    assert calls[3][2] == {"ops": [{"op": "remove_silences", "min_silence_ms": 600, "keep_ms": 150}]}

    assert cli.main(["studio", "cleanup", "all", PID, "--word", "um", "--label", "polish", "--json"]) == 0
    assert _json_stdout(capsys) == EDIT_APPLIED
    assert calls[4][2] == {
        "label": "polish",
        "ops": [
            {"op": "remove_fillers", "words": ["um"]},
            {"op": "remove_silences", "min_silence_ms": 700, "keep_ms": 250},
        ],
    }


def test_revoice_timeline_and_instructions(studio_env, tmp_path, capsys):
    otio_doc = {"OTIO_SCHEMA": "Timeline.1", "name": "Interview"}
    instr_out = {
        "conversation_id": UID,
        "run_id": JID,
        "status": "succeeded",
        "reply": "Removed the intro.",
        "edits": [EDIT_OUT],
        "diff": EDIT_OUT["diff"],
        "jobs": [],
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == f"/v1/studio/projects/{PID}/revoice":
            assert json.loads(req.content) == {
                "from_word": 2,
                "to_word": 5,
                "text": "clearer phrase",
                "voice": "af_bella",
                "speed": 1.05,
            }
            return httpx.Response(202, json=_job(kind="studio_revoice"))
        if req.method == "GET" and req.url.path == f"/v1/studio/projects/{PID}/timeline":
            fmt = req.url.params["format"]
            if fmt == "otio":
                return httpx.Response(200, text=json.dumps(otio_doc))
            if fmt == "fcpxml":
                return httpx.Response(200, text="<fcpxml version='1.10'/>")
            return httpx.Response(200, text="TITLE: Interview\n")
        if req.method == "POST" and req.url.path == f"/v1/studio/projects/{PID}/instructions":
            assert json.loads(req.content) == {"instruction": "tighten the intro", "render": True}
            return httpx.Response(200, json=instr_out)
        raise AssertionError(f"{req.method} {req.url}")

    studio_env(handler)
    assert (
        cli.main(
            [
                "studio",
                "revoice",
                PID,
                "--from-word",
                "2",
                "--to-word",
                "5",
                "--text",
                "clearer phrase",
                "--voice",
                "af_bella",
                "--speed",
                "1.05",
                "--json",
            ]
        )
        == 0
    )
    assert _json_stdout(capsys)["kind"] == "studio_revoice"

    assert cli.main(["studio", "timeline", "show", PID, "--format", "otio", "--json"]) == 0
    assert _json_stdout(capsys) == otio_doc

    out_fcpxml = tmp_path / "edit.fcpxml"
    assert (
        cli.main(["studio", "timeline", "export", PID, "--format", "fcpxml", "--output", str(out_fcpxml), "--json"])
        == 0
    )
    assert _json_stdout(capsys)["format"] == "fcpxml"
    assert out_fcpxml.read_text(encoding="utf-8") == "<fcpxml version='1.10'/>"

    assert cli.main(["studio", "timeline", "show", PID, "--format", "edl", "--json"]) == 0
    assert _json_stdout(capsys)["content"] == "TITLE: Interview\n"

    assert cli.main(["studio", "instructions", PID, "tighten", "the", "intro", "--render", "--json"]) == 0
    assert _json_stdout(capsys)["reply"] == "Removed the intro."


# ---------- markers, compositions, audio-effects, animate, usage, capabilities ----------


def test_markers_list_set_add_clear(studio_env, capsys):
    state = {"revision": REV_HASH, "markers": [{"id": AID, "source_ms": 1000, "label": "Hook"}]}

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == f"/v1/studio/projects/{PID}/markers"
        if req.method == "GET":
            return httpx.Response(200, json=state)
        if req.method == "PUT":
            body = json.loads(req.content)
            assert body["expected_revision"] == state["revision"]
            state["markers"] = body["markers"]
            return httpx.Response(200, json=state)
        raise AssertionError(req.method)

    studio_env(handler)
    assert cli.main(["studio", "markers", "list", PID, "--json"]) == 0
    assert _json_stdout(capsys)["revision"] == REV_HASH

    assert cli.main(["studio", "markers", "add", PID, "--ms", "5000", "--label", "CTA", "--id", CID, "--json"]) == 0
    added = _json_stdout(capsys)
    assert len(added["markers"]) == 2 and added["markers"][1]["label"] == "CTA"

    assert (
        cli.main(
            ["studio", "markers", "set", PID, "--markers-json", '[{"source_ms": 250, "label": "Intro"}]', "--json"]
        )
        == 0
    )
    replaced = _json_stdout(capsys)
    assert len(replaced["markers"]) == 1 and replaced["markers"][0]["label"] == "Intro"

    assert cli.main(["studio", "markers", "clear", PID, "--json"]) == 0
    assert _json_stdout(capsys)["markers"] == []


def test_compositions_create_and_render(studio_env, capsys):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == f"/v1/studio/projects/{PID}/compositions":
            assert req.headers.get("Idempotency-Key") == "comp-1"
            assert json.loads(req.content) == {
                "name": "Cut 1",
                "graph": {
                    "version": "1",
                    "width": 1080,
                    "height": 1920,
                    "clips": [{"asset_id": AID, "mute": False}, {"asset_id": UID, "mute": True}],
                },
            }
            return httpx.Response(202, json={"job_id": JID, "project_id": PID2})
        if req.method == "GET" and req.url.path == f"/v1/jobs/{JID}":
            return httpx.Response(200, json=_job(status="succeeded", kind="owned_composition"))
        if req.method == "POST" and req.url.path == f"/v1/studio/projects/{PID}/compositions/{CID}/render":
            assert req.headers.get("Idempotency-Key") == "crend-1"
            return httpx.Response(202, json=_job(status="queued", kind="studio_render"))
        raise AssertionError(f"{req.method} {req.url}")

    studio_env(handler)
    rc = cli.main(
        [
            "studio",
            "compositions",
            "create",
            PID,
            "--name",
            "Cut 1",
            "--clip",
            AID,
            "--clip",
            f"{UID}:mute",
            "--width",
            "1080",
            "--height",
            "1920",
            "--idempotency-key",
            "comp-1",
            "--wait",
            "--json",
        ]
    )
    assert rc == 0
    out = _json_stdout(capsys)
    assert out["project_id"] == PID2 and out["job"]["status"] == "succeeded"

    assert cli.main(["studio", "compositions", "render", PID, CID, "--idempotency-key", "crend-1", "--json"]) == 0
    assert _json_stdout(capsys)["id"] == JID


def test_audio_effects_animate_usage_and_capabilities(studio_env, capsys):
    effects_list = [
        {
            "id": "bed_01",
            "kind": "music",
            "duration_ms": 90_000,
            "license": "CC0",
            "tags": ["calm"],
            "file_present": True,
        }
    ]
    usage_out = {"days": 7, "since": "2026-12-04T00:00:00Z", "totals": {"renders": {"total": 2}}, "daily": {}}
    caps_out = {"transcription": {"available": True}, "timeline_formats": ["otio", "fcpxml", "edl"]}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/v1/studio/audio-effects":
            assert req.url.params["kind"] == "music"
            assert req.url.params["limit"] == "10"
            return httpx.Response(200, json=effects_list)
        if req.method == "POST" and req.url.path == "/v1/studio/animations":
            assert json.loads(req.content) == {
                "topic": "Why we dream",
                "format": "long_listicle",
                "aspect": "16:9",
                "name": "Dreams",
                "folder": "/anim",
            }
            return httpx.Response(202, json=_job(kind="studio_animate"))
        if req.method == "GET" and req.url.path == "/v1/studio/usage":
            assert req.url.params["days"] == "7"
            return httpx.Response(200, json=usage_out)
        if req.method == "GET" and req.url.path == "/v1/studio/capabilities":
            return httpx.Response(200, json=caps_out)
        raise AssertionError(f"{req.method} {req.url}")

    studio_env(handler)
    assert cli.main(["studio", "audio-effects", "--kind", "music", "--limit", "10", "--json"]) == 0
    assert _json_stdout(capsys) == effects_list

    assert (
        cli.main(
            [
                "studio",
                "animate",
                "Why we dream",
                "--format",
                "long_listicle",
                "--aspect",
                "16:9",
                "--name",
                "Dreams",
                "--folder",
                "/anim",
                "--json",
            ]
        )
        == 0
    )
    assert _json_stdout(capsys)["kind"] == "studio_animate"

    assert cli.main(["studio", "usage", "--days", "7", "--json"]) == 0
    assert _json_stdout(capsys) == usage_out

    assert cli.main(["studio", "capabilities", "--json"]) == 0
    assert _json_stdout(capsys) == caps_out


# ---------- editing workflow (studio_workflow_api.py) ----------


def test_workflow_start_status_run_approve_reject_and_preview(studio_env, tmp_path, capsys):
    png_bytes = b"\x89PNG\r\n\x1a\nfake-png"
    put_bodies: list[dict] = []
    stage_bodies: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "PUT" and req.url.path == f"/v1/studio/projects/{PID}/editing-workflow":
            put_bodies.append(json.loads(req.content))
            return httpx.Response(
                200, json={**WORKFLOW, "brief": put_bodies[-1]["brief"], "revision": WORKFLOW["revision"] + 1}
            )
        if req.method == "GET" and req.url.path == f"/v1/studio/projects/{PID}/editing-workflow":
            return httpx.Response(200, json=WORKFLOW)
        if req.method == "POST" and req.url.path == f"/v1/studio/projects/{PID}/editing-workflow/stages":
            assert req.headers.get("Idempotency-Key") == "wf-1"
            stage_bodies.append(json.loads(req.content))
            return httpx.Response(202, json=_job(kind="studio_editing_stage"))
        if req.method == "POST" and req.url.path == f"/v1/studio/projects/{PID}/editing-workflow/stages/qa/approve":
            assert json.loads(req.content) == {
                "expected_revision": 2,
                "artifact_sha256": SHA_HASH,
                "visual_reviewed": True,
                "audio_listened": True,
                "lip_sync_reviewed": False,
            }
            return httpx.Response(200, json={**WORKFLOW, "revision": 3, "next_action": "complete"})
        if (
            req.method == "GET"
            and req.url.path == f"/v1/studio/projects/{PID}/editing-workflow/previews/{SHA_HASH}/title"
        ):
            return httpx.Response(200, content=png_bytes, headers={"Content-Type": "image/png"})
        raise AssertionError(f"{req.method} {req.url}")

    studio_env(handler)
    assert cli.main(["studio", "workflow", "start", PID, "--brief", "Make it punchy", "--json"]) == 0
    assert _json_stdout(capsys)["brief"] == "Make it punchy"
    assert put_bodies[0] == {"brief": "Make it punchy", "expected_revision": 0}

    assert cli.main(["studio", "workflow", "status", PID, "--json"]) == 0
    assert _json_stdout(capsys)["next_action"] == "review_look"

    assert (
        cli.main(
            [
                "studio",
                "workflow",
                "run",
                PID,
                "--stage",
                "cut",
                "--expected-revision",
                "2",
                "--render-job-id",
                JID,
                "--notes",
                "clean intro",
                "--idempotency-key",
                "wf-1",
                "--json",
            ]
        )
        == 0
    )
    assert _json_stdout(capsys)["kind"] == "studio_editing_stage"
    assert stage_bodies[0] == {"stage": "cut", "expected_revision": 2, "render_job_id": JID, "notes": "clean intro"}

    assert (
        cli.main(
            [
                "studio",
                "workflow",
                "approve",
                PID,
                "qa",
                "--expected-revision",
                "2",
                "--artifact-sha256",
                SHA_HASH,
                "--visual-reviewed",
                "--audio-listened",
                "--json",
            ]
        )
        == 0
    )
    assert _json_stdout(capsys)["next_action"] == "complete"

    assert cli.main(["studio", "workflow", "reject", PID, "--stage", "look", "--reason", "bigger font", "--json"]) == 0
    rejected = _json_stdout(capsys)
    assert "Revision requested (look): bigger font" in rejected["brief"]
    assert put_bodies[1]["expected_revision"] == WORKFLOW["revision"]

    out_png = tmp_path / "preview" / "title.png"
    assert cli.main(["studio", "workflow", "preview", PID, SHA_HASH, "title", "--output", str(out_png), "--json"]) == 0
    prev = _json_stdout(capsys)
    assert prev["output"] == str(out_png) and prev["bytes"] == len(png_bytes)
    assert out_png.read_bytes() == png_bytes


def test_http_error_returns_nonzero_and_keeps_stdout_clean(studio_env, capsys):
    studio_env(lambda req: httpx.Response(404, json={"detail": "project not found"}))
    assert cli.main(["studio", "projects", "show", PID, "--json"]) == 4
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "HTTP 404: project not found" in captured.err


def test_aliases_file_inputs_and_human_mode(studio_env, tmp_path, capsys):
    clip = tmp_path / "take.mp4"
    clip.write_bytes(b"mp4")
    markers_file = tmp_path / "markers.json"
    markers_file.write_text(
        json.dumps({"expected_revision": REV_HASH, "markers": [{"id": AID, "source_ms": 1200, "label": "Start"}]}),
        encoding="utf-8",
    )
    graph_file = tmp_path / "graph.json"
    graph_file.write_text(
        json.dumps({"version": "1", "width": 1920, "height": 1080, "clips": [{"asset_id": AID, "mute": False}]}),
        encoding="utf-8",
    )
    stage_file = tmp_path / "look.json"
    stage_file.write_text(
        json.dumps({"stage": "look", "expected_revision": 2, "caption_style": "pop"}), encoding="utf-8"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/v1/studio/media":
            return httpx.Response(201, json=PROJECT)
        if req.method == "GET" and req.url.path == f"/v1/studio/projects/{PID}/markers":
            return httpx.Response(
                200, json={"revision": REV_HASH, "markers": [{"id": AID, "source_ms": 1200, "label": "Start"}]}
            )
        if req.method == "PUT" and req.url.path == f"/v1/studio/projects/{PID}/markers":
            return httpx.Response(200, json={"revision": SHA_HASH, "markers": json.loads(req.content)["markers"]})
        if req.method == "POST" and req.url.path == f"/v1/studio/projects/{PID}/compositions":
            return httpx.Response(202, json={"job_id": JID, "project_id": PID2})
        if req.method == "POST" and req.url.path == f"/v1/studio/projects/{PID}/editing-workflow/stages":
            return httpx.Response(202, json=_job(kind="studio_editing_stage"))
        if req.method == "GET" and req.url.path == f"/v1/studio/projects/{PID}/editing-workflow":
            return httpx.Response(200, json=WORKFLOW)
        if req.method == "PUT" and req.url.path == f"/v1/studio/projects/{PID}/editing-workflow":
            return httpx.Response(200, json={**WORKFLOW, "brief": json.loads(req.content)["brief"], "revision": 3})
        if req.method == "GET" and req.url.path == f"/v1/studio/projects/{PID}/transcript":
            return httpx.Response(200, text="Hello plain transcript")
        if req.method == "GET" and req.url.path == f"/v1/studio/projects/{PID}/timeline":
            return httpx.Response(200, text="TITLE: Plain EDL")
        if (
            req.method == "GET"
            and req.url.path == f"/v1/studio/projects/{PID}/editing-workflow/previews/{SHA_HASH}/missing"
        ):
            return httpx.Response(404, json={"detail": "preview not found"})
        if req.method == "GET" and req.url.path == "/v1/studio/folders":
            return httpx.Response(200, json=[{"folder": "/calls", "projects": 1}])
        if req.method == "GET" and req.url.path == "/v1/studio/audio-effects":
            return httpx.Response(200, json=[])
        if req.method == "GET" and req.url.path == "/v1/studio/usage":
            return httpx.Response(200, json={"days": 30, "since": "2026-11-11T00:00:00Z", "totals": {}, "daily": {}})
        if req.method == "GET" and req.url.path == "/v1/studio/capabilities":
            return httpx.Response(200, json={"transcription": {"available": True}})
        raise AssertionError(f"{req.method} {req.url}")

    _, con = studio_env(handler)
    # Aliases: media upload & markers show
    assert cli.main(["studio", "media", "upload", str(clip)]) == 0
    assert cli.main(["studio", "markers", "show", PID]) == 0
    assert cli.main(["studio", "markers", "set", PID, "--file", str(markers_file)]) == 0
    assert (
        cli.main(["studio", "compositions", "create", PID, "--name", "FromFile", "--graph-file", str(graph_file)]) == 0
    )
    assert cli.main(["studio", "workflow", "run", PID, "--stage-file", str(stage_file)]) == 0
    assert (
        cli.main(
            ["studio", "workflow", "run", PID, "--stage", "motion", "--expected-revision", "2", "--sample-job-id", JID]
        )
        == 0
    )
    assert (
        cli.main(
            [
                "studio",
                "workflow",
                "run",
                PID,
                "--stage",
                "media_sound",
                "--expected-revision",
                "2",
                "--render-job-id",
                JID,
                "--cleanup-job-id",
                UID,
            ]
        )
        == 0
    )
    assert (
        cli.main(
            ["studio", "workflow", "run", PID, "--stage", "qa", "--expected-revision", "2", "--render-job-id", JID]
        )
        == 0
    )
    assert cli.main(["studio", "workflow", "reject", PID, "--brief", "Completely new brief"]) == 0
    assert cli.main(["studio", "folders", "list"]) == 0
    assert cli.main(["studio", "audio-effects"]) == 0
    assert cli.main(["studio", "usage"]) == 0
    assert cli.main(["studio", "capabilities"]) == 0
    assert "Interview" in con.export_text()
    capsys.readouterr()

    # Raw text transcript/timeline stdout without --json
    assert cli.main(["studio", "transcript", "show", PID, "--format", "txt"]) == 0
    assert capsys.readouterr().out == "Hello plain transcript\n"
    assert cli.main(["studio", "timeline", "show", PID, "--format", "edl"]) == 0
    assert capsys.readouterr().out == "TITLE: Plain EDL\n"

    # studio_bytes HTTP 404 returns semantic exit 4 (not_found)
    assert (
        cli.main(["studio", "workflow", "preview", PID, SHA_HASH, "missing", "--output", str(tmp_path / "x.png")]) == 4
    )
    assert "HTTP 404: preview not found" in capsys.readouterr().err


def test_docs_cli_coverage_table_covers_every_studio_router_route():
    """Guardrail: every @router route in studio_api.py and studio_workflow_api.py is mapped in docs/CLI.md."""
    repo_root = Path(__file__).resolve().parents[1]
    docs_text = (repo_root / "docs" / "CLI.md").read_text(encoding="utf-8")
    routes: list[str] = []
    for rel in ("src/video_studio/studio_api.py", "src/video_studio/studio_workflow_api.py"):
        tree = ast.parse((repo_root / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                for dec in node.decorator_list:
                    if (
                        isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and isinstance(dec.func.value, ast.Name)
                        and dec.func.value.id == "router"
                        and dec.args
                        and isinstance(dec.args[0], ast.Constant)
                        and isinstance(dec.args[0].value, str)
                    ):
                        routes.append(f"{dec.func.attr.upper()} {dec.args[0].value}")
    assert len(routes) == 34
    missing = [r for r in routes if f"`{r}`" not in docs_text]
    assert not missing, f"routes missing from docs/CLI.md coverage table: {missing}"
