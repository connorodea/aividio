"""Tests for G87 (section templates), G88 (video templates & whole-video styles), and G89 (Coin Financials)."""

from __future__ import annotations

import pytest
from PIL import Image

from video_studio import caption_styles as cs
from video_studio import section_templates as st
from video_studio import video_style_presets as vsp
from video_studio import visual_styles as vs
from video_studio.channels import ChannelConfig
from video_studio.edit_ops import Word

# ── G87: Section templates ──────────────────────────────────────────────────


def test_seven_section_templates_exist_and_roundtrip():
    expected = {
        "listicle_dark",
        "educational_clean",
        "storytelling_cinematic",
        "shorts_viral",
        "meditation_calm",
        "finance_serious",
        "tech_modern",
    }
    assert set(st.SECTION_TEMPLATES) == expected
    summaries = st.list_section_templates()
    assert {s["name"] for s in summaries} == expected
    for name in expected:
        tmpl = st.get_section_template(name.replace("_", "-"))
        assert tmpl.name == name
        assert tmpl.total_min_duration_s <= tmpl.total_max_duration_s
        restored = st.SectionTemplate.from_dict(tmpl.to_dict())
        assert restored == tmpl


def test_allocate_section_durations_respects_bounds():
    tmpl = st.get_section_template("shorts_viral")
    with pytest.raises(ValueError, match="infeasible"):
        st.allocate_section_durations(tmpl, target_duration_s=1.0)
    with pytest.raises(ValueError, match="infeasible"):
        st.allocate_section_durations(tmpl, target_duration_s=0.0)
    alloc_mid = st.allocate_section_durations(tmpl, target_duration_s=45.0)
    assert sum(a.duration_s for a in alloc_mid) == pytest.approx(45.0, abs=0.05)
    for sec in alloc_mid:
        assert sec.min_duration_s <= sec.duration_s <= sec.max_duration_s

    # Every built-in template reaches its advertised min and max via repeated content sections.
    for name, built_in in st.SECTION_TEMPLATES.items():
        for target in (built_in.target_duration_min_s, built_in.target_duration_max_s):
            alloc = st.allocate_section_durations(built_in, target_duration_s=target)
            assert sum(a.duration_s for a in alloc) == pytest.approx(target, abs=0.1), name
            assert all(a.min_duration_s <= a.duration_s <= a.max_duration_s for a in alloc), name
            assert (
                st.validate_sections_against_template(
                    built_in,
                    [{"section_type": a.section_type, "duration_s": a.duration_s} for a in alloc],
                )
                == []
            ), name

    # A 480-second listicle allocates to 480s (not 330s) with hook first, repeated content, cta last.
    listicle_480 = st.allocate_section_durations("listicle_dark", target_duration_s=480.0)
    assert sum(a.duration_s for a in listicle_480) == pytest.approx(480.0, abs=0.1)
    assert listicle_480[0].section_type == "hook"
    assert listicle_480[-1].section_type == "cta"
    assert all(a.section_type == "content" for a in listicle_480[1:-1])
    assert len(listicle_480) > len(st.get_section_template("listicle_dark").sections)

    # Custom template with no repeatable content section raises ValueError when target exceeds single-pass max.
    non_repeatable = st.SectionTemplate(
        name="fixed_only",
        sections=(
            st.SectionSpec(section_type="hook", min_duration_s=5.0, max_duration_s=10.0),
            st.SectionSpec(section_type="cta", min_duration_s=5.0, max_duration_s=10.0),
        ),
        target_duration_min_s=10.0,
        target_duration_max_s=20.0,
    )
    with pytest.raises(ValueError, match="infeasible"):
        st.allocate_section_durations(non_repeatable, target_duration_s=35.0)


