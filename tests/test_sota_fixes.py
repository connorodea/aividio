"""Regression tests for the 8 VS-13-006 SOTA video quality gaps."""

from __future__ import annotations

import io
import json
import statistics
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from video_studio.align import Word, forced_align_cues
from video_studio.config import Settings
from video_studio.director.assemble import build_timeline, wer
from video_studio.director.models import (
    Angle,
    AnglePlan,
    AssetSet,
    Candidate,
    CaptionCue,
    DirectorScript,
    Hook,
    Line,
    Shot,
    ShotChoice,
    ShotList,
    StyleBible,
    TimedShot,
    Timing,
    Verification,
    Voice,
    VoiceLine,
)
from video_studio.director.timing import SHORT_SPLIT_MS, split_long
from video_studio.effects import (
    BUNDLED_AUDIO_SOURCE,
    Graph,
    audio_graph,
    load_bundled_audio_library,
    plan_bundled_audio_effects,
)
from video_studio.metadata import build_metadata, chapters_from, source_for
from video_studio.pipeline import (
    CaptionChoice,
    Providers,
    SceneMediaQuery,
    VisualsChoice,
    build_providers,
    plan_job_effects,
    plan_timeline,
    summarize_visuals_provenance,
)
from video_studio.providers.base import MediaResult, ProviderError, Script
from video_studio.providers.budget import FallbackMediaProvider
from video_studio.providers.offline import EspeakTTS, ProceduralMediaProvider
from video_studio.providers.pexels import PexelsMediaProvider
from video_studio.research.factsheet import EntityResult, Subject, classify_medical_intent, identify
from video_studio.research.llm import Budget, OpenRouterChat
from video_studio.stock_qa import extract_stock_query, score_stock_candidate
from video_studio.templates import (
    CINEMATIC_SHORT_SPEED,
    LONG_FORM_GAP_MS,
    SHORT_GAP_MS,
    Look,
    Template,
    get_template,
    narration_gap_ms,
    narration_speed,
)
from video_studio.timeline import Asset, Caption, Provenance, Timeline, VisualClip

# ---------------------------------------------------------------------------
# Gap 1: Provenance honesty
# ---------------------------------------------------------------------------


def test_gap1_fallback_media_provider_records_fallback_from_and_reason(tmp_path):
    class FailingAI:
        name = "replicate_image"

        def fetch(self, query, index, out_dir, width, height):
            raise ProviderError("replicate HTTP 402: insufficient credit", retryable=False)

    class StockFallback:
        name = "pexels"

        def fetch(self, query, index, out_dir, width, height):
            p = out_dir / f"pexels_{index}.mp4"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"mp4")
            return MediaResult(
                path=p,
                kind="video",
                provenance=Provenance(source="pexels", license="Pexels License", url="https://pexels.com/1"),
            )

    provider = FallbackMediaProvider(FailingAI(), StockFallback())
    res = provider.fetch("suspension bridge", 0, tmp_path, 1080, 1920)
    assert res.provenance.source == "pexels"
    assert res.provenance.fallback_from == "replicate_image"
    assert "402" in (res.provenance.fallback_reason or "")


def test_gap1_summarize_visuals_provenance_reports_stock_when_all_ai_fell_back(tmp_path):
    media = [
        {
            "kind": "video",
            "path": f"media/pexels_{i}.mp4",
            "sha256": f"{i:064x}",
            "provenance": {
                "source": "pexels",
                "license": "Pexels License",
                "fallback_from": "replicate_image",
                "fallback_reason": "HTTP 402 insufficient credit",
            },
        }
        for i in range(7)
    ]
    (tmp_path / "media.json").write_text(json.dumps(media))
    choice = VisualsChoice(requested="ai", used="ai")

    prov, warning = summarize_visuals_provenance(tmp_path, choice)
    assert prov["requested"] == "ai"
    assert prov["used"] == "stock"
    assert prov["degraded"] is True
    assert len(prov["scenes"]) == 7
    assert all(s["source"] == "pexels" and s["fallback_from"] == "replicate_image" for s in prov["scenes"])
    assert prov["fallback_reasons"] == ["HTTP 402 insufficient credit"]
    assert warning is not None and "7/7" in warning


