"""video_studio.effects: pack loading, per-job planning, missing-asset fallback and the ffmpeg graph."""

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from video_studio import effects as fx
from video_studio.config import Settings
from video_studio.effects import EffectsSpec, Graph, OverlayLayer
from video_studio.timeline import Effects, Timeline

FLASH, GATE = "transition-fg-flash-s", "transition-fg-gate-m"
SPEC = EffectsSpec(
    transitions=[FLASH, GATE],
    transition_sfx=["sfx-click"],
    intro_sfx=["sfx-click"],
    overlays=[
        OverlayLayer(choices=["overlay-16mm-grain"], opacity=0.5),
        OverlayLayer(choices=["overlay-dirt-film"], opacity=0.6),
        OverlayLayer(choices=["overlay-frame"], opacity=0.8),
    ],
    luts=["lut-vintage-lut-01"],
    lut_strength=0.7,
    fonts=["font-dejavubold"],
    music=["music-bed"],
)
CUTS = [3000, 6000, 9000, 12000]


def _manifest(assets: list[dict]) -> dict:
    return {"version": 1, "license": "attested-by-owner-2026-10-24", "assets": assets}


def _fake_pack(tmp_path: Path, assets: list[dict]) -> Path:
    for a in assets:
        (tmp_path / a["path"]).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / a["path"]).write_bytes(b"x")
    (tmp_path / "effects-manifest.json").write_text(json.dumps(_manifest(assets)))
    return tmp_path


def _asset(aid: str, kind: str, **extra) -> dict:
    sub = {"sfx": "sfx", "music": "music"}.get(kind, kind + "s")
    return {
        "id": aid,
        "kind": kind,
        "path": f"{sub}/{aid}.bin",
        "source": f"SRC/{aid}",
        "sha256": hashlib.sha256(b"x").hexdigest(),
        "size_bytes": 1,
        "license": "attested-by-owner-2026-10-24",
        **extra,
    }


FAKE = [
    _asset("transition-a", "transition", duration_ms=500, blend="screen"),
    _asset("transition-b", "transition", duration_ms=500, blend="multiply", sfx="sfx-b"),
    _asset("transition-c", "transition", duration_ms=500, blend="screen"),
    _asset("sfx-b", "sfx", duration_ms=400),
    _asset("sfx-click", "sfx", duration_ms=300),
    _asset("overlay-grain", "overlay", blend="overlay", duration_ms=2000),
    _asset("overlay-dust", "overlay", blend="screen", duration_ms=2000),
    *[_asset(f"lut-{i}", "lut") for i in range(6)],
    *[_asset(f"font-{i}", "font") for i in range(4)],
    _asset("music-bed", "music", duration_ms=600_000),
]
FAKE_SPEC = EffectsSpec(
    transitions=["transition-a", "transition-b", "transition-c"],
    transition_sfx=["sfx-click"],
    overlays=[OverlayLayer(choices=["overlay-grain", "overlay-dust"], opacity=0.4)],
    luts=[f"lut-{i}" for i in range(6)],
    fonts=[f"font-{i}" for i in range(4)],
    music=["music-bed"],
)


@pytest.fixture
def lib(tmp_path):
    return fx.load_library(_fake_pack(tmp_path, FAKE))


def test_effects_dir_empty_means_off(monkeypatch):
    monkeypatch.setenv("VS_EFFECTS_DIR", "")
    assert Settings().effects_dir is None
    monkeypatch.setenv("VS_EFFECTS_DIR", "/opt/video-studio/effects")
    assert Settings().effects_dir == Path("/opt/video-studio/effects")


def test_load_library_warns_and_returns_none_without_a_pack(tmp_path, caplog):
    assert fx.load_library(None) is None
    with caplog.at_level(logging.WARNING):
        assert fx.load_library(tmp_path / "missing") is None
        (tmp_path / "effects-manifest.json").write_text("{not json")
        assert fx.load_library(tmp_path) is None
    assert "no pack manifest" in caplog.text and "unreadable pack manifest" in caplog.text


