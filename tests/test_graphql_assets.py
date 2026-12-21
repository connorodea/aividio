"""GraphQL assets slice: list and delete a tenant's B-roll clips through the REST handlers."""

import pytest

from tests.upload_fixtures import make_silent_video, needs_ffmpeg

pytestmark = [pytest.mark.db, needs_ffmpeg]
ASSET_FIELDS = "name sizeBytes tags license author"


@pytest.fixture(scope="module")
def mp4(tmp_path_factory) -> bytes:
    """A real 1 s silent H.264 MP4: the media guard rejects anything ffmpeg cannot read."""
    return make_silent_video(tmp_path_factory.mktemp("clips") / "clip.mp4", 1.0).read_bytes()


@pytest.fixture(autouse=True)
def lib_env(tmp_path, monkeypatch):
    from video_studio.config import get_settings

    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def gql(client, headers, query, variables=None):
    return client.post("/v1/graphql", json={"query": query, "variables": variables or {}}, headers=headers)


def _put(client, h, data, filename="Ocean Waves.mp4", **params):
    r = client.post("/v1/assets", params={"filename": filename, **params}, content=data, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def test_assets_matches_rest(client, make_tenant, mp4):
    _, h = make_tenant()
    _put(client, h, mp4, tags="sea,blue", license="CC0", author="Ana")
    r = gql(client, h, f"{{ assets {{ {ASSET_FIELDS} }} }}")
    assert r.status_code == 200, r.text
    got = r.json()["data"]["assets"]
    rest = client.get("/v1/assets", headers=h).json()
    assert [
        {
            "name": a["name"],
            "size_bytes": a["sizeBytes"],
            "tags": a["tags"],
            "license": a["license"],
            "author": a["author"],
        }
        for a in got
    ] == rest
    assert len(got) == 1


def test_delete_asset(client, make_tenant, mp4):
    _, h = make_tenant()
    name = _put(client, h, mp4)["name"]
    r = gql(client, h, "mutation($n: String!) { deleteAsset(name: $n) }", {"n": name})
    assert r.json()["data"]["deleteAsset"] == name, r.text
    assert client.get("/v1/assets", headers=h).json() == []
    again = gql(client, h, "mutation($n: String!) { deleteAsset(name: $n) }", {"n": name})
    assert again.json()["errors"][0]["extensions"]["code"] == "NOT_FOUND"


def test_other_tenant_cannot_read_or_delete_asset(client, make_tenant, mp4):
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    name = _put(client, ha, mp4)["name"]
    assert gql(client, hb, "{ assets { name } }").json()["data"]["assets"] == []
    r = gql(client, hb, "mutation($n: String!) { deleteAsset(name: $n) }", {"n": name})
    assert r.json()["errors"][0]["extensions"]["code"] == "NOT_FOUND"
    assert [a["name"] for a in client.get("/v1/assets", headers=ha).json()] == [name]
