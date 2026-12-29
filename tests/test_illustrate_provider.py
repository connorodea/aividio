"""Doodle provider selection, job-local caching and offline director assembly."""

import hashlib
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image

from tests import director_fixtures as fx
from video_studio.audio import wav_duration_ms
from video_studio.config import Settings
from video_studio.director import assemble, media
from video_studio.director.context import Ctx
from video_studio.director.llm import Director
from video_studio.director.models import (
    Angle,
    AnglePlan,
    CaptionCue,
    DirectorScript,
    ShotList,
    TimedShot,
    Timing,
    Verification,
    Voice,
    VoiceLine,
)
from video_studio.illustrate import provider as doodle
from video_studio.illustrate.build import compose_scene, scene_digest
from video_studio.illustrate.character import default_sheet
from video_studio.pipeline import build_director, build_providers
from video_studio.providers.base import ProviderError
from video_studio.render import verify_output
from video_studio.templates import get_template
from video_studio.timeline import Timeline

FIXTURES = Path(__file__).parent / "fixtures" / "illustrate"
FRAGMENT = '<rect width="1920" height="1080" fill="#a3a3a3"/><use href="#head-happy" x="250" y="180"/>'


def _no_browser(*args, **kwargs):
    pytest.fail("unexpected rasterization")


def test_unsafe_and_missing_fragments_are_non_retryable(tmp_path, monkeypatch):
    provider = doodle.SvgKitMediaProvider({"unsafe": '<use href="https://example.invalid/remote.svg#scene"/>'})
    monkeypatch.setattr(doodle, "rasterize_svg", _no_browser)
    for name, error in [("unsafe", "local ID"), ("missing", "no doodle fragment")]:
        with pytest.raises(ProviderError, match=error) as exc:
            provider.fetch(name, 0, tmp_path, 1920, 1080)
        assert not exc.value.retryable
    assert list(tmp_path.iterdir()) == []


def test_character_lock_rejects_a_scene_before_cache_lookup(tmp_path, monkeypatch):
    monkeypatch.setattr(doodle, "rasterize_svg", _no_browser)
    fragment = '<use href="#body-stand" stroke-width="12"/><use href="#head-happy" stroke="#fff"/>'
    digest = scene_digest(compose_scene(fragment, canvas=(64, 96)))
    cached = tmp_path / "doodle" / f"{digest}.png"
    cached.parent.mkdir()
    Image.new("RGB", (64, 96), "green").save(cached)
    source = {"intro": fragment}
    assert doodle.SvgKitMediaProvider(source).fetch("intro", 0, tmp_path, 64, 96).path == cached
    with pytest.raises(ProviderError, match=r"^character lock: scene 'intro': body-stand stroke-width 12") as error:
        doodle.SvgKitMediaProvider(source, sheet=default_sheet()).fetch("intro", 0, tmp_path, 64, 96)
    assert not error.value.retryable
    assert "head-happy" not in str(error.value)


def test_concurrent_cache_is_digest_keyed_and_job_local(tmp_path, monkeypatch):
    calls = []

    def fake_raster(svg, path, *, width, height, timeout_s):
        calls.append(path)
        Image.new("RGB", (width, height), "green").save(path)

    monkeypatch.setattr(doodle, "rasterize_svg", fake_raster)
    provider = doodle.SvgKitMediaProvider(lambda _scene_id: FRAGMENT, sheet=default_sheet())
    job = tmp_path / "tenant-a" / "job" / "media"
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(provider.fetch, scene, i, job, 64, 96) for i, scene in enumerate(("one", "two"))]
        results = [future.result() for future in futures]
    digest = scene_digest(compose_scene(FRAGMENT, canvas=(64, 96)))
    assert calls == [job / "doodle" / f"{digest}.png"]
    assert results[0].path == results[1].path == calls[0]
    assert provider.fetch("one", 0, job, 96, 64).path != calls[0]
    other = tmp_path / "tenant-b" / "job" / "media"
    assert provider.fetch("one", 0, other, 64, 96).path == other / "doodle" / f"{digest}.png"
    calls[0].write_bytes(b"partial")
    assert provider.fetch("two", 1, job, 64, 96).path == calls[0]
    assert len(calls) == 4


