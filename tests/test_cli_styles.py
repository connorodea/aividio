"""`video-studio styles` (UPS-696): the video types and AI models in plain words, plus make-like prompts."""

import pytest
from rich.console import Console

from video_studio import catalog, cli
from video_studio.client import ClientError


class FakeCatalogClient:
    """Stands in for the HTTP client and answers from the catalog module, as the server does."""

    def catalog_models(self):
        return catalog.list_models()

    def catalog_types(self):
        return catalog.list_types()

    def catalog_type(self, type_id):
        try:
            return catalog.type_detail(type_id, catalog.load_references())
        except KeyError as exc:
            raise ClientError(str(exc.args[0]), status=404) from None

    def make_like(self, type_id, topic=None):
        try:
            return catalog.make_like(type_id, topic)
        except KeyError as exc:
            raise ClientError(str(exc.args[0]), status=404) from None


@pytest.fixture
def console(monkeypatch):
    c = Console(width=300, color_system=None, force_terminal=False, record=True)
    monkeypatch.setattr(cli, "_console", lambda: c)
    monkeypatch.setattr(cli, "_client", lambda: FakeCatalogClient())
    return c


def _out(console) -> str:
    return console.export_text()


def test_styles_lists_types_and_models_in_plain_words(console):
    assert cli.main(["styles"]) == 0
    out = _out(console)
    assert "Short clip" in out and "Explainer" in out and "Documentary" in out
    assert "Wan 2.2 Fast" in out and "LTX-Video" in out and "AnimationUnlimited" in out
    assert "ready now" in out and "not set up here" in out
    assert "wired" not in out.lower()


def test_styles_show_one_type(console):
    assert cli.main(["styles", "show", "shorts"]) == 0
    out = _out(console)
    assert "Short clip" in out and "Karaoke" in out
    assert "No example clips yet." in out


def test_styles_make_like_prints_the_prompt(console):
    assert cli.main(["styles", "make-like", "shorts", "--topic", "how bees make honey"]) == 0
    out = _out(console)
    assert "Make a video in the Short clip style about how bees make honey." in out


def test_styles_unknown_type_is_a_plain_error(console, capsys):
    assert cli.main(["styles", "show", "nope"]) == 4
    assert "error: No style called 'nope'" in capsys.readouterr().err
    assert cli.main(["styles", "make-like", "nope"]) == 4
    assert "error: No style called 'nope'" in capsys.readouterr().err
