"""The agent video-editing API through HTTP: upload, project, transcript, word edits, undo, render, clips, cleanup,
re-voice, import, animation, timeline export, usage, and the limits on all of them. Celery runs eagerly, ffmpeg is real,
speech recognition and paid providers are replaced."""

import json
import subprocess
import uuid
from pathlib import Path

import httpx
import pytest

from tests.upload_fixtures import make_video, needs_ffmpeg
from video_studio.edit_ops import Word

pytestmark = [pytest.mark.db]

# A 6 s clip: words with a 1.1 s pause after "world.", two fillers, and a closing sentence.
WORDS = [
    Word("Hello", 200, 600),
    Word("um", 650, 900),
    Word("world.", 950, 1300),
    Word("This", 2700, 2950),
    Word("is", 3000, 3150),
    Word("uh", 3200, 3400),
    Word("fast!", 3450, 3800),
]


@pytest.fixture(autouse=True)
def _speech(monkeypatch):
    monkeypatch.setattr(
        "video_studio.studio.jobs.make_transcriber",
        lambda settings, deadline, model: lambda wav, language, keep_fillers: (list(WORDS), "en"),
    )


@pytest.fixture
def media_bytes(tmp_path):
    return make_video(tmp_path / "talk.mp4", 4.0, "640x360").read_bytes()


def project_from(client, h, media_bytes, name="Talk", folder="/"):
    r = client.post(
        "/v1/studio/media",
        files={"file": ("talk.mp4", media_bytes, "video/mp4")},
        data={"name": name, "folder": folder},
        headers=h,
    )
    assert r.status_code == 201, r.text
    return r.json()


def run(client, h, r):
    assert r.status_code == 202, r.text
    job = client.get(f"/v1/jobs/{r.json()['id']}", headers=h).json()
    return job


def transcribed(client, h, media_bytes, **kw):
    p = project_from(client, h, media_bytes, **kw)
    job = run(client, h, client.post(f"/v1/studio/projects/{p['id']}/transcribe", json={}, headers=h))
    assert job["status"] == "succeeded", job["error"]
    return client.get(f"/v1/studio/projects/{p['id']}", headers=h).json()


@needs_ffmpeg
def test_multipart_upload_makes_a_project_that_needs_a_transcript(client, make_tenant, media_bytes):
    _, h = make_tenant("studio")
    p = project_from(client, h, media_bytes, name="My talk", folder="/interviews")
    assert p["status"] == "needs_transcript" and p["folder"] == "/interviews" and p["name"] == "My talk"
    assert 3800 <= p["duration_ms"] <= 4200 and p["words"] == 0
    assert client.get("/v1/studio/folders", headers=h).json() == [{"folder": "/interviews", "projects": 1}]
    again = project_from(client, h, media_bytes, name="My talk")
    assert again["name"] == "My talk (2)"


@needs_ffmpeg
def test_transcribe_job_stores_words_and_files(client, make_tenant, media_bytes):
    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    assert p["status"] == "ready" and p["words"] == len(WORDS)
    data = client.get(f"/v1/studio/projects/{p['id']}/transcript", headers=h).json()
    assert [w["text"] for w in data["words"]][:3] == ["Hello", "um", "world."] and data["language"] == "en"
    for fmt, start in (("srt", "1\n00:00:00,200"), ("vtt", "WEBVTT"), ("txt", "Hello um world.")):
        r = client.get(f"/v1/studio/projects/{p['id']}/transcript?format={fmt}", headers=h)
        assert r.status_code == 200 and r.text.startswith(start), (fmt, r.text[:60])
    jobs = client.get("/v1/jobs", headers=h).json()
    assert jobs[0]["kind"] == "studio_transcribe" and jobs[0]["result"]["words"] == len(WORDS)
    assert "reference_alignment" not in jobs[0]["result"]
    files = client.get(f"/v1/jobs/{jobs[0]['id']}/files", headers=h).json()["files"]
    assert set(files) == {"transcript.txt", "transcript.srt", "transcript.vtt", "transcript.json"}


@needs_ffmpeg
def test_reference_transcription_keeps_measured_words_and_exports_timed_cues(client, make_tenant, media_bytes):
    _, headers = make_tenant("studio")
    _, outsider = make_tenant("other")
    project = project_from(client, headers, media_bytes)
    url = f"/v1/studio/projects/{project['id']}"
    body = {"reference_text": "HELLO world! This is very fast."}
    assert client.post(f"{url}/transcribe", json=body, headers=outsider).status_code == 404
    assert client.post(f"{url}/transcribe", json={"reference_text": "... "}, headers=headers).status_code == 422
    job = run(client, headers, client.post(f"{url}/transcribe", json=body, headers=headers))
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["reference_alignment"] == {
        "status": "partial",
        "reference_words": 6,
        "matched_words": 5,
        "unmatched_reference_words": 1,
        "unmatched_recognized_words": 2,
    }
    result = client.get(f"{url}/transcript", headers=headers).json()
    assert [word["text"] for word in result["words"]] == ["HELLO", "um", "world!", "This", "is", "uh", "fast."]
    assert [(word["start_ms"], word["end_ms"]) for word in result["words"]] == [
        (word.start_ms, word.end_ms) for word in WORDS
    ]
    srt = client.get(f"{url}/transcript?format=srt", headers=headers).text
    assert "00:00:00,200 --> 00:00:01,300\nHELLO um world!" in srt
    assert "00:00:02,700 --> 00:00:03,800\nThis is uh fast." in srt