def test_gap1_summarize_visuals_provenance_reports_hybrid_and_pure_ai(tmp_path):
    hybrid = [
        {"kind": "image", "path": "media/a.png", "sha256": "a" * 64, "provenance": {"source": "replicate"}},
        {
            "kind": "video",
            "path": "media/b.mp4",
            "sha256": "b" * 64,
            "provenance": {"source": "pexels", "fallback_from": "replicate", "fallback_reason": "budget cap"},
        },
    ]
    (tmp_path / "media.json").write_text(json.dumps(hybrid))
    prov, warning = summarize_visuals_provenance(tmp_path, VisualsChoice("ai", "ai"))
    assert prov["used"] == "hybrid" and prov["degraded"] is True and warning is not None

    pure_ai = [
        {"kind": "image", "path": "media/a.png", "sha256": "a" * 64, "provenance": {"source": "fal_image"}},
    ]
    (tmp_path / "media.json").write_text(json.dumps(pure_ai))
    prov_ai, warning_ai = summarize_visuals_provenance(tmp_path, VisualsChoice("ai", "ai"))
    assert prov_ai["used"] == "ai" and "degraded" not in prov_ai and warning_ai is None


# ---------------------------------------------------------------------------
# Gap 2: caption_style / brand_kit_id / character_id / library_media compose with Director
# ---------------------------------------------------------------------------


def test_gap2_caption_style_brand_kit_character_library_do_not_disable_director(tmp_path, monkeypatch):
    from video_studio import jobs
    from video_studio.pipeline import run_pipeline

    captured: dict = {}

    def fake_run_director(topic, job_dir, deps, settings, **kw):
        captured["topic"] = topic
        captured["deps"] = deps
        captured.update(kw)
        return {"width": 1080, "height": 1920, "duration_ms": 5000, "size_bytes": 100}

    import video_studio.director.runner as runner_mod

    monkeypatch.setattr(runner_mod, "run_director", fake_run_director)
    fake_director_deps = SimpleNamespace(voice=None)
    providers = Providers(
        script=SimpleNamespace(name="deterministic"),
        media=ProceduralMediaProvider(),
        tts=EspeakTTS(),
        director=fake_director_deps,
    )
    settings = Settings(_env_file=None, data_dir=tmp_path, pipeline="director", research="off")
    run_pipeline(
        "Why bridges sway",
        tmp_path / "job",
        providers,
        settings,
        captions=CaptionChoice(style="pop"),
        brand_kit_id="bk-1",
        character_id="ch-1",
        character_identity_hash="abc123",
        library_media={"scene_media_ids": ["m-1"]},
        tenant_id=uuid.uuid4(),
    )
    assert captured["deps"] is fake_director_deps
    assert captured["captions"] == CaptionChoice(style="pop")
    assert captured["brand_kit_id"] == "bk-1"
    assert captured["character_id"] == "ch-1"
    assert captured["character_identity_hash"] == "abc123"
    assert captured["library_media"] == {"scene_media_ids": ["m-1"]}

    # Also verify jobs.py source no longer nulls providers.director on these options.
    jobs_src = Path(jobs.__file__).read_text(encoding="utf-8")
    assert "replace(providers, director=None)" not in jobs_src


