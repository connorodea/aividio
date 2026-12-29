"""Coverage for the non-dummy (Pexels) B-roll path in render_broll_segments."""
from __future__ import annotations

import video_assemble as va


class TestNonDummyBroll:
    def test_pexels_fetch_then_kenburns(self, mocker, tmp_path, sample_timing, sample_channel):
        mocker.patch.object(va, "pexels_search", return_value="http://clip.mp4")
        # fetch_url "downloads" by creating the cache file -> cached.exists() -> Ken Burns
        mocker.patch.object(va, "fetch_url", side_effect=lambda url, dst: dst.write_bytes(b"x"))
        kb = mocker.patch.object(va, "render_ken_burns")
        cc = mocker.patch.object(va, "render_color_clip")
        palette = sample_channel["visuals"]["palette_hex"]
        cache = tmp_path / "cache"
        cache.mkdir()
        segs = va.render_broll_segments(
            sample_timing, palette, scene_len=30.0, narration_dur=219.6,
            cache_dir=cache, workdir=tmp_path, dummy_broll=False, pexels_key="k",
        )
        assert len(segs) == 8
        assert kb.called           # cached clip present -> Ken Burns rendering
        assert not cc.called       # no palette fallback needed

    def test_pexels_miss_falls_back_to_color(self, mocker, tmp_path, sample_timing, sample_channel):
        mocker.patch.object(va, "pexels_search", return_value=None)  # nothing found
        fetch = mocker.patch.object(va, "fetch_url")
        kb = mocker.patch.object(va, "render_ken_burns")
        cc = mocker.patch.object(va, "render_color_clip")
        palette = sample_channel["visuals"]["palette_hex"]
        cache = tmp_path / "cache"
        cache.mkdir()
        va.render_broll_segments(
            sample_timing, palette, 30.0, 219.6, cache, tmp_path,
            dummy_broll=False, pexels_key="k",
        )
        fetch.assert_not_called()  # no URL -> no download
        assert cc.called           # palette fallback used
        assert not kb.called
