"""Tests for `video-studio jobs events` and SSE-preferred waiting on `make --wait` / `export --wait`.

Uses a real local HTTP server (`ThreadingHTTPServer` on `127.0.0.1:0`) speaking `text/event-stream` and the real
`video_studio.client.Client` so headers (`Authorization`, `Accept`, `Last-Event-ID`), streaming frames, heartbeats,
exit codes, and polling fallbacks are all verified end-to-end over HTTP without external network calls.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from rich.console import Console

from video_studio import cli, cli_output, tui
from video_studio.client import Client, ClientConfig
from video_studio.job_events import format_sse

TIMELINE = {"duration_ms": 4000, "items": [{"type": "visual", "start_ms": 0, "duration_ms": 4000}]}
FILES_CONTENT = {
    "output.mp4": b"\x00\x00mp4-bytes",
    "timeline.json": json.dumps(TIMELINE).encode(),
    "captions.srt": b"1\n00:00:00,000 --> 00:00:01,000\nhello\n",
}
JOB_RESULT = {
    "title": "How tides work",
    "width": 1080,
    "height": 1920,
    "duration_ms": 4000,
    "video_codec": "h264",
    "audio_codec": "aac",
    "scenes": 1,
    "captions": 1,
    "size_bytes": 1_000_000,
    "sha256": "ab" * 32,
}


def _job_payload(
    job_id: str = "11111111-aaaa-4000-8000-000000000001",
    *,
    status: str = "queued",
    stage: str | None = None,
    progress: float = 0.0,
    detail: str | None = None,
    error: str | None = None,
    result: dict[str, Any] | None = None,
    topic: str = "How tides work",
) -> dict[str, Any]:
    return {
        "id": job_id,
        "topic": topic,
        "template": "bold",
        "status": status,
        "stage": stage,
        "progress": progress,
        "detail": detail,
        "error": error,
        "created_at": "2026-12-10T12:00:00Z",
        "result": result,
    }


def _sse_event(
    event: str,
    job_id: str,
    *,
    status: str,
    stage: str | None = None,
    progress: float = 0.0,
    detail: str | None = None,
    error: str | None = None,
    result: dict[str, Any] | None = None,
    event_id: str | None = None,
) -> bytes:
    payload: dict[str, Any] = {
        "event": event,
        "job_id": job_id,
        "status": status,
        "stage": stage,
        "progress": progress,
        "detail": detail,
        "error": error,
        "result": result,
        "timestamp": "2026-12-10T12:00:00Z",
    }
    if event_id is not None:
        payload["id"] = event_id
    return format_sse(event, payload, event_id=event_id).encode("utf-8")


class FakeSSEServer:
    """In-process HTTP server speaking real SSE and minimal Video Studio job routes."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.events_status: int = 200
        self.events_error_detail: str = "not found"
        self.sse_chunks: list[bytes] = []
        self.sse_chunks_by_last_id: dict[str | None, list[bytes]] = {}
        self.job_polls: list[dict[str, Any]] = []
        self.jobs_list: list[dict[str, Any]] = []
        self.create_job_response: dict[str, Any] = _job_payload(status="queued", progress=0.0)
        self.export_job_response: dict[str, Any] = _job_payload(
            "22222222-bbbb-4000-8000-000000000002", status="queued", progress=0.0
        )
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _record(self) -> None:
                headers = {k.lower(): v for k, v in self.headers.items()}
                with parent._lock:
                    parent.requests.append((self.command, self.path, headers))

            def _send_json(self, code: int, body: Any) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:  # noqa: N802
                self._record()
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                if self.path == "/v1/jobs":
                    self._send_json(202, parent.create_job_response)
                    return
                if self.path.startswith("/v1/jobs/") and self.path.endswith("/exports"):
                    self._send_json(202, parent.export_job_response)
                    return
                self._send_json(404, {"detail": f"unhandled POST {self.path}"})

            def do_GET(self) -> None:  # noqa: N802
                self._record()
                path = self.path.split("?", 1)[0]

                if path == "/v1/jobs":
                    self._send_json(200, parent.jobs_list)
                    return

                if path.startswith("/v1/jobs/") and path.endswith("/events"):
                    if parent.events_status != 200:
                        self._send_json(parent.events_status, {"detail": parent.events_error_detail})
                        return
                    last_id = self.headers.get("Last-Event-ID")
                    chunks = parent.sse_chunks_by_last_id.get(last_id, parent.sse_chunks)
                    body = b"".join(chunks)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for chunk in chunks:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    return

                if path.startswith("/v1/jobs/") and path.endswith("/files"):
                    job_id = path.split("/")[3]
                    files = {name: f"{parent.base_url}/files/{job_id}/{name}" for name in FILES_CONTENT}
                    self._send_json(200, {"files": files})
                    return

                if path.startswith("/v1/jobs/"):
                    with parent._lock:
                        if parent.job_polls:
                            item = parent.job_polls.pop(0) if len(parent.job_polls) > 1 else parent.job_polls[0]
                        else:
                            item = _job_payload(path.split("/")[3], status="succeeded", progress=1.0, result=JOB_RESULT)
                    self._send_json(200, item)
                    return

                if path.startswith("/files/"):
                    name = path.rsplit("/", 1)[-1]
                    raw = FILES_CONTENT[name]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                self._send_json(404, {"detail": f"unhandled GET {self.path}"})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._httpd.server_address
        return f"http://{host}:{port}"

    def count_requests(self, method: str, path_prefix: str, *, exact: bool = True) -> int:
        with self._lock:
            if exact:
                return sum(1 for m, p, _ in self.requests if m == method and p.split("?", 1)[0] == path_prefix)
            return sum(1 for m, p, _ in self.requests if m == method and p.split("?", 1)[0].startswith(path_prefix))

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def sse_server(monkeypatch):
    srv = FakeSSEServer()
    clients: list[Client] = []

    def make_client() -> Client:
        c = Client(ClientConfig(srv.base_url, "vs_test_key"))
        clients.append(c)
        return c

    c = Console(width=200, color_system=None, force_terminal=False, record=True)
    monkeypatch.setattr(cli, "_client", make_client)
    monkeypatch.setattr(cli, "_console", lambda: c)
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    monkeypatch.setattr(tui, "waveform", lambda *_a, **_k: None)
    monkeypatch.setattr(tui, "extract_frames", lambda *_a, **_k: [])
    srv.console = c  # type: ignore[attr-defined]
    try:
        yield srv
    finally:
        for client in clients:
            client.http.close()
        srv.close()