def test_gap2_director_build_timeline_composes_caption_style(tmp_path):
    from video_studio.director.context import Ctx

    job_dir = tmp_path / "job"
    (job_dir / "audio").mkdir(parents=True)
    (job_dir / "media").mkdir(parents=True)
    (job_dir / "audio" / "narration.wav").write_bytes(b"wav")
    img_path = job_dir / "media" / "s1.png"
    Image.new("RGB", (64, 64), (40, 80, 120)).save(img_path)

    script = DirectorScript(
        title="Test Bridge",
        lines=[
            Line(beat="b1", text="Why do bridges sway in the wind?"),
            Line(beat="b2", text="Cables carry the load safely."),
            Line(beat="b3", text="Flexibility keeps the bridge standing."),
        ],
    )
    style = StyleBible(look="clean", palette="blue", lighting="day", lens="35mm")
    shots = ShotList(
        style=style,
        shots=[
            Shot(id="s1", beat="b1", line=0, intent="wide bridge", source="stock_video", query="bridge"),
            Shot(id="s2", beat="b2", line=1, intent="bridge cables", source="stock_video", query="bridge cables"),
            Shot(id="s3", beat="b3", line=2, intent="sunset bridge", source="stock_video", query="sunset bridge"),
        ],
    )
    cand = Candidate(id="c1", source="pexels_video", kind="image", thumb="media/s1.png", path="media/s1.png")
    assets = AssetSet(
        choices=[
            ShotChoice(shot=s.id, attempts=1, candidate=cand, score=8.5, file="media/s1.png", sha256="a" * 64)
            for s in shots.shots
        ]
    )
    voice = Voice(
        voice="af_heart",
        speed=1.08,
        engine="espeak",
        wpm=155.0,
        loudness_lufs=-16.0,
        file="audio/narration.wav",
        sha256="b" * 64,
        lines=[
            VoiceLine(beat="b1", file="audio/line_00.wav", start_ms=0, duration_ms=2500, words=7),
            VoiceLine(beat="b2", file="audio/line_01.wav", start_ms=2600, duration_ms=2400, words=5),
            VoiceLine(beat="b3", file="audio/line_02.wav", start_ms=5100, duration_ms=2400, words=5),
        ],
    )
    timing = Timing(
        method="estimate",
        shots=[
            TimedShot(shot="s1", start_ms=0, duration_ms=2600),
            TimedShot(shot="s2", start_ms=2600, duration_ms=2500),
            TimedShot(shot="s3", start_ms=5100, duration_ms=3300),
        ],
        captions=[CaptionCue(text="Why do bridges sway?", start_ms=0, duration_ms=2500)],
        duration_ms=8400,
    )
    angle = AnglePlan(
        angle=Angle(
            angle="engineering",
            hooks=[
                Hook(text="Why do bridges sway?", on_screen="Built to move", device="question"),
                Hook(text="Bridges bend 27 feet.", on_screen="27 feet", device="fact"),
                Hook(text="Rigid bridges break.", on_screen="Flex vs snap", device="contrast"),
            ],
        )
    )
    ctx = Ctx(
        topic="Why bridges sway",
        job_dir=job_dir,
        settings=Settings(_env_file=None, data_dir=tmp_path, effects_dir=None),
        template=get_template("cinematic"),
        director=SimpleNamespace(degraded=False),  # type: ignore[arg-type]
        deps=SimpleNamespace(voice=None),  # type: ignore[arg-type]
        seed="seed-1",
        captions=CaptionChoice(style="pop"),
    )
    ctx.artifacts = {
        "verify": Verification(method="factcheck", script=script),
        "shots": shots,
        "vision": assets,
        "voice": voice,
        "timing": timing,
        "angle": angle,
    }
    tl = build_timeline(ctx, gain_db=0.0, caption_box=False)
    assert tl.caption_preset is not None and tl.caption_preset.style == "pop"
    # Bundled CC0 music + SFX also applied because cinematic has music/SFX and effects_dir is None.
    assert tl.effects is not None and tl.effects.music is not None and tl.effects.music.duck is True


# ---------------------------------------------------------------------------
# Gap 3: Vision QA for stock footage
# ---------------------------------------------------------------------------


def test_gap3_extract_stock_query_strips_prompt_boilerplate():
    prompt = (
        "Extreme close-up of taut steel main cables under tension, sunlight glinting off the wire strands, "
        "no text in image"
    )
    short = extract_stock_query(prompt)
    assert len(short.split()) <= 5
    assert "no text" not in short.lower()
    assert "cables" in short.lower() or "steel" in short.lower()
    # Short queries stay verbatim.
    assert extract_stock_query("ocean waves") == "ocean waves"