def test_plan_is_deterministic_per_seed_and_varies_across_jobs(lib):
    a = fx.plan_effects(FAKE_SPEC, lib, "job-1", CUTS, 15000)
    assert a == fx.plan_effects(FAKE_SPEC, lib, "job-1", CUTS, 15000)
    looks = {
        json.dumps(fx.plan_effects(FAKE_SPEC, lib, f"job-{i}", CUTS, 15000).model_dump(), sort_keys=True)
        for i in range(12)
    }
    assert len(looks) >= 8
    assert len({fx.plan_effects(FAKE_SPEC, lib, f"job-{i}", CUTS, 15000).lut.asset_id for i in range(20)}) > 2


def test_plan_places_transitions_on_cuts_with_sound(lib):
    plan = fx.plan_effects(FAKE_SPEC, lib, "job-1", CUTS, 15000)
    assert [t.start_ms for t in plan.transitions] == [c - 250 for c in CUTS]
    assert all(a.asset_id != b.asset_id for a, b in zip(plan.transitions, plan.transitions[1:], strict=False))
    for t in plan.transitions:
        expected = "sfx-b" if t.asset_id == "transition-b" else "sfx-click"
        assert any(s.asset_id == expected and s.start_ms == t.start_ms for s in plan.sfx)
    assert plan.music.offset_ms % 1000 == 0 and plan.music.offset_ms + 15000 <= 600_000
    assert {a.id for a in plan.assets} >= {t.asset_id for t in plan.transitions}
    assert all(a.provenance.license == "attested-by-owner-2026-10-24" for a in plan.assets)
    Timeline(duration_ms=15000, assets=[], items=[], effects=plan)  # validates against the timeline length


def test_plan_skips_overlapping_transitions_and_clamps_to_the_ends(lib):
    plan = fx.plan_effects(FAKE_SPEC, lib, "job-1", [100, 300, 14900], 15000)
    assert [t.start_ms for t in plan.transitions] == [0, 14500]


def test_missing_file_is_skipped_with_a_warning(tmp_path, caplog):
    root = _fake_pack(tmp_path, FAKE)
    (root / "overlays" / "overlay-grain.bin").unlink()
    library = fx.load_library(root)
    with caplog.at_level(logging.WARNING):
        plans = [fx.plan_effects(FAKE_SPEC, library, f"j{i}", CUTS, 15000) for i in range(6)]
        unknown = fx.plan_effects(EffectsSpec(luts=["lut-nope"]), library, "j", CUTS, 15000)
    assert all(o.asset_id == "overlay-dust" for p in plans for o in p.overlays)
    assert unknown is None
    assert "overlay-grain file overlays/overlay-grain.bin is missing" in caplog.text
    assert "lut-nope is not in the pack manifest" in caplog.text


def test_corrupt_or_truncated_file_is_skipped_with_a_warning(tmp_path, caplog):
    root = _fake_pack(tmp_path, FAKE)
    (root / "luts" / "lut-0.bin").write_bytes(b"y")  # same size, wrong bytes
    (root / "overlays" / "overlay-grain.bin").write_bytes(b"")  # truncated
    library = fx.load_library(root)
    with caplog.at_level(logging.WARNING):
        assert library.usable("lut-0", "lut") is None
        assert library.usable("overlay-grain", "overlay") is None
        assert library.usable("lut-1", "lut") is not None
    assert "lut-0 file luts/lut-0.bin does not match the manifest checksum" in caplog.text
    assert "overlay-grain file overlays/overlay-grain.bin is 0 bytes, manifest says 1" in caplog.text


