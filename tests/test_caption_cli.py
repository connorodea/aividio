import json

import httpx
import pytest

from tests.upload_fixtures import fake_transcriber, make_video, needs_ffmpeg
from video_studio import cli
from video_studio.client import Client, ClientConfig


def test_client_upload_resumes_after_a_conflict_and_a_dropped_connection(tmp_path, monkeypatch):
    data = bytes(range(256)) * 40  # 10240 bytes -> 3 chunks of 4096
    path = tmp_path / "talk.mp4"
    path.write_bytes(data)
    received = bytearray()
    state = {"patches": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/uploads":
            assert json.loads(request.content) == {"filename": "talk.mp4", "size_bytes": len(data)}
            return httpx.Response(201, json={"id": "u1", "chunk_size": 4096})
        if request.method == "PATCH":
            state["patches"] += 1
            if state["patches"] == 2:
                raise httpx.WriteError("connection reset")
            offset = int(request.headers["Upload-Offset"])
            if offset != len(received):
                return httpx.Response(409, headers={"Upload-Offset": str(len(received))}, json={"detail": "x"})
            received.extend(request.content)
            return httpx.Response(200, json={"received_bytes": len(received)})
        if request.method == "GET":
            return httpx.Response(200, json={"received_bytes": len(received)})
        if request.url.path.endswith("/complete"):
            return httpx.Response(200, json={"id": "u1", "status": "ready"})
        raise AssertionError(request)

    http = httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler))
    seen = []
    client = Client(ClientConfig("http://x", "k"), http=http)
    monkeypatch.setattr("video_studio.client.time.sleep", lambda _s: None)
    up = client.upload(path, lambda sent, total: seen.append(sent))
    assert up["status"] == "ready" and bytes(received) == data and seen[-1] == len(data)


def test_caption_options_from_flags():
    args = cli.argparse.Namespace(
        style="sweep",
        keep_silences=True,
        silence_ms=800,
        keep_fillers=False,
        no_zoom=True,
        zoom_style="expo",
        no_hook=False,
        hook="Big news",
        hook_template="card",
        language="es",
        silence_pace="fast",
    )
    assert cli._caption_options(args) == {
        "style": "sweep",
        "remove_silences": False,
        "silence_threshold_ms": 800,
        "silence_pace": "fast",
        "remove_fillers": True,
        "zoom": False,
        "zoom_style": "expo",
        "hook_title": True,
        "hook_text": "Big news",
        "hook_template": "card",
        "language": "es",
    }


def test_progress_panel_uses_upload_stages():
    from rich.console import Console

    from video_studio.tui import progress_panel

    job = {"id": "abcdef12", "status": "running", "stage": "transcribe", "progress": 0.3, "source_upload_id": "u"}
    job["topic"] = "My talk"
    console = Console(record=True, width=80)
    console.print(progress_panel(job, 0.0, 0))
    text = console.export_text()
    assert "Transcribe" in text and "Script" not in text


def test_caption_missing_file(capsys):
    assert cli.main(["caption", "/nope/missing.mp4", "--local"]) == 1


@needs_ffmpeg
@pytest.mark.render
def test_caption_local_renders(tmp_path, monkeypatch):
    monkeypatch.setattr("video_studio.caption_pipeline.whisper_transcriber", lambda settings, **_: fake_transcriber())
    monkeypatch.setattr("video_studio.caption_pipeline.load_speech_model", lambda settings: None)
    src = make_video(tmp_path / "My clip.mp4", 4.0, "640x360")
    rc = cli.main(["caption", str(src), "--local", "--style", "emoji", "--out", str(tmp_path / "out")])
    assert rc == 0
    out = tmp_path / "out" / "my-clip"
    assert (out / "output.mp4").stat().st_size > 10_000 and (out / "captions.srt").exists()
    assert not (out / "work").exists()


@needs_ffmpeg
def test_caption_local_rejects_non_video(tmp_path):
    bad = tmp_path / "x.mp4"
    bad.write_text("not a video")
    assert cli.main(["caption", str(bad), "--local"]) == 1
