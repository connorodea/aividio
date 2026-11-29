"""Evidence collector regressions; no paid or live providers."""

import json
import shutil
import subprocess

import pytest

from scripts import director_offline_pilot as pilot


def test_passed_junit_is_required(tmp_path):
    path = tmp_path / "pytest.xml"
    name = pilot.TEST.rsplit("::", 1)[1]
    path.write_text(f'<testsuite><testcase name="{name}"/></testsuite>')
    pilot.require_passed_test(path)
    for child in ("<skipped/>", "<failure/>", "<error/>"):
        path.write_text(f'<testsuite><testcase name="{name}">{child}</testcase></testsuite>')
        with pytest.raises(ValueError, match="exactly one successful"):
            pilot.require_passed_test(path)
    path.write_text('<testsuite><testcase name="unrelated"/></testsuite>')
    with pytest.raises(ValueError, match="exactly one successful"):
        pilot.require_passed_test(path)


def test_existing_output_directory_is_never_reused(tmp_path):
    marker = tmp_path / "keep"
    marker.write_text("keep")
    with pytest.raises(FileExistsError):
        pilot.run(tmp_path)
    assert marker.read_text() == "keep"


@pytest.fixture
def job(tmp_path):
    for name in pilot.EXPORTS:
        (tmp_path / name).write_text(name)
    hashes = {name: pilot.sha256(tmp_path / name) for name in pilot.EXPORTS}
    (tmp_path / "director").mkdir()
    state = {
        "publication_hashes": hashes,
        "assembly_hashes": {"output": hashes["output.mp4"], "timeline": hashes["timeline.json"]},
    }
    qa = {
        "media": {
            "artifact_sha256": {name: hashes[name] for name in ("output.mp4", "timeline.json")},
            "problems": [],
        }
    }
    verify = {
        "sha256": hashes["output.mp4"],
        "duration_ms": 10000,
        "director": {
            "failed": None,
            "degraded": False,
            "cost_usd": 0.01,
            "stages": [{"id": s, "status": "passed"} for s in pilot.STAGES],
        },
    }
    for name, value in (
        ("director/state.json", state),
        ("director/14_final_qa.json", qa),
        ("verify.json", verify),
    ):
        (tmp_path / name).write_text(json.dumps(value))
    return tmp_path


def valid_probe(_path):
    return {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "width": 1080,
                "height": 1920,
                "pix_fmt": "yuv420p",
                "start_time": "0.0",
                "duration": "10.0",
                "avg_frame_rate": "30/1",
                "r_frame_rate": "30/1",
            },
            {"codec_type": "audio", "codec_name": "aac", "start_time": "0.0", "duration": "10.0"},
        ],
        "format": {"duration": "10.0"},
    }


def test_collect_valid(job, monkeypatch):
    monkeypatch.setattr(pilot, "probe", valid_probe)
    decoded = []
    monkeypatch.setattr(pilot.subprocess, "run", lambda cmd, **kw: decoded.append(cmd))
    result = pilot.collect(job)
    assert result["stage_count"] == 15
    assert not result["production_ready"]
    assert result["strict_decode"] == "passed"
    assert "-xerror" in decoded[0]
    assert len(result["exports_sha256"]) == 6


def test_collect_rejects_substituted_caption(job):
    (job / "captions.srt").write_text("substituted")
    with pytest.raises(ValueError, match="attestations disagree"):
        pilot.collect(job)


def test_collect_rejects_skipped_stage(job):
    path = job / "verify.json"
    verify = json.loads(path.read_text())
    verify["director"]["stages"][0]["status"] = "pending"
    path.write_text(json.dumps(verify))
    with pytest.raises(ValueError, match="complete every stage"):
        pilot.collect(job)


def test_collect_rejects_wrong_resolution(job, monkeypatch):
    measured = valid_probe(None)
    measured["streams"][0]["width"] = 320
    monkeypatch.setattr(pilot, "probe", lambda _: measured)
    with pytest.raises(ValueError, match="dimensions"):
        pilot.collect(job)


def test_collect_rejects_decode_failure(job, monkeypatch):
    monkeypatch.setattr(pilot, "probe", valid_probe)

    def fail(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(pilot.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        pilot.collect(job)


def test_collect_rejects_mutation_during_decode(job, monkeypatch):
    monkeypatch.setattr(pilot, "probe", valid_probe)
    monkeypatch.setattr(pilot.subprocess, "run", lambda *a, **kw: (job / "media.json").write_text("substituted"))
    with pytest.raises(ValueError, match="changed during measurement"):
        pilot.collect(job)


def test_find_job_ignores_pytest_current_symlink(tmp_path):
    job = tmp_path / "test_actual0" / "job"
    job.mkdir(parents=True)
    (job / "verify.json").write_text("{}")
    (tmp_path / "test_actualcurrent").symlink_to(job.parent, target_is_directory=True)
    assert pilot.find_job(tmp_path) == job
    other = tmp_path / "test_other0" / "job"
    other.mkdir(parents=True)
    (other / "verify.json").write_text("{}")
    with pytest.raises(ValueError, match="exactly one"):
        pilot.find_job(tmp_path)


@pytest.mark.parametrize(
    ("index", "field", "value"),
    [
        (0, "duration", "2.0"),
        (1, "duration", "2.0"),
        (1, "start_time", "1.0"),
        (1, "duration", "nan"),
        (0, "avg_frame_rate", "24/1"),
        (0, "r_frame_rate", "0/0"),
        (0, "pix_fmt", "yuv444p"),
    ],
)
def test_independent_stream_verification_refuses_incomplete_metadata(index, field, value):
    measured = valid_probe(None)
    measured["streams"][index][field] = value
    with pytest.raises(ValueError):
        pilot.verify_streams(measured, 10_000)


@pytest.mark.parametrize("audio_seconds", [10, 2])
@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
def test_real_fixture_stream_coverage(tmp_path, audio_seconds):
    path = tmp_path / "fixture.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:size=1080x1920:rate=30:duration=10",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={audio_seconds}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-threads",
            "2",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
    measured = pilot.probe(path)
    if audio_seconds == 10:
        pilot.verify_streams(measured, 10_000)
    else:
        with pytest.raises(ValueError, match="audio stream does not cover"):
            pilot.verify_streams(measured, 10_000)
