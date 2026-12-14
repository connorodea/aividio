"""Tests for Aividio carry-over channel presets (default, podcastclippings, spiritrising)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

import video_studio.api  # noqa: F401
from video_studio.brand_kit import brand_kit_root, get_brand_kit
from video_studio.channel_presets import (
    CHANNEL_PRESETS,
    ChannelPresetError,
    get_channel_preset,
    import_channel_preset_brand_kit,
    list_channel_presets,
    load_legacy_channel_yaml_file,
    parse_legacy_channel_yaml,
)
from video_studio.config import get_settings


def test_builtin_channel_presets_are_paused_unbound_and_secret_free() -> None:
    presets = list_channel_presets()
    assert [p.key for p in presets] == ["default", "podcastclippings", "spiritrising"]
    assert set(CHANNEL_PRESETS) == {"default", "podcastclippings", "spiritrising"}

    for preset in presets:
        assert preset.paused is True
        assert preset.config.cadence.days == []
        assert preset.config.cadence.times == []
        assert preset.config.voice is not None
        assert preset.config.transition is not None
        assert preset.config.music is not None
        dumped = json.dumps(preset.model_dump(mode="json")).lower()
        # No OAuth tokens, secrets, or bundled external YouTube channel IDs
        for forbidden in ("refresh_token", "client_secret", "api_key", "youtube_channel_id"):
            assert forbidden not in dumped

    default_p = get_channel_preset("default")
    assert default_p.config.caption_style == "outline_bold"
    assert default_p.config.format == "long"
    assert default_p.config.target_duration_min_s == 480
    assert default_p.config.target_duration_max_s == 900
    assert default_p.config.transition == "dissolve"
    assert default_p.config.music == "ambient"

    pc_p = get_channel_preset("podcastclippings")
    assert pc_p.config.caption_style == "tiktok_viral"
    assert pc_p.config.format == "short"
    assert pc_p.config.voice == "am_michael"
    assert pc_p.config.transition == "none"
    assert pc_p.config.music == "electronic"

    sr_p = get_channel_preset("spiritrising")
    assert sr_p.config.caption_style == "highlight"
    assert sr_p.config.format == "long"
    assert sr_p.config.voice == "af_nova"
    assert sr_p.config.transition == "dissolve"
    assert sr_p.config.music == "ambient"

    with pytest.raises(ChannelPresetError):
        get_channel_preset("nonexistent-preset")


def test_spiritrising_preset_has_no_bundled_logo_asset(tmp_path: Path) -> None:
    # No unverified logo PNG is bundled in the repo; users upload their own logo/watermark.
    assets_dir = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "assets" / "channel_presets"
    assert not (assets_dir / "spiritrising_logo.png").exists()

    storage = tmp_path / "brand_store"
    tenant_id = uuid.uuid4()
    kit = import_channel_preset_brand_kit(storage, tenant_id=tenant_id, preset_key="spiritrising", is_default=True)
    loaded = get_brand_kit(storage, tenant_id=tenant_id, kit_id=kit.kit_id)
    assert loaded.logo is None
    assert loaded.watermark is None
    assert loaded.slug == "spiritrising"


def test_parse_legacy_channel_yaml_strips_account_ids_and_schedules(tmp_path: Path) -> None:
    synthetic_channel_id = "UC0000000000000000000000"
    yaml_file = tmp_path / "legacy.yml"
    yaml_file.write_text(
        "\n".join(
            [
                "name: Legacy Sample",
                "niche: finance",
                "target_audience: Retail investors",
                "content:",
                "  tone: calm, analytical",
                "voice:",
                "  voice_id: onyx",
                "  speed: 1.05",
                "video:",
                "  format: portrait",
                "  transition: cut",
                "  caption_style: tiktok",
                "music:",
                "  genre: electronic",
                "  volume: 0.08",
                "youtube:",
                f"  channel_id: {synthetic_channel_id}",
                "  schedule: '0 9 * * *'",
                "  default_language: en",
            ]
        ),
        encoding="utf-8",
    )
    parsed = load_legacy_channel_yaml_file(yaml_file)
    assert parsed.key == "legacy"
    assert parsed.paused is True
    assert parsed.config.cadence.days == []
    assert parsed.config.cadence.times == []
    assert parsed.config.voice == "am_michael"
    assert parsed.config.transition == "none"
    assert parsed.config.music == "electronic"
    assert parsed.config.caption_style == "tiktok_viral"
    assert synthetic_channel_id not in json.dumps(parsed.model_dump(mode="json"))

    direct = parse_legacy_channel_yaml({"name": "Plain", "video": {"caption_style": "bold_centered"}})
    assert direct.config.caption_style == "outline_bold"


@pytest.mark.db
def test_channel_preset_imports_persist_settings_and_follow_into_jobs(
    client, make_tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    queued: list[uuid.UUID] = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: queued.append(job_id))
    monkeypatch.setattr("video_studio.voices.check_choice", lambda settings, voice: None)

    tenant_id, headers = make_tenant("preset-wiring")

    r_list = client.get("/v1/channels/presets", headers=headers)
    assert r_list.status_code == 200
    assert [p["key"] for p in r_list.json()] == ["default", "podcastclippings", "spiritrising"]

    # 1. PodcastClippings -> Onyx (am_michael), electronic music, cut (none), tiktok_viral, paused & unbound
    r_pc = client.post("/v1/channels/presets/podcastclippings/import", headers=headers)
    assert r_pc.status_code == 201, r_pc.text
    pc = r_pc.json()
    assert pc["youtube_channel_id"] is None
    assert pc["config"]["cadence"] == {"days": [], "times": []}
    assert pc["config"]["voice"] == "am_michael"
    assert pc["config"]["transition"] == "none"
    assert pc["config"]["music"] == "electronic"
    assert pc["config"]["caption_style"] == "tiktok_viral"

    j_pc = client.post("/v1/jobs", headers=headers, json={"topic": "Best podcast clips", "channel_id": pc["id"]})
    assert j_pc.status_code == 202, j_pc.text
    pc_opts = j_pc.json()["options"]
    assert pc_opts["voice"] == "am_michael"
    assert pc_opts["transition"] == "none"
    assert pc_opts["music"] == "electronic"
    assert pc_opts["caption_style"] == "tiktok_viral"
    assert pc_opts["speed"] == 1.05

    # 2. SpiritRising -> Nova (af_nova), dissolve, ambient, linked brand kit with no bundled logo
    r_sr = client.post("/v1/channels/presets/spiritrising/import", headers=headers)
    assert r_sr.status_code == 201, r_sr.text
    sr = r_sr.json()
    assert sr["youtube_channel_id"] is None
    assert sr["config"]["cadence"] == {"days": [], "times": []}
    assert sr["config"]["voice"] == "af_nova"
    assert sr["config"]["transition"] == "dissolve"
    assert sr["config"]["music"] == "ambient"
    assert sr["config"]["brand_kit_id"] is not None
    sr_kit = get_brand_kit(brand_kit_root(get_settings().data_dir), tenant_id, sr["config"]["brand_kit_id"])
    assert sr_kit.logo is None and sr_kit.watermark is None

    j_sr = client.post("/v1/jobs", headers=headers, json={"topic": "Morning mindfulness", "channel_id": sr["id"]})
    assert j_sr.status_code == 202, j_sr.text
    sr_opts = j_sr.json()["options"]
    assert sr_opts["voice"] == "af_nova"
    assert sr_opts["transition"] == "dissolve"
    assert sr_opts["music"] == "ambient"
    assert sr_opts["caption_style"] == "highlight"
    assert sr_opts["brand_kit"]["id"] == sr["config"]["brand_kit_id"]

    # 3. Default -> voice, duration range [480, 900], linked nested brand kit
    r_def = client.post("/v1/channels/presets/default/import", headers=headers)
    assert r_def.status_code == 201, r_def.text
    df = r_def.json()
    assert df["youtube_channel_id"] is None
    assert df["config"]["cadence"] == {"days": [], "times": []}
    assert df["config"]["voice"] == "am_adam"
    assert df["config"]["target_duration_min_s"] == 480
    assert df["config"]["target_duration_max_s"] == 900
    assert df["config"]["brand_kit_id"] is not None
    df_kit = get_brand_kit(brand_kit_root(get_settings().data_dir), tenant_id, df["config"]["brand_kit_id"])
    assert df_kit.lower_third is not None and df_kit.font is not None

    j_def = client.post("/v1/jobs", headers=headers, json={"topic": "Top 10 facts", "channel_id": df["id"]})
    assert j_def.status_code == 202, j_def.text
    def_opts = j_def.json()["options"]
    assert def_opts["voice"] == "am_adam"
    assert def_opts["transition"] == "dissolve"
    assert def_opts["music"] == "ambient"
    assert def_opts["caption_style"] == "outline_bold"
    assert def_opts["brand_kit"]["id"] == df["config"]["brand_kit_id"]
