"""
Typed Schemas for `piq-audio-director` (`piq_audio_engine/schemas.py`)
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List


@dataclass
class FoleyCueEvent:
    timestamp_sec: float
    cue_type: str  # "banner_sub_drop", "dossier_stamp", "split_whoosh", "relay_click", "tape_click", "midroll_riser"
    duration_sec: float
    gain_db: float


@dataclass
class ChapterStemRecord:
    chapter_index: int
    score_mood: str
    duration_sec: float
    a1_dialogue_wav: str
    a2_score_wav: str
    a3_foley_wav: str
    mastered_mix_wav: str
    integrated_lufs: float
    true_peak_dbtp: float
    foley_cue_count: int
    midroll_riser_applied: bool


@dataclass
class AudioBroadcastAudit:
    passed: bool
    sample_rate: int
    channels: int
    episode_duration_sec: float
    integrated_lufs: float
    true_peak_dbtp: float
    zero_dropouts_over_1_8s: bool
    duration_lock_preserved: bool


@dataclass
class EpisodeAudioMixManifest:
    episode_slug: str
    master_episode_wav: str
    stems_root_dir: str
    chapters: List[ChapterStemRecord] = field(default_factory=list)
    audit: AudioBroadcastAudit = field(
        default_factory=lambda: AudioBroadcastAudit(True, 48000, 2, 0.0, -14.0, -1.5, True, True)
    )

    def to_dict(self) -> Dict:
        return asdict(self)

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return path