def test_file_problem_rechecks_same_size_content_with_unchanged_timestamp(tmp_path):
    path = tmp_path / "overlay.bin"
    path.write_bytes(b"original")
    timestamp_ns = 1_700_000_000_000_000_000
    os.utime(path, ns=(timestamp_ns, timestamp_ns))
    original_stat = path.stat()
    expected = hashlib.sha256(b"original").hexdigest()
    assert fx.file_problem(path, expected, original_stat.st_size) is None

    path.write_bytes(b"tampered")
    os.utime(path, ns=(timestamp_ns, timestamp_ns))
    changed_stat = path.stat()
    assert (changed_stat.st_size, changed_stat.st_mtime_ns) == (
        original_stat.st_size,
        original_stat.st_mtime_ns,
    )
    assert fx.file_problem(path, expected, original_stat.st_size) == "does not match the manifest checksum"


def test_no_spec_or_no_pack_means_no_effects(lib):
    assert fx.plan_effects(None, lib, "j", CUTS, 15000) is None
    assert fx.plan_effects(FAKE_SPEC, None, "j", CUTS, 15000) is None


def test_usable_effects_drops_missing_files(tmp_path, lib, caplog):
    plan = fx.plan_effects(FAKE_SPEC, lib, "job-1", CUTS, 15000)
    assert fx.usable_effects(plan, lib.root) == plan
    with caplog.at_level(logging.WARNING):
        assert fx.usable_effects(plan, None) is None
        (lib.root / plan.asset(plan.lut.asset_id).path).unlink()
        (lib.root / plan.asset(plan.music.asset_id).path).unlink()
        kept = fx.usable_effects(plan, lib.root)
    assert kept.lut is None and kept.music is None and kept.transitions == plan.transitions
    assert "VS_EFFECTS_DIR is not set" in caplog.text and "missing; rendering without it" in caplog.text
    for a in plan.assets:
        (lib.root / a.path).unlink(missing_ok=True)
    assert fx.usable_effects(plan, lib.root) is None


def test_usable_effects_drops_corrupt_files(lib, caplog):
    plan = fx.plan_effects(FAKE_SPEC, lib, "job-1", CUTS, 15000)
    (lib.root / plan.asset(plan.lut.asset_id).path).write_bytes(b"y")
    (lib.root / plan.asset(plan.overlays[0].asset_id).path).write_bytes(b"")
    with caplog.at_level(logging.WARNING):
        kept = fx.usable_effects(plan, lib.root)
    assert kept.lut is None and kept.overlays == [] and kept.transitions == plan.transitions
    assert "does not match the manifest checksum; rendering without it" in caplog.text


def test_effects_reject_unknown_or_mistyped_refs():
    asset = {
        "id": "x",
        "kind": "lut",
        "path": "luts/x.cube",
        "sha256": "0",
        "provenance": {"source": "s", "license": "l"},
    }
    with pytest.raises(ValidationError, match="not a known overlay"):
        Effects(seed="s", assets=[asset], overlays=[{"asset_id": "x", "blend": "screen", "opacity": 0.5}])
    with pytest.raises(ValidationError, match="duplicate"):
        Effects(seed="s", assets=[asset, asset])
    sfx = {**asset, "id": "s", "kind": "sfx", "path": "sfx/s.wav"}
    plan = Effects(seed="s", assets=[sfx], sfx=[{"asset_id": "s", "start_ms": 900, "duration_ms": 200}])
    with pytest.raises(ValidationError, match="after timeline duration"):
        Timeline(duration_ms=1000, assets=[], items=[], effects=plan)


def test_filter_path_escapes_both_levels():
    assert fx.filter_path(Path("/a/b.cube")) == "/a/b.cube"
    assert fx.filter_path(Path("/a:b/c,d.cube")) == "/a\\\\:b/c\\,d.cube"
    assert fx.filter_path(Path("/it's.cube")) == "/it\\\\\\'s.cube"


def _timeline(plan: Effects, duration_ms: int = 15000) -> Timeline:
    return Timeline(duration_ms=duration_ms, assets=[], items=[], effects=plan)


