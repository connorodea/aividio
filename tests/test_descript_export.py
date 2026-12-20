"""The document bytes and error contract through the same ASGI app used by Studio clients."""

import io
import uuid
import zipfile

import pytest

from tests.upload_fixtures import make_video, needs_ffmpeg
from video_studio.db import StudioProject, session_scope
from video_studio.edit_ops import Edl, Segment

pytestmark = pytest.mark.db
URL = "/v1/descript/export/transcript"


@pytest.fixture
def cut(make_tenant):
    tenant, headers = make_tenant("Transcription")
    with session_scope() as db:
        project = StudioProject(
            tenant_id=uuid.UUID(tenant),
            name='A "name" / never a filename',
            duration_ms=3000,
            transcript={"words": [["Removed", 0, 500], ["Keep", 1500, 1750], ["this.", 1800, 2000]]},
            edl=Edl(3000, (Segment(1500, 2100, 0),), ()).to_json(),
        )
        db.add(project)
        db.flush()
        return str(project.id), headers


@pytest.mark.parametrize(
    ("fmt", "mime", "suffix"),
    [
        ("txt", "text/plain", "txt"),
        ("markdown", "text/markdown", "md"),
        ("html", "text/html", "html"),
        ("rtf", "application/rtf", "rtf"),
        ("srt", "application/x-subrip", "srt"),
        ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx"),
    ],
)
def test_exports_current_cut(client, cut, fmt, mime, suffix):
    project, headers = cut
    result = client.post(URL, headers=headers, json={"project_id": project, "format": fmt})
    assert result.status_code == 200, result.text
    assert result.headers["Content-Type"].split(";")[0] == mime
    assert result.headers["X-Composition-Id"] == project
    assert result.headers["Content-Disposition"] == f'attachment; filename="transcript.{suffix}"'
    data = result.content
    if fmt == "docx":
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            data = archive.read("word/document.xml")
    assert b"Keep" in data and b"Removed" not in data
    if fmt == "srt":
        assert b"00:00:00,000 --> 00:00:00,500" in data
    native = client.get(f"/v1/studio/projects/{project}/transcript?format=txt", headers=headers)
    assert native.status_code == 200 and "Removed" in native.text


def test_compositions_and_auth(client, cut, make_tenant):
    project, headers = cut
    form = {"project_id": project, "format": "txt"}
    no_auth = client.post(URL, json=form)
    assert no_auth.status_code == 401 and no_auth.json()["error"] == "unauthorized"
    assert no_auth.headers["www-authenticate"] == "Bearer"
    for selector in (
        project,
        project[:5],
        f"https://web.descript.com/{project}/{project[:5]}",
        f"http://testserver/projects/{project}",
        f"http://testserver/projects/{project}?composition={project[:5]}",
    ):
        got = client.post(URL, headers=headers, json={**form, "composition_id": selector})
        assert got.status_code == 200 and got.text.strip() == "Keep this."
    for selector in (
        str(uuid.uuid4()),
        f"https://wrong.example/{project}/{project[:5]}",
        f"http://testserver/projects/{project}?composition=",
        f"http://testserver/projects/{project}?composition={project}&composition={project}",
        f"http://testserver/projects/{uuid.uuid4()}",
        f"http://testserver/projects/{project}?composition={uuid.uuid4()}",
        f"https://web.descript.com/{uuid.uuid4()}/{project[:5]}",
    ):
        assert client.post(URL, headers=headers, json={**form, "composition_id": selector}).status_code == 400
    _, other = make_tenant("Other")
    denied = client.post(URL, headers=other, json=form)
    absent = client.post(URL, headers=other, json={**form, "project_id": str(uuid.uuid4())})
    assert (denied.status_code, denied.json()) == (absent.status_code, absent.json())
    assert denied.status_code == 403


def test_validation_is_local_and_private(client, cut):
    project, headers = cut
    result = client.post(URL, headers=headers, json={"project_id": project, "format": "txt", "private-data": 5})
    assert result.status_code == 400 and result.json()["error"] == "invalid_input"
    assert "private-data" not in result.text
    assert client.get("/v1/jobs/not-a-uuid", headers=headers).status_code == 422


def test_empty_cut_and_absent_transcript(client, cut):
    project, headers = cut
    form = {"project_id": project, "format": "txt"}
    with session_scope() as db:
        db.get(StudioProject, uuid.UUID(project)).edl = Edl(3000, (), ()).to_json()
    response = client.post(URL, headers=headers, json=form)
    assert response.status_code == 200 and not response.content.strip()
    with session_scope() as db:
        db.get(StudioProject, uuid.UUID(project)).transcript = None
    assert client.post(URL, headers=headers, json=form).status_code == 400


