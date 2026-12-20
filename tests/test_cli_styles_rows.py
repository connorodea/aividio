"""`video-studio styles show ID` with example clips and more-like-this rows, through a mocked HTTP client."""

import pytest
from rich.console import Console

from video_studio import cli
from video_studio.client import ClientError

DETAIL = {
    "id": "shorts",
    "name": "Short clip",
    "description": "Vertical clips for phones.",
    "templates": [{"id": "bold", "name": "Bold"}, {"id": "calm", "name": "Calm"}],
    "default_template": "bold",
    "references": [
        {"model": "Wan 2.2 Fast", "cost_usd": 0.5, "prompt": "bees at dawn", "url": "https://example.com/a.mp4"}
    ],
    "more_like_this": [{"model": "LTX-Video", "cost_usd": 0.25, "prompt": "honey jar", "file": "honey.mp4"}],
}


class FakeDetailClient:
    def __init__(self, detail=None, error=None):
        self.detail = detail
        self.error = error

    def catalog_type(self, type_id):
        if self.error:
            raise self.error
        return self.detail


@pytest.fixture
def console(monkeypatch):
    c = Console(width=300, color_system=None, force_terminal=False, record=True)
    monkeypatch.setattr(cli, "_console", lambda: c)
    return c


def test_show_prints_reference_and_more_like_this_rows(console, monkeypatch):
    monkeypatch.setattr(cli, "_client", lambda: FakeDetailClient(DETAIL))
    assert cli.main(["styles", "show", "shorts"]) == 0
    out = console.export_text()
    assert "Example clips" in out and "More like this" in out
    assert "Wan 2.2 Fast" in out and "$0.50" in out and "bees at dawn" in out
    assert "https://example.com/a.mp4" in out
    assert "LTX-Video" in out and "$0.25" in out and "honey.mp4" in out
    assert "Bold (default)" in out and "Calm" in out


def test_show_api_error_exits_1(monkeypatch, capsys):
    from video_studio import cli_output

    monkeypatch.setattr(cli, "_client", lambda: FakeDetailClient(error=ClientError("gone", status=404)))
    assert cli.main(["styles", "show", "shorts"]) == cli_output.EXIT_NOT_FOUND
    assert "error: gone" in capsys.readouterr().err
