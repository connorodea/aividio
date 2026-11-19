from __future__ import annotations

from pathlib import Path

import pytest

import thumbnail_gen as tg


class TestRenderThumbnail:
    def test_invokes_imagemagick_720p_with_title(self, mocker, tmp_path):
        run = mocker.patch.object(tg.subprocess, "run")
        tg.render_thumbnail("My Title", "Jung Wisdom",
                            ["#0a0a14", "#e8e0d0"], tmp_path / "t.jpg")
        cmd = run.call_args[0][0]
        assert cmd[0] == tg.MAGICK
        assert f"{tg.TW}x{tg.TH}" in cmd                       # 1280x720 canvas
        assert any("My Title" in str(a) for a in cmd)          # caption:My Title
        assert "Jung Wisdom" in cmd                            # channel footer

    def test_creates_parent_dir(self, mocker, tmp_path):
        mocker.patch.object(tg.subprocess, "run")
        out = tmp_path / "nested" / "x.jpg"
        tg.render_thumbnail("T", "C", ["#000000"], out)
        assert out.parent.exists()


class TestFindFont:
    def test_returns_path(self):
        assert isinstance(tg.find_font(), Path)


class TestMain:
    def _cfg(self, tmp_path):
        cfg = tmp_path / "config.yml"
        cfg.write_text(
            "channel:\n  slug: s\n  name: N\n"
            "visuals:\n  palette_hex: ['#0a0a14', '#e8e0d0']\n"
        )
        return cfg

    def test_renders_title_from_script(self, mocker, tmp_path):
        cfg = self._cfg(tmp_path)
        sj = tmp_path / "base.json"
        sj.write_text('{"title": "My Title"}')
        run = mocker.patch.object(tg.subprocess, "run")
        mocker.patch.object(tg.sys, "argv",
                            ["thumbnail_gen.py", str(sj), "--config", str(cfg),
                             "--out", str(tmp_path / "thumbs")])
        assert tg.main() == 0
        assert any("My Title" in str(a) for a in run.call_args[0][0])

    def test_title_override_wins(self, mocker, tmp_path):
        cfg = self._cfg(tmp_path)
        sj = tmp_path / "b.json"
        sj.write_text('{"title": "Original"}')
        run = mocker.patch.object(tg.subprocess, "run")
        mocker.patch.object(tg.sys, "argv",
                            ["thumbnail_gen.py", str(sj), "--config", str(cfg),
                             "--out", str(tmp_path), "--title", "Override"])
        tg.main()
        cmd = run.call_args[0][0]
        assert any("Override" in str(a) for a in cmd)
        assert not any("Original" in str(a) for a in cmd)


class TestBackgroundArgs:
    def test_flat_palette_by_default(self):
        args = tg.background_args(["#0a0a14", "#1a2438"], None)
        assert "xc:#0a0a14" in args
        assert "radial-gradient:rgba(255,255,255,0.14)-rgba(0,0,0,0)" in args

    def test_a_generated_background_is_filled_and_cropped_to_spec(self, tmp_path):
        image = tmp_path / "bg.jpg"
        args = tg.background_args(["#0a0a14"], image)
        assert args[0] == str(image)
        # "^" fills rather than fits, so a 3:2 or 1:1 generation still covers
        # the frame; extent then crops to the exact thumbnail size.
        assert f"{tg.TW}x{tg.TH}^" in args
        assert "-extent" in args and f"{tg.TW}x{tg.TH}" in args

    def test_a_generated_background_is_tinted_toward_the_palette_base(self, tmp_path):
        args = tg.background_args(["#0a0a14"], tmp_path / "bg.jpg")
        # -colorize, NOT a composited scrim: the first attempt used
        # "-compose over" with compose:args=55, which has no effect on `over`,
        # so the solid fill painted over the image and the background vanished.
        assert "-colorize" in args
        assert f"{tg.SCRIM_PERCENT}%" in args
        assert "-fill" in args and "#0a0a14" in args
        assert "compose:args=55" not in args

    def test_a_generated_background_is_never_painted_over(self, tmp_path):
        args = tg.background_args(["#0a0a14"], tmp_path / "bg.jpg")
        # A solid canvas anywhere in this argument list means the image is gone.
        assert not any(a.startswith("xc:") for a in args)

    def test_empty_palette_falls_back_to_a_default_colour(self):
        assert "xc:#0a0a14" in tg.background_args([], None)