@pytest.mark.parametrize(
    "invalid",
    [
        {"timecodes": {"offset_seconds": True}},
        {"timecodes": {"frequency_seconds": "1.5"}},
        {"timecodes": {"frequency_seconds": None}},
        {"include_markers": "false"},
        {"composition_id": None},
        {"timecodes": None},
        {"timecodes": {"on_paragraphs": 1}},
        {"timecodes": {"offset_seconds": 1e308}},
    ],
)
def test_rejects_invalid_json_types(client, cut, invalid):
    project_id, headers = cut
    response = client.post(URL, headers=headers, json={"project_id": project_id, "format": "txt", **invalid})
    assert response.status_code == 400 and response.json()["error"] == "invalid_input"


def test_speakers_follow_the_edited_word_indices(client, cut):
    project, headers = cut
    with session_scope() as db:
        row = db.get_one(StudioProject, uuid.UUID(project))
        row.transcript = {
            "words": [["One.", 0, 400], ["Two.", 500, 900], ["Three.", 1000, 1400]],
            "speaker_labels": [0, 1, 0],
        }
        row.edl = Edl(1500, (Segment(500, 950, 0), Segment(0, 450, 450), Segment(500, 950, 900)), ()).to_json()
    payload = {"project_id": project, "format": "txt", "composition_id": project[:5]}
    result = client.post(URL, headers=headers, json={**payload, "timecodes": {"on_speakers": True}})
    assert result.status_code == 200
    assert result.text.splitlines()[::2] == [
        "[00:00:00.000] Speaker 2: Two.",
        "[00:00:00.450] Speaker 1: One.",
        "[00:00:00.900] Speaker 2: Two.",
    ]
    hidden = client.post(URL, headers=headers, json={**payload, "include_speaker_labels": "off"})
    assert hidden.text.strip() == "Two. One. Two."
    subs = client.post(URL, headers=headers, json={**payload, "format": "srt"})
    assert subs.text.count("Speaker 2: Two.") == 2 and "Speaker 1: One." in subs.text
    assert "00:00:00,450 --> 00:00:00,850" in subs.text


def test_missing_or_empty_labels_remain_optional(client, cut):
    from video_studio.studio.transcript import Transcript

    legacy = {"words": [["Old", 0, 30]], "language": "en", "model": "base"}
    assert Transcript.from_json(legacy).to_json() == legacy
    assert Transcript.from_json({"words": [], "speaker_labels": []}).speaker_labels == ()
    with pytest.raises(ValueError):
        Transcript.from_json({**legacy, "speaker_labels": [-1]})
    with pytest.raises(ValueError):
        Transcript.from_json({**legacy, "speaker_labels": [False]})


@needs_ffmpeg
def test_native_marker_edits_and_undo_reach_the_document_export(client, make_tenant, tmp_path):
    _, headers = make_tenant()
    video = make_video(tmp_path / "marker-source.mp4", 3.0, "96x64").read_bytes()
    uploaded = client.post("/v1/studio/media", files={"file": ("source.mp4", video, "video/mp4")}, headers=headers)
    assert uploaded.status_code == 201, uploaded.text
    pid = uploaded.json()["id"]
    native = f"/v1/studio/projects/{pid}"
    with session_scope() as db:
        project = db.get_one(StudioProject, uuid.UUID(pid))
        project.transcript = {"words": [["First", 0, 300], ["Second", 1500, 1800]]}
    form = {"project_id": pid, "format": "txt", "include_markers": True, "timecodes": {"on_markers": True}}
    before = client.post(URL, json=form, headers=headers).content
    url = native + "/markers"
    rev = client.get(url, headers=headers).json()["revision"]
    markers = [
        {"id": str(uuid.uuid4()), "source_ms": 150, "label": "Early"},
        {"id": str(uuid.uuid4()), "source_ms": 1600, "label": "Late"},
    ]
    saved = client.put(url, json={"expected_revision": rev, "markers": markers}, headers=headers)
    assert saved.status_code == 200, saved.text
    original = client.post(URL, json=form, headers=headers).content
    assert b"[00:00:00.150] [Marker] Early" in original and b"[00:00:01.600] [Marker] Late" in original
    assert client.post(URL, json={"project_id": pid, "format": "txt"}, headers=headers).content == before
    edits = native + "/edits"
    trim = client.post(edits, headers=headers, json={"ops": [{"op": "delete_range", "start_ms": 0, "end_ms": 1000}]})
    assert trim.status_code == 200, trim.text
    shortened = client.post(URL, json=form, headers=headers).content
    assert b"First" not in shortened and b"Early" not in shortened and b"[00:00:00.600] [Marker] Late" in shortened
    assert client.post(edits + "/undo", headers=headers).status_code == 200
    assert client.post(URL, json=form, headers=headers).content == original
