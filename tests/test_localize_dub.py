"""Tests for VideoLingo-integrated localization, subtitle quality, CJK/RTL rendering, and dubbing."""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
import wave
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont
from pydantic import ValidationError

from video_studio import align, caption_pipeline, caption_styles, render
from video_studio.captions import Cue, export_subtitles, parse_srt, parse_vtt, to_ass, to_srt, to_vtt
from video_studio.config import get_settings
from video_studio.dubbing import (
    ConsentAttestation,
    DubOptions,
    DubSegment,
    probe_media,
    run_dub_pipeline,
    wav_duration_ms,
)
from video_studio.edit_ops import Word as EditWord
from video_studio.localize_api import DubCreate
from video_studio.providers.offline import EspeakTTS
from video_studio.providers.openrouter_script import OpenRouterScriptProvider
from video_studio.subtitle_quality import (
    NetflixLimits,
    mechanical_split,
    optimize_subtitles,
    segment_sentences,
    split_long_sentence,
    validate_subtitles,
)
from video_studio.text_shaping import (
    DEFAULT_FONT_PATH,
    find_cjk_font_path,
    is_rtl_text,
    reshape_arabic,
    select_font_path,
    shape_text,
    tokenize_caption_words,
    visual_order_rtl,
)
from video_studio.timeline import CaptionStyle
from video_studio.translate import (
    CAPTION_LANGUAGES,
    GlossaryTerm,
    delete_glossary_term,
    list_languages,
    load_glossary,
    save_glossary,
    translate_lines,
    translate_localized,
    upsert_glossary_terms,
)

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


