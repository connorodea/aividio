from __future__ import annotations

from types import SimpleNamespace

import pytest

import video2pdf as v2p


class TestHhmmss:
    @pytest.mark.parametrize("secs,expected", [
        (0, "00:00:00"),
        (5, "00:00:05"),
        (65, "00:01:05"),
        (3661, "01:01:01"),
        (59.6, "00:01:00"),   # rounds up across the minute
        (125.4, "00:02:05"),
    ])
    def test_formats(self, secs, expected):
        assert v2p.hhmmss(secs) == expected


class TestExtractVideoId:
    @pytest.mark.parametrize("url,expected", [
        ("https://www.youtube.com/watch?v=_q15g2fEWOs", "_q15g2fEWOs"),
        ("https://youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/ABCDEFGHIJK", "ABCDEFGHIJK"),
        ("https://youtube.com/watch?v=_q15g2fEWOs&t=10s", "_q15g2fEWOs"),
    ])
    def test_valid(self, url, expected):
        assert v2p.extract_video_id(url) == expected

    def test_invalid_raises(self):
        with pytest.raises(SystemExit):
            v2p.extract_video_id("https://example.com/not-a-video")


class TestNormalizeSegments:
    def test_dicts(self):
        raw = [{"start": "1.5", "duration": "2", "text": "hi"}]
        out = v2p._normalize_segments(raw)
        assert out == [{"start": 1.5, "duration": 2.0, "text": "hi"}]

    def test_objects(self):
        raw = [SimpleNamespace(start=3, duration=1.0, text="yo")]
        out = v2p._normalize_segments(raw)
        assert out == [{"start": 3.0, "duration": 1.0, "text": "yo"}]

    def test_missing_fields_default(self):
        out = v2p._normalize_segments([{"text": "only text"}])
        assert out == [{"start": 0.0, "duration": 0.0, "text": "only text"}]


class TestFetchMetadata:
    def test_parses_yt_dlp_json(self, mocker):
        info = {
            "id": "abc", "title": "T", "uploader": "U", "channel_url": "http://c",
            "duration": 123.0, "upload_date": "20260101", "view_count": 10,
            "like_count": 3, "description": "  desc ", "tags": ["a"],
            "categories": ["Education"], "thumbnail": "http://t", "fps": 30,
        }
        import json as _json
        mocker.patch.object(v2p, "run", return_value=SimpleNamespace(stdout=_json.dumps(info)))
        meta = v2p.fetch_metadata("https://youtu.be/abcdefghijk")
        assert meta.id == "abc"
        assert meta.duration == 123.0
        assert meta.description == "desc"   # stripped
        assert meta.tags == ["a"]
        assert meta.fps == 30.0

    def test_missing_optionals_default(self, mocker):
        mocker.patch.object(v2p, "run", return_value=SimpleNamespace(stdout="{}"))
        meta = v2p.fetch_metadata("https://youtu.be/abcdefghijk")
        assert meta.view_count == 0
        assert meta.like_count is None
        assert meta.fps is None
        assert meta.tags == []
