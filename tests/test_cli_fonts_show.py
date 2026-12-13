"""`video-studio fonts show ID` (CLI-08) through a mocked HTTP client: the table, the error exit and no prompts."""

import pytest

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli
from video_studio.client import ClientError

FONT = {
    "id": "f-1",
    "name": "Brand Sans",
    "family": "Brand Sans",
    "filename": "brand-sans.ttf",
    "format": "ttf",
    "size_bytes": 81234,
    "sha256": "c" * 64,
    "license_attestation": "SIL OFL 1.1",
    "created_at": "2026-12-01T10:00:00",
}


@pytest.fixture
def no_prompt(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("fonts show must never prompt")

    monkeypatch.setattr("builtins.input", refuse)


def test_show_prints_every_field_of_the_font(use_client, console, no_prompt):  # noqa: F811
    client = use_client(FakeClient(get_font=FONT))
    assert cli.main(["fonts", "show", "f-1"]) == 0
    assert client.calls == [("get_font", ("f-1",), {})]
    out = _out(console)
    assert "Caption font f-1" in out
    for value in ("Brand Sans", "brand-sans.ttf", "ttf", "81234", "c" * 64, "SIL OFL 1.1", "2026-12-01"):
        assert value in out


def test_show_renders_missing_fields_as_empty_cells(use_client, console, no_prompt):  # noqa: F811
    use_client(FakeClient(get_font={"id": "f-2", "name": "Bare"}))
    assert cli.main(["fonts", "show", "f-2"]) == 0
    out = _out(console)
    assert "Caption font f-2" in out and "Bare" in out
    assert "None" not in out


def test_show_api_error_exits_1_with_message(use_client, console, capsys):  # noqa: F811
    from video_studio import cli_output

    use_client(FakeClient(get_font=ClientError("no such font", status=404)))
    assert cli.main(["fonts", "show", "missing"]) == cli_output.EXIT_NOT_FOUND
    captured = capsys.readouterr()
    assert "error: no such font" in captured.err
    assert _out(console) == ""


def test_show_requires_a_font_id(use_client, console, capsys):  # noqa: F811
    client = use_client(FakeClient(get_font=FONT))
    with pytest.raises(SystemExit) as exc:
        cli.main(["fonts", "show"])
    assert exc.value.code == 2
    assert client.calls == []