class TestRenderWithBackground:
    def test_background_reaches_the_magick_invocation(self, tmp_path, monkeypatch):
        captured = {}
        monkeypatch.setattr(tg.subprocess, "run",
                            lambda argv, **kw: captured.setdefault("argv", argv))
        image = tmp_path / "bg.jpg"
        image.write_bytes(b"x")
        tg.render_thumbnail("Title", "Chan", ["#0a0a14"], tmp_path / "out.jpg", image)
        assert str(image) in captured["argv"]

    def test_the_title_is_still_set_by_our_code_not_the_model(self, tmp_path, monkeypatch):
        # The locked-typography guardrail: text is composited here, never asked
        # of the image model.
        captured = {}
        monkeypatch.setattr(tg.subprocess, "run",
                            lambda argv, **kw: captured.setdefault("argv", argv))
        image = tmp_path / "bg.jpg"
        image.write_bytes(b"x")
        tg.render_thumbnail("The Shadow", "Jung Wisdom", ["#0a0a14", "#e8e0d0"],
                            tmp_path / "out.jpg", image)
        argv = captured["argv"]
        assert any("caption:The Shadow" == a for a in argv)
        assert "Jung Wisdom" in argv

    def test_no_background_keeps_the_original_flat_render(self, tmp_path, monkeypatch):
        captured = {}
        monkeypatch.setattr(tg.subprocess, "run",
                            lambda argv, **kw: captured.setdefault("argv", argv))
        tg.render_thumbnail("T", "C", ["#0a0a14"], tmp_path / "out.jpg")
        assert "xc:#0a0a14" in captured["argv"]


class TestLuminance:
    @pytest.mark.parametrize("color,low,high", [
        ("#000000", 0.0, 0.01),
        ("#ffffff", 0.99, 1.0),
        ("#0a0a14", 0.0, 0.1),
        ("#f0ece4", 0.9, 1.0),
    ])
    def test_range(self, color, low, high):
        assert low <= tg.luminance(color) <= high

    def test_accepts_short_hex(self):
        assert tg.luminance("#fff") == pytest.approx(1.0)

    def test_works_without_the_hash(self):
        assert tg.luminance("ffffff") == pytest.approx(1.0)

    @pytest.mark.parametrize("value", ["", "#12", "#zzzzzz", None, "#1234567"])
    def test_unparseable_is_dark(self, value):
        assert tg.luminance(value) == 0.0

    def test_green_reads_brighter_than_blue(self):
        assert tg.luminance("#00ff00") > tg.luminance("#0000ff")


class TestTextColor:
    def test_picks_the_lightest_palette_entry_when_it_is_readable(self):
        assert tg.text_color(["#0a0a14", "#e8e0d0", "#1a2438"]) == "#e8e0d0"

    def test_an_all_dark_palette_falls_back_to_near_white(self):
        # jung-wisdom's real palette: its lightest entry is #5a4a3a, which
        # rendered the title dark brown on near-black.
        jung = ["#0a0a14", "#0e1a2a", "#1a2438", "#2a3854", "#5a4a3a"]
        assert tg.text_color(jung) == tg.FALLBACK_TEXT

    def test_empty_palette_falls_back(self):
        assert tg.text_color([]) == tg.FALLBACK_TEXT
        assert tg.text_color(None) == tg.FALLBACK_TEXT

    def test_ignores_non_string_entries(self):
        assert tg.text_color([None, 5, "#ffffff"]) == "#ffffff"

    def test_the_chosen_colour_reaches_the_render(self, tmp_path, monkeypatch):
        captured = {}
        monkeypatch.setattr(tg.subprocess, "run",
                            lambda argv, **kw: captured.setdefault("argv", argv))
        tg.render_thumbnail("T", "C", ["#0a0a14", "#5a4a3a"], tmp_path / "o.jpg")
        assert tg.FALLBACK_TEXT in captured["argv"]