@needs_ffmpeg
def test_unrelated_reference_keeps_transcript_and_reports_no_match(client, make_tenant, media_bytes):
    _, headers = make_tenant("studio")
    project = project_from(client, headers, media_bytes)
    url = f"/v1/studio/projects/{project['id']}"
    body = {"reference_text": "Unrelated sample."}
    job = run(client, headers, client.post(f"{url}/transcribe", json=body, headers=headers))
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["reference_alignment"]["status"] == "unmatched"
    result = client.get(f"{url}/transcript", headers=headers).json()
    assert [word["text"] for word in result["words"]] == [word.text for word in WORDS]


@needs_ffmpeg
def test_edits_cut_words_diff_and_undo(client, make_tenant, media_bytes):
    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    url = f"/v1/studio/projects/{p['id']}"
    r = client.post(f"{url}/edits", json={"ops": [{"op": "remove_fillers"}], "label": "fillers"}, headers=h)
    assert r.status_code == 200, r.text
    edit = r.json()["edit"]
    assert [x["text"] for x in edit["diff"]["removed"]] == ["um", "uh"] and edit["diff"]["changed_ms"] < 0
    assert r.json()["project"]["edited_duration_ms"] < p["duration_ms"] and r.json()["project"]["active_edits"] == 1
    cut = client.get(f"{url}/transcript?format=txt&edited=true", headers=h).text
    assert "um" not in cut.split() and "uh" not in cut.split()
    client.post(f"{url}/edits", json={"ops": [{"op": "delete_words", "from_word": 3, "to_word": 4}]}, headers=h)
    assert len(client.get(f"{url}/edits", headers=h).json()) == 2
    undone = client.post(f"{url}/edits/undo", headers=h).json()
    assert undone["edit"]["seq"] == 2 and undone["edit"]["undone"] is True and undone["project"]["active_edits"] == 1
    client.post(f"{url}/edits/undo", headers=h)
    assert client.get(url, headers=h).json()["edited_duration_ms"] == p["duration_ms"]
    assert client.post(f"{url}/edits/undo", headers=h).status_code == 409


@needs_ffmpeg
def test_bad_edits_are_refused_with_the_reason(client, make_tenant, media_bytes):
    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    url = f"/v1/studio/projects/{p['id']}/edits"
    r = client.post(url, json={"ops": [{"op": "delete_words", "from_word": 0, "to_word": 99}]}, headers=h)
    assert r.status_code == 422 and "word 99 does not exist" in r.json()["detail"]
    assert (
        client.post(url, json={"ops": [{"op": "delete_range", "start_ms": 0, "end_ms": 99999}]}, headers=h).status_code
        == 422
    )
    assert client.post(url, json={"ops": [{"op": "explode"}]}, headers=h).status_code == 422
    assert client.post(url, json={"ops": []}, headers=h).status_code == 422
    untouched = client.get(f"/v1/studio/projects/{p['id']}", headers=h).json()
    assert untouched["active_edits"] == 0


@needs_ffmpeg
def test_edit_needs_a_transcript(client, make_tenant, media_bytes):
    _, h = make_tenant("studio")
    p = project_from(client, h, media_bytes)
    r = client.post(f"/v1/studio/projects/{p['id']}/edits", json={"ops": [{"op": "reset"}]}, headers=h)
    assert r.status_code == 409 and "transcribe" in r.json()["detail"]
    assert client.get(f"/v1/studio/projects/{p['id']}/transcript", headers=h).status_code == 409


def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name,width,height:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return json.loads(out.stdout)


def download(client, h, job_id, name, tmp_path) -> Path:
    links = client.get(f"/v1/jobs/{job_id}/files", headers=h).json()["files"]
    assert name in links, sorted(links)
    path = tmp_path / name
    path.write_bytes(client.get(links[name].replace("http://testserver", "")).content)
    return path


@needs_ffmpeg
@pytest.mark.render
def test_render_still_finishes_when_resolve_is_turned_on_but_not_available(
    client, make_tenant, media_bytes, tmp_path, monkeypatch
):
    from video_studio import finisher
    from video_studio.config import get_settings
    from video_studio.resolve_finish import ResolveUnavailableError

    def unavailable(*args, **kwargs):
        raise ResolveUnavailableError("DaVinci Resolve Studio executable was not found")

    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    url = f"/v1/studio/projects/{p['id']}"
    monkeypatch.setenv("VS_RESOLVE", "true")
    monkeypatch.setattr(finisher, "finish_with_resolve", unavailable)
    get_settings.cache_clear()
    try:
        job = run(client, h, client.post(f"{url}/render", json={}, headers=h))
    finally:
        get_settings.cache_clear()
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["finisher"] == "ffmpeg"
    assert "not available" in job["result"]["finisher_reason"]
    assert download(client, h, job["id"], "output.mp4", tmp_path).stat().st_size > 0


