import json

import httpx
import pytest
from pydantic import ValidationError

from tests.test_upload_api import upload
from tests.upload_fixtures import fake_transcriber, make_video, needs_ffmpeg
from video_studio import caption_pipeline as cp
from video_studio import caption_styles as cs
from video_studio import edit_ops as eo
from video_studio.api import TranslationCreate
from video_studio.config import get_settings
from video_studio.providers.base import ProviderError
from video_studio.providers.openrouter_script import OpenRouterScriptProvider
from video_studio.render import RenderError
from video_studio.translate import NoTranslator, translate_lines


def _model(*replies):
    """A real provider on a scripted transport; returns it and the request bodies it received."""
    seen, left = [], list(replies)

    def reply(request):
        seen.append(json.loads(request.content))
        item = left.pop(0)
        if isinstance(item, int):
            return httpx.Response(item)
        return httpx.Response(200, json={"choices": [{"message": {"content": item}}]})

    return OpenRouterScriptProvider("k", "m", client=httpx.Client(transport=httpx.MockTransport(reply))), seen


def test_translate_lines_keeps_order_and_sends_lines_as_data():
    provider, seen = _model('```json\n{"lines": ["Hola  mundo", "adiós"]}\n```')
    out = translate_lines(["Hello world", "bye"], "es", get_settings(), provider)
    assert out == ["Hola mundo", "adiós"]
    assert "Spanish" in seen[0]["messages"][0]["content"]
    assert json.loads(seen[0]["messages"][1]["content"]) == {"lines": ["Hello world", "bye"]}


def test_wrong_line_count_gets_one_retry_then_fails():
    provider, seen = _model('{"lines": ["uno"]}', '{"lines": ["uno", "dos"]}')
    assert translate_lines(["one", "two"], "es", get_settings(), provider) == ["uno", "dos"]
    assert "expected 2 lines, got 1" in seen[1]["messages"][-1]["content"]
    provider, _ = _model('{"lines": ["uno"]}', "not json")
    with pytest.raises(ProviderError, match="invalid translation"):
        translate_lines(["one", "two"], "es", get_settings(), provider)


@pytest.mark.parametrize(
    "reply, why",
    [('{"lines": ["one", "two"]}', "untranslated"), ('{"lines": ["uno", "   "]}', "empty"), (402, "402")],
)
def test_unusable_replies_are_errors(reply, why):
    provider, _ = _model(reply)
    with pytest.raises(ProviderError, match=why):
        translate_lines(["one", "two"], "es", get_settings(), provider)


def test_offline_provider_cannot_translate():
    from video_studio.providers.offline import DeterministicScriptProvider

    with pytest.raises(NoTranslator):
        translate_lines(["one"], "es", get_settings(), DeterministicScriptProvider())


def test_request_validation():
    assert TranslationCreate(language="de", captions=["  a   b "]).captions == ["a b"]
    for supported in ("ja", "zh", "ko", "ar", "he"):
        assert TranslationCreate(language=supported).language == supported
    for bad in (
        {"language": "zz"},  # unknown ISO language code
        {"language": "ES"},
        {"language": "es", "captions": []},
        {"language": "es", "captions": ["   "]},
        {"language": "es", "captions": ["x" * 201]},
        {"language": "es", "hook": "x" * 81},
    ):
        with pytest.raises(ValidationError):
            TranslationCreate(**bad)


def test_translated_pages_keep_page_times_and_share_spoken_time():
    words = (eo.Word("Hello", 1000, 1400), eo.Word("big", 1400, 1600), eo.Word("world", 1600, 2000))
    page = cs.Page(words, 1000, 2500)
    out = cp.translated_pages([page], ["Hola gran mundo"])[0]
    assert out.text == "Hola gran mundo" and (out.start_ms, out.end_ms) == (1000, 2500)
    assert out.words[0].start_ms == 1000 and out.words[-1].end_ms == 2000
    for a, b in zip(out.words, out.words[1:], strict=False):
        assert a.end_ms <= b.start_ms + 1 and a.start_ms < a.end_ms
    # a page too short to time each word still shows the whole line
    short = cs.Page((eo.Word("Hi", 0, 2),), 0, 2)
    assert cp.translated_pages([short], ["uno dos tres"])[0].text == "uno dos tres"
    with pytest.raises(RenderError, match="2 lines for 1"):
        cp.translated_pages([page], ["a", "b"])


