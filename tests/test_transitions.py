"""Scene transitions and per-job look options (VS-11-001, VS-11-002)."""

import json
import logging
import subprocess
import uuid
from pathlib import Path

import pytest
from pydantic import ValidationError

from video_studio.config import Settings, get_settings
from video_studio.pipeline import CaptionChoice, Providers, pack_warning, plan_cuts, run_pipeline
from video_studio.providers.base import ProviderError
from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider
from video_studio.render import probe, xfade_frames
from video_studio.templates import (
    PACK_TRANSITIONS,
    TEMPLATES,
    TRANSITIONS,
    Look,
    get_template,
    resolve_look,
    transition_catalog,
)
from video_studio.timeline import XFADE_TRANSITIONS, CutFx, Effects, Timeline, TransitionFx

# --- templates and look -------------------------------------------------------------------------------------


def test_every_template_has_pack_transitions_an_effects_preset_and_a_plain_fallback():
    for t in TEMPLATES.values():
        assert t.effects is not None, t.id
        assert t.effects.transitions, t.id
        assert t.effects.luts or t.effects.overlays, t.id  # a grade or a texture
        assert t.transition in XFADE_TRANSITIONS, t.id


def test_transition_names_cover_template_none_pack_and_xfade():
    assert TRANSITIONS[:2] == ("auto", "none")
    assert {"film-burn", "film-gate", "glitch"} == set(PACK_TRANSITIONS)
    assert set(XFADE_TRANSITIONS) < set(TRANSITIONS)
    rows = transition_catalog()
    assert [r["id"] for r in rows] == list(TRANSITIONS)
    assert {r["kind"] for r in rows} == {"template", "none", "pack", "xfade"}
    assert json.loads(json.dumps(rows)) == rows


@pytest.mark.parametrize("bad", ["", "wipe", "FADE", "film_burn", "custom"])
def test_look_rejects_unknown_transitions(bad):
    with pytest.raises(ValidationError, match="unknown transition"):
        Look(transition=bad)


def test_pack_transition_needs_effects_on():
    with pytest.raises(ValidationError, match="needs effects on"):
        Look(transition="glitch", effects=False)
    assert Look(transition="fade", effects=False).effects is False


def test_resolve_look():
    bold = get_template("bold")
    spec, name = resolve_look(bold)
    assert spec == bold.effects and name == "smoothup"
    spec, name = resolve_look(bold, Look(transition="none"))
    assert spec.transitions == [] and spec.luts == bold.effects.luts and name is None
    spec, name = resolve_look(bold, Look(transition="circleopen"))
    assert spec.transitions == [] and name == "circleopen"
    spec, name = resolve_look(bold, Look(transition="glitch"))
    assert spec.transitions == PACK_TRANSITIONS["glitch"] and name == "smoothup"
    spec, name = resolve_look(bold, Look(effects=False))
    assert spec is None and name == "smoothup"
    spec, name = resolve_look(bold, Look(transition="none", effects=False))
    assert spec is None and name is None


def _fx(transitions: list[TransitionFx]) -> Effects:
    from video_studio.timeline import EffectAsset, Provenance

    assets = [
        EffectAsset(
            id=t.asset_id, kind="transition", path="t.mp4", sha256="0", provenance=Provenance(source="x", license="y")
        )
        for t in transitions
    ]
    return Effects(seed="s", assets=assets, transitions=transitions)


def test_plan_cuts_fills_in_only_when_the_pack_does_not_cover_the_cuts():
    bold = get_template("bold")
    cuts = plan_cuts(bold, None, None, [1200, 2400])
    assert cuts == [CutFx(at_ms=1200, name="smoothup"), CutFx(at_ms=2400, name="smoothup")]
    covered = _fx([TransitionFx(asset_id="t", start_ms=1000, duration_ms=400, blend="screen")])
    assert plan_cuts(bold, None, covered, [1200]) == []
    # A pack overlay cannot cover a later cut once the overlay ends.
    assert plan_cuts(bold, None, covered, [1200, 1400, 2400]) == [
        CutFx(at_ms=1400, name="smoothup"),
        CutFx(at_ms=2400, name="smoothup"),
    ]
    assert plan_cuts(bold, Look(transition="none"), None, [1200]) == []
    assert plan_cuts(bold, Look(transition="dissolve", effects=False), None, [1200])[0].name == "dissolve"
    assert plan_cuts(bold, None, None, [0]) == []