@pytest.mark.parametrize("visuals", [None, "stock", "ai"])
def test_doodle_is_opt_in_and_requires_manifest(tmp_path, monkeypatch, visuals):
    assert build_providers(Settings(pipeline="legacy")).media.name == "procedural"
    monkeypatch.setenv("VS_MEDIA_PROVIDER", "doodle")
    with pytest.raises(ProviderError, match="VS_DOODLE_SCENES_FILE is required") as exc:
        build_providers(Settings(pipeline="legacy", doodle_scenes_file=None))
    assert not exc.value.retryable
    manifest = tmp_path / "scenes.json"
    manifest.write_text('{"one": 1}', encoding="utf-8")
    monkeypatch.setenv("VS_DOODLE_SCENES_FILE", str(manifest))
    with pytest.raises(ProviderError, match="SVG fragment strings"):
        build_providers(Settings(pipeline="legacy"))
    manifest.write_text(json.dumps({"one": FRAGMENT}), encoding="utf-8")
    assert isinstance(build_providers(Settings(pipeline="legacy")).media, doodle.SvgKitMediaProvider)
    settings = Settings(
        pipeline="director",
        openrouter_api_key="unused",
        pexels_api_key="unused",
        replicate_api_token="unused",
        fal_api_key="unused",
    )
    deps = build_providers(settings, visuals=visuals)
    assert deps.director is not None and deps.director.fallback_media is deps.media and deps.director.stock is None
    assert deps.director.images is None and deps.director.images_backup is None
    assert deps.director.images_fallback is None
    direct = build_director(settings, None, visuals="ai", doodle_media=deps.media)
    assert direct.fallback_media is deps.media and direct.stock is None
    assert direct.images is None and direct.images_backup is None and direct.images_fallback is None


@pytest.mark.parametrize("pipeline", ["legacy", "director"])
@pytest.mark.parametrize(
    ("fragment", "error"),
    [
        ('<use href="#body-stand" stroke-width="12"/>', "stroke-width 12"),
        ('<use href="https://example.invalid/remote.svg#scene"/>', "unsafe SVG"),
    ],
)
def test_configured_doodle_preflights_every_scene(tmp_path, monkeypatch, pipeline, fragment, error):
    monkeypatch.setattr(doodle, "rasterize_svg", _no_browser)
    manifest = tmp_path / "scenes.json"
    manifest.write_text(json.dumps({"intro": FRAGMENT, "late": fragment}), encoding="utf-8")
    settings = Settings(
        pipeline=pipeline,
        media_provider="doodle",
        doodle_scenes_file=manifest,
        openrouter_api_key="unused",
    )
    with pytest.raises(ProviderError, match=error) as exc:
        build_providers(settings)
    assert "scene 'late'" in str(exc.value) and not exc.value.retryable
    assert not (tmp_path / "doodle").exists()
    if pipeline == "director":
        with pytest.raises(ProviderError, match=error):
            build_director(settings, None)


def test_configured_doodle_retains_the_preflight_sheet(tmp_path, monkeypatch):
    manifest = tmp_path / "scenes.json"
    manifest.write_text(json.dumps({"intro": FRAGMENT, "outro": FRAGMENT}), encoding="utf-8")
    settings = Settings(
        pipeline="director",
        media_provider="doodle",
        doodle_scenes_file=manifest,
        openrouter_api_key="unused",
    )
    checked = []
    original_check = doodle.check_fragment

    def record_check(fragment, sheet):
        checked.append(sheet)
        return original_check(fragment, sheet)

    def fake_raster(svg, path, *, width, height, timeout_s):
        Image.new("RGB", (width, height), "green").save(path)

    monkeypatch.setattr(doodle, "check_fragment", record_check)
    monkeypatch.setattr(doodle, "rasterize_svg", fake_raster)
    providers = build_providers(settings)
    assert providers.director is not None and providers.director.fallback_media is providers.media
    for index, scene in enumerate(("intro", "outro")):
        providers.media.fetch(scene, index, tmp_path / "media", 640, 360)
    assert len(checked) == 2 and checked[0] is checked[1] and checked[0] == default_sheet()


