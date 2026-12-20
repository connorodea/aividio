"""POST /v1/drafts and friends (VS-07-007): review and edit the script before rendering."""

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import pytest

import video_studio.api  # noqa: F401  (draft_api is imported through it; importing it first is circular)
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, session_scope
from video_studio.draft_api import MAX_DRAFTS_PER_TENANT, _as_markup
from video_studio.providers.base import SCRIPT_STYLES, ProviderError, Script
from video_studio.providers.offline import DeterministicScriptProvider
from video_studio.script_text import parse_script
from video_studio.storage import job_dir

SCRIPT = "[ocean at dusk] The moon pulls on the ocean.\n\n[beach] <break 1s> So the tide rises and falls twice a day."
EDITED = "The moon pulls the sea toward it.\n\nThat bulge of water is the tide you see."


@pytest.fixture
def research_auto(monkeypatch):
    monkeypatch.setenv("VS_RESEARCH", "auto")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def no_queue(monkeypatch):
    """Jobs stay queued: these tests are about the draft, not the render."""
    enqueue = mock.Mock()
    monkeypatch.setattr("video_studio.worker.enqueue", enqueue)
    return enqueue


def _draft(client, headers, **body) -> dict:
    r = client.post("/v1/drafts", json={"topic": "How tides work", **body}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def test_every_route_needs_a_key(client):
    for method, path in [
        ("post", "/v1/drafts"),
        ("get", "/v1/drafts"),
        ("get", "/v1/drafts/00000000-0000-0000-0000-000000000000"),
        ("patch", "/v1/drafts/00000000-0000-0000-0000-000000000000"),
        ("delete", "/v1/drafts/00000000-0000-0000-0000-000000000000"),
        ("post", "/v1/drafts/00000000-0000-0000-0000-000000000000/render"),
    ]:
        assert getattr(client, method)(path).status_code == 401, path


def test_create_writes_a_script_without_a_job(client, make_tenant):
    _, h = make_tenant()
    d = _draft(client, h)
    assert d["provider"] == "deterministic" and d["job_id"] is None
    assert d["title"] == "How tides work" and d["topic"] == "How tides work"
    assert parse_script(d["script"]).sentences[0] == "Here is what you need to know about how tides work."
    assert client.get("/v1/jobs", headers=h).json() == []


@pytest.mark.parametrize("style", list(SCRIPT_STYLES))
def test_each_style_changes_the_script(client, make_tenant, style):
    _, h = make_tenant()
    plain, styled = _draft(client, h), _draft(client, h, style=style)
    assert styled["style"] == style and styled["script"] != plain["script"]


def test_llm_writer_is_told_the_style():
    from video_studio.providers.openrouter_script import OpenRouterScriptProvider

    reply = {"title": "Tides", "sentences": ["One line.", "Two lines.", "Three lines."], "search_terms": []}
    http = mock.Mock()
    http.post.return_value = mock.Mock(
        status_code=200,
        is_error=False,
        is_server_error=False,
        json=lambda: {"choices": [{"message": {"content": json.dumps(reply)}}]},
    )
    OpenRouterScriptProvider("k", "m", client=http).generate("Tides", style="news")
    assert SCRIPT_STYLES["news"] in http.post.call_args.kwargs["json"]["messages"][0]["content"]
    OpenRouterScriptProvider("k", "m", client=http).generate("Tides")
    assert SCRIPT_STYLES["news"] not in http.post.call_args.kwargs["json"]["messages"][0]["content"]


def test_written_script_keeps_the_search_terms_as_notes_and_drops_stray_markup():
    text = _as_markup(Script("T", ["First [line] here.", "Second <line> here."], ["ocean [waves]", "beach"]))
    parsed = parse_script(text)
    assert parsed.sentences == ["First line here.", "Second line here."]
    assert parsed.notes == ["ocean waves", "beach"]


def test_own_script_is_stored_as_written(client, make_tenant):
    _, h = make_tenant()
    d = _draft(client, h, script=SCRIPT)
    assert d["script"] == SCRIPT and d["provider"] == "custom" and d["title"] == "How tides work"


@pytest.mark.parametrize(
    "body",
    [
        {"topic": "ab"},
        {"topic": "How tides work", "style": "poem"},
        {"topic": "How tides work", "script": "too short"},
        {"topic": "How tides work", "script": SCRIPT, "style": "news"},
    ],
)
def test_bad_create_is_422(client, make_tenant, body):
    _, h = make_tenant()
    assert client.post("/v1/drafts", json=body, headers=h).status_code == 422


def test_writer_failure_is_a_plain_503(client, make_tenant):
    _, h = make_tenant()
    with mock.patch.object(
        DeterministicScriptProvider, "generate", side_effect=ProviderError("key=secret", retryable=True)
    ):
        r = client.post("/v1/drafts", json={"topic": "How tides work"}, headers=h)
    assert r.status_code == 503 and "secret" not in r.text
    assert client.get("/v1/drafts", headers=h).json() == []


def test_medical_is_refused_at_each_step(client, make_tenant, research_auto):
    _, h = make_tenant()
    with mock.patch.object(DeterministicScriptProvider, "generate") as writer:
        r = client.post("/v1/drafts", json={"topic": "BPC-157 for tendons"}, headers=h)
    assert r.status_code == 422 and "researched for you" in r.text
    writer.assert_not_called()
    assert (
        client.post(
            "/v1/drafts", json={"topic": "Fast healing", "script": "BPC-157 heals tendons fast, they say."}, headers=h
        ).status_code
        == 422
    )
    d = _draft(client, h, script=SCRIPT)
    url = f"/v1/drafts/{d['id']}"
    assert client.patch(url, json={"script": "BPC-157 heals tendons fast, they say."}, headers=h).status_code == 422
    assert client.patch(url, json={"title": "BPC-157 dosing"}, headers=h).status_code == 422
    assert client.get(url, headers=h).json()["script"] == SCRIPT


def test_medical_written_by_the_writer_is_refused(client, make_tenant, research_auto):
    _, h = make_tenant()
    written = Script("Recovery", ["BPC-157 heals tendons fast, they say.", "It is a popular idea."], [])
    with mock.patch.object(DeterministicScriptProvider, "generate", return_value=written):
        assert client.post("/v1/drafts", json={"topic": "Fast recovery"}, headers=h).status_code == 422
    assert client.get("/v1/drafts", headers=h).json() == []


def test_edit_title_and_script(client, make_tenant):
    _, h = make_tenant()
    d = _draft(client, h)
    r = client.patch(f"/v1/drafts/{d['id']}", json={"script": EDITED}, headers=h)
    assert r.status_code == 200 and r.json()["script"] == EDITED and r.json()["title"] == d["title"]
    r = client.patch(f"/v1/drafts/{d['id']}", json={"title": "  The   tide "}, headers=h)
    assert r.json()["title"] == "The tide" and r.json()["script"] == EDITED
    assert client.get(f"/v1/drafts/{d['id']}", headers=h).json()["title"] == "The tide"


@pytest.mark.parametrize("body", [{}, {"script": "short"}, {"title": "x"}, {"topic": "new topic"}])
def test_bad_edit_is_422(client, make_tenant, body):
    _, h = make_tenant()
    d = _draft(client, h)
    assert client.patch(f"/v1/drafts/{d['id']}", json=body, headers=h).status_code == 422


def test_other_tenant_gets_404_everywhere(client, make_tenant, no_queue):
    _, a = make_tenant("a")
    _, b = make_tenant("b")
    url = f"/v1/drafts/{_draft(client, a)['id']}"
    assert client.get(url, headers=b).status_code == 404
    assert client.patch(url, json={"script": EDITED}, headers=b).status_code == 404
    assert client.delete(url, headers=b).status_code == 404
    assert client.post(f"{url}/render", json={}, headers=b).status_code == 404
    assert client.get("/v1/drafts", headers=b).json() == []
    no_queue.assert_not_called()
    assert client.get(url, headers=a).status_code == 200


def test_list_is_newest_first_and_delete_removes(client, make_tenant):
    _, h = make_tenant()
    first, second = _draft(client, h), _draft(client, h)
    assert [d["id"] for d in client.get("/v1/drafts", headers=h).json()] == [second["id"], first["id"]]
    assert client.delete(f"/v1/drafts/{first['id']}", headers=h).status_code == 204
    assert client.get(f"/v1/drafts/{first['id']}", headers=h).status_code == 404


def test_draft_limit(client, make_tenant, monkeypatch):
    _, h = make_tenant()
    monkeypatch.setattr("video_studio.draft_api.MAX_DRAFTS_PER_TENANT", 1)
    _draft(client, h)
    assert client.post("/v1/drafts", json={"topic": "How tides work"}, headers=h).status_code == 429
    assert MAX_DRAFTS_PER_TENANT > 1


def test_render_makes_a_job_with_the_edited_words(client, make_tenant, no_queue):
    _, h = make_tenant()
    d = _draft(client, h)
    client.patch(f"/v1/drafts/{d['id']}", json={"script": EDITED, "title": "The tide"}, headers=h)
    r = client.post(
        f"/v1/drafts/{d['id']}/render",
        json={"template": "minimal", "transition": "none", "effects": False, "speed": 1.1, "visuals": "stock"},
        headers=h,
    )
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["topic"] == "The tide" and job["template"] == "minimal"
    assert job["options"]["script"] == EDITED and job["options"]["speed"] == 1.1
    assert job["options"]["transition"] == "none" and job["options"]["effects"] is False
    assert client.get(f"/v1/drafts/{d['id']}", headers=h).json()["job_id"] == job["id"]
    no_queue.assert_called_once()


def test_quota_is_charged_only_at_render(client, make_tenant, no_queue):
    _, h = make_tenant(plan="free")
    before = client.get("/v1/account", headers=h).json()
    drafts = [_draft(client, h) for _ in range(5)]
    assert client.get("/v1/account", headers=h).json() == before
    assert client.post(f"/v1/drafts/{drafts[0]['id']}/render", json={}, headers=h).status_code == 202
    assert client.get("/v1/account", headers=h).json() != before


def test_over_quota_render_leaves_the_draft_unrendered(client, make_tenant, no_queue):
    from video_studio.quotas import Decision

    _, h = make_tenant()
    d = _draft(client, h)
    with mock.patch("video_studio.usage.admit", return_value=Decision(False, "monthly limit reached", 60)):
        assert client.post(f"/v1/drafts/{d['id']}/render", json={}, headers=h).status_code == 429
    assert client.get(f"/v1/drafts/{d['id']}", headers=h).json()["job_id"] is None
    assert client.post(f"/v1/drafts/{d['id']}/render", json={}, headers=h).status_code == 202


@pytest.mark.parametrize(
    "body",
    [
        {"template": "nope"},
        {"transition": "nope"},
        {"speed": 9},
        {"script": "not an option"},
        {"source_upload_id": None},
    ],
)
def test_bad_render_options_are_422_and_make_no_job(client, make_tenant, no_queue, body):
    _, h = make_tenant()
    d = _draft(client, h)
    assert client.post(f"/v1/drafts/{d['id']}/render", json=body, headers=h).status_code == 422
    assert client.get("/v1/jobs", headers=h).json() == []


def test_a_rendered_draft_is_locked(client, make_tenant, no_queue):
    _, h = make_tenant()
    d = _draft(client, h)
    job = client.post(f"/v1/drafts/{d['id']}/render", json={}, headers=h).json()
    again = client.post(f"/v1/drafts/{d['id']}/render", json={}, headers=h)
    assert again.status_code == 409 and job["id"] in again.text
    assert client.patch(f"/v1/drafts/{d['id']}", json={"script": EDITED}, headers=h).status_code == 409
    assert len(client.get("/v1/jobs", headers=h).json()) == 1


@pytest.mark.parametrize("ending", [JobStatus.FAILED, JobStatus.CANCELLED])
def test_a_failed_job_frees_the_draft_to_edit_and_render_again(client, make_tenant, no_queue, ending):
    _, h = make_tenant()
    d = _draft(client, h)
    first = client.post(f"/v1/drafts/{d['id']}/render", json={}, headers=h).json()
    with session_scope() as db:
        db.get(Job, uuid.UUID(first["id"])).status = ending
    assert client.patch(f"/v1/drafts/{d['id']}", json={"script": EDITED}, headers=h).status_code == 200
    second = client.post(f"/v1/drafts/{d['id']}/render", json={}, headers=h)
    assert second.status_code == 202 and second.json()["id"] != first["id"]
    assert second.json()["options"]["script"] == EDITED
    assert client.get(f"/v1/drafts/{d['id']}", headers=h).json()["job_id"] == second.json()["id"]


def test_queue_down_then_render_again_works(client, make_tenant, monkeypatch):
    _, h = make_tenant()
    d = _draft(client, h)
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock(side_effect=RuntimeError("redis down")))
    assert client.post(f"/v1/drafts/{d['id']}/render", json={}, headers=h).status_code == 503
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    assert client.post(f"/v1/drafts/{d['id']}/render", json={}, headers=h).status_code == 202