def test_pack_warning_only_when_the_pack_was_asked_for_and_missing():
    bold = get_template("bold")
    assert "effects pack was not available" in pack_warning(bold, None, None)
    assert pack_warning(bold, Look(effects=False), None) is None
    assert pack_warning(bold, None, _fx([])) is None


# --- timeline and renderer maths ----------------------------------------------------------------------------


def _timeline(scene_ms: list[int], cuts: list[CutFx]) -> Timeline:
    from video_studio.timeline import Asset, VisualClip

    items, start = [], 0
    for i, ms in enumerate(scene_ms):
        items.append(VisualClip(asset_id=f"v{i}", start_ms=start, duration_ms=ms))
        start += ms
    assets = [
        Asset(id=f"v{i}", kind="image", path=f"v{i}.png", sha256="0", provenance={"source": "t", "license": "t"})
        for i in range(len(scene_ms))
    ]
    return Timeline(duration_ms=start, assets=assets, items=items, cuts=cuts)


def test_cut_rejects_unknown_names_and_cuts_after_the_end():
    with pytest.raises(ValidationError):
        CutFx(at_ms=1000, name="custom")
    with pytest.raises(ValidationError):
        CutFx(at_ms=0, name="fade")
    with pytest.raises(ValidationError, match="after the timeline end"):
        _timeline([1000], [CutFx(at_ms=1000, name="fade")])


def test_xfade_frames_fit_short_scenes_and_ignore_stray_cuts():
    tl = _timeline(
        [2000, 300, 2000, 2000],
        [CutFx(at_ms=2000, name="fade"), CutFx(at_ms=2300, name="fade"), CutFx(at_ms=999, name="fade")],
    )
    # 0.5 s = 15 frames; next to a 9-frame scene it is cut to 4 frames; no cut at 4300 ms -> hard cut.
    assert xfade_frames(tl, tl.visuals()) == [4, 4, 0]
    tiny = _timeline([2000, 60, 2000], [CutFx(at_ms=2000, name="fade")])
    assert xfade_frames(tiny, tiny.visuals()) == [0, 0]  # below 2 frames: dropped


# --- renders ------------------------------------------------------------------------------------------------


def _frames(path: Path) -> int:
    return int(next(s for s in probe(path)["streams"] if s["codec_type"] == "video")["nb_frames"])


def _luma(path: Path, t: float) -> float:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1",
         "-vf", "scale=54:96,format=gray", "-f", "rawvideo", "-"],
        capture_output=True,
        check=True,
    ).stdout  # fmt: skip
    return sum(raw) / len(raw)


def _providers() -> Providers:
    return Providers(DeterministicScriptProvider(), ProceduralMediaProvider(), EspeakTTS())


