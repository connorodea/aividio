"""Voice, timing, bind and validate stages of the character explainer pipeline (VS-14-005).

Unit tests use an offline deterministic sine-wave synthesizer and injectable aligners. The integration test uses real
``espeak-ng`` synthesis and real audio measurement (and real cached ``faster-whisper`` when available) on a
two-character fixture (``bobbin`` and ``stilt``) through the real ``video-studio anim`` CLI.
"""

from __future__ import annotations

import copy
import json
import math
import shutil
import struct
import wave
from pathlib import Path

import pytest
from PIL import Image

from tests.test_anim_contracts import EPISODE_SCHEMA, VERIFY_KIT, schema_errors
from video_studio import cli
from video_studio.align import Word
from video_studio.anim.bind import BindError, bind_episode
from video_studio.anim.contracts import (
    FORMAT,
    Approval,
    BackgroundManifest,
    Cast,
    DialogueScript,
    Episode,
    FileRef,
    Rights,
    ShotLimits,
    TimedWord,
    Timing,
    VoiceManifest,
    episode_problems,
)
from video_studio.anim.rig import RIGS_DIR, sha256_file
from video_studio.anim.shot import build_shot_plan
from video_studio.anim.timing import (
    EnvelopeAligner,
    TimingError,
    _whisper_available,
    measure_timing,
    word_mouth_shapes,
    words_to_visemes,
)
from video_studio.anim.validate import ValidateError, validate_episode
from video_studio.anim.voice import VoiceError, VoiceSpec, resolve_character_voices, synthesize_voice
from video_studio.audio import wav_duration_ms

ESPEAK = shutil.which("espeak-ng")
needs_espeak = pytest.mark.skipif(ESPEAK is None, reason="espeak-ng not on PATH")


# --- offline synthetic WAV helper & fake TTS / aligner ------------------------------------------------------------


