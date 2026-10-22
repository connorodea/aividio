import pytest

pytestmark = pytest.mark.db


@pytest.fixture
def no_enqueue(monkeypatch):
    calls = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    return calls


def test_experiment_lifecycle(client, make_tenant, no_enqueue):
    _, h = make_tenant("exp", plan="business")
    r = client.post("/v1/experiments", json={"topic": "Why cats purr", "templates": ["bold", "karaoke"]}, headers=h)
    assert r.status_code == 202, r.text
    exp = r.json()
    assert [(v["key"], v["template"]) for v in exp["variants"]] == [("A", "bold"), ("B", "karaoke")]
    assert len(no_enqueue) == 2 and exp["results"]["winner"] is None
    for variant, views in (("A", 200), ("B", 150)):
        r = client.post(f"/v1/experiments/{exp['id']}/observations", headers=h,
                        json={"variant": variant, "impressions": 1000, "views": views, "watch_seconds": 900.0,
                              "likes": 10})
        assert r.status_code == 201
    result = client.get(f"/v1/experiments/{exp['id']}", headers=h).json()["results"]
    assert result["winner"] == "A" and result["p"] < 0.05


def test_experiment_validation_and_isolation(client, make_tenant, no_enqueue):
    _, ha = make_tenant("exp-a", plan="business")
    _, hb = make_tenant("exp-b", plan="business")
    assert client.post("/v1/experiments", json={"topic": "abc", "templates": ["bold"]}, headers=ha).status_code == 422
    assert client.post("/v1/experiments", json={"topic": "abc", "templates": ["bold", "nope"]},
                       headers=ha).status_code == 422
    exp = client.post("/v1/experiments", json={"topic": "abc def", "templates": ["bold", "calm"]}, headers=ha).json()
    obs = {"variant": "C", "impressions": 10, "views": 5, "watch_seconds": 1.0, "likes": 0}
    assert client.post(f"/v1/experiments/{exp['id']}/observations", json=obs, headers=ha).status_code == 422
    obs.update(variant="A", views=50)
    assert client.post(f"/v1/experiments/{exp['id']}/observations", json=obs, headers=ha).status_code == 422
    assert client.get(f"/v1/experiments/{exp['id']}", headers=hb).status_code == 404
    obs.update(views=5)
    assert client.post(f"/v1/experiments/{exp['id']}/observations", json=obs, headers=hb).status_code == 404


def test_recommendation_follows_significant_winner(client, make_tenant, no_enqueue):
    _, h = make_tenant("rec", plan="business")
    _, other = make_tenant("rec-other", plan="business")
    empty = client.get("/v1/recommendations", headers=h).json()
    assert empty["template"] == "bold" and empty["confidence"] == "none"
    exp = client.post("/v1/experiments", json={"topic": "Why cats purr", "templates": ["bold", "karaoke"]},
                      headers=h).json()
    for variant, views in (("A", 150), ("B", 220)):
        client.post(f"/v1/experiments/{exp['id']}/observations", headers=h,
                    json={"variant": variant, "impressions": 1000, "views": views, "watch_seconds": 900.0,
                          "likes": 10})
    rec = client.get("/v1/recommendations", headers=h).json()
    assert rec["template"] == "karaoke" and rec["confidence"] == "low"
    assert rec["scores"]["karaoke"]["wins"] == 1 and rec["scores"]["bold"]["tried"] == 1
    assert client.get("/v1/recommendations", headers=other).json()["confidence"] == "none"
    assert client.get("/v1/recommendations?half_life_days=0", headers=h).status_code == 422


def test_auto_template_resolves_to_recommendation(client, make_tenant, no_enqueue):
    _, h = make_tenant("auto", plan="business")
    job = client.post("/v1/jobs", json={"topic": "Why owls hoot", "template": "auto"}, headers=h).json()
    assert job["template"] == "bold"  # no evidence yet: system default
    exp = client.post("/v1/experiments", json={"topic": "Why cats purr", "templates": ["bold", "calm"]},
                      headers=h).json()
    for variant, views in (("A", 150), ("B", 220)):
        client.post(f"/v1/experiments/{exp['id']}/observations", headers=h,
                    json={"variant": variant, "impressions": 1000, "views": views, "watch_seconds": 900.0,
                          "likes": 10})
    job = client.post("/v1/jobs", json={"topic": "Why owls hoot", "template": "auto"}, headers=h).json()
    assert job["template"] == "calm"
    batch = client.post("/v1/batches", json={"name": "b", "topics": ["one topic"], "template": "auto"},
                        headers=h).json()
    assert batch["template"] == "calm"
    assert client.post("/v1/jobs", json={"topic": "Why owls hoot", "template": "Auto"},
                       headers=h).status_code == 422
