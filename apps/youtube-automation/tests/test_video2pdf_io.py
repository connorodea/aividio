"""Coverage for video2pdf transcript + scene-detection (mocked)."""
from __future__ import annotations

from types import SimpleNamespace

import video2pdf as v2p


class TestFetchTranscript:
    def test_normalizes_fetch_result(self, mocker):
        api_cls = mocker.patch("youtube_transcript_api.YouTubeTranscriptApi")
        api_cls.return_value.fetch.return_value = [
            {"start": 0, "duration": 2, "text": "hello"},
        ]
        out = v2p.fetch_transcript("vid12345678")
        assert out == [{"start": 0.0, "duration": 2.0, "text": "hello"}]

    def test_import_failure_returns_empty(self, mocker):
        # Simulate the library being unavailable.
        import builtins
        real_import = builtins.__import__

        def fake_import(name, *a, **k):
            if name.startswith("youtube_transcript_api"):
                raise ImportError("nope")
            return real_import(name, *a, **k)

        mocker.patch.object(builtins, "__import__", side_effect=fake_import)
        assert v2p.fetch_transcript("vid12345678") == []


class TestTranscriptForWindow:
    def test_filters_by_overlap(self):
        t = [
            {"start": 0.0, "duration": 2.0, "text": "in window"},
            {"start": 100.0, "duration": 2.0, "text": "out of window"},
        ]
        out = v2p.transcript_for_window(t, 0.0, 5.0)
        assert out == "in window"


class TestDetectSceneChanges:
    def test_parses_pts_times(self, mocker):
        stderr = (
            "[Parsed_showinfo] n:0 pts_time:1.500 something\n"
            "garbage line\n"
            "[Parsed_showinfo] n:1 pts_time:12.34 more\n"
        )
        mocker.patch.object(v2p.subprocess, "run",
                            return_value=SimpleNamespace(stderr=stderr, stdout=""))
        from pathlib import Path
        times = v2p.detect_scene_changes(Path("v.mp4"), threshold=0.3)
        assert times == [1.5, 12.34]

    def test_no_scene_changes(self, mocker):
        mocker.patch.object(v2p.subprocess, "run",
                            return_value=SimpleNamespace(stderr="nothing here", stdout=""))
        from pathlib import Path
        assert v2p.detect_scene_changes(Path("v.mp4"), 0.3) == []
