"""Episode templates can be rebound and retimed without changing their source."""

import importlib.util
import json
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from defusedxml import ElementTree

KIT = Path(__file__).resolve().parents[1] / "examples" / "moon-in-a-bowl"


def load_builder():
    spec = importlib.util.spec_from_file_location("example_episode_builder", KIT / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_real_prior_covers_the_composition_and_retimes_each_selected_section():
    template = json.loads((KIT / "moon-in-a-bowl.json").read_text())
    original = json.dumps(template)
    builder = load_builder()
    parts = [{"use": section["id"]} for section in template["sections"]]
    clips, signals, frames = builder.bind(template, {"version": 1, "title": "Original pacing", "sections": parts})
    assert len(clips) == 85 and frames == 20160
    assert sum(shot["frames"] for shot in clips) == frames
    assert len({shot["slot"] for shot in clips}) == 44
    assert len([cue for cue in signals if cue["type"] == "section"]) == 16
    other = json.loads((KIT / "next-episode.example.json").read_text())
    shorter, cues, frames = builder.bind(template, other)
    assert frames == 168 and len(shorter) == 5
    assert shorter[2]["start"] == 72
    assert any(cue["type"] == "cue" and cue["frame"] == 103 for cue in cues)
    assert shorter[-1]["start"] + shorter[-1]["frames"] == frames
    assert json.dumps(template) == original


@pytest.mark.parametrize("overrides", [{"shot-003": 200}, {"shot-003": 0}, {"missing": 72}])
def test_invalid_cue_boundaries_are_refused(overrides):
    template = json.loads((KIT / "moon-in-a-bowl.json").read_text())
    episode = json.loads((KIT / "next-episode.example.json").read_text())
    episode["sections"][0]["cut_frames"] = overrides
    with pytest.raises(ValueError, match="cut|Cuts"):
        load_builder().bind(template, episode)


@pytest.mark.parametrize(
    ("channels", "rate", "layout"), [(1, 44100, "mono"), (2, 48000, "stereo"), (6, 48000, "surround")]
)
def test_edit_carries_the_source_audio_channels_into_resolve(tmp_path, monkeypatch, channels, rate, layout):
    builder = load_builder()
    template = KIT / "moon-in-a-bowl.json"
    episode = json.loads((KIT / "next-episode.example.json").read_text())
    del episode["bind"], episode["library"]
    clips, _, _ = builder.bind(json.loads(template.read_text()), episode)
    slots = {"lut", "grain", "burn", *(shot["slot"] for shot in clips)}
    (tmp_path / "picture").write_bytes(b"visual fixture")
    episode["assets"] = {slot: {"path": "picture", "license": "test"} for slot in slots}
    with wave.open(str(tmp_path / "mix.wav"), "wb") as mix:
        mix.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        mix.writeframes(bytes(7 * rate * channels * 2))
    episode["assets"]["mix"] = {"path": "mix.wav", "license": "test"}
    spec = tmp_path / "episode.json"
    spec.write_text(json.dumps(episode))
    # Plate encoding is independent of audio metadata. Exercise the real probe and edit export.
    monkeypatch.setattr(builder, "make_plate", lambda path, *_: path.write_bytes(b"plate"))
    out = tmp_path / "edit"
    builder.build(SimpleNamespace(template=template, episode=spec, cache=tmp_path / "cache", out=out, render=False))
    root = ElementTree.parse(out / "edit.fcpxml")
    asset = root.find("./resources/asset[@id='mix']")
    assert (asset.get("audioSources"), asset.get("audioChannels"), asset.get("audioRate")) == (
        "1",
        str(channels),
        str(rate),
    )
    sequence = root.find(".//sequence")
    assert (sequence.get("audioLayout"), sequence.get("audioRate")) == (layout, "48k")