def test_video_graph_builds_exact_length_tracks(lib):
    plan = fx.plan_effects(FAKE_SPEC, lib, "job-1", CUTS, 15000)
    g = Graph()
    out = fx.video_graph(_timeline(plan), plan, lib.root, "0:v", 5, g)
    text = ";".join(g.filters)
    assert out == "fxv" and g.count == len(plan.transitions) + len(plan.overlays)
    assert "lut3d=file=" in text and f"all_opacity={plan.lut.strength:.3f}" in text
    for blend in {t.blend for t in plan.transitions}:
        assert f"blend=all_mode={blend}" in text
        assert f"color=c={fx.NEUTRAL[blend]}" in text
    # Every transition track (fillers + clips) is exactly the video's 450 frames long.
    tracks: dict[str, int] = {}
    for line in g.filters:
        m = re.search(r"\[tg(\d+)(?:[fc]\d+|e)\]$", line)
        if m:
            frames = int(line.split("trim=end_frame=")[-1].split(",")[0])
            tracks[m.group(1)] = tracks.get(m.group(1), 0) + frames
    assert tracks and set(tracks.values()) == {450}
    assert g.inputs.count("-i") == g.count and g.inputs.count("-stream_loop") == len(plan.overlays)
    assert text.count("-threads") == 0 and g.inputs.count("-threads") == g.count


def test_audio_graph_ducks_music_under_speech(lib):
    plan = fx.plan_effects(FAKE_SPEC, lib, "job-1", CUTS, 15000)
    g = Graph()
    assert fx.audio_graph(_timeline(plan), plan, lib.root, "speech", 3, g) == "fxa"
    text = ";".join(g.filters)
    assert "[speech]asplit=2[spm][sps]" in text and "sidechaincompress" in text
    assert f"amix=inputs={1 + len(plan.sfx) + 1}" in text and "alimiter" in text
    assert g.inputs[g.inputs.index("-ss") + 1] == f"{plan.music.offset_ms / 1000:.3f}"
    quiet = plan.model_copy(update={"music": plan.music.model_copy(update={"duck": False})})
    g2 = Graph()
    fx.audio_graph(_timeline(quiet), quiet, lib.root, "speech", 3, g2)
    assert "sidechaincompress" not in ";".join(g2.filters)


def test_templates_reference_only_committed_pack_ids_and_keep_the_catalog_schema():
    from video_studio.templates import TEMPLATES, catalog

    committed = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "assets" / "effects-manifest.json"
    manifest = json.loads(committed.read_text())
    kinds = {a["id"]: a["kind"] for a in manifest["assets"]}
    with_effects = [t for t in TEMPLATES.values() if t.effects]
    assert {"vintage-film", "vhs", "cinematic"} <= {t.id for t in with_effects}
    for t in with_effects:
        assert t.effects.asset_ids() <= set(kinds), t.id
        assert all(kinds[i] == "transition" for i in t.effects.transitions)
        assert all(kinds[i] == "lut" for i in t.effects.luts)
        assert all(kinds[i] == "font" for i in t.effects.fonts)
    for entry in catalog():
        assert set(entry) == {"id", "name", "description", "caption_style", "voice"}


@pytest.mark.render
def test_lut_path_with_special_characters_renders(effects_pack, tmp_path):
    out, manifest = effects_pack
    lut = next(a for a in manifest["assets"] if a["kind"] == "lut")
    odd = tmp_path / "it's a:dir,x"
    odd.mkdir()
    shutil.copyfile(out / lut["path"], odd / "lut.cube")
    script = tmp_path / "filters.txt"
    script.write_text(f"[0:v]lut3d=file={fx.filter_path(odd / 'lut.cube')}[v]")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x64:d=0.2", "-/filter_complex", str(script)]
        + ["-map", "[v]", "-f", "null", "-"],
        check=True,
    )


def _pipeline_template(spec: EffectsSpec):
    from video_studio.templates import TEMPLATES

    return TEMPLATES["bold"].model_copy(update={"id": "fx-test", "effects": spec})


def _frames(path: Path) -> int:
    from video_studio.render import probe

    return int(next(s for s in probe(path)["streams"] if s["codec_type"] == "video")["nb_frames"])