# ---------- `video-studio jobs events` (--json NDJSON + exit codes) ----------


def test_jobs_events_json_streams_ndjson_skips_heartbeats_and_exits_0(sse_server, capsys):
    jid = "11111111-aaaa-4000-8000-000000000001"
    sse_server.sse_chunks = [
        b": heartbeat\n\n",
        _sse_event("job.queued", jid, status="queued", progress=0.0, event_id="100-1"),
        b": heartbeat\n\n",
        _sse_event("job.stage", jid, status="running", stage="media", progress=0.4, detail="stock", event_id="100-2"),
        _sse_event(
            "job.succeeded",
            jid,
            status="succeeded",
            stage="render",
            progress=1.0,
            result=JOB_RESULT,
            event_id="100-3",
        ),
    ]

    rc = cli.main(["jobs", "events", jid, "--json"])
    assert rc == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    lines = captured.out.splitlines()
    assert len(lines) == 3
    parsed = [json.loads(line) for line in lines]
    assert [e["id"] for e in parsed] == ["100-1", "100-2", "100-3"]
    assert [e["event"] for e in parsed] == ["job.queued", "job.stage", "job.succeeded"]
    assert parsed[1]["stage"] == "media" and parsed[1]["progress"] == 0.4
    assert parsed[2]["status"] == "succeeded" and parsed[2]["result"]["title"] == "How tides work"

    # Verify auth and SSE Accept header went over the wire.
    _, path, headers = sse_server.requests[0]
    assert path == f"/v1/jobs/{jid}/events"
    assert headers["authorization"] == "Bearer vs_test_key"
    assert headers["accept"] == "text/event-stream"
    assert "last-event-id" not in headers


def test_jobs_events_from_event_id_sends_last_event_id_header(sse_server, capsys):
    jid = "11111111-aaaa-4000-8000-000000000001"
    sse_server.sse_chunks_by_last_id["100-1"] = [
        _sse_event("job.stage", jid, status="running", stage="render", progress=0.8, event_id="100-2"),
        _sse_event("job.succeeded", jid, status="succeeded", stage="render", progress=1.0, event_id="100-3"),
    ]

    rc = cli.main(["jobs", "events", jid, "--json", "--from-event-id", "100-1"])
    assert rc == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["id"] for e in lines] == ["100-2", "100-3"]
    _, _, headers = sse_server.requests[0]
    assert headers["last-event-id"] == "100-1"