def test_gap3_pexels_rejects_ev_charger_and_picks_bridge_cables(tmp_path):
    ev_video = {
        "id": 9790183,
        "url": "https://www.pexels.com/video/an-electric-car-charging-9790183/",
        "user": {"name": "Kindel Media"},
        "video_files": [
            {"id": 1, "file_type": "video/mp4", "width": 1080, "height": 1920, "link": "https://cdn.test/ev.mp4"}
        ],
    }
    bridge_video = {
        "id": 9999999,
        "url": "https://www.pexels.com/video/steel-suspension-bridge-cables-close-up-9999999/",
        "user": {"name": "Bridge Studio"},
        "video_files": [
            {"id": 2, "file_type": "video/mp4", "width": 1080, "height": 1920, "link": "https://cdn.test/bridge.mp4"}
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.pexels.com":
            return httpx.Response(200, json={"videos": [ev_video, bridge_video]})
        return httpx.Response(200, content=b"valid-bridge-mp4")

    desc = "Extreme close-up of taut steel main cables under tension on a suspension bridge, no text in image"
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = PexelsMediaProvider("k", client=client)
        result = provider.fetch("steel suspension bridge cables", 0, tmp_path, 1080, 1920, description=desc)

    assert result.path.name == "pexels_9999999.mp4"
    assert result.provenance.qa_score is not None and result.provenance.qa_score > 0.2
    assert result.provenance.qa_method == "semantic_metadata"
    assert len(provider.last_qa_rejected) == 1
    assert provider.last_qa_rejected[0]["id"] == 9790183


def test_gap3_vision_scorer_rejects_mismatch_and_blank_frame(tmp_path):
    dark_buf = io.BytesIO()
    Image.new("RGB", (64, 64), (0, 0, 0)).save(dark_buf, format="JPEG")
    dark_score = score_stock_candidate("suspension bridge cables", "bridge cables", image_bytes=dark_buf.getvalue())
    assert dark_score.passed is False and "black" in dark_score.reason.lower()

    bright_buf = io.BytesIO()
    Image.new("RGB", (64, 64), (120, 140, 160)).save(bright_buf, format="JPEG")

    bad_video = {
        "id": 100,
        "url": "https://www.pexels.com/video/100/",
        "image": "https://cdn.test/thumb_bad.jpg",
        "user": {"name": "A"},
        "video_files": [
            {"id": 1, "file_type": "video/mp4", "width": 1080, "height": 1920, "link": "https://cdn.test/100.mp4"}
        ],
    }
    good_video = {
        "id": 200,
        "url": "https://www.pexels.com/video/200/",
        "image": "https://cdn.test/thumb_good.jpg",
        "user": {"name": "B"},
        "video_files": [
            {"id": 2, "file_type": "video/mp4", "width": 1080, "height": 1920, "link": "https://cdn.test/200.mp4"}
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.pexels.com":
            return httpx.Response(200, json={"videos": [bad_video, good_video]})
        if "thumb_bad" in str(request.url):
            return httpx.Response(200, content=bright_buf.getvalue() + b"BAD")
        if "thumb_good" in str(request.url):
            return httpx.Response(200, content=bright_buf.getvalue() + b"GOOD")
        return httpx.Response(200, content=b"mp4-bytes")

    def fake_clip_scorer(img_bytes: bytes, description: str) -> float:
        return 0.12 if img_bytes.endswith(b"BAD") else 0.88

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = PexelsMediaProvider("k", client=client, vision_scorer=fake_clip_scorer, strict_qa=True)
        res = provider.fetch("wind tunnel engineers", 0, tmp_path, 1080, 1920)
    assert res.path.name == "pexels_200.mp4"
    assert res.provenance.qa_score == pytest.approx(0.88)
    assert res.provenance.qa_method == "vision_model"
    assert len(provider.last_qa_rejected) == 1


def test_gap3_scene_media_query_passes_description_to_stock_provider(tmp_path):
    seen: list[tuple[str, str | None]] = []

    class RecordingPexels(PexelsMediaProvider):
        def fetch(self, query, index, out_dir, width, height, *, description=None):
            seen.append((query, description))
            p = out_dir / "ok.mp4"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"mp4")
            return MediaResult(path=p, kind="video", provenance=Provenance(source="pexels", license="Pexels License"))

    q = SceneMediaQuery(
        direction="Extreme close-up of taut steel bridge cables under tension",
        search="steel bridge cables",
    )
    q.fetch(RecordingPexels("k"), 0, tmp_path, 1080, 1920)
    assert seen == [("steel bridge cables", "Extreme close-up of taut steel bridge cables under tension")]


# ---------------------------------------------------------------------------
# Gap 4: Shorts pacing & remove dip-to-black flashes
# ---------------------------------------------------------------------------


def test_gap4_cinematic_default_transition_is_not_fadeblack():
    cin = get_template("cinematic")
    assert cin.transition != "fadeblack"
    assert cin.transition == "dissolve"


def test_gap4_plan_timeline_splits_long_shorts_scenes_to_2_to_3_5s_median():
    sentences = [f"Sentence number {i} about suspension bridge aerodynamics." for i in range(8)]
    script = Script(title="Bridges", sentences=sentences, search_terms=["bridge"], scenes=[0, 1, 2, 3, 4, 4, 5, 6])
    # Exact VS-13-006 style long spans (scene 4 runs 11.5s)
    spans = [
        (0, 3300),
        (3400, 5800),
        (9300, 5400),
        (14800, 4800),
        (19700, 6200),
        (26000, 5200),
        (31300, 6500),
        (37900, 3500),
    ]
    media = [
        {
            "path": f"media/v{i}.mp4",
            "kind": "video",
            "sha256": f"{i:064x}",
            "provenance": {"source": "pexels", "license": "Pexels"},
        }
        for i in range(7)
    ]
    tl_short = plan_timeline(script, media, "audio/n.wav", "0" * 64, spans, template=get_template("cinematic"))
    visuals = tl_short.visuals()
    shot_s = [v.duration_ms / 1000.0 for v in visuals]
    assert len(visuals) >= 14
    assert 2.0 <= statistics.median(shot_s) <= 3.5
    assert max(shot_s) <= 3.51
    # Verify contiguous coverage with zero gaps/overlaps
    cursor = 0
    for v in visuals:
        assert v.start_ms == cursor
        cursor += v.duration_ms
    assert cursor == tl_short.duration_ms

    # Landscape 16:9 keeps scenes unsplit
    long_tpl = Template(**{**get_template("cinematic").model_dump(), "canvas": (1920, 1080)})
    tl_long = plan_timeline(script, media, "audio/n.wav", "0" * 64, spans, template=long_tpl)
    assert len(tl_long.visuals()) == 7


def test_gap4_director_split_long_uses_short_split_threshold():
    timed = [TimedShot(shot="s1", start_ms=0, duration_ms=9000)]
    split = split_long(timed, ["s1", "s2"], [3000, 6000], {"s1": "c1", "s2": "c2"}, max_hold_ms=SHORT_SPLIT_MS)
    assert len(split) == 3
    assert all(s.duration_ms <= SHORT_SPLIT_MS for s in split)


# ---------------------------------------------------------------------------
# Gap 5: Bundled CC0 music bed + transition SFX with ducking
# ---------------------------------------------------------------------------


def test_gap5_bundled_audio_library_and_fallback_ducking():
    lib = load_bundled_audio_library()
    assert lib is not None
    assert "CC0" in lib.manifest.license
    for asset in lib.manifest.assets:
        assert lib.usable(asset.id, asset.kind) is not None

    cin = get_template("cinematic")
    fx = plan_job_effects(cin, Settings(_env_file=None, effects_dir=None), "seed-1", [(0, 3000), (3100, 3000)])
    assert fx is not None
    assert fx.music is not None and fx.music.duck is True
    assert fx.sfx and len(fx.sfx) >= 2
    assert all(a.provenance.source == BUNDLED_AUDIO_SOURCE and "CC0" in a.provenance.license for a in fx.assets)

    # Negative: Look(effects=False) or Look(music="none") disables bundled music.
    assert (
        plan_job_effects(cin, Settings(_env_file=None, effects_dir=None), "s", [(0, 3000)], look=Look(effects=False))
        is None
    )
    no_music = plan_job_effects(
        cin, Settings(_env_file=None, effects_dir=None), "s", [(0, 3000), (3100, 3000)], look=Look(music="none")
    )
    assert no_music is not None and no_music.music is None

    # audio_graph builds sidechaincompress ducking and loops if video > 60s
    long_fx = plan_bundled_audio_effects(cin.effects, "seed-1", [3000], 90_000)
    assert long_fx is not None
    tl = Timeline(
        duration_ms=90_000,
        assets=[
            Asset(id="v0", kind="image", path="v0.png", sha256="0", provenance=Provenance(source="t", license="t"))
        ],
        items=[VisualClip(asset_id="v0", start_ms=0, duration_ms=90_000)],
        effects=long_fx,
    )
    g = Graph()
    audio_graph(tl, long_fx, None, "speech", 1, g)
    assert "sidechaincompress" in ";".join(g.filters)
    assert "-stream_loop" in g.inputs


# ---------------------------------------------------------------------------
# Gap 6: Forced-align ASR captions & script-based chapters
# ---------------------------------------------------------------------------


def test_gap6_forced_align_fixes_vs13006_asr_typos_and_dropped_words():
    sentences = [
        "Its open truss deck lets wind slip through instead of pushing against it.",
        "In 1940, the Tacoma Narrows Bridge twisted itself apart in a 42 mph wind.",
    ]
    spans = [(18342, 23726), (23976, 32843)]
    asr_words = [
        Word("Its", 18342, 18600),
        Word("open", 18600, 19000),
        Word("-trust", 19000, 19450),
        Word("deck", 19450, 19840),
        Word("lets", 19840, 20200),
        Word("winds", 20200, 20600),
        Word("slip", 20600, 21000),
        Word("through", 21000, 21520),
        Word("instead", 21520, 22000),
        Word("of", 22000, 22300),
        Word("pushing", 22300, 22700),
        Word("against", 22700, 23040),
        Word("it.", 23040, 23320),
        # Note: "In" dropped, "mph" expanded to "miles per hour"
        Word("1940,", 23976, 25000),
        Word("the", 25000, 25400),
        Word("Tacoma", 25400, 26300),
        Word("Narrows", 26300, 27120),
        Word("Bridge", 27120, 27800),
        Word("twisted", 27800, 28400),
        Word("itself", 28400, 28800),
        Word("apart", 28800, 29240),
        Word("in", 29240, 29600),
        Word("a", 29600, 29900),
        Word("42", 29900, 30400),
        Word("miles", 30400, 30900),
        Word("per", 30900, 31160),
        Word("hour", 31160, 31700),
        Word("wind.", 31700, 32260),
    ]
    cues = forced_align_cues(sentences, spans, asr_words, max_words=4)
    full_text = " ".join(c.text for c in cues)
    assert wer(" ".join(sentences), full_text) == 0.0
    assert "open truss deck" in full_text
    assert "-trust" not in full_text
    assert "In 1940," in full_text
    assert "42 mph wind." in full_text
    # Every cue has strictly monotonic non-overlapping timestamps and word timings.
    assert all(c.words and len(c.words) == len(c.text.split()) for c in cues)
    assert all(b.start_ms >= a.start_ms + a.duration_ms for a, b in zip(cues, cues[1:], strict=False))


def test_gap6_chapters_use_script_spelling_not_asr_typos(tmp_path):
    sentences = [
        "Why would anyone build a bridge that's meant to move?",
        "The Golden Gate Bridge can sway up to 27 feet at its center in strong winds.",
        "Its open truss deck lets wind slip through instead of pushing against it.",
        "In 1940, the Tacoma Narrows Bridge twisted itself apart in a 42 mph wind.",
        "Today, engineers test scale models in wind tunnels to keep motion from building.",
        "A bridge that bends with the wind is built to survive it.",
    ]
    spans = [[0, 6000], [6200, 8000], [14400, 8000], [22600, 8000], [30800, 8000], [39000, 6000]]
    (tmp_path / "script.json").write_text(
        json.dumps({"title": "Suspension bridges", "sentences": sentences, "search_terms": ["bridge"]})
    )
    (tmp_path / "narration.json").write_text(json.dumps({"engine": "fish_audio", "spans": spans}))
    # Simulate a legacy timeline whose captions had the ASR typo "-trust".
    tl = Timeline(
        duration_ms=46000,
        assets=[
            Asset(id="v0", kind="image", path="v0.png", sha256="0", provenance=Provenance(source="t", license="t"))
        ],
        items=[
            VisualClip(asset_id="v0", start_ms=0, duration_ms=46000),
            Caption(text="Its open -trust deck", start_ms=14400, duration_ms=4000),
        ],
    )
    src = source_for(tmp_path, tl)
    chapters = chapters_from(src.segments, src.duration_ms)
    assert len(chapters) >= 3
    joined = " ".join(c["title"] for c in chapters).lower()
    assert "trust" not in joined
    meta = build_metadata(src, Settings(_env_file=None, metadata_llm="off"))
    assert all("trust" not in c["title"].lower() for c in meta["chapters"])


# ---------------------------------------------------------------------------
# Gap 7: Director medical classifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "topic",
    [
        "Why octopuses have three hearts, blue copper blood, and two-thirds of their neurons in their arms",
        "Why horseshoe crabs have blue blood",
        "How whales slow their heart rate during deep dives",
        "How giraffes pump blood up their long necks",
    ],
)
def test_gap7_animal_biology_is_not_classified_as_medical(topic):
    # Even if a cheap LLM hallucinates is_medical=True with generic "other" subjects, classifier rejects it.
    hallucinated = EntityResult(
        is_medical=True,
        subjects=[Subject(name="copper blood", kind="other"), Subject(name="three hearts", kind="other")],
        focus_terms=["hearts", "blood"],
    )
    assert classify_medical_intent(topic, hallucinated) is False

    # End-to-end through identify() with mocked LLM response.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": hallucinated.model_dump_json()}}], "usage": {"cost": 0.001}},
        )

    chat = OpenRouterChat("k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    res = identify(topic, chat, "m", Budget(1.0, 30.0))
    assert res.is_medical is False


@pytest.mark.parametrize(
    ("topic", "llm_result"),
    [
        (
            "BPC-157 for tendon healing",
            EntityResult(is_medical=False, subjects=[Subject(name="BPC-157", kind="other")]),
        ),
        (
            "Semaglutide side effects and weight loss",
            EntityResult(is_medical=True, subjects=[Subject(name="semaglutide", kind="drug")]),
        ),
        (
            "How to lower your blood pressure naturally",
            EntityResult(is_medical=True, subjects=[Subject(name="hypertension", kind="condition")]),
        ),
        (
            "Early symptoms of heart disease",
            EntityResult(is_medical=True, subjects=[Subject(name="heart disease", kind="condition")]),
        ),
        (
            "Should I take magnesium supplements for sleep?",
            EntityResult(is_medical=True, subjects=[Subject(name="magnesium", kind="supplement")]),
        ),
    ],
)
def test_gap7_real_medical_prompts_stay_classified_as_medical(topic, llm_result):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": llm_result.model_dump_json()}}], "usage": {"cost": 0.001}},
        )

    chat = OpenRouterChat("k", client=httpx.Client(transport=httpx.MockTransport(handler)))
    res = identify(topic, chat, "m", Budget(1.0, 30.0))
    assert res.is_medical is True


# ---------------------------------------------------------------------------
# Gap 8: Narration tempo for shorts vs long-form
# ---------------------------------------------------------------------------


def test_gap8_cinematic_short_speed_and_gaps_vs_longform(tmp_path):
    cin_short = get_template("cinematic")
    cin_long_landscape = Template(**{**cin_short.model_dump(), "canvas": (1920, 1080)})
    cin_long_extended = Template(**{**cin_short.model_dump(), "director_max_narration_s": 180})

    # 9:16 Shorts cinematic speed is brisk (~1.08), long-form stays slower (~0.97).
    assert 1.06 <= narration_speed(cin_short) <= 1.10
    assert narration_speed(cin_short) == CINEMATIC_SHORT_SPEED
    assert narration_speed(cin_long_landscape) < 1.0
    assert narration_speed(cin_long_extended) < 1.0

    # Gaps: 80-120 ms for Shorts, 250 ms for long-form.
    assert 80 <= narration_gap_ms(cin_short) <= 120
    assert narration_gap_ms(cin_short) == SHORT_GAP_MS
    assert narration_gap_ms(cin_long_landscape) == LONG_FORM_GAP_MS
    assert narration_gap_ms(cin_long_extended) == LONG_FORM_GAP_MS

    # Wired into Fish Audio TTS provider speed cleanly.
    s = Settings(_env_file=None, data_dir=tmp_path, tts_provider="fish_audio", fish_api_key="f-test")
    assert build_providers(s, cin_short).tts.speed == CINEMATIC_SHORT_SPEED
    assert build_providers(s, cin_long_landscape).tts.speed == pytest.approx(
        round(cin_long_landscape.tts_words_per_minute / 165, 3)
    )


def test_gap8_measured_short_narration_wpm_in_150_to_165_range(tmp_path):
    if EspeakTTS().binary is None:
        pytest.skip("espeak-ng not installed")
    from video_studio.audio import concat_wavs

    sentences = [
        "Why would anyone build a bridge that's meant to move?",
        "The Golden Gate Bridge can sway up to 27 feet at its center in strong winds.",
        "Its steel cables are under enormous tension, so the deck can flex without breaking.",
        "Its open truss deck lets wind slip through instead of pushing against it.",
        "In 1940, the Tacoma Narrows Bridge twisted itself apart in a 42 mph wind.",
        "Its solid, flat deck caught the wind and kept the motion going.",
        "Today, engineers test scale models in wind tunnels to shape decks that keep motion from building.",
        "A bridge that bends with the wind is built to survive it.",
    ]
    cin = get_template("cinematic")
    tts = EspeakTTS(words_per_minute=cin.tts_words_per_minute)
    parts = [tts.synthesize(line, tmp_path / f"l_{i}.wav") for i, line in enumerate(sentences)]
    spans = concat_wavs(parts, tmp_path / "narration.wav", gap_ms=narration_gap_ms(cin))
    total_ms = spans[-1][0] + spans[-1][1]
    words = sum(len(s.split()) for s in sentences)
    measured_wpm = words / (total_ms / 60_000.0)
    assert 150.0 <= measured_wpm <= 165.0, f"measured_wpm={measured_wpm:.1f} outside 150-165"


def test_user_authored_structure_is_preserved_over_sota_pacing_and_script_override(tmp_path):
    """Owner rule: marked scripts, uploaded voiceovers, and edited captions are never re-split or overwritten."""
    from video_studio.script_text import CustomScriptProvider
    from video_studio.voiceover import script_from_words

    # 1. Marked custom script with long scenes keeps exact 1-visual-per-scene boundaries.
    marked = CustomScriptProvider("[ocean] Line one.\n\n[beach] Line two. <break 1s> Line three.").generate("Tides")
    marked_media = [
        {"path": f"media/{i}.png", "kind": "image", "sha256": "0" * 64, "provenance": {"source": "t", "license": "t"}}
        for i in range(2)
    ]
    tl_marked = plan_timeline(marked, marked_media, "audio/n.wav", "0" * 64, [(0, 4200), (4450, 2000), (7700, 2000)])
    assert [(v.start_ms, v.start_ms + v.duration_ms) for v in tl_marked.visuals()] == [(0, 4450), (4450, 10200)]

    # 2. Uploaded voiceover keeps exact voiceover sentence scene boundaries even when a scene runs > 3.5 s.
    vo_words = [
        Word("First", 0, 1500),
        Word("scene.", 1500, 3000),
        Word("Second", 3100, 4500),
        Word("scene.", 4500, 5400),
    ]
    vo_script, vo_spans = script_from_words("Tides", vo_words, 7000)
    tl_vo = plan_timeline(
        vo_script,
        marked_media,
        "audio/n.wav",
        "0" * 64,
        vo_spans,
        narrator={"engine": "voiceover"},
    )
    assert [v.start_ms for v in tl_vo.visuals()] == [0, 3100]

    # 3. Edited child job with reused script.json + narration.json + metadata.json keeps edited captions for tags.
    (tmp_path / "script.json").write_text(
        json.dumps({"title": "Why cats purr", "sentences": ["Cats purr softly."], "search_terms": ["cats"]})
    )
    (tmp_path / "narration.json").write_text(json.dumps({"engine": "espeak", "spans": [[0, 2000]]}))
    (tmp_path / "metadata.json").write_text(json.dumps({"title": "Why cats purr", "tags": ["cats", "purr"]}))
    edited_tl = Timeline(
        duration_ms=2500,
        assets=[
            Asset(id="v0", kind="image", path="v0.png", sha256="0", provenance=Provenance(source="t", license="t"))
        ],
        items=[
            VisualClip(asset_id="v0", start_ms=0, duration_ms=2500),
            Caption(text="Kittens vibrate", start_ms=0, duration_ms=2000),
        ],
    )
    edited_src = source_for(tmp_path, edited_tl)
    assert [t for _, _, t in edited_src.segments] == ["Kittens vibrate"]
    # Also preserved via explicit preserve_captions=True even if metadata.json is absent.
    (tmp_path / "metadata.json").unlink()
    assert [t for _, _, t in source_for(tmp_path, edited_tl, preserve_captions=True).segments] == ["Kittens vibrate"]
