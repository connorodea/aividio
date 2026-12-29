from __future__ import annotations

import base64
import json

import pytest

import monid_client
import thumbnail_variants as tv

# Verbatim response shape from a live minimax call.
LIVE_MINIMAX = {
    "id": "070236f04bb7e0da78f4185af76a9c9d",
    "data": {"image_urls": [
        "http://hailuo-image-algeng-data-us.oss-us-east-1.aliyuncs.com/x_aigc.jpeg?Expires=1790203264"]},
}

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()


def script(**over) -> dict:
    base = {"title": "The Shadow and the Unlived Life",
            "thumbnail_concept": "A lone figure at the edge of a misty forest at dawn"}
    base.update(over)
    return base


def channel(**over) -> dict:
    base = {"channel": {"slug": "jung-wisdom", "niche": "jungian-philosophy"},
            "visuals": {"style": "slow_ken_burns",
                        "palette_hex": ["#0a0a14", "#0e1a2a", "#1a2438"]}}
    base.update(over)
    return base


class TestBuildPrompt:
    def test_prefers_the_thumbnail_concept(self):
        out = tv.build_prompt(script(), channel())
        assert "lone figure at the edge of a misty forest" in out
        assert "The Shadow and the Unlived Life" not in out

    def test_falls_back_to_the_title(self):
        out = tv.build_prompt(script(thumbnail_concept=None), channel())
        assert "The Shadow and the Unlived Life" in out

    def test_requests_the_channel_palette(self):
        out = tv.build_prompt(script(), channel())
        assert "#0a0a14" in out and "#1a2438" in out

    def test_includes_the_niche_and_visual_register(self):
        out = tv.build_prompt(script(), channel())
        assert "jungian-philosophy" in out
        assert "slow ken burns" in out        # underscores humanised

    def test_always_forbids_text_in_the_image(self):
        # A generated plate with the model's own garbled lettering is unusable,
        # and every image model adds text to a "thumbnail" unless told not to.
        out = tv.build_prompt(script(), channel())
        assert "no text" in out.lower()
        assert "no letters" in out.lower()
        assert "no watermarks" in out.lower()

    def test_asks_for_calm_space_for_the_title(self):
        assert "left third" in tv.build_prompt(script(), channel())

    def test_respects_the_providers_character_limit(self):
        long_concept = "a very descriptive scene " * 200
        out = tv.build_prompt(script(thumbnail_concept=long_concept), channel())
        assert len(out) <= 1400

    def test_survives_an_empty_script_and_channel(self):
        out = tv.build_prompt({}, {})
        assert tv.STYLE_PREFIX in out and "no text" in out.lower()


class TestMinimaxImages:
    def test_reads_the_live_shape(self):
        got = tv.minimax_images(LIVE_MINIMAX)
        assert len(got) == 1 and got[0].startswith("http://hailuo")

    @pytest.mark.parametrize("payload", [
        {"image_urls": ["a", "b"]},
        {"data": {"images": ["a", "b"]}},
        {"data": {"urls": ["a", "b"]}},
        ["a", "b"],
    ])
    def test_tolerates_shape_drift(self, payload):
        assert tv.minimax_images(payload) == ["a", "b"]

    def test_skips_blank_entries(self):
        assert tv.minimax_images({"data": {"image_urls": ["a", "", None, 5]}}) == ["a"]

    @pytest.mark.parametrize("payload", [None, {}, {"data": {}}, "str", 5])
    def test_unknown_shapes_are_empty(self, payload):
        assert tv.minimax_images(payload) == []


class TestOpenaiImages:
    def test_reads_b64_rows(self):
        assert tv.openai_images({"data": [{"b64_json": PNG}]}) == [PNG]

    def test_reads_url_rows(self):
        assert tv.openai_images({"data": [{"url": "https://x/y.png"}]}) == \
            ["https://x/y.png"]

    def test_reads_bare_string_rows(self):
        assert tv.openai_images({"data": ["https://x/y.png"]}) == ["https://x/y.png"]

    @pytest.mark.parametrize("payload", [None, {}, {"data": "x"}, {"data": [{}]}])
    def test_unknown_shapes_are_empty(self, payload):
        assert tv.openai_images(payload) == []


class TestPayloadBytes:
    def test_downloads_a_url(self):
        assert tv.payload_bytes("https://x/y.jpg",
                                downloader=lambda u, **kw: b"bytes") == b"bytes"

    def test_decodes_base64(self):
        assert tv.payload_bytes(PNG).startswith(b"\x89PNG")

    def test_rejects_neither(self):
        with pytest.raises(monid_client.MonidError, match="neither a URL nor base64"):
            tv.payload_bytes("not base64 and not a url !!!")

    def test_a_download_failure_becomes_a_monid_error(self):
        def boom(url, **kw):
            raise monid_client.MonidError("could not download image: timeout")

        with pytest.raises(monid_client.MonidError, match="download"):
            tv.payload_bytes("https://x/y.jpg", downloader=boom)


class TestIsUrl:
    @pytest.mark.parametrize("value,expected", [
        ("https://x/y", True), ("http://x/y", True),
        (PNG, False), ("", False), (None, False),
    ])
    def test_detection(self, value, expected):
        assert tv.is_url(value) is expected