@pytest.mark.parametrize(
    ("status", "event_name", "error_msg", "expected_rc"),
    [
        ("succeeded", "job.succeeded", None, 0),
        ("failed", "job.failed", "ffmpeg crashed", 1),
        ("cancelled", "job.cancelled", None, 10),
    ],
)
def test_jobs_events_json_maps_terminal_states_to_exit_codes(
    sse_server, capsys, status, event_name, error_msg, expected_rc
):
    jid = "11111111-aaaa-4000-8000-000000000001"
    sse_server.sse_chunks = [
        _sse_event("job.stage", jid, status="running", stage="script", progress=0.2, event_id="200-1"),
        _sse_event(
            event_name,
            jid,
            status=status,
            stage="render",
            progress=1.0 if status == "succeeded" else 0.5,
            error=error_msg,
            event_id="200-2",
        ),
    ]

    rc = cli.main(["jobs", "events", jid, "--json"])
    assert rc == expected_rc
    captured = capsys.readouterr()
    assert captured.err == ""
    events = [json.loads(line) for line in captured.out.splitlines()]
    assert len(events) == 2
    assert events[-1]["status"] == status
    if error_msg:
        assert events[-1]["error"] == error_msg


# ---------- `video-studio jobs events` (human mode + errors) ----------


@pytest.mark.parametrize(
    ("status", "event_name", "error_msg", "expected_rc", "expected_text"),
    [
        ("succeeded", "job.succeeded", None, 0, "succeeded"),
        ("failed", "job.failed", "encoder failed", 1, "encoder failed"),
        ("cancelled", "job.cancelled", None, 10, "cancelled"),
    ],
)
def test_jobs_events_human_mode_shows_live_line_and_maps_exit_codes(
    sse_server, status, event_name, error_msg, expected_rc, expected_text
):
    jid = "11111111-aaaa-4000-8000-000000000001"
    sse_server.sse_chunks = [
        _sse_event(
            "job.stage", jid, status="running", stage="media", progress=0.5, detail="clip 2/4", event_id="300-1"
        ),
        _sse_event(
            event_name,
            jid,
            status=status,
            stage="render",
            progress=1.0 if status == "succeeded" else 0.5,
            error=error_msg,
            event_id="300-2",
        ),
    ]

    rc = cli.main(["jobs", "events", jid])
    assert rc == expected_rc
    out = sse_server.console.export_text()
    assert "11111111" in out
    assert "render" in out
    assert expected_text in out


def test_jobs_events_http_error_returns_semantic_exit_code_with_structured_stderr_and_empty_stdout(sse_server, capsys):
    sse_server.events_status = 404
    sse_server.events_error_detail = "job not found"

    rc = cli.main(["jobs", "events", "missing-id", "--json"])
    assert rc == cli_output.EXIT_NOT_FOUND
    captured = capsys.readouterr()
    assert captured.out == ""
    err = json.loads(captured.err)["error"]
    assert err["code"] == "not_found"
    assert err["status"] == 404
    assert "job not found" in err["message"]
    assert "Traceback" not in captured.err


def test_jobs_events_human_mode_http_error_emits_no_live_noise(sse_server, capsys):
    sse_server.events_status = 401
    sse_server.events_error_detail = "invalid API key"

    rc = cli.main(["jobs", "events", "job-1"])
    assert rc == cli_output.EXIT_AUTH
    captured = capsys.readouterr()
    assert "HTTP 401" in captured.err
    assert sse_server.console.export_text() == ""


def test_jobs_events_premature_eof_returns_1(sse_server, capsys):
    jid = "11111111-aaaa-4000-8000-000000000001"
    sse_server.sse_chunks = [
        _sse_event("job.stage", jid, status="running", stage="script", progress=0.1, event_id="400-1"),
    ]

    rc = cli.main(["jobs", "events", jid, "--json"])
    assert rc == cli_output.EXIT_ERROR
    captured = capsys.readouterr()
    lines = [json.loads(line) for line in captured.out.splitlines()]
    assert len(lines) == 1 and lines[0]["stage"] == "script"
    err = json.loads(captured.err)["error"]
    assert err["code"] == "stream_ended"
    assert err["retryable"] is True
    assert "ended before reaching a terminal state" in err["message"]


