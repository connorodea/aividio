"""Bring-your-own voiceover (VS-11-004): an uploaded recording narrates a topic job instead of text-to-speech.

1. `prepare` decodes the untrusted upload with ffmpeg (local file only, demuxer forced to what the upload check
   found, reading capped at the probed length, CPU and wall-time limits) into the narration format the renderer
   expects: 22.05 kHz mono 16-bit WAV. It is loudness-normalised to -16 LUFS so the music bed's sidechain ducking
   (effects.audio_graph, threshold about -34 dBFS) reacts to a quiet recording the same way it does to TTS.
2. `transcribe` gets Whisper word timings for it (the asr extra); captions are timed from these words.
3. `script_from_words` splits the words into sentences (at . ! ? and long pauses); each sentence is one scene,
   and its span in the audio is where that scene's visual starts.
"""

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from video_studio.align import Word
from video_studio.audio import SAMPLE_RATE, wav_duration_ms
from video_studio.config import Settings
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers.base import ProviderError, Script
from video_studio.render import RenderError, _ffmpeg

TARGET_LUFS = -16
# The decoded audio may differ this much from the probed length before the file counts as mislabelled.
LENGTH_TOLERANCE_MS = 1500
SENTENCE_END = re.compile(r"[.!?…。！？]['\")\]]*$")
# A pause this long in the recording also ends a sentence, and no sentence runs past MAX_WORDS words.
PAUSE_BREAK_MS = 900
MAX_WORDS = 30
MAX_SENTENCES = 40  # the most scenes a custom script may have too
DECODE_TIMEOUT_S = 120
STOPWORDS = frozenset(
    "about after again also because been before being between could does doing down during each from have having "
    "here into just like more most much only other over same should some such than that their them then there "
    "these they this those through under until very were what when where which while will with would your yours "
    "you're it's that's don't".split()
)


@dataclass(frozen=True)
class Voiceover:
    """A ready audio upload a job narrates with (see jobs.execute)."""

    upload_id: str
    path: Path
    container: str  # demuxer forced when reading: 'wav', 'mp3' or 'mov'
    duration_ms: int
    sha256: str


Transcribe = Callable[[Path], list[Word]]


