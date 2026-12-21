"""CLI & HTTP client tests for `video-studio visual-styles` and style/tier flags (VS-08-012)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from rich.console import Console

from video_studio import cli
from video_studio.client import Client, ClientConfig

STYLE_ID = str(uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"))
JOB_ID = str(uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"))
DRAFT_ID = str(uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc"))


def _catalog_payload() -> dict[str, Any]:
    return {
        "default_quality_tier": "standard",
        "fal_max_usd_per_job": 0.25,
        "styles": [
            {
                "id": None,
                "slug": "anime",
                "name": "Anime",
                "description": "Vibrant Japanese anime illustration",
                "prompt_suffix": "anime key visual illustration",
                "negative_prompt": "photorealistic",
                "default_quality_tier": None,
                "origin": "builtin",
                "created_at": None,
                "updated_at": None,
            },
            {
                "id": STYLE_ID,
                "slug": "studio-noir",
                "name": "Studio Noir",
                "description": "Monochrome ink",
                "prompt_suffix": "high contrast noir ink",
                "negative_prompt": "pastel",
                "default_quality_tier": "high",
                "origin": "tenant",
                "created_at": "2026-12-13T00:00:00Z",
                "updated_at": "2026-12-13T00:00:00Z",
            },
        ],
        "tiers": [
            {
                "id": "standard",
                "name": "Standard",
                "description": "Fast economical models",
                "image_model": "fal-ai/flux/schnell",
                "video_model": "fal-ai/ltx-video",
                "image_price_per_megapixel_usd": 0.003,
                "video_price_usd": 0.02,
                "max_usd_per_job": 0.25,
                "allowed_on_plan": True,
            },
            {
                "id": "high",
                "name": "High",
                "description": "Higher fidelity",
                "image_model": "fal-ai/flux/dev",
                "video_model": "fal-ai/ltx-video-13b-distilled",
                "image_price_per_megapixel_usd": None,
                "video_price_usd": None,
                "max_usd_per_job": 0.25,
                "allowed_on_plan": True,
            },
            {
                "id": "ultra",
                "name": "Ultra",
                "description": "Flagship models",
                "image_model": "fal-ai/flux-pro/v1.1",
                "video_model": "fal-ai/kling-video/v1.6/standard/text-to-video",
                "image_price_per_megapixel_usd": None,
                "video_price_usd": None,
                "max_usd_per_job": 0.25,
                "allowed_on_plan": False,
            },
        ],
    }


def _custom_style(name: str = "Studio Noir", prompt_suffix: str = "high contrast noir ink") -> dict[str, Any]:
    return {
        "id": STYLE_ID,
        "slug": "studio-noir",
        "name": name,
        "description": "Monochrome ink",
        "prompt_suffix": prompt_suffix,
        "negative_prompt": "pastel",
        "default_quality_tier": "high",
        "origin": "tenant",
        "created_at": "2026-12-13T00:00:00Z",
        "updated_at": "2026-12-13T00:00:00Z",
    }


def _mock_client(handler) -> Client:
    http = httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(handler))
    return Client(ClientConfig("http://api.test", "test-key"), http=http)


def _run_cli(monkeypatch, capsys, client: Client, argv: list[str]) -> tuple[int, str, str]:
    monkeypatch.setattr(cli, "_client", lambda: client)
    monkeypatch.setattr(cli, "_console", lambda: Console(no_color=True, width=120))
    rc = cli.main(argv)
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_cli_visual_styles_all_subcommands_json_and_human(monkeypatch, capsys) -> None:
    seen: list[tuple[str, str, dict | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        seen.append((req.method, str(req.url.raw_path.decode()), body))
        if req.method == "GET" and req.url.path == "/v1/visual-styles":
            return httpx.Response(200, json=_catalog_payload())
        if req.method == "GET" and req.url.path == f"/v1/visual-styles/{STYLE_ID}":
            return httpx.Response(200, json=_custom_style())
        if req.method == "POST" and req.url.path == "/v1/visual-styles":
            return httpx.Response(201, json=_custom_style())
        if req.method == "PATCH" and req.url.path == "/v1/visual-styles/studio-noir":
            return httpx.Response(200, json=_custom_style(prompt_suffix="chiaroscuro noir cinema"))
        if req.method == "DELETE" and req.url.path == f"/v1/visual-styles/{STYLE_ID}":
            return httpx.Response(200, json=_custom_style())
        return httpx.Response(404, json={"detail": "visual style not found", "error": {"code": "not_found"}})

    client = _mock_client(handler)

    # list (--json and human)
    rc, out, err = _run_cli(monkeypatch, capsys, client, ["visual-styles", "list", "--origin", "tenant", "--json"])
    assert rc == 0, err
    assert json.loads(out)["default_quality_tier"] == "standard"
    assert seen[-1][:2] == ("GET", "/v1/visual-styles?origin=tenant")

    rc, out, err = _run_cli(monkeypatch, capsys, client, ["visual-styles"])
    assert rc == 0, err
    assert "studio-noir" in out and "fal-ai/flux/dev" in out

    # tiers (--json and human)
    rc, out, err = _run_cli(monkeypatch, capsys, client, ["visual-styles", "tiers", "--json"])
    assert rc == 0, err
    assert [t["id"] for t in json.loads(out)] == ["standard", "high", "ultra"]

    # show (--json)
    rc, out, err = _run_cli(monkeypatch, capsys, client, ["visual-styles", "show", STYLE_ID, "--json"])
    assert rc == 0, err
    assert json.loads(out)["slug"] == "studio-noir"

    # create (--json)
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        client,
        [
            "visual-styles",
            "create",
            "studio-noir",
            "--name",
            "Studio Noir",
            "--prompt-suffix",
            "high contrast noir ink",
            "--negative-prompt",
            "pastel",
            "--default-quality-tier",
            "high",
            "--json",
        ],
    )
    assert rc == 0, err
    assert json.loads(out)["id"] == STYLE_ID
    assert seen[-1][2]["default_quality_tier"] == "high"

    # update (--json)
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        client,
        [
            "visual-styles",
            "update",
            "studio-noir",
            "--prompt-suffix",
            "chiaroscuro noir cinema",
            "--clear-negative-prompt",
            "--json",
        ],
    )
    assert rc == 0, err
    assert json.loads(out)["prompt_suffix"] == "chiaroscuro noir cinema"
    assert seen[-1][2] == {"prompt_suffix": "chiaroscuro noir cinema", "negative_prompt": None}

    # delete with --yes (--json)
    rc, out, err = _run_cli(monkeypatch, capsys, client, ["visual-styles", "delete", STYLE_ID, "--yes", "--json"])
    assert rc == 0, err
    assert json.loads(out)["id"] == STYLE_ID


def test_cli_visual_styles_negative_errors_and_non_tty_safety(monkeypatch, capsys) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={
                "detail": "visual style not found",
                "error": {"code": "not_found", "message": "visual style not found", "status": 404, "retryable": False},
            },
        )

    client = _mock_client(handler)

    # 404 returns semantic exit code 4 and structured JSON error on stderr
    rc, out, err = _run_cli(monkeypatch, capsys, client, ["visual-styles", "show", STYLE_ID, "--json"])
    assert rc == 4
    assert out == ""
    err_obj = json.loads(err.strip().splitlines()[-1])
    assert err_obj["status"] == 404

    # update with no fields fails non-zero
    rc, out, err = _run_cli(monkeypatch, capsys, client, ["visual-styles", "update", "studio-noir", "--json"])
    assert rc != 0 and out == ""
    assert "nothing to update" in err

    # delete without --yes in --no-input mode refuses without prompting
    rc, out, err = _run_cli(monkeypatch, capsys, client, ["visual-styles", "delete", STYLE_ID, "--no-input", "--json"])
    assert rc != 0 and out == ""


def test_cli_make_estimate_batch_drafts_and_presets_forward_visual_style_and_tier(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    recorded: list[tuple[str, str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        payload = json.loads(req.content) if req.content else {}
        recorded.append((req.method, req.url.path, payload))
        if req.url.path == "/v1/jobs":
            return httpx.Response(
                202,
                json={
                    "id": JOB_ID,
                    "topic": payload["topic"],
                    "template": "bold",
                    "status": "queued",
                    "options": payload,
                },
            )
        if req.url.path == "/v1/jobs/estimate":
            return httpx.Response(
                200,
                json={
                    "resolved": {
                        "kind": "topic",
                        "template": "bold",
                        "pipeline": "legacy",
                        "visuals": "ai",
                        "visual_style": payload.get("visual_style"),
                        "quality_tier": payload.get("quality_tier"),
                    },
                    "quota": {
                        "plan": "pro",
                        "allowed": True,
                        "reason": None,
                        "retry_after_s": None,
                        "render_seconds_used": 0,
                        "monthly_render_seconds": 6000,
                        "render_seconds_remaining": 6000,
                        "jobs_running": 0,
                        "max_concurrent_jobs": 3,
                        "max_video_seconds": 180,
                    },
                    "duration": {"expected_seconds": 30.0, "scenes": 3, "basis": "script"},
                    "cost": {"estimated_usd": 0.05, "max_usd": 0.25, "reason": None, "breakdown": {}},
                },
            )
        if req.url.path == "/v1/batches":
            return httpx.Response(
                202,
                json={
                    "id": str(uuid.uuid4()),
                    "name": payload["name"],
                    "template": "bold",
                    "counts": {"queued": 1, "succeeded": 0, "failed": 0, "running": 0, "cancelled": 0},
                    "progress": 0.0,
                    "jobs": [{"id": JOB_ID, "status": "queued", "options": payload}],
                },
            )
        if req.url.path == f"/v1/drafts/{DRAFT_ID}/render":
            return httpx.Response(202, json={"id": JOB_ID, "status": "queued", "options": payload})
        if req.url.path == "/v1/presets":
            return httpx.Response(
                201,
                json={"id": STYLE_ID, "kind": "preset", "name": payload["name"], "config": payload["config"]},
            )
        raise AssertionError(f"unexpected {req.method} {req.url}")

    client = _mock_client(handler)

    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        client,
        [
            "make",
            "How tides work",
            "--visuals",
            "ai",
            "--visual-style",
            "anime",
            "--quality-tier",
            "high",
            "--no-wait",
            "--json",
        ],
    )
    assert rc == 0, err
    assert recorded[-1][2]["visual_style"] == "anime"
    assert recorded[-1][2]["quality_tier"] == "high"

    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        client,
        [
            "estimate",
            "How tides work",
            "--visuals",
            "ai",
            "--visual-style",
            "watercolor",
            "--quality-tier",
            "ultra",
            "--json",
        ],
    )
    assert rc == 0, err
    assert recorded[-1][2]["visual_style"] == "watercolor"
    assert recorded[-1][2]["quality_tier"] == "ultra"

    topics_file = tmp_path / "topics.txt"
    topics_file.write_text("How tides work\n")
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        client,
        ["batch", str(topics_file), "--visual-style", "claymation", "--quality-tier", "high", "--no-wait", "--json"],
    )
    assert rc == 0, err
    assert recorded[-1][2]["visual_style"] == "claymation"
    assert recorded[-1][2]["quality_tier"] == "high"

    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        client,
        ["drafts", "render", DRAFT_ID, "--visual-style", "cinematic", "--quality-tier", "ultra", "--json"],
    )
    assert rc == 0, err
    assert recorded[-1][2]["visual_style"] == "cinematic"
    assert recorded[-1][2]["quality_tier"] == "ultra"

    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        client,
        ["presets", "create", "Anime Preset", "--visual-style", "anime", "--quality-tier", "high", "--json"],
    )
    assert rc == 0, err
    assert recorded[-1][2]["config"]["visual_style"] == "anime"
    assert recorded[-1][2]["config"]["quality_tier"] == "high"


def test_cli_visual_styles_whop_help(monkeypatch, capsys) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as exc:
        cli.main(["visual-styles", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "video-studio visual-styles —" in out
    assert "Commands:" in out
    assert "Global Options:" in out
    for sub in ("create", "delete", "list", "show", "tiers", "update"):
        assert f"  {sub}" in out