@pytest.mark.render
def test_pipeline_renders_with_effects(effects_pack, tmp_path):
    from video_studio.pipeline import Providers, run_pipeline
    from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider
    from video_studio.render import probe

    pack, _ = effects_pack
    settings = Settings(effects_dir=pack)
    providers = Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), EspeakTTS())
    tpl = _pipeline_template(SPEC)
    summary = run_pipeline("Why owls hunt at night", tmp_path / "job", providers, settings, template=tpl)
    tl = Timeline.model_validate_json((tmp_path / "job" / "timeline.json").read_text())
    assert tl.effects is not None and tl.effects.seed == "job"
    assert tl.effects.transitions and len(tl.effects.overlays) == 3 and tl.effects.music and tl.effects.lut
    assert tl.effects.caption_font == "font-dejavubold"
    assert (summary["width"], summary["height"]) == (1080, 1920)
    out = tmp_path / "job" / "output.mp4"
    assert _frames(out) == round(summary["duration_ms"] * 30 / 1000)
    assert any(s["codec_type"] == "audio" for s in probe(out)["streams"])
    filters = (tmp_path / "job" / "work" / "filters.txt").read_text()
    assert "lut3d" in filters and "sidechaincompress" in filters and "blend=all_mode=screen" in filters


@pytest.mark.render
def test_render_succeeds_when_pack_files_vanish(effects_pack, tmp_path, caplog):
    from video_studio.pipeline import Providers, run_pipeline
    from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider

    pack, _ = effects_pack
    copy = tmp_path / "pack"
    shutil.copytree(pack, copy)
    providers = Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), EspeakTTS())
    tpl = _pipeline_template(SPEC)
    job = tmp_path / "job"
    run_pipeline("Why owls hunt", job, providers, Settings(effects_dir=copy), template=tpl, seed="s1")
    tl_text = (job / "timeline.json").read_text()
    (job / "output.mp4").unlink()
    for sub in ("overlays", "music", "luts"):
        shutil.rmtree(copy / sub)
    with caplog.at_level(logging.WARNING):
        summary = run_pipeline("Why owls hunt", job, providers, Settings(effects_dir=copy), template=tpl, seed="s1")
    assert (job / "timeline.json").read_text() == tl_text  # the plan is kept; only the render drops effects
    assert "missing; rendering without it" in caplog.text
    filters = (job / "work" / "filters.txt").read_text()
    assert "lut3d" not in filters and "sidechaincompress" not in filters and "blend=all_mode=screen" in filters
    assert _frames(job / "output.mp4") == round(summary["duration_ms"] * 30 / 1000)


def _corrupt_lut_and_truncate_overlay(pack: Path, tl: Timeline) -> tuple[Path, Path]:
    lut = pack / tl.effects.asset(tl.effects.lut.asset_id).path
    lut.write_text("LUT_3D_SIZE 4\n0 0 0\n")  # a real, unparseable LUT
    overlay = pack / tl.effects.asset(next(o.asset_id for o in tl.effects.overlays if not o.still)).path
    overlay.write_bytes(overlay.read_bytes()[:200])  # cut off mid-file
    return lut, overlay


@pytest.mark.render
def test_render_skips_corrupt_pack_files(effects_pack, tmp_path, caplog):
    from video_studio.pipeline import Providers, run_pipeline
    from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider

    pack, _ = effects_pack
    copy = tmp_path / "pack"
    shutil.copytree(pack, copy)
    providers = Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), EspeakTTS())
    tpl, job, settings = _pipeline_template(SPEC), tmp_path / "job", Settings(effects_dir=copy)
    run_pipeline("Why owls hunt", job, providers, settings, template=tpl, seed="s1")
    tl = Timeline.model_validate_json((job / "timeline.json").read_text())
    (job / "output.mp4").unlink()
    _corrupt_lut_and_truncate_overlay(copy, tl)
    with caplog.at_level(logging.WARNING):
        summary = run_pipeline("Why owls hunt", job, providers, settings, template=tpl, seed="s1")
    assert "does not match the manifest checksum; rendering without it" in caplog.text
    filters = (job / "work" / "filters.txt").read_text()
    assert "lut3d" not in filters and "blend=all_mode=screen" in filters
    assert _frames(job / "output.mp4") == round(summary["duration_ms"] * 30 / 1000)


