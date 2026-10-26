import json
import stat

from PIL import Image
from rich.console import Console

from video_studio import tui
from video_studio.client import ClientConfig


def _render(renderable) -> str:
    c = Console(width=120, record=True, color_system=None)
    c.print(renderable)
    return c.export_text()


def test_half_block_size():
    text = tui.half_block(Image.new("RGB", (90, 160), (200, 10, 10)), cols=9)
    lines = [ln for ln in text.plain.split("\n") if ln]
    assert len(lines) == 8 and all(len(ln) == 9 for ln in lines)


def test_progress_panel_marks_stages():
    job = {
        "id": "abcdef123456",
        "topic": "t",
        "status": "running",
        "stage": "narration",
        "progress": 0.3,
        "detail": "narration: line 2/6",
    }
    out = _render(tui.progress_panel(job, started=0.0, tick=0))
    assert out.count("✔") == 3 and "30%" in out  # research, script, media and "narration: line 2/6" in out


def test_timeline_strip_marks_every_caption():
    def item(kind, start, dur):
        return {"type": kind, "start_ms": start, "duration_ms": dur}

    tl = {
        "duration_ms": 10000,
        "items": [
            item("visual", 0, 5000),
            item("visual", 5000, 5000),
            item("caption", 0, 1000),
            item("caption", 6000, 1000),
        ],
    }
    out = _render(tui.timeline_strip(tl, width=40))
    assert out.splitlines()[1].count("│") == 2


def test_config_saved_private(tmp_path, monkeypatch):
    path = tmp_path / "cfg.json"
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", path)
    ClientConfig("http://x/", "vs_secret").save()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["api_key"] == "vs_secret"
    monkeypatch.delenv("VS_API_URL", raising=False)
    monkeypatch.delenv("VS_API_KEY", raising=False)
    assert ClientConfig.load().url == "http://x"


def test_client_retries_get_on_dropped_connection():
    import httpx

    from video_studio.client import Client

    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return httpx.Response(200, json={"status": "ok"})

    http = httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler))
    assert Client(ClientConfig("http://x", "k"), http=http).health() == {"status": "ok"}
    assert calls["n"] == 2
