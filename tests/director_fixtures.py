"""Offline doubles for director tests: scripted LLM replies, a tone TTS with a known pace, a stock source that
draws its own pictures. No network, no API keys."""

import json
import math
import struct
import wave
from pathlib import Path

from PIL import Image

from video_studio.config import Settings
from video_studio.director.context import DirectorDeps
from video_studio.director.llm import DirectorConfig, ReplayChat
from video_studio.director.models import Candidate
from video_studio.providers.base import ProviderError

FIXTURES = Path(__file__).parent / "fixtures" / "director"
MODELS = {"writer": "w/m", "judge": "j/m", "vision": "v/m", "cheap": "c/m", "verify": "f/m", "orchestrator": "o/m"}


class ToneTTS:
    """Writes a 220 Hz tone lasting words / (base_wpm * speed) minutes, so the measured pace is base_wpm * speed."""

    name = "tone"

    def __init__(self, speed: float, base_wpm: float = 172.0, fail: bool = False) -> None:
        self.speed, self.base_wpm, self.fail = speed, base_wpm, fail

    def synthesize(self, text: str, out_path: Path) -> Path:
        if self.fail:
            raise ProviderError("tts sidecar timed out", retryable=True)
        seconds = len(text.split()) * 60 / (self.base_wpm * self.speed)
        rate = 22050
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(out_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            frames = b"".join(
                struct.pack("<h", int(8000 * math.sin(2 * math.pi * 220 * i / rate)))
                for i in range(int(rate * seconds))
            )
            w.writeframes(frames)
        return out_path


class FakeStock:
    """Every search returns n candidates (solid-colour thumbnails); fetch draws a 1080x1920 still."""

    name = "fake"

    def __init__(self) -> None:
        self.queries: list[tuple[str, str, str]] = []

    def search(
        self,
        query,
        kind,
        n,
        page,
        thumbs,
        exclude,
        subject="",
        avoid=None,
        rank="",
        per_page=20,
        *,
        canvas=(1080, 1920),
    ):
        self.queries.append((query, kind, subject))
        out = []
        for i in range(n):
            cid = f"fake-{abs(hash((query, kind, page, i))) % 10**8}"
            if cid in exclude:
                continue
            thumbs.mkdir(parents=True, exist_ok=True)
            thumb = thumbs / f"{cid}.jpg"
            Image.new("RGB", (32, 48), ((40 * i) % 255, 90, 160)).save(thumb)
            out.append(
                Candidate(
                    id=cid,
                    source="pexels_photo",
                    kind="image",
                    thumb=str(thumb),
                    url="https://x/y.jpg",
                    license="Pexels License",
                    page=f"https://pexels.example/{cid}",
                )
            )
        return out

    def fetch(self, candidate, dest_dir):
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{candidate.id}.jpg"
        # A textured picture: a slow zoom over a flat colour would (rightly) read as frozen.
        img = Image.radial_gradient("L").resize((1080, 1920)).convert("RGB")
        img.save(dest, quality=80)
        return dest


def settings(tmp: Path, **kw) -> Settings:
    return Settings(data_dir=tmp, pipeline="director", effects_dir=None, director_music="off", **kw)


def deps(replies: list[dict], tts_speed_bias: float = 1.0, fail_tts: bool = False, stock=None, cost: float = 0.001):
    chat = ReplayChat(replies, cost_per_call=cost)
    d = DirectorDeps(
        chat=chat,
        tts=lambda voice, speed: ToneTTS(speed * tts_speed_bias, fail=fail_tts),
        stock=stock if stock is not None else FakeStock(),
    )
    return d, chat


def config(**kw) -> DirectorConfig:
    return DirectorConfig(models=MODELS, **kw)


# --- a scripted 3-beat, ~10 s video -----------------------------------------------------------------------------

LINES = [
    ("b1", "Octopus arms can think on their own."),
    ("b2", "Two thirds of an octopus's neurons sit inside its eight arms."),
    ("b3", "So each arm is a small, clever mind."),
]


def critique(total: float, feedback: str = "") -> dict:
    return {
        "scores": {"clarity": total},
        "total": total,
        "problems": [] if total >= 7.5 else ["flat"],
        "feedback": feedback,
    }


def scripted(critic_totals=(8.0,), vision_relevance: float = 8.0, final_total: float = 8.0) -> list[dict]:
    """Replies for a full run. Add more critic totals to force script rewrites."""
    r = [
        {
            "step": "brief",
            "reply": {
                "audience": "curious adults",
                "goal": "know why octopuses are smart",
                "tone": "warm, curious",
                "length_s": 10,
                "key_message": "arms think",
            },
        },
        {
            "step": "angle",
            "reply": {
                "angle": "the arms think",
                "hooks": [
                    {"text": "Octopus arms can think on their own.", "on_screen": "Arms that think", "device": "fact"},
                    {"text": "What if your arm had a brain?", "on_screen": "Brainy arms", "device": "question"},
                    {"text": "Eight arms, eight minds.", "on_screen": "8 minds", "device": "image"},
                ],
            },
        },
        {
            "step": "angle:judge",
            "reply": {
                "hooks": [
                    {"index": 0, "scores": {"stop": 8}, "total": 8.0, "note": "clear"},
                    {"index": 1, "scores": {"stop": 7}, "total": 7.0, "note": "ok"},
                    {"index": 2, "scores": {"stop": 6}, "total": 6.0, "note": "vague"},
                ],
                "chosen": 0,
                "feedback": "",
            },
        },
        {
            "step": "outline",
            "reply": {
                "beats": [
                    {"id": "b1", "role": "hook", "purpose": "hook", "start_s": 0, "duration_s": 3.0},
                    {"id": "b2", "role": "point", "purpose": "neurons in arms", "start_s": 3, "duration_s": 4.0},
                    {"id": "b3", "role": "close", "purpose": "land it", "start_s": 7, "duration_s": 3.0},
                ]
            },
        },
        {"step": "outline:judge", "reply": critique(8.0)},
    ]
    script = {"title": "Arms That Think", "lines": [{"beat": b, "text": t, "say": "", "claims": []} for b, t in LINES]}
    for i, total in enumerate(critic_totals):
        r.append({"step": "script" if i == 0 else "script:rewrite", "reply": script})
        r.append({"step": "critic", "reply": critique(total, "make the middle line punchier")})
    r += [
        {"step": "verify:facts", "reply": {"lines": [{"index": i, "verdict": "ok", "reason": ""} for i in range(3)]}},
        {
            "step": "shots",
            "reply": {
                "style": {
                    "look": "natural underwater",
                    "palette": "teal",
                    "lighting": "soft",
                    "lens": "macro",
                    "avoid": ["text"],
                },
                "shots": [
                    {
                        "id": f"s{i + 1}",
                        "beat": b,
                        "line": i,
                        "intent": f"octopus shot {i}",
                        "source": "stock_photo",
                        "subject": "octopus",
                        "query": f"octopus view {i}",
                        "camera": "push in",
                        "on_screen": "2/3 in arms" if i == 1 else "",
                    }
                    for i, (b, _) in enumerate(LINES)
                ],
            },
        },
        {"step": "shots:judge", "reply": critique(8.0)},
    ]
    for i in range(3):
        r.append(
            {
                "step": f"vision:s{i + 1}:1",
                "reply": {
                    "candidates": [
                        {
                            "index": k,
                            "relevance": vision_relevance - k,
                            "quality": 8,
                            "text_in_image": False,
                            "style": 7,
                            "note": "",
                        }
                        for k in range(3)
                    ],
                    "better_query": "octopus closeup",
                    "better_prompt": "",
                },
            }
        )
    r.append(
        {
            "step": "final_qa",
            "reply": {
                "frames": [
                    {"index": k, "visual": 8, "caption_legible": True, "matches_narration": 8, "note": ""}
                    for k in range(3)
                ],
                "total": final_total,
                "problems": [],
            },
        }
    )
    return r


def load_recorded(name: str) -> list[dict]:
    path = FIXTURES / name / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
