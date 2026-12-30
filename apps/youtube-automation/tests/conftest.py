"""Shared fixtures for the YoutubeAutomation test suite.

The repo is a set of top-level scripts (not an installed package), so we put the
repo root on sys.path and import modules by name.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def sample_channel() -> dict:
    """A channel config dict mirroring channels/jung-wisdom/config.yml's shape."""
    return {
        "channel": {"slug": "jung-wisdom", "name": "Jung Wisdom"},
        "format_spec_ref": "specs/_q15g2fEWOs.json",
        "content": {
            "target_duration_min": 35,
            "topic_themes": ["shadow work", "individuation", "synchronicity"],
        },
        "narration": {
            "voice_provider": "deepgram",
            "voice_id": "aura-orion-en",
            "wpm_target": 138,
            "pause_after_paragraph_ms": 800,
            "pause_after_sentence_ms": 250,
        },
        "visuals": {
            "avg_scene_length_s": 30,
            "palette_hex": ["#0a0a14", "#0e1a2a", "#1a2438", "#2a3854", "#5a4a3a"],
            "music_bed": {"mood": "ambient_contemplative"},
            "broll_query_seeds": ["misty forest dawn", "lone figure walking"],
        },
        "branding": {
            "end_card_text": "Subscribe for more reflections.",
            "end_card_ms": 8000,
        },
    }


@pytest.fixture
def sample_timing() -> dict:
    """A voiceovers/<slug>/<base>.timing.json shape."""
    return {
        "chapters": [
            {"index": 0, "title": "Intro", "start_s": 0.0, "duration_s": 90.0,
             "broll_cues": ["misty forest", "lone figure"]},
            {"index": 1, "title": "Body", "start_s": 90.8, "duration_s": 120.0,
             "broll_cues": ["moonlit ocean"]},
            {"index": "cta", "title": "CTA", "start_s": 211.6, "duration_s": 8.0,
             "broll_cues": []},
        ],
        "total_s": 219.6,
    }


@pytest.fixture
def sample_script() -> dict:
    """A scripts/<slug>/<base>.json shape (script_gen output)."""
    return {
        "title": "The Shadow and the Unlived Life",
        "description": "A meditation on the parts of ourselves we disown.",
        "tags": ["carl jung", "shadow work"],
        "duration_target_min": 35,
        "word_count_target": 4830,
        "chapters": [
            {"index": 0, "title": "Intro",
             "narration": "We begin in the dark. The shadow is what we refuse to see.",
             "broll_cues": ["misty forest"]},
            {"index": 1, "title": "Body",
             "narration": "To meet the shadow is to become whole.",
             "broll_cues": ["moonlit ocean"]},
        ],
        "cta": {"narration": "Thanks for watching.", "broll_cues": ["sunrise"]},
    }


@pytest.fixture
def sample_transcript() -> list[dict]:
    """A list of transcript segments as produced by fetch_transcript()."""
    return [
        {"start": 0.0, "duration": 2.0, "text": "Hello and welcome."},
        {"start": 2.0, "duration": 2.0, "text": "Today we talk about the shadow."},
        # 3s gap here (long pause / chapter beat)
        {"start": 7.0, "duration": 2.0, "text": "The shadow is the disowned self."},
        {"start": 9.0, "duration": 1.5, "text": "Carl Jung named it."},
    ]