class TestFetchMinimax:
    def test_asks_for_one_call_of_n_sixteen_by_nine_images(self, monkeypatch):
        seen = {}

        def fake_call(provider, endpoint, *, body=None, **kw):
            seen.update(provider=provider, endpoint=endpoint, body=body, kw=kw)
            return LIVE_MINIMAX

        monkeypatch.setattr(monid_client, "call", fake_call)
        tv.fetch_minimax("a prompt", n=3)
        assert seen["provider"] == tv.MINIMAX_PROVIDER
        # Three variants is ONE call and one charge, not three round trips.
        assert seen["body"]["n"] == 3
        assert seen["body"]["aspect_ratio"] == "16:9"
        assert seen["body"]["model"] == "image-01"
        assert seen["kw"]["wait_s"] == tv.WAIT_S

    def test_n_is_clamped_to_the_providers_ceiling(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(monid_client, "call",
                            lambda p, e, *, body=None, **kw: seen.update(body=body) or {})
        tv.fetch_minimax("p", n=99)
        assert seen["body"]["n"] == tv.MAX_N
        tv.fetch_minimax("p", n=0)
        assert seen["body"]["n"] == 1


class TestFetchOpenai:
    def test_each_variant_gets_a_distinct_prompt_so_the_cache_does_not_collide(
            self, monkeypatch):
        prompts = []

        def fake_call(provider, endpoint, *, body=None, **kw):
            prompts.append(body["prompt"])
            return {"data": [{"b64_json": PNG}]}

        monkeypatch.setattr(monid_client, "call", fake_call)
        got = tv.fetch_openai("base prompt", n=3)
        assert len(got) == 3
        # gpt-image-2 has no n and no seed; identical bodies would all hit one
        # cache entry and return the same image three times.
        assert len(set(prompts)) == 3
        assert all(p.startswith("base prompt") for p in prompts)

    def test_requests_the_native_youtube_size(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(monid_client, "call",
                            lambda p, e, *, body=None, **kw: seen.update(body=body) or {})
        tv.fetch_openai("p", n=1)
        assert seen["body"]["size"] == f"{tv.TW}x{tv.TH}"
        assert seen["body"]["quality"] == "low"


class TestGenerate:
    def test_saves_every_returned_variant(self, tmp_path):
        def fetcher(prompt, *, n, **kw):
            return [PNG] * n

        got = tv.generate(script(), channel(), n=3, out_dir=tmp_path,
                          base="20260922_jung", fetcher=fetcher)
        assert len(got["paths"]) == 3 and got["errors"] == []
        assert all(p.endswith(".jpg") for p in got["paths"])
        saved = sorted((tmp_path / "jung-wisdom" / "variants").iterdir())
        assert [p.name for p in saved] == ["20260922_jung_1.jpg",
                                           "20260922_jung_2.jpg",
                                           "20260922_jung_3.jpg"]

    def test_a_partial_failure_still_returns_the_good_variants(self, tmp_path):
        # Two of three is far more useful than nothing because one CDN hiccuped.
        def fetcher(prompt, *, n, **kw):
            return ["https://good/1.jpg", "https://bad/2.jpg", PNG]

        def downloader(url, **kw):
            if "bad" in url:
                raise monid_client.MonidError("504")
            return b"jpegbytes"

        got = tv.generate(script(), channel(), out_dir=tmp_path, fetcher=fetcher,
                          downloader=downloader)
        assert len(got["paths"]) == 2
        assert any("variant 2" in e for e in got["errors"])

    def test_a_provider_failure_is_reported_not_raised(self, tmp_path):
        def fetcher(prompt, *, n, **kw):
            raise monid_client.MonidError("provider returned HTTP 401")

        got = tv.generate(script(), channel(), out_dir=tmp_path, fetcher=fetcher)
        assert got["paths"] == []
        assert any("401" in e for e in got["errors"])

    def test_no_images_returned_is_an_error(self, tmp_path):
        got = tv.generate(script(), channel(), out_dir=tmp_path,
                          fetcher=lambda prompt, *, n, **kw: [])
        assert got["paths"] == []
        assert any("no images" in e for e in got["errors"])

    def test_all_images_unsaveable_is_an_error(self, tmp_path):
        got = tv.generate(script(), channel(), out_dir=tmp_path,
                          fetcher=lambda prompt, *, n, **kw: ["!!not valid!!"])
        assert got["paths"] == []
        assert any("none could be saved" in e for e in got["errors"])

    def test_empty_image_bytes_are_rejected(self, tmp_path):
        got = tv.generate(script(), channel(), out_dir=tmp_path,
                          fetcher=lambda prompt, *, n, **kw: ["https://x/y.jpg"],
                          downloader=lambda u, **kw: b"")
        assert got["paths"] == []
        assert any("empty image" in e for e in got["errors"])

    def test_an_unknown_provider_raises(self):
        with pytest.raises(monid_client.MonidError, match="unknown provider"):
            tv.generate(script(), channel(), provider="dall-e-0")

    def test_both_real_providers_are_registered(self):
        assert set(tv.PROVIDERS) == {"minimax", "openai"}

    def test_the_prompt_is_returned_for_the_record(self, tmp_path):
        got = tv.generate(script(), channel(), out_dir=tmp_path,
                          fetcher=lambda prompt, *, n, **kw: [PNG])
        assert "misty forest" in got["prompt"]

    def test_call_kwargs_reach_the_fetcher(self, tmp_path):
        seen = {}

        def fetcher(prompt, *, n, **kw):
            seen.update(kw)
            return []

        tv.generate(script(), channel(), out_dir=tmp_path, fetcher=fetcher,
                    call_kwargs={"ttl_s": 5})
        assert seen == {"ttl_s": 5}


class TestVariantsDir:
    def test_location(self, tmp_path):
        assert tv.variants_dir("s", tmp_path) == tmp_path / "s" / "variants"
