"""CLI & MCP tests for `video-studio music` (VS-10-007).

Verifies every command (`models`, `estimate`, `generate`, `list`, `show`, `download`,
`save-to-library`, `render`, `delete`) against a mocked HTTP `Client` (no DB shortcuts),
`--json` single-document stdout purity, `--yes`/non-TTY non-prompting behavior,
semantic non-zero exit codes, Whop-style `--help`, and MCP tool wiring.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import anyio
import httpx
import pytest

from tests.test_cli_more import _out, console  # noqa: F401
from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig


def _mock_client(handler):
    cfg = ClientConfig("http://api.test", "vs_test_key")
    http = httpx.Client(base_url=cfg.url, transport=httpx.MockTransport(handler))
    return Client(cfg, http=http), http


def _sample_catalog() -> dict:
    return {
        "models": [
            {
                "id": "procedural-music-v1",
                "name": "Procedural Synth v1 (Video Studio Original)",
                "provider": "procedural",
                "upstream_model": "video-studio/procedural-music-v1",
                "commercial_use_permitted": True,
                "license_id": "video-studio-original-commercial-royalty-free",
                "license_summary": "Original deterministic procedural synthesizer; commercial use permitted.",
                "license_doc": "docs/licenses/AI_MUSIC_MODELS.md",
                "paid": False,
                "unit": "free",
                "unit_price_usd": 0.0,
                "price_env_var": None,
                "price_reason": None,
                "configured": True,
                "config_reason": None,
                "min_duration_s": 5,
                "max_duration_s": 300,
                "instrumental_only": True,
                "supports_seed": True,
                "supports_bpm": True,
                "description": "Deterministic stereo WAV synth.",
            }
        ],
        "blocked_non_commercial_models": ["facebook/musicgen"],
        "license_doc": "docs/licenses/AI_MUSIC_MODELS.md",
        "copyright_policy": "original-only-no-copyrighted-lyrics",
        "plan": "pro",
        "max_duration_s": 120,
        "monthly_tracks_used": 1,
        "monthly_tracks_limit": 200,
        "remaining_tracks": 199,
    }


def _sample_track(track_id: str, tenant_id: str, media_id: str) -> dict:
    return {
        "id": track_id,
        "tenant_id": tenant_id,
        "title": "Launch Synth",
        "prompt": "uplifting synthwave pulse",
        "model_id": "procedural-music-v1",
        "provider": "procedural",
        "upstream_model": "video-studio/procedural-music-v1",
        "mood": "upbeat",
        "genre": "synthwave",
        "bpm": 122,
        "seed": 42,
        "instrumental": True,
        "duration_ms": 15000,
        "sample_rate": 44100,
        "channels": 2,
        "audio_codec": "pcm_s16le",
        "content_type": "audio/wav",
        "size_bytes": 2646044,
        "sha256": "b" * 64,
        "object_key": f"tenants/{tenant_id}/music/{track_id}/track.wav",
        "commercial_use_permitted": True,
        "license_id": "video-studio-original-commercial-royalty-free",
        "license_summary": "Original deterministic procedural synthesizer; commercial use permitted.",
        "provenance": {"commercial_use_permitted": True, "license_id": "video-studio-original-commercial-royalty-free"},
        "cost_usd": 0.0,
        "reservation_id": None,
        "media_id": media_id,
        "created_at": "2026-12-13T00:00:00+00:00",
    }


def test_music_cli_all_commands_human_and_json(monkeypatch, capsys, console, tmp_path: Path):  # noqa: F811
    tid = str(uuid.uuid4())
    track_id = str(uuid.uuid4())
    media_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())
    catalog = _sample_catalog()
    track = _sample_track(track_id, tid, media_id)
    wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt "
    seen: list[tuple[str, str]] = []
    render_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/v1/music/models":
            return httpx.Response(200, json=catalog)
        if request.method == "POST" and request.url.path == "/v1/music/estimate":
            return httpx.Response(
                200,
                json={
                    "model_id": "procedural-music-v1",
                    "provider": "procedural",
                    "upstream_model": "video-studio/procedural-music-v1",
                    "commercial_use_permitted": True,
                    "license_id": "video-studio-original-commercial-royalty-free",
                    "license_summary": "Original commercial synth",
                    "license_doc": "docs/licenses/AI_MUSIC_MODELS.md",
                    "prompt": "uplifting synthwave pulse",
                    "mood": "upbeat",
                    "genre": "synthwave",
                    "bpm": 122,
                    "duration_s": 15,
                    "instrumental": True,
                    "paid": False,
                    "requires_approval": False,
                    "configured": True,
                    "config_reason": None,
                    "unit_price_usd": 0.0,
                    "estimated_usd": 0.0,
                    "price_reason": None,
                    "max_usd_per_track": 0.5,
                    "plan": "pro",
                    "monthly_tracks_used": 1,
                    "monthly_tracks_limit": 200,
                    "remaining_tracks": 199,
                },
            )
        if request.method == "POST" and request.url.path == "/v1/music/tracks":
            return httpx.Response(201, json=track)
        if request.method == "GET" and request.url.path == "/v1/music/tracks":
            return httpx.Response(200, json=[track])
        if request.method == "GET" and request.url.path == f"/v1/music/tracks/{track_id}":
            return httpx.Response(200, json=track)
        if request.method == "GET" and request.url.path == f"/v1/music/tracks/{track_id}/audio":
            return httpx.Response(200, content=wav_bytes, headers={"Content-Type": "audio/wav"})
        if request.method == "POST" and request.url.path == f"/v1/music/tracks/{track_id}/save-to-library":
            return httpx.Response(200, json={"track": track, "media_item": {"media_id": media_id}})
        if request.method == "POST" and request.url.path == f"/v1/music/tracks/{track_id}/render":
            render_bodies.append(json.loads(request.content.decode()))
            return httpx.Response(
                202,
                json={"id": job_id, "topic": "Ocean Tides", "template": "bold", "status": "queued"},
            )
        if request.method == "DELETE" and request.url.path == f"/v1/music/tracks/{track_id}":
            return httpx.Response(200, json={"deleted": True, "track_id": track_id})
        return httpx.Response(404, json={"detail": "music track not found"})

    dl_file = tmp_path / "track.wav"
    gen_file = tmp_path / "gen.wav"
    c, http = _mock_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        # models
        assert cli.main(["music", "models"]) == 0
        assert "procedural-music-v1" in _out(console)
        capsys.readouterr()
        assert cli.main(["music", "models", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["plan"] == "pro"

        # estimate
        assert cli.main(["music", "estimate", "uplifting synthwave pulse"]) == 0
        assert "video-studio-original" in _out(console)
        capsys.readouterr()
        assert cli.main(["music", "estimate", "uplifting synthwave pulse", "--bpm", "122", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["commercial_use_permitted"] is True

        # generate (with -o download)
        assert (
            cli.main(
                [
                    "music",
                    "generate",
                    "uplifting synthwave pulse",
                    "--title",
                    "Launch Synth",
                    "--mood",
                    "upbeat",
                    "--genre",
                    "synthwave",
                    "--seed",
                    "42",
                    "-o",
                    str(gen_file),
                    "--json",
                ]
            )
            == 0
        )
        gen_out = json.loads(capsys.readouterr().out)
        assert gen_out["id"] == track_id and gen_out["downloaded_path"] == str(gen_file)
        assert gen_file.read_bytes() == wav_bytes

        # list
        assert cli.main(["music", "list"]) == 0
        assert "Launch Synth" in _out(console)
        capsys.readouterr()
        assert cli.main(["music", "list", "--mood", "upbeat", "--genre", "synthwave", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == [track]

        # show
        assert cli.main(["music", "show", track_id]) == 0
        assert "video-studio-original" in _out(console)
        capsys.readouterr()
        assert cli.main(["music", "show", track_id, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["sha256"] == "b" * 64

        # download
        assert cli.main(["music", "download", track_id, "-o", str(dl_file), "--json"]) == 0
        dl_out = json.loads(capsys.readouterr().out)
        assert dl_out["track_id"] == track_id and dl_out["size_bytes"] == len(wav_bytes)
        assert dl_file.read_bytes() == wav_bytes

        # save-to-library
        assert cli.main(["music", "save-to-library", track_id, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["media_item"]["media_id"] == media_id

        # render
        assert (
            cli.main(
                [
                    "music",
                    "render",
                    track_id,
                    "Ocean Tides",
                    "--template",
                    "bold",
                    "--music-gain-db",
                    "-16",
                    "--json",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["id"] == job_id
        assert render_bodies[0]["music_gain_db"] == -16.0
        assert render_bodies[0]["music_duck"] is True

        # delete (--yes skips confirmation)
        assert cli.main(["music", "delete", track_id, "--yes", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == {"deleted": True, "track_id": track_id}

    assert ("GET", "/v1/music/models") in seen
    assert ("POST", "/v1/music/estimate") in seen
    assert ("POST", "/v1/music/tracks") in seen
    assert ("DELETE", f"/v1/music/tracks/{track_id}") in seen


def test_music_cli_semantic_errors_and_whop_help(monkeypatch, capsys):
    def err_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/music/estimate":
            return httpx.Response(422, json={"detail": "non-commercial model musicgen is rejected"})
        if request.url.path == "/v1/music/tracks":
            return httpx.Response(429, json={"detail": "monthly track quota exceeded"}, headers={"Retry-After": "120"})
        return httpx.Response(404, json={"detail": "music track not found"})

    c, http = _mock_client(err_handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        # 422 -> EXIT_VALIDATION (7)
        rc_422 = cli.main(["music", "estimate", "chill beat", "--model", "facebook/musicgen-small", "--json"])
        assert rc_422 == cli_output.EXIT_VALIDATION
        err_422 = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
        assert err_422["status"] == 422

        # 429 -> EXIT_RATE_LIMITED (6)
        rc_429 = cli.main(["music", "generate", "chill beat", "--json"])
        assert rc_429 == cli_output.EXIT_RATE_LIMITED
        err_429 = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
        assert err_429["status"] == 429

        # 404 -> EXIT_NOT_FOUND (4)
        rc_404 = cli.main(["music", "show", str(uuid.uuid4()), "--json"])
        assert rc_404 == cli_output.EXIT_NOT_FOUND
        err_404 = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
        assert err_404["status"] == 404

    # Whop-style --help works for root and music group
    with pytest.raises(SystemExit) as exc:
        cli.main(["music", "--help"])
    assert exc.value.code == 0
    help_out = capsys.readouterr().out
    assert "video-studio music" in help_out
    assert "generate" in help_out and "models" in help_out


def test_music_mcp_tools_wire_through_http_client(tmp_path: Path):
    pytest.importorskip("mcp")
    from mcp.shared.memory import create_connected_server_and_client_session

    from video_studio.mcp_server import build_server

    tid = str(uuid.uuid4())
    track_id = str(uuid.uuid4())
    media_id = str(uuid.uuid4())
    track = _sample_track(track_id, tid, media_id)
    wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt "

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/music/models":
            return httpx.Response(200, json=_sample_catalog())
        if request.url.path == "/v1/music/tracks" and request.method == "POST":
            return httpx.Response(201, json=track)
        if request.url.path == f"/v1/music/tracks/{track_id}/audio":
            return httpx.Response(200, content=wav_bytes, headers={"Content-Type": "audio/wav"})
        if request.url.path == f"/v1/music/tracks/{track_id}" and request.method == "DELETE":
            return httpx.Response(200, json={"deleted": True, "track_id": track_id})
        return httpx.Response(200, json=track)

    c, http = _mock_client(handler)
    server = build_server(lambda: c)

    async def run():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            r_models = await session.call_tool("list_music_models", {})
            assert not r_models.isError
            assert json.loads(r_models.content[0].text)["plan"] == "pro"

            r_gen = await session.call_tool("generate_music_track", {"prompt": "uplifting synthwave pulse"})
            assert not r_gen.isError
            assert json.loads(r_gen.content[0].text)["id"] == track_id

            dl_target = tmp_path / "mcp_track.wav"
            r_dl = await session.call_tool("download_music_track", {"track_id": track_id, "dest_path": str(dl_target)})
            assert not r_dl.isError
            assert dl_target.read_bytes() == wav_bytes

            r_del = await session.call_tool("delete_music_track", {"track_id": track_id})
            assert not r_del.isError
            assert json.loads(r_del.content[0].text)["deleted"] is True

    with http:
        anyio.run(run)
