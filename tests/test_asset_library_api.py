"""Tenant asset library over the API (D7): upload, list, delete clips that B-roll searches before stock."""

import json
import uuid

import pytest

from video_studio import asset_library as al

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64


@pytest.fixture
def lib_env(tmp_path, monkeypatch):
    from video_studio.config import get_settings

    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def _put(client, h, filename="Ocean Waves.mp4", data=MP4, **params):
    return client.post("/v1/assets", params={"filename": filename, **params}, content=data, headers=h)


# --- unit --------------------------------------------------------------------------------------------------------


def test_add_clip_cleans_name_and_writes_sidecar(tmp_path):
    entry = al.add_clip(tmp_path, "../My  Ocean!!.MP4", MP4, tags=["Sea", " waves "], license="CC0", author="Ana")
    assert entry.name == "my-ocean.mp4"
    assert (tmp_path / "my-ocean.mp4").read_bytes() == MP4
    side = json.loads((tmp_path / "my-ocean.json").read_text())
    assert side == {"tags": ["sea", "waves"], "license": "CC0", "author": "Ana"}


@pytest.mark.parametrize("bad", ["clip.exe", "clip", "..", ".mp4", "a/b/.mov"])
def test_add_clip_rejects_bad_names(tmp_path, bad):
    with pytest.raises(al.AssetRejected):
        al.add_clip(tmp_path, bad, MP4)


def test_add_clip_rejects_empty_and_duplicate(tmp_path):
    with pytest.raises(al.AssetRejected, match="empty"):
        al.add_clip(tmp_path, "a.mp4", b"")
    al.add_clip(tmp_path, "a.mp4", MP4)
    with pytest.raises(al.AssetExists):
        al.add_clip(tmp_path, "a.mp4", MP4)


def test_add_clip_enforces_count_limit(tmp_path):
    al.add_clip(tmp_path, "a.mp4", MP4, max_clips=1)
    with pytest.raises(al.AssetLimit):
        al.add_clip(tmp_path, "b.mp4", MP4, max_clips=1)


def test_list_and_remove(tmp_path):
    assert al.list_clips(tmp_path / "none") == []
    al.add_clip(tmp_path, "b-roll.mp4", MP4, tags=["x"])
    al.add_clip(tmp_path, "a-roll.mov", MP4)
    names = [c.name for c in al.list_clips(tmp_path)]
    assert names == ["a-roll.mov", "b-roll.mp4"]
    assert al.list_clips(tmp_path)[1].tags == ["x"]
    al.remove_clip(tmp_path, "b-roll.mp4")
    assert not (tmp_path / "b-roll.mp4").exists() and not (tmp_path / "b-roll.json").exists()
    with pytest.raises(FileNotFoundError):
        al.remove_clip(tmp_path, "b-roll.mp4")
    with pytest.raises(FileNotFoundError):
        al.remove_clip(tmp_path, "../escape.mp4")


# --- API ---------------------------------------------------------------------------------------------------------


@pytest.mark.db
def test_api_upload_list_delete_and_library_match(client, make_tenant, lib_env):
    tenant, h = make_tenant()
    r = _put(client, h, tags="sea, waves", license="CC0", author="Ana")
    assert r.status_code == 201, r.text
    clip = r.json()
    assert clip["name"] == "ocean-waves.mp4" and clip["size_bytes"] == len(MP4)
    assert clip["tags"] == ["sea", "waves"] and clip["license"] == "CC0" and clip["author"] == "Ana"
    directory = al.library_dir(lib_env, uuid.UUID(tenant))
    assert (directory / "ocean-waves.mp4").read_bytes() == MP4
    assert al.library_fetch(directory)("sea", 0, lib_env).provenance.license == "CC0"

    assert client.get("/v1/assets", headers=h).json() == [clip]
    assert _put(client, h).status_code == 409
    assert client.delete("/v1/assets/ocean-waves.mp4", headers=h).status_code == 200
    assert client.get("/v1/assets", headers=h).json() == []
    assert client.delete("/v1/assets/ocean-waves.mp4", headers=h).status_code == 404


@pytest.mark.db
def test_api_assets_are_tenant_isolated(client, make_tenant, lib_env):
    _, a = make_tenant()
    _, b = make_tenant()
    assert _put(client, a).status_code == 201
    assert client.get("/v1/assets", headers=b).json() == []
    assert client.delete("/v1/assets/ocean-waves.mp4", headers=b).status_code == 404
    assert client.get("/v1/assets").status_code in (401, 403)


@pytest.mark.db
def test_api_upload_rejections(client, make_tenant, lib_env, monkeypatch):
    from video_studio.config import get_settings

    _, h = make_tenant()
    assert _put(client, h, filename="evil.exe").status_code == 422
    assert _put(client, h, data=b"").status_code == 422
    monkeypatch.setenv("VS_ASSET_MAX_BYTES", "1024")
    get_settings.cache_clear()
    assert _put(client, h, data=b"\x00" * 2048).status_code == 413
    monkeypatch.setenv("VS_ASSETS_PER_TENANT", "1")
    get_settings.cache_clear()
    assert _put(client, h).status_code == 201
    assert _put(client, h, filename="two.mp4").status_code == 409
