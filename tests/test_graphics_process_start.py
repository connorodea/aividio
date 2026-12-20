"""A failed capture launch must not leave a waiting encoder behind."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from video_studio.graphics import render as graphics


@pytest.mark.parametrize("failure", [FileNotFoundError("capture missing"), KeyboardInterrupt()])
def test_capture_launch_failure_reaps_real_encoder(monkeypatch, failure):
    popen = subprocess.Popen
    children = []

    def launch(*args, **kwargs):
        if children:
            raise failure
        proc = popen(*args, **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(graphics.subprocess, "Popen", launch)
    expected = graphics.GraphicsRenderError if isinstance(failure, OSError) else KeyboardInterrupt
    try:
        with pytest.raises(expected) as error:
            graphics._start_render_processes(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                ["unused-capture"],
                dict(os.environ),
            )
        if isinstance(failure, OSError):
            assert error.value.__cause__ is failure
            assert "could not start capture" in str(error.value)
        assert len(children) == 1
        child = children[0]
        assert child.returncode is not None
        assert child.stdin.closed and child.stderr.closed
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            for pipe in (child.stdin, child.stderr):
                if pipe is not None:
                    pipe.close()


def test_encoder_launch_failure_does_not_start_capture(monkeypatch):
    calls = []

    def launch(*args, **kwargs):
        calls.append(args[0])
        raise FileNotFoundError("encoder missing")

    monkeypatch.setattr(graphics.subprocess, "Popen", launch)
    with pytest.raises(graphics.GraphicsRenderError, match="could not start ffmpeg"):
        graphics._start_render_processes(["encoder"], ["capture"], {})
    assert calls == [["encoder"]]


def test_successful_pair_preserves_streams_and_capture_environment():
    encoder, capture = graphics._start_render_processes(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
        [sys.executable, "-c", "import os; print(os.environ['FIXTURE'])"],
        {**os.environ, "FIXTURE": "capture-only"},
    )
    try:
        output, _ = capture.communicate(timeout=5)
        encoder.communicate(input=b"frame", timeout=5)
        assert output == b"capture-only\n"
        assert encoder.returncode == capture.returncode == 0
    finally:
        for child in (encoder, capture):
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            for pipe in (child.stdin, child.stdout, child.stderr):
                if pipe is not None:
                    pipe.close()
