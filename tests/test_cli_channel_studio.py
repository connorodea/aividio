"""Unit tests for `video-studio channel-studio` CLI group (mocked HTTP, --json purity, error codes)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from video_studio import cli
from video_studio.client import Client, ClientConfig

CHAN_ID = "11111111-1111-4111-8111-111111111111"
EP_ID = "22222222-2222-4222-8222-222222222222"
BATCH_ID = "33333333-3333-4333-8333-333333333333"
FRAME_ID = "44444444-4444-4444-8444-444444444444"

SAMPLE_CHANNEL: dict[str, Any] = {
    "id": CHAN_ID,
    "slug": "animal-facts",
    "name": "Animal Facts",
    "niche": "animal facts",
    "narrator_voice": "af_bella",
    "aspect": "vertical",
}

SAMPLE_EPISODE: dict[str, Any] = {
    "id": EP_ID,
    "channel_id": CHAN_ID,
    "episode_number": 1,
    "topic": "Axolotl regeneration",
    "title": "Axolotl regeneration",
    "status": "awaiting_approval",
    "approval_status": "pending",
    "publish_authorized": False,
}

SAMPLE_BATCH: dict[str, Any] = {
    "id": BATCH_ID,
    "channel_id": CHAN_ID,
    "name": "Animal Facts batch",
    "topics": ["Tardigrade", "Mantis shrimp"],
    "episode_ids": [EP_ID],
    "episode_count": 1,
    "status": "completed",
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
    monkeypatch.setenv("VS_API_URL", "http://mock.test")
    monkeypatch.setenv("VS_API_KEY", "vs_test_key")


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    try:
        rc = cli.main(argv)
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 1
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_channel_studio_cli_commands_and_json_purity(monkeypatch, capsys, tmp_path: Path):
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        m, p = request.method, request.url.path
        if m == "POST" and p == "/v1/channel-studio/wizard/research-niches":
            return httpx.Response(200, json={"recommended_niche": "animal facts", "candidates": []})
        if m == "POST" and p == "/v1/channel-studio/wizard/style-frame":
            return httpx.Response(201, json={"style_frame_id": FRAME_ID, "sha256": "a" * 64})
        if m == "POST" and p == "/v1/channel-studio/wizard/voice-samples":
            return httpx.Response(
                201, json={"niche": "animal facts", "samples": [{"style": "calm"}, {"style": "playful"}]}
            )
        if m == "GET" and p == "/v1/channel-studio/channels":
            return httpx.Response(200, json=[SAMPLE_CHANNEL])
        if m == "POST" and p == "/v1/channel-studio/channels":
            return httpx.Response(201, json=SAMPLE_CHANNEL)
        if m == "GET" and p == f"/v1/channel-studio/channels/{CHAN_ID}":
            return httpx.Response(200, json=SAMPLE_CHANNEL)
        if m == "PATCH" and p == f"/v1/channel-studio/channels/{CHAN_ID}":
            return httpx.Response(200, json={**SAMPLE_CHANNEL, "name": "Animal Facts v2"})
        if m == "DELETE" and p == f"/v1/channel-studio/channels/{CHAN_ID}":
            return httpx.Response(200, json={"id": CHAN_ID, "deleted": True})
        if m == "POST" and p == f"/v1/channel-studio/channels/{CHAN_ID}/art":
            return httpx.Response(
                201, json={"channel_id": CHAN_ID, "profile": {"width": 800}, "banner": {"width": 2560}}
            )
        if m == "POST" and p == f"/v1/channel-studio/channels/{CHAN_ID}/episodes":
            return httpx.Response(201, json=SAMPLE_EPISODE)
        if m == "GET" and p == "/v1/channel-studio/episodes":
            return httpx.Response(200, json=[SAMPLE_EPISODE])
        if m == "GET" and p == f"/v1/channel-studio/episodes/{EP_ID}":
            return httpx.Response(200, json=SAMPLE_EPISODE)
        if m == "POST" and p == f"/v1/channel-studio/episodes/{EP_ID}/approve":
            return httpx.Response(200, json={**SAMPLE_EPISODE, "publish_authorized": True})
        if m == "POST" and p == f"/v1/channel-studio/episodes/{EP_ID}/reject":
            return httpx.Response(200, json={**SAMPLE_EPISODE, "approval_status": "rejected"})
        if m == "GET" and p == f"/v1/channel-studio/episodes/{EP_ID}/files/output.mp4":
            return httpx.Response(200, content=b"FAKE_MP4_BYTES")
        if m == "POST" and p == f"/v1/channel-studio/channels/{CHAN_ID}/batches":
            return httpx.Response(201, json={**SAMPLE_BATCH, "episodes": [SAMPLE_EPISODE]})
        if m == "GET" and p == "/v1/channel-studio/batches":
            return httpx.Response(200, json=[SAMPLE_BATCH])
        if m == "GET" and p == f"/v1/channel-studio/batches/{BATCH_ID}":
            return httpx.Response(200, json=SAMPLE_BATCH)
        if m == "POST" and p == f"/v1/channel-studio/episodes/{EP_ID}/packaging":
            return httpx.Response(201, json={"recommended_thumbnail_index": 1, "thumbnails": []})
        if m == "POST" and p == "/v1/channel-studio/thumbnails/legibility":
            return httpx.Response(200, json={"overall_score": 84.2, "passed": True})
        if m == "POST" and p == f"/v1/channel-studio/episodes/{EP_ID}/packaging/edit-region":
            return httpx.Response(200, json={"episode_id": EP_ID, "edit": {"outside_untouched": True}})
        return httpx.Response(404, json={"detail": "not found"})

    _install_mock_http(monkeypatch, handler)

    thumb_img = tmp_path / "thumb.png"
    thumb_img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    dl_out = tmp_path / "ep1.mp4"

    commands = [
        ["channel-studio", "wizard", "research", "animal facts", "stoic philosophy", "--json"],
        ["channel-studio", "wizard", "style-frame", "--niche", "animal facts", "--look", "3d animated", "--json"],
        ["channel-studio", "wizard", "voice-samples", "--niche", "animal facts", "--json"],
        ["channel-studio", "list", "--json"],
        [
            "channel-studio",
            "create",
            "--slug",
            "animal-facts",
            "--name",
            "Animal Facts",
            "--niche",
            "animal facts",
            "--json",
        ],
        ["channel-studio", "show", CHAN_ID, "--json"],
        ["channel-studio", "update", CHAN_ID, "--name", "Animal Facts v2", "--json"],
        ["channel-studio", "art", CHAN_ID, "--cast", "Axolotl,Frog", "--json"],
        ["channel-studio", "episode", "create", CHAN_ID, "--topic", "Axolotl", "--no-render", "--json"],
        ["channel-studio", "episode", "list", "--channel-id", CHAN_ID, "--json"],
        ["channel-studio", "episode", "show", EP_ID, "--json"],
        ["channel-studio", "episode", "approve", EP_ID, "--notes", "good", "--json"],
        ["channel-studio", "episode", "reject", EP_ID, "--notes", "redo", "--json"],
        ["channel-studio", "episode", "download", EP_ID, "output.mp4", "-o", str(dl_out), "--json"],
        ["channel-studio", "batch", "create", CHAN_ID, "--topics", "Tardigrade", "Shrimp", "--json"],
        ["channel-studio", "batch", "list", "--channel-id", CHAN_ID, "--json"],
        ["channel-studio", "batch", "show", BATCH_ID, "--json"],
        ["channel-studio", "packaging", "generate", EP_ID, "--json"],
        ["channel-studio", "packaging", "legibility", str(thumb_img), "--text", "WOW", "--json"],
        [
            "channel-studio",
            "packaging",
            "edit-region",
            EP_ID,
            "--thumbnail-index",
            "1",
            "--instruction",
            "brighten leg",
            "--region",
            "bottom_right",
            "--json",
        ],
        ["channel-studio", "delete", CHAN_ID, "--yes", "--json"],
    ]

    for argv in commands:
        rc, out, err = _run(argv, capsys)
        assert rc == 0, f"argv={argv} rc={rc} err={err}"
        parsed = json.loads(out)
        assert isinstance(parsed, (dict, list)), f"expected JSON doc for {argv}"

    assert dl_out.read_bytes() == b"FAKE_MP4_BYTES"
    assert len(seen) == len(commands)


def test_channel_studio_cli_error_returns_nonzero(monkeypatch, capsys):
    _install_mock_http(monkeypatch, lambda req: httpx.Response(404, json={"detail": "channel not found"}))
    rc, out, err = _run(["channel-studio", "show", CHAN_ID, "--json"], capsys)
    assert rc != 0
    assert out == ""
    assert "not found" in err.lower()
