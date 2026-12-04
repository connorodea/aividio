"""Tests for the clipsmachine engine wrapper.

The engine is loaded by file path and clipsmachine is faked, so these run
without the heavy vidmation provider stack or a real clipsmachine install.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

_ENGINE_PATH = (
    Path(__file__).resolve().parents[2]
    / "src" / "vidmation" / "services" / "clipsmachine" / "engine.py"
)


def _load_engine():
    spec = importlib.util.spec_from_file_location("_cm_engine", _ENGINE_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_cm_engine"] = mod  # needed before exec so dataclasses resolve
    spec.loader.exec_module(mod)
    return mod


def _install_fake_clipsmachine(clip_files, record):
    """Register a fake clipsmachine.pipeline in sys.modules."""

    class Options:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class _Result:
        def __init__(self):
            self.source_id = "vid123"
            self.clip_files = list(clip_files)
            self.out_dir = "clips_output/vid123"

    def run(source, options):
        record["source"] = source
        record["options"] = options
        return _Result()

    pkg = types.ModuleType("clipsmachine")
    pipeline = types.ModuleType("clipsmachine.pipeline")
    pipeline.Options = Options
    pipeline.run = run
    pkg.pipeline = pipeline
    sys.modules["clipsmachine"] = pkg
    sys.modules["clipsmachine.pipeline"] = pipeline


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    sys.modules.pop("clipsmachine", None)
    sys.modules.pop("clipsmachine.pipeline", None)


def test_generate_clips_maps_request_and_returns_results():
    record = {}
    _install_fake_clipsmachine(["a.mp4", "b.mp4"], record)
    engine = _load_engine()

    req = engine.ClipRequest(source="https://youtu.be/x", num_clips=2,
                             reframe="crop", captions="animated",
                             out_dir="/tmp/out")
    result = engine.generate_clips(req)

    assert result.count == 2
    assert result.clip_files == ["a.mp4", "b.mp4"]
    assert result.source_id == "vid123"
    # request fields are mapped onto clipsmachine Options
    opts = record["options"]
    assert opts.num_clips == 2
    assert opts.reframe == "crop"
    assert opts.captions == "animated"
    assert opts.output_root == "/tmp/out"
    assert opts.picker == "heuristic"
    assert record["source"] == "https://youtu.be/x"


def test_no_clips_raises():
    _install_fake_clipsmachine([], {})
    engine = _load_engine()
    with pytest.raises(engine.ClipsMachineError, match="no clips"):
        engine.generate_clips(engine.ClipRequest(source="x"))


def test_missing_clipsmachine_raises_with_install_hint():
    sys.modules.pop("clipsmachine", None)
    sys.modules.pop("clipsmachine.pipeline", None)
    engine = _load_engine()
    # Block import so the lazy loader hits ImportError.
    sys.modules["clipsmachine"] = None  # type: ignore[assignment]
    try:
        with pytest.raises(engine.ClipsMachineError, match="pip install"):
            engine.generate_clips(engine.ClipRequest(source="x"))
    finally:
        sys.modules.pop("clipsmachine", None)
