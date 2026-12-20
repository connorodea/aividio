"""CLI unit tests for `video-studio gallery` (VS-09-006).

Verifies every gallery command (`list`, `show`, `poster`, `video`, `use`, and
`remix list|create|show|update|render|download|verify|delete`) against a mocked HTTP `Client`
(no DB shortcuts), `--json` single-document stdout purity, `--yes`/non-TTY non-prompting,
semantic non-zero exit codes, and Whop-style `--help`.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tests.test_cli_more import _out, console  # noqa: F401
from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig


def _mock_client(handler):
    cfg = ClientConfig("http://api.test", "vs_test_key")
    http = httpx.Client(base_url=cfg.url, transport=httpx.MockTransport(handler))
    return Client(cfg, http=http), http


def _sample_summary() -> dict:
    return {
        "sample_id": "stem-thermohaline-conveyor",
        "title": "Deep Ocean Conveyor Belt",
        "category": "stem_explainer",
        "topic": "How deep ocean currents regulate planetary heat transport",
        "summary": "Three-scene science explainer.",
        "template_id": "cinematic",
        "voice_id": "am_michael",
        "duration_target_s": 8,
        "scene_count": 3,
        "palette": ["#081C34", "#0F4C75", "#38BDF8"],
        "provenance": {
            "source": "video-studio-gallery",
            "license": "CC0-1.0-first-party",
            "author": "Video Studio Editorial",
        },
        "poster_url": "/v1/gallery/samples/stem-thermohaline-conveyor/poster.png",
        "video_url": "/v1/gallery/samples/stem-thermohaline-conveyor/video",
        "prefill_url": "/v1/gallery/samples/stem-thermohaline-conveyor/prefill",
    }


def _sample_detail() -> dict:
    return {
        **_sample_summary(),
        "scenes": [
            {
                "scene_id": "polar-sink",
                "heading": "Polar Brine Sink",
                "narration_text": "Freezing polar winds leave salt behind.",
                "visual_motif": "waves",
                "visual_description": "procedural deep-blue convection arcs",
                "duration_ms": 2600,
            }
        ],
        "script": "[visual: procedural deep-blue convection arcs]\nFreezing polar winds leave salt behind.",
        "caption_style": {"font_size": 56},
    }


def _prefill_doc() -> dict:
    return {
        "source_sample_id": "stem-thermohaline-conveyor",
        "category": "stem_explainer",
        "title": "Deep Ocean Conveyor Belt (Remix)",
        "topic": "How tidal turbines generate clean power",
        "script": "[visual: procedural]\nLook closely at tidal turbines.",
        "scenes": _sample_detail()["scenes"],
        "template": "minimal",
        "voice": "af_sky",
        "caption_style": {"font_size": 52},
        "duration_target_s": 8,
        "provenance_summary": _sample_summary()["provenance"],
    }


def _remix_doc(status: str = "draft") -> dict:
    rendered = status == "rendered"
    return {
        "remix_id": "rmx_0123456789abcdef",
        "source_sample_id": "stem-thermohaline-conveyor",
        "title": "Ocean Remix",
        "topic": "How tidal turbines generate clean power",
        "template": "minimal",
        "voice": "af_sky",
        "script": "[visual: procedural]\nLook closely at tidal turbines.",
        "scenes": _sample_detail()["scenes"],
        "status": status,
        "has_video": rendered,
        "video_url": "/v1/gallery/remixes/rmx_0123456789abcdef/video" if rendered else None,
        "verify_url": "/v1/gallery/remixes/rmx_0123456789abcdef/verify" if rendered else None,
        "provenance": _sample_summary()["provenance"],
        "verification": (
            {
                "ok": True,
                "width": 1080,
                "height": 1920,
                "fps": 30.0,
                "video_codec": "h264",
                "audio_codec": "aac",
                "duration_ms": 3000,
                "mean_volume_db": -16.2,
                "min_frame_stddev": 22.1,
                "sampled_frames": ["sampled_scene1.png"],
                "provenance": {"verified": True, "asset_count": 4, "sources": ["procedural", "tts"]},
            }
            if rendered
            else None
        ),
        "created_at": "2026-12-13T00:00:00+00:00",
        "updated_at": "2026-12-13T00:00:00+00:00",
    }


def test_gallery_cli_all_commands_json_and_human(monkeypatch, capsys, console, tmp_path: Path):  # noqa: F811
    sample = _sample_summary()
    detail = _sample_detail()
    prefill = _prefill_doc()
    draft = _remix_doc("draft")
    rendered = _remix_doc("rendered")
    rid = draft["remix_id"]
    sid = sample["sample_id"]
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/v1/gallery/samples":
            return httpx.Response(200, json=[sample])
        if request.method == "GET" and request.url.path == f"/v1/gallery/samples/{sid}":
            return httpx.Response(200, json=detail)
        if request.method == "GET" and request.url.path == f"/v1/gallery/samples/{sid}/poster.png":
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nPOSTER", headers={"Content-Type": "image/png"})
        if request.method == "GET" and request.url.path == f"/v1/gallery/samples/{sid}/video":
            return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42SAMPLE", headers={"Content-Type": "video/mp4"})
        if request.method == "POST" and request.url.path == f"/v1/gallery/samples/{sid}/prefill":
            return httpx.Response(200, json=prefill)
        if request.method == "POST" and request.url.path == "/v1/gallery/remixes":
            return httpx.Response(201, json=draft)
        if request.method == "GET" and request.url.path == "/v1/gallery/remixes":
            return httpx.Response(200, json=[draft])
        if request.method == "GET" and request.url.path == f"/v1/gallery/remixes/{rid}":
            return httpx.Response(200, json=draft)
        if request.method == "PATCH" and request.url.path == f"/v1/gallery/remixes/{rid}":
            body = json.loads(request.content.decode())
            return httpx.Response(200, json={**draft, **body})
        if request.method == "POST" and request.url.path == f"/v1/gallery/remixes/{rid}/render":
            return httpx.Response(200, json=rendered)
        if request.method == "GET" and request.url.path == f"/v1/gallery/remixes/{rid}/video":
            return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42REMIX", headers={"Content-Type": "video/mp4"})
        if request.method == "GET" and request.url.path == f"/v1/gallery/remixes/{rid}/verify":
            return httpx.Response(200, json=rendered["verification"])
        if request.method == "DELETE" and request.url.path == f"/v1/gallery/remixes/{rid}":
            return httpx.Response(200, json={"remix_id": rid, "deleted": True})
        return httpx.Response(404, json={"detail": "not found"})

    c, http = _mock_client(handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        # list (human + --json)
        assert cli.main(["gallery", "list"]) == 0
        assert "stem-thermohaline-conveyor" in _out(console)
        capsys.readouterr()

        assert cli.main(["gallery", "list", "--category", "stem_explainer", "--template", "cinematic", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == [sample]

        # show (human + --json)
        assert cli.main(["gallery", "show", sid]) == 0
        assert "Deep Ocean Conveyor Belt" in _out(console)
        capsys.readouterr()

        assert cli.main(["gallery", "show", sid, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["sample_id"] == sid

        # poster
        poster_out = tmp_path / "poster.png"
        assert cli.main(["gallery", "poster", sid, "-o", str(poster_out), "--json"]) == 0
        poster_res = json.loads(capsys.readouterr().out)
        assert poster_res["sample_id"] == sid and poster_out.read_bytes().startswith(b"\x89PNG")

        # sample video
        svid_out = tmp_path / "sample.mp4"
        assert cli.main(["gallery", "video", sid, "-o", str(svid_out), "--json"]) == 0
        svid_res = json.loads(capsys.readouterr().out)
        assert svid_res["sample_id"] == sid and svid_out.read_bytes().endswith(b"SAMPLE")

        # use (prefill + --save-remix)
        assert (
            cli.main(
                [
                    "gallery",
                    "use",
                    sid,
                    "--topic",
                    "Tidal turbines",
                    "--template",
                    "minimal",
                    "--voice",
                    "af_sky",
                    "--json",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["template"] == "minimal"

        assert cli.main(["gallery", "use", sid, "--save-remix", "--title", "Ocean Remix", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["remix_id"] == rid

        # remix list / create / show / update
        assert cli.main(["gallery", "remix", "list", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == [draft]

        assert cli.main(["gallery", "remix", "create", sid, "--title", "Ocean Remix", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["remix_id"] == rid

        assert cli.main(["gallery", "remix", "show", rid, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["remix_id"] == rid

        assert cli.main(["gallery", "remix", "update", rid, "--title", "Renamed", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["title"] == "Renamed"

        # remix render (with immediate --out download) + download + verify
        rmx_out = tmp_path / "rendered.mp4"
        assert cli.main(["gallery", "remix", "render", rid, "-o", str(rmx_out), "--json"]) == 0
        ren_res = json.loads(capsys.readouterr().out)
        assert ren_res["status"] == "rendered" and rmx_out.read_bytes().endswith(b"REMIX")

        dl_out = tmp_path / "dl.mp4"
        assert cli.main(["gallery", "remix", "download", rid, "-o", str(dl_out), "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["remix_id"] == rid and dl_out.read_bytes().endswith(b"REMIX")

        assert cli.main(["gallery", "remix", "verify", rid, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["provenance"]["verified"] is True

        # remix delete (--yes + --json never prompts)
        assert cli.main(["gallery", "remix", "delete", rid, "--yes", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == {"remix_id": rid, "deleted": True}

    assert ("GET", "/v1/gallery/samples") in seen
    assert ("POST", f"/v1/gallery/samples/{sid}/prefill") in seen
    assert ("POST", f"/v1/gallery/remixes/{rid}/render") in seen
    assert ("DELETE", f"/v1/gallery/remixes/{rid}") in seen


def test_gallery_cli_error_exit_codes_and_whop_help(monkeypatch, capsys):
    def err_handler(request: httpx.Request) -> httpx.Response:
        if "422" in request.url.path:
            return httpx.Response(422, json={"detail": "unknown template"})
        if "401" in request.url.path:
            return httpx.Response(401, json={"detail": "unauthorized"})
        return httpx.Response(404, json={"detail": "remix draft not found"})

    c, http = _mock_client(err_handler)
    with http:
        monkeypatch.setattr(cli, "_client", lambda: c)

        # 404 -> EXIT_NOT_FOUND (4)
        rc = cli.main(["gallery", "remix", "show", "rmx_other_tenant", "--json"])
        assert rc == cli_output.EXIT_NOT_FOUND
        cap = capsys.readouterr()
        assert cap.out == ""
        assert json.loads(cap.err.strip().splitlines()[-1])["status"] == 404

        # 422 -> EXIT_VALIDATION (7)
        rc = cli.main(["gallery", "use", "422-sample", "--json"])
        assert rc == cli_output.EXIT_VALIDATION
        assert json.loads(capsys.readouterr().err.strip().splitlines()[-1])["status"] == 422

        # 401 -> EXIT_AUTH (3)
        rc = cli.main(["gallery", "show", "401-sample", "--json"])
        assert rc == cli_output.EXIT_AUTH
        assert json.loads(capsys.readouterr().err.strip().splitlines()[-1])["status"] == 401

        # Usage error when remix update has no fields -> EXIT_USAGE (2)
        rc = cli.main(["gallery", "remix", "update", "rmx_1", "--json"])
        assert rc == cli_output.EXIT_USAGE
        assert json.loads(capsys.readouterr().err.strip().splitlines()[-1])["code"] == "usage_error"

    # Whop-style help works cleanly with NO_COLOR
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["gallery", "--help"])
    assert exc.value.code == 0
    help_out = capsys.readouterr().out
    assert "video-studio gallery —" in help_out
    assert "remix" in help_out and "use" in help_out