def test_validate_sections_against_template_catches_order_count_missing_type_and_bounds():
    tmpl = st.get_section_template("shorts_viral")
    valid_sections = [
        {"section_type": s.section_type, "duration_s": s.duration_s} for s in st.allocate_section_durations(tmpl)
    ]
    assert st.validate_sections_against_template(tmpl, valid_sections) == []

    # Missing section_type must be rejected.
    missing_type = [{"duration_s": s.duration_s} for s in st.allocate_section_durations(tmpl)]
    missing_violations = st.validate_sections_against_template(tmpl, missing_type)
    assert {v.code for v in missing_violations} == {"missing_section_type"}

    bad_sections = [
        {"section_type": "cta", "duration_s": 99.0},
        {"section_type": "content"},
    ]
    violations = st.validate_sections_against_template(tmpl, bad_sections)
    codes = {v.code for v in violations}
    assert {"section_count_mismatch", "section_type_mismatch", "duration_out_of_bounds", "missing_duration"} <= codes


def test_unknown_section_template_raises_value_error():
    with pytest.raises(ValueError, match="Unknown section template"):
        st.get_section_template("unknown_structure")


# ── G88: Whole-video style templates & look styles ──────────────────────────


def test_seven_video_style_templates_preserve_slugs_and_overrides():
    expected_slugs = {
        "dark-cinematic",
        "clean-educational",
        "tiktok-viral",
        "storytelling",
        "finance-business",
        "motivation",
        "podcast-style",
    }
    assert set(vsp.VIDEO_STYLE_TEMPLATES) == expected_slugs
    assert {row["slug"] for row in vsp.list_video_style_templates()} == expected_slugs

    orig = vsp.get_video_style_template("dark-cinematic")
    custom = vsp.get_video_style_template(
        "dark_cinematic",
        music_genre="ambient",
        caption_style={"font_size": 70},
    )
    assert custom.music_genre == "ambient"
    assert custom.caption_style["font_size"] == 70
    assert custom.caption_style["font_name"] == "Montserrat-ExtraBold"
    assert vsp.get_video_style_template("dark-cinematic") == orig


def test_apply_video_style_template_does_not_mutate_channel_config():
    cfg = ChannelConfig(niche="finance", audience="Retail investors")
    updated, treatment = vsp.apply_video_style_template(cfg, "finance-business", music_genre="ambient")
    assert cfg.template is None and cfg.caption_style is None
    assert updated.template == "minimal"
    assert updated.caption_style == "finance_serious"
    assert treatment["video_template_slug"] == "finance-business"
    assert treatment["music_genre"] == "ambient"
    assert treatment["color_accent"] == "#4ADE80"


def test_ten_whole_video_styles_prompts_grades_and_dedicated_resolver():
    expected_ids = {
        "oil_painting",
        "cinematic_realism",
        "anime_illustration",
        "watercolor",
        "dark_noir",
        "retro_vintage",
        "corporate_clean",
        "sci_fi_futuristic",
        "nature_documentary",
        "stock_footage",
    }
    assert set(vsp.WHOLE_VIDEO_STYLES) == expected_ids
    assert len(vsp.list_whole_video_styles()) == 10

    # Exact Studio visual_styles lookups must not rewrite custom slugs like dark-noir.
    assert vs.normalize_style_slug("dark-noir") == "dark-noir"
    with pytest.raises(vs.UnknownVisualStyleError):
        vs.resolve_visual_style(None, None, "dark-noir")

    # Dedicated resolver keeps dark_noir, retro_vintage, and cinematic_realism distinct,
    # and routes stock_footage to visuals="stock" without failing visual lookup.
    noir = vsp.resolve_video_style("dark_noir")
    retro = vsp.resolve_video_style("retro_vintage")
    realism = vsp.resolve_video_style("cinematic_realism")
    assert len({noir.visual_style_spec["id"], retro.visual_style_spec["id"], realism.visual_style_spec["id"]}) == 3
    assert len({noir.grade_filter, retro.grade_filter, realism.grade_filter}) == 3
    assert (
        len(
            {
                noir.visual_style_spec["prompt_suffix"],
                retro.visual_style_spec["prompt_suffix"],
                realism.visual_style_spec["prompt_suffix"],
            }
        )
        == 3
    )

    stock = vsp.resolve_video_style("stock_footage")
    assert stock.visuals == "stock"
    assert stock.visual_style_spec is None

    for sid in expected_ids:
        by_id = vsp.get_whole_video_style(sid)
        by_slug = vsp.get_whole_video_style(sid.replace("_", "-"))
        assert by_id == by_slug
        grade = vsp.get_style_ffmpeg_grade(by_id)
        assert grade.startswith("eq=contrast=") and "vignette=" in grade
        prompt = vsp.build_style_image_prompt("Federal Reserve", "Inside the central bank vault", by_id)
        resolved = vsp.resolve_video_style(sid)
        assert resolved.grade_filter == grade
        if sid == "stock_footage":
            assert prompt == ""
            assert resolved.visuals == "stock"
        else:
            assert "Federal Reserve" in prompt and "central bank vault" in prompt
            assert resolved.visual_style_spec is not None

    with pytest.raises(ValueError, match="Unknown style"):
        vsp.get_whole_video_style("not_a_style")