def _write_tone_wav(path: Path, duration_ms: int, *, freq_hz: float = 220.0, sample_rate: int = 22050) -> Path:
    """Write a real mono 16-bit PCM WAV with a voiced burst in the middle so audible bounds are measurable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, round(sample_rate * duration_ms / 1000))
    lead = min(n_frames // 10, int(sample_rate * 0.05))
    tail = min(n_frames // 10, int(sample_rate * 0.05))
    samples = bytearray()
    for i in range(n_frames):
        if lead <= i < n_frames - tail:
            val = int(12000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        else:
            val = 0
        samples.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(bytes(samples))
    return path


class _ToneTTS:
    """Deterministic offline TTS adapter: duration scales with word count and frequency depends on voice."""

    name = "tone"

    def __init__(self, voice_id: str, calls: list[tuple[str, str]], *, ms_per_word: int = 240) -> None:
        self.voice_id = voice_id
        self.calls = calls
        self.ms_per_word = ms_per_word

    def synthesize(self, text: str, out_path: Path) -> Path:
        self.calls.append((self.voice_id, text))
        word_count = max(1, len(text.split()))
        freq = 180.0 + (sum(ord(ch) for ch in self.voice_id) % 240)
        return _write_tone_wav(out_path, word_count * self.ms_per_word, freq_hz=freq)


def _tone_factory(calls: list[tuple[str, str]], *, usd_per_1k: float = 0.0, provider: str = "espeak"):
    def build(voice_profile_id: str, emotion: str, language: str) -> VoiceSpec:
        return VoiceSpec(
            provider=provider,
            provider_model=voice_profile_id,
            tts=_ToneTTS(voice_profile_id, calls),
            usd_per_1k_chars=usd_per_1k,
        )

    return build


# --- two-character fixture (bobbin + stilt) -----------------------------------------------------------------------


def _two_char_cast(*, shared_voice: bool = False) -> Cast:
    v1 = "bobbin_voice_tbd"
    v2 = v1 if shared_voice else "stilt_voice_tbd"
    return Cast.model_validate(
        {
            "show_id": "demo_show",
            "characters": [
                {
                    "id": "bobbin",
                    "name": "Bobbin",
                    "stands_for": "the warm copper kettle",
                    "personality": "brisk and matter-of-fact",
                    "design": "Round blue teapot-like figure with short arms and wide eyes.",
                    "voice_profile_id": v1,
                    "is_new": True,
                },
                {
                    "id": "stilt",
                    "name": "Stilt",
                    "stands_for": "the cool room air",
                    "personality": "tall and curious",
                    "design": "Tall pale green vertical figure with long legs and expressive brows.",
                    "voice_profile_id": v2,
                    "is_new": True,
                },
            ],
            "locations": [
                {
                    "id": "kitchen",
                    "description": "A clean bright kitchen counter with a soft blue wall behind it.",
                    "is_new": True,
                }
            ],
        }
    )


def _two_char_script() -> DialogueScript:
    return DialogueScript.model_validate(
        {
            "title": "Warm Tea Meets Cool Air",
            "word_count": 21,
            "scenes": [
                {
                    "id": "sc1",
                    "location_id": "kitchen",
                    "purpose": "Bobbin explains heat flow to Stilt",
                    "lines": [
                        {
                            "line_id": "l1",
                            "speaker_id": "bobbin",
                            "text": "Heat always moves from hot objects into cooler air.",
                            "emotion": "neutral",
                            "claims": [],
                        },
                        {
                            "line_id": "l2",
                            "speaker_id": "stilt",
                            "text": "Wait, so your warm tea is heating up my room?",
                            "emotion": "surprised",
                            "claims": [],
                        },
                    ],
                },
                {
                    "id": "sc2",
                    "location_id": "kitchen",
                    "purpose": "Bobbin confirms equilibrium",
                    "lines": [
                        {
                            "line_id": "l3",
                            "speaker_id": "bobbin",
                            "text": "Exactly right, until we match.",
                            "emotion": "joyful",
                            "claims": [],
                        }
                    ],
                },
            ],
        }
    )


def _two_char_draft(
    *,
    fps: int = 24,
    shot1_dur: int = 400,
    shot2_dur: int = 350,
    l1_frames: tuple[int, int] = (20, 150),
    l2_frames: tuple[int, int] = (190, 180),
    l3_frames: tuple[int, int] = (420, 200),
    extra_actions: list[dict] | None = None,
) -> Episode:
    draft_rights = {"basis": "original", "record_id": "draft_not_recorded", "human_checked": False}
    shot1_actions = [
        {"actor_id": "bobbin", "primitive": "idle", "start_frame": 0, "duration_frames": shot1_dur},
        {"actor_id": "bobbin", "primitive": "talk", "start_frame": l1_frames[0], "duration_frames": l1_frames[1]},
        {"actor_id": "stilt", "primitive": "talk", "start_frame": l2_frames[0], "duration_frames": l2_frames[1]},
        {
            "actor_id": "bobbin",
            "primitive": "point",
            "start_frame": l1_frames[0],
            "duration_frames": l1_frames[1],
            "params": {"at": "stilt"},
        },
        {"actor_id": "stilt", "primitive": "blink", "start_frame": 10, "duration_frames": 8},
    ]
    if extra_actions:
        shot1_actions.extend(extra_actions)
    return Episode.model_validate(
        {
            "schema_version": "1.0.0",
            "show_id": "demo_show",
            "episode_id": "ep_warm_tea",
            "version": 1,
            "status": "draft",
            "format": "short",
            "title": "Warm Tea Meets Cool Air",
            "language": "en",
            "fps": fps,
            "canvas": {"width": 1920, "height": 1080},
            "duration_frames": shot1_dur + shot2_dur,
            "show_bible_version": "v1",
            "assets": [
                {
                    "id": "bobbin_rig",
                    "kind": "rig",
                    "storage_ref": "asset://demo_show/bobbin_rig/draft",
                    "content_hash_sha256": None,
                    "rights": draft_rights,
                },
                {
                    "id": "stilt_rig",
                    "kind": "rig",
                    "storage_ref": "asset://demo_show/stilt_rig/draft",
                    "content_hash_sha256": None,
                    "rights": draft_rights,
                },
                {
                    "id": "kitchen_bg",
                    "kind": "background",
                    "storage_ref": "asset://demo_show/kitchen_bg/draft",
                    "content_hash_sha256": None,
                    "rights": draft_rights,
                },
            ],
            "characters": [
                {
                    "id": "bobbin",
                    "name": "Bobbin",
                    "rig_asset_id": "bobbin_rig",
                    "voice_profile_id": "bobbin_voice_tbd",
                },
                {
                    "id": "stilt",
                    "name": "Stilt",
                    "rig_asset_id": "stilt_rig",
                    "voice_profile_id": "stilt_voice_tbd",
                },
            ],
            "shots": [
                {
                    "shot_id": "shot_01",
                    "start_frame": 0,
                    "duration_frames": shot1_dur,
                    "background_asset_id": "kitchen_bg",
                    "camera": {"shot_type": "wide", "zoom_start": 1.0, "zoom_end": 1.05},
                    "characters_present": ["bobbin", "stilt"],
                    "actions": shot1_actions,
                    "dialogue": [
                        {
                            "line_id": "l1",
                            "speaker_id": "bobbin",
                            "text": "Heat always moves from hot objects into cooler air.",
                            "start_frame": l1_frames[0],
                            "duration_frames": l1_frames[1],
                            "emotion": "neutral",
                            "audio_ref": None,
                        },
                        {
                            "line_id": "l2",
                            "speaker_id": "stilt",
                            "text": "Wait, so your warm tea is heating up my room?",
                            "start_frame": l2_frames[0],
                            "duration_frames": l2_frames[1],
                            "emotion": "surprised",
                            "audio_ref": None,
                        },
                    ],
                    "sounds": [],
                    "story_purpose": "Introduce heat flow between Bobbin and Stilt",
                },
                {
                    "shot_id": "shot_02",
                    "start_frame": shot1_dur,
                    "duration_frames": shot2_dur,
                    "background_asset_id": "kitchen_bg",
                    "camera": {"shot_type": "medium", "zoom_start": 1.0, "zoom_end": 1.0},
                    "characters_present": ["bobbin", "stilt"],
                    "actions": [
                        {
                            "actor_id": "bobbin",
                            "primitive": "talk",
                            "start_frame": l3_frames[0],
                            "duration_frames": l3_frames[1],
                        }
                    ],
                    "dialogue": [
                        {
                            "line_id": "l3",
                            "speaker_id": "bobbin",
                            "text": "Exactly right, until we match.",
                            "start_frame": l3_frames[0],
                            "duration_frames": l3_frames[1],
                            "emotion": "joyful",
                            "audio_ref": None,
                        }
                    ],
                    "sounds": [],
                    "story_purpose": "Confirm thermal equilibrium",
                },
            ],
            "publication": {
                "description": "",
                "audience": "review_required",
                "disclosure_review": "pending",
                "human_release_approved": False,
            },
        }
    )


def _install_rigs_and_bg(job_dir: Path, *, approve: bool = False) -> dict[str, str]:
    """Copy real bundled bobbin & stilt rigs and create a real PNG background under ``job_dir``."""
    hashes: dict[str, str] = {}
    for char_id in ("bobbin", "stilt"):
        src = RIGS_DIR / char_id
        dst = job_dir / "rigs" / char_id
        shutil.copytree(src, dst)
        rig_json_sha = sha256_file(dst / "rig.json")
        hashes[f"rig_{char_id}"] = rig_json_sha
        if approve:
            approvals = job_dir / "approvals"
            approvals.mkdir(parents=True, exist_ok=True)
            app = Approval(
                gate="rig_build",
                decision="approved",
                reviewer_id="connor",
                subject_sha256=rig_json_sha,
                decided_at="2026-12-12T15:00:00Z",
            )
            (approvals / f"rig_{char_id}.json").write_text(json.dumps(app.to_contract(), indent=2), encoding="utf-8")

    bg_dir = job_dir / "backgrounds" / "kitchen"
    bg_dir.mkdir(parents=True, exist_ok=True)
    img_path = bg_dir / "background.png"
    Image.new("RGB", (640, 480), (223, 233, 239)).save(img_path, format="PNG")
    img_sha = sha256_file(img_path)
    bg_manifest = BackgroundManifest(
        location_id="kitchen",
        image=FileRef(path="background.png", sha256=img_sha),
        width=640,
        height=480,
        provider="procedural",
        rights=Rights(basis="original", record_id="bg-kitchen-v1", human_checked=False),
    )
    bg_json = bg_dir / "background.json"
    bg_json.write_text(json.dumps(bg_manifest.to_contract(), indent=2), encoding="utf-8")
    bg_json_sha = sha256_file(bg_json)
    hashes["bg_kitchen"] = bg_json_sha
    if approve:
        approvals = job_dir / "approvals"
        approvals.mkdir(parents=True, exist_ok=True)
        app = Approval(
            gate="background_build",
            decision="approved",
            reviewer_id="connor",
            subject_sha256=bg_json_sha,
            decided_at="2026-12-12T15:00:00Z",
        )
        (approvals / "background_kitchen.json").write_text(json.dumps(app.to_contract(), indent=2), encoding="utf-8")
    return hashes


# --- voice stage tests --------------------------------------------------------------------------------------------


def test_voice_produces_one_wav_per_line_with_distinct_character_voices(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    manifest = synthesize_voice(
        _two_char_script(),
        _two_char_cast(),
        tmp_path,
        provider="espeak",
        tts_factory=_tone_factory(calls),
    )
    assert schema_errors("voice_manifest", manifest.to_contract()) == []
    assert [line.line_id for line in manifest.lines] == ["l1", "l2", "l3"]
    assert len(calls) == 3

    # Distinct voice per character; same character keeps its own voice across lines.
    by_speaker = {line.speaker_id: line.voice_profile_id for line in manifest.lines}
    assert by_speaker["bobbin"] != by_speaker["stilt"]
    assert manifest.lines[0].voice_profile_id == manifest.lines[2].voice_profile_id

    for line in manifest.lines:
        wav_path = tmp_path / line.wav.path
        assert wav_path.is_file()
        assert sha256_file(wav_path) == line.wav.sha256
        assert line.duration_ms == wav_duration_ms(wav_path)


def test_voice_refuses_shared_voice_profile_id_in_episode(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    with pytest.raises(VoiceError, match="share voice_profile_id"):
        synthesize_voice(
            _two_char_script(),
            _two_char_cast(shared_voice=True),
            tmp_path,
            provider="espeak",
            tts_factory=_tone_factory(calls),
        )
    assert calls == []

    # Case-insensitive collision with explicit voices is also refused.
    explicit = _two_char_cast().model_copy(
        update={
            "characters": [
                _two_char_cast().characters[0].model_copy(update={"voice_profile_id": "af_heart"}),
                _two_char_cast().characters[1].model_copy(update={"voice_profile_id": "AF_HEART"}),
            ]
        }
    )
    with pytest.raises(VoiceError, match="share voice_profile_id"):
        resolve_character_voices(explicit, provider="espeak")


def test_voice_editing_one_line_respeaks_that_line_only(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    cast = _two_char_cast()
    script = _two_char_script()
    synthesize_voice(script, cast, tmp_path, provider="espeak", tts_factory=_tone_factory(calls))
    assert len(calls) == 3

    # Re-run unchanged -> 0 new calls.
    synthesize_voice(script, cast, tmp_path, provider="espeak", tts_factory=_tone_factory(calls))
    assert len(calls) == 3

    # Edit only l2 -> only l2 is re-synthesized.
    edited = copy.deepcopy(script.to_contract())
    edited["scenes"][0]["lines"][1]["text"] = "Wait, really? Your tea warms the whole room?"
    edited_script = DialogueScript.model_validate(edited)
    synthesize_voice(edited_script, cast, tmp_path, provider="espeak", tts_factory=_tone_factory(calls))
    assert len(calls) == 4
    assert calls[-1][1] == "Wait, really? Your tea warms the whole room?"


def test_voice_enforces_budget_before_paid_synthesis(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    with pytest.raises(VoiceError, match="exceeds budget_usd"):
        synthesize_voice(
            _two_char_script(),
            _two_char_cast(),
            tmp_path,
            provider="deepgram",
            budget_usd=0.0,
            tts_factory=_tone_factory(calls, usd_per_1k=0.50, provider="deepgram"),
        )
    assert calls == []


# --- timing & lip-sync tests --------------------------------------------------------------------------------------


def test_word_mouth_shapes_and_visemes_stay_strictly_inside_line_window() -> None:
    assert word_mouth_shapes("pop")[0] == "A"
    assert "G" in word_mouth_shapes("five")
    assert "H" in word_mouth_shapes("lamp")
    assert "F" in word_mouth_shapes("moon")

    words = [TimedWord(word="Heat", start_ms=100, end_ms=420), TimedWord(word="moves", start_ms=600, end_ms=950)]
    cues = words_to_visemes(words, line_start_frame=10, line_duration_frames=24, fps=24)
    assert cues
    frames = [c.frame for c in cues]
    assert frames == sorted(set(frames))
    assert all(10 <= c.frame < 34 for c in cues)
    assert cues[0].shape == "X"  # leading silence before 100 ms
    assert all(cues[i].shape != cues[i - 1].shape for i in range(1, len(cues)))


def test_no_model_written_frame_survives_timing(tmp_path: Path) -> None:
    """Two drafts with completely different model-written frames yield byte-identical timing and episode frames."""
    calls: list[tuple[str, str]] = []
    voice = synthesize_voice(
        _two_char_script(),
        _two_char_cast(),
        tmp_path,
        provider="espeak",
        tts_factory=_tone_factory(calls),
    )

    draft_a = _two_char_draft(
        fps=24,
        shot1_dur=400,
        shot2_dur=350,
        l1_frames=(20, 150),
        l2_frames=(190, 180),
        l3_frames=(420, 200),
    )
    draft_b = _two_char_draft(
        fps=24,
        shot1_dur=1200,
        shot2_dur=900,
        l1_frames=(77, 333),
        l2_frames=(500, 444),
        l3_frames=(1300, 666),
    )

    timing_a, timed_a = measure_timing(draft_a, voice, tmp_path, fps=24, aligner=EnvelopeAligner())
    timing_b, timed_b = measure_timing(draft_b, voice, tmp_path, fps=24, aligner=EnvelopeAligner())

    assert schema_errors("timing", timing_a.to_contract()) == []
    assert timing_a.to_contract() == timing_b.to_contract()
    assert timed_a.to_contract() == timed_b.to_contract()

    # Every line's duration_frames equals ceil(measured_wav_ms * fps / 1000).
    for vline, tline in zip(voice.lines, timing_a.lines, strict=True):
        measured_ms = wav_duration_ms(tmp_path / vline.wav.path)
        assert tline.duration_frames == math.ceil(measured_ms * 24 / 1000)

    # None of the bogus draft numbers survived.
    assert timed_a.shots[0].duration_frames not in (400, 1200)
    assert timed_a.shots[1].duration_frames not in (350, 900)
    assert timed_a.shots[0].dialogue[0].start_frame == 0
    assert timed_a.shots[0].dialogue[0].duration_frames not in (150, 333)
    assert episode_problems(timed_a) == []
    VERIFY_KIT.verify_json_schema(EPISODE_SCHEMA, timed_a.to_contract())
    VERIFY_KIT.verify_episode_references(timed_a.to_contract())


def test_timing_uses_whisper_aligner_word_times_and_reference_spellings(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    voice = synthesize_voice(
        _two_char_script(),
        _two_char_cast(),
        tmp_path,
        provider="espeak",
        tts_factory=_tone_factory(calls),
    )

    aligner_calls: list[tuple[Path, str | None]] = []

    class FakeWhisperAligner:
        def words(self, wav_path, language="en", initial_prompt=None):
            aligner_calls.append((Path(wav_path), initial_prompt))
            tokens = (initial_prompt or "hello").split()
            step = 150
            return [Word(tok.lower().strip(".,?"), i * step + 20, (i + 1) * step) for i, tok in enumerate(tokens)]

    timing, timed = measure_timing(_two_char_draft(), voice, tmp_path, fps=24, aligner=FakeWhisperAligner())
    assert len(aligner_calls) == 3
    assert timing.lines[0].words[0].word == "Heat"  # reference spelling preserved via align.match_reference
    assert timing.lines[0].words[0].start_ms == 20
    assert timing.lines[0].visemes
    assert timed.shots[0].dialogue[0].start_frame == timing.lines[0].start_frame


def test_timing_refuses_tampered_wav_and_strict_duration_out_of_bounds(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    voice = synthesize_voice(
        _two_char_script(),
        _two_char_cast(),
        tmp_path,
        provider="espeak",
        tts_factory=_tone_factory(calls),
    )
    with pytest.raises(TimingError, match="outside format.duration_s"):
        measure_timing(
            _two_char_draft(),
            voice,
            tmp_path,
            fps=24,
            aligner=EnvelopeAligner(),
            enforce_format_duration=True,
        )

    # Tamper with WAV on disk -> sha256 mismatch refused.
    wav_path = tmp_path / voice.lines[0].wav.path
    wav_path.write_bytes(wav_path.read_bytes() + b"\x00\x00")
    with pytest.raises(TimingError, match="sha256 mismatch"):
        measure_timing(_two_char_draft(), voice, tmp_path, fps=24, aligner=EnvelopeAligner())


def test_timing_refuses_padded_last_shot_exceeding_shot_frame_limit(tmp_path: Path) -> None:
    """P2-3 regression: padding the last shot to MIN_EPISODE_FRAMES must re-check max_shot_frames."""
    calls: list[tuple[str, str]] = []
    short_script = DialogueScript.model_validate(
        {
            "title": "Short Beat",
            "word_count": 1,
            "scenes": [
                {
                    "id": "sc1",
                    "location_id": "kitchen",
                    "purpose": "Single short line",
                    "lines": [
                        {
                            "line_id": "l1",
                            "speaker_id": "bobbin",
                            "text": "Hi.",
                            "emotion": "neutral",
                            "claims": [],
                        }
                    ],
                },
                {
                    "id": "sc2",
                    "location_id": "kitchen",
                    "purpose": "Silent ending beat",
                    "lines": [],
                },
            ],
        }
    )
    voice = synthesize_voice(
        short_script,
        _two_char_cast(),
        tmp_path,
        provider="espeak",
        tts_factory=_tone_factory(calls),
    )
    single_shot_doc = _two_char_draft().to_contract()
    single_shot_doc["shots"] = [
        {
            **single_shot_doc["shots"][0],
            "start_frame": 0,
            "duration_frames": 40,
            "dialogue": [
                {
                    **single_shot_doc["shots"][0]["dialogue"][0],
                    "text": "Hi.",
                    "start_frame": 0,
                    "duration_frames": 20,
                }
            ],
            "actions": [
                {"actor_id": "bobbin", "primitive": "talk", "start_frame": 0, "duration_frames": 20},
            ],
        }
    ]
    single_shot_doc["duration_frames"] = 40
    tight_fmt = FORMAT.model_copy(
        update={"shots": ShotLimits(count=FORMAT.shots.count, max_duration_s=1)}
    )  # 24 frames max at 24 fps, whereas MIN_EPISODE_FRAMES is 30.
    with pytest.raises(TimingError, match="padded to 30 frames"):
        measure_timing(
            Episode.model_validate(single_shot_doc),
            voice,
            tmp_path,
            fps=24,
            aligner=EnvelopeAligner(),
            fmt=tight_fmt,
        )


# --- bind & validate tests ----------------------------------------------------------------------------------------


def _build_bound_fixture(tmp_path: Path, *, approve: bool = False) -> tuple[Episode, Timing, VoiceManifest]:
    calls: list[tuple[str, str]] = []
    voice = synthesize_voice(
        _two_char_script(),
        _two_char_cast(),
        tmp_path,
        provider="espeak",
        tts_factory=_tone_factory(calls),
    )
    timing, timed = measure_timing(_two_char_draft(), voice, tmp_path, fps=24, aligner=EnvelopeAligner())
    _install_rigs_and_bg(tmp_path, approve=approve)
    (tmp_path / "voice" / "voice.json").write_text(json.dumps(voice.to_contract(), indent=2), encoding="utf-8")
    (tmp_path / "timing.json").write_text(json.dumps(timing.to_contract(), indent=2), encoding="utf-8")
    (tmp_path / "episode.timed.json").write_text(json.dumps(timed.to_contract(), indent=2), encoding="utf-8")
    episode = bind_episode(timed, timing, voice, tmp_path)
    (tmp_path / "episode.json").write_text(json.dumps(episode.to_contract(), indent=2), encoding="utf-8")
    return episode, timing, voice


def test_bind_copies_hashes_approvals_audio_and_visemes(tmp_path: Path) -> None:
    episode, timing, voice = _build_bound_fixture(tmp_path, approve=False)
    assert episode_problems(episode) == []
    VERIFY_KIT.verify_json_schema(EPISODE_SCHEMA, episode.to_contract())
    VERIFY_KIT.verify_episode_references(episode.to_contract())

    # Without approval files, human_checked stays False on every asset.
    assert all(asset.content_hash_sha256 is not None for asset in episode.assets)
    assert all(asset.rights.human_checked is False for asset in episode.assets)
    for shot in episode.shots:
        for line in shot.dialogue:
            assert line.audio_ref == f"voice/{line.line_id}.wav"
            assert line.viseme_ref == f"timing.json#{line.line_id}"

    # With matching approvals, bind copies human_checked=True.
    approved_dir = tmp_path / "approved"
    approved_ep, _, _ = _build_bound_fixture(approved_dir, approve=True)
    assert all(asset.rights.human_checked is True for asset in approved_ep.assets)


def test_bind_refuses_stale_frames_that_disagree_with_timing(tmp_path: Path) -> None:
    episode, timing, voice = _build_bound_fixture(tmp_path)
    stale = copy.deepcopy(episode.to_contract())
    stale["shots"][0]["dialogue"][0]["duration_frames"] = 1
    with pytest.raises(BindError, match="disagree with timing.json"):
        bind_episode(Episode.model_validate(stale), timing, voice, tmp_path)


def test_bind_refuses_missing_viseme_anchor_or_empty_visemes(tmp_path: Path) -> None:
    """P2-5 regression: bind verifies the viseme anchor exists and has visemes before writing viseme_ref."""
    episode, timing, voice = _build_bound_fixture(tmp_path)
    timed = Episode.model_validate(json.loads((tmp_path / "episode.timed.json").read_text(encoding="utf-8")))

    # Empty visemes in in-memory timing object -> refused.
    empty_vis = copy.deepcopy(timing.to_contract())
    empty_vis["lines"][0]["visemes"] = []
    with pytest.raises(BindError, match="has no viseme cues"):
        bind_episode(timed, Timing.model_validate(empty_vis), voice, tmp_path)

    # Stale timing.json on disk missing anchor #l1 -> refused.
    stale_disk = copy.deepcopy(timing.to_contract())
    stale_disk["lines"] = [line for line in stale_disk["lines"] if line["line_id"] != "l1"]
    (tmp_path / "timing.json").write_text(json.dumps(stale_disk, indent=2), encoding="utf-8")
    with pytest.raises(BindError, match="timing.json#l1"):
        bind_episode(timed, timing, voice, tmp_path)


def test_validate_accepts_clean_bound_episode(tmp_path: Path) -> None:
    episode, timing, _ = _build_bound_fixture(tmp_path)
    report = validate_episode(tmp_path)
    assert schema_errors("validation_report", report.to_contract()) == []
    assert report.ok is True
    assert report.errors == []
    assert report.episode_sha256 == sha256_file(tmp_path / "episode.json")

    # Confirm the rig runtime can plan every shot with the measured timing.
    from video_studio.anim.rig import load_rig

    rigs = {c.id: load_rig(tmp_path / "rigs" / c.id) for c in episode.characters}
    for shot_dict in episode.to_contract()["shots"]:
        plan = build_shot_plan(shot_dict, rigs, timing.to_contract(), (1920, 1080), 24)
        assert plan["frames"] == shot_dict["duration_frames"]


def test_validate_refuses_missing_rig_gap_between_shots_and_unknown_action(tmp_path: Path) -> None:
    _build_bound_fixture(tmp_path)
    base_doc = json.loads((tmp_path / "episode.json").read_text(encoding="utf-8"))

    # 1. Missing rig file on disk.
    (tmp_path / "rigs" / "stilt" / "rig.json").unlink()
    rep_missing_rig = validate_episode(tmp_path)
    assert rep_missing_rig.ok is False
    assert any("stilt" in e and "rig" in e for e in rep_missing_rig.errors)

    # Restore rig, then remove rig asset reference from episode.json.
    shutil.copy(RIGS_DIR / "stilt" / "rig.json", tmp_path / "rigs" / "stilt" / "rig.json")
    no_rig_asset = copy.deepcopy(base_doc)
    no_rig_asset["assets"] = [a for a in no_rig_asset["assets"] if a["id"] != "stilt_rig"]
    (tmp_path / "episode.json").write_text(json.dumps(no_rig_asset), encoding="utf-8")
    rep_no_rig_asset = validate_episode(tmp_path)
    assert rep_no_rig_asset.ok is False
    assert any("stilt_rig" in e and "missing" in e for e in rep_no_rig_asset.errors)

    # 2. Gap between shots.
    gapped = copy.deepcopy(base_doc)
    gapped["shots"][1]["start_frame"] += 12
    gapped["shots"][1]["dialogue"][0]["start_frame"] += 12
    gapped["shots"][1]["actions"][0]["start_frame"] += 12
    gapped["duration_frames"] += 12
    (tmp_path / "episode.json").write_text(json.dumps(gapped), encoding="utf-8")
    rep_gap = validate_episode(tmp_path)
    assert rep_gap.ok is False
    assert any("shot_02" in e and "starts at frame" in e for e in rep_gap.errors)

    # 3. Unknown action (not even in episode.schema.json).
    unknown_act = copy.deepcopy(base_doc)
    unknown_act["shots"][0]["actions"].append(
        {"actor_id": "bobbin", "primitive": "moonwalk", "start_frame": 0, "duration_frames": 10}
    )
    (tmp_path / "episode.json").write_text(json.dumps(unknown_act), encoding="utf-8")
    rep_unknown = validate_episode(tmp_path)
    assert rep_unknown.ok is False
    assert any("moonwalk" in e or "primitive" in e for e in rep_unknown.errors)

    # 4. Action in schema but not yet supported by the rig runtime.
    later_act = copy.deepcopy(base_doc)
    later_act["shots"][0]["actions"].append(
        {"actor_id": "bobbin", "primitive": "squash", "start_frame": 0, "duration_frames": 10}
    )
    (tmp_path / "episode.json").write_text(json.dumps(later_act), encoding="utf-8")
    rep_later = validate_episode(tmp_path)
    assert rep_later.ok is False
    assert any("squash" in e for e in rep_later.errors)


def test_validate_refuses_missing_timing_json_when_dialogue_exists(tmp_path: Path) -> None:
    """P1-A regression: validate must refuse an episode with dialogue when timing.json is absent."""
    _build_bound_fixture(tmp_path)
    (tmp_path / "timing.json").unlink()
    report = validate_episode(tmp_path)
    assert report.ok is False
    assert any("timing.json is missing" in e and "anim timing" in e for e in report.errors)

    # Hand-written frames without timing.json cannot sneak past validate either.
    hand_written = json.loads((tmp_path / "episode.json").read_text(encoding="utf-8"))
    hand_written["shots"][0]["dialogue"][0]["audio_ref"] = None
    hand_written["shots"][0]["dialogue"][0]["viseme_ref"] = None
    (tmp_path / "episode.json").write_text(json.dumps(hand_written), encoding="utf-8")
    rep_hand = validate_episode(tmp_path)
    assert rep_hand.ok is False
    assert any("timing.json is missing" in e for e in rep_hand.errors)

    # Dialogue-free silent episode does not require timing.json.
    silent = json.loads((tmp_path / "episode.json").read_text(encoding="utf-8"))
    for shot in silent["shots"]:
        shot["dialogue"] = []
        shot["actions"] = [a for a in shot["actions"] if a["primitive"] != "talk"]
    (tmp_path / "episode.json").write_text(json.dumps(silent), encoding="utf-8")
    rep_silent = validate_episode(tmp_path)
    assert rep_silent.ok is True, rep_silent.errors


def test_validate_refuses_audio_ref_sha256_mismatch_and_broken_viseme_ref(tmp_path: Path) -> None:
    """P2-1 & P2-5 regression: validate checks audio_ref sha256 against voice.json and viseme_ref anchors."""
    _, _, voice = _build_bound_fixture(tmp_path)
    base_doc = json.loads((tmp_path / "episode.json").read_text(encoding="utf-8"))

    # Broken viseme_ref anchor in episode.json -> refused.
    bad_vis = copy.deepcopy(base_doc)
    bad_vis["shots"][0]["dialogue"][0]["viseme_ref"] = "timing.json#does_not_exist"
    (tmp_path / "episode.json").write_text(json.dumps(bad_vis), encoding="utf-8")
    rep_vis = validate_episode(tmp_path)
    assert rep_vis.ok is False
    assert any("viseme_ref" in e and "does not resolve" in e for e in rep_vis.errors)

    # Restore episode.json, then tamper with WAV on disk -> sha256 mismatch against voice/voice.json refused.
    (tmp_path / "episode.json").write_text(json.dumps(base_doc), encoding="utf-8")
    wav_path = tmp_path / voice.lines[0].wav.path
    original_bytes = wav_path.read_bytes()
    wav_path.write_bytes(original_bytes + b"\x00\x00")
    rep_sha = validate_episode(tmp_path)
    assert rep_sha.ok is False
    assert any("sha256 disagrees with voice/voice.json" in e for e in rep_sha.errors)

    # Restore WAV, remove voice/voice.json -> refused because audio_ref hashes cannot be verified.
    wav_path.write_bytes(original_bytes)
    (tmp_path / "voice" / "voice.json").unlink()
    rep_no_voice = validate_episode(tmp_path)
    assert rep_no_voice.ok is False
    assert any("voice/voice.json is missing" in e for e in rep_no_voice.errors)


def test_validate_respects_state_json_status_overlay(tmp_path: Path) -> None:
    _build_bound_fixture(tmp_path, approve=False)
    assert validate_episode(tmp_path).ok is True
    # Moving job state to assets_approved without human_checked approvals must fail validate.
    (tmp_path / "state.json").write_text(json.dumps({"status": "assets_approved"}), encoding="utf-8")
    report = validate_episode(tmp_path)
    assert report.ok is False
    assert any("rights were not checked" in e for e in report.errors)


def test_validate_raises_when_episode_file_missing(tmp_path: Path) -> None:
    with pytest.raises(ValidateError, match="is missing"):
        validate_episode(tmp_path)


# --- real integration test via CLI (2-character fixture, real WAVs + measured timing) ----------------------------


@needs_espeak
def test_cli_voice_timing_bind_validate_integration_two_characters(tmp_path: Path, capsys) -> None:
    """Full VS-14-005 chain via `video-studio anim`: real espeak-ng WAVs + measured timing.json on 2 characters."""
    job = tmp_path / "tenants" / "t1" / "jobs" / "j_anim_int" / "anim"
    job.mkdir(parents=True, exist_ok=True)
    (job / "cast.json").write_text(json.dumps(_two_char_cast().to_contract(), indent=2), encoding="utf-8")
    (job / "script.json").write_text(json.dumps(_two_char_script().to_contract(), indent=2), encoding="utf-8")
    # Deliberately absurd model-written draft frame numbers to prove timing replaces all of them.
    draft = _two_char_draft(
        fps=24,
        shot1_dur=999,
        shot2_dur=888,
        l1_frames=(50, 400),
        l2_frames=(470, 500),
        l3_frames=(1050, 700),
    )
    (job / "episode.draft.json").write_text(json.dumps(draft.to_contract(), indent=2), encoding="utf-8")
    _install_rigs_and_bg(job, approve=True)

    # 1. anim voice (real espeak-ng WAV synthesis, --json output).
    rc = cli.main(["anim", "voice", "--job-dir", str(job), "--provider", "espeak", "--budget-usd", "0", "--json"])
    assert rc == 0
    voice_out = json.loads(capsys.readouterr().out)
    assert schema_errors("voice_manifest", voice_out["voice"]) == []
    lines = voice_out["voice"]["lines"]
    assert len(lines) == 3
    # Distinct voices per character; real WAVs on disk.
    speaker_voices = {row["speaker_id"]: row["voice_profile_id"] for row in lines}
    assert len(set(speaker_voices.values())) == 2
    wav_hashes = set()
    for row in lines:
        wav_path = job / row["wav"]["path"]
        assert wav_path.is_file() and wav_path.stat().st_size > 100
        assert wav_duration_ms(wav_path) == row["duration_ms"]
        wav_hashes.add(row["wav"]["sha256"])
    assert len(wav_hashes) == 3

    # 2. anim timing (explicit offline PCM envelope aligner so this test never silently switches backend).
    rc = cli.main(
        [
            "anim",
            "timing",
            "--job-dir",
            str(job),
            "--fps",
            "24",
            "--aligner",
            "envelope",
            "--json",
        ]
    )
    assert rc == 0
    timing_summary = json.loads(capsys.readouterr().out)
    assert timing_summary["fps"] == 24
    assert timing_summary["lines"] == 3
    assert timing_summary["aligner"] == "envelope"
    timing_doc = json.loads((job / "timing.json").read_text(encoding="utf-8"))
    assert schema_errors("timing", timing_doc) == []
    timed_doc = json.loads((job / "episode.timed.json").read_text(encoding="utf-8"))
    VERIFY_KIT.verify_json_schema(EPISODE_SCHEMA, timed_doc)
    VERIFY_KIT.verify_episode_references(timed_doc)
    assert timed_doc["shots"][0]["duration_frames"] != 999
    assert timed_doc["shots"][1]["duration_frames"] != 888
    assert timed_doc["shots"][0]["dialogue"][0]["start_frame"] == 0
    assert all(len(line["words"]) >= 1 and len(line["visemes"]) >= 1 for line in timing_doc["lines"])

    # 3. anim bind (--json output).
    rc = cli.main(["anim", "bind", "--job-dir", str(job), "--json"])
    assert rc == 0
    bind_out = json.loads(capsys.readouterr().out)
    episode_doc = bind_out["episode"]
    VERIFY_KIT.verify_json_schema(EPISODE_SCHEMA, episode_doc)
    VERIFY_KIT.verify_episode_references(episode_doc)
    assert all(a["rights"]["human_checked"] is True for a in episode_doc["assets"])
    assert all(line["audio_ref"] and line["viseme_ref"] for shot in episode_doc["shots"] for line in shot["dialogue"])

    # 4. anim validate (--json output).
    rc = cli.main(["anim", "validate", "--job-dir", str(job), "--json"])
    assert rc == 0
    val_out = json.loads(capsys.readouterr().out)
    assert val_out["ok"] is True
    assert val_out["errors"] == []
    val_file = json.loads((job / "validation.json").read_text(encoding="utf-8"))
    assert schema_errors("validation_report", val_file) == []

    # Negative CLI check: introduce a shot gap -> validate returns exit code 1 and emits JSON error list.
    bad = copy.deepcopy(episode_doc)
    bad["shots"][1]["start_frame"] += 5
    bad["shots"][1]["dialogue"][0]["start_frame"] += 5
    bad["shots"][1]["actions"][0]["start_frame"] += 5
    bad["duration_frames"] += 5
    (job / "episode.json").write_text(json.dumps(bad, indent=2), encoding="utf-8")
    rc = cli.main(["anim", "validate", "--job-dir", str(job), "--json"])
    assert rc == 1
    bad_val = json.loads(capsys.readouterr().out)
    assert bad_val["ok"] is False
    assert any("shot_02" in err for err in bad_val["errors"])


def test_cli_anim_error_paths_exit_nonzero(tmp_path: Path, capsys) -> None:
    for sub in ("voice", "timing", "bind", "validate"):
        # Under --json, cli_anim emits the unified cli_output structured JSON error payload on stderr.
        assert cli.main(["anim", sub, "--job-dir", str(tmp_path), "--json"]) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        payload = json.loads(captured.err)
        assert payload["code"] == "anim_error"
        assert payload["exitCode"] == 1
        assert payload["message"]
        assert payload["error"]["code"] == "anim_error"

        # Without --json, human mode prints a plain `error: ` diagnostic on stderr.
        assert cli.main(["anim", sub, "--job-dir", str(tmp_path)]) == 1
        human = capsys.readouterr()
        assert human.out == ""
        assert human.err.startswith("error: ")


@needs_espeak
def test_cli_anim_timing_envelope_aligner_offline(tmp_path: Path, capsys) -> None:
    job = tmp_path / "anim"
    job.mkdir()
    (job / "cast.json").write_text(json.dumps(_two_char_cast().to_contract()), encoding="utf-8")
    (job / "script.json").write_text(json.dumps(_two_char_script().to_contract()), encoding="utf-8")
    (job / "episode.draft.json").write_text(json.dumps(_two_char_draft().to_contract()), encoding="utf-8")

    assert cli.main(["anim", "voice", "--job-dir", str(job), "--provider", "espeak", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["anim", "timing", "--job-dir", str(job), "--fps", "24", "--aligner", "envelope", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["lines"] == 3 and summary["fps"] == 24 and summary["aligner"] == "envelope"
    timing_doc = json.loads((job / "timing.json").read_text(encoding="utf-8"))
    assert schema_errors("timing", timing_doc) == []
    assert all(line["words"] and line["visemes"] for line in timing_doc["lines"])


@needs_espeak
@pytest.mark.skipif(
    not _whisper_available("tiny.en"),
    reason="faster-whisper tiny.en model is not cached locally",
)
def test_cli_anim_timing_real_whisper_tiny_en_integration(tmp_path: Path, capsys) -> None:
    """P1-B regression: explicit --aligner whisper test with explicit skip reason if tiny.en is absent."""
    job = tmp_path / "anim_whisper"
    job.mkdir()
    (job / "cast.json").write_text(json.dumps(_two_char_cast().to_contract()), encoding="utf-8")
    (job / "script.json").write_text(json.dumps(_two_char_script().to_contract()), encoding="utf-8")
    (job / "episode.draft.json").write_text(json.dumps(_two_char_draft().to_contract()), encoding="utf-8")

    assert cli.main(["anim", "voice", "--job-dir", str(job), "--provider", "espeak", "--json"]) == 0
    capsys.readouterr()
    rc = cli.main(
        [
            "anim",
            "timing",
            "--job-dir",
            str(job),
            "--fps",
            "24",
            "--aligner",
            "whisper",
            "--whisper-model",
            "tiny.en",
            "--json",
        ]
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["aligner"] == "whisper"
    assert summary["fps"] == 24
    assert summary["lines"] == 3
    timing_doc = json.loads((job / "timing.json").read_text(encoding="utf-8"))
    assert schema_errors("timing", timing_doc) == []
    assert all(line["words"] and line["visemes"] for line in timing_doc["lines"])
