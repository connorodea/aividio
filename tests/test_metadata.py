"""Metadata bundle (metadata.json + cover.jpg): fallback text, the LLM path on recorded replies, the content
rules, the cover's safe zone, resume behaviour and the publish defaults. No network, no database."""

import argparse
import json
import re

import httpx
import pytest
from PIL import Image

from video_studio.config import Settings
from video_studio.metadata import (
    MAX_HASHTAGS,
    MIN_HASHTAGS,
    Rejected,
    Source,
    _frame_time_ms,
    build_metadata,
    check_llm_metadata,
    fallback_metadata,
    render_cover,
    safe_box,
    source_for,
    write_bundle,
)
from video_studio.timeline import Asset, Caption, CaptionStyle, Provenance, Timeline, VisualClip

SENTENCES = [
    "Every cup of coffee starts as a red cherry on a hillside tree.",
    "Farmers pick each cherry by hand when it is ripe.",
    "Roasting turns green beans brown and fragrant.",
    "Grind size changes how the brew tastes.",
]
SCRIPT = Source(
    title="Coffee: from cherry to cup",
    sentences=SENTENCES,
    search_terms=["coffee cherries on tree", "barista pouring latte", "roasting drum"],
    medical=False,
)
LLM_REPLY = {
    "title": "Your coffee was a cherry first",
    "description": "Coffee starts as a cherry, gets picked by hand, roasted, then ground for the brew.",
    "hashtags": ["#coffee", "barista", "#roasting", "#brew"],
}


def _settings(**kw) -> Settings:
    base = {"script_provider": "openrouter", "openrouter_api_key": "test-key", "openrouter_model": "test-model"}
    return Settings(**{**base, **kw})


def _client(replies: list, seen: list | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        reply = replies.pop(0)
        if isinstance(reply, httpx.Response):
            return reply
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 210, "completion_tokens": 60, "cost": 0.00042},
            },
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


def _never() -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected LLM call to {request.url}")

    return httpx.Client(transport=httpx.MockTransport(handler))


# --- fallback -------------------------------------------------------------------------------------------------


def test_fallback_quotes_the_script_and_derives_hashtags():
    meta = fallback_metadata(SCRIPT)
    assert meta["title"] == SCRIPT.title
    # The description is the script's opening sentences, verbatim.
    assert meta["description"].startswith(SENTENCES[0] + " " + SENTENCES[1])
    assert all(s in " ".join(SENTENCES) for s in re.split(r"(?<=[.!?]) ", meta["description"]))
    assert MIN_HASHTAGS <= len(meta["hashtags"]) <= MAX_HASHTAGS
    assert meta["hashtags"][:3] == ["#coffee", "#cherries", "#tree"]
    assert all(re.fullmatch(r"#\w{2,30}", t) for t in meta["hashtags"])
    assert len(set(meta["hashtags"])) == len(meta["hashtags"])


def test_fallback_clips_long_title_and_pads_hashtags():
    src = Source(title="word " * 40, sentences=["Hi."], search_terms=[], medical=False)
    meta = fallback_metadata(src)
    assert len(meta["title"]) <= 100 and meta["title"].endswith("…")
    assert meta["hashtags"] == ["#word", "#shorts", "#video"]


def test_fallback_without_title_uses_first_sentence():
    meta = fallback_metadata(Source(title="", sentences=["Tiny cats nap a lot."], search_terms=[], medical=False))
    assert meta["title"] == "Tiny cats nap a lot." and meta["description"] == "Tiny cats nap a lot."


def test_build_without_llm_is_offline_fallback():
    meta = build_metadata(SCRIPT, Settings(script_provider="deterministic"), _never())
    assert meta["source"] == "fallback" and "llm_rejected" not in meta


@pytest.mark.parametrize("kw", [{"metadata_llm": "off"}, {"metadata_max_usd_per_job": 0}, {"openrouter_api_key": ""}])
def test_llm_skipped_when_off_capped_to_zero_or_unconfigured(kw):
    assert build_metadata(SCRIPT, _settings(**kw), _never())["source"] == "fallback"


# --- LLM path (recorded replies) ------------------------------------------------------------------------------


def test_llm_reply_is_used_with_one_call_and_usage():
    seen: list[httpx.Request] = []
    meta = build_metadata(SCRIPT, _settings(), _client([LLM_REPLY], seen))
    assert len(seen) == 1
    body = json.loads(seen[0].content)
    assert body["model"] == "test-model" and body["response_format"] == {"type": "json_object"}
    assert SENTENCES[0] in body["messages"][1]["content"]
    assert seen[0].headers["authorization"] == "Bearer test-key"
    assert str(seen[0].url) == "https://openrouter.ai/api/v1/chat/completions"
    assert meta["source"] == "llm" and meta["title"] == LLM_REPLY["title"]
    assert meta["hashtags"] == ["#coffee", "#barista", "#roasting", "#brew"]
    assert meta["usage"]["cost_usd"] == 0.00042 and meta["usage"]["model"] == "test-model"