def _stub_provider(*replies: str | int):
    """Stubbed OpenRouterScriptProvider using httpx.MockTransport; returns (provider, sent_requests)."""
    sent: list[dict] = []
    queue = list(replies)

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        item = queue.pop(0)
        if isinstance(item, int):
            return httpx.Response(item)
        return httpx.Response(200, json={"choices": [{"message": {"content": item}}]})

    provider = OpenRouterScriptProvider(
        "test-key",
        "anthropic/claude-haiku-5.5",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return provider, sent


# ---------- 1. Subtitle quality: segmentation, meaning-split, Netflix validator, SRT/VTT/ASS ----------


def test_sentence_segmentation_and_word_alignment():
    text = "Dr. Smith arrived at 2.5 p.m. He explained how tides work! Really?"
    sents = segment_sentences(text, language="en", use_spacy=False)
    assert len(sents) == 3
    assert sents[0].startswith("Dr. Smith")
    assert "tides work!" in sents[1]

    words = [
        align.Word("Hello", 0, 300),
        align.Word("world.", 300, 700),
        align.Word("Next", 1800, 2100),
        align.Word("line.", 2100, 2500),
    ]
    cues = align.align_sentences(words, language="en", use_spacy=False)
    assert len(cues) == 2
    assert cues[0].text == "Hello world." and cues[0].start_ms == 0
    assert cues[1].text == "Next line." and cues[1].start_ms == 1800


def test_llm_meaning_split_and_mechanical_fallback():
    long_line = (
        "Ocean tides rise and fall twice every day because the moon pulls on Earth's water across the entire globe."
    )
    stub_reply = json.dumps(
        {
            "analysis": "Split before subordinate conjunction 'because'.",
            "split1": (
                "Ocean tides rise and fall twice every day [br] "
                "because the moon pulls on Earth's water across the entire globe."
            ),
            "split2": (
                "Ocean tides rise and fall [br] "
                "twice every day because the moon pulls on Earth's water across the entire globe."
            ),
            "choice": "1",
        }
    )
    provider, seen = _stub_provider(stub_reply)
    parts = split_long_sentence(long_line, max_chars=60, language="en", chat_json=provider.chat_json)
    assert len(parts) == 2
    assert parts[0].endswith("day")
    assert parts[1].startswith("because")
    assert seen[0]["model"] == "anthropic/claude-haiku-5.5"

    # Fallback when no LLM provider is given
    mech = mechanical_split(long_line, 2, language="en")
    assert len(mech) == 2
    assert " ".join(mech) == long_line


def test_netflix_validator_catches_all_rule_violations():
    cues = [
        # 0: line > 42 chars + high CPS
        Cue("This single subtitle line is far longer than forty-two characters total", 0, 1000),
        # 1: > 2 lines
        Cue("Line one\nLine two\nLine three", 1200, 2500),
        # 2: duration < 833 ms
        Cue("Too fast.", 4000, 400),
        # 3: duration > 7000 ms
        Cue("This stays on screen way too long.", 5000, 8500),
        # 4: orphan short word on line 2 + overlaps cue 3 (ends at 13500)
        Cue("We walked down the quiet road\nto", 13000, 2000),
    ]
    report = validate_subtitles(cues, language="en")
    codes = {v.code for v in report.violations}
    assert not report.ok
    assert "LINE_TOO_LONG" in codes
    assert "READING_SPEED_EXCEEDED" in codes
    assert "MAX_LINES_EXCEEDED" in codes
    assert "MIN_DURATION_VIOLATION" in codes
    assert "MAX_DURATION_VIOLATION" in codes
    assert "ORPHAN_WORD" in codes
    assert "OVERLAPPING_CUES" in codes
    assert report.stats["max_line_chars"] > 42


def test_netflix_validator_clean_cues_and_cjk_limits():
    good_en = [
        Cue("Ocean tides rise and fall\ntwice every single day.", 0, 3000),
        Cue("The moon pulls the water.", 3200, 2500),
    ]
    report = validate_subtitles(good_en, language="en")
    assert report.ok and report.error_count == 0

    # CJK limit defaults to 16 chars/line and 12 CPS
    long_ja = [Cue("これは十六文字を大きく超えるとても長い日本語の字幕テキストです", 0, 2000)]
    ja_report = validate_subtitles(long_ja, language="ja")
    assert not ja_report.ok
    assert ja_report.limits["max_chars_per_line"] == 16
    assert any(v.code == "LINE_TOO_LONG" for v in ja_report.violations)


def test_optimize_subtitles_reflows_and_fixes_overlaps():
    messy = [
        Cue(
            "When the moon orbits Earth it creates a gravitational pull "
            "that lifts the ocean surface into rhythmic daily tides.",
            0,
            6000,
        ),
        Cue("That is why beaches change.", 5500, 2500),  # overlaps previous by 500 ms
    ]
    optimized, report = optimize_subtitles(messy, language="en", limits=NetflixLimits.for_language("en"))
    assert len(optimized) >= 3
    for a, b in zip(optimized, optimized[1:], strict=False):
        assert a.start_ms + a.duration_ms <= b.start_ms
    assert all(len(line) <= 42 for c in optimized for line in c.text.splitlines())
    assert not any(v.code in {"LINE_TOO_LONG", "OVERLAPPING_CUES", "MAX_LINES_EXCEEDED"} for v in report.violations)


def test_srt_vtt_ass_export_and_roundtrip():
    cues = [
        Cue("Hello world", 500, 1800),
        Cue("Line one\nLine two", 2500, 2000),
    ]
    srt = to_srt(cues)
    vtt = to_vtt(cues)
    ass = to_ass(cues, language="ja", title="Demo", width=1080, height=1920)
    assert "00:00:00,500 --> 00:00:02,300" in srt
    assert vtt.startswith("WEBVTT")
    assert "[Script Info]" in ass and "[V4+ Styles]" in ass and "Noto Sans CJK SC" in ass
    assert r"Dialogue: 0,0:00:02.50,0:00:04.50,Default,,0,0,0,,Line one\NLine two" in ass
    assert export_subtitles(cues, "ass", language="ar").count("VL Noto Sans Arabic") >= 1

    parsed_srt = parse_srt(srt)
    parsed_vtt = parse_vtt(vtt)
    assert [(c.text, c.start_ms, c.duration_ms) for c in parsed_srt] == [
        (c.text, c.start_ms, c.duration_ms) for c in cues
    ]
    assert [(c.text, c.start_ms, c.duration_ms) for c in parsed_vtt] == [
        (c.text, c.start_ms, c.duration_ms) for c in cues
    ]


# ---------- 2. Translation quality: summary, tenant/channel glossary, two-pass, length-fit ----------


def test_glossary_tenant_and_channel_isolation(tmp_path: Path):
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    chan_a = uuid.uuid4()

    save_glossary(tmp_path, tenant_a, [GlossaryTerm("CUDA", "CUDA", "GPU platform"), GlossaryTerm("LLM", "大语言模型")])
    upsert_glossary_terms(tmp_path, tenant_a, [GlossaryTerm("LLM", "LLM", "Keep English")], channel_id=chan_a)

    # Channel merges tenant default + channel override
    merged = {t.src: t.tgt for t in load_glossary(tmp_path, tenant_a, channel_id=chan_a)}
    assert merged == {"CUDA": "CUDA", "LLM": "LLM"}
    # Other tenant sees nothing
    assert load_glossary(tmp_path, tenant_b) == []

    removed, remaining = delete_glossary_term(tmp_path, tenant_a, "CUDA")
    assert removed and len(remaining) == 1


def test_two_pass_translation_with_summary_glossary_and_length_fit():
    summary_reply = json.dumps(
        {
            "theme": "Explains how GPU shaders speed up video rendering.",
            "terms": [{"src": "GPU", "tgt": "GPU", "note": "Keep acronym"}],
        }
    )
    faith_reply = json.dumps(
        {
            "1": {"origin": "Video Studio uses GPU shaders.", "direct": "Video Studio usa sombreadores de GPU."},
            "2": {
                "origin": "It renders very quickly.",
                "direct": "Renderiza de una manera extremadamente rápida y eficiente para todos los usuarios hoy.",
            },
        }
    )
    express_reply = json.dumps(
        {
            "1": {"reflect": "Clear.", "free": "Video Studio aprovecha shaders GPU."},
            "2": {
                "reflect": "Too wordy.",
                "free": "Renderiza de una manera extremadamente rápida y eficiente para todos los usuarios hoy.",
            },
        }
    )
    trim_reply = json.dumps({"analysis": "Trim extra modifiers.", "result": "Renderiza muy rápido."})

    provider, seen = _stub_provider(summary_reply, faith_reply, express_reply, trim_reply)
    res = translate_localized(
        ["Video Studio uses GPU shaders.", "It renders very quickly."],
        "es",
        get_settings(),
        provider=provider,
        two_pass=True,
        summarize=True,
        custom_terms=[GlossaryTerm("Video Studio", "Video Studio", "Brand name")],
        durations_ms=[3000, 1500],
        length_fit=True,
    )
    assert res.two_pass is True
    assert res.summary is not None and "GPU" in {t.src for t in res.summary.terms}
    assert "Video Studio" in {t.src for t in res.summary.terms}
    assert res.lines[0] == "Video Studio aprovecha shaders GPU."
    assert res.lines[1] == "Renderiza muy rápido."
    assert 1 in res.trimmed_indices
    assert len(seen) == 4  # summary + faithful + expressive + length-fit trim


def test_two_pass_falls_back_to_faithful_if_expressive_fails():
    faith_reply = json.dumps({"1": {"origin": "Good morning", "direct": "おはようございます"}})
    provider, _ = _stub_provider(faith_reply, 500, 500)
    out = translate_lines(["Good morning"], "ja", get_settings(), provider, two_pass=True, summarize=False)
    assert out == ["おはようございます"]


def test_supported_languages_include_cjk_and_rtl():
    for code in ("zh", "ja", "ko", "ar", "he", "fa", "ur"):
        assert code in CAPTION_LANGUAGES
    langs = {row["code"]: row for row in list_languages()}
    assert langs["ja"]["cjk"] is True and langs["ja"]["direction"] == "ltr"
    assert langs["ar"]["rtl"] is True and langs["ar"]["direction"] == "rtl"
    assert langs["he"]["rtl"] is True and langs["he"]["script"] == "hebrew"


# ---------- 3. CJK + RTL caption render tests (glyphs not tofu: pixel check) ----------


def _render_char_alpha(font_path: Path, ch: str, size: int = 64) -> np.ndarray:
    font = ImageFont.truetype(str(font_path), size)
    img = Image.new("L", (128, 128), 0)
    ImageDraw.Draw(img).text((16, 16), ch, font=font, fill=255)
    return np.array(img)


@pytest.mark.parametrize(
    "sample, lang",
    [
        ("你好世界", "zh"),
        ("こんにちは世界", "ja"),
        ("안녕하세요", "ko"),
        ("مرحبا بالعالم", "ar"),
        ("שלום עולם", "he"),
    ],
)
def test_cjk_and_rtl_captions_render_real_glyphs_not_tofu(tmp_path: Path, sample: str, lang: str):
    cjk_font = find_cjk_font_path() if lang in ("zh", "ja", "ko") else None
    font_path = select_font_path(sample, lang)
    assert font_path.is_file()
    if lang in ("zh", "ja", "ko"):
        if cjk_font is not None:
            assert font_path == cjk_font
        else:
            # 17 MB NotoSansCJKsc-Bold.otf is externalized via scripts/fetch_fonts.py;
            # offline environments without it fall back cleanly to DEFAULT_FONT_PATH.
            assert font_path == DEFAULT_FONT_PATH

    # Pixel check per non-space character against .notdef tofu box (\uFFFF) when the script font is installed
    if lang not in ("zh", "ja", "ko") or cjk_font is not None:
        tofu = _render_char_alpha(font_path, "\uffff")
        for ch in sample:
            if ch.isspace():
                continue
            rendered = _render_char_alpha(font_path, ch)
            assert int((rendered > 0).sum()) > 50, f"blank glyph for {ch!r} in {font_path.name}"
            assert not np.array_equal(rendered, tofu), f"tofu glyph rendered for {ch!r} in {font_path.name}"

    # Render through render.render_caption_png
    out_png = tmp_path / f"cap_{lang}.png"
    cap_img = render.render_caption_png(sample, CaptionStyle(font_size=64, stroke_width=4), 1080, 1920, out_png)
    assert cap_img.path.is_file()
    rgba = np.array(Image.open(out_png))
    assert int((rgba[:, :, 3] > 0).sum()) > 500

    # Render through animated caption_styles.draw_page with CJK-aware tokenization
    tokens = tokenize_caption_words(sample, language=lang)
    assert len(tokens) >= 1
    words = tuple(EditWord(tok, i * 300, (i + 1) * 300) for i, tok in enumerate(tokens))
    page = caption_styles.Page(words, 0, len(tokens) * 300 + 200)
    canvas = Image.new("RGBA", (540, 960), (0, 0, 0, 0))
    caption_styles.draw_page(canvas, page, caption_styles.get_style("classic"), 350, 540, 960)
    assert int((np.array(canvas)[:, :, 3] > 0).sum()) > 500

    # Verify translated_pages splits unspaced CJK into multiple timed words
    if lang in ("zh", "ja"):
        src_page = caption_styles.Page((EditWord("Hello", 0, 1000), EditWord("world", 1000, 2000)), 0, 2000)
        tr_page = caption_pipeline.translated_pages([src_page], [sample], language=lang)[0]
        assert len(tr_page.words) >= 2


def test_arabic_shaping_and_rtl_reordering():
    logical = "مرحبا بالعالم 2026"
    assert is_rtl_text(logical, "ar")
    reshaped = reshape_arabic(logical)
    assert reshaped != logical
    visual = visual_order_rtl(reshaped)
    # Embedded digits stay left-to-right ("2026", not "6202")
    assert "2026" in visual
    shaped = shape_text(logical, "ar")
    assert shaped.is_rtl is True
    assert shaped.backend in {"raqm", "builtin-rtl"}


# ---------- 4. Dubbing consent policy + 10 s integration test with offline TTS + ffprobe ----------


def test_voice_match_requires_consent_attestation():
    with pytest.raises(ValueError, match="consent_attestation"):
        DubOptions(language="es", voice_match=True).validate()

    with pytest.raises(ValidationError):
        ConsentAttestation(
            attested=False,
            speaker_name="Alice",
            rights_holder="Alice",
            statement="I consent to voice matching.",
        )

    with pytest.raises(ValidationError):
        DubCreate(language="es", voice_match=True)

    valid = DubCreate(
        language="es",
        voice_match=True,
        consent_attestation=ConsentAttestation(
            attested=True,
            speaker_name="Alice",
            rights_holder="Alice",
            statement="I explicitly authorize voice matching for Spanish dubbing.",
        ),
    )
    assert valid.voice_match is True and valid.consent_attestation is not None


class _ToneOfflineTTS:
    """Deterministic offline TTS fallback if espeak-ng is absent in minimal CI containers."""

    name = "tone-offline"

    def synthesize(self, text: str, out_path: Path) -> Path:
        rate = 22050
        dur_s = max(0.8, min(2.4, len(text) * 0.055))
        t = np.linspace(0, dur_s, int(rate * dur_s), endpoint=False)
        pcm = (0.35 * np.sin(2 * np.pi * 330.0 * t) * 32767).astype("<i2")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(out_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm.tobytes())
        return out_path


def _make_10s_source_mp4(path: Path) -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x1e293b:s=360x640:r=24:d=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=220:sample_rate=44100:duration=10",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return path


@needs_ffmpeg
def test_10s_dub_integration_with_offline_tts_and_ffprobe(tmp_path: Path):
    source = _make_10s_source_mp4(tmp_path / "source_10s.mp4")
    segments = [
        DubSegment(0, 300, 2800, "Welcome to our quick ten second demo.", "Bienvenidos a nuestra breve demostración."),
        DubSegment(
            1, 3200, 6200, "The ocean tides follow the moon every day.", "Las mareas siguen a la luna cada día."
        ),
        DubSegment(2, 6600, 9500, "Thanks for watching this dubbed video.", "Gracias por ver este video doblado."),
    ]
    tts = EspeakTTS(voice="es") if shutil.which("espeak-ng") else _ToneOfflineTTS()
    out_dir = tmp_path / "dub_out"
    res = run_dub_pipeline(
        source,
        segments,
        out_dir,
        get_settings(),
        DubOptions(
            language="es",
            preserve_background="duck",
            include_original_audio=True,
            voice_match=True,
            consent_attestation=ConsentAttestation(
                attested=True,
                speaker_name="Connor O'Dea",
                rights_holder="Connor O'Dea",
                statement="I authorize source voice matching for this 10-second Spanish dubbing test.",
            ),
        ),
        tts=tts,
    )

    assert res.output_mp4.is_file()
    assert res.dub_track_wav.is_file()
    assert res.captions_srt.is_file()
    assert res.captions_vtt.is_file()
    assert res.captions_ass.is_file()
    assert res.report_path.is_file()
    assert res.background_mode_used == "duck"
    assert res.voice_match_record is not None and res.voice_match_record["attested"] is True

    # Verify with ffprobe: playable ~10s MP4 with video + 2 audio streams (mixed dub + original)
    info = probe_media(res.output_mp4)
    vstreams = [s for s in info["streams"] if s.get("codec_type") == "video"]
    astreams = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    dur_s = float(info["format"]["duration"])
    assert len(vstreams) == 1
    assert len(astreams) == 2
    assert astreams[0].get("tags", {}).get("language") == "spa"
    assert 9.0 <= dur_s <= 11.0

    # Verify isolated dub_track.wav has ~10s duration and real non-silent audio
    assert 9000 <= wav_duration_ms(res.dub_track_wav) <= 11000
    with wave.open(str(res.dub_track_wav), "rb") as w:
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    assert int(np.max(np.abs(samples))) > 500

    # Also verify single mixed track mode (include_original_audio=False)
    mixed_dir = tmp_path / "dub_mixed_only"
    res_mixed = run_dub_pipeline(
        source,
        segments,
        mixed_dir,
        get_settings(),
        DubOptions(language="es", preserve_background="duck", include_original_audio=False),
        tts=tts,
    )
    mixed_info = probe_media(res_mixed.output_mp4)
    mixed_astreams = [s for s in mixed_info["streams"] if s.get("codec_type") == "audio"]
    assert len(mixed_astreams) == 1
    assert mixed_astreams[0].get("tags", {}).get("language") == "spa"


def test_mcp_server_registers_localize_and_dub_tools():
    pytest.importorskip("mcp")
    from video_studio.mcp_server import build_server

    server = build_server()
    names = set(server._tool_manager._tools)
    expected = {
        "list_localize_languages",
        "translate_job_localized",
        "dub_job",
        "validate_subtitles",
        "export_subtitles",
        "optimize_subtitles",
        "get_glossary",
        "upsert_glossary_terms",
        "delete_glossary_term",
    }
    assert expected.issubset(names)


@pytest.mark.db
def test_localize_api_languages_glossary_subtitles_and_dub_policy(client, make_tenant):
    _, ha = make_tenant("loc-a")
    _, hb = make_tenant("loc-b")

    # Languages endpoint
    r = client.get("/v1/localize/languages", headers=ha)
    assert r.status_code == 200
    codes = {row["code"] for row in r.json()["languages"]}
    assert {"zh", "ja", "ko", "ar", "he", "es", "en"}.issubset(codes)

    # Tenant-isolated glossary CRUD
    r_add = client.post(
        "/v1/glossaries/terms",
        json={"terms": [{"src": "Video Studio", "tgt": "Video Studio", "note": "Brand"}]},
        headers=ha,
    )
    assert r_add.status_code == 201
    assert len(client.get("/v1/glossaries", headers=ha).json()["terms"]) == 1
    assert client.get("/v1/glossaries", headers=hb).json()["terms"] == []
    assert client.delete("/v1/glossaries/terms/Video%20Studio", headers=ha).status_code == 200
    assert client.get("/v1/glossaries", headers=ha).json()["terms"] == []

    # Raw subtitle Netflix validator endpoint
    srt = "1\n00:00:00,000 --> 00:00:00,400\nToo short\n"
    r_val = client.post("/v1/subtitles/validate", json={"content": srt, "format": "srt", "language": "en"}, headers=ha)
    assert r_val.status_code == 200
    rep = r_val.json()
    assert rep["ok"] is False
    assert any(v["code"] == "MIN_DURATION_VIOLATION" for v in rep["violations"])

    # Dub endpoint rejects voice_match without consent_attestation (422)
    fake_job = str(uuid.uuid4())
    r_bad = client.post(f"/v1/jobs/{fake_job}/dub", json={"language": "es", "voice_match": True}, headers=ha)
    assert r_bad.status_code == 422