# ── G89: Coin Financials treatment ──────────────────────────────────────────


def test_coin_financials_preset_prompts_grade_captions_and_keywords():
    preset = vsp.CoinFinancialsPreset()
    assert preset.images_per_section == 8
    assert preset.ken_burns_scale == 1.05
    assert preset.clip_duration_s == 5.0
    assert preset.watermark_text is None  # no hardcoded branding unless caller sets project watermark

    prompt = preset.build_image_prompt("The Federal Reserve printed trillions", "Monetary policy")
    assert "oil painting" in prompt and "Monetary policy" in prompt and "16:9" in prompt
    assert "eq=contrast=1.06" in preset.ffmpeg_grade_filter()

    spec = preset.to_caption_style_spec()
    assert spec.accent_color == "#FFD700"
    assert spec.words_per_page == 3
    assert spec.keyword_highlight_mode == "priority_keyword"
    assert cs.get_style("coin_financials").id == "coin-financials"

    # "the bank works": "bank" is the chosen priority keyword and must stay gold at the same x-range
    # while word 0 ("the"), word 1 ("bank"), and word 2 ("works") are spoken.
    page = cs.Page((Word("the", 0, 300), Word("bank", 300, 600), Word("works", 600, 900)), 0, 1000)

    def _gold_x_bounds(t_ms: int) -> tuple[int, int]:
        frame = cs.draw_page(Image.new("RGBA", (1080, 1920), (0, 0, 0, 0)), page, spec, t_ms, 1080, 1920)
        xs = [
            x
            for y in range(frame.height)
            for x in range(frame.width)
            if (px := frame.getpixel((x, y)))[3] > 180 and px[0] > 220 and 180 < px[1] < 240 and px[2] < 60
        ]
        assert xs, f"expected gold keyword pixels at t={t_ms}"
        return min(xs), max(xs)

    b0 = _gold_x_bounds(100)
    b1 = _gold_x_bounds(450)
    b2 = _gold_x_bounds(800)
    assert b0 == b1 == b2


def test_coin_financials_keyword_selection():
    assert vsp.select_highlight_keyword_index(["how", "the", "bank", "works"]) == 2
    assert vsp.select_highlight_keyword_index(["over", "500", "years"]) == 1
    assert vsp.select_highlight_keyword_index(["just", "plain", "words"]) == 2
    assert vsp.select_highlight_keyword_index(["my", "custom", "term"], extra_keywords=["custom"]) == 1
    with pytest.raises(ValueError, match="empty"):
        vsp.select_highlight_keyword_index([])