@pytest.mark.render
def test_render_falls_back_to_no_effects_when_ffmpeg_rejects_a_pack_file(effects_pack, tmp_path, caplog):
    """A file that matches its manifest checksum but that ffmpeg cannot read (a pack built from a bad file)."""
    from video_studio.pipeline import Providers, run_pipeline
    from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider

    pack, _ = effects_pack
    copy = tmp_path / "pack"
    shutil.copytree(pack, copy)
    providers = Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), EspeakTTS())
    tpl, job, settings = _pipeline_template(SPEC), tmp_path / "job", Settings(effects_dir=copy)
    run_pipeline("Why owls hunt", job, providers, settings, template=tpl, seed="s1")
    tl = Timeline.model_validate_json((job / "timeline.json").read_text())
    (job / "output.mp4").unlink()
    corrupted = _corrupt_lut_and_truncate_overlay(copy, tl)
    sums = {str(p.relative_to(copy)): hashlib.sha256(p.read_bytes()).hexdigest() for p in corrupted}
    raw = json.loads((job / "timeline.json").read_text())
    for a in raw["effects"]["assets"]:
        a["sha256"] = sums.get(a["path"], a["sha256"])
    (job / "timeline.json").write_text(json.dumps(raw))
    with caplog.at_level(logging.WARNING):
        summary = run_pipeline("Why owls hunt", job, providers, settings, template=tpl, seed="s1")
    assert "render failed with effects" in caplog.text
    assert Timeline.model_validate_json((job / "timeline.json").read_text()).effects is None  # retries stay plain
    assert "lut3d" not in (job / "work" / "filters.txt").read_text()
    assert _frames(job / "output.mp4") == round(summary["duration_ms"] * 30 / 1000)


@pytest.mark.render
def test_missing_pack_renders_plain_video(tmp_path, caplog):
    from video_studio.pipeline import Providers, run_pipeline
    from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider

    providers = Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), EspeakTTS())
    with caplog.at_level(logging.WARNING):
        run_pipeline(
            "Why owls hunt",
            tmp_path,
            providers,
            Settings(effects_dir=tmp_path / "nope"),
            template=_pipeline_template(SPEC),
        )
    tl = Timeline.model_validate_json((tmp_path / "timeline.json").read_text())
    # Visual film effects are absent, while bundled CC0 music + transition SFX provide ducked fallback audio.
    assert tl.effects is not None
    assert not tl.effects.transitions and not tl.effects.overlays and tl.effects.lut is None
    assert tl.effects.music is not None and tl.effects.music.duck is True
    assert all(a.provenance.source == fx.BUNDLED_AUDIO_SOURCE for a in tl.effects.assets)
    assert "no pack manifest" in caplog.text


def test_effects_off_by_default_leaves_the_timeline_unchanged():
    from video_studio.pipeline import plan_job_effects
    from video_studio.templates import Look, get_template

    # Explicitly disabling effects leaves timeline effects None.
    assert (
        plan_job_effects(
            get_template("vintage-film"), Settings(), "j", [(0, 1000), (1250, 1000)], look=Look(effects=False)
        )
        is None
    )
    # Without VS_EFFECTS_DIR, templates with music/SFX fall back to bundled CC0 audio (no visual pack effects).
    fallback = plan_job_effects(get_template("vintage-film"), Settings(), "j", [(0, 1000), (1250, 1000)])
    assert fallback is not None and fallback.music is not None and fallback.music.duck is True
    assert not fallback.transitions and not fallback.overlays and fallback.lut is None
    # A missing pack with a single scene and no music/intro SFX produces no bundled effects.
    assert plan_job_effects(get_template("bold"), Settings(effects_dir=Path("/x")), "j", [(0, 1000)]) is None
