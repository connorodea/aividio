"""Tenant asset library over the API (D7): upload, list, delete clips that B-roll searches before stock."""

import hashlib
import json
import subprocess
import uuid

import pytest

from tests.upload_fixtures import make_silent_video, needs_ffmpeg
from video_studio import asset_library as al

pytestmark = needs_ffmpeg
# A playlist dressed up as an MP4: if ffmpeg ever read it, it would fetch the local file it lists.
HLS = b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:10.0,\nfile:///etc/passwd\n#EXT-X-ENDLIST\n"


@pytest.fixture(scope="module")
def mp4(tmp_path_factory) -> bytes:
    """A real 1 s silent H.264 MP4 (B-roll needs no audio track)."""
    return make_silent_video(tmp_path_factory.mktemp("clips") / "clip.mp4", 1.0).read_bytes()


@pytest.fixture(scope="module")
def webm(tmp_path_factory) -> bytes:
    out = tmp_path_factory.mktemp("webm") / "clip.webm"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15:duration=1",
         "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", str(out)],
        check=True,
    )  # fmt: skip
    return out.read_bytes()


@pytest.fixture
def lib_env(tmp_path, monkeypatch):
    from video_studio.config import get_settings

    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def _put(client, h, data, filename="Ocean Waves.mp4", **params):
    return client.post("/v1/assets", params={"filename": filename, **params}, content=data, headers=h)


# --- unit --------------------------------------------------------------------------------------------------------


def test_add_clip_cleans_name_and_writes_sidecar(tmp_path, mp4):
    entry = al.add_clip(tmp_path, "../My  Ocean!!.MP4", mp4, tags=["Sea", " waves "], license="CC0", author="Ana")
    assert entry.name == "my-ocean.mp4"
    assert (tmp_path / "my-ocean.mp4").read_bytes() == mp4
    side = json.loads((tmp_path / "my-ocean.json").read_text())
    assert side == {
        "tags": ["sea", "waves"],
        "license": "CC0",
        "author": "Ana",
        "container": "mov",
        "asset_name": "my-ocean.mp4",
        "asset_sha256": hashlib.sha256(mp4).hexdigest(),
    }


@pytest.mark.parametrize("bad", ["clip.exe", "clip", "..", ".mp4", "a/b/.mov"])
def test_add_clip_rejects_bad_names(tmp_path, bad, mp4):
    with pytest.raises(al.AssetRejected):
        al.add_clip(tmp_path, bad, mp4)


def test_add_clip_rejects_empty_and_duplicate(tmp_path, mp4):
    with pytest.raises(al.AssetRejected, match="empty"):
        al.add_clip(tmp_path, "a.mp4", b"")
    al.add_clip(tmp_path, "a.mp4", mp4)
    with pytest.raises(al.AssetExists):
        al.add_clip(tmp_path, "a.mp4", mp4)


def test_add_clip_enforces_count_limit(tmp_path, mp4):
    al.add_clip(tmp_path, "a.mp4", mp4, max_clips=1)
    with pytest.raises(al.AssetLimit):
        al.add_clip(tmp_path, "b.mp4", mp4, max_clips=1)


def test_list_and_remove(tmp_path, mp4):
    assert al.list_clips(tmp_path / "none") == []
    al.add_clip(tmp_path, "b-roll.mp4", mp4, tags=["x"])
    al.add_clip(tmp_path, "a-roll.mov", mp4)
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
def test_api_upload_list_delete_and_library_match(client, make_tenant, lib_env, mp4):
    tenant, h = make_tenant()
    r = _put(client, h, mp4, tags="sea, waves", license="CC0", author="Ana")
    assert r.status_code == 201, r.text
    clip = r.json()
    assert clip["name"] == "ocean-waves.mp4" and clip["size_bytes"] == len(mp4)
    assert clip["tags"] == ["sea", "waves"] and clip["license"] == "CC0" and clip["author"] == "Ana"
    directory = al.library_dir(lib_env, uuid.UUID(tenant))
    assert (directory / "ocean-waves.mp4").read_bytes() == mp4
    assert al.library_fetch(directory)("sea", 0, lib_env).provenance.license == "CC0"

    assert client.get("/v1/assets", headers=h).json() == [clip]
    assert _put(client, h, mp4).status_code == 409
    assert client.delete("/v1/assets/ocean-waves.mp4", headers=h).status_code == 200
    assert client.get("/v1/assets", headers=h).json() == []
    assert client.delete("/v1/assets/ocean-waves.mp4", headers=h).status_code == 404