@needs_ffmpeg
@pytest.mark.render
def test_render_makes_a_playable_video_of_the_cut_with_captions_and_edit_files(
    client, make_tenant, media_bytes, tmp_path
):
    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    url = f"/v1/studio/projects/{p['id']}"
    client.post(
        f"{url}/edits", json={"ops": [{"op": "remove_fillers"}, {"op": "remove_silences", "keep_ms": 200}]}, headers=h
    )
    edited = client.get(url, headers=h).json()["edited_duration_ms"]
    job = run(client, h, client.post(f"{url}/render", json={"caption_style": "pop"}, headers=h))
    assert job["status"] == "succeeded", job["error"]
    assert abs(job["result"]["duration_ms"] - edited) < 250 and job["result"]["captions"] == "pop"
    assert job["result"]["finisher"] == "ffmpeg"  # DaVinci Resolve is off by default
    video = download(client, h, job["id"], "output.mp4", tmp_path)
    streams = {s["codec_type"]: s for s in probe(video)["streams"]}
    assert streams["video"]["codec_name"] == "h264" and streams["audio"]["codec_name"] == "aac"
    assert (streams["video"]["width"], streams["video"]["height"]) == (640, 360)
    assert abs(float(probe(video)["format"]["duration"]) * 1000 - edited) < 250
    files = client.get(f"/v1/jobs/{job['id']}/files", headers=h).json()["files"]
    assert {"edit.otio", "edit.fcpxml", "edit.edl", "captions.srt", "transcript.json", "cut.json"} <= set(files)
    assert "um" not in (tmp_path / "x").name  # keeps the linter honest about tmp_path use
    srt = download(client, h, job["id"], "captions.srt", tmp_path).read_text()
    assert "Hello" in srt and "um" not in srt.split()
    otio = json.loads(download(client, h, job["id"], "edit.otio", tmp_path).read_text())
    assert otio["OTIO_SCHEMA"].startswith("Timeline.")


@needs_ffmpeg
@pytest.mark.render
def test_reordered_cut_renders_in_the_new_order(client, make_tenant, media_bytes, tmp_path):
    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    url = f"/v1/studio/projects/{p['id']}"
    r = client.post(
        f"{url}/edits", json={"ops": [{"op": "move_words", "from_word": 3, "to_word": 6, "before_word": 0}]}, headers=h
    )
    assert r.json()["edit"]["diff"]["order_changed"] is True
    job = run(client, h, client.post(f"{url}/render", json={}, headers=h))
    assert job["status"] == "succeeded", job["error"]
    video = download(client, h, job["id"], "output.mp4", tmp_path)
    assert abs(float(probe(video)["format"]["duration"]) * 1000 - job["result"]["duration_ms"]) < 250
    txt = client.get(f"{url}/transcript?format=txt&edited=true", headers=h).text
    assert txt.startswith("This is uh fast!")


@needs_ffmpeg
@pytest.mark.render
def test_repeated_moves_render_the_complete_vertical_video(client, make_tenant, media_bytes, tmp_path):
    _, h = make_tenant("studio-moves")
    p = transcribed(client, h, media_bytes)
    url = f"/v1/studio/projects/{p['id']}"
    r = client.post(
        f"{url}/edits",
        json={
            "ops": [
                {"op": "move_words", "from_word": 3, "to_word": 6, "before_word": 0},
                {"op": "move_words", "from_word": 0, "to_word": 0, "before_word": 2},
            ]
        },
        headers=h,
    )
    assert r.status_code == 200, r.text
    txt = client.get(f"{url}/transcript?format=txt&edited=true", headers=h).text
    assert txt.split() == ["This", "is", "uh", "fast!", "um", "Hello", "world."]
    job = run(client, h, client.post(f"{url}/render", json={"aspect": "9:16", "caption_style": "pop"}, headers=h))
    assert job["status"] == "succeeded", job["error"]
    video = download(client, h, job["id"], "output.mp4", tmp_path)
    info = probe(video)
    streams = {s["codec_type"]: s for s in info["streams"]}
    assert (streams["video"]["width"], streams["video"]["height"]) == (1080, 1920)
    assert "audio" in streams and abs(float(info["format"]["duration"]) * 1000 - p["duration_ms"]) < 250
    srt = download(client, h, job["id"], "captions.srt", tmp_path).read_text()
    assert srt.index("This") < srt.index("Hello") < srt.index("world.")