def test_jobs_events_transport_error_returns_network_exit_code_with_structured_stderr(monkeypatch, capsys):
    import httpx

    def fail_transport(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    http = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(fail_transport))
    client = Client(ClientConfig("http://127.0.0.1:1", "vs_test_key"), http=http)
    monkeypatch.setattr(cli, "_client", lambda: client)
    try:
        rc = cli.main(["jobs", "events", "job-1", "--json"])
    finally:
        http.close()
    assert rc == cli_output.EXIT_NETWORK
    captured = capsys.readouterr()
    assert captured.out == ""
    err = json.loads(captured.err)["error"]
    assert err["code"] == "network_error"
    assert err["retryable"] is True
    assert "connection refused" in err["message"]
    assert "Traceback" not in captured.err


def test_jobs_list_still_works_alongside_jobs_events(sse_server):
    sse_server.jobs_list = [
        {
            "id": "abcdef12-0000",
            "status": "succeeded",
            "progress": 1.0,
            "topic": "Ocean tides",
            "created_at": "2026-12-10T12:00:00Z",
            "result": {"duration_ms": 5000},
        }
    ]
    assert cli.main(["jobs", "--limit", "5"]) == 0
    out = sse_server.console.export_text()
    assert "Jobs (1)" in out and "Ocean tides" in out


# ---------- `make --wait` and `export --wait`: SSE-preferred with polling fallback ----------


def test_make_wait_prefers_sse_without_polling(sse_server, tmp_path):
    jid = "11111111-aaaa-4000-8000-000000000001"
    sse_server.create_job_response = _job_payload(jid, status="queued", progress=0.0)
    sse_server.job_polls = [_job_payload(jid, status="queued", progress=0.0)]
    sse_server.sse_chunks = [
        _sse_event("job.stage", jid, status="running", stage="script", progress=0.25, event_id="1-1"),
        _sse_event("job.stage", jid, status="running", stage="render", progress=0.75, event_id="1-2"),
        _sse_event(
            "job.succeeded",
            jid,
            status="succeeded",
            stage="render",
            progress=1.0,
            result=JOB_RESULT,
            event_id="1-3",
        ),
    ]

    rc = cli.main(["make", "How tides work", "--wait", "--out", str(tmp_path)])
    assert rc == 0
    assert sse_server.count_requests("GET", f"/v1/jobs/{jid}/events") == 1
    # Only the single initial GET /v1/jobs/{id} snapshot; zero polling loop requests.
    assert sse_server.count_requests("GET", f"/v1/jobs/{jid}") == 1
    assert (tmp_path / "11111111-how-tides-work" / "output.mp4").read_bytes() == FILES_CONTENT["output.mp4"]


def test_make_wait_falls_back_to_polling_when_sse_unsupported(sse_server, tmp_path):
    jid = "11111111-aaaa-4000-8000-000000000001"
    sse_server.events_status = 404
    sse_server.events_error_detail = "Not Found"
    sse_server.create_job_response = _job_payload(jid, status="queued", progress=0.0)
    sse_server.job_polls = [
        _job_payload(jid, status="queued", progress=0.0),
        _job_payload(jid, status="running", stage="media", progress=0.5),
        _job_payload(jid, status="succeeded", stage="render", progress=1.0, result=JOB_RESULT),
    ]

    rc = cli.main(["make", "How tides work", "--wait", "--out", str(tmp_path)])
    assert rc == 0
    assert sse_server.count_requests("GET", f"/v1/jobs/{jid}/events") == 1
    assert sse_server.count_requests("GET", f"/v1/jobs/{jid}") == 3
    assert (tmp_path / "11111111-how-tides-work" / "output.mp4").exists()


def test_make_no_wait_exits_after_queueing(sse_server):
    jid = "11111111-aaaa-4000-8000-000000000001"
    sse_server.create_job_response = _job_payload(jid, status="queued", progress=0.0)

    rc = cli.main(["make", "How tides work", "--no-wait"])
    assert rc == 0
    assert sse_server.count_requests("POST", "/v1/jobs") == 1
    assert sse_server.count_requests("GET", f"/v1/jobs/{jid}/events") == 0
    assert sse_server.count_requests("GET", f"/v1/jobs/{jid}") == 0
    assert jid in sse_server.console.export_text()