@pytest.mark.render
def test_fetch_returns_png_with_provenance_and_reuses_it(tmp_path, chromium, monkeypatch):
    provider = doodle.SvgKitMediaProvider({"scene": FRAGMENT, "alias": FRAGMENT})
    asset = provider.fetch("scene", 0, tmp_path, 640, 360)
    assert asset.kind == "image"
    assert asset.provenance.model_dump(exclude_none=True) == {"source": "doodle-kit", "license": "generated"}
    with Image.open(asset.path) as image:
        assert (image.format, image.size) == ("PNG", (640, 360))
        assert image.getpixel((10, 10))[:3] == (163, 163, 163)
        assert image.getpixel((250, 180))[:3] == (255, 255, 255)
    monkeypatch.setattr(doodle, "rasterize_svg", _no_browser)
    assert provider.fetch("alias", 1, tmp_path, 640, 360) == asset


@pytest.mark.render
@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg/ffprobe")
def test_director_doodle_renders_two_scene_landscape_mp4(tmp_path, chromium):
    replies = {row["step"]: row["reply"] for row in fx.scripted()}
    shot_plan = ShotList.model_validate(replies["shots"])
    # Begin after planning, with two pre-written scenes and their timing supplied offline.
    shots = shot_plan.model_copy(update={"shots": shot_plan.shots[:2]})
    manifest = tmp_path / "scenes.json"
    manifest.write_text(
        json.dumps(
            {
                shot.query: (FIXTURES / filename).read_text(encoding="utf-8")
                for shot, filename in zip(shots.shots, ("s004.svgfrag", "s011.svgfrag"), strict=True)
            }
        ),
        encoding="utf-8",
    )
    settings = fx.settings(
        tmp_path,
        media_provider="doodle",
        doodle_scenes_file=manifest,
        openrouter_api_key="unused",
        pexels_api_key="unused",
    )
    providers = build_providers(settings)
    deps = providers.director
    assert deps is not None and deps.fallback_media is providers.media and deps.stock is None
    vision_replies = [
        {"step": step, "reply": {**replies[step], "candidates": replies[step]["candidates"][:1]}}
        for step in ("vision:s1:1", "vision:s2:1")
    ]
    offline, chat = fx.deps(vision_replies)
    deps.chat = offline.chat
    ctx = Ctx(
        topic="Why octopuses are so intelligent",
        job_dir=tmp_path / "job",
        settings=settings,
        template=get_template("calm").model_copy(update={"canvas": (1920, 1080)}),
        director=Director(deps.chat, fx.config()),
        deps=deps,
    )
    script = DirectorScript.model_validate(replies["script"])
    captions = [line.text for line in script.lines[:2]]
    wav = fx.ToneTTS(speed=1).synthesize(" ".join(captions), ctx.job_dir / "audio" / "narration.wav")
    duration = wav_duration_ms(wav)
    cut = duration // 2
    times = [(0, cut), (cut, duration - cut)]
    ctx.artifacts.update(
        shots=shots,
        verify=Verification(method="skipped", script=script),
        angle=AnglePlan(angle=Angle.model_validate(replies["angle"])),
        voice=Voice(
            voice=None,
            speed=1,
            wpm=172,
            loudness_lufs=-16,
            file="audio/narration.wav",
            sha256=hashlib.sha256(wav.read_bytes()).hexdigest(),
            lines=[
                VoiceLine(beat=shot.beat, file="audio/narration.wav", start_ms=start, duration_ms=length, words=7)
                for shot, (start, length) in zip(shots.shots, times, strict=True)
            ],
        ),
        timing=Timing(
            method="estimate",
            shots=[
                TimedShot(shot=shot.id, start_ms=start, duration_ms=length)
                for shot, (start, length) in zip(shots.shots, times, strict=True)
            ],
            captions=[
                CaptionCue(text=text, start_ms=start, duration_ms=length)
                for text, (start, length) in zip(captions, times, strict=True)
            ],
            duration_ms=duration,
        ),
    )
    ctx.artifacts["assets"] = media.run_assets(ctx, "")
    vision = media.run_vision(ctx, "")
    ctx.artifacts["vision"] = vision
    assert media.gate_vision(ctx, vision).passed
    assembly = assemble.run_assembly(ctx, "")
    timeline = Timeline.model_validate_json((ctx.job_dir / assembly.timeline).read_text())
    assert len(timeline.visuals()) == 2
    assert [cap.text for cap in timeline.captions()] == captions
    assert sorted(chat.calls) == ["vision:s1:1", "vision:s2:1"]
    chosen = {choice.shot: choice for choice in vision.choices}
    for shot, clip in zip(shots.shots, timeline.visuals(), strict=True):
        asset = timeline.asset(clip.asset_id)
        assert chosen[shot.id].score is not None
        assert asset.provenance.model_dump(exclude_none=True) == {
            "source": "doodle-kit",
            "license": "generated",
            "qa_score": chosen[shot.id].score,
            "qa_method": "director_vision",
        }
        with Image.open(ctx.job_dir / asset.path) as image:
            assert image.size == (1920, 1080)
    info = verify_output(ctx.job_dir / assembly.output, timeline)  # ffprobe, including yuv420p and duration
    assert (info["width"], info["height"], info["video_codec"], info["audio_codec"]) == (1920, 1080, "h264", "aac")


