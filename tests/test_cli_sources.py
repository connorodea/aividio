"""CLI and MCP tests for `video-studio sources url|pdf|social|audio` (VS-08-011).

Verifies every subcommand against a mocked HTTP Client (no DB shortcuts), `--json` single-document
stdout purity, Whop-style `--help`, `--dry-run`, `--wait`, `--download`, `--idempotency-key`,
non-TTY non-prompting behavior, and non-zero semantic exit codes on errors.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from pathlib import Path

import httpx
import pytest

from tests.test_cli_more import _out, console  # noqa: F401
from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig


def _mock_http_client(handler):
    cfg = ClientConfig("http://api.test", "vs_test_key")
    http = httpx.Client(base_url=cfg.url, transport=httpx.MockTransport(handler))
    return Client(cfg, http=http), http


def _assert_single_json(stdout: str) -> dict:
    assert "\x1b[" not in stdout
    text = stdout.strip()
    doc, end = json.JSONDecoder().raw_decode(text)
    assert not text[end:].strip()
    return doc


def test_sources_cli_url_pdf_social_audio_and_dry_run(monkeypatch, capsys, tmp_path: Path, console):  # noqa: F811
    job_id = str(uuid.uuid4())
    pdf_upload_id = str(uuid.uuid4())
    aud_upload_id = str(uuid.uuid4())
    seen: list[tuple[str, str, dict | None, str | None]] = []

    def _job_doc(source: dict, topic: str = "Source video", status_val: str = "queued") -> dict:
        return {
            "id": job_id,
            "topic": topic,
            "template": "bold",
            "kind": "video",
            "status": status_val,
            "stage": None,
            "progress": 1.0 if status_val == "succeeded" else 0.0,
            "detail": "done" if status_val == "succeeded" else None,
            "attempts": 1,
            "error": None,
            "result": {"kind": "source", "source_kind": source["kind"]} if status_val == "succeeded" else None,
            "options": {"source": source},
            "created_at": "2026-12-13T12:00:00Z",
            "started_at": None,
            "finished_at": None,
        }

    def handler(request: httpx.Request) -> httpx.Response:
        idem = request.headers.get("Idempotency-Key")
        if request.method == "POST" and request.url.path == "/v1/uploads":
            body = json.loads(request.content.decode())
            seen.append(("POST", "/v1/uploads", body, idem))
            uid = pdf_upload_id if body["filename"].endswith(".pdf") else aud_upload_id
            kind = "pdf" if body["filename"].endswith(".pdf") else "audio"
            return httpx.Response(
                201,
                json={
                    "id": uid,
                    "kind": kind,
                    "filename": body["filename"],
                    "size_bytes": body["size_bytes"],
                    "received_bytes": 0,
                    "status": "pending",
                    "chunk_size": 4 * 1024 * 1024,
                    "max_bytes": 25 * 1024 * 1024,
                    "max_duration_s": 0 if kind == "pdf" else 600,
                },
            )
        if request.method == "PATCH" and request.url.path.startswith("/v1/uploads/"):
            uid = request.url.path.rsplit("/", 1)[-1]
            seen.append(("PATCH", request.url.path, None, idem))
            return httpx.Response(200, json={"id": uid, "received_bytes": len(request.content), "status": "pending"})
        if request.method == "POST" and request.url.path.endswith("/complete"):
            uid = request.url.path.split("/")[-2]
            seen.append(("POST", request.url.path, None, idem))
            return httpx.Response(200, json={"id": uid, "status": "ready"})
        if request.method == "POST" and request.url.path == "/v1/jobs":
            body = json.loads(request.content.decode())
            seen.append(("POST", "/v1/jobs", body, idem))
            return httpx.Response(202, json=_job_doc(body["source"], topic=body.get("topic") or "Derived"))
        if request.method == "POST" and request.url.path == "/v1/jobs/estimate":
            body = json.loads(request.content.decode())
            seen.append(("POST", "/v1/jobs/estimate", body, idem))
            return httpx.Response(
                200,
                json={
                    "resolved": {"kind": "video", "template": body.get("template", "bold")},
                    "quota": {"allowed": True, "plan": "business"},
                    "duration": {"expected_seconds": 12.0},
                    "cost": {"estimated_usd": 0.0},
                },
            )
        if request.method == "GET" and request.url.path == f"/v1/jobs/{job_id}":
            seen.append(("GET", request.url.path, None, idem))
            return httpx.Response(
                200, json=_job_doc({"kind": "url", "url": "https://example.com/a"}, status_val="succeeded")
            )
        if request.method == "GET" and request.url.path == f"/v1/jobs/{job_id}/files":
            return httpx.Response(
                200,
                json={
                    "files": {
                        "output.mp4": "http://api.test/v1/media/tok-mp4",
                        "captions.srt": "http://api.test/v1/media/tok-srt",
                    }
                },
            )
        if request.method == "GET" and request.url.path.startswith("/v1/media/"):
            return httpx.Response(200, content=b"fake-media-bytes")
        return httpx.Response(404, json={"detail": "not found"})

    c, http = _mock_http_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        @contextlib.contextmanager
        def _patched_stream(method: str, url: str, **kwargs):
            with httpx.Client(transport=httpx.MockTransport(handler)) as sc, sc.stream(method, url, **kwargs) as resp:
                yield resp

        monkeypatch.setattr(httpx, "stream", _patched_stream)

        # 1. sources url (--json + --idempotency-key)
        rc = cli.main(
            [
                "sources",
                "url",
                "https://news.example/story",
                "--topic",
                "Breaking Story",
                "--template",
                "editorial",
                "--idempotency-key",
                "idem-url-1",
                "--json",
            ]
        )
        assert rc == 0
        doc = _assert_single_json(capsys.readouterr().out)
        assert doc["id"] == job_id
        assert doc["options"]["source"] == {"kind": "url", "url": "https://news.example/story"}
        assert seen[-1] == (
            "POST",
            "/v1/jobs",
            {
                "source": {"kind": "url", "url": "https://news.example/story"},
                "template": "editorial",
                "topic": "Breaking Story",
            },
            "idem-url-1",
        )

        # 2. sources url --dry-run --json
        rc = cli.main(["sources", "url", "https://news.example/story", "--dry-run", "--json"])
        assert rc == 0
        est_doc = _assert_single_json(capsys.readouterr().out)
        assert est_doc["estimate"]["quota"]["allowed"] is True
        assert est_doc["source"] == {"kind": "url", "url": "https://news.example/story"}

        # 3. sources url --wait --download DIR --json
        dl_dir = tmp_path / "downloads"
        rc = cli.main(["sources", "url", "https://news.example/story", "--wait", "--download", str(dl_dir), "--json"])
        assert rc == 0
        wait_doc = _assert_single_json(capsys.readouterr().out)
        assert wait_doc["status"] == "succeeded"
        assert len(wait_doc["downloaded"]) == 2
        assert (dl_dir / "output.mp4").read_bytes() == b"fake-media-bytes"

        # 4. sources pdf with local file upload -> POST/PATCH/complete + POST /v1/jobs
        pdf_file = tmp_path / "brief.pdf"
        pdf_file.write_bytes(b"%PDF-1.4\n%%EOF\n")
        rc = cli.main(["sources", "pdf", str(pdf_file), "--json"])
        assert rc == 0
        pdf_doc = _assert_single_json(capsys.readouterr().out)
        assert pdf_doc["options"]["source"] == {"kind": "pdf", "upload_id": pdf_upload_id}
        assert pdf_doc["upload"]["id"] == pdf_upload_id

        # 5. sources pdf with --upload-id directly (human output)
        rc = cli.main(["sources", "pdf", "--upload-id", pdf_upload_id])
        assert rc == 0
        assert job_id in _out(console)
        capsys.readouterr()

        # 6. sources social with inline text + author + platform
        rc = cli.main(
            [
                "sources",
                "social",
                "1/2 Cloud agents ship faster.\n\n2/2 Global teams win.",
                "--author",
                "@creator",
                "--platform",
                "x",
                "--json",
            ]
        )
        assert rc == 0
        soc_doc = _assert_single_json(capsys.readouterr().out)
        assert soc_doc["options"]["source"] == {
            "kind": "social_post",
            "text": "1/2 Cloud agents ship faster.\n\n2/2 Global teams win.",
            "author_handle": "@creator",
            "platform": "x",
        }

        # 7. sources social with --file
        thread_file = tmp_path / "thread.txt"
        thread_file.write_text("1/2 Thread from file.\n\n2/2 Second beat.", encoding="utf-8")
        rc = cli.main(["sources", "social", "--file", str(thread_file), "--json"])
        assert rc == 0
        soc_file_doc = _assert_single_json(capsys.readouterr().out)
        assert soc_file_doc["options"]["source"]["text"].startswith("1/2 Thread from file.")

        # 8. sources audio with local file + --language
        wav_file = tmp_path / "clip.wav"
        wav_file.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
        rc = cli.main(["sources", "audio", str(wav_file), "--language", "en", "--json"])
        assert rc == 0
        aud_doc = _assert_single_json(capsys.readouterr().out)
        assert aud_doc["options"]["source"] == {"kind": "audio", "upload_id": aud_upload_id, "language": "en"}
        assert aud_doc["upload"]["id"] == aud_upload_id

        # 9. sources audio with --upload-id
        rc = cli.main(["sources", "audio", "--upload-id", aud_upload_id, "--json"])
        assert rc == 0
        aud2_doc = _assert_single_json(capsys.readouterr().out)
        assert aud2_doc["options"]["source"] == {"kind": "audio", "upload_id": aud_upload_id}


def test_sources_cli_errors_and_help(monkeypatch, capsys, tmp_path: Path):
    # Whop-style group help
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["sources", "--help"])
    assert exc.value.code == 0
    help_out = capsys.readouterr().out
    assert "video-studio sources —" in help_out
    for sub in ("url", "pdf", "social", "audio"):
        assert f"  {sub}" in help_out

    # Usage error: neither file nor --upload-id
    rc = cli.main(["sources", "pdf", "--json"])
    assert rc != 0
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "usage_error"

    # File not found -> non-zero + structured JSON error
    rc = cli.main(["sources", "pdf", str(tmp_path / "missing.pdf"), "--json"])
    assert rc != 0
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "file_not_found"

    # Social conflict: both text and --file
    f = tmp_path / "p.txt"
    f.write_text("hi", encoding="utf-8")
    rc = cli.main(["sources", "social", "hello", "--file", str(f), "--json"])
    assert rc != 0
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "usage_error"

    # Audio missing file
    rc = cli.main(["sources", "audio", str(tmp_path / "missing.wav"), "--json"])
    assert rc != 0
    capsys.readouterr()

    # HTTP 404 (cross-tenant upload_id) -> EXIT_NOT_FOUND
    def not_found_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(404, json={"detail": "source upload not found"})

    c, http = _mock_http_client(not_found_handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)
        rc = cli.main(["sources", "pdf", "--upload-id", str(uuid.uuid4()), "--json"])
        assert rc == cli_output.EXIT_NOT_FOUND
        err_lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]
        err = json.loads(err_lines[-1])
        assert err["status"] == 404
