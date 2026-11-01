import pytest


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_non_finite_body_is_a_422(client, make_tenant, raw):
    _, h = make_tenant()
    r = client.post("/v1/jobs", content=raw, headers={**h, "Content-Type": "application/json"})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body"]


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "1e999"])
def test_non_finite_field_is_a_422(client, make_tenant, raw):
    _, h = make_tenant()
    r = client.post("/v1/jobs", content=f'{{"topic": {raw}}}', headers={**h, "Content-Type": "application/json"})
    assert r.status_code == 422


def test_nul_byte_in_a_stored_name_is_a_422(client, make_tenant):
    _, h = make_tenant()
    r = client.post("/v1/batches", json={"name": "a\x00b", "topics": ["one two three"]}, headers=h)
    assert r.status_code == 422


def test_blank_batch_name_is_refused(client, make_tenant):
    _, h = make_tenant()
    r = client.post("/v1/batches", json={"name": "   ", "topics": ["one two three"]}, headers=h)
    assert r.status_code == 422, r.text
