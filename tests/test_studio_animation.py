from __future__ import annotations

import json
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from video_studio.studio import animation as an
from video_studio.studio.animation import (
    AnimationCancelled,
    AnimationError,
    AnimationRequest,
    AnimationUnlimitedBackend,
    FakeBackend,
    get_backend,
)

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")

FAKE_AU = r"""#!{python}
import argparse, json, os, re, subprocess, sys, time
p = argparse.ArgumentParser()
sub = p.add_subparsers(dest="cmd")
m = sub.add_parser("make")
m.add_argument("topic")
for f in ("--format", "--backend", "--tts", "--out"):
    m.add_argument(f)
a = p.parse_args()
topic = a.topic
slug = re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")[:60] or "video"
work = os.path.join(a.out, slug)
os.makedirs(work, exist_ok=True)
def say(n, t):
    print(f"[{{n}}/4] {{t}}", flush=True)
json.dump(sorted(os.environ), open(os.path.join(a.out, "env_keys.json"), "w"))
json.dump(vars(a), open(os.path.join(a.out, "argv.json"), "w"))
say(1, "director")
if "FAIL" in topic:
    print("boom: line one", file=sys.stderr)
    print("auth failed for " + os.environ.get("OPENAI_API_KEY", ""), file=sys.stderr)
    sys.exit(3)
if "RATE" in topic:
    print("HTTP 429 rate limit", file=sys.stderr)
    sys.exit(1)
say(2, "voiceover")
if "SLEEP" in topic:
    time.sleep(60)
say(3, "animating")
video = os.path.join(work, "my-title.mp4")
if "BADMP4" in topic:
    open(video, "wb").write(b"not a video")
elif "NOAUDIO" in topic:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=red:s=160x90:d=1",
                    video], check=True)
elif "NOOUT" not in topic:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=red:s=160x90:r=12:d=1",
                    "-f", "lavfi", "-i", "sine=d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-shortest", video], check=True)
if "NOOUT" in topic:
    sys.exit(0)
open(os.path.join(work, "captions.srt"), "w").write("1\n00:00:00,000 --> 00:00:01,000\nhi\n")
gen = {{"replicate/none": 3, "fal/none": 2}}
json.dump({{"provenance": {{"models": [{{"role": "image"}}], "image_generation": gen}}}},
          open(os.path.join(work, "production.json"), "w"))
json.dump({{"title": "t", "video": video}}, open(os.path.join(work, "youtube.json"), "w"))
say(4, "done")
"""

KEYS = {"OPENAI_API_KEY": "sk-secret-value-123", "REPLICATE_API_TOKEN": "r8_secret_value_456"}


