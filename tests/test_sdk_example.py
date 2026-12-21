import importlib.util
import json
from pathlib import Path

import httpx
import pytest

from video_studio.client import Client, ClientConfig, ClientError

EXAMPLE = Path(__file__).parent.parent / "examples" / "caption_video.py"


def _client(handler) -> Client:
    cfg = ClientConfig("http://api.test", "vs_key")
    http = httpx.Client(base_url=cfg.url, transport=httpx.MockTransport(handler))
    return Client(cfg, http)


def test_wait_polls_until_succeeded() -> None:
    states = iter(["queued", "running", "succeeded"])
    sleeps: list[float] = []
    client = _client(lambda r: httpx.Response(200, json={"id": "j1", "status": next(states)}))
    assert client.wait("j1", poll_s=2, sleep=sleeps.append)["status"] == "succeeded"
    assert sleeps == [2, 2]


def test_wait_raises_with_the_job_error_on_failure() -> None:
    client = _client(lambda r: httpx.Response(200, json={"id": "j1", "status": "failed", "error": "no speech"}))
    with pytest.raises(ClientError, match="failed: no speech"):
        client.wait("j1", sleep=lambda s: None)


def test_wait_times_out_on_a_job_that_never_finishes() -> None:
    client = _client(lambda r: httpx.Response(200, json={"id": "j1", "status": "running"}))
    with pytest.raises(ClientError, match="still running"):
        client.wait("j1", timeout_s=0, sleep=lambda s: None)


def test_example_uploads_starts_a_job_and_downloads_every_output(tmp_path: Path, monkeypatch) -> None:
    spec = importlib.util.spec_from_file_location("caption_video_example", EXAMPLE)
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)

    source = tmp_path / "talk.mp4"
    source.write_bytes(b"video-bytes")
    job_bodies: list[dict] = []

    def handler(r: httpx.Request) -> httpx.Response:
        path = r.url.path
        if path == "/v1/uploads" and r.method == "POST":
            return httpx.Response(200, json={"id": "u1", "chunk_size": 1024, "received_bytes": 0})
        if path == "/v1/uploads/u1" and r.method == "PATCH":
            return httpx.Response(200, json={"received_bytes": 11})
        if path == "/v1/uploads/u1/complete":
            return httpx.Response(200, json={"id": "u1", "status": "ready"})
        if path == "/v1/jobs" and r.method == "POST":
            job_bodies.append(json.loads(r.content))
            return httpx.Response(202, json={"id": "j1", "status": "queued"})
        if path == "/v1/jobs/j1":
            return httpx.Response(200, json={"id": "j1", "status": "succeeded"})
        if path == "/v1/jobs/j1/files":
            return httpx.Response(200, json={"files": {"short.mp4": "http://files.test/short.mp4"}})
        raise AssertionError(f"unexpected {r.method} {path}")

    def fake_stream(method, url, **kw):
        assert url == "http://files.test/short.mp4"
        return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"mp4"))).stream(
            method, url
        )

    monkeypatch.setattr(httpx, "stream", fake_stream)
    out = example.caption_video(_client(handler), source, tmp_path / "out", {"style": "minimal"})

    assert job_bodies == [{"source_upload_id": "u1", "captions": {"style": "minimal"}}]
    assert [p.name for p in out] == ["short.mp4"]
    assert out[0].read_bytes() == b"mp4"