def test_export_wait_prefers_sse_without_polling(sse_server, tmp_path):
    src_id = "11111111-aaaa-4000-8000-000000000001"
    exp_id = "22222222-bbbb-4000-8000-000000000002"
    sse_server.export_job_response = _job_payload(exp_id, status="queued", progress=0.0)
    sse_server.job_polls = [_job_payload(exp_id, status="queued", progress=0.0)]
    sse_server.sse_chunks = [
        _sse_event("job.stage", exp_id, status="running", stage="render", progress=0.5, event_id="2-1"),
        _sse_event(
            "job.succeeded",
            exp_id,
            status="succeeded",
            stage="render",
            progress=1.0,
            result=JOB_RESULT,
            event_id="2-2",
        ),
    ]

    rc = cli.main(["export", src_id, "--preset", "square", "--wait", "--out", str(tmp_path)])
    assert rc == 0
    assert sse_server.count_requests("POST", f"/v1/jobs/{src_id}/exports") == 1
    assert sse_server.count_requests("GET", f"/v1/jobs/{exp_id}/events") == 1
    assert sse_server.count_requests("GET", f"/v1/jobs/{exp_id}") == 1
    assert (tmp_path / "22222222-how-tides-work" / "output.mp4").exists()


def test_export_wait_falls_back_to_polling_when_sse_unavailable_or_drops(sse_server, tmp_path):
    src_id = "11111111-aaaa-4000-8000-000000000001"
    exp_id = "22222222-bbbb-4000-8000-000000000002"
    sse_server.export_job_response = _job_payload(exp_id, status="queued", progress=0.0)
    # SSE emits one non-terminal event and closes early -> watcher must finish via polling.
    sse_server.sse_chunks = [
        _sse_event("job.stage", exp_id, status="running", stage="render", progress=0.3, event_id="3-1"),
    ]
    sse_server.job_polls = [
        _job_payload(exp_id, status="queued", progress=0.0),
        _job_payload(exp_id, status="succeeded", stage="render", progress=1.0, result=JOB_RESULT),
    ]

    rc = cli.main(["export", src_id, "--preset", "landscape", "--wait", "--out", str(tmp_path)])
    assert rc == 0
    assert sse_server.count_requests("GET", f"/v1/jobs/{exp_id}/events") == 1
    assert sse_server.count_requests("GET", f"/v1/jobs/{exp_id}") == 2
    assert (tmp_path / "22222222-how-tides-work" / "output.mp4").exists()


def test_export_wait_fetches_result_if_terminal_sse_event_omits_result(sse_server, tmp_path):
    src_id = "11111111-aaaa-4000-8000-000000000001"
    exp_id = "22222222-bbbb-4000-8000-000000000002"
    sse_server.export_job_response = _job_payload(exp_id, status="queued", progress=0.0)
    sse_server.sse_chunks = [
        _sse_event(
            "job.succeeded", exp_id, status="succeeded", stage="render", progress=1.0, result=None, event_id="4-1"
        ),
    ]
    sse_server.job_polls = [
        _job_payload(exp_id, status="queued", progress=0.0),
        _job_payload(exp_id, status="succeeded", stage="render", progress=1.0, result=JOB_RESULT),
    ]

    rc = cli.main(["export", src_id, "--preset", "vertical", "--wait", "--out", str(tmp_path)])
    assert rc == 0
    assert sse_server.count_requests("GET", f"/v1/jobs/{exp_id}/events") == 1
    # Initial GET + one hydration GET because terminal SSE payload had result=None.
    assert sse_server.count_requests("GET", f"/v1/jobs/{exp_id}") == 2


def test_export_no_wait_exits_after_queueing(sse_server):
    src_id = "11111111-aaaa-4000-8000-000000000001"
    exp_id = "22222222-bbbb-4000-8000-000000000002"
    sse_server.export_job_response = _job_payload(exp_id, status="queued", progress=0.0)

    rc = cli.main(["export", src_id, "--preset", "square", "--no-wait"])
    assert rc == 0
    assert sse_server.count_requests("POST", f"/v1/jobs/{src_id}/exports") == 1
    assert sse_server.count_requests("GET", f"/v1/jobs/{exp_id}/events") == 0
    assert sse_server.count_requests("GET", f"/v1/jobs/{exp_id}") == 0


