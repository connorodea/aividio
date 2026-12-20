"""KokoroProcessTTS exercised against a mode-switched fake sidecar process."""

import json
import sys
import wave
from pathlib import Path

import pytest

from video_studio.providers.base import ProviderError
from video_studio.providers.kokoro_proc import KokoroProcessTTS

MODEL = Path("/models/kokoro.onnx")
VOICES = Path("/models/voices")

FAKE_SIDECAR = """
import json
import sys
import time
import wave

req = json.loads(sys.stdin.read())
mode = sys.argv[1]

if mode == "ok":
    with open(req["out"] + ".req", "w") as f:
        f.write(json.dumps(req))
    with wave.open(req["out"], "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(req["sample_rate"])
        w.writeframes(bytes(range(256)))
    print("loading voices")
    print(json.dumps({"ok": True}))
elif mode == "fail-retryable":
    print(json.dumps({"ok": False, "retryable": True, "error": "model warmup interrupted"}))
    sys.exit(1)
elif mode == "fail-permanent":
    print(json.dumps({"ok": False, "retryable": False, "error": "voice not found"}))
elif mode == "garbage":
    print("Fatal Python error: Segmentation fault")
elif mode == "slow":
    time.sleep(15)
elif mode == "crash":
    print("sidecar exploded", file=sys.stderr)
    sys.exit(3)
elif mode == "leak-tmp":
    # Mimics the phonemizer: copy a library into a fresh temp dir and never clean it up.
    import tempfile
    leaked = tempfile.mkdtemp()
    open(leaked + "/libespeak-ng.so", "wb").write(b"x" * 1024)
    open(req["out"] + ".tmpdir", "w").write(leaked)
    with wave.open(req["out"], "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(req["sample_rate"])
        w.writeframes(bytes(range(256)))
    print(json.dumps({"ok": True}))
elif mode == "ok-no-file":
    print(json.dumps({"ok": True}))
elif mode == "ok-empty-file":
    open(req["out"], "wb").close()
    print(json.dumps({"ok": True}))
else:
    raise SystemExit("unknown mode: " + mode)
"""


def _command(tmp_path: Path, mode: str) -> list[str]:
    script = tmp_path / "fake_sidecar.py"
    script.write_text(FAKE_SIDECAR, encoding="utf-8")
    return [sys.executable, str(script), mode]


def _tts(command: list[str], **overrides) -> KokoroProcessTTS:
    params = {"command": command, "model": MODEL, "voices": VOICES}
    params.update(overrides)
    return KokoroProcessTTS(**params)


def test_synthesize_returns_wav_and_forwards_request(tmp_path: Path) -> None:
    tts = _tts(_command(tmp_path, "ok"))
    out_path = tmp_path / "line.wav"

    result = tts.synthesize("Studio line number one.", out_path)

    assert tts.name == "kokoro"
    assert result == out_path
    with wave.open(str(out_path), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth()) == (1, 2)
        assert wav.getframerate() == 22050
        assert wav.getnframes() > 0
    sent = json.loads((tmp_path / "line.wav.req").read_text())
    assert sent == {
        "text": "Studio line number one.",
        "out": str(out_path),
        "voice": "af_heart",
        "speed": 1.0,
        "lang": "en-us",
        "model": str(MODEL),
        "voices": str(VOICES),
        "sample_rate": 22050,
    }


def test_custom_parameters_are_forwarded(tmp_path: Path) -> None:
    tts = _tts(
        _command(tmp_path, "ok"),
        voice="bf_dora",
        speed=1.2,
        lang="en-gb",
        sample_rate=24000,
    )
    out_path = tmp_path / "line.wav"

    tts.synthesize("hi", out_path)

    with wave.open(str(out_path), "rb") as wav:
        assert wav.getframerate() == 24000
    sent = json.loads((tmp_path / "line.wav.req").read_text())
    assert sent["voice"] == "bf_dora"
    assert sent["speed"] == 1.2
    assert sent["lang"] == "en-gb"
    assert sent["sample_rate"] == 24000


