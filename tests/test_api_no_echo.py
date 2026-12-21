"""SEC-9: an error response never repeats a value the caller sent, so a secret that fails validation is not echoed."""

import pytest

import video_studio.api  # noqa: F401  (loads the app before its routers)
from video_studio import channel_api
from video_studio.youtube import PublishError

pytestmark = pytest.mark.db

CH = "UC" + "a" * 22
MARKER = "SEC9-MARKER-do-not-echo-7f3a"


def _channel(client, headers):
    r = client.post("/v1/channels", json={"slug": "ops", "name": "Ops", "youtube_channel_id": CH}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_oversize_client_secret_is_not_echoed(client, make_tenant):
    _, h = make_tenant()
    cid = _channel(client, h)
    secret = MARKER + "x" * 600  # over the 512-character limit
    body = {"client_id": "cid.apps.googleusercontent.com", "client_secret": secret, "refresh_token": "rt-1"}
    r = client.put(f"/v1/channels/{cid}/credential", json=body, headers=h)
    assert r.status_code == 422
    assert MARKER not in r.text
    errors = r.json()["detail"]
    assert errors and all(set(e) == {"loc", "msg", "type"} for e in errors)
    assert ["body", "client_secret"] in [e["loc"] for e in errors]


def test_validation_error_keeps_loc_msg_type_and_drops_input(client, make_tenant):
    _, h = make_tenant()
    r = client.post("/v1/jobs", json={"topic": MARKER + "x" * 600, "template": MARKER}, headers=h)
    assert r.status_code == 422
    assert MARKER not in r.text
    errors = r.json()["detail"]
    assert errors and all(set(e) == {"loc", "msg", "type"} for e in errors)
    assert all(e["loc"] and e["msg"] and e["type"] for e in errors)
    assert ["body", "topic"] in [e["loc"] for e in errors]


def test_bad_json_body_is_not_echoed(client, make_tenant):
    _, h = make_tenant()
    raw = '{"topic": "' + MARKER + '", '  # cut short: a JSON decode error
    r = client.post("/v1/jobs", content=raw, headers={**h, "Content-Type": "application/json"})
    assert r.status_code == 422
    assert MARKER not in r.text
    assert all(set(e) == {"loc", "msg", "type"} for e in r.json()["detail"])


def test_youtube_lookup_failure_detail_stays_on_the_server(client, make_tenant, monkeypatch, caplog):
    def fail(_authorized_user):
        raise PublishError(f"lookup failed: {MARKER}")

    monkeypatch.setattr(channel_api, "_lookup", fail)
    _, h = make_tenant()
    cid = _channel(client, h)
    body = {"client_id": "cid.apps.googleusercontent.com", "client_secret": "s", "refresh_token": "rt-1"}
    with caplog.at_level("WARNING", logger="video_studio.channel_api"):
        r = client.put(f"/v1/channels/{cid}/credential", json=body, headers=h)
    assert r.status_code == 502
    assert MARKER not in r.text
    assert r.json()["detail"] == channel_api.YOUTUBE_CHECK_FAILED
    assert MARKER in caplog.text


def test_voicebox_url_with_credentials_is_not_echoed(client, make_tenant):
    _, h = make_tenant()
    body = {"base_url": "https://user:SECRET_VB_TOKEN@vb.example.com"}
    r = client.put("/v1/integrations/voicebox", json=body, headers=h)
    assert r.status_code == 422
    assert "SECRET_VB_TOKEN" not in r.text
    assert all(set(e) == {"loc", "msg", "type"} for e in r.json()["detail"])


def test_voice_problem_does_not_echo_the_voice(client, make_tenant, monkeypatch):
    from video_studio.config import get_settings

    # Kokoro is production's TTS provider; only its branch can refuse a Kokoro-shaped id that is not installed.
    monkeypatch.setattr(get_settings(), "tts_provider", "kokoro")
    _, h = make_tenant()
    voice = "af_sec9marker7f3a"  # passes the VoiceId pattern, so the voice check is what refuses it
    r = client.post("/v1/jobs", json={"topic": "Why cats purr", "voice": voice}, headers=h)
    assert r.status_code == 422
    assert "sec9marker7f3a" not in r.text
    assert "GET /v1/voices lists" in r.text  # the kokoro branch refused it
    assert all(set(e) == {"loc", "msg", "type"} for e in r.json()["detail"])


def test_channel_cadence_time_error_does_not_echo_the_time(client, make_tenant):
    _, h = make_tenant()
    cid = _channel(client, h)
    r = client.patch(f"/v1/channels/{cid}", json={"config": {"cadence": {"times": [MARKER]}}}, headers=h)
    assert r.status_code == 422
    assert MARKER not in r.text
    assert any(e["loc"][-1] == "times" for e in r.json()["detail"])


def test_script_bad_break_does_not_echo_the_break(client, make_tenant):
    _, h = make_tenant()
    script = "Hello there, this is a test. <break " + MARKER + ">"
    r = client.post("/v1/jobs", json={"topic": "Why cats purr", "script": script}, headers=h)
    assert r.status_code == 422
    assert MARKER not in r.text
    assert any(e["loc"] == ["body", "script"] for e in r.json()["detail"])


def test_unknown_experiment_template_does_not_echo_the_id(client, make_tenant):
    _, h = make_tenant("exp", plan="business")
    body = {"topic": "Why cats purr", "templates": [MARKER, "bold"]}
    r = client.post("/v1/experiments", json=body, headers=h)
    assert r.status_code == 422
    assert MARKER not in r.text
    assert all(set(e) == {"loc", "msg", "type"} for e in r.json()["detail"])


def test_fish_action_unknown_name_is_not_echoed(client, make_tenant):
    _, h = make_tenant()
    r = client.post("/v1/fish-agent/action", json={"action": MARKER}, headers=h)
    assert r.status_code == 422
    assert MARKER not in r.text
    assert "not a studio action" in r.json()["detail"]


def test_fish_action_inner_validation_is_a_422_not_a_500(client, make_tenant):
    _, h = make_tenant()
    body = {"action": "create_job", "arguments": {"topic": "Why cats purr", "template": MARKER}, "confirm": True}
    r = client.post("/v1/fish-agent/action", json=body, headers=h)
    assert r.status_code == 422, r.text
    assert MARKER not in r.text
    assert all(set(e) == {"loc", "msg", "type"} for e in r.json()["detail"])


def test_fish_session_upstream_refusal_is_not_echoed(client, make_tenant, monkeypatch):
    from video_studio.config import get_settings
    from video_studio.fish_agent import FishAgentClient, FishAgentError

    monkeypatch.setattr(get_settings(), "fish_api_key", "fk_test")

    def refuse(self, *_a, **_k):
        detail = f"Fish Audio API POST /v1/agent/sessions failed (HTTP 422): [{{'input': '{MARKER}'}}]"
        raise FishAgentError(detail, 422)

    monkeypatch.setattr(FishAgentClient, "create_session", refuse)
    _, h = make_tenant()
    r = client.post("/v1/fish-agent/session", json={"agent_id": "agent-sec9"}, headers=h)
    assert r.status_code == 422
    assert MARKER not in r.text and "agent-sec9" not in r.text


def test_fish_research_upstream_failure_is_not_echoed(client, make_tenant, monkeypatch):
    from video_studio import fish_agent_api
    from video_studio.fish_agent import FishAgentError

    def fail(*_a, **_k):
        raise FishAgentError(f"medical research failed: {MARKER}", status_code=502)

    monkeypatch.setattr(fish_agent_api, "run_voice_research", fail)
    _, h = make_tenant()
    topic = {"topic": "Why octopuses have three hearts"}
    r = client.post("/v1/research", json=topic, headers=h)
    assert r.status_code == 502 and MARKER not in r.text
    r = client.post("/v1/fish-agent/action", json={"action": "research_topic", "arguments": topic}, headers=h)
    assert r.status_code == 502 and MARKER not in r.text


def test_manual_broll_layout_is_not_echoed(client, make_tenant):
    _, h = make_tenant()
    cutaway = {"start_ms": 0, "end_ms": 3000, "query": "cats", "layout": MARKER}
    r = client.post("/v1/jobs", json={"topic": "Why cats purr", "captions": {"broll_manual": [cutaway]}}, headers=h)
    assert r.status_code == 422
    assert MARKER not in r.text
    assert all(set(e) == {"loc", "msg", "type"} for e in r.json()["detail"])


def test_voicebox_unresolvable_host_is_not_echoed(client, make_tenant, monkeypatch):
    import socket

    from video_studio.providers import netguard

    def unresolvable(host, port, *_a, **_k):
        raise socket.gaierror("no such host")

    monkeypatch.setattr(netguard, "_resolve", unresolvable)
    _, h = make_tenant()
    r = client.put("/v1/integrations/voicebox", json={"base_url": "https://sec9-unres-host.example.com"}, headers=h)
    assert r.status_code == 422
    assert "sec9-unres" not in r.text
    assert all(set(e) == {"loc", "msg", "type"} for e in r.json()["detail"])


def test_voicebox_private_address_is_not_echoed(client, make_tenant, monkeypatch):
    import socket

    from video_studio.providers import netguard

    def private(host, port, *_a, **_k):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.99.88.77", port))]

    monkeypatch.setattr(netguard, "_resolve", private)
    _, h = make_tenant()
    r = client.put("/v1/integrations/voicebox", json={"base_url": "https://sec9-priv-host.example.com"}, headers=h)
    assert r.status_code == 422
    assert "10.99.88.77" not in r.text and "sec9-priv" not in r.text
    assert "non-public" in r.json()["detail"][0]["msg"]


def test_medical_refusals_do_not_echo_substance_or_dose(client, make_tenant, monkeypatch):
    from video_studio.config import get_settings

    settings = get_settings()
    _, h = make_tenant()
    monkeypatch.setattr(settings, "research", "off")
    draft = client.post(
        "/v1/drafts",
        json={"topic": "How tides work", "script": "SEC9MARKER7f3amab pulls the sea toward the moon."},
        headers=h,
    ).json()
    clean = client.post(
        "/v1/drafts",
        json={"topic": "How tides work", "script": "The moon pulls the sea toward it every day."},
        headers=h,
    ).json()

    monkeypatch.setattr(settings, "research", "auto")
    probes = [
        ("post", "/v1/scripts", {"topic": "SEC9MARKER7f3amab overview"}),
        ("post", "/v1/scripts", {"topic": "Take 987654321mg daily"}),
        ("post", "/v1/scripts", {"topic": "Tendon care", "script": "SEC9MARKER7f3aglutide is discussed online."}),
        ("post", "/v1/drafts", {"topic": "SEC9MARKER7f3arelin overview"}),
        ("post", "/v1/drafts", {"topic": "How tides work", "script": "[SEC9MARKER7f3amab] The moon pulls the ocean."}),
        ("patch", f"/v1/drafts/{clean['id']}", {"title": "SEC9MARKER7f3amab"}),
        ("post", f"/v1/drafts/{draft['id']}/render", {}),
        ("post", "/v1/fish-agent/action", {"action": "create_draft", "arguments": {"topic": "SEC9MARKER7f3amab"}}),
    ]
    for method, url, payload in probes:
        r = getattr(client, method)(url, json=payload, headers=h)
        assert r.status_code == 422, f"{method} {url}: {r.status_code} {r.text}"
        assert "SEC9MARKER7f3a" not in r.text and "987654321" not in r.text, f"{method} {url}: {r.text}"


def test_extra_forbidden_keys_are_not_echoed_in_loc(client, make_tenant):
    _, h = make_tenant()
    r = client.post("/v1/presets", json={"kind": "preset", "name": "Daily", MARKER: "x"}, headers=h)
    assert r.status_code == 422 and MARKER not in r.text
    assert r.json()["detail"][0]["loc"] == ["body"]

    r = client.post("/v1/presets", json={"kind": "preset", "name": "Daily", "config": {MARKER: 1}}, headers=h)
    assert r.status_code == 422 and MARKER not in r.text
    assert r.json()["detail"][0]["loc"] == ["body", "config"]
    assert all(set(e) == {"loc", "msg", "type"} for e in r.json()["detail"])

    r = client.post(
        "/v1/presets",
        json={"kind": "brand_kit", "name": "Kit", "config": {"colors": {MARKER: "#ffffff"}}},
        headers=h,
    )
    assert r.status_code == 422 and MARKER not in r.text
    assert r.json()["detail"][0]["loc"] == ["body", "config", "colors"]

    r = client.post(
        "/v1/fish-agent/action",
        json={"action": "create_draft", "arguments": {"topic": "How tides work", MARKER: 1}},
        headers=h,
    )
    assert r.status_code == 422 and MARKER not in r.text
    assert all(e["loc"] and set(e) == {"loc", "msg", "type"} for e in r.json()["detail"])


def test_agent_tool_modes_unknown_key_is_not_echoed_in_loc(client, make_tenant):
    import uuid

    from video_studio.db import AgentConversation, session_scope

    tenant_id, h = make_tenant()
    with session_scope() as db:
        conv = AgentConversation(tenant_id=uuid.UUID(tenant_id), title="sec9")
        db.add(conv)
        db.flush()
        cid = str(conv.id)
    for bad_mode in ("never", "ask"):
        r = client.put(f"/v1/agent/conversations/{cid}/tool-modes", json={"modes": {MARKER: bad_mode}}, headers=h)
        assert r.status_code == 422 and MARKER not in r.text, r.text


def test_pack_transition_without_effects_does_not_echo_transition(client, make_tenant, monkeypatch):
    from pydantic import ValidationError

    from video_studio.templates import Look
    from video_studio.validation_errors import public_errors

    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    monkeypatch.setattr("video_studio.voices.check_choice", lambda settings, voice: None)
    _, h = make_tenant()

    r = client.post("/v1/jobs", json={"topic": "Why cats purr", "transition": "film-burn", "effects": False}, headers=h)
    assert r.status_code == 422 and "film-burn" not in r.text

    r = client.post(
        "/v1/presets",
        json={"kind": "preset", "name": "Pack", "config": {"transition": "film-burn", "effects": False}},
        headers=h,
    )
    assert r.status_code == 422 and "film-burn" not in r.text
    assert r.json()["detail"][0]["loc"] == ["body", "config"]

    preset = client.post(
        "/v1/presets",
        json={"kind": "preset", "name": "Burn", "config": {"transition": "film-burn"}},
        headers=h,
    ).json()
    r = client.post(
        "/v1/jobs",
        json={"topic": "Why cats purr", "preset_id": preset["id"], "effects": False},
        headers=h,
    )
    assert r.status_code == 422 and "film-burn" not in r.text

    with pytest.raises(ValidationError) as exc:
        Look(transition="film-burn", effects=False)
    assert "film-burn" not in str(public_errors(exc.value.errors()))


def test_translation_same_language_and_experiment_unknown_variant_do_not_echo(
    client, make_tenant, data_dir, monkeypatch
):
    import uuid

    from video_studio.db import Job, JobStatus, session_scope
    from video_studio.storage import job_dir

    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    tenant_id, h = make_tenant("sec9-biz", plan="business")
    with session_scope() as db:
        job = Job(
            tenant_id=uuid.UUID(tenant_id),
            topic="How tides work",
            template="bold",
            status=JobStatus.SUCCEEDED,
            result={"caption_language": "es"},
        )
        db.add(job)
        db.flush()
        jid = str(job.id)
    jdir = job_dir(data_dir, uuid.UUID(tenant_id), uuid.UUID(jid))
    jdir.mkdir(parents=True, exist_ok=True)
    (jdir / "output.mp4").write_bytes(b"mp4")

    r = client.post(f"/v1/jobs/{jid}/translations", json={"language": "es"}, headers=h)
    assert r.status_code == 422
    assert "already in es" not in r.text
    assert "already in that language" in r.text

    exp = client.post("/v1/experiments", json={"topic": "Why cats purr", "templates": ["bold", "calm"]}, headers=h)
    assert exp.status_code == 202
    obs = {"variant": "D", "impressions": 10, "views": 5, "watch_seconds": 1.0, "likes": 0}
    r = client.post(f"/v1/experiments/{exp.json()['id']}/observations", json=obs, headers=h)
    assert r.status_code == 422
    assert r.json()["detail"] == "unknown variant for this experiment"


def test_uuid_and_union_tag_validation_errors_do_not_echo_input(client, make_tenant):
    _, h = make_tenant()
    r = client.get(f"/v1/jobs/{MARKER}", headers=h)
    assert r.status_code == 422
    assert MARKER not in r.text and "`S`" not in r.text
    assert r.json()["detail"][0]["msg"] == "Input should be a valid UUID"

    r = client.post(
        "/v1/studio/projects/00000000-0000-0000-0000-000000000000/edits",
        json={"ops": [{"op": MARKER}]},
        headers=h,
    )
    assert r.status_code == 422
    assert MARKER not in r.text


def test_studio_import_and_voicebox_bad_urls_are_422_without_echo(client, make_tenant):
    _, h = make_tenant()
    for bad_url in (
        f"https://example.com:{MARKER}/a.mp4",
        f"https://[{MARKER}]/a.mp4",
        f"https://user:{MARKER}@example.com/a.mp4",
    ):
        r = client.post("/v1/studio/media/import", json={"url": bad_url}, headers=h)
        assert r.status_code == 422, f"{bad_url}: {r.status_code} {r.text}"
        assert MARKER not in r.text, f"{bad_url}: {r.text}"

    r = client.put("/v1/integrations/voicebox", json={"base_url": f"https://[{MARKER}]"}, headers=h)
    assert r.status_code == 422
    assert MARKER not in r.text