# ---------- through the API ----------


def _generated(client, h, topic="How tides work"):
    job = client.post("/v1/jobs", json={"topic": topic}, headers=h).json()
    job = client.get(f"/v1/jobs/{job['id']}", headers=h).json()
    assert job["status"] == "succeeded", job["error"]
    return job


def _source_lines(data_dir, tenant_id, job_id):
    tl = json.loads((data_dir / "tenants" / tenant_id / "jobs" / job_id / "timeline.json").read_text())
    return [i["text"] for i in sorted(tl["items"], key=lambda i: i.get("start_ms", 0)) if i["type"] == "caption"]


@pytest.mark.db
@pytest.mark.render
def test_generated_job_translation_with_own_lines(client, make_tenant, data_dir):
    tenant_id, h = make_tenant("translator")
    parent = _generated(client, h)
    source = _source_lines(data_dir, tenant_id, parent["id"])
    lines = [f"línea número {i} señor" for i in range(len(source))]
    r = client.post(f"/v1/jobs/{parent['id']}/translations", json={"language": "es", "captions": lines}, headers=h)
    assert r.status_code == 202, r.text
    child = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    assert child["status"] == "succeeded", child["error"]
    assert child["source_job_id"] == parent["id"] and child["result"]["caption_language"] == "es"
    base = data_dir / "tenants" / tenant_id / "jobs"
    assert "línea número 0 señor" in (base / child["id"] / "captions.srt").read_text()
    narration = [json.loads((base / j / "narration.json").read_text())["sha256"] for j in (parent["id"], child["id"])]
    assert narration[0] == narration[1]
    # the translated job can be translated again, but not into the language it already has
    again = {"language": "es", "captions": lines}
    assert client.post(f"/v1/jobs/{child['id']}/translations", json=again, headers=h).status_code == 422


@pytest.mark.db
@pytest.mark.render
def test_translation_errors_and_isolation(client, make_tenant, data_dir, monkeypatch):
    tenant_id, ha = make_tenant("trans-a")
    _, hb = make_tenant("trans-b")
    parent = _generated(client, ha, "Why owls hunt")
    url = f"/v1/jobs/{parent['id']}/translations"
    n = len(_source_lines(data_dir, tenant_id, parent["id"]))
    good = {"language": "de", "captions": ["x y"] * n}
    assert client.post(url, json=good, headers=hb).status_code == 404
    assert client.post(url, json={"language": "zz"}, headers=ha).status_code == 422
    wrong = client.post(url, json={"language": "de", "captions": ["only one"] * (n + 1)}, headers=ha)
    assert wrong.status_code == 422 and f"has {n} captions" in wrong.text

    # the offline script provider writes no translations, and says so
    none = client.post(url, json={"language": "de"}, headers=ha)
    assert none.status_code == 422 and "no translation model" in none.text

    # a model failure is a plain 503 that names no server setting, and creates no job
    before = len(client.get("/v1/jobs", headers=ha).json())
    provider, _ = _model(402)
    monkeypatch.setattr("video_studio.pipeline.build_script_provider", lambda settings: provider)
    failed = client.post(url, json={"language": "de"}, headers=ha)
    assert failed.status_code == 503 and "402" not in failed.text and "OpenRouter" not in failed.text
    assert len(client.get("/v1/jobs", headers=ha).json()) == before

    # a fact-checked video keeps its report only with its own words
    jobs = data_dir / "tenants" / tenant_id / "jobs" / parent["id"]
    (jobs / "research.json").write_text("{}")
    checked = client.post(url, json=good, headers=ha)
    assert checked.status_code == 422 and "fact-checked" in checked.text
    (jobs / "research.json").unlink()

    # only a finished job can be translated
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    queued = client.post("/v1/jobs", json={"topic": "still queued"}, headers=ha).json()
    assert client.post(f"/v1/jobs/{queued['id']}/translations", json=good, headers=ha).status_code == 409


