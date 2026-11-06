"""Channel pilot packages (VS-12-004): brief rules, independent output checks, and one full offline build."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from video_studio.captions import Cue, to_srt
from video_studio.channels import ChannelConfig
from video_studio.config import Settings
from video_studio.pilot import (
    PilotBrief,
    PilotError,
    build_package,
    degraded_parts,
    episode_script,
    load_json_model,
    parse_srt,
    verify_package,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "docs" / "pilots" / "operator-daily"
SCRIPT = "One two three four five six. Seven eight nine ten eleven twelve."

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


def _channel(**kw) -> ChannelConfig:
    base = {"series": [{"key": "automate-a-task", "title": "Automate a task"}], "calls_to_action": ["Follow us."]}
    return ChannelConfig.model_validate({**base, **kw})


def _brief(**kw) -> PilotBrief:
    base = {"series": "automate-a-task", "title": "A title", "script": SCRIPT, "no_sources_reason": "synthetic demo"}
    return PilotBrief.model_validate({**base, **kw})


# --- brief rules ----------------------------------------------------------------------------------------------


def test_fixtures_are_valid():
    channel = load_json_model(ChannelConfig, FIXTURES / "operator-daily.json")
    brief = load_json_model(PilotBrief, FIXTURES / "ep001-invoice-renamer.json")
    text = episode_script(channel, brief)
    assert text.endswith("Follow Operator Daily for one automation a day.")
    assert channel.format == "short" and channel.disclosures.synthetic_media


def test_call_to_action_is_its_own_closing_scene_once():
    text = episode_script(_channel(), _brief())
    assert text == f"{SCRIPT}\n\nFollow us."
    assert episode_script(_channel(), _brief(script=f"{SCRIPT} Follow us.")).count("Follow us.") == 1
    assert episode_script(_channel(), _brief(call_to_action=None)) == SCRIPT


def test_brief_must_fit_the_channel():
    with pytest.raises(PilotError, match="series"):
        episode_script(_channel(), _brief(series="other"))
    with pytest.raises(PilotError, match="out of range"):
        episode_script(_channel(), _brief(call_to_action=3))
    with pytest.raises(PilotError, match="no sources"):
        episode_script(_channel(), _brief(no_sources_reason=" "))
    sourced = _brief(no_sources_reason="", sources=[{"url": "https://example.com/a", "publisher": "Ex", "claim": "c"}])
    assert episode_script(_channel(), sourced)


def test_unknown_brief_keys_are_rejected(tmp_path):
    path = tmp_path / "b.json"
    path.write_text(json.dumps({**_brief().model_dump(mode="json"), "scirpt": "typo"}))
    with pytest.raises(PilotError, match="scirpt"):
        load_json_model(PilotBrief, path)


def test_parse_srt_round_trips():
    cues = [Cue("one two", 0, 1200), Cue("three", 1200, 800)]
    assert parse_srt(to_srt(cues)) == [(0, 1200, "one two"), (1200, 2000, "three")]


# --- verify_package ---------------------------------------------------------------------------------------------


def _video(job: Path, *, size="108x192", seconds=12, audio="sine=frequency=440", sha=None) -> Path:
    job.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=10:duration={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"{audio}:duration={seconds}", "-c:a", "aac", "-shortest"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(job / "output.mp4")]
    subprocess.run(cmd, check=True, capture_output=True)
    words = SCRIPT.replace(".", "").split()
    half = len(words) // 2
    (job / "captions.srt").write_text(
        to_srt([Cue(" ".join(words[:half]), 0, 5000), Cue(" ".join(words[half:]), 5000, 5000)])
    )
    return job / "output.mp4"


def _verify(job: Path, **kw) -> dict:
    args = {"width": 108, "height": 192, "min_duration_s": 10, "max_duration_s": 60, "script_text": SCRIPT}
    return verify_package(job, **{**args, **kw})


def _failed(result: dict) -> set[str]:
    return {c["name"] for c in result["checks"] if not c["ok"]}


@needs_ffmpeg
def test_good_video_passes_every_check_and_leaves_samples(tmp_path):
    _video(tmp_path)
    result = _verify(tmp_path)
    assert result["ok"], result["checks"]
    assert {c["name"] for c in result["checks"]} == {
        "checksum",
        "decode",
        "resolution",
        "duration",
        "audio",
        "caption_timing",
        "caption_text",
        "frames",
    }
    assert len(result["samples"]["frames"]) == 3
    assert all((tmp_path / f["file"]).is_file() for f in result["samples"]["frames"])
    assert (tmp_path / result["samples"]["audio"]["file"]).is_file()


@needs_ffmpeg
def test_silent_or_missing_audio_fails(tmp_path):
    _video(tmp_path / "silent", audio="anullsrc=r=48000:cl=mono")
    assert _failed(_verify(tmp_path / "silent")) == {"audio"}
    _video(tmp_path / "none", audio=None)
    assert _failed(_verify(tmp_path / "none")) == {"audio"}


@needs_ffmpeg
def test_wrong_size_length_and_checksum_fail(tmp_path):
    _video(tmp_path, size="192x108")
    assert _failed(_verify(tmp_path)) == {"resolution"}
    assert _failed(_verify(tmp_path, width=192, height=108, max_duration_s=11)) == {"duration"}
    assert _failed(_verify(tmp_path, width=192, height=108, expected_sha256="0" * 64)) == {"checksum"}


@needs_ffmpeg
def test_captions_past_the_end_out_of_order_or_missing_words_fail(tmp_path):
    _video(tmp_path)
    srt = tmp_path / "captions.srt"
    srt.write_text(to_srt([Cue(SCRIPT, 0, 5000), Cue("late", 11000, 3000)]))
    assert _failed(_verify(tmp_path)) == {"caption_timing"}
    srt.write_text(to_srt([Cue("seven", 5000, 1000), Cue(SCRIPT, 1000, 1000)]))
    assert _failed(_verify(tmp_path)) == {"caption_timing"}
    srt.write_text(to_srt([Cue("one two", 0, 2000)]))
    assert _failed(_verify(tmp_path)) == {"caption_text"}
    srt.unlink()
    assert _failed(_verify(tmp_path)) == {"captions"}


@needs_ffmpeg
def test_blank_frames_fail(tmp_path):
    job = tmp_path
    job.mkdir(exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=black:size=108x192:rate=10:duration=12",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=12",
            "-c:a",
            "aac",
            "-shortest",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(job / "output.mp4"),
        ],
        check=True,
        capture_output=True,
    )
    (job / "captions.srt").write_text(to_srt([Cue(SCRIPT, 0, 10000)]))
    assert _failed(_verify(job)) == {"frames"}


def test_missing_output_fails_without_raising(tmp_path):
    result = _verify(tmp_path)
    assert not result["ok"] and _failed(result) == {"artifact"}


def test_degraded_parts_name_fallbacks(tmp_path):
    (tmp_path / "media.json").write_text(
        json.dumps([{"provenance": {"source": "procedural"}}, {"provenance": {"source": "pexels"}}])
    )
    (tmp_path / "narration.json").write_text(json.dumps({"engine": "espeak"}))
    (tmp_path / "metadata.json").write_text(json.dumps({"source": "fallback"}))
    reasons = degraded_parts(tmp_path)
    assert any("1/2 scene visuals are procedural" in r for r in reasons)
    assert any("espeak" in r for r in reasons) and any("fallback" in r for r in reasons)
    (tmp_path / "narration.json").write_text(json.dumps({"engine": "kokoro"}))
    (tmp_path / "metadata.json").write_text(json.dumps({"source": "llm"}))
    assert len(degraded_parts(tmp_path)) == 1


# --- one full offline build -----------------------------------------------------------------------------------


@needs_ffmpeg
def test_build_package_offline_end_to_end(tmp_path):
    channel = load_json_model(ChannelConfig, FIXTURES / "operator-daily.json")
    channel = channel.model_copy(update={"voice": None})  # espeak in tests: no Kokoro model here
    brief = load_json_model(PilotBrief, FIXTURES / "ep001-invoice-renamer.json")
    stages: list[str] = []
    manifest = build_package(
        channel, brief, tmp_path, Settings(), channel_slug="operator-daily", on_stage=stages.append
    )
    assert stages[-2:] == ["metadata", "verify"]
    assert manifest["verification"]["ok"], json.loads((tmp_path / "verification.json").read_text())["checks"]
    assert manifest["publish_ready"] is False and manifest["review"]["required"] is True
    assert any("espeak" in r for r in manifest["degraded"])
    assert any("procedural" in r for r in manifest["degraded"])
    assert manifest["costs"] == {"estimated_usd": 0.0, "actual_usd": 0.0, "paid_calls": []}
    arts = manifest["artifacts"]
    for name in ("script.json", "timeline.json", "captions.srt", "metadata.json", "cover.jpg", "output.mp4"):
        assert len(arts[name]["sha256"]) == 64
    meta = json.loads((tmp_path / "metadata.json").read_text())
    assert meta["description"].endswith(channel.disclosures.description_notice)
    assert meta["contains_synthetic_media"] is True and meta["source"] == "fallback"
    timeline = json.loads((tmp_path / "timeline.json").read_text())
    assert (timeline["width"], timeline["height"]) == (1080, 1920)
    assert "Operator Daily" in (tmp_path / "captions.srt").read_text().title()
    saved = json.loads((tmp_path / "package.json").read_text())
    assert saved["channel"]["slug"] == "operator-daily" and saved["brief"]["series"] == "automate-a-task"
    # A re-run resumes: nothing is rendered again and the video is byte-identical.
    again = build_package(channel, brief, tmp_path, Settings(), channel_slug="operator-daily")
    assert again["artifacts"]["output.mp4"] == arts["output.mp4"]


def test_long_format_is_refused(tmp_path):
    with pytest.raises(PilotError, match="short-form"):
        build_package(_channel(format="long"), _brief(), tmp_path, Settings(), channel_slug="x")