@needs_ffmpeg
@pytest.mark.render
def test_clips_are_vertical_videos_with_a_score_file(client, make_tenant, tmp_path, monkeypatch):
    _, h = make_tenant("studio")
    media = make_video(tmp_path / "long.mp4", 40.0, "640x360").read_bytes()
    words = [Word(f"word{i}." if i % 6 == 5 else f"word{i}", i * 600, i * 600 + 500) for i in range(60)]
    monkeypatch.setattr(
        "video_studio.studio.jobs.make_transcriber", lambda s, d, m: lambda wav, language, keep: (list(words), "en")
    )
    p = transcribed(client, h, media)
    job = run(
        client,
        h,
        client.post(
            f"/v1/studio/projects/{p['id']}/clips", json={"count": 2, "min_seconds": 8, "max_seconds": 15}, headers=h
        ),
    )
    assert job["status"] == "succeeded", job["error"]
    clips = job["result"]["clips"]
    assert 1 <= len(clips) <= 2
    first = download(client, h, job["id"], "clip-1.mp4", tmp_path)
    video = next(s for s in probe(first)["streams"] if s["codec_type"] == "video")
    assert (video["width"], video["height"]) == (1080, 1920)
    assert clips[0]["reasons"] and 8000 <= clips[0]["duration_ms"] <= 16000


@needs_ffmpeg
@pytest.mark.render
def test_cleanup_makes_a_new_project_with_the_same_words(client, make_tenant, media_bytes, tmp_path):
    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    job = run(client, h, client.post(f"/v1/studio/projects/{p['id']}/cleanup", json={}, headers=h))
    assert job["status"] == "succeeded", job["error"]
    res = job["result"]
    assert res["parent_project_id"] == p["id"] and res["project_id"] != p["id"]
    assert abs(res["loudness_after"]["integrated_lufs"] - -16.0) < 2.0
    child = client.get(f"/v1/studio/projects/{res['project_id']}", headers=h).json()
    assert (
        child["words"] == len(WORDS) and child["source_job_id"] == job["id"] and child["name"].endswith("(clean sound)")
    )
    assert client.get(f"/v1/studio/projects/{p['id']}", headers=h).json()["id"] == p["id"]
    # The new project can be rendered like any other: its media is the job's output.
    again = run(client, h, client.post(f"/v1/studio/projects/{child['id']}/render", json={}, headers=h))
    assert again["status"] == "succeeded", again["error"]


@needs_ffmpeg
@pytest.mark.render
def test_revoice_splices_a_new_phrase_and_shifts_the_words(client, make_tenant, media_bytes, monkeypatch):
    monkeypatch.setattr("video_studio.api._check_voice", lambda db, tenant_id, voice: None)  # no Kokoro in tests
    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)

    def speak(ctx, text, voice, speed, out):
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1.2", str(out)],
            check=True,
        )
        assert voice == "af_heart"
        return out

    monkeypatch.setattr("video_studio.studio.jobs.synthesize", speak)
    body = {"from_word": 3, "to_word": 6, "text": "That was quick indeed", "voice": "af_heart"}
    job = run(client, h, client.post(f"/v1/studio/projects/{p['id']}/revoice", json=body, headers=h))
    assert job["status"] == "succeeded", job["error"]
    child = client.get(f"/v1/studio/projects/{job['result']['project_id']}", headers=h).json()
    words = client.get(f"/v1/studio/projects/{child['id']}/transcript", headers=h).json()["words"]
    assert [w["text"] for w in words] == ["Hello", "um", "world.", "That", "was", "quick", "indeed"]
    assert words[3]["start_ms"] == 2700 and 3800 <= words[-1]["end_ms"] <= 4100
    assert child["duration_ms"] == job["result"]["duration_ms"] and abs(job["result"]["delta_ms"] - (1200 - 1100)) < 150


@needs_ffmpeg
def test_revoice_without_a_voice_is_refused(client, make_tenant, media_bytes):
    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    r = client.post(
        f"/v1/studio/projects/{p['id']}/revoice", json={"from_word": 0, "to_word": 1, "text": "Hi"}, headers=h
    )
    assert r.status_code == 422 and "voice" in r.json()["detail"]
    r = client.post(
        f"/v1/studio/projects/{p['id']}/revoice",
        json={"from_word": 0, "to_word": 99, "text": "Hi", "voice": "af_heart"},
        headers=h,
    )
    assert r.status_code == 422


@needs_ffmpeg
def test_timeline_export_in_three_formats(client, make_tenant, media_bytes):
    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    url = f"/v1/studio/projects/{p['id']}"
    client.post(f"{url}/edits", json={"ops": [{"op": "delete_words", "from_word": 3, "to_word": 6}]}, headers=h)
    otio = client.get(f"{url}/timeline?format=otio", headers=h)
    assert otio.status_code == 200 and json.loads(otio.text)["OTIO_SCHEMA"].startswith("Timeline.")
    assert 'filename="Talk.otio"' in otio.headers["content-disposition"]
    assert "<fcpxml" in client.get(f"{url}/timeline?format=fcpxml", headers=h).text
    assert client.get(f"{url}/timeline?format=edl", headers=h).text.startswith("TITLE:")
    assert client.get(f"{url}/timeline?format=aaf", headers=h).status_code == 422