def test_llm_fenced_reply_is_accepted():
    meta = build_metadata(SCRIPT, _settings(), _client(["```json\n" + json.dumps(LLM_REPLY) + "\n```"]))
    assert meta["source"] == "llm"


def test_openai_compatible_endpoint_without_key_sends_no_auth():
    seen: list[httpx.Request] = []
    settings = Settings(
        script_provider="openai_compatible", llm_base_url="http://localhost:11434/v1/", llm_model="qwen"
    )
    meta = build_metadata(SCRIPT, settings, _client([LLM_REPLY], seen))
    assert meta["source"] == "llm" and str(seen[0].url) == "http://localhost:11434/v1/chat/completions"
    assert "authorization" not in seen[0].headers and "usage" not in json.loads(seen[0].content)


@pytest.mark.parametrize(
    ("reply", "why"),
    [
        ({**LLM_REPLY, "description": "Coffee has 1000 aroma compounds."}, "number not in the script"),
        ({**LLM_REPLY, "title": "This coffee cures headaches"}, "absolute_claim"),
        ({**LLM_REPLY, "description": "Coffee pairs well with semaglutide."}, "medical content"),
        ({**LLM_REPLY, "hashtags": ["#a", "!!"]}, "usable hashtags"),
        ({**LLM_REPLY, "title": ""}, "no title"),
        ({"title": "x", "description": "y", "hashtags": "coffee"}, "not a list"),
        ("not json at all", "not valid JSON"),
        ("", "empty content"),
        (httpx.Response(500, json={}), "HTTP 500"),
        (httpx.Response(401, json={}), "HTTP 401"),
        (httpx.Response(200, json={"choices": []}), "no message content"),
    ],
)
def test_bad_llm_reply_falls_back(reply, why):
    meta = build_metadata(SCRIPT, _settings(), _client([reply]))
    assert meta["source"] == "fallback" and why in meta["llm_rejected"]
    assert meta["title"] == SCRIPT.title  # the fallback text, not the rejected reply


def test_llm_network_error_falls_back():
    def handler(request):
        raise httpx.ConnectError("offline")

    meta = build_metadata(SCRIPT, _settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    assert meta["source"] == "fallback" and "ConnectError" in meta["llm_rejected"]


def test_llm_may_reuse_a_number_from_the_script():
    src = Source("Three facts about tea", ["Tea has three main types.", "Green tea is unoxidised."], [], False)
    reply = {"title": "3 kinds of tea", "description": "Tea comes in three main types.", "hashtags": ["#tea"] * 3}
    with pytest.raises(Rejected, match="usable hashtags"):  # duplicates collapse to one
        check_llm_metadata(reply, src)
    ok = check_llm_metadata({**reply, "hashtags": ["#tea", "#green", "#types"]}, src)
    assert ok["title"] == "3 kinds of tea"


def test_llm_title_is_clipped_and_stripped_of_hashtags():
    out = check_llm_metadata({**LLM_REPLY, "title": "#Coffee " + "really " * 30}, SCRIPT)
    assert len(out["title"]) <= 100 and "#" not in out["title"]


# --- medical ----------------------------------------------------------------------------------------------------

MEDICAL = Source(
    title="What the research says about BPC-157",
    sentences=["BPC-157 is a peptide studied mostly in rats.", "It is not FDA-approved.", "Human data are thin."],
    search_terms=["laboratory rat study", "peptide vial lab"],
    medical=True,
    research_description="Educational only. Not medical advice.\n\nSources:\n- PubMed 123 (2020): A rat study url",
)


def test_medical_job_never_calls_the_llm_and_only_quotes_the_script():
    meta = build_metadata(MEDICAL, _settings(), _never())
    assert meta["source"] == "fallback" and meta["medical"] is True
    quoted, research = meta["description"].split("\n\n", 1)
    assert quoted == " ".join(MEDICAL.sentences)
    assert research == MEDICAL.research_description
    assert "#vial" not in meta["hashtags"]  # injection words are dropped from medical hashtags


def test_source_for_marks_researched_and_substance_jobs_medical(tmp_path):
    tl = _timeline(tmp_path)
    (tmp_path / "script.json").write_text(json.dumps({"title": "Tea", "sentences": SENTENCES, "search_terms": []}))
    assert source_for(tmp_path, tl).medical is False
    (tmp_path / "research.json").write_text("{}")
    (tmp_path / "description.txt").write_text("Tea\n\nEducational only. Not medical advice.\n")
    src = source_for(tmp_path, tl)
    assert src.medical is True and src.research_description == "Educational only. Not medical advice."
    (tmp_path / "research.json").unlink()
    (tmp_path / "script.json").write_text(
        json.dumps({"title": "On semaglutide", "sentences": ["Semaglutide is a drug."], "search_terms": []})
    )
    assert source_for(tmp_path, tl).medical is True


def test_source_for_upload_reads_the_captions(tmp_path):
    tl = Timeline(
        duration_ms=4000,
        assets=[Asset(id="source", kind="video", path="output.mp4", sha256="0" * 64, provenance=_prov())],
        items=[
            VisualClip(asset_id="source", start_ms=0, duration_ms=4000, motion="none"),
            Caption(text="Hello there friends.", start_ms=0, duration_ms=1000),
            Caption(text="Today we bake bread.", start_ms=1000, duration_ms=1000),
        ],
    )
    (tmp_path / "verify.json").write_text(json.dumps({"title": "Hello there friends"}))
    src = source_for(tmp_path, tl)
    assert src.title == "Hello there friends"
    assert src.sentences == ["Hello there friends.", "Today we bake bread."] and src.medical is False


# --- cover ------------------------------------------------------------------------------------------------------


def _prov() -> Provenance:
    return Provenance(source="test", license="generated")


def _timeline(job_dir, image_color=(30, 90, 160)) -> Timeline:
    (job_dir / "media").mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (720, 1280), image_color).save(job_dir / "media" / "v0.png")
    tl = Timeline(
        duration_ms=3000,
        assets=[Asset(id="visual_00", kind="image", path="media/v0.png", sha256="0" * 64, provenance=_prov())],
        items=[VisualClip(asset_id="visual_00", start_ms=0, duration_ms=3000)],
        caption_style=CaptionStyle(font_size=80, text_color="#FFFF00", box_color=None),
    )
    (job_dir / "timeline.json").write_text(tl.model_dump_json())
    return tl


