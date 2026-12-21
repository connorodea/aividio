"""Unit tests for `video-studio public-tools` CLI group (mocked HTTP, --json purity,
anonymous usage without API key, non-TTY safety, and semantic error exit codes)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig

ARTIFACT_ID = "pta_abcdef0123456789"

SAMPLE_ARTIFACT: dict[str, Any] = {
    "artifact_id": ARTIFACT_ID,
    "tenant_id": "tenant-1",
    "tool_kind": "script",
    "title": "Ocean Tides Script",
    "payload": {"formatted_script": "[visual: ocean]\nLook closely."},
    "created_at": "2026-12-13T00:00:00Z",
}


def _install_mock_http(monkeypatch: pytest.MonkeyPatch, handler, *, with_key: bool = True) -> None:
    real_init = Client.__init__
    transport = httpx.MockTransport(handler)

    def _patched_init(self, cfg: ClientConfig, http=None, **kwargs):
        if http is None:
            headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
            http = httpx.Client(base_url=cfg.url, headers=headers, transport=transport)
        real_init(self, cfg, http=http, **kwargs)

    monkeypatch.setattr(Client, "__init__", _patched_init)
    monkeypatch.setenv("VS_API_URL", "http://test.local")
    if with_key:
        monkeypatch.setenv("VS_API_KEY", "vs_test_key")
    else:
        monkeypatch.delenv("VS_API_KEY", raising=False)
        monkeypatch.setattr("video_studio.client.CONFIG_PATH", Path("/nonexistent/vs-config.json"))


def test_public_tools_cli_all_commands_json_and_http_contracts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        params = dict(req.url.params)
        body: Any = json.loads(req.content.decode("utf-8")) if req.content else None
        calls.append((req.method, path, {"params": params, "body": body}))

        if req.method == "GET" and path == "/v1/public-tools":
            return httpx.Response(
                200,
                json={
                    "auth_required": False,
                    "offline_fallback_enabled": True,
                    "platform_video_downloaders_allowed": False,
                    "tools": [
                        {
                            "slug": "script-generator",
                            "tool_kind": "script",
                            "page_path": "/tools/script-generator",
                            "api_path": "/v1/public-tools/script",
                            "rate_limit": {"capacity": 15, "refill_per_s": 0.25},
                        }
                    ],
                },
            )
        if req.method == "POST" and path == "/v1/public-tools/script":
            return httpx.Response(
                200,
                json={
                    "tool": "script_generator",
                    "mode": "offline_fallback",
                    "topic": body["topic"],
                    "template": "cinematic",
                    "estimated_duration_s": 42.0,
                    "word_count": 100,
                    "scenes": [
                        {"scene_index": 0, "role": "hook", "spoken_text": "Look.", "visual_cue": "[visual: sea]"}
                    ],
                    "formatted_script": "[visual: sea]\nLook.",
                },
            )
        if req.method == "POST" and path == "/v1/public-tools/hooks":
            return httpx.Response(
                200,
                json={
                    "tool": "hook_generator",
                    "mode": "offline_fallback",
                    "topic": body["topic"],
                    "count": body["count"],
                    "hooks": [
                        {
                            "index": 1,
                            "angle": "curiosity_gap",
                            "hook_text": "Nobody notices how tides work.",
                            "estimated_spoken_s": 1.8,
                        }
                    ],
                },
            )
        if req.method == "POST" and path == "/v1/public-tools/safe-zone/check":
            return httpx.Response(
                200,
                json={
                    "tool": "safe_zone_checker",
                    "all_platforms_safe": True,
                    "platforms": {
                        "tiktok": {
                            "platform": "tiktok",
                            "safe": True,
                            "occluded_ratio": 0.0,
                            "image_danger_energy_ratio": 0.0,
                            "encroached_zones": [],
                        }
                    },
                },
            )
        if req.method == "POST" and path == "/v1/public-tools/safe-zone/guide.png":
            return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nGUIDE", headers={"content-type": "image/png"})
        if req.method == "POST" and path == "/v1/public-tools/subtitles/convert":
            return httpx.Response(
                200,
                json={
                    "tool": "subtitle_converter",
                    "source_format": "srt",
                    "target_format": body["target_format"],
                    "cue_count": 1,
                    "duration_ms": 2000,
                    "content": "WEBVTT\n\n1\n00:00:00.000 --> 00:00:02.000\nHello\n",
                },
            )
        if req.method == "POST" and path == "/v1/public-tools/artifacts":
            return httpx.Response(201, json={**SAMPLE_ARTIFACT, "title": body["title"], "tool_kind": body["tool_kind"]})
        if req.method == "GET" and path == "/v1/public-tools/artifacts":
            return httpx.Response(200, json=[SAMPLE_ARTIFACT])
        if req.method == "GET" and path == f"/v1/public-tools/artifacts/{ARTIFACT_ID}":
            return httpx.Response(200, json=SAMPLE_ARTIFACT)
        if req.method == "DELETE" and path == f"/v1/public-tools/artifacts/{ARTIFACT_ID}":
            return httpx.Response(200, json={"artifact_id": ARTIFACT_ID, "deleted": True})
        return httpx.Response(404, json={"detail": "not found"})

    _install_mock_http(monkeypatch, handler)

    frame = tmp_path / "frame.png"
    frame.write_bytes(b"\x89PNG\r\n\x1a\nFRAME")
    boxes_file = tmp_path / "boxes.json"
    boxes_file.write_text(
        json.dumps([{"label": "cta", "x": 100, "y": 500, "width": 500, "height": 120}]), encoding="utf-8"
    )
    srt_file = tmp_path / "in.srt"
    srt_file.write_text("1\n00:00:00,000 --> 00:00:02,000\nHello\n", encoding="utf-8")
    vtt_out = tmp_path / "out.vtt"
    guide_out = tmp_path / "guide.png"
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps({"formatted_script": "Hi"}), encoding="utf-8")

    # catalog
    assert cli.main(["public-tools", "catalog", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["auth_required"] is False

    # script with --save
    assert (
        cli.main(
            [
                "public-tools",
                "script",
                "How tides work",
                "--duration",
                "60",
                "--tone",
                "cinematic",
                "--save",
                "Tides Draft",
                "--json",
            ]
        )
        == 0
    )
    script_out = json.loads(capsys.readouterr().out)
    assert script_out["mode"] == "offline_fallback"
    assert script_out["saved_artifact"]["title"] == "Tides Draft"

    # hooks with repeatable --angle and --save
    assert (
        cli.main(
            [
                "public-tools",
                "hooks",
                "How tides work",
                "--count",
                "3",
                "--angle",
                "curiosity_gap",
                "--angle",
                "contrarian",
                "--save",
                "Tide Hooks",
                "--json",
            ]
        )
        == 0
    )
    hooks_out = json.loads(capsys.readouterr().out)
    assert hooks_out["count"] == 3
    assert hooks_out["saved_artifact"]["tool_kind"] == "hooks"

    # safe-zone with --box, --boxes-file, --image, --guide-out, --save
    assert (
        cli.main(
            [
                "public-tools",
                "safe-zone",
                "--box",
                "caption:96:980:760:180",
                "--boxes-file",
                str(boxes_file),
                "--image",
                str(frame),
                "--platform",
                "tiktok",
                "--guide-out",
                str(guide_out),
                "--save",
                "Safe Check",
                "--json",
            ]
        )
        == 0
    )
    sz_out = json.loads(capsys.readouterr().out)
    assert sz_out["all_platforms_safe"] is True
    assert sz_out["guide"]["bytes"] > 0
    assert guide_out.read_bytes().startswith(b"\x89PNG")

    # safe-zone-guide standalone
    guide2 = tmp_path / "guide2.png"
    assert cli.main(["public-tools", "safe-zone-guide", "-o", str(guide2), "--box", "96:980:760:180", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["path"] == str(guide2)
    assert guide2.is_file()

    # subtitles with file, -o, --save
    assert (
        cli.main(
            [
                "public-tools",
                "subtitles",
                str(srt_file),
                "--to",
                "vtt",
                "-o",
                str(vtt_out),
                "--save",
                "Converted VTT",
                "--json",
            ]
        )
        == 0
    )
    sub_out = json.loads(capsys.readouterr().out)
    assert sub_out["target_format"] == "vtt"
    assert vtt_out.read_text(encoding="utf-8").startswith("WEBVTT")

    # artifacts list, show, save, delete
    assert cli.main(["public-tools", "artifacts", "list", "--kind", "script", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["artifact_id"] == ARTIFACT_ID

    assert cli.main(["public-tools", "artifacts", "show", ARTIFACT_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["artifact_id"] == ARTIFACT_ID

    assert (
        cli.main(
            [
                "public-tools",
                "artifacts",
                "save",
                "--kind",
                "script",
                "--title",
                "Manual Save",
                "--payload-file",
                str(payload_file),
                "--artifact-id",
                ARTIFACT_ID,
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["title"] == "Manual Save"

    assert cli.main(["public-tools", "artifacts", "delete", ARTIFACT_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"artifact_id": ARTIFACT_ID, "deleted": True}


def test_public_tools_cli_works_anonymously_without_api_key(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    seen_auth: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_auth.append(req.headers.get("authorization"))
        if req.url.path == "/v1/public-tools/script":
            return httpx.Response(200, json={"mode": "offline_fallback", "formatted_script": "Hi", "scenes": []})
        return httpx.Response(404, json={"detail": "not found"})

    _install_mock_http(monkeypatch, handler, with_key=False)
    assert cli.main(["public-tools", "script", "How tides work", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "offline_fallback"
    assert seen_auth == [None]


def test_public_tools_cli_error_exit_codes_and_usage_validation(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/public-tools/script":
            return httpx.Response(429, json={"detail": "rate limit exceeded"}, headers={"Retry-After": "12"})
        if req.url.path == "/v1/public-tools/hooks":
            return httpx.Response(422, json={"detail": "prohibited platform URL"})
        if req.url.path.startswith("/v1/public-tools/artifacts/"):
            return httpx.Response(404, json={"detail": "tool artifact not found"})
        return httpx.Response(500, json={"detail": "boom"})

    _install_mock_http(monkeypatch, handler)

    def _last_err_json() -> dict[str, Any]:
        lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]
        return json.loads(lines[-1])

    # 429 -> EXIT_RATE_LIMITED (6)
    rc_429 = cli.main(["public-tools", "script", "Ocean tides", "--json"])
    assert rc_429 == cli_output.EXIT_RATE_LIMITED
    err_429 = _last_err_json()
    assert err_429["status"] == 429 and err_429["retryable"] is True

    # 422 -> EXIT_VALIDATION (7)
    rc_422 = cli.main(["public-tools", "hooks", "https://youtube.com/watch?v=abc", "--json"])
    assert rc_422 == cli_output.EXIT_VALIDATION
    assert _last_err_json()["status"] == 422

    # 404 -> EXIT_NOT_FOUND (4)
    rc_404 = cli.main(["public-tools", "artifacts", "show", "pta_missing", "--json"])
    assert rc_404 == cli_output.EXIT_NOT_FOUND
    assert _last_err_json()["status"] == 404

    # Local usage errors -> EXIT_USAGE (2)
    assert cli.main(["public-tools", "safe-zone", "--json"]) == cli_output.EXIT_USAGE
    capsys.readouterr()
    assert cli.main(["public-tools", "safe-zone", "--box", "bad-spec", "--json"]) == cli_output.EXIT_USAGE
    capsys.readouterr()
    assert cli.main(["public-tools", "subtitles", "--to", "vtt", "--json"]) == cli_output.EXIT_USAGE
    capsys.readouterr()