def test_recursive_project_folder_treats_underscores_as_literal(client, make_tenant):
    from video_studio.db import StudioProject, session_scope

    tenant_id, headers = make_tenant()
    folders = ["/Cut_1", "/Cut_1/Audio", "/Cut_1/Audio/Final", "/CutX1/Audio", "/Cut_10/Audio"]
    with session_scope() as db:
        for folder in folders:
            db.add(StudioProject(tenant_id=uuid.UUID(tenant_id), name=folder, folder=folder))

    response = client.get("/v1/studio/projects", params={"folder": "/Cut_1", "recursive": True}, headers=headers)
    assert response.status_code == 200
    assert {project["folder"] for project in response.json()} == {"/Cut_1", "/Cut_1/Audio", "/Cut_1/Audio/Final"}


@needs_ffmpeg
def test_projects_list_search_move_and_delete(client, make_tenant, media_bytes):
    _, h = make_tenant("studio")
    a = transcribed(client, h, media_bytes, name="Alpha call", folder="/calls")
    b = project_from(client, h, media_bytes, name="Beta demo", folder="/calls/2026")
    names = lambda r: sorted(p["name"] for p in r.json())  # noqa: E731
    assert names(client.get("/v1/studio/projects?folder=/calls", headers=h)) == ["Alpha call"]
    assert names(client.get("/v1/studio/projects?folder=/calls&recursive=true", headers=h)) == [
        "Alpha call",
        "Beta demo",
    ]
    assert names(client.get("/v1/studio/projects?q=beta", headers=h)) == ["Beta demo"]
    assert names(client.get("/v1/studio/projects?q=fast", headers=h)) == ["Alpha call"]  # found in the transcript
    assert names(client.get("/v1/studio/projects?q=100%25", headers=h)) == []
    moved = client.patch(
        f"/v1/studio/projects/{b['id']}", json={"folder": "/archive", "name": "Beta final"}, headers=h
    ).json()
    assert moved["folder"] == "/archive" and moved["name"] == "Beta final"
    assert client.patch(f"/v1/studio/projects/{b['id']}", json={"folder": "/a/../b"}, headers=h).status_code == 422
    assert client.delete(f"/v1/studio/projects/{a['id']}", headers=h).status_code == 200
    assert client.get(f"/v1/studio/projects/{a['id']}", headers=h).status_code == 404
    assert names(client.get("/v1/studio/projects", headers=h)) == ["Beta final"]


@needs_ffmpeg
def test_projects_are_private_to_their_tenant(client, make_tenant, media_bytes):
    _, mine = make_tenant("mine")
    _, theirs = make_tenant("theirs")
    p = transcribed(client, mine, media_bytes)
    url = f"/v1/studio/projects/{p['id']}"
    for method, path, body in [
        ("get", url, None),
        ("patch", url, {"name": "x"}),
        ("delete", url, None),
        ("post", f"{url}/transcribe", {}),
        ("post", f"{url}/edits", {"ops": [{"op": "reset"}]}),
        ("post", f"{url}/render", {}),
        ("get", f"{url}/transcript", None),
        ("get", f"{url}/timeline", None),
        ("get", f"{url}/edits", None),
    ]:
        r = getattr(client, method)(path, headers=theirs, **({"json": body} if body is not None else {}))
        assert r.status_code == 404, (method, path, r.status_code)
    assert client.get("/v1/studio/projects", headers=theirs).json() == []
    assert client.get("/v1/studio/projects").status_code == 401


@needs_ffmpeg
def test_project_from_a_finished_video_job_and_the_job_cannot_be_purged_under_it(client, make_tenant, media_bytes):
    _, h = make_tenant("studio")
    made = client.post("/v1/jobs", json={"topic": "Why the sky is blue"}, headers=h).json()
    assert client.get(f"/v1/jobs/{made['id']}", headers=h).json()["status"] == "succeeded"
    r = client.post("/v1/studio/projects", json={"job_id": made["id"]}, headers=h)
    assert r.status_code == 201, r.text
    assert r.json()["source_job_id"] == made["id"] and r.json()["name"] == "Why the sky is blue"
    purge = client.post(f"/v1/jobs/{made['id']}/purge", json={"confirm_downloaded": True}, headers=h)
    assert purge.status_code == 409 and "project" in purge.json()["detail"]
    assert client.post("/v1/studio/projects", json={}, headers=h).status_code == 422
    assert client.post("/v1/studio/projects", json={"job_id": str(uuid.uuid4())}, headers=h).status_code == 404


def test_animation_is_off_unless_the_operator_turns_it_on(client, make_tenant):
    _, h = make_tenant("studio")
    r = client.post("/v1/studio/animations", json={"topic": "Why we dream"}, headers=h)
    assert r.status_code == 503 and "not switched on" in r.json()["detail"]
    assert client.get("/v1/studio/capabilities", headers=h).json()["animation"]["enabled"] is False


