"""Video-only footage is supported on the private composition timeline."""

from uuid import UUID

import httpx
import pytest
from sqlalchemy import select

from tests.test_descript_comp_import import JOBS, POST, batch
from tests.test_descript_comp_import import owned as owned
from tests.test_ingest import probe
from tests.test_source_composition import _ffmpeg, _picture, _sound, _source, needs_ffmpeg
from video_studio import diarize
from video_studio.config import get_settings
from video_studio.db import JobStatus, StudioProject, StudioProjectSource, StudioUsage, Upload, session_scope
from video_studio.edit_ops import Word
from video_studio.ingest import UploadRejected, source_path, validate_probe
from video_studio.jobs import execute
from video_studio.studio import jobs


@needs_ffmpeg
@pytest.mark.parametrize("mode", ["mixed", "video_only", "unused_audio"])
def test_silent_clips_keep_their_picture_timing_and_usage(client, owned, tmp_path, monkeypatch, mode):
    tenant, auth, _ = owned
    body = batch()
    request = body["add_compositions"][0]
    request.update(width=90, height=160)
    order = ["Blue.mp4", "Red.mp4", "Blue.mp4"] if mode != "unused_audio" else ["Blue.mp4", "Blue.mp4"]
    request["clips"] = [{"media": name} for name in order]
    red_audio = mode != "video_only"
    inputs = {
        "Blue.mp4": _source(tmp_path, "Blue.mp4", "blue", "size=90x160:rate=30", "libx264", None, "1").path,
        "Red.mp4": _source(
            tmp_path, "Red.mp4", "red", "size=90x160:rate=30", "libx264", 440 if red_audio else None, "1"
        ).path,
    }

    def fetch(request):
        return httpx.Response(200, content=inputs[request.url.path[1:]].read_bytes())

    monkeypatch.setattr(jobs, "fetch_transport", httpx.MockTransport(fetch))
    calls = []

    def recognize(wav, language, keep):
        assert wav.is_file() and language == "en"
        calls.append(wav)
        return [Word("Spurious.", 100, 300), Word("Middle.", 780, 1660), Word("Ends.", 1670, 2300)], language

    monkeypatch.setattr(jobs, "cached_import_model", lambda model: "cached")
    monkeypatch.setattr(jobs, "make_transcriber", lambda *args: recognize)
    monkeypatch.setattr(diarize, "supported_wav_labels", lambda wav, words: (2, 0, 1))
    submitted = client.post(POST, headers=auth, json=body)
    assert submitted.status_code == 201
    jid, pid = (UUID(submitted.json()[field]) for field in ("job_id", "project_id"))
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    assert client.get(f"{JOBS}/{jid}", headers=auth).json()["result"]["status"] == "success"
    assert len(calls) == (1 if mode == "mixed" else 0)
    with session_scope() as db:
        project = db.get_one(StudioProject, pid)
        assert project.duration_ms == len(order) * 1000
        assert project.transcript["words"] == (
            [["Middle.", 1000, 1660], ["Ends.", 1670, 2000]] if mode == "mixed" else []
        )
        if mode == "mixed":
            assert project.transcript["speaker_labels"] == [0, 1]
        members = db.execute(
            select(StudioProjectSource.name, Upload.has_audio)
            .join(Upload, Upload.id == StudioProjectSource.upload_id)
            .where(StudioProjectSource.project_id == pid)
        ).all()
        assert dict(members) == {"Blue.mp4": False, "Red.mp4": red_audio}
        master = source_path(get_settings().data_dir, tenant, project.upload_id)
        assert db.get_one(Upload, project.upload_id).has_audio
        usage = db.scalars(select(StudioUsage).where(StudioUsage.job_id == jid)).all()
        assert len(usage) == 2
        assert {u.kind: u.quantity for u in usage} == {"renders": 1, "media_minutes": pytest.approx(2 / 60)}
    for i, name in enumerate(order):
        assert _picture(master, i + 0.4)[2 if name == "Blue.mp4" else 0] > 200
        hz, rms = _sound(master, i + 0.4)
        if name == "Red.mp4" and red_audio:
            assert abs(hz - 440) <= 4 and rms > 400
        else:
            assert rms == 0


@needs_ffmpeg
def test_audio_only_file_cannot_become_composition_footage(client, owned, tmp_path, monkeypatch):
    tenant, auth, _ = owned
    file = tmp_path / "audio.mp4"
    _ffmpeg("-f", "lavfi", "-i", "sine=d=1.2", "-c:a", "aac", str(file))
    monkeypatch.setattr(
        jobs, "fetch_transport", httpx.MockTransport(lambda _: httpx.Response(200, content=file.read_bytes()))
    )
    receipt = client.post(POST, headers=auth, json=batch()).json()
    jid = UUID(receipt["job_id"])
    assert execute(jid, get_settings(), None, True) == JobStatus.FAILED
    with session_scope() as db:
        assert db.scalar(select(Upload.id).where(Upload.tenant_id == tenant)) is None
        assert db.scalar(select(StudioUsage.id).where(StudioUsage.job_id == jid)) is None


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"disposition": {"attached_pic": 1}}, "no video"),
        ({"codec_name": "unsupported"}, "unsupported video codec"),
        ({"width": 0}, "video size"),
        ({"duration": "1.5"}, "video track lasts"),
    ],
)
def test_video_only_compositions_keep_video_validation(changes, message):
    report = probe(audio=False)
    report["streams"][0].update(changes)
    with pytest.raises(UploadRejected, match=message):
        validate_probe(report, 60, "isobmff", require_audio=False)
