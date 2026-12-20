"""Tests for Aividio carry-over channel presets (default, podcastclippings, spiritrising)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

import video_studio.api  # noqa: F401
from video_studio.brand_kit import brand_kit_root, get_brand_kit, list_brand_kits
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
        assert preset.config.voice is None
        dumped = json.dumps(preset.model_dump(mode="json")).lower()
        # No OAuth tokens, secrets, or bundled external YouTube channel IDs
        for forbidden in ("refresh_token", "client_secret", "api_key", "youtube_channel_id"):
            assert forbidden not in dumped

    default_p = get_channel_preset("default")
    assert default_p.config.caption_style == "outline_bold"
    assert default_p.config.format == "long"
    assert default_p.production_defaults["target_duration_min_s"] == 480
    assert default_p.production_defaults["target_duration_max_s"] == 900

    pc_p = get_channel_preset("podcastclippings")
    assert pc_p.config.caption_style == "tiktok_viral"
    assert pc_p.config.format == "short"

    sr_p = get_channel_preset("spiritrising")
    assert sr_p.config.caption_style == "highlight"
    assert sr_p.config.format == "long"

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
    assert parsed.config.voice is None
    assert parsed.config.caption_style == "tiktok_viral"
    assert synthetic_channel_id not in json.dumps(parsed.model_dump(mode="json"))

    direct = parse_legacy_channel_yaml({"name": "Plain", "video": {"caption_style": "bold_centered"}})
    assert direct.config.caption_style == "outline_bold"


@pytest.mark.db
def test_channel_preset_imports_work_on_default_server_and_reject_duplicates_cleanly(
    client, make_tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    queued: list[uuid.UUID] = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: queued.append(job_id))
    # Intentionally do NOT stub video_studio.voices.check_choice — all three presets must start
    # topic jobs cleanly on the standard default eSpeak server configuration.

    tenant_id, headers = make_tenant("preset-wiring")
    bk_root = brand_kit_root(get_settings().data_dir)

    r_list = client.get("/v1/channels/presets", headers=headers)
    assert r_list.status_code == 200
    assert [p["key"] for p in r_list.json()] == ["default", "podcastclippings", "spiritrising"]

    # 1. PodcastClippings -> paused, unbound, starts job with real voice validator
    r_pc = client.post("/v1/channels/presets/podcastclippings/import", headers=headers)
    assert r_pc.status_code == 201, r_pc.text
    pc = r_pc.json()
    assert pc["youtube_channel_id"] is None
    assert pc["config"]["cadence"] == {"days": [], "times": []}
    assert pc["config"]["voice"] is None
    assert pc["config"]["caption_style"] == "tiktok_viral"

    j_pc = client.post("/v1/jobs", headers=headers, json={"topic": "Best podcast clips", "channel_id": pc["id"]})
    assert j_pc.status_code == 202, j_pc.text
    pc_opts = j_pc.json()["options"]
    assert pc_opts["caption_style"] == "tiktok_viral"
    assert pc_opts["speed"] == 1.05

    # Duplicate import returns 409 and does not create extra brand kits
    kits_before = len(list_brand_kits(bk_root, tenant_id))
    r_pc_dup = client.post("/v1/channels/presets/podcastclippings/import", headers=headers)
    assert r_pc_dup.status_code == 409
    assert len(list_brand_kits(bk_root, tenant_id)) == kits_before

    # 2. SpiritRising -> linked brand kit (no bundled logo), starts job cleanly, duplicate does not leak kit
    r_sr = client.post("/v1/channels/presets/spiritrising/import", headers=headers)
    assert r_sr.status_code == 201, r_sr.text
    sr = r_sr.json()
    assert sr["youtube_channel_id"] is None
    assert sr["config"]["cadence"] == {"days": [], "times": []}
    assert sr["config"]["voice"] is None
    assert sr["config"]["brand_kit_id"] is not None
    sr_kit = get_brand_kit(bk_root, tenant_id, sr["config"]["brand_kit_id"])
    assert sr_kit.logo is None and sr_kit.watermark is None

    kits_after_sr = len(list_brand_kits(bk_root, tenant_id))
    r_sr_dup = client.post("/v1/channels/presets/spiritrising/import", headers=headers)
    assert r_sr_dup.status_code == 409
    assert len(list_brand_kits(bk_root, tenant_id)) == kits_after_sr

    j_sr = client.post("/v1/jobs", headers=headers, json={"topic": "Morning mindfulness", "channel_id": sr["id"]})
    assert j_sr.status_code == 202, j_sr.text
    sr_opts = j_sr.json()["options"]
    assert sr_opts["caption_style"] == "highlight"
    assert sr_opts["brand_kit"]["id"] == sr["config"]["brand_kit_id"]

    # 3. Default -> linked nested brand kit, starts job cleanly, duplicate does not leak kit
    r_def = client.post("/v1/channels/presets/default/import", headers=headers)
    assert r_def.status_code == 201, r_def.text
    df = r_def.json()
    assert df["youtube_channel_id"] is None
    assert df["config"]["cadence"] == {"days": [], "times": []}
    assert df["config"]["voice"] is None
    assert df["config"]["brand_kit_id"] is not None
    df_kit = get_brand_kit(bk_root, tenant_id, df["config"]["brand_kit_id"])
    assert df_kit.lower_third is not None and df_kit.font is not None

    kits_after_def = len(list_brand_kits(bk_root, tenant_id))
    r_def_dup = client.post("/v1/channels/presets/default/import", headers=headers)
    assert r_def_dup.status_code == 409
    assert len(list_brand_kits(bk_root, tenant_id)) == kits_after_def

    j_def = client.post("/v1/jobs", headers=headers, json={"topic": "Top 10 facts", "channel_id": df["id"]})
    assert j_def.status_code == 202, j_def.text
    def_opts = j_def.json()["options"]
    assert def_opts["caption_style"] == "outline_bold"
    assert def_opts["brand_kit"]["id"] == df["config"]["brand_kit_id"]

    # DB failure after brand kit creation rolls back and deletes the newly created kit
    def _boom(*args, **kwargs):
        raise RuntimeError("simulated profile insert failure")

    monkeypatch.setattr("video_studio.channels.create", _boom)
    kits_before_fail = len(list_brand_kits(bk_root, tenant_id))
    with pytest.raises(RuntimeError, match="simulated profile insert failure"):
        client.post(
            "/v1/channels/presets/default/import",
            headers=headers,
            json={"slug": "default-fail-cleanup", "name": "Will Fail"},
        )
    assert len(list_brand_kits(bk_root, tenant_id)) == kits_before_fail


@pytest.mark.db
def test_channel_preset_import_commit_failure_rolls_back_only_new_kit_and_retry_succeeds(
    client, make_tenant, monkeypatch
) -> None:
    """Round-3 Finding 6: commit failure + confirmed rollback deletes only the new kit; retry leaves 1 kit."""
    from sqlalchemy import event
    from sqlalchemy.exc import IntegrityError

    from video_studio import channel_presets

    _, headers = make_tenant("preset-commit-r3")

    # Pre-create one unrelated tenant kit to prove rollback removes ONLY the newly created preset kit
    r_pre = client.post("/v1/brand-kits", headers=headers, json={"name": "Existing Studio Kit"})
    assert r_pre.status_code == 201, r_pre.text
    existing_kit_id = r_pre.json()["id"]

    assert len(client.get("/v1/channels", headers=headers).json()) == 0
    assert len(client.get("/v1/brand-kits", headers=headers).json()) == 1

    original = channel_presets.import_channel_preset

    def _fail_before_commit(_session):
        raise IntegrityError("simulated commit conflict", {}, Exception("simulated commit conflict"))

    def _wrapped(db, *args, **kwargs):
        row = original(db, *args, **kwargs)
        event.listen(db, "before_commit", _fail_before_commit, once=True)
        return row

    with monkeypatch.context() as patch:
        patch.setattr(channel_presets, "import_channel_preset", _wrapped)
        r_fail = client.post("/v1/channels/presets/default/import", headers=headers, json={})
    assert r_fail.status_code == 409, r_fail.text

    # After confirmed rollback: 0 profiles, and ONLY the pre-existing kit remains (no leaked preset kit)
    assert len(client.get("/v1/channels", headers=headers).json()) == 0
    kits_after_rb = client.get("/v1/brand-kits", headers=headers).json()
    assert [k["id"] for k in kits_after_rb] == [existing_kit_id]

    # Retrying succeeds (201) and leaves 1 profile + 2 kits (1 pre-existing + 1 new)
    r_retry = client.post("/v1/channels/presets/default/import", headers=headers, json={})
    assert r_retry.status_code == 201, r_retry.text
    assert len(client.get("/v1/channels", headers=headers).json()) == 1
    assert len(client.get("/v1/brand-kits", headers=headers).json()) == 2

    # Duplicate import still returns 409 without adding another kit
    r_dup = client.post("/v1/channels/presets/default/import", headers=headers, json={})
    assert r_dup.status_code == 409
    assert len(client.get("/v1/brand-kits", headers=headers).json()) == 2


@pytest.mark.db
def test_channel_preset_import_rejects_blank_names_with_422_for_all_presets(client, make_tenant) -> None:
    """Round-3 Finding 7: whitespace-only names return 422 for all three presets without writing any records."""
    _, headers = make_tenant("preset-blank-name-r3")

    for key in ("default", "spiritrising", "podcastclippings"):
        r = client.post(f"/v1/channels/presets/{key}/import", headers=headers, json={"name": "  "})
        assert r.status_code == 422, f"{key}: expected 422 for blank name, got {r.status_code} {r.text}"

    # No profiles or brand kits may have been written
    assert client.get("/v1/channels", headers=headers).json() == []
    assert client.get("/v1/brand-kits", headers=headers).json() == []

    # Leading/trailing spaces around a valid name are stripped cleanly
    r_ok = client.post(
        "/v1/channels/presets/podcastclippings/import",
        headers=headers,
        json={"name": "  Clip Desk  "},
    )
    assert r_ok.status_code == 201, r_ok.text
    assert r_ok.json()["name"] == "Clip Desk"