@pytest.mark.db
def test_api_assets_are_tenant_isolated(client, make_tenant, lib_env, mp4):
    _, a = make_tenant()
    _, b = make_tenant()
    assert _put(client, a, mp4).status_code == 201
    assert client.get("/v1/assets", headers=b).json() == []
    assert client.delete("/v1/assets/ocean-waves.mp4", headers=b).status_code == 404
    assert client.get("/v1/assets").status_code in (401, 403)


@pytest.mark.db
def test_api_upload_rejections(client, make_tenant, lib_env, monkeypatch, mp4):
    from video_studio.config import get_settings

    _, h = make_tenant()
    assert _put(client, h, mp4, filename="evil.exe").status_code == 422
    assert _put(client, h, b"").status_code == 422
    monkeypatch.setenv("VS_ASSET_MAX_BYTES", "1024")
    get_settings.cache_clear()
    assert _put(client, h, b"\x00" * 2048).status_code == 413
    monkeypatch.delenv("VS_ASSET_MAX_BYTES")
    monkeypatch.setenv("VS_ASSETS_PER_TENANT", "1")
    get_settings.cache_clear()
    assert _put(client, h, mp4).status_code == 201
    assert _put(client, h, mp4, filename="two.mp4").status_code == 409


# --- SEC-2: a clip is checked like an upload before anything decodes it ---------------------------------------------


def test_add_clip_rejects_a_playlist_named_mp4(tmp_path):
    with pytest.raises(al.AssetRejected, match="not an MP4, MOV, WebM or MKV"):
        al.add_clip(tmp_path, "x.mp4", HLS)
    assert list(tmp_path.iterdir()) == []  # nothing kept, not even a temp file


def test_add_clip_rejects_magic_bytes_that_ffprobe_cannot_read(tmp_path):
    with pytest.raises(al.AssetRejected, match="could not be read"):
        al.add_clip(tmp_path, "x.mp4", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    assert list(tmp_path.iterdir()) == []


def test_add_clip_rejects_audio_only(tmp_path):
    m4a = tmp_path / "src" / "a.m4a"
    m4a.parent.mkdir()
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1", "-c:a", "aac", str(m4a)], check=True
    )
    with pytest.raises(al.AssetRejected, match="no video track"):
        al.add_clip(tmp_path / "lib", "a.mp4", m4a.read_bytes())


def test_add_clip_records_the_container_ffmpeg_must_use(tmp_path, webm):
    al.add_clip(tmp_path, "forest.webm", webm)
    assert json.loads((tmp_path / "forest.json").read_text())["container"] == "matroska"
    assert al.clip_container(tmp_path / "forest.webm") == "matroska"


def test_clip_container_sniffs_clips_stored_before_the_check(tmp_path, mp4):
    old = tmp_path / "old.mp4"
    old.write_bytes(mp4)
    (tmp_path / "old.json").write_text(json.dumps({"tags": ["x"]}))
    assert al.clip_container(old) == "mov"
    (tmp_path / "evil.mp4").write_bytes(HLS)
    with pytest.raises(al.AssetRejected):
        al.clip_container(tmp_path / "evil.mp4")


def test_clip_container_ignores_a_sidecar_naming_an_unknown_demuxer(tmp_path, mp4):
    clip = tmp_path / "c.mp4"
    clip.write_bytes(mp4)
    (tmp_path / "c.json").write_text(json.dumps({"container": "hls"}))
    assert al.clip_container(clip) == "mov"


@pytest.mark.db
def test_api_rejects_a_playlist_named_mp4_with_422(client, make_tenant, lib_env):
    tenant, h = make_tenant()
    r = _put(client, h, HLS, filename="x.mp4")
    assert r.status_code == 422 and "MP4" in r.json()["detail"]
    assert client.get("/v1/assets", headers=h).json() == []
