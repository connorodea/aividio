"""Profile isolation and durable receipt invariants, without a database or network."""

from __future__ import annotations

import json
import os
import stat

import pytest
from pydantic import ValidationError

from video_studio.creator.config import CreatorConfig, Editing, Target
from video_studio.creator.state import StateError, Store, fingerprint, write_json


def test_profile_lock_excludes_another_worker_and_releases_after_error(tmp_path):
    first = Store(tmp_path / "profile")
    second = Store(tmp_path / "profile")
    with pytest.raises(RuntimeError, match="test failure"), first.locked():
        with pytest.raises(StateError, match="another creator worker"), second.locked():
            pytest.fail("a second worker acquired the same profile")
        raise RuntimeError("test failure")
    with second.locked():
        pass


@pytest.mark.parametrize(
    "changed",
    [
        ("https://other-studio.example", "tenant-a", "https://publisher.example/public/v1"),
        ("https://studio.example", "tenant-b", "https://publisher.example/public/v1"),
        ("https://studio.example", "tenant-a", "https://other-publisher.example/public/v1"),
    ],
)
def test_profile_cannot_change_tenant_or_service_origins(tmp_path, changed):
    store = Store(tmp_path)
    original = ("https://studio.example", "tenant-a", "https://publisher.example/public/v1")
    store.bind(*original)
    store.bind(*original)
    with pytest.raises(StateError, match="another Studio tenant/origin"):
        store.bind(*changed)
    assert json.loads((tmp_path / "identity.json").read_text())["tenant_id"] == "tenant-a"


def test_atomic_json_preserves_existing_file_if_serialization_fails(tmp_path):
    path = tmp_path / "state.json"
    write_json(path, {"receipt": "existing"})
    before = path.read_bytes()
    with pytest.raises(ValueError):
        write_json(path, {"bad": float("nan")})
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_state_save_load_and_unambiguous_prefix(tmp_path):
    store = Store(tmp_path / "profile")
    first = {"id": "a" * 64, "deliveries": {"key": {"state": "submitting"}}}
    second = {"id": "b" * 64, "deliveries": {}}
    store.save(first)
    store.save(second)
    assert store.load(first["id"])["deliveries"]["key"]["state"] == "submitting"
    assert store.resolve("aaaa") == first["id"]
    assert store.load(first["id"])["updated_at"]
    with pytest.raises(StateError, match="exactly one"):
        store.resolve("")
    with pytest.raises(StateError, match="exactly one"):
        store.resolve("not-present")
    assert stat.S_IMODE(store.root.stat().st_mode) == 0o700


@pytest.mark.parametrize("bad", ["../outside", "a" * 63, "A" * 64, "g" * 64, "/outside"])
def test_recording_ids_cannot_escape_store(tmp_path, bad):
    with pytest.raises(StateError, match="invalid recording"):
        Store(tmp_path).directory(bad)


@pytest.mark.parametrize(
    "url",
    [
        "http://publisher.example/v1",
        "https://user:password@publisher.example/v1",
        "https://publisher.example?key=secret",
    ],
)
def test_configuration_rejects_insecure_or_credential_bearing_urls(url):
    with pytest.raises(ValidationError):
        CreatorConfig(postiz_base_url=url)


def test_configuration_validates_timezone():
    with pytest.raises(ValidationError):
        CreatorConfig(timezone="Invented/Nowhere")


def test_config_never_guesses_a_connected_account():
    config = CreatorConfig()
    assert config.targets == []
    assert config.editing.remove_fillers is False
    assert config.timezone == "America/Denver"
    assert config.auto_publish is True


def test_duplicate_platform_account_route_is_refused():
    target = {"name": "youtube", "provider": "youtube", "integration_id": "channel-a", "formats": ["short"]}
    with pytest.raises(ValidationError, match="account and format"):
        CreatorConfig(targets=[target, {**target, "name": "duplicate"}])


def test_provider_cannot_be_overridden_and_long_video_routes_are_explicit():
    with pytest.raises(ValidationError, match="must match"):
        Target(name="a", provider="youtube", integration_id="a", settings={"__type": "tiktok"})
    with pytest.raises(ValidationError, match="full videos"):
        Target(name="a", provider="instagram", integration_id="a", formats=["long"])


@pytest.mark.parametrize(
    "options",
    [
        {"clip_min_seconds": 60, "clip_max_seconds": 30},
        {"keep_silence_ms": 2000, "min_silence_ms": 1000},
        {"long_video": False, "clip_count": 0},
    ],
)
def test_editing_policy_rejects_empty_or_contradictory_work(options):
    with pytest.raises(ValidationError):
        Editing(**options)


def test_edit_fingerprint_is_stable_and_changes_only_for_editing_policy():
    first = CreatorConfig()
    route_change = CreatorConfig(display_name="Different display name")
    edit_change = CreatorConfig(editing={"caption_style": "pop"})
    assert first.editing_fingerprint == route_change.editing_fingerprint
    assert first.editing_fingerprint != edit_change.editing_fingerprint
    assert fingerprint({"a": 1, "b": 2}) == fingerprint({"b": 2, "a": 1})


def test_credential_file_write_restricts_existing_permissive_mode(tmp_path):
    path = tmp_path / "credential.json"
    path.write_text("old")
    os.chmod(path, 0o644)
    write_json(path, {"api_key": "replacement"})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
