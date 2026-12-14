"""Tests for Aividio carry-over channel presets (default, podcastclippings, spiritrising)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from video_studio.brand_kit import get_brand_kit
from video_studio.channel_presets import (
    CHANNEL_PRESETS,
    ChannelPresetError,
    get_channel_preset,
    import_channel_preset_brand_kit,
    list_channel_presets,
    load_legacy_channel_yaml_file,
    parse_legacy_channel_yaml,
    resolve_preset_asset_path,
)


def test_builtin_channel_presets_are_paused_and_secret_free() -> None:
    presets = list_channel_presets()
    assert [p.key for p in presets] == ["default", "podcastclippings", "spiritrising"]
    assert set(CHANNEL_PRESETS) == {"default", "podcastclippings", "spiritrising"}

    for preset in presets:
        assert preset.paused is True
        assert preset.config.cadence.days == []
        assert preset.config.cadence.times == []
        dumped = json.dumps(preset.model_dump(mode="json")).lower()
        # No OAuth tokens, secrets, or legacy personal YouTube channel IDs
        for forbidden in ("refresh_token", "client_secret", "api_key", "ucb4dhfibrqirilzw5q8_n5g"):
            assert forbidden not in dumped

    assert get_channel_preset("default").config.caption_style == "outline_bold"
    assert get_channel_preset("default").config.format == "long"
    assert get_channel_preset("podcastclippings").config.caption_style == "tiktok_viral"
    assert get_channel_preset("podcastclippings").config.format == "short"
    assert get_channel_preset("spiritrising").config.caption_style == "highlight"
    assert get_channel_preset("spiritrising").config.format == "long"

    with pytest.raises(ChannelPresetError):
        get_channel_preset("nonexistent-preset")


def test_spiritrising_preset_logo_asset_and_brand_kit_import(tmp_path: Path) -> None:
    sr = get_channel_preset("spiritrising")
    logo_path = resolve_preset_asset_path(sr)
    assert logo_path is not None
    assert logo_path.is_file()
    assert logo_path.stat().st_size < 1024 * 1024

    assert resolve_preset_asset_path(get_channel_preset("default")) is None
    assert resolve_preset_asset_path(get_channel_preset("podcastclippings")) is None

    storage = tmp_path / "brand_store"
    tenant_id = uuid.uuid4()
    kit = import_channel_preset_brand_kit(storage, tenant_id=tenant_id, preset_key="spiritrising", is_default=True)
    loaded = get_brand_kit(storage, tenant_id=tenant_id, kit_id=kit.kit_id)
    assert loaded.logo is not None
    assert loaded.watermark is not None
    assert loaded.slug == "spiritrising"


def test_parse_legacy_channel_yaml_strips_account_ids_and_schedules(tmp_path: Path) -> None:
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
                "  speed: 1.05",
                "video:",
                "  format: portrait",
                "  caption_style: tiktok",
                "youtube:",
                "  channel_id: UC1234567890123456789012",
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
    assert parsed.config.caption_style == "tiktok_viral"
    assert "UC1234567890123456789012" not in json.dumps(parsed.model_dump(mode="json"))

    direct = parse_legacy_channel_yaml({"name": "Plain", "video": {"caption_style": "bold_centered"}})
    assert direct.config.caption_style == "outline_bold"