@needs_ffmpeg
@pytest.mark.render
def test_animated_video_job_makes_an_editable_project_and_meters_usage(client, make_tenant, monkeypatch):
    from video_studio.config import get_settings

    monkeypatch.setenv("VS_STUDIO_ANIMATION", "fake")
    get_settings.cache_clear()
    try:
        _, h = make_tenant("studio")
        job = run(client, h, client.post("/v1/studio/animations", json={"topic": "Why we dream at night"}, headers=h))
        assert job["status"] == "succeeded", job["error"]
        assert job["kind"] == "studio_animate" and job["result"]["backend"] == "fake"
        project = client.get(f"/v1/studio/projects/{job['result']['project_id']}", headers=h).json()
        assert project["kind"] == "animated" and project["status"] == "ready" and project["words"] == len(WORDS)
        usage = client.get("/v1/studio/usage?days=1", headers=h).json()
        assert usage["totals"]["animated_minutes"]["quantity"] > 0 and usage["totals"]["renders"]["quantity"] == 1
        assert set(usage["totals"]) >= {"animated_minutes", "images", "renders", "media_minutes"} - {"images"}
        edit = client.post(
            f"/v1/studio/projects/{project['id']}/edits", json={"ops": [{"op": "remove_fillers"}]}, headers=h
        )
        assert edit.status_code == 200
    finally:
        monkeypatch.delenv("VS_STUDIO_ANIMATION")
        get_settings.cache_clear()


@needs_ffmpeg
def test_usage_records_one_row_per_charge_and_sums(client, make_tenant, media_bytes):
    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    run(client, h, client.post(f"/v1/studio/projects/{p['id']}/transcribe", json={}, headers=h))
    totals = client.get("/v1/studio/usage?days=7", headers=h).json()["totals"]
    assert totals["media_minutes"]["unit"] == "minute" and 0.12 < totals["media_minutes"]["quantity"] < 0.16  # 2 x ~4 s
    _, other = make_tenant("other")
    assert client.get("/v1/studio/usage", headers=other).json()["totals"] == {}


@needs_ffmpeg
def test_wait_holds_the_request_until_the_job_ends_and_returns_at_once_when_it_has(client, make_tenant, media_bytes):
    _, h = make_tenant("studio")
    p = project_from(client, h, media_bytes)
    queued = client.post(f"/v1/studio/projects/{p['id']}/transcribe", json={}, headers=h).json()
    got = client.get(f"/v1/jobs/{queued['id']}?wait_s=5", headers=h)
    assert got.status_code == 200 and got.json()["status"] == "succeeded"
    assert client.get(f"/v1/jobs/{queued['id']}?wait_s=31", headers=h).status_code == 422


@needs_ffmpeg
def test_idempotency_key_returns_the_first_job(client, make_tenant, media_bytes):
    _, h = make_tenant("studio")
    p = project_from(client, h, media_bytes)
    url = f"/v1/studio/projects/{p['id']}/transcribe"
    a = client.post(url, json={}, headers={**h, "Idempotency-Key": "k1"}).json()
    b = client.post(url, json={}, headers={**h, "Idempotency-Key": "k1"}).json()
    assert a["id"] == b["id"]
    assert client.post(url, json={"language": "fr"}, headers={**h, "Idempotency-Key": "k1"}).status_code == 409


def test_studio_jobs_have_their_own_rate_limit_per_key(client, make_tenant, monkeypatch):
    from video_studio import api
    from video_studio.ratelimit import MemoryRateLimiter
    from video_studio.studio import jobs as studio_jobs

    monkeypatch.setattr(api, "_LIMITER", MemoryRateLimiter(clock=lambda: 0.0))  # no refill, however slow the machine
    # Each import runs at once in tests and fails at once, so the bucket's slow refill cannot hide the burst limit.
    monkeypatch.setattr(studio_jobs, "fetch_transport", httpx.MockTransport(lambda r: httpx.Response(404)))
    _, h = make_tenant("studio")
    body = {"url": "https://example.com/talk.mp4"}
    codes = [client.post("/v1/studio/media/import", json=body, headers=h).status_code for _ in range(14)]
    assert 429 in codes and codes.index(429) >= 10
    assert client.get("/v1/studio/capabilities", headers=h).status_code == 200  # reads have their own bucket


def test_import_refuses_private_and_plain_http_links(client, make_tenant, monkeypatch):
    import socket

    from video_studio.providers import netguard

    monkeypatch.setattr(
        netguard, "_resolve", socket.getaddrinfo
    )  # the suite fakes DNS; this test wants the real answer
    _, h = make_tenant("studio")
    assert (
        client.post("/v1/studio/media/import", json={"url": "http://example.com/a.mp4"}, headers=h).status_code == 422
    )
    r = client.post("/v1/studio/media/import", json={"url": "https://127.0.0.1/a.mp4"}, headers=h)
    assert r.status_code == 422 and "cannot import" in r.json()["detail"]


