"""Coverage for fetch_assets download orchestration (network + disk mocked)."""
from __future__ import annotations

import fetch_assets as fa


class TestDownloadOverlays:
    def test_downloads_one_per_category(self, mocker, tmp_path):
        video = {"id": 7, "video_files": [{"width": 1920, "quality": "hd", "link": "L"}]}
        mocker.patch.object(fa, "pexels_videos", return_value=[video])
        fetch = mocker.patch.object(fa, "fetch_url")
        fa.download_overlays("api-key", per_category=1, root=tmp_path)
        # one successful fetch per overlay category
        assert fetch.call_count == len(fa.OVERLAY_QUERIES)
        # links resolved from pick_best_file
        assert fetch.call_args[0][0] == "L"

    def test_skips_already_populated(self, mocker, tmp_path):
        # Pre-create the target dirs with enough files so it short-circuits.
        for cat in fa.OVERLAY_QUERIES:
            d = tmp_path / "assets" / "overlays" / cat
            d.mkdir(parents=True)
            (d / "existing.mp4").write_bytes(b"x")
        search = mocker.patch.object(fa, "pexels_videos")
        fa.download_overlays("api-key", per_category=1, root=tmp_path)
        search.assert_not_called()