def test_make_wait_does_not_swallow_auth_401_from_sse(sse_server, capsys):
    jid = "11111111-aaaa-4000-8000-000000000001"
    sse_server.create_job_response = _job_payload(jid, status="queued", progress=0.0)
    sse_server.job_polls = [_job_payload(jid, status="queued", progress=0.0)]
    sse_server.events_status = 401
    sse_server.events_error_detail = "revoked API key"

    rc = cli.main(["make", "How tides work", "--wait"])
    assert rc == cli_output.EXIT_AUTH
    assert "HTTP 401" in capsys.readouterr().err


def test_jobs_events_global_json_flag_before_subcommand(sse_server, capsys):
    jid = "11111111-aaaa-4000-8000-000000000001"
    sse_server.sse_chunks = [
        _sse_event("job.stage", jid, status="running", stage="script", progress=0.3, event_id="500-1"),
        _sse_event("job.succeeded", jid, status="succeeded", stage="render", progress=1.0, event_id="500-2"),
    ]

    rc = cli.main(["--json", "jobs", "events", jid])
    assert rc == cli_output.EXIT_OK
    captured = capsys.readouterr()
    assert captured.err == ""
    events = [json.loads(line) for line in captured.out.splitlines()]
    assert [e["id"] for e in events] == ["500-1", "500-2"]


def test_jobs_events_quiet_mode_suppresses_output_and_returns_exit_code(sse_server, capsys):
    jid = "11111111-aaaa-4000-8000-000000000001"
    sse_server.sse_chunks = [
        _sse_event("job.stage", jid, status="running", stage="script", progress=0.3, event_id="600-1"),
        _sse_event("job.cancelled", jid, status="cancelled", stage="script", progress=0.3, event_id="600-2"),
    ]

    rc = cli.main(["jobs", "events", jid, "--quiet"])
    assert rc == 10
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert sse_server.console.export_text() == ""


def test_make_and_export_wait_json_prefer_sse_without_polling(sse_server, capsys, tmp_path):
    jid = "11111111-aaaa-4000-8000-000000000001"
    sse_server.create_job_response = _job_payload(jid, status="queued", progress=0.0)
    sse_server.job_polls = [_job_payload(jid, status="queued", progress=0.0)]
    sse_server.sse_chunks = [
        _sse_event("job.stage", jid, status="running", stage="render", progress=0.7, event_id="700-1"),
        _sse_event(
            "job.succeeded",
            jid,
            status="succeeded",
            stage="render",
            progress=1.0,
            result=JOB_RESULT,
            event_id="700-2",
        ),
    ]

    rc = cli.main(["--json", "make", "How tides work", "--wait", "--out", str(tmp_path)])
    assert rc == cli_output.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "succeeded"
    assert "output.mp4" in payload["files"]
    assert sse_server.count_requests("GET", f"/v1/jobs/{jid}/events") == 1
    assert sse_server.count_requests("GET", f"/v1/jobs/{jid}") == 1


def test_help_documents_jobs_events_and_wait_flags(capsys):
    for argv, expected in (
        (["jobs", "events", "--help"], ("--json", "--from-event-id")),
        (["make", "--help"], ("--wait", "--no-wait")),
        (["export", "--help"], ("--wait", "--no-wait")),
        (["--help"], ("jobs events",)),
    ):
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 0
        out = capsys.readouterr().out
        for token in expected:
            assert token in out


@pytest.mark.parametrize("status_code", [200, 401])
def test_jobs_events_json_restores_http_log_level(sse_server, capsys, monkeypatch, status_code):
    import logging

    logger = logging.getLogger("httpx")
    monkeypatch.setattr(logger, "level", logging.INFO)
    jid = "11111111-aaaa-4000-8000-000000000001"
    sse_server.events_status = status_code
    sse_server.sse_chunks = [_sse_event("job.succeeded", jid, status="succeeded")]

    assert cli.main(["jobs", "events", jid, "--json"]) == (
        cli_output.EXIT_OK if status_code == 200 else cli_output.EXIT_AUTH
    )
    assert logger.level == logging.INFO
    captured = capsys.readouterr()
    assert "HTTP Request" not in captured.err
    if status_code == 200:
        assert captured.err == ""
        assert json.loads(captured.out)["status"] == "succeeded"
    else:
        assert captured.out == ""
        err = json.loads(captured.err)["error"]
        assert err["code"] == "unauthorized"
        assert err["status"] == 401