def _inside(box, safe) -> bool:
    return safe[0] <= box[0] and safe[1] <= box[1] and box[2] <= safe[2] and box[3] <= safe[3]


@pytest.mark.parametrize("title", ["Coffee", "Why every cup of coffee starts as a cherry " * 2 + "!" * 5])
def test_cover_is_1080x1920_with_title_inside_the_safe_zone(tmp_path, title):
    out = tmp_path / "cover.jpg"
    bg = Image.new("RGB", (640, 360), (20, 120, 60))
    info = render_cover(bg, title, CaptionStyle(text_color="#FFFF00"), 1080, 1920, out)
    img = Image.open(out)
    assert img.format == "JPEG" and img.size == (1080, 1920)
    assert info["safe_zone"] == list(safe_box(1080, 1920)) == [151, 230, 929, 1440]
    assert _inside(info["text_box"], info["safe_zone"])
    assert " ".join(info["lines"]) == " ".join(title.split())
    # Title pixels (yellow) inside the box; the background outside it is untouched.
    x0, y0, x1, y1 = info["text_box"]
    region = img.crop((x0, y0, x1, y1)).convert("RGB")
    assert any(r > 200 and g > 200 and b < 90 for r, g, b in region.get_flattened_data())
    assert img.getpixel((40, 1800)) == pytest.approx((20, 120, 60), abs=6)


def test_cover_uses_the_effects_font_when_given(tmp_path):
    from video_studio.render import FONT_PATH

    info = render_cover(Image.new("RGB", (10, 10)), "Hi", CaptionStyle(), 1080, 1920, tmp_path / "c.jpg", FONT_PATH)
    assert info["font"] == FONT_PATH.name
    missing = render_cover(
        Image.new("RGB", (10, 10)), "Hi", CaptionStyle(), 1080, 1920, tmp_path / "d.jpg", tmp_path / "nope.ttf"
    )
    assert missing["font"] == FONT_PATH.name  # an unusable pack font falls back to the bundled one


def test_frame_time_skips_captions():
    def tl(*caps):
        return Timeline(
            duration_ms=5000,
            assets=[Asset(id="s", kind="video", path="output.mp4", sha256="0" * 64, provenance=_prov())],
            items=[VisualClip(asset_id="s", start_ms=0, duration_ms=5000)]
            + [Caption(text="x", start_ms=a, duration_ms=b - a) for a, b in caps],
        )

    assert _frame_time_ms(tl()) == 50
    assert _frame_time_ms(tl((0, 1000), (1000, 2000), (2500, 3000))) == 2051
    assert _frame_time_ms(tl((0, 4990))) == 2500  # captions all the way: the middle


# --- write_bundle -----------------------------------------------------------------------------------------------