def test_pipeline_section_template_video_style_and_coin_financials_end_to_end(tmp_path):
    """Findings 9, 10, 11: real pipeline wires section allocator, whole-video styles, and Coin Financials."""
    import json
    from pathlib import Path

    from video_studio.config import Settings
    from video_studio.pipeline import Providers, run_pipeline
    from video_studio.providers.offline import EspeakTTS, ProceduralMediaProvider
    from video_studio.render import probe
    from video_studio.script_text import CustomScriptProvider
    from video_studio.templates import get_template
    from video_studio.timeline import Timeline

    class RecordingMedia(ProceduralMediaProvider):
        def __init__(self) -> None:
            super().__init__()
            self.queries: list[str] = []

        def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int):
            self.queries.append(query)
            return super().fetch(query, index, out_dir, width, height)

    settings = Settings(data_dir=tmp_path / "data")
    fast_tpl = get_template("bold").model_copy(update={"canvas": (360, 640)})

    # 1. Finding 9: section_template wired into run_pipeline script planner
    sec_dir = tmp_path / "job_sections"
    sec_media = RecordingMedia()
    sec_providers = Providers(
        script=CustomScriptProvider("Compound interest grows fast."), media=sec_media, tts=EspeakTTS()
    )
    sec_summary = run_pipeline(
        "Compound interest secrets",
        sec_dir,
        sec_providers,
        settings,
        template=fast_tpl,
        section_template="shorts_viral",
        target_duration_s=45.0,
    )
    assert sec_summary["ok"] is True
    assert sec_summary["section_plan"]["template"] == "shorts_viral"
    assert sec_summary["section_plan"]["total_duration_s"] == pytest.approx(45.0, abs=0.1)
    planned_types = [s["section_type"] for s in sec_summary["section_plan"]["sections"]]
    assert planned_types == ["hook", "content", "content", "content", "cta"]
    script_data = json.loads((sec_dir / "script.json").read_text(encoding="utf-8"))
    assert len(script_data["section_plan"]["sections"]) == 5
    assert st.validate_sections_against_template("shorts_viral", script_data["section_plan"]["sections"]) == []

    # 2. Finding 10: whole-video style applies distinct prompt + FFmpeg color grade in rendered MP4
    noir_dir = tmp_path / "job_noir"
    noir_media = RecordingMedia()
    noir_providers = Providers(
        script=CustomScriptProvider("Shadows fill the street."), media=noir_media, tts=EspeakTTS()
    )
    noir_summary = run_pipeline(
        "Midnight mystery investigation",
        noir_dir,
        noir_providers,
        settings,
        template=fast_tpl,
        video_style="dark_noir",
    )
    assert noir_summary["ok"] is True
    assert noir_summary["video_style"]["id"] == "dark_noir"
    assert any("Film noir" in q for q in noir_media.queries)
    noir_tl = Timeline.model_validate_json((noir_dir / "timeline.json").read_text(encoding="utf-8"))
    assert noir_tl.grade_filter == vsp.get_whole_video_style("dark_noir").ffmpeg_grade_filter()
    assert float(probe(noir_dir / "output.mp4")["format"]["duration"]) > 0

    # 3. Finding 11: Coin Financials applies 8 images/section, Ken Burns movement, oil-painting prompts,
    #    grade filter, coin-financials captions, and NO default watermark.
    cf_dir = tmp_path / "job_coin"
    cf_media = RecordingMedia()
    cf_providers = Providers(
        script=CustomScriptProvider("The bank works quietly."),
        media=cf_media,
        tts=EspeakTTS(),
    )
    cf_summary = run_pipeline(
        "Central Banking",
        cf_dir,
        cf_providers,
        settings,
        template=fast_tpl,
        video_style="coin_financials",
    )
    assert cf_summary["ok"] is True
    assert cf_summary["video_style"]["id"] == "coin_financials"
    assert len(cf_media.queries) == 8
    assert all("oil painting" in q.lower() for q in cf_media.queries)
    cf_tl = Timeline.model_validate_json((cf_dir / "timeline.json").read_text(encoding="utf-8"))
    assert len(cf_tl.visuals()) == 8
    assert all(v.motion == "push_in" for v in cf_tl.visuals())
    assert cf_tl.grade_filter == vsp.CoinFinancialsPreset().ffmpeg_grade_filter()
    assert cf_tl.caption_preset is not None and cf_tl.caption_preset.style == "coin-financials"
    assert cf_tl.effects is None or not cf_tl.effects.overlays
    assert float(probe(cf_dir / "output.mp4")["format"]["duration"]) > 0