@pytest.mark.db
@pytest.mark.render
def test_generated_job_translation_by_model_writes_every_line(client, make_tenant, data_dir, monkeypatch):
    tenant_id, h = make_tenant("trans-model")
    parent = _generated(client, h, "Why rainbows form")
    source = _source_lines(data_dir, tenant_id, parent["id"])
    lines = [f"Zeile {i} größer" for i in range(len(source))]
    provider, seen = _model(json.dumps({"lines": lines}))
    monkeypatch.setattr("video_studio.pipeline.build_script_provider", lambda settings: provider)
    r = client.post(f"/v1/jobs/{parent['id']}/translations", json={"language": "de"}, headers=h)
    assert r.status_code == 202, r.text
    child = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    assert child["status"] == "succeeded", child["error"]
    assert json.loads(seen[0]["messages"][1]["content"])["lines"] == source
    assert _source_lines(data_dir, tenant_id, child["id"]) == lines


@needs_ffmpeg
@pytest.mark.db
@pytest.mark.render
def test_uploaded_video_translation_reuses_speech_and_cuts(client, make_tenant, data_dir, tmp_path, monkeypatch):
    calls = []

    def counting(settings, **_):
        fn = fake_transcriber()

        def transcribe(*a):
            calls.append(a)
            return fn(*a)

        return transcribe

    monkeypatch.setattr("video_studio.caption_pipeline.whisper_transcriber", counting)
    monkeypatch.setattr("video_studio.caption_pipeline.load_speech_model", lambda settings: None)
    tenant_id, h = make_tenant("trans-upload")
    video = make_video(tmp_path / "talk.mp4").read_bytes()
    up = upload(client, h, video)
    parent = client.post(
        "/v1/jobs", json={"source_upload_id": up["id"], "captions": {"hook_text": "Watch this"}}, headers=h
    ).json()
    parent = client.get(f"/v1/jobs/{parent['id']}", headers=h).json()
    assert parent["status"] == "succeeded", parent["error"]
    assert len(calls) == 1
    base = data_dir / "tenants" / tenant_id / "jobs"
    pages = json.loads((base / parent["id"] / "captions.json").read_text())["pages"]
    lines = [f"Größe {i} schön" for i in range(len(pages))]
    url = f"/v1/jobs/{parent['id']}/translations"
    body = {"language": "de", "captions": lines, "hook": "Schau mal"}
    r = client.post(url, json=body, headers=h)
    assert r.status_code == 202, r.text
    child = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    assert child["status"] == "succeeded", child["error"]
    res = child["result"]
    assert res["caption_language"] == "de" and res["hook"] == "Schau mal" and len(calls) == 1
    assert (res["width"], res["height"]) == (1080, 1920) and res["duration_ms"] == parent["result"]["duration_ms"]
    assert child["source_job_id"] == parent["id"] and child["source_upload_id"] == up["id"]
    srt = (base / child["id"] / "captions.srt").read_text()
    assert "Größe 0 schön" in srt and "Hello" not in srt
    assert not (base / child["id"] / "translation.json").read_text().startswith("[")
    # another tenant sees nothing; a deleted source cannot be translated
    _, other = make_tenant("trans-upload-b")
    assert client.post(url, json=body, headers=other).status_code == 404
    from sqlalchemy import update

    from video_studio.db import Upload, UploadStatus, session_scope

    with session_scope() as db:
        db.execute(update(Upload).where(Upload.id == up["id"]).values(status=UploadStatus.DELETED))
    gone = client.post(url, json=body, headers=h)
    assert gone.status_code == 409 and "no longer available" in gone.text