def make_au(tmp_path: Path) -> Path:
    script = tmp_path / "au"
    script.write_text(FAKE_AU.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def backend(tmp_path: Path, env: dict[str, str] | None = None) -> AnimationUnlimitedBackend:
    base = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": str(tmp_path), **KEYS}
    return AnimationUnlimitedBackend(command=[str(make_au(tmp_path))], env=base if env is None else env)


def run(be, topic: str, tmp_path: Path, *, cancel=lambda: False, timeout_s: int = 300, **req):
    events: list[tuple[float, str]] = []
    result = be.generate(
        AnimationRequest(topic=topic, **req),
        tmp_path / "out",
        on_progress=lambda f, m: events.append((f, m)),
        is_cancelled=cancel,
        timeout_s=timeout_s,
    )
    return result, events


def ffprobe(path: Path) -> dict:
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name:format=duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(out)


# --- FakeBackend ---


def test_fake_makes_playable_h264_with_audio(tmp_path):
    result, _ = run(FakeBackend(), "A short topic", tmp_path)
    info = ffprobe(result.video)
    kinds = {s["codec_type"]: s["codec_name"] for s in info["streams"]}
    assert kinds == {"video": "h264", "audio": "aac"}
    expected = FakeBackend.duration_s("A short topic")
    assert abs(float(info["format"]["duration"]) - expected) < 0.6
    assert abs(result.duration_ms - expected * 1000) < 600
    assert result.captions_path and result.captions_path.is_file()
    assert result.spec_path and result.images_generated == 0


def test_fake_duration_is_deterministic_and_bounded():
    for topic in ("a", "a" * 7, "x" * 100, "hello world"):
        d = FakeBackend.duration_s(topic)
        assert 3 <= d <= 8
        assert d == FakeBackend.duration_s(topic)


def test_fake_progress_is_monotonic_and_ends_at_one(tmp_path):
    _, events = run(FakeBackend(), "progress", tmp_path)
    fracs = [f for f, _ in events]
    assert fracs == sorted(fracs) and len(set(fracs)) == len(fracs)
    assert fracs[0] == 0.0 and fracs[-1] == 1.0


def test_fake_vertical_aspect_changes_shape(tmp_path):
    result, _ = run(FakeBackend(), "tall", tmp_path, aspect="9:16")
    assert result.provenance["video"]["height"] > result.provenance["video"]["width"]


def test_fake_cancel_before_start(tmp_path):
    with pytest.raises(AnimationCancelled) as exc:
        run(FakeBackend(), "never", tmp_path, cancel=lambda: True)
    assert exc.value.retryable is False
    assert not (tmp_path / "out" / "fake_animation.mp4").exists()


def test_fake_cancel_while_rendering(tmp_path):
    flag = threading.Event()
    threading.Timer(0.0, flag.set).start()
    time.sleep(0.05)
    with pytest.raises(AnimationCancelled):
        run(FakeBackend(), "mid", tmp_path, cancel=flag.is_set)


def test_fake_timeout_is_retryable(tmp_path):
    with pytest.raises(AnimationError) as exc:
        run(FakeBackend(), "slow", tmp_path, timeout_s=-1)
    assert exc.value.retryable is True


# --- request validation / factory ---


@pytest.mark.parametrize(
    "kwargs",
    [
        {"topic": " "},
        {"topic": "x" * 501},
        {"topic": "t", "format": "nope"},
        {"topic": "t", "aspect": "4:3"},
        {"topic": "t", "backend": "gpu"},
    ],
)
def test_request_rejects_bad_input(kwargs):
    with pytest.raises(AnimationError):
        AnimationRequest(**kwargs)


def test_get_backend():
    assert get_backend("fake").name == "fake"
    assert get_backend("animationunlimited").name == "animationunlimited"
    with pytest.raises(AnimationError):
        get_backend("nope")


# --- AnimationUnlimitedBackend against a fake `au` ---


def test_au_success_maps_progress_and_collects_outputs(tmp_path):
    result, events = run(backend(tmp_path), "Why cats purr", tmp_path)
    assert [m for _, m in events if m][-1] == "done"
    fracs = [f for f, _ in events]
    assert fracs == sorted(fracs) and 0.05 in fracs and 0.55 in fracs and fracs[-1] == 1.0
    assert result.video.name == "my-title.mp4" and result.duration_ms > 500
    assert result.images_generated == 5
    assert result.spec_path and result.spec_path.name == "production.json"
    assert result.captions_path and result.captions_path.name == "captions.srt"
    assert result.provenance["generator"] == "animationunlimited"
    assert result.provenance["seed_applied"] is False


def test_au_command_line_has_no_secrets_and_guards_topic(tmp_path):
    run(backend(tmp_path), "-rf looks like a flag", tmp_path)
    argv = json.loads((tmp_path / "out" / "argv.json").read_text())
    assert argv["topic"] == "-rf looks like a flag" and argv["backend"] == "preview" and argv["tts"] == "openai"
    assert argv["format"] == "short_reflection"


def test_au_environment_is_allow_listed(tmp_path):
    env = {
        "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
        "HOME": str(tmp_path),
        "TENANT_SECRET": "leak-me",
        "AWS_SECRET_ACCESS_KEY": "leak-too",
        **KEYS,
    }
    run(backend(tmp_path, env), "env check", tmp_path)
    seen = set(json.loads((tmp_path / "out" / "env_keys.json").read_text()))
    assert "TENANT_SECRET" not in seen and "AWS_SECRET_ACCESS_KEY" not in seen
    assert {"OPENAI_API_KEY", "REPLICATE_API_TOKEN", "PATH"} <= seen


def test_au_nonzero_exit_reports_stderr_without_secret_values(tmp_path):
    with pytest.raises(AnimationError) as exc:
        run(backend(tmp_path), "FAIL now", tmp_path)
    msg = str(exc.value)
    assert "code 3" in msg and "boom: line one" in msg
    assert KEYS["OPENAI_API_KEY"] not in msg and "[redacted]" in msg
    assert exc.value.retryable is False


def test_au_rate_limit_failure_is_retryable(tmp_path):
    with pytest.raises(AnimationError) as exc:
        run(backend(tmp_path), "RATE limited", tmp_path)
    assert exc.value.retryable is True


def test_au_timeout_kills_process_group(tmp_path):
    start = time.monotonic()
    with pytest.raises(AnimationError, match="timed out") as exc:
        run(backend(tmp_path), "SLEEP forever", tmp_path, timeout_s=1)
    assert exc.value.retryable is True
    assert time.monotonic() - start < 15


def test_au_cancel_kills_process(tmp_path):
    be = backend(tmp_path)
    started = time.monotonic()
    with pytest.raises(AnimationCancelled):
        run(be, "SLEEP forever", tmp_path, cancel=lambda: time.monotonic() - started > 0.5)
    assert time.monotonic() - started < 15


def test_au_missing_output_file(tmp_path):
    with pytest.raises(AnimationError, match="youtube.json"):
        run(backend(tmp_path), "NOOUT please", tmp_path)


def test_au_bad_mp4_is_rejected(tmp_path):
    with pytest.raises(AnimationError, match="not readable"):
        run(backend(tmp_path), "BADMP4 case", tmp_path)


def test_au_video_without_audio_is_rejected(tmp_path):
    with pytest.raises(AnimationError, match="no audio"):
        run(backend(tmp_path), "NOAUDIO case", tmp_path)


def test_au_rejects_vertical_before_running(tmp_path):
    with pytest.raises(AnimationError, match="16:9 only"):
        run(backend(tmp_path), "tall", tmp_path, aspect="9:16")
    assert not (tmp_path / "out" / "argv.json").exists()


# --- available() ---


def test_available_ok_with_keys(tmp_path):
    assert backend(tmp_path).available() == (True, "ok")


def test_available_names_missing_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(an.sys, "platform", "linux")
    ok, why = backend(tmp_path, {"PATH": "/usr/bin:/bin:/opt/homebrew/bin"}).available()
    assert not ok
    assert "director key" in why and "image key" in why and "voice" in why


def test_available_reports_missing_install(tmp_path, monkeypatch):
    monkeypatch.setattr(an, "_load_animationunlimited", lambda: None)
    be = AnimationUnlimitedBackend(env={"PATH": "/usr/bin:/bin", **KEYS})
    ok, why = be.available()
    assert not ok and "animationunlimited is not installed" in why


def test_available_reports_missing_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setattr(an.shutil, "which", lambda _name: None)
    ok, why = backend(tmp_path).available()
    assert not ok and "ffmpeg is not on PATH" in why


def test_opentoonz_backend_needs_the_app(tmp_path):
    be = backend(tmp_path, {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "OPENTOONZ_BIN": str(tmp_path / "none"), **KEYS})
    with pytest.raises(AnimationError, match="OpenToonz is not installed"):
        run(be, "toon", tmp_path, backend="opentoonz")