def test_write_bundle_writes_both_files_and_resumes_without_a_second_call(tmp_path):
    _timeline(tmp_path)
    (tmp_path / "script.json").write_text(json.dumps({"title": SCRIPT.title, "sentences": SENTENCES}))
    out = write_bundle(tmp_path, _settings(), _client([LLM_REPLY]))
    meta = json.loads((tmp_path / "metadata.json").read_text())
    assert out == {"title": LLM_REPLY["title"], "source": "llm", "cost_usd": meta["usage"]["cost_usd"]}
    assert meta["cover"]["frame"] == "visual_00" and meta["cover"]["width"] == 1080
    assert Image.open(tmp_path / "cover.jpg").size == (1080, 1920)
    # A retry (or an edit that re-uses metadata.json) redraws a missing cover and never calls the LLM again.
    (tmp_path / "cover.jpg").unlink()
    assert write_bundle(tmp_path, _settings(), _never())["source"] == "llm"
    assert (tmp_path / "cover.jpg").is_file()


def test_write_bundle_from_a_video_visual(tmp_path):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    clip = tmp_path / "media" / "v0.mp4"
    clip.parent.mkdir()
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=320x568:d=1", "-pix_fmt", "yuv420p", str(clip)],
        check=True,
    )
    tl = Timeline(
        duration_ms=1000,
        assets=[Asset(id="visual_00", kind="video", path="media/v0.mp4", sha256="0" * 64, provenance=_prov())],
        items=[VisualClip(asset_id="visual_00", start_ms=0, duration_ms=1000)],
    )
    (tmp_path / "timeline.json").write_text(tl.model_dump_json())
    (tmp_path / "verify.json").write_text(json.dumps({"title": "Red"}))
    write_bundle(tmp_path, Settings(script_provider="deterministic"))
    img = Image.open(tmp_path / "cover.jpg").convert("RGB")
    assert img.size == (1080, 1920) and img.getpixel((40, 1800))[0] > 200


def test_write_bundle_fails_loudly_when_no_frame_can_be_read(tmp_path):
    from video_studio.render import RenderError

    tl = Timeline(
        duration_ms=1000,
        assets=[Asset(id="s", kind="video", path="output.mp4", sha256="0" * 64, provenance=_prov())],
        items=[VisualClip(asset_id="s", start_ms=0, duration_ms=1000)],
    )
    (tmp_path / "timeline.json").write_text(tl.model_dump_json())
    (tmp_path / "output.mp4").write_bytes(b"not a video")
    with pytest.raises(RenderError, match="cover frame"):
        write_bundle(tmp_path, Settings(script_provider="deterministic"))
    assert (tmp_path / "metadata.json").is_file() and not (tmp_path / "cover.jpg").exists()


# --- downloads and publish --------------------------------------------------------------------------------------


def test_bundle_files_are_downloadable_only_when_present(tmp_path):
    import uuid

    from video_studio.storage import DOWNLOADABLE, available_downloads, sign, verify

    assert "metadata.json" not in available_downloads(tmp_path)
    (tmp_path / "metadata.json").write_text("{}")
    (tmp_path / "cover.jpg").write_bytes(b"x")
    assert {"metadata.json", "cover.jpg"} <= set(available_downloads(tmp_path))
    assert DOWNLOADABLE["cover.jpg"] == "image/jpeg"
    t, j = uuid.uuid4(), uuid.uuid4()
    assert verify("s", sign("s", t, j, "cover.jpg", 60)) == (t, j, "cover.jpg")


def _args(**kw) -> argparse.Namespace:
    return argparse.Namespace(**{"title": None, "description": None, "tag": None, **kw})


def test_publish_uses_metadata_by_default_and_flags_override():
    from video_studio.cli import publish_fields

    job = {"topic": "coffee", "result": {"title": "Old title"}}
    meta = {"title": "Hook title", "description": "About coffee.", "hashtags": ["#coffee", "#brew", "#bean"]}
    assert publish_fields(job, meta, _args()) == (
        "Hook title",
        "About coffee.\n\n#coffee #brew #bean",
        ["coffee", "brew", "bean"],
    )
    assert publish_fields(job, meta, _args(title="T", description="D", tag=["x"])) == ("T", "D", ["x"])
    # A job finished before metadata.json existed keeps the old behaviour.
    assert publish_fields(job, {}, _args()) == ("Old title", "coffee", [])
    assert publish_fields({"topic": None, "result": None}, {}, _args()) == ("", "", [])


def test_hashtags_fall_back_to_long_script_words_before_neutral_pads():
    src = Source(title="Tea", sentences=["Oolong leaves oxidise slowly here."], search_terms=[], medical=False)
    assert fallback_metadata(src)["hashtags"] == ["#tea", "#oolong", "#leaves"]
    filler = Source(title="How it works", sentences=["Here is what you need to know."], search_terms=[], medical=False)
    assert fallback_metadata(filler)["hashtags"] == ["#works", "#shorts", "#video"]