def prepare(voiceover: Voiceover, out_wav: Path, timeout: int = DECODE_TIMEOUT_S) -> Path:
    """Decode and normalise the upload into `out_wav`. Fails when the decoded audio is much shorter or longer than
    the upload check measured: then the container's duration field does not describe its stream."""
    import subprocess

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    limit_s = voiceover.duration_ms / 1000 + 0.5
    cmd = [
        _ffmpeg(), "-hide_banner", "-nostdin", "-y",
        "-protocol_whitelist", "file", "-f", voiceover.container, "-t", f"{limit_s:.3f}", "-i", str(voiceover.path),
        "-vn", "-sn", "-dn", "-map", "0:a:0",
        "-af", f"loudnorm=I={TARGET_LUFS}:TP=-1.5:LRA=11,aresample={SAMPLE_RATE}",
        "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(out_wav),
    ]  # fmt: skip
    try:
        proc = run_bounded(cmd, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RenderError(f"the voiceover could not be decoded within {timeout}s") from exc
    except OutputLimitExceeded as exc:
        raise RenderError("the voiceover could not be decoded: ffmpeg output exceeded limit") from exc
    if proc.returncode != 0:
        raise RenderError("the voiceover could not be decoded: " + proc.stderr.decode(errors="replace")[-500:])
    got = wav_duration_ms(out_wav)
    if abs(got - voiceover.duration_ms) > LENGTH_TOLERANCE_MS:
        out_wav.unlink(missing_ok=True)
        raise RenderError(
            f"the voiceover's audio lasts {got / 1000:.1f} s but the file says {voiceover.duration_ms / 1000:.1f} s; "
            "it may be damaged or mislabelled, so export it again and upload it again"
        )
    return out_wav


_ALIGNERS: dict[str, object] = {}


def asr_available() -> bool:
    from importlib.util import find_spec

    return find_spec("faster_whisper") is not None


def whisper_transcribe(settings: Settings, duration_ms: int) -> Transcribe:
    """Word timings from faster-whisper with the multilingual upload model; the language is detected."""
    if not asr_available():
        raise ProviderError(
            "voiceovers need speech recognition, which is not installed on this server (the asr extra)",
            retryable=False,
        )
    from video_studio.align import WhisperAligner

    model = settings.upload_whisper_model

    def run(wav: Path) -> list[Word]:
        aligner = _ALIGNERS.setdefault(model, WhisperAligner(model_size=model))
        deadline = time.monotonic() + 60 + 2 * duration_ms / 1000
        try:
            return aligner.words(wav, language="en" if model.endswith(".en") else None, deadline=deadline)
        except TimeoutError as exc:
            raise RenderError("speech recognition of the voiceover took too long") from exc

    return run


def sentences(words: list[Word]) -> list[list[Word]]:
    """Words grouped into sentences: a sentence ends at terminal punctuation, a long pause, or MAX_WORDS words."""
    groups: list[list[Word]] = []
    current: list[Word] = []
    for i, w in enumerate(words):
        current.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        if (
            nxt is None
            or SENTENCE_END.search(w.text)
            or nxt.start_ms - w.end_ms >= PAUSE_BREAK_MS
            or len(current) >= MAX_WORDS
        ):
            groups.append(current)
            current = []
    return groups


def _merge_to(groups: list[list[Word]], n: int) -> list[list[Word]]:
    """At most n groups: the shortest group joins its shorter neighbour until it fits."""
    groups = [list(g) for g in groups]
    while len(groups) > n:
        i = min(range(len(groups)), key=lambda k: groups[k][-1].end_ms - groups[k][0].start_ms)
        j = i - 1 if i == len(groups) - 1 or (i > 0 and len(groups[i - 1]) <= len(groups[i + 1])) else i + 1
        lo, hi = min(i, j), max(i, j)
        groups[lo : hi + 1] = [groups[lo] + groups[hi]]
    return groups


def search_term(text: str, fallback: str) -> str:
    """Footage search words for a sentence: its three longest content words, or `fallback`."""
    words = [w.lower() for w in re.findall(r"[^\W\d_]{4,}", text) if w.lower() not in STOPWORDS]
    picked = sorted(dict.fromkeys(words), key=len, reverse=True)[:3]
    return " ".join(picked) or fallback


def script_from_words(topic: str, words: list[Word], audio_ms: int) -> tuple[Script, list[tuple[int, int]]]:
    """The job's script (one scene per sentence) and each sentence's (start_ms, duration_ms) in the voiceover.

    Silence after the last word is kept as the last sentence's pause, so the narration lasts the whole file."""
    if not words:
        raise ProviderError("no speech was found in the voiceover", retryable=False)
    groups = _merge_to(sentences(words), MAX_SENTENCES)
    lines = [" ".join(w.text for w in g) for g in groups]
    spans = [(g[0].start_ms, max(1, g[-1].end_ms - g[0].start_ms)) for g in groups]
    end = spans[-1][0] + spans[-1][1]
    pauses = [0] * (len(groups) - 1) + [max(0, audio_ms - end)]
    script = Script(
        title=topic,
        sentences=lines,
        search_terms=[search_term(line, topic) for line in lines],
        pauses_ms=pauses,
        user_authored=True,
    )
    return script, spans


def build_script(
    topic: str, voiceover: Voiceover, job_dir: Path, settings: Settings, transcribe: Transcribe | None = None
) -> tuple[Script, list[tuple[int, int]]]:
    """Decode the voiceover into audio/narration.wav, cache its words in words.json and derive the script."""
    narration = prepare(voiceover, job_dir / "audio" / "narration.wav")
    words_path = job_dir / "words.json"
    if words_path.exists():
        words = [Word(**w) for w in json.loads(words_path.read_text())]
    else:
        words = (transcribe or whisper_transcribe(settings, voiceover.duration_ms))(narration)
        tmp = words_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps([w.__dict__ for w in words]))
        tmp.replace(words_path)
    return script_from_words(topic, words, wav_duration_ms(narration))