def test_two_renders_at_once_make_one_job(client, make_tenant, no_queue):
    _, h = make_tenant()
    d = _draft(client, h)
    with ThreadPoolExecutor(2) as pool:
        codes = sorted(
            pool.map(lambda _: client.post(f"/v1/drafts/{d['id']}/render", json={}, headers=h).status_code, range(2))
        )
    assert codes == [202, 409]
    assert len(client.get("/v1/jobs", headers=h).json()) == 1


@pytest.mark.render
def test_rendered_narration_is_the_edited_text(client, make_tenant):
    """Eager worker: the real pipeline runs inside the render request."""
    tenant_id, h = make_tenant()
    d = _draft(client, h)
    client.patch(f"/v1/drafts/{d['id']}", json={"script": EDITED}, headers=h)
    job = client.post(f"/v1/drafts/{d['id']}/render", json={}, headers=h).json()
    done = client.get(f"/v1/jobs/{job['id']}", headers=h).json()
    assert done["status"] == "succeeded", done
    folder = job_dir(get_settings().data_dir, uuid.UUID(tenant_id), uuid.UUID(job["id"]))
    script = json.loads((folder / "script.json").read_text())
    assert script["provider"] == "custom"
    assert script["sentences"] == ["The moon pulls the sea toward it.", "That bulge of water is the tide you see."]