@pytest.mark.render
def test_default_job_without_pack_gets_xfade_transitions_and_a_warning(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        summary = run_pipeline("Why owls hunt", tmp_path, _providers(), Settings(), template=get_template("bold"))
    tl = Timeline.model_validate_json((tmp_path / "timeline.json").read_text())
    # Visual film effects stay off without the pack, while bundled CC0 transition SFX may be attached.
    assert tl.effects is None or (not tl.effects.transitions and not tl.effects.overlays and tl.effects.lut is None)
    assert len(tl.cuts) == len(tl.visuals()) - 1 >= 1
    assert all(c.name == "smoothup" for c in tl.cuts)
    assert [c.at_ms for c in tl.cuts] == [v.start_ms for v in tl.visuals()[1:]]
    assert "VS_EFFECTS_DIR is not set" in caplog.text
    assert summary["warnings"] and "plain transitions" in summary["warnings"][0]
    assert "xfade=transition=smoothup" in (tmp_path / "work").joinpath("base_filters.txt").read_text()
    assert _frames(tmp_path / "output.mp4") == round(tl.duration_ms * 30 / 1000)
    assert abs(summary["duration_ms"] - tl.duration_ms) <= 150


@pytest.mark.render
def test_hard_cuts_and_no_effects_render_without_xfade(tmp_path):
    summary = run_pipeline(
        "Why owls hunt",
        tmp_path,
        _providers(),
        Settings(),
        template=get_template("bold"),
        look=Look(transition="none", effects=False),
    )
    tl = Timeline.model_validate_json((tmp_path / "timeline.json").read_text())
    assert tl.cuts == [] and tl.effects is None and "warnings" not in summary
    assert not (tmp_path / "work" / "base_filters.txt").exists()
    assert _frames(tmp_path / "output.mp4") == round(tl.duration_ms * 30 / 1000)


@pytest.mark.render
def test_transition_and_caption_style_render_together(tmp_path):
    summary = run_pipeline(
        "Why owls hunt",
        tmp_path,
        _providers(),
        Settings(),
        template=get_template("bold"),
        look=Look(transition="circleopen", effects=False),
        captions=CaptionChoice(style="neon"),
    )
    tl = Timeline.model_validate_json((tmp_path / "timeline.json").read_text())
    assert tl.caption_preset is not None and tl.caption_preset.style == "neon"
    assert len(tl.cuts) == len(tl.visuals()) - 1 >= 1 and all(c.name == "circleopen" for c in tl.cuts)
    assert "xfade=transition=circleopen" in (tmp_path / "work" / "base_filters.txt").read_text()
    streams = probe(tmp_path / "output.mp4")["streams"]
    video = next(s for s in streams if s["codec_type"] == "video")
    assert (video["width"], video["height"]) == (1080, 1920)
    assert any(s["codec_type"] == "audio" for s in streams)
    assert _frames(tmp_path / "output.mp4") == round(tl.duration_ms * 30 / 1000)
    assert abs(summary["duration_ms"] - tl.duration_ms) <= 150


@pytest.mark.render
def test_fadeblack_is_visible_at_the_cut(tmp_path):
    run_pipeline(
        "Why owls hunt",
        tmp_path,
        _providers(),
        Settings(),
        template=get_template("bold"),
        look=Look(transition="fadeblack", effects=False),
    )
    tl = Timeline.model_validate_json((tmp_path / "timeline.json").read_text())
    cut = tl.cuts[0].at_ms / 1000
    out = tmp_path / "output.mp4"
    # Mid-transition the picture passes through black; a quarter-second either side it does not.
    assert _luma(out, cut) < 0.5 * min(_luma(out, cut - 0.4), _luma(out, cut + 0.4))


@pytest.mark.render
def test_pack_transitions_used_when_the_pack_is_present(effects_pack, tmp_path):
    from video_studio.effects import EffectsSpec

    effects_pack, _ = effects_pack
    spec = EffectsSpec(transitions=["transition-fg-flash-s"], luts=["lut-vintage-lut-01"])
    template = TEMPLATES["bold"].model_copy(update={"id": "fx-test", "effects": spec})
    summary = run_pipeline(
        "Why owls hunt", tmp_path, _providers(), Settings(effects_dir=effects_pack), template=template
    )
    tl = Timeline.model_validate_json((tmp_path / "timeline.json").read_text())
    assert tl.effects is not None and tl.effects.transitions and tl.cuts == []
    assert "warnings" not in summary
    # An explicit xfade name replaces the pack's transitions but keeps the grade.
    other = tmp_path / "xf"
    run_pipeline(
        "Why owls hunt", other, _providers(), Settings(effects_dir=effects_pack), template=template,
        look=Look(transition="wipeleft"),
    )  # fmt: skip
    tl = Timeline.model_validate_json((other / "timeline.json").read_text())
    assert tl.effects is not None and tl.effects.transitions == [] and tl.effects.lut is not None
    assert {c.name for c in tl.cuts} == {"wipeleft"}


# --- API ----------------------------------------------------------------------------------------------------


@pytest.fixture
def no_enqueue(monkeypatch):
    calls = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: calls.append(job_id))
    return calls


@pytest.mark.db
def test_api_lists_transitions(client, make_tenant):
    _, h = make_tenant()
    r = client.get("/v1/transitions", headers=h)
    assert r.status_code == 200 and [t["id"] for t in r.json()] == list(TRANSITIONS)
    assert client.get("/v1/transitions").status_code == 401


