"""CLI tests for `video-studio renders benchmark` (mocked HTTP transport, --json, human table, errors)."""

from __future__ import annotations

import json

import httpx
import pytest
from rich.console import Console

from video_studio import cli
from video_studio.client import Client, ClientConfig

BENCHMARK_RESPONSE = {
    "width": 1080,
    "height": 1920,
    "fps": 30,
    "frames": 300,
    "duration_s": 10.0,
    "chunk_frames": 75,
    "chunk_count": 4,
    "concurrency": 4,
    "serial_elapsed_s": 24.5,
    "parallel_elapsed_s": 8.2,
    "concat_elapsed_s": 0.04,
    "speedup": 2.988,
    "frame_count_match": True,
    "frame_hashes_identical": True,
    "seam_frames": [75, 150, 225],
    "seam_hashes_identical": True,
}


def _install_mock_client(monkeypatch, handler):
    http = httpx.Client(
        base_url="http://studio.test",
        headers={"Authorization": "Bearer vs_test_key"},
        transport=httpx.MockTransport(handler),
    )
    client = Client(ClientConfig("http://studio.test", "vs_test_key"), http=http)
    console = Console(width=140, color_system=None, force_terminal=False, record=True)
    monkeypatch.setattr(cli, "_client", lambda: client)
    monkeypatch.setattr(cli, "_console", lambda: console)
    return client, console


def test_renders_benchmark_json_calls_http_api_and_emits_single_json_doc(monkeypatch, capsys):
    seen: list[tuple[str, str, dict, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.method,
                request.url.path,
                json.loads(request.content.decode("utf-8")),
                request.headers.get("authorization", ""),
            )
        )
        return httpx.Response(200, json=BENCHMARK_RESPONSE)

    client, _ = _install_mock_client(monkeypatch, handler)
    try:
        rc = cli.main(
            [
                "renders",
                "benchmark",
                "--width",
                "1080",
                "--height",
                "1920",
                "--fps",
                "30",
                "--duration",
                "10",
                "--chunk-frames",
                "75",
                "--concurrency",
                "4",
                "--yes",
                "--json",
            ]
        )
    finally:
        client.http.close()

    assert rc == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload == BENCHMARK_RESPONSE
    assert len(seen) == 1
    method, path, body, auth = seen[0]
    assert method == "POST"
    assert path == "/v1/creative/renders/benchmark"
    assert auth == "Bearer vs_test_key"
    assert body == {
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "duration_s": 10.0,
        "chunk_frames": 75,
        "concurrency": 4,
        "verify_hashes": True,
    }


def test_renders_benchmark_human_output_renders_table(monkeypatch, capsys):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=BENCHMARK_RESPONSE)

    client, console = _install_mock_client(monkeypatch, handler)
    try:
        rc = cli.main(["renders", "benchmark", "--no-verify-hashes"])
    finally:
        client.http.close()

    assert rc == 0
    assert capsys.readouterr().err == ""
    text = console.export_text()
    assert "Parallel Chunk Render Benchmark" in text
    assert "1080x1920" in text
    assert "2.99x" in text


@pytest.mark.parametrize(
    ("status_code", "detail", "expected_rc"),
    [(401, "invalid API key", 3), (503, "Chromium unavailable", 8)],
)
def test_renders_benchmark_http_error_returns_nonzero_and_empty_stdout(
    monkeypatch, capsys, status_code, detail, expected_rc
):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"detail": detail})

    client, _ = _install_mock_client(monkeypatch, handler)
    try:
        rc = cli.main(["renders", "benchmark", "--json"])
    finally:
        client.http.close()

    assert rc == expected_rc
    captured = capsys.readouterr()
    assert captured.out == ""
    err = json.loads(captured.err)
    assert err["status"] == status_code
    assert err["exitCode"] == expected_rc
    assert detail in err["message"]


def test_renders_benchmark_transport_error_returns_nonzero(monkeypatch, capsys):
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client, _ = _install_mock_client(monkeypatch, handler)
    try:
        rc = cli.main(["renders", "benchmark", "--json"])
    finally:
        client.http.close()

    assert rc == 8
    captured = capsys.readouterr()
    assert captured.out == ""
    err = json.loads(captured.err)
    assert err["code"] == "network_error"
    assert "connection refused" in err["message"]


def test_renders_benchmark_format_jsonl(monkeypatch, capsys):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=BENCHMARK_RESPONSE)

    client, _ = _install_mock_client(monkeypatch, handler)
    try:
        rc = cli.main(["--format", "jsonl", "renders", "benchmark"])
    finally:
        client.http.close()

    assert rc == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    lines = captured.out.strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == BENCHMARK_RESPONSE


@pytest.mark.parametrize(
    "bad_args",
    [
        ["renders", "benchmark", "--width", "1081"],
        ["renders", "benchmark", "--concurrency", "99"],
        ["renders", "benchmark", "--fps", "0"],
        ["renders", "benchmark", "--duration", "0"],
    ],
)
def test_renders_benchmark_rejects_invalid_flags(bad_args):
    with pytest.raises(SystemExit) as exc:
        cli.main(bad_args)
    assert exc.value.code == 2


def test_renders_benchmark_help(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["renders", "benchmark", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--chunk-frames", "--concurrency", "--json", "--yes", "--duration"):
        assert flag in out
