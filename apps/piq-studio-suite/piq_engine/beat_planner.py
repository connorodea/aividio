from __future__ import annotations
"""
PIQ Mandatory Chapter Beat Planner
Enforces audio-driven dynamic clip budgeting (zero frozen tails) + ROI 1 `sponsor_lower_third`
and ROI 4 final-20s `end_screen_funnel` scheduling.
"""
import math
from dataclasses import dataclass
from typing import List


@dataclass
class VisualBeat:
    beat_index: int
    start_sec: float
    end_sec: float
    duration_sec: float
    template_type: str
    description: str


class BeatPlanner:
    @staticmethod
    def calculate_clip_budget(chapter_audio_dur: float) -> tuple[int, float]:
        """Calculates dynamic clip budget to guarantee continuous motion (no frozen tails)."""
        num_cuts = max(6, math.ceil(chapter_audio_dur / 5.0))
        cut_dur = chapter_audio_dur / float(num_cuts)
        return num_cuts, cut_dur

    @classmethod
    def plan_chapter_beats(
        cls,
        chapter_index: int,
        chapter_audio_dur: float,
        is_sponsor_slot: bool = False,
        is_final_chapter: bool = False,
    ) -> List[VisualBeat]:
        num_cuts, cut_dur = cls.calculate_clip_budget(chapter_audio_dur)
        beats = []

        if is_sponsor_slot:
            curr_t = 0.0
            for i in range(num_cuts):
                is_last = i == (num_cuts - 1)
                t_end = chapter_audio_dur if is_last else (curr_t + cut_dur)
                beats.append(
                    VisualBeat(
                        i + 1,
                        curr_t,
                        t_end,
                        t_end - curr_t,
                        "sponsor_lower_third",
                        f"Sponsor Beat {i + 1} (Branded Lower Third)",
                    )
                )
                curr_t = t_end
            return beats

        b1_end = min(3.8, cut_dur)
        beats.append(VisualBeat(1, 0.0, b1_end, b1_end, "chapter_banner", f"Chapter {chapter_index:02d} Title Wipe"))

        b2_start = b1_end
        b2_end = min(b2_start + cut_dur * 1.5, chapter_audio_dur * 0.35)
        beats.append(VisualBeat(2, b2_start, b2_end, b2_end - b2_start, "pip_dossier_stamp", "Framed PiP + Word-Lit Dossier"))

        templates = ["lower_left_sweep", "split_screen_5050", "progressive_cards", "source_badge"]
        curr_time = b2_end
        remaining_cuts = num_cuts - 2
        end_screen_start = max(b2_end, chapter_audio_dur - 20.0) if is_final_chapter else (chapter_audio_dur + 1.0)

        for i in range(remaining_cuts):
            idx = i + 3
            is_last = i == (remaining_cuts - 1)
            t_end = chapter_audio_dur if is_last else curr_time + cut_dur
            tpl = "end_screen_funnel" if (is_final_chapter and curr_time >= end_screen_start - 0.5) else templates[i % len(templates)]
            beats.append(VisualBeat(idx, curr_time, t_end, t_end - curr_time, tpl, f"Dynamic Beat {idx} ({tpl})"))
            curr_time = t_end

        return beats