def test_doodle_manifest_digest_is_order_independent_and_snapshots_source():
    source = {"intro": FRAGMENT, "outro": FRAGMENT + '<circle r="1"/>'}
    provider = doodle.SvgKitMediaProvider(source, sheet=default_sheet())
    digest = provider.manifest_digest()
    assert digest is not None and len(digest) == 64
    reordered = doodle.SvgKitMediaProvider(dict(reversed(list(source.items()))), sheet=default_sheet())
    assert digest == reordered.manifest_digest()
    source["intro"] += '<rect width="1"/>'
    assert provider.manifest_digest() == digest
    assert doodle.SvgKitMediaProvider(source, sheet=default_sheet()).manifest_digest() != digest
    assert doodle.SvgKitMediaProvider(source).manifest_digest() != digest
    assert doodle.SvgKitMediaProvider(lambda _: FRAGMENT).manifest_digest() is None


@pytest.mark.parametrize("change", ["none", "scene", "sheet", "provider", "callable", "unbound", "legacy"])
def test_doodle_checkpoint_binds_manifest_before_resume(tmp_path, change):
    from types import SimpleNamespace

    from video_studio.director.runner import CheckpointError, State, _require_same_request

    (tmp_path / "director").mkdir()
    provider = doodle.SvgKitMediaProvider({"intro": FRAGMENT}, sheet=default_sheet())
    ctx = SimpleNamespace(
        topic="Original topic",
        template=get_template("calm"),
        max_duration_ms=None,
        seed="episode",
        deps=SimpleNamespace(voice=None, fallback_media=provider),
    )
    state = State(tmp_path)
    _require_same_request(state, ctx)
    assert state.request["doodle_manifest_sha256"] == provider.manifest_digest()
    if change == "unbound":
        state.request.pop("doodle_manifest_sha256")
    elif change == "legacy":
        state.request = None
    state.save([])
    before = state.path.read_bytes()
    saved = State(tmp_path)
    if change == "scene":
        ctx.deps.fallback_media = doodle.SvgKitMediaProvider(
            {"intro": FRAGMENT + '<circle r="1"/>'}, sheet=default_sheet()
        )
    elif change == "sheet":
        ctx.deps.fallback_media = doodle.SvgKitMediaProvider({"intro": FRAGMENT})
    elif change == "provider":
        ctx.deps.fallback_media = None
    elif change == "callable":
        ctx.deps.fallback_media = doodle.SvgKitMediaProvider(lambda _: FRAGMENT)
    if change == "none":
        _require_same_request(saved, ctx)
    else:
        with pytest.raises(CheckpointError, match="Saved brief") as error:
            _require_same_request(saved, ctx)
        assert error.value.stage == "brief" and not error.value.retryable
    assert saved.path.read_bytes() == before
