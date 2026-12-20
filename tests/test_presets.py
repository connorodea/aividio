"""Presets and brand kits (S10): tenant-owned saved settings that fill a job's unset options at creation."""

import uuid

import pytest
from pydantic import ValidationError

import video_studio.api  # noqa: F401  (loads the app before its routers)
from video_studio import presets


@pytest.fixture
def no_enqueue(monkeypatch):
    calls = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    monkeypatch.setattr("video_studio.voices.check_choice", lambda settings, voice: None)
    return calls


def _make(client, headers, kind="preset", name="Daily", **config):
    r = client.post("/v1/presets", json={"kind": kind, "name": name, "config": config}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def _job(client, headers, expect=202, **body):
    r = client.post("/v1/jobs", json={"topic": "Automate invoice reminders", **body}, headers=headers)
    assert r.status_code == expect, r.text
    return r.json()


def test_preset_config_rejects_unknown_keys_and_bad_values():
    with pytest.raises(ValidationError):
        presets.PresetConfig.model_validate({"colour": "red"})
    with pytest.raises(ValidationError):
        presets.PresetConfig.model_validate({"speed": 5})
    with pytest.raises(ValidationError):
        presets.PresetConfig.model_validate({"caption_style": "no-such-style"})
    with pytest.raises(ValidationError):
        presets.PresetConfig.model_validate({"transition": "no-such-transition"})
    with pytest.raises(ValidationError):
        presets.PresetConfig.model_validate({"transition": "flash", "effects": False})


def test_brand_kit_colors_must_be_hex():
    ok = presets.BrandKitConfig.model_validate({"colors": {"primary": "#1A2B3C", "accent": "#fff"}})
    assert ok.colors.primary == "#1a2b3c" and ok.colors.accent == "#ffffff"
    with pytest.raises(ValidationError):
        presets.BrandKitConfig.model_validate({"colors": {"primary": "red"}})


def test_create_list_get_patch_delete(client, make_tenant):
    _, h = make_tenant()
    p = _make(client, h, name="Daily", voice="am_adam", template="minimal")
    k = _make(client, h, kind="brand_kit", name="Acme", caption_style="pop", colors={"primary": "#112233"})
    assert p["kind"] == "preset" and p["config"]["voice"] == "am_adam"
    assert k["kind"] == "brand_kit" and k["config"]["colors"]["primary"] == "#112233"

    assert {x["id"] for x in client.get("/v1/presets", headers=h).json()} == {p["id"], k["id"]}
    only = client.get("/v1/presets", params={"kind": "brand_kit"}, headers=h).json()
    assert [x["id"] for x in only] == [k["id"]]
    assert client.get(f"/v1/presets/{p['id']}", headers=h).json()["name"] == "Daily"

    r = client.patch(f"/v1/presets/{p['id']}", json={"name": "Weekly", "config": {"speed": 0.9}}, headers=h)
    assert r.status_code == 200 and r.json()["name"] == "Weekly"
    assert r.json()["config"] == {"speed": 0.9}, "config is replaced, not merged"

    assert client.delete(f"/v1/presets/{p['id']}", headers=h).status_code == 200
    assert client.get(f"/v1/presets/{p['id']}", headers=h).status_code == 404


def test_name_is_unique_per_tenant_and_kind(client, make_tenant):
    _, h = make_tenant()
    _make(client, h, name="Daily")
    r = client.post("/v1/presets", json={"kind": "preset", "name": "Daily", "config": {}}, headers=h)
    assert r.status_code == 409
    _make(client, h, kind="brand_kit", name="Daily")  # same name, other kind: fine


def test_brand_kit_config_is_checked_against_its_kind(client, make_tenant):
    _, h = make_tenant()
    r = client.post("/v1/presets", json={"kind": "brand_kit", "name": "x", "config": {"voice": "am_adam"}}, headers=h)
    assert r.status_code == 422
    r = client.post("/v1/presets", json={"kind": "preset", "name": "y", "config": {"colors": {}}}, headers=h)
    assert r.status_code == 422


def test_tenants_cannot_see_each_others_presets(client, make_tenant):
    _, a = make_tenant()
    _, b = make_tenant()
    p = _make(client, a)
    assert client.get("/v1/presets", headers=b).json() == []
    assert client.get(f"/v1/presets/{p['id']}", headers=b).status_code == 404
    assert client.patch(f"/v1/presets/{p['id']}", json={"name": "z"}, headers=b).status_code == 404
    assert client.delete(f"/v1/presets/{p['id']}", headers=b).status_code == 404
    assert client.post("/v1/jobs", json={"topic": "abc def", "preset_id": p["id"]}, headers=b).status_code == 404


def test_job_takes_preset_defaults_and_request_overrides(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    p = _make(client, h, voice="am_adam", template="minimal", caption_style="pop", speed=0.9)
    j = _job(client, h, preset_id=p["id"], voice="bf_emma")
    assert j["template"] == "minimal"
    assert j["options"]["voice"] == "bf_emma", "the request wins over the preset"
    assert j["options"]["caption_style"] == "pop" and j["options"]["speed"] == 0.9
    assert j["options"]["preset"] == {"id": p["id"], "name": "Daily", "kind": "preset"}


def test_brand_kit_fills_captions_and_preset_wins_over_it(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    k = _make(client, h, kind="brand_kit", name="Acme", caption_style="classic", caption_emoji=True)
    p = _make(client, h, caption_style="pop")
    only_kit = _job(client, h, brand_kit_id=k["id"])
    assert only_kit["options"]["caption_style"] == "classic" and only_kit["options"]["caption_emoji"] is True
    assert only_kit["options"]["brand_kit"] == {"id": k["id"], "name": "Acme", "kind": "brand_kit"}
    both = _job(client, h, brand_kit_id=k["id"], preset_id=p["id"])
    assert both["options"]["caption_style"] == "pop"


def test_wrong_kind_in_the_wrong_field_is_404(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    p = _make(client, h)
    k = _make(client, h, kind="brand_kit", name="Acme")
    assert client.post("/v1/jobs", json={"topic": "abc def", "brand_kit_id": p["id"]}, headers=h).status_code == 404
    assert client.post("/v1/jobs", json={"topic": "abc def", "preset_id": k["id"]}, headers=h).status_code == 404


def test_editing_a_preset_leaves_existing_jobs_alone(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    p = _make(client, h, voice="am_adam")
    j = _job(client, h, preset_id=p["id"])
    client.patch(f"/v1/presets/{p['id']}", json={"config": {"voice": "bf_emma"}}, headers=h)
    assert client.get(f"/v1/jobs/{j['id']}", headers=h).json()["options"]["voice"] == "am_adam"
    client.delete(f"/v1/presets/{p['id']}", headers=h)
    assert client.get(f"/v1/jobs/{j['id']}", headers=h).json()["options"]["voice"] == "am_adam"


def test_preset_not_allowed_on_upload_jobs(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    p = _make(client, h)
    r = client.post("/v1/jobs", json={"source_upload_id": str(uuid.uuid4()), "preset_id": p["id"]}, headers=h)
    assert r.status_code == 422


def test_idempotent_replay_with_same_preset_returns_same_job(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    p = _make(client, h, voice="am_adam")
    hdr = {**h, "Idempotency-Key": "k-1"}
    a = client.post("/v1/jobs", json={"topic": "abc def", "preset_id": p["id"]}, headers=hdr)
    b = client.post("/v1/jobs", json={"topic": "abc def", "preset_id": p["id"]}, headers=hdr)
    assert a.status_code == 202 and b.json()["id"] == a.json()["id"]
    other = _make(client, h, name="Other", voice="bf_emma")
    c = client.post("/v1/jobs", json={"topic": "abc def", "preset_id": other["id"]}, headers=hdr)
    assert c.status_code == 409


def test_idempotent_retry_after_preset_patch_and_delete(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    p = _make(client, h, voice="am_adam", speed=0.9)
    hdr = {**h, "Idempotency-Key": "k-edit"}
    first = client.post("/v1/jobs", json={"topic": "abc def", "preset_id": p["id"]}, headers=hdr)
    assert first.status_code == 202
    assert "_preset_defaults" not in first.json()["options"]

    patched = client.patch(f"/v1/presets/{p['id']}", json={"config": {"voice": "bf_emma", "speed": 1.2}}, headers=h)
    assert patched.status_code == 200
    after_patch = client.post("/v1/jobs", json={"topic": "abc def", "preset_id": p["id"]}, headers=hdr)
    assert after_patch.status_code == 202 and after_patch.json()["id"] == first.json()["id"]
    assert after_patch.json()["options"]["voice"] == "am_adam"

    assert client.delete(f"/v1/presets/{p['id']}", headers=h).status_code == 200
    after_delete = client.post("/v1/jobs", json={"topic": "abc def", "preset_id": p["id"]}, headers=hdr)
    assert after_delete.status_code == 202 and after_delete.json()["id"] == first.json()["id"]

    conflict = client.post("/v1/jobs", json={"topic": "abc def", "preset_id": p["id"], "voice": "bf_emma"}, headers=hdr)
    assert conflict.status_code == 409


def test_pack_transition_preset_with_effects_disabled_on_job_is_rejected(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    p = _make(client, h, transition="film-burn")
    r = client.post("/v1/jobs", json={"topic": "abc def", "preset_id": p["id"], "effects": False}, headers=h)
    assert r.status_code == 422
