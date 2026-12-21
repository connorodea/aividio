"""Unit tests for `video-studio brand-kits` CLI group (mocked HTTP, --json purity, non-TTY safety, error exits)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig

KIT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"

SAMPLE_KIT: dict[str, Any] = {
    "id": KIT_ID,
    "name": "Acme Tech",
    "slug": "acme-tech",
    "is_default": True,
    "logo": {
        "asset_id": "brand_logo_1234567890ab",
        "canonical_ext": ".png",
        "sha256": "a" * 64,
        "size_bytes": 1200,
        "width": 216,
        "height": 216,
        "has_alpha": True,
        "position": "top-right",
        "opacity": 0.85,
        "scale_width_ratio": 0.18,
        "margin_px": 48,
    },
    "colors": {
        "primary_text_color": "#00F5D4",
        "stroke_color": "#050816",
        "box_color": "#0B132BD0",
        "highlight_color": "#FFE14D",
        "font_size": 74,
        "stroke_width": 6,
        "y_ratio": 0.72,
    },
    "font": {
        "font_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        "family": "DejaVu Sans",
        "format": "ttf",
        "sha256": "b" * 64,
        "size_bytes": 4096,
    },
    "intro_clip": {
        "asset_id": "brand_intro_1234567890ab",
        "canonical_ext": ".mp4",
        "container": "mov",
        "sha256": "c" * 64,
        "size_bytes": 50000,
        "duration_ms": 1500,
        "width": 1080,
        "height": 1920,
        "has_audio": True,
        "video_codec": "h264",
        "audio_codec": "aac",
    },
    "outro_clip": {
        "asset_id": "brand_outro_1234567890ab",
        "canonical_ext": ".mp4",
        "container": "mov",
        "sha256": "d" * 64,
        "size_bytes": 48000,
        "duration_ms": 1500,
        "width": 1080,
        "height": 1920,
        "has_audio": False,
        "video_codec": "h264",
        "audio_codec": None,
    },
    "created_at": "2026-12-13T00:00:00Z",
    "updated_at": "2026-12-13T00:00:00Z",
}


def _install_mock_http(monkeypatch: pytest.MonkeyPatch, handler):
    real_init = Client.__init__
    transport = httpx.MockTransport(handler)

    def _patched_init(self, cfg: ClientConfig, http=None, **kwargs):
        if http is None:
            http = httpx.Client(
                base_url=cfg.url,
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                transport=transport,
            )
        real_init(self, cfg, http=http, **kwargs)

    monkeypatch.setattr(Client, "__init__", _patched_init)
    monkeypatch.setenv("VS_API_URL", "http://test.local")
    monkeypatch.setenv("VS_API_KEY", "vs_test_key")


def test_brand_kits_cli_all_commands_json_and_http_contracts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        params = dict(req.url.params)
        body: Any = None
        if req.content and req.headers.get("content-type", "").startswith("application/json"):
            body = json.loads(req.content.decode("utf-8"))
        elif req.content:
            body = {"bytes_len": len(req.content)}
        calls.append((req.method, path, {"params": params, "body": body}))

        if req.method == "GET" and path == "/v1/brand-kits":
            return httpx.Response(200, json=[SAMPLE_KIT])
        if req.method == "GET" and path == "/v1/brand-kits/default":
            return httpx.Response(200, json=SAMPLE_KIT)
        if req.method == "GET" and path == f"/v1/brand-kits/{KIT_ID}":
            return httpx.Response(200, json=SAMPLE_KIT)
        if req.method == "POST" and path == "/v1/brand-kits":
            return httpx.Response(201, json=SAMPLE_KIT)
        if req.method == "PATCH" and path == f"/v1/brand-kits/{KIT_ID}":
            return httpx.Response(200, json=SAMPLE_KIT)
        if req.method == "PUT" and path.startswith(f"/v1/brand-kits/{KIT_ID}/"):
            return httpx.Response(200, json=SAMPLE_KIT)
        if req.method == "DELETE" and path == f"/v1/brand-kits/{KIT_ID}":
            return httpx.Response(200, json={"deleted": KIT_ID})
        return httpx.Response(404, json={"detail": "not found"})

    _install_mock_http(monkeypatch, handler)

    logo = tmp_path / "logo.png"
    font = tmp_path / "brand.ttf"
    intro = tmp_path / "intro.mp4"
    outro = tmp_path / "outro.mp4"
    for f, content in ((logo, b"PNGDATA"), (font, b"TTFDATA"), (intro, b"MP4INTRO"), (outro, b"MP4OUTRO")):
        f.write_bytes(content)

    # list
    assert cli.main(["brand-kits", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == KIT_ID

    # default
    assert cli.main(["brand-kits", "default", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == KIT_ID

    # show <id> and show default
    assert cli.main(["brand-kits", "show", KIT_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == KIT_ID
    assert cli.main(["brand-kits", "show", "default", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == KIT_ID

    # create with colors + chained logo/font/intro/outro uploads
    calls.clear()
    assert (
        cli.main(
            [
                "brand-kits",
                "create",
                "Acme Tech",
                "--slug",
                "acme-tech",
                "--default",
                "--primary-color",
                "#00F5D4",
                "--stroke-color",
                "#050816",
                "--box-color",
                "#0B132BD0",
                "--highlight-color",
                "#FFE14D",
                "--font-size",
                "74",
                "--stroke-width",
                "6",
                "--y-ratio",
                "0.72",
                "--logo",
                str(logo),
                "--logo-position",
                "bottom-right",
                "--logo-opacity",
                "0.75",
                "--logo-scale",
                "0.22",
                "--logo-margin",
                "32",
                "--font",
                str(font),
                "--intro",
                str(intro),
                "--outro",
                str(outro),
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["id"] == KIT_ID
    assert [(m, p) for m, p, _ in calls] == [
        ("POST", "/v1/brand-kits"),
        ("PUT", f"/v1/brand-kits/{KIT_ID}/logo"),
        ("PUT", f"/v1/brand-kits/{KIT_ID}/font"),
        ("PUT", f"/v1/brand-kits/{KIT_ID}/intro"),
        ("PUT", f"/v1/brand-kits/{KIT_ID}/outro"),
    ]
    assert calls[0][2]["body"]["colors"]["primary_text_color"] == "#00F5D4"
    assert calls[1][2]["params"]["position"] == "bottom-right"
    assert calls[1][2]["params"]["opacity"] == "0.75"

    # update
    calls.clear()
    assert (
        cli.main(
            [
                "brand-kits",
                "update",
                KIT_ID,
                "--name",
                "Acme v2",
                "--no-default",
                "--no-box",
                "--logo-position",
                "top-left",
                "--logo-opacity",
                "0.6",
                "--clear-outro",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["id"] == KIT_ID
    patch_body = calls[0][2]["body"]
    assert patch_body["name"] == "Acme v2"
    assert patch_body["is_default"] is False
    assert patch_body["colors"] == {"box_color": None}
    assert patch_body["logo_position"] == "top-left"
    assert patch_body["clear_outro"] is True

    # set-logo, set-font, set-intro, set-outro
    assert cli.main(["brand-kits", "set-logo", KIT_ID, str(logo), "--position", "top-center", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == KIT_ID
    assert cli.main(["brand-kits", "set-font", KIT_ID, str(font), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == KIT_ID
    assert cli.main(["brand-kits", "set-intro", KIT_ID, str(intro), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == KIT_ID
    assert cli.main(["brand-kits", "set-outro", KIT_ID, str(outro), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == KIT_ID

    # delete --yes
    assert cli.main(["brand-kits", "delete", KIT_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"deleted": KIT_ID}


def test_brand_kits_cli_error_exit_codes_and_help(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "brand kit not found"})

    _install_mock_http(monkeypatch, handler)

    # 404 -> EXIT_NOT_FOUND (4) with JSON error on stderr and empty stdout
    rc = cli.main(["brand-kits", "show", KIT_ID, "--json"])
    assert rc == cli_output.EXIT_NOT_FOUND
    captured = capsys.readouterr()
    assert captured.out == ""
    err_lines = [line for line in captured.err.splitlines() if line.strip()]
    err_doc = json.loads(err_lines[-1])
    assert err_doc["status"] == 404

    # update with no flags -> non-zero error
    rc_empty = cli.main(["brand-kits", "update", KIT_ID, "--json"])
    assert rc_empty != 0
    capsys.readouterr()

    # missing local file -> non-zero error
    rc_missing = cli.main(["brand-kits", "set-logo", KIT_ID, "/nonexistent/logo.png", "--json"])
    assert rc_missing != 0
    capsys.readouterr()

    # Whop-style help works cleanly with NO_COLOR
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["brand-kits", "--help"])
    assert exc.value.code == 0
    help_out = capsys.readouterr().out
    assert "video-studio brand-kits" in help_out
    assert "set-logo" in help_out
    assert "set-intro" in help_out
    assert "set-outro" in help_out
