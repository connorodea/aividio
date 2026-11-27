"""Coverage for video_assemble's raw-ffmpeg builders + Pexels I/O (mocked)."""
from __future__ import annotations

import io
from pathlib import Path

import video_assemble as va


class TestRenderColorClip:
    def test_builds_lavfi_color_clip(self, mocker):
        ff = mocker.patch.object(va, "ff")
        va.render_color_clip("#0a0a14", 3.0, Path("out.mp4"))
        args = " ".join(str(a) for a in ff.call_args[0])
        assert "lavfi" in args
        assert "0a0a14" in args
        assert "libx264" in args


class TestRenderKenBurns:
    def test_builds_zoompan(self, mocker):
        ff = mocker.patch.object(va, "ff")
        va.render_ken_burns(Path("in.mp4"), 4.0, Path("out.mp4"), zoom_in=True)
        args = " ".join(str(a) for a in ff.call_args[0])
        assert "zoompan" in args
        assert "libx264" in args

    def test_supersamples_to_kill_jitter(self, mocker):
        # The anti-shake fix: zoompan must run on a SUPERSAMPLE×-larger canvas
        # (lanczos) so its integer pan steps are sub-pixel at output scale.
        ff = mocker.patch.object(va, "ff")
        va.render_ken_burns(Path("in.mp4"), 4.0, Path("out.mp4"), zoom_in=True)
        args = " ".join(str(a) for a in ff.call_args[0])
        assert f"scale={va.W * va.KB_SUPERSAMPLE}:{va.H * va.KB_SUPERSAMPLE}" in args
        assert "lanczos" in args
        assert va.KB_SUPERSAMPLE >= 4   # 2× still shook in measurement

    def test_zoom_out_branch(self, mocker):
        ff = mocker.patch.object(va, "ff")
        va.render_ken_burns(Path("in.mp4"), 4.0, Path("out.mp4"), zoom_in=False)
        assert ff.called


class TestRenderEndCardPng:
    def test_invokes_imagemagick(self, mocker):
        run = mocker.patch.object(va.subprocess, "run")
        va.render_end_card_png("Title", "Sub", ["#0a0a14", "#e8e0d0"], Path("ec.png"))
        cmd = run.call_args[0][0]
        assert va.MAGICK == cmd[0]
        assert "Title" in cmd


class TestPexelsSearch:
    def test_returns_hd_link(self, mocker):
        payload = b'{"videos": [{"video_files": [{"width": 1920, "quality": "hd", "link": "L"}]}]}'
        resp = io.BytesIO(payload)
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda *a: False
        mocker.patch.object(va.urllib.request, "urlopen", return_value=resp)
        assert va.pexels_search("forest", "api-key") == "L"

    def test_network_error_returns_none(self, mocker):
        mocker.patch.object(va.urllib.request, "urlopen", side_effect=OSError("boom"))
        assert va.pexels_search("forest", "api-key") is None

    def test_exclude_skips_used_clip(self, mocker):
        # two results; the first link is excluded → returns the second (variety).
        payload = (b'{"videos": ['
                   b'{"video_files": [{"width": 1920, "quality": "hd", "link": "A"}]},'
                   b'{"video_files": [{"width": 1920, "quality": "hd", "link": "B"}]}]}')
        resp = io.BytesIO(payload)
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda *a: False
        mocker.patch.object(va.urllib.request, "urlopen", return_value=resp)
        assert va.pexels_search("forest", "api-key", exclude={"A"}) == "B"


class TestFetchUrl:
    def test_streams_to_disk(self, mocker, tmp_path):
        resp = io.BytesIO(b"video-bytes")
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda *a: False
        mocker.patch.object(va.urllib.request, "urlopen", return_value=resp)
        dst = tmp_path / "clip.mp4"
        va.fetch_url("http://x/clip.mp4", dst)
        assert dst.read_bytes() == b"video-bytes"


class TestEndCardContrast:
    """The end card must be readable on an all-dark palette.

    Found in a real render: jung-wisdom's palette is entirely dark, its lightest
    entry being #5a4a3a, so `palette[-1]` put dark brown text on near-black.
    thumbnail_gen had the identical bug and fixed it with text_color(); this is
    the same defect in the other renderer.
    """

    JUNG_ALL_DARK = ["#0a0a14", "#0e1a2a", "#1a2438", "#2a3854", "#5a4a3a"]

    def _fill(self, mocker, palette):
        """The colour render_end_card_png hands ImageMagick for the title text."""
        captured = {}
        mocker.patch.object(va.subprocess, "run",
                            side_effect=lambda argv, **kw: captured.setdefault("argv", argv))
        va.render_end_card_png("Subscribe for more", "Jung Wisdom", palette,
                               Path("ec.png"))
        argv = captured["argv"]
        return argv[argv.index("-fill") + 1]

    def test_all_dark_palette_yields_readable_text(self, mocker):
        import thumbnail_gen as tg
        fill = self._fill(mocker, self.JUNG_ALL_DARK)
        assert tg.luminance(fill) >= tg.MIN_TEXT_LUMINANCE, (
            f"end-card text {fill} is unreadable on {self.JUNG_ALL_DARK[0]}")

    def test_a_palette_with_a_light_entry_stays_on_brand(self, mocker):
        # Contrast must not mean abandoning the locked palette when it has a
        # usable colour — that is the whole point of locking it.
        assert self._fill(mocker, ["#0a0a14", "#e8e0d0"]) == "#e8e0d0"

    def test_empty_palette_still_readable(self, mocker):
        import thumbnail_gen as tg
        assert tg.luminance(self._fill(mocker, [])) >= tg.MIN_TEXT_LUMINANCE