def test_retryable_failure_uses_the_status_line_over_the_exit_code(tmp_path: Path) -> None:
    # the fake exits 1, yet the JSON status line says the failure is retryable
    tts = _tts(_command(tmp_path, "fail-retryable"))
    with pytest.raises(ProviderError) as excinfo:
        tts.synthesize("hello", tmp_path / "a.wav")
    assert excinfo.value.retryable is True
    assert "model warmup interrupted" in str(excinfo.value)


def test_permanent_failure_is_not_retryable(tmp_path: Path) -> None:
    tts = _tts(_command(tmp_path, "fail-permanent"))
    with pytest.raises(ProviderError) as excinfo:
        tts.synthesize("hello", tmp_path / "a.wav")
    assert excinfo.value.retryable is False
    assert "voice not found" in str(excinfo.value)


def test_garbage_stdout_is_a_hard_error(tmp_path: Path) -> None:
    tts = _tts(_command(tmp_path, "garbage"))
    with pytest.raises(ProviderError) as excinfo:
        tts.synthesize("hello", tmp_path / "a.wav")
    assert excinfo.value.retryable is False
    assert "Segmentation fault" in str(excinfo.value)


def test_crash_with_stderr_is_a_hard_error(tmp_path: Path) -> None:
    tts = _tts(_command(tmp_path, "crash"))
    with pytest.raises(ProviderError) as excinfo:
        tts.synthesize("hello", tmp_path / "a.wav")
    assert excinfo.value.retryable is False
    assert "exit=3" in str(excinfo.value)
    assert "sidecar exploded" in str(excinfo.value)


def test_timeout_is_retryable(tmp_path: Path) -> None:
    tts = _tts(_command(tmp_path, "slow"), timeout_s=1)
    with pytest.raises(ProviderError) as excinfo:
        tts.synthesize("hello", tmp_path / "a.wav")
    assert excinfo.value.retryable is True
    assert "timed out" in str(excinfo.value)


@pytest.mark.parametrize("text", ["", "   "])
def test_blank_text_is_rejected_without_spawning(tmp_path: Path, text: str) -> None:
    tts = _tts(_command(tmp_path, "ok"))
    with pytest.raises(ProviderError) as excinfo:
        tts.synthesize(text, tmp_path / "never.wav")
    assert excinfo.value.retryable is False
    assert not (tmp_path / "never.wav").exists()
    assert not (tmp_path / "never.wav.req").exists()


def test_ok_without_a_wav_is_a_hard_error(tmp_path: Path) -> None:
    tts = _tts(_command(tmp_path, "ok-no-file"))
    with pytest.raises(ProviderError) as excinfo:
        tts.synthesize("hello", tmp_path / "a.wav")
    assert excinfo.value.retryable is False
    assert not (tmp_path / "a.wav").exists()


def test_ok_with_an_empty_wav_is_a_hard_error(tmp_path: Path) -> None:
    tts = _tts(_command(tmp_path, "ok-empty-file"))
    out_path = tmp_path / "a.wav"
    with pytest.raises(ProviderError) as excinfo:
        tts.synthesize("hello", out_path)
    assert excinfo.value.retryable is False
    assert out_path.stat().st_size == 0


def test_creates_missing_output_directory(tmp_path: Path) -> None:
    out = _tts(_command(tmp_path, "ok")).synthesize("hello there", tmp_path / "nested" / "dir" / "a.wav")
    assert out.exists() and out.stat().st_size > 0


def test_main_process_never_imports_gpl_tts_code() -> None:
    import subprocess

    code = (
        "import sys, video_studio.providers.kokoro_proc, video_studio.pipeline; "
        "bad = [m for m in ('kokoro_onnx', 'phonemizer', 'espeakng_loader') if m in sys.modules]; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    assert subprocess.run([sys.executable, "-c", code], capture_output=True).returncode == 0


def test_sidecar_temp_files_are_removed_after_each_run(tmp_path: Path) -> None:
    tts = _tts(_command(tmp_path, "leak-tmp"))
    out = tmp_path / "line.wav"
    tts.synthesize("hello there", out)
    leaked = Path((tmp_path / "line.wav.tmpdir").read_text())
    assert leaked.name and not leaked.exists(), "the sidecar's temp files outlived the run"
