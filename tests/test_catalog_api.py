"""The style catalog routes (UPS-696). Shared by every key, with no tenant data in the answer."""

import pytest

from video_studio import catalog

pytestmark = pytest.mark.db

ROUTES = (
    ("get", "/v1/catalog/models"),
    ("get", "/v1/catalog/types"),
    ("get", "/v1/catalog/types/shorts"),
    ("post", "/v1/catalog/types/shorts/make-like"),
)


def test_catalog_routes_need_a_key(client):
    for method, path in ROUTES:
        assert getattr(client, method)(path).status_code == 401, path


def test_models_and_types_are_listed(client, make_tenant):
    _, h = make_tenant("cat-list")
    models = client.get("/v1/catalog/models", headers=h).json()
    assert {m["id"] for m in models} >= {"wan-video/wan-2.2-i2v-fast", "fal-ai/ltx-video", "animationunlimited"}
    assert all("wired" in m for m in models)
    types = client.get("/v1/catalog/types", headers=h).json()
    assert [t["id"] for t in types] == [t.id for t in catalog.TYPES]


def test_type_detail_has_clips_and_more_like_this(client, make_tenant, monkeypatch):
    _, h = make_tenant("cat-detail")
    assert client.get("/v1/catalog/types/shorts", headers=h).json()["references"] == []
    clip = catalog.Reference.model_validate(
        {
            "id": "clip-1",
            "model": "fal-ai/ltx-video",
            "type": "shorts",
            "prompt": "a bee",
            "cost_usd": 0.1,
            "created_at": "2026-11-01T12:00:00Z",
            "url": "https://example.com/bee.mp4",
        }
    )
    monkeypatch.setattr(catalog, "load_references", lambda: (clip,))
    body = client.get("/v1/catalog/types/shorts", headers=h).json()
    assert [r["id"] for r in body["references"]] == ["clip-1"]
    assert body["more_like_this"] == []
    assert client.get("/v1/catalog/types/nope", headers=h).status_code == 404


def test_make_like_returns_a_plain_prompt(client, make_tenant):
    _, h = make_tenant("cat-make")
    r = client.post("/v1/catalog/types/shorts/make-like", json={"topic": "how bees make honey"}, headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["type"] == "shorts" and "Short clip" in body["prompt"]
    assert "how bees make honey" in body["prompt"]
    # Topic is optional; a bare call still works.
    assert client.post("/v1/catalog/types/shorts/make-like", headers=h).status_code == 200
    assert client.post("/v1/catalog/types/nope/make-like", headers=h).status_code == 404
    too_long = {"topic": "x" * 501}
    assert client.post("/v1/catalog/types/shorts/make-like", json=too_long, headers=h).status_code == 422
    assert client.post("/v1/catalog/types/shorts/make-like", json={"junk": 1}, headers=h).status_code == 422


def test_catalog_is_the_same_for_every_tenant(client, make_tenant):
    _, a = make_tenant("cat-tenant-a")
    tenant_b, b = make_tenant("cat-tenant-b")
    for path in ("/v1/catalog/models", "/v1/catalog/types", "/v1/catalog/types/explainer"):
        assert client.get(path, headers=a).json() == client.get(path, headers=b).json(), path
        assert tenant_b not in client.get(path, headers=b).text, path