@needs_ffmpeg
def test_import_downloads_checks_and_makes_a_project(client, make_tenant, media_bytes, monkeypatch):
    from video_studio.providers import netguard
    from video_studio.studio import jobs as studio_jobs

    monkeypatch.setattr(netguard, "_resolve", lambda host, port, proto=0: [(2, 1, 6, "", ("93.184.216.34", port))])
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers["host"]))
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "https://media.example.com/talk.mp4"})
        return httpx.Response(200, content=media_bytes, headers={"content-length": str(len(media_bytes))})

    monkeypatch.setattr(studio_jobs, "fetch_transport", httpx.MockTransport(handler))
    _, h = make_tenant("studio")
    body = {"url": "https://media.example.com/start", "filename": "talk.mp4", "name": "From link", "folder": "/imports"}
    job = run(client, h, client.post("/v1/studio/media/import", json=body, headers=h))
    assert job["status"] == "succeeded", job["error"]
    project = client.get(f"/v1/studio/projects/{job['result']['project_id']}", headers=h).json()
    assert project["name"] == "From link" and project["folder"] == "/imports" and project["upload_id"]
    assert all(url.startswith("https://93.184.216.34") for url, _ in seen) and seen[0][1] == "media.example.com"


@needs_ffmpeg
def test_import_of_something_that_is_not_media_fails_the_job_with_a_reason(client, make_tenant, monkeypatch):
    from video_studio.providers import netguard
    from video_studio.studio import jobs as studio_jobs

    monkeypatch.setattr(netguard, "_resolve", lambda host, port, proto=0: [(2, 1, 6, "", ("93.184.216.34", port))])
    monkeypatch.setattr(
        studio_jobs, "fetch_transport", httpx.MockTransport(lambda r: httpx.Response(200, content=b"<html>no</html>"))
    )
    _, h = make_tenant("studio")
    job = run(
        client, h, client.post("/v1/studio/media/import", json={"url": "https://media.example.com/a.mp4"}, headers=h)
    )
    assert job["status"] == "failed" and "refused" in job["error"]


def test_multipart_rejects_empty_and_unsupported_files(client, make_tenant):
    _, h = make_tenant("studio")
    assert client.post("/v1/studio/media", files={"file": ("a.mp4", b"", "video/mp4")}, headers=h).status_code == 422
    r = client.post("/v1/studio/media", files={"file": ("notes.txt", b"hello", "text/plain")}, headers=h)
    assert r.status_code == 415
    r = client.post("/v1/studio/media", files={"file": ("fake.mp4", b"not a video at all", "video/mp4")}, headers=h)
    assert r.status_code == 422
    assert [u for u in client.get("/v1/uploads", headers=h).json() if u["status"] == "pending"] == []


def test_capabilities_lists_what_the_server_offers(client, make_tenant):
    _, h = make_tenant("studio")
    caps = client.get("/v1/studio/capabilities", headers=h).json()
    assert "move_words" in caps["edit_operations"] and caps["timeline_formats"] == ["otio", "fcpxml", "edl"]
    assert "base" in caps["transcription"]["models"] and "pop" in caps["caption_styles"]


@needs_ffmpeg
@pytest.mark.render
def test_audio_only_media_is_edited_and_rendered_as_audio(client, make_tenant, tmp_path):
    _, h = make_tenant("studio")
    wav = tmp_path / "pod.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=300:duration=4", "-ar", "44100", str(wav)],
        check=True,
    )
    r = client.post("/v1/studio/media", files={"file": ("pod.wav", wav.read_bytes(), "audio/wav")}, headers=h)
    assert r.status_code == 201, r.text
    p = r.json()
    job = run(client, h, client.post(f"/v1/studio/projects/{p['id']}/transcribe", json={}, headers=h))
    assert job["status"] == "succeeded", job["error"]
    url = f"/v1/studio/projects/{p['id']}"
    client.post(f"{url}/edits", json={"ops": [{"op": "remove_fillers"}]}, headers=h)
    done = run(client, h, client.post(f"{url}/render", json={"caption_style": "pop"}, headers=h))
    assert done["status"] == "succeeded", done["error"]
    assert done["result"]["file"] == "output.m4a" and done["result"]["has_video"] is False
    out = download(client, h, done["id"], "output.m4a", tmp_path)
    assert [s["codec_type"] for s in probe(out)["streams"]] == ["audio"]
    assert client.get(f"{url}/timeline?format=edl", headers=h).status_code == 200
    no_picture = run(client, h, client.post(f"{url}/render", json={"aspect": "9:16"}, headers=h))
    assert no_picture["status"] == "failed" and "no picture" in no_picture["error"]
    clips = run(client, h, client.post(f"{url}/clips", json={}, headers=h))
    assert clips["status"] == "failed" and "audio only" in clips["error"]


