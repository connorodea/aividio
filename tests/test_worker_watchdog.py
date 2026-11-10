"""UPS-694: a silent ffmpeg is killed at its deadline, Celery has time limits, and scheduler loops survive failures."""

import logging
import os
import stat
import time

import pytest

from video_studio import observability, render
from video_studio.render import RenderError


def _silent_ffmpeg(tmp_path, seconds: int):
    """An executable that writes nothing and sleeps. `exec` so the sleep is the process holding stdout."""
    script = tmp_path / "ffmpeg"
    script.write_text(f"#!/bin/sh\nexec sleep {seconds}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


def test_a_silent_ffmpeg_is_killed_at_the_deadline_and_the_render_fails_cleanly(tmp_path):
    fake = _silent_ffmpeg(tmp_path, seconds=20)
    started = time.monotonic()

    with pytest.raises(RenderError, match="timed out after 1s"):
        render._run_with_progress([fake, "-i", "x.mp4"], timeout=1, total_s=10.0, on_fraction=lambda _f: None)

    # The watchdog fired at the 1 s deadline, well before the fake ffmpeg's 20 s sleep would have ended.
    assert time.monotonic() - started < 10


def test_the_watchdog_kills_the_whole_process_group_not_just_the_shell(tmp_path):
    # A child that inherits stdout would otherwise keep the read blocked after the parent is killed.
    script = tmp_path / "ffmpeg"
    script.write_text("#!/bin/sh\nsleep 20 &\nwait\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    started = time.monotonic()

    with pytest.raises(RenderError, match="timed out"):
        render._run_with_progress([str(script)], timeout=1, total_s=10.0, on_fraction=lambda _f: None)

    assert time.monotonic() - started < 10
    assert os.name == "posix"


def test_a_fast_successful_ffmpeg_is_not_killed(tmp_path):
    script = tmp_path / "ffmpeg"
    script.write_text("#!/bin/sh\necho out_time_us=5000000\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    fractions: list[float] = []

    render._run_with_progress([str(script)], timeout=30, total_s=10.0, on_fraction=fractions.append)

    assert fractions == [0.5]


def test_celery_time_limits_come_from_the_longest_plan_and_the_render_timeout():
    from video_studio import worker
    from video_studio.config import get_settings
    from video_studio.quotas import PLANS

    settings = get_settings()
    soft, hard = worker.task_time_limits(settings)

    longest = max(p.max_video_seconds for p in PLANS.values())
    stages = 2 + -(-longest // 60)  # two fixed stages plus one per started minute of the longest video
    assert soft == settings.render_timeout_s * stages
    assert hard == soft + 300
    assert soft > settings.render_timeout_s  # the watchdog, not the Celery limit, fires first for one ffmpeg

    assert worker.generate.soft_time_limit == soft
    assert worker.generate.time_limit == hard


def test_a_scheduler_loop_keeps_running_after_one_iteration_raises(caplog):
    from video_studio import worker

    calls: list[int] = []

    def step():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom in one pass")

    with caplog.at_level(logging.WARNING, logger="video_studio.worker"):
        worker.supervise("webhook", step, 0, passes=3)

    assert len(calls) == 3  # the failed pass did not stop the loop
    assert "webhook pass failed" in caplog.text
    assert "boom in one pass" in caplog.text


def test_each_loop_exports_a_last_run_timestamp_gauge(monkeypatch):
    from video_studio import worker

    before = time.time()
    worker.supervise("agent-schedules", lambda: None, 0, passes=1)

    prefix = 'worker_loop_last_run_timestamp_seconds{loop="agent-schedules"} '
    lines = [ln for ln in observability.render_prometheus().splitlines() if ln.startswith(prefix)]
    assert len(lines) == 1
    assert float(lines[0][len(prefix) :]) >= before


def test_a_failed_pass_still_updates_the_last_run_gauge():
    from video_studio import worker

    def boom():
        raise RuntimeError("down")

    worker.supervise("reaper-test-loop", boom, 0, passes=1)

    text = observability.render_prometheus()
    assert 'worker_loop_last_run_timestamp_seconds{loop="reaper-test-loop"}' in text