@pytest.mark.db
def test_api_rejects_bad_look_options(client, make_tenant, no_enqueue):
    _, h = make_tenant()
    for body in (
        {"topic": "How tides work", "transition": "spin"},
        {"topic": "How tides work", "transition": 3},
        {"topic": "How tides work", "effects": "maybe"},
        {"topic": "How tides work", "transition": "film-burn", "effects": False},
        {"source_upload_id": str(uuid.uuid4()), "transition": "fade"},
        {"source_upload_id": str(uuid.uuid4()), "effects": False},
    ):
        r = client.post("/v1/jobs", json=body, headers=h)
        assert r.status_code == 422, (body, r.text)
    r = client.post("/v1/jobs", json={"topic": "How tides work", "transition": "spin"}, headers=h)
    assert "unknown transition" in r.text
    assert no_enqueue == []


@pytest.mark.db
def test_api_stores_look_with_isolation_and_idempotency(client, make_tenant, no_enqueue):
    _, ha = make_tenant("a")
    _, hb = make_tenant("b")
    key = {**ha, "Idempotency-Key": "look-1"}
    body = {"topic": "How tides work", "transition": "circleopen", "effects": False}
    r = client.post("/v1/jobs", json=body, headers=key)
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["options"] == {"transition": "circleopen", "effects": False}
    assert client.post("/v1/jobs", json=body, headers=key).json()["id"] == job["id"]
    assert client.post("/v1/jobs", json={**body, "transition": "fade"}, headers=key).status_code == 409
    assert client.post("/v1/jobs", json={"topic": "How tides work"}, headers=key).status_code == 409
    assert len(no_enqueue) == 1
    assert client.get(f"/v1/jobs/{job['id']}", headers=hb).status_code == 404
    assert client.get(f"/v1/jobs/{job['id']}/files", headers=hb).status_code == 404
    # Defaults store nothing, so existing calls produce the same job as before.
    plain = client.post("/v1/jobs", json={"topic": "How tides work", "transition": "auto", "effects": True}, headers=ha)
    assert plain.json()["options"] is None
    pack = client.post("/v1/jobs", json={"topic": "How tides work", "transition": "glitch"}, headers=ha)
    assert pack.json()["options"] == {"transition": "glitch"}


@pytest.mark.db
def test_api_stores_look_with_caption_and_visuals_options(client, make_tenant, no_enqueue):
    _, headers = make_tenant("a")
    key = {**headers, "Idempotency-Key": "look-combined"}
    body = {
        "topic": "How tides work",
        "transition": "fade",
        "effects": False,
        "caption_style": "neon",
        "visuals": "stock",
        "speed": 1.1,
    }
    r = client.post("/v1/jobs", json=body, headers=key)
    assert r.status_code == 202, r.text
    assert r.json()["options"] == {
        "transition": "fade",
        "effects": False,
        "caption_style": "neon",
        "visuals": "stock",
        "speed": 1.1,
    }
    assert client.post("/v1/jobs", json=body, headers=key).json()["id"] == r.json()["id"]
    assert client.post("/v1/jobs", json={**body, "caption_style": "fire"}, headers=key).status_code == 409
    assert client.post("/v1/jobs", json={**body, "effects": True}, headers=key).status_code == 409
    assert len(no_enqueue) == 1


@pytest.mark.db
def test_worker_passes_the_look_to_the_pipeline(make_tenant, monkeypatch):
    from video_studio import jobs
    from video_studio.db import Job, session_scope

    tenant_id, _ = make_tenant()
    seen = []

    def fake_run(topic, directory, providers, settings, **kw):
        seen.append(kw["look"])
        raise ProviderError("stop here", retryable=False)

    monkeypatch.setattr(jobs, "run_pipeline", fake_run)
    for options in ({"transition": "fadewhite", "effects": False}, None):
        with session_scope() as db:
            job = Job(tenant_id=uuid.UUID(tenant_id), topic="How tides work", options=options)
            db.add(job)
            db.flush()
            job_id = job.id
        jobs.execute(job_id, get_settings(), _providers(), final_attempt=True)
    assert seen == [Look(transition="fadewhite", effects=False), Look()]


def test_transition_families_leave_out_all_black_assets():
    # These two pack files are black in every frame; with the screen blend a cut on them looks like a hard cut.
    black = {"transition-fg-transition-01-d", "transition-ge-transition-02-d"}
    for name, ids in PACK_TRANSITIONS.items():
        assert not black & set(ids), name
    for template in TEMPLATES.values():
        if template.effects is not None:
            assert not black & set(template.effects.transitions), template.id