@pytest.mark.db
def test_http_jobs_wire_video_style_section_template_overrides_and_custom_slug(
    client, make_tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Findings 9 & 10 HTTP tests: custom dark-noir slug preserved; video_style/section_template + overrides."""
    import uuid

    queued: list[uuid.UUID] = []
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: queued.append(job_id))
    monkeypatch.setattr("video_studio.voices.check_choice", lambda settings, voice: None)

    _tid, headers = make_tenant("styles-and-sections")

    # 1. Tenant custom visual style named "dark-noir" is NOT hijacked by built-in cinematic.
    r_custom = client.post(
        "/v1/visual-styles",
        headers=headers,
        json={
            "name": "My Dark Noir",
            "slug": "dark-noir",
            "prompt_suffix": "custom ink noir charcoal wash",
        },
    )
    assert r_custom.status_code == 201, r_custom.text
    r_custom_job = client.post(
        "/v1/jobs",
        headers=headers,
        json={"topic": "Noir shadow tale", "visual_style": "dark-noir"},
    )
    assert r_custom_job.status_code == 202, r_custom_job.text
    assert r_custom_job.json()["options"]["visual_style"] == "dark-noir"

    # 2. Whole-video style applies prompt, grade, voice, music, thumbnail, caption_style; explicit overrides win.
    r_noir = client.post(
        "/v1/jobs",
        headers=headers,
        json={"topic": "Cold case files", "video_style": "dark_noir"},
    )
    assert r_noir.status_code == 202, r_noir.text
    noir_opts = r_noir.json()["options"]
    assert noir_opts["video_style"] == "dark_noir"
    assert noir_opts["voice"] == "bm_george"
    assert noir_opts["music"] == "dark-suspense"
    assert noir_opts["caption_style"] == "shadow-depth"
    assert "Film noir" in noir_opts["video_style_treatment"]["thumbnail_style"]
    assert (
        noir_opts["video_style_treatment"]["grade_filter"]
        == vsp.get_whole_video_style("dark_noir").ffmpeg_grade_filter()
    )

    r_override = client.post(
        "/v1/jobs",
        headers=headers,
        json={
            "topic": "Cold case override",
            "video_style": "dark_noir",
            "voice": "am_adam",
            "music": "ambient",
            "caption_style": "pop",
            "transition": "none",
        },
    )
    assert r_override.status_code == 202, r_override.text
    ov_opts = r_override.json()["options"]
    assert ov_opts["voice"] == "am_adam"
    assert ov_opts["music"] == "ambient"
    assert ov_opts["caption_style"] == "pop"
    assert ov_opts["transition"] == "none"

    # 3. stock_footage routes to visuals="stock" cleanly.
    r_stock = client.post(
        "/v1/jobs",
        headers=headers,
        json={"topic": "Real stock clips", "video_style": "stock_footage"},
    )
    assert r_stock.status_code == 202, r_stock.text
    assert r_stock.json()["options"]["visuals"] == "stock"

    # 4. VideoStyleTemplate ("dark-cinematic") applies its template, transition, music, caption_style, thumbnail_style.
    r_tmpl = client.post(
        "/v1/jobs",
        headers=headers,
        json={"topic": "Cinematic night city", "video_style": "dark-cinematic"},
    )
    assert r_tmpl.status_code == 202, r_tmpl.text
    tmpl_body = r_tmpl.json()
    assert tmpl_body["template"] == "cinematic"
    assert tmpl_body["options"]["transition"] == "fadeblack"
    assert tmpl_body["options"]["music"] == "cinematic"
    assert "film noir" in tmpl_body["options"]["video_style_treatment"]["thumbnail_style"].lower()

    # 5. section_template validates infeasible target_duration_s at admission (422) and accepts feasible targets (202).
    r_bad_sec = client.post(
        "/v1/jobs",
        headers=headers,
        json={"topic": "Too short", "section_template": "shorts_viral", "target_duration_s": 5.0},
    )
    assert r_bad_sec.status_code == 422

    r_good_sec = client.post(
        "/v1/jobs",
        headers=headers,
        json={"topic": "Listicle 8 min", "section_template": "listicle_dark", "target_duration_s": 480.0},
    )
    assert r_good_sec.status_code == 202, r_good_sec.text
    assert r_good_sec.json()["options"]["section_template"] == "listicle_dark"
    assert r_good_sec.json()["options"]["target_duration_s"] == 480.0
