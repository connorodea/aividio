"""Timing cache and resume evidence use only synthetic audio and no providers."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from video_studio.align import WhisperAligner, Word
from video_studio.director import runner, timing
from video_studio.director.models import (
    AssetSet,
    DirectorScript,
    Line,
    Shot,
    ShotList,
    StyleBible,
    Timing,
    Verification,
    Voice,
)
from video_studio.providers.base import ProviderError
from video_studio.templates import get_template


def make_context(tmp_path, monkeypatch):
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"first synthetic narration")
    voice = Voice(
        voice="v",
        speed=1,
        wpm=150,
        loudness_lufs=-16,
        file="audio.wav",
        sha256=hashlib.sha256(audio.read_bytes()).hexdigest(),
        lines=[],
    )
    aligner = WhisperAligner(model_size="small")
    calls = []

    def words(path):
        calls.append(path.read_bytes())
        return [Word("hello", 0, 500)]

    monkeypatch.setattr(aligner, "words", words)
    monkeypatch.setattr(timing, "version", lambda _: "test-version")
    ctx = SimpleNamespace(
        job_dir=tmp_path,
        dir=tmp_path / "director",
        settings=SimpleNamespace(director_align="auto", whisper_model="small"),
        deps=SimpleNamespace(aligner=lambda: aligner),
        note=lambda *_: None,
        template=get_template("calm"),
        artifacts={},
    )
    return ctx, voice, aligner, calls


def test_word_cache_binds_audio_and_model(tmp_path, monkeypatch):
    ctx, voice, aligner, calls = make_context(tmp_path, monkeypatch)
    assert timing._aligned_words(ctx, voice)[1] == "whisper"
    assert timing._aligned_words(ctx, voice)[1] == "whisper"
    assert len(calls) == 1
    (tmp_path / voice.file).write_bytes(b"different narration")
    timing._aligned_words(ctx, voice)
    assert len(calls) == 2
    aligner.model_size = "medium"
    timing._aligned_words(ctx, voice)
    assert len(calls) == 3


def test_corrupt_or_unbound_cache_realigns_and_disabled_mode_estimates(tmp_path, monkeypatch):
    ctx, voice, _, calls = make_context(tmp_path, monkeypatch)
    (tmp_path / "words.json").write_text(json.dumps([{"text": "stale", "start_ms": 0, "end_ms": 1}]))
    timing._aligned_words(ctx, voice)
    assert len(calls) == 1
    (ctx.dir / "timing-words-cache.json").write_text("not json")
    timing._aligned_words(ctx, voice)
    assert len(calls) == 2
    (tmp_path / "words.json").write_text("broken")
    timing._aligned_words(ctx, voice)
    assert len(calls) == 3
    (tmp_path / "words.json").write_text(json.dumps([{"text": "wrong", "start_ms": 0, "end_ms": 500}]))
    timing._aligned_words(ctx, voice)
    assert len(calls) == 4
    ctx.deps.aligner = lambda: None
    assert timing._aligned_words(ctx, voice) == ([], "estimate")


def test_audio_changed_during_alignment_is_not_cached(tmp_path, monkeypatch):
    ctx, voice, aligner, _ = make_context(tmp_path, monkeypatch)

    def mutate(path):
        path.write_bytes(b"changed mid alignment")
        return [Word("word", 0, 100)]

    monkeypatch.setattr(aligner, "words", mutate)
    with pytest.raises(ProviderError, match="changed during word alignment"):
        timing._aligned_words(ctx, voice)
    assert not (tmp_path / "words.json").exists()


def test_unknown_aligner_never_reuses_or_binds_cache(tmp_path, monkeypatch):
    ctx, voice, _, calls = make_context(tmp_path, monkeypatch)
    ctx.deps.aligner = lambda: SimpleNamespace(words=lambda path: calls.append(path) or [Word("ok", 0, 100)])
    timing._aligned_words(ctx, voice)
    timing._aligned_words(ctx, voice)
    assert len(calls) == 2
    assert not (ctx.dir / "timing-words-cache.json").exists()


def test_timing_binding_changes_with_shots_voice_and_output(tmp_path, monkeypatch):
    ctx, voice, _, _ = make_context(tmp_path, monkeypatch)
    script = DirectorScript(title="Test", lines=[Line(beat=f"b{i}", text=f"Line {i}.") for i in range(1, 4)])
    style = StyleBible(look="clean", palette="blue", lighting="soft", lens="35mm")
    shot_list = ShotList(
        style=style,
        shots=[Shot(id=f"s{i}", beat=f"b{i}", line=i - 1, intent="test", source="stock_photo") for i in range(1, 4)],
    )
    ctx.artifacts = {
        "voice": voice,
        "shots": shot_list,
        "vision": AssetSet(choices=[]),
        "verify": Verification(method="skipped", script=script),
    }
    artifact = tmp_path / "timing.json"
    artifact.write_text("saved timing")
    before = timing.timing_binding(ctx, artifact)
    ctx.artifacts["shots"] = shot_list.model_copy(update={"shots": list(reversed(shot_list.shots))})
    assert timing.timing_binding(ctx, artifact) != before
    ctx.artifacts["shots"] = shot_list
    ctx.settings.whisper_model = "medium"
    assert timing.timing_binding(ctx, artifact) != before
    ctx.settings.whisper_model = "small"
    ctx.template = ctx.template.model_copy(update={"tail_ms": ctx.template.tail_ms + 1})
    assert timing.timing_binding(ctx, artifact) != before
    ctx.template = get_template("calm")
    changed_script = script.model_copy(update={"title": "Different title"})
    ctx.artifacts["verify"] = Verification(method="skipped", script=changed_script)
    assert timing.timing_binding(ctx, artifact) != before
    ctx.artifacts["verify"] = Verification(method="skipped", script=script)
    artifact.write_text("changed timing")
    assert timing.timing_binding(ctx, artifact) != before
    artifact.write_text("saved timing")
    (tmp_path / voice.file).write_bytes(b"changed audio")
    with pytest.raises(ProviderError, match="Narration differs"):
        timing.timing_binding(ctx, artifact)


@pytest.mark.parametrize(
    "changed",
    ["none", "voice", "shots", "missing_binding", "missing_timing", "failed_timing"]
    + [f"state:{t}:{d}" for t in ("failed", "running", "pending", "passed") for d in ("failed", "running", "pending")],
)
def test_runner_rejects_stale_saved_timing_without_touching_output(tmp_path, monkeypatch, changed):
    from tests.director_fixtures import config, deps, settings

    ctx, voice, _, _ = make_context(tmp_path, monkeypatch)
    ctx.deps.aligner = lambda: None
    script = DirectorScript(title="Test", lines=[Line(beat=f"b{i}", text=f"Line {i}.") for i in range(1, 4)])
    style = StyleBible(look="clean", palette="blue", lighting="soft", lens="35mm")
    shots = ShotList(
        style=style,
        shots=[Shot(id=f"s{i}", beat=f"b{i}", line=i - 1, intent="test", source="stock_photo") for i in range(1, 4)],
    )
    ctx.artifacts = {
        "voice": voice,
        "shots": shots,
        "vision": AssetSet(choices=[]),
        "verify": Verification(method="skipped", script=script),
    }
    upstream = ["voice", "shots", "vision", "verify"]
    stages = [*upstream, "timing", "assembly", "final_qa", "publish"]
    monkeypatch.setattr(runner, "ORDER", stages)
    monkeypatch.setattr(
        runner, "GROUPS", [(stage,) for stage in upstream] + [("timing",), ("assembly", "final_qa"), ("publish",)]
    )
    ctx.dir.mkdir()
    for stage in upstream:
        runner.artifact_path(tmp_path, stage).write_text(ctx.artifacts[stage].model_dump_json())
    artifact = runner.artifact_path(tmp_path, "timing")
    artifact.write_text(Timing(method="estimate", shots=[], captions=[], duration_ms=1000).model_dump_json())
    original_timing = artifact.read_bytes()
    records = {s: {"stage": s, "status": "passed"} for s in stages}
    # Passed downstream stages must have typed checkpoints and available exports,
    # even when stopping at timing.
    files = ["output.mp4", "captions.srt", "timeline.json", "script.json", "media.json", "narration.json"]
    for name in files:
        (tmp_path / name).write_text("fixture")
    for stage, payload in {
        "assembly": {"output": "output.mp4", "timeline": "timeline.json", "effects": False, "music": False},
        "final_qa": {"media": {}},
        "publish": {"files": files},
    }.items():
        runner.artifact_path(tmp_path, stage).write_text(json.dumps(payload))
    if changed == "failed_timing":
        records["timing"]["status"] = "failed"
    elif changed.startswith("state:"):
        _, timing_status, downstream_status = changed.split(":")
        records["timing"]["status"] = timing_status
        for stage in ("assembly", "final_qa", "publish"):
            records[stage]["status"] = downstream_status
    (ctx.dir / "state.json").write_text(json.dumps({"stages": records}))
    binding = timing.timing_binding(ctx, artifact)
    (ctx.dir / "timing-inputs.json").write_text(json.dumps(binding))
    output = tmp_path / "output.mp4"
    output.write_bytes(b"existing output")
    if changed == "voice":
        audio = tmp_path / voice.file
        audio.write_bytes(b"new audio")
        voice = voice.model_copy(update={"sha256": hashlib.sha256(audio.read_bytes()).hexdigest()})
        runner.artifact_path(tmp_path, "voice").write_text(voice.model_dump_json())
    elif changed == "shots":
        updated = shots.model_copy(update={"shots": list(reversed(shots.shots))})
        runner.artifact_path(tmp_path, "shots").write_text(updated.model_dump_json())
    elif changed == "missing_binding":
        (ctx.dir / "timing-inputs.json").unlink()
    elif changed == "missing_timing":
        artifact.unlink()
    d, _ = deps([])
    kwargs = dict(
        topic="test",
        job_dir=tmp_path,
        deps=d,
        settings=settings(tmp_path, director_align="auto", whisper_model="small"),
        template=ctx.template,
        config=config(),
        until="assembly" if changed.startswith("state:") else "timing",
    )
    if changed == "none":
        assert runner.run_director(**kwargs)["failed"] is None
    else:
        if changed.startswith("state:"):
            error = "Existing video output prevents rerunning"
        elif changed == "missing_timing":
            error = "Saved timing artifact is missing"
        elif changed == "failed_timing":
            error = "Timing state is inconsistent with saved output"
        else:
            error = "Saved timing inputs changed"
        with pytest.raises(ProviderError, match=error):
            runner.run_director(**kwargs)
    assert output.read_bytes() == b"existing output"
    if changed == "failed_timing" or changed.startswith("state:"):
        assert artifact.read_bytes() == original_timing
