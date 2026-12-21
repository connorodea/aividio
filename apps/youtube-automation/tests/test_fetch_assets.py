from __future__ import annotations

import io

import fetch_assets as fa


class TestPickBestFile:
    def test_picks_highest_width_hd_or_sd(self):
        video = {"video_files": [
            {"width": 640, "quality": "hd", "link": "small"},
            {"width": 1920, "quality": "hd", "link": "big"},
            {"width": 1280, "quality": "sd", "link": "mid"},
        ]}
        assert fa.pick_best_file(video) == "big"

    def test_ignores_below_1280(self):
        video = {"video_files": [{"width": 640, "quality": "hd", "link": "x"}]}
        assert fa.pick_best_file(video) is None

    def test_ignores_non_hd_sd_quality(self):
        video = {"video_files": [{"width": 1920, "quality": "uhd", "link": "x"}]}
        assert fa.pick_best_file(video) is None

    def test_empty(self):
        assert fa.pick_best_file({}) is None


class TestOverlayQueries:
    def test_has_expected_categories(self):
        assert "light_leak" in fa.OVERLAY_QUERIES
        assert all(isinstance(v, list) and v for v in fa.OVERLAY_QUERIES.values())


class TestPexelsVideos:
    def test_returns_videos_list(self, mocker):
        resp = io.BytesIO(b'{"videos": [{"id": 1}, {"id": 2}]}')
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda *a: False
        mocker.patch.object(fa.urllib.request, "urlopen", return_value=resp)
        out = fa.pexels_videos("forest", "api-key")
        assert out == [{"id": 1}, {"id": 2}]

    def test_empty_when_no_videos(self, mocker):
        resp = io.BytesIO(b'{}')
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda *a: False
        mocker.patch.object(fa.urllib.request, "urlopen", return_value=resp)
        assert fa.pexels_videos("x", "k") == []
