"""One real speech-recognition run on a 3 s clip spoken by espeak-ng (the tiny English model, about 75 MB). It runs when
the model is already on this machine, or when VS_TEST_REAL_WHISPER=1 lets it download; otherwise it is skipped."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.upload_fixtures import needs_ffmpeg

pytestmark = [pytest.mark.db, needs_ffmpeg]


def _model_cached() -> bool:
    root = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface")) / "hub"
    return (root / "models--Systran--faster-whisper-tiny.en").exists()


@pytest.fixture
def spoken_clip(tmp_path):
    if not shutil.which("espeak-ng"):
        pytest.skip("espeak-ng not installed")
    pytest.importorskip("faster_whisper")
    if not (_model_cached() or os.environ.get("VS_TEST_REAL_WHISPER") == "1"):
        pytest.skip("the tiny.en speech model is not on this machine; set VS_TEST_REAL_WHISPER=1 to download it")
    wav = tmp_path / "speech.wav"
    subprocess.run(["espeak-ng", "-s", "130", "-w", str(wav), "Hello world. This is a test."], check=True)
    video = tmp_path / "speech.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30", "-i", str(wav),
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(video)],
        check=True,
    )  # fmt: skip
    return video.read_bytes()


def test_real_transcription_gives_timed_words_that_edits_can_use(client, make_tenant, spoken_clip):
    _, h = make_tenant("whisper")
    r = client.post("/v1/studio/media", files={"file": ("speech.mp4", spoken_clip, "video/mp4")}, headers=h)
    assert r.status_code == 201, r.text
    project = r.json()
    assert project["duration_ms"] < 6000
    queued = client.post(f"/v1/studio/projects/{project['id']}/transcribe", json={"model": "tiny.en"}, headers=h)
    job = client.get(f"/v1/jobs/{queued.json()['id']}", headers=h).json()
    assert job["status"] == "succeeded", job["error"]
    data = client.get(f"/v1/studio/projects/{project['id']}/transcript", headers=h).json()
    words = data["words"]
    spoken = " ".join(w["text"].lower().strip(".,!?") for w in words)
    assert "hello" in spoken and "world" in spoken and "test" in spoken, spoken
    assert all(w["end_ms"] > w["start_ms"] for w in words)
    assert all(a["end_ms"] <= b["start_ms"] for a, b in zip(words, words[1:], strict=False))
    assert words[-1]["end_ms"] <= project["duration_ms"] + 300
    edit = client.post(
        f"/v1/studio/projects/{project['id']}/edits",
        json={"ops": [{"op": "delete_words", "from_word": 0, "to_word": 0}]},
        headers=h,
    )
    assert edit.status_code == 200 and edit.json()["edit"]["diff"]["removed"][0]["text"].lower().startswith("hello")