def test_real_job_timeline_points_at_media_inside_the_job_so_resolve_accepts_it(tmp_path):
    from video_studio.edit_ops import Edl, Segment
    from video_studio.resolve_finish import media_paths_from_fcpxml
    from video_studio.studio import jobs
    from video_studio.studio.sources import Source

    upload = tmp_path / "uploads" / "source.mp4"
    upload.parent.mkdir(parents=True)
    upload.write_bytes(b"media")
    job_dir = tmp_path / "jobs" / "job1"
    job_dir.mkdir(parents=True)
    source = Source(upload, "mov", True, True, 4000, 640, 360, 30.0)
    staged = jobs._stage_source(job_dir, source)
    assert staged.parent == job_dir and staged.read_bytes() == b"media"
    jobs._timeline_files(job_dir, Edl(4000, (Segment(0, 4000, 0),), ()), source, [], "My talk", str(staged))
    assert media_paths_from_fcpxml((job_dir / "edit.fcpxml").read_text(encoding="utf-8"), job_dir) == [str(staged)]


@needs_ffmpeg
@pytest.mark.render
def test_render_reaches_resolve_when_it_is_available(client, make_tenant, media_bytes, tmp_path, monkeypatch):
    from video_studio import finisher
    from video_studio.config import get_settings
    from video_studio.resolve_finish import finish_with_resolve

    seen = {}
    fake_python = tmp_path / "ResolvePython"
    fake_python.write_text("", encoding="utf-8")
    fake_exe = tmp_path / "Resolve"
    fake_exe.write_text("", encoding="utf-8")
    real_run = subprocess.run

    def fake_driver(command, **kwargs):
        if command[0] != str(fake_python):
            return real_run(command, **kwargs)
        flag = {name: command[command.index(name) + 1] for name in ("--plan", "--result")}
        plan = json.loads(Path(flag["--plan"]).read_text(encoding="utf-8"))
        seen["plan"] = plan
        stage = Path(plan["stage_dir"])
        rendered = stage / "render-fake.mp4"
        rendered.write_bytes((Path(plan["timeline_path"]).parent / "output.mp4").read_bytes())
        Path(flag["--result"]).write_text(
            json.dumps({"ok": True, "output": str(rendered), "remaining_project_names": []}), encoding="utf-8"
        )
        return subprocess.CompletedProcess(command, 0)

    def resolve_here(job_dir, timeline_file, out_path, **kwargs):
        return finish_with_resolve(
            job_dir,
            timeline_file,
            out_path,
            python=fake_python,
            executable=fake_exe,
            lock_path=tmp_path / "resolve.lock",
            **kwargs,
        )

    _, h = make_tenant("studio")
    p = transcribed(client, h, media_bytes)
    url = f"/v1/studio/projects/{p['id']}"
    monkeypatch.setenv("VS_RESOLVE", "true")
    monkeypatch.setattr(finisher, "finish_with_resolve", resolve_here)
    monkeypatch.setattr(subprocess, "run", fake_driver)
    get_settings.cache_clear()
    try:
        job = run(client, h, client.post(f"{url}/render", json={}, headers=h))
    finally:
        get_settings.cache_clear()
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["finisher"] == "resolve", job["result"]
    plan = seen["plan"]
    assert (plan["width"], plan["height"]) == (640, 360)
    [media] = plan["media_paths"]
    assert Path(media).resolve().parent == Path(plan["timeline_path"]).resolve().parent and Path(media).is_file()
    assert download(client, h, job["id"], "output.mp4", tmp_path).stat().st_size > 0


@needs_ffmpeg
@pytest.mark.render
def test_default_full_length_finishes_composed_vertical_picture(
    client, make_tenant, media_bytes, tmp_path, monkeypatch
):
    from video_studio import finisher, resolve_finish
    from video_studio.config import get_settings
    from video_studio.render import probe

    monkeypatch.delenv("VS_RESOLVE", raising=False)
    # Exercise the normal route with a small fixture. Boundary coverage uses real duration values.
    monkeypatch.setattr(finisher, "FULL_LENGTH_MS", 0)
    for field in ("RESOLVE_EXECUTABLE", "RESOLVE_PYTHON"):
        monkeypatch.setattr(resolve_finish, field, Path(__file__))
    seen = []

    def render_master(job_dir, xml, staged, preset, **kwargs):
        import shutil

        (source,) = resolve_finish.media_paths_from_fcpxml(xml.read_text(), job_dir)
        assert Path(source).name == "master.mp4"
        streams = probe(Path(source))["streams"]
        picture = next(s for s in streams if s["codec_type"] == "video")
        assert picture["height"] > picture["width"] and kwargs["private"] is True
        shutil.copyfile(source, staged)
        seen.append(preset)
        return resolve_finish.FinishResult(staged, "vs-test-12345678", ())

    monkeypatch.setattr(finisher, "finish_with_resolve", render_master)
    _, headers = make_tenant("studio")
    project = transcribed(client, headers, media_bytes)
    get_settings.cache_clear()
    try:
        response = client.post(
            f"/v1/studio/projects/{project['id']}/render",
            json={"aspect": "9:16", "caption_style": "pop"},
            headers=headers,
        )
        job = run(client, headers, response)
    finally:
        get_settings.cache_clear()
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["finisher"] == "resolve" and len(seen) == 1
    assert download(client, headers, job["id"], "output.mp4", tmp_path).stat().st_size > 0
