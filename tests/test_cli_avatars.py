"""Unit tests for `video-studio avatars` CLI commands (VS-10-004)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from video_studio import cli
from video_studio.client import Client

SCENE_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
CUSTOM_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def _patch_http(monkeypatch, handler, tmp_path: Path) -> list[tuple[str, str, bytes]]:
    seen: list[tuple[str, str, bytes]] = []

    def _wrapped(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.raw_path.decode("ascii"), request.content))
        return handler(request)

    transport = httpx.MockTransport(_wrapped)
    real_init = Client.__init__

    def _patched_init(self, cfg, http=None, **kwargs):
        if http is None:
            http = httpx.Client(
                base_url=cfg.url,
                headers={"Authorization": f"Bearer {cfg.api_key}"},
                transport=transport,
            )
        real_init(self, cfg, http=http, **kwargs)

    monkeypatch.setattr(Client, "__init__", _patched_init)
    monkeypatch.setenv("VS_API_URL", "https://api.example")
    monkeypatch.setenv("VS_API_KEY", "vs_test_key")
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", tmp_path / "config.json")
    return seen


def test_avatars_help_uses_whop_style(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["avatars", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "video-studio avatars" in out
    for sub in ("stock", "providers", "custom-create", "create", "render", "disclosure", "download"):
        assert sub in out


def test_avatars_stock_providers_and_provider_config_commands(monkeypatch, tmp_path: Path, capsys):
    def _handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/v1/avatars/stock":
            return httpx.Response(200, json=[{"id": "aria-studio", "name": "Aria", "license": "Apache-2.0"}])
        if p == "/v1/avatars/stock/aria-studio":
            return httpx.Response(200, json={"id": "aria-studio", "name": "Aria", "commercial_output_allowed": True})
        if p == "/v1/avatars/providers":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "native_lipsync",
                        "license": "Apache-2.0",
                        "commercial_output_allowed": True,
                        "configured": True,
                        "approved_for_live_calls": True,
                    }
                ],
            )
        if p == "/v1/avatars/providers/musetalk_http" and request.method == "PUT":
            return httpx.Response(
                200, json={"id": "musetalk_http", "configured": True, "approved_for_live_calls": True}
            )
        if p == "/v1/avatars/providers/musetalk_http" and request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404, json={"detail": "not found"})

    calls = _patch_http(monkeypatch, _handler, tmp_path)

    assert cli.main(["avatars", "stock", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == "aria-studio"

    assert cli.main(["avatars", "stock-show", "aria-studio", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["commercial_output_allowed"] is True

    assert cli.main(["avatars", "providers", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == "native_lipsync"

    assert (
        cli.main(
            [
                "avatars",
                "provider-set",
                "musetalk_http",
                "--base-url",
                "https://mt.example.com",
                "--api-key",
                "tok-1",
                "--approve-live",
                "--cost-per-minute",
                "0.25",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["approved_for_live_calls"] is True

    assert cli.main(["avatars", "provider-delete", "musetalk_http", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"deleted": True, "provider": "musetalk_http"}
    assert any(m == "PUT" and "/v1/avatars/providers/musetalk_http" in p for m, p, _ in calls)


def test_avatars_custom_and_scene_lifecycle_commands(monkeypatch, tmp_path: Path, capsys):
    portrait = tmp_path / "portrait.png"
    portrait.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    dl_out = tmp_path / "avatar_out.mp4"

    def _handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/v1/avatars/custom" and request.method == "POST":
            return httpx.Response(201, json={"id": CUSTOM_ID, "name": "Alex", "style_preset": "studio_neutral"})
        if p == "/v1/avatars/custom" and request.method == "GET":
            return httpx.Response(200, json=[{"id": CUSTOM_ID, "name": "Alex", "style_preset": "studio_neutral"}])
        if p == f"/v1/avatars/custom/{CUSTOM_ID}" and request.method == "GET":
            return httpx.Response(200, json={"id": CUSTOM_ID, "name": "Alex"})
        if p == f"/v1/avatars/custom/{CUSTOM_ID}" and request.method == "DELETE":
            return httpx.Response(204)
        if p == "/v1/avatars/scenes" and request.method == "POST":
            return httpx.Response(201, json={"id": SCENE_ID, "avatar_id": "aria-studio", "status": "draft"})
        if p == "/v1/avatars/scenes" and request.method == "GET":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": SCENE_ID,
                        "avatar_id": "aria-studio",
                        "title": "Intro",
                        "lipsync_provider": "native_lipsync",
                        "status": "draft",
                    }
                ],
            )
        if p == f"/v1/avatars/scenes/{SCENE_ID}" and request.method == "GET":
            return httpx.Response(200, json={"id": SCENE_ID, "title": "Intro"})
        if p == f"/v1/avatars/scenes/{SCENE_ID}" and request.method == "PATCH":
            return httpx.Response(200, json={"id": SCENE_ID, "title": "Intro v2"})
        if p == f"/v1/avatars/scenes/{SCENE_ID}/render":
            return httpx.Response(
                200, json={"scene": {"id": SCENE_ID, "status": "rendered"}, "artifacts": ["output.mp4"]}
            )
        if p == f"/v1/avatars/scenes/{SCENE_ID}/disclosure":
            return httpx.Response(
                200,
                json={"scene_id": SCENE_ID, "ai_generated": True, "disclosure": {"disclosed": True}, "provenance": {}},
            )
        if p == f"/v1/avatars/scenes/{SCENE_ID}/artifacts/output.mp4":
            return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42")
        if p == f"/v1/avatars/scenes/{SCENE_ID}" and request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404, json={"detail": "not found"})

    _patch_http(monkeypatch, _handler, tmp_path)

    rc = cli.main(
        [
            "avatars",
            "custom-create",
            "--name",
            "Alex",
            "--image",
            str(portrait),
            "--license-attestation",
            "Owned studio portrait for commercial use",
            "--subject-name",
            "Alex Rivera",
            "--attested-by",
            "Alex Rivera",
            "--attested-at",
            "2026-12-13T12:00:00Z",
            "--consent-scope",
            "Recorded consent for commercial AI avatar videos",
            "--json",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["id"] == CUSTOM_ID

    assert cli.main(["avatars", "custom-list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == CUSTOM_ID

    assert cli.main(["avatars", "custom-show", CUSTOM_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == CUSTOM_ID

    assert cli.main(["avatars", "custom-delete", CUSTOM_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["deleted"] is True

    assert (
        cli.main(
            [
                "avatars",
                "create",
                "--avatar",
                "aria-studio",
                "--title",
                "Intro",
                "--script",
                "Welcome to Video Studio.",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["id"] == SCENE_ID

    assert cli.main(["avatars", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["id"] == SCENE_ID

    assert cli.main(["avatars", "show", SCENE_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["title"] == "Intro"

    assert cli.main(["avatars", "update", SCENE_ID, "--title", "Intro v2", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["title"] == "Intro v2"

    assert cli.main(["avatars", "render", SCENE_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["scene"]["status"] == "rendered"

    assert cli.main(["avatars", "disclosure", SCENE_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ai_generated"] is True

    assert cli.main(["avatars", "download", SCENE_ID, "--file", "output.mp4", "-o", str(dl_out), "--json"]) == 0
    dl_doc = json.loads(capsys.readouterr().out)
    assert dl_doc["bytes"] == 12
    assert dl_out.read_bytes() == b"\x00\x00\x00\x18ftypmp42"

    assert cli.main(["avatars", "delete", SCENE_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["deleted"] is True


def test_avatars_cli_error_exit_codes(monkeypatch, tmp_path: Path, capsys):
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/render"):
            return httpx.Response(403, json={"detail": "external approval required"})
        if request.method == "POST":
            return httpx.Response(422, json={"detail": "non-commercial model prohibited"})
        return httpx.Response(404, json={"detail": "avatar scene not found"})

    _patch_http(monkeypatch, _handler, tmp_path)

    # 404 -> exit code 4
    assert cli.main(["avatars", "show", SCENE_ID, "--json"]) == 4
    capsys.readouterr()

    # 422 -> exit code 7
    assert (
        cli.main(
            [
                "avatars",
                "create",
                "--avatar",
                "aria-studio",
                "--title",
                "Bad",
                "--script",
                "Test script",
                "--provider",
                "wav2lip",
                "--json",
            ]
        )
        == 7
    )
    capsys.readouterr()

    # 403 -> exit code 3
    assert cli.main(["avatars", "render", SCENE_ID, "--json"]) == 3
    capsys.readouterr()

    # Missing portrait file -> non-zero exit
    rc = cli.main(
        [
            "avatars",
            "custom-create",
            "--name",
            "Missing",
            "--image",
            str(tmp_path / "missing.png"),
            "--license-attestation",
            "Owned commercial portrait",
            "--subject-name",
            "Alex Rivera",
            "--attested-by",
            "Alex Rivera",
            "--attested-at",
            "2026-12-13T12:00:00Z",
            "--consent-scope",
            "Recorded consent for commercial AI avatar videos",
            "--json",
        ]
    )
    assert rc != 0
