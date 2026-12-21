"""Backfill for the top-level `transitions` and `voices` commands (cli.py `_transitions`, `_voices`). The HTTP calls go
through the real Client over an httpx mock transport, so the request paths are checked too."""

import httpx
import pytest

from tests.test_cli_more import _out, console  # noqa: F401  (pytest fixture)
from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig

WAV = b"RIFF\x00\x00\x00\x00WAVEfmt "
TRANSITIONS = [
    {"id": "fade", "kind": "xfade", "name": "Fade"},
    {"id": "wipe-left", "kind": "xfade", "name": "Wipe left"},
]
VOICES = [
    {"id": "voice-ana", "name": "Ana", "language_name": "English", "gender": "female"},
    {"id": "voice-leo", "name": "Leo", "language_name": "Spanish", "gender": "male"},
]


@pytest.fixture
def api(monkeypatch):
    """Routes each request to the answer registered for its path; unknown paths fail the test."""
    routes: dict[str, tuple[int, object]] = {}
    seen: list[httpx.Request] = []

    def reply(request):
        seen.append(request)
        status, body = routes[request.url.path]
        if isinstance(body, bytes):
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)

    config = ClientConfig("https://studio.example", "test-key")
    http = httpx.Client(base_url=config.url, transport=httpx.MockTransport(reply))
    monkeypatch.setattr(cli, "_client", lambda: Client(config, http=http))
    return {"routes": routes, "requests": seen}


def test_transitions_lists_every_transition(api, console):  # noqa: F811
    api["routes"]["/v1/transitions"] = (200, TRANSITIONS)
    assert cli.main(["transitions"]) == 0
    assert [(r.method, r.url.path) for r in api["requests"]] == [("GET", "/v1/transitions")]
    out = _out(console)
    assert "Transitions" in out
    for tr in TRANSITIONS:
        assert tr["id"] in out and tr["name"] in out


def test_transitions_server_error_exits_with_server_code_and_a_message(api, capsys):
    api["routes"]["/v1/transitions"] = (503, {"detail": "catalog is warming up"})
    assert cli.main(["transitions"]) == cli_output.EXIT_SERVER
    assert "error: HTTP 503: catalog is warming up" in capsys.readouterr().err


def test_voices_lists_the_selectable_voices(api, console):  # noqa: F811
    api["routes"]["/v1/voices"] = (200, VOICES)
    assert cli.main(["voices"]) == 0
    assert [(r.method, r.url.path) for r in api["requests"]] == [("GET", "/v1/voices")]
    out = _out(console)
    assert "Voices" in out
    for voice in VOICES:
        assert voice["id"] in out and voice["language_name"] in out and voice["gender"] in out


def test_voices_with_none_selectable_says_how_to_switch_engines(api, console):  # noqa: F811
    api["routes"]["/v1/voices"] = (200, [])
    assert cli.main(["voices"]) == 0
    assert "No selectable voices" in _out(console)


def test_voices_preview_saves_the_wav_under_out(api, console, tmp_path):  # noqa: F811
    api["routes"]["/v1/voices/voice-ana/preview"] = (200, WAV)
    assert cli.main(["voices", "--preview", "voice-ana", "--out", str(tmp_path)]) == 0
    dest = tmp_path / "voice-voice-ana.wav"
    assert dest.read_bytes() == WAV
    assert [(r.method, r.url.path) for r in api["requests"]] == [("GET", "/v1/voices/voice-ana/preview")]
    assert f"saved preview to {dest}" in _out(console)


def test_voices_preview_unknown_voice_exits_with_not_found_and_writes_nothing(api, tmp_path, capsys):
    api["routes"]["/v1/voices/nope/preview"] = (404, {"detail": "no such voice"})
    assert cli.main(["voices", "--preview", "nope", "--out", str(tmp_path)]) == cli_output.EXIT_NOT_FOUND
    assert "error: HTTP 404: no such voice" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []
