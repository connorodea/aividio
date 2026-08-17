# AutoCut — AI Video Pipeline Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a system that records a Sony a7II (via HDMI capture card into OBS), auto-ingests the footage, and runs a local AI edit — transcription, filler/silence removal, voiceover TTS, music bed, transitions, captions — ending with a QC'd master and an editable OpenCut handoff.

**Architecture:** Three layers. (1) **Recording** — reuse the existing `sob` tool (`~/SonyCameraCapture2026`) to drive OBS with the capture card + Rode Wireless MICRO; this layer is done, only needs local config + one OBS device pick. (2) **Ingest** — a watcher (`autocut watch`) that copies new OBS recordings into a dated library at `~/Movies/AutoCut/<project>/`. (3) **Edit pipeline** — a resumable, stage-per-directory CLI (`autocut edit`) that runs: transcribe (whisper-cli, already installed) → EDL (compute keep-segments from word timings) → cut+transition (ffmpeg xfade) → voiceover (OpenAI TTS) → music bed (local library, sidechain-ducked) → captions → render → QC.

**Tech Stack:** Python 3.13, Typer + Pydantic (matches `sob`'s conventions), `whisper-cli` (installed 1.9.2 + `ggml-base.en.bin`), ffmpeg/ffprobe (installed), OpenAI TTS API (`OPENAI_API_KEY` present), reuse `edit-video` skill scripts for QC/contact-sheet/OpenCut handoff.

---

## Verified Environment (done 2026-08-16)

| Item | Status | Evidence |
|---|---|---|
| Sony a7II | via capture card | `Guermok USB3 Video` (HDMI→USB-C, MACROSILICON) |
| Rode mic | USB | `Wireless MICRO` (RØDE) |
| OBS | installed, NOT running | `/Applications/OBS.app` |
| `sob` tool | installed, no config on this machine | `~/.local/bin/sob`, source `~/SonyCameraCapture2026` |
| whisper-cli | 1.9.2 + `ggml-base.en.bin` model | `/opt/homebrew/bin/whisper-cli` |
| ffmpeg/ffprobe/magick | installed | `/opt/homebrew/bin/` |
| edit-video skill | ready | `video_edit.py doctor` → ready:true; OpenMontage + OpenCut roots present |
| OpenAI key | `OPENAI_API_KEY` in `~/.zshrc` | confirmed |
| edge-tts | NOT installed (not needed — OpenAI TTS chosen) | — |

---

## File Structure

New project `~/Developer/autocut/`:

```
~/Developer/autocut/
├── pyproject.toml                     # uv/typer project, entry point `autocut`
├── config.example.yaml                # documented template
├── config.yaml                        # user's real config (gitignored)
├── README.md                          # usage
├── src/autocut/
│   ├── __init__.py
│   ├── cli.py                         # Typer CLI: watch, ingest, new, edit, status, config, doctor
│   ├── config.py                      # Pydantic AppConfig + loader (mirrors sob config.py)
│   ├── library.py                     # project/recording layout helpers (~/Movies/AutoCut/<project>/)
│   ├── ingest.py                      # copy new recordings from recording_root → library
│   ├── pipeline.py                    # orchestrates stages, resumable by stage dir
│   ├── stages/
│   │   ├── __init__.py
│   │   ├── transcribe.py              # whisper-cli → word-timing JSONL
│   │   ├── edl.py                     # keep-segments from word timings (PURE, unit-tested)
│   │   ├── cut.py                     # ffmpeg segment extract + chained xfade
│   │   ├── voiceover.py               # OpenAI TTS → VO track + timed cues
│   │   ├── music.py                   # pick track, sidechain-duck under speech
│   │   ├── captions.py                # SRT from word timings → burn-in
│   │   └── render.py                  # master encode + optional 9:16 reframe
│   ├── qc.py                          # probe + contact sheet + manifest
│   └── utils.py                       # run(), expand_path()
└── tests/
    ├── test_config.py
    ├── test_edl.py
    ├── test_library.py
    └── fixtures/
        └── word_timings.json          # sample whisper word-timing output
```

Also touched (recording side, existing repo `~/SonyCameraCapture2026`):
- `config.yaml` — write the real local config (recording_root, sources map, profiles).
- No code changes needed on the `sob` side.

Library layout produced at runtime:

```
~/Movies/AutoCut/
└── <project>/                      # e.g. 2026-08-16_vlog_weekend
    ├── raw/                        # untouched original recordings
    ├── work/                       # stage outputs (resumable)
    │   ├── transcript/             # transcribe
    │   ├── edl/                    # edl
    │   ├── cut/                    # cut
    │   ├── voiceover/              # voiceover
    │   ├── music/                  # music
    │   └── captions/               # captions
    └── out/                        # final master + manifest + contact sheet
```

---

## Task 0: Wire the recording layer (prerequisite)

**Files:**
- Write: `~/SonyCameraCapture2026/config.yaml`
- Run: `sob doctor`, `sob autosetup`, OBS GUI device pick (manual, one-time)

- [ ] **Step 1: Write the real `config.yaml`**

```yaml
recording_root: "~/Movies/OBS_Recordings"
default_profile: "talking_head"
obs:
  host: "localhost"
  port: 4455
  password_env: "OBS_PASSWORD"
sources:
  sony_camera: "Sony Camera"
  macbook_camera: "MacBook Camera"
  microphone: "Rode Wireless MICRO"
  screen_capture: "Screen Capture"
profiles:
  talking_head:
    scene_name: "Talking Head"
    sources:
      - sony_camera
      - microphone
```

- [ ] **Step 2: Verify config loads**

Run: `cd ~/SonyCameraCapture2026 && sob doctor`
Expected: `config.yaml loads → ok`. Remaining checks show "OBS not running" — expected.

- [ ] **Step 3: Set the OBS WebSocket password**

Add to `~/.zshrc` (or a `~/SonyCameraCapture2026/.env`):
```
OBS_PASSWORD=<your-obs-websocket-password>
```
The password must match **Tools > WebSocket Server Settings** in OBS (enable WebSocket server first).

- [ ] **Step 4: Start OBS and auto-wire sources**

Run: `open /Applications/OBS.app`, wait 5s, then `sob autosetup`
Expected: creates `Sony Camera`, `Rode Wireless MICRO`, `Screen Capture` inputs + `Talking Head` scene.

- [ ] **Step 5: One-time device pick in OBS (manual)**

In OBS: `Sony Camera` → Properties → Video Device → `Guermok USB3 Video`. `Rode Wireless MICRO` → Properties → Device → `Wireless MICRO`. Set resolution/fps to 1920x1080 30 (or camera native).

- [ ] **Step 6: Verify end-to-end record**

Run: `sob go` (records), wait 10s, Ctrl+C, `sob recent`
Expected: a new `.mov` under `~/Movies/OBS_Recordings/`.

---

## Task 1: Scaffold the AutoCut project

**Files:**
- Create: `~/Developer/autocut/pyproject.toml`
- Create: `~/Developer/autocut/src/autocut/__init__.py`
- Create: `~/Developer/autocut/.gitignore`

- [ ] **Step 1: Write `pyproject.toml`**

```toml
[project]
name = "autocut"
version = "0.1.0"
description = "Record Sony a7II via OBS, auto-ingest, and AI-edit locally."
requires-python = ">=3.13"
dependencies = ["typer>=0.26", "pydantic>=2.13", "PyYAML>=6.0", "openai>=2.0"]

[project.scripts]
autocut = "autocut.cli:app"

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/autocut"]
```

- [ ] **Step 2: Write `__init__.py`**

```python
__version__ = "0.1.0"
```

- [ ] **Step 3: Write `.gitignore`**

```
config.yaml
__pycache__/
*.pyc
.venv/
dist/
build/
```

- [ ] **Step 4: Init repo + install**

```bash
cd ~/Developer/autocut && git init -b main && uv sync
```

Expected: creates `.venv`, installs `autocut` entry point.

---

## Task 2: Config model + loader

**Files:**
- Create: `src/autocut/config.py`
- Test: `tests/test_config.py`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_config.py
from pathlib import Path
import pytest
from autocut.config import load_config

def test_loads_minimal_config(tmp_path: Path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("""
recording_root: "~/Movies/OBS_Recordings"
music_root: "~/Music/Pipeline Music"
tts:
  voice: alloy
""")
    cfg = load_config(cfg_file)
    assert cfg.recording_root == "~/Movies/OBS_Recordings"
    assert cfg.tts.voice == "alloy"
    assert cfg.pipeline.silence_threshold_s == 0.4

def test_missing_required_key_raises(tmp_path: Path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("music_root: ~/x\n")
    with pytest.raises(Exception):
        load_config(cfg_file)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_config.py -v`
Expected: FAIL — `ModuleNotFoundError: autocut`.

- [ ] **Step 3: Write implementation**

```python
# src/autocut/config.py
from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, field_validator

from .utils import expand_path


class ConfigError(RuntimeError):
    pass


class OBSConfig(BaseModel):
    host: str = "localhost"
    port: int = 4455
    password_env: str = "OBS_PASSWORD"

    @property
    def password(self) -> str:
        return os.environ.get(self.password_env, "")


class PipelineConfig(BaseModel):
    whisper_cli: str = "/opt/homebrew/bin/whisper-cli"
    whisper_model: str = (
        "~/Library/Application Support/MacVoiceInput/Models/ggml-base.en.bin"
    )
    filler_words: list[str] = Field(default_factory=lambda: [
        "uh", "um", "like", "you know", "actually", "basically", "so", "hmm", "er",
    ])
    silence_threshold_s: float = 0.4      # pad before/after a kept word
    max_silence_s: float = 1.5            # gaps longer than this get trimmed to it
    transition_s: float = 0.5             # xfade duration between kept segments
    captions_burn: bool = True
    target_height: int = 1080
    make_vertical: bool = True            # also render 9:16


class TTSConfig(BaseModel):
    model: str = "gpt-4o-mini-tts"
    voice: str = "alloy"
    rate: float = 1.0


class AppConfig(BaseModel):
    recording_root: str = "~/Movies/OBS_Recordings"
    library_root: str = "~/Movies/AutoCut"
    music_root: str = "~/Music/Pipeline Music"
    obs: OBSConfig = Field(default_factory=OBSConfig)
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    tts: TTSConfig = Field(default_factory=TTSConfig)

    @field_validator("recording_root", "library_root", "music_root")
    @classmethod
    def _nonempty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("path config must not be empty")
        return v


def load_config(path: Path | None = None) -> AppConfig:
    candidates = [path] if path else [Path.cwd() / "config.yaml", expand_path("~/.config/autocut/config.yaml")]
    for c in candidates:
        if c and c.exists():
            raw = yaml.safe_load(c.read_text(encoding="utf-8"))
            return AppConfig.model_validate(raw or {})
    raise ConfigError(f"config.yaml not found. Searched: {[str(c) for c in candidates if c]}")
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_config.py -v`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```bash
cd ~/Developer/autocut && git add -A && git commit -m "feat: scaffold project + typed config"
```

---

## Task 3: Library layout helpers

**Files:**
- Create: `src/autocut/library.py`
- Test: `tests/test_library.py`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_library.py
from pathlib import Path
from autocut.library import project_for_source, Recording

def test_project_name_from_source(tmp_path: Path):
    lib = tmp_path / "AutoCut"
    src = tmp_path / "OBS" / "2026-08-16 13-00-00.mov"
    p = project_for_source(lib, src)
    assert "2026-08-16" in p.name

def test_recording_dir_structure(tmp_path: Path):
    lib = tmp_path / "AutoCut"
    src = tmp_path / "2026-08-16 13-00-00.mov"
    rec = Recording.create(lib, src)
    assert rec.raw_dir.exists()
    assert rec.work_dir.exists()
    for sub in ["transcript", "edl", "cut", "voiceover", "music", "captions"]:
        assert (rec.work_dir / sub).exists()
```

- [ ] **Step 2: Run to verify fail**

Run: `uv run pytest tests/test_library.py -v`
Expected: FAIL — `ModuleNotFoundError`.

- [ ] **Step 3: Write implementation**

```python
# src/autocut/library.py
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

STAGE_DIRS = ["transcript", "edl", "cut", "voiceover", "music", "captions"]


def sanitize(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_")


def project_for_source(library_root: Path, source: Path) -> Path:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", source.name)
    day = m.group(1) if m else date.today().isoformat()
    stem = sanitize(source.stem)
    return library_root / f"{day}_{stem}"


@dataclass
class Recording:
    project_dir: Path
    raw_dir: Path
    work_dir: Path
    out_dir: Path
    source: Path

    @classmethod
    def create(cls, library_root: Path, source: Path) -> "Recording":
        project_dir = project_for_source(library_root, source)
        raw_dir = project_dir / "raw"
        work_dir = project_dir / "work"
        out_dir = project_dir / "out"
        for d in [raw_dir, out_dir, *(work_dir / s for s in STAGE_DIRS)]:
            d.mkdir(parents=True, exist_ok=True)
        return cls(project_dir, raw_dir, work_dir, out_dir, source)
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/test_library.py -v`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```bash
cd ~/Developer/autocut && git add -A && git commit -m "feat: library layout helpers"
```

---

## Task 4: Ingest (watch + copy)

**Files:**
- Create: `src/autocut/ingest.py`
- Modify: `src/autocut/cli.py`

- [ ] **Step 1: Write `ingest.py`**

```python
# src/autocut/ingest.py
from __future__ import annotations

import shutil
import time
from pathlib import Path

from .config import AppConfig
from .library import Recording
from .utils import run

MEDIA_EXTS = {".mov", ".mp4", ".mkv"}


def find_new_sources(recording_root: Path, library_root: Path) -> list[Path]:
    """Return OBS files not yet imported (no matching project dir)."""
    new = []
    for f in sorted(recording_root.rglob("*")):
        if f.is_file() and f.suffix.lower() in MEDIA_EXTS:
            project_dir = library_root / f"{f.stem[:10]}_{Path(f.stem).stem}"[:120]
            if not project_dir.exists():
                new.append(f)
    return new


def ingest_one(source: Path, cfg: AppConfig) -> Path:
    rec = Recording.create(expand_library(cfg), source)
    dest = rec.raw_dir / source.name
    shutil.copy2(source, dest)          # copy, never move (preserve original)
    run(["touch", dest])                # restore mtime for ordering
    return dest


def expand_library(cfg: AppConfig) -> Path:
    lib = Path(cfg.library_root).expanduser()
    lib.mkdir(parents=True, exist_ok=True)
    return lib


def watch(cfg: AppConfig, once: bool = True) -> None:
    root = Path(cfg.recording_root).expanduser()
    while True:
        for src in find_new_sources(root, expand_library(cfg)):
            print(f"ingest: {src.name} -> {ingest_one(src, cfg)}")
        if once:
            break
        time.sleep(5)
```

Note: `ingest_one` uses `expand_library` which is defined below it — move `expand_library` above `ingest_one` when writing the real file (ordering matters). Also `project_dir` matching here is a simplified inline duplicate of `project_for_source`; prefer calling `project_for_source` and checking `rec.project_dir.exists()`.

- [ ] **Step 2: Write `utils.py` (if missing)**

```python
# src/autocut/utils.py
from __future__ import annotations

import subprocess
from pathlib import Path


def expand_path(p: str) -> Path:
    return Path(p).expanduser()


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    """Run a command, raise on failure, return CompletedProcess."""
    res = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if res.returncode != 0:
        raise RuntimeError(f"cmd failed ({res.returncode}): {' '.join(cmd)}\n{res.stderr}")
    return res
```

- [ ] **Step 3: Smoke-test ingest manually**

```bash
uv run python -c "
from pathlib import Path
from autocut.config import load_config
from autocut.ingest import find_new_sources
cfg = load_config()
print(find_new_sources(Path(cfg.recording_root).expanduser(), Path(cfg.library_root).expanduser()))
"
```

Expected: prints a list of `~/Movies/OBS_Recordings/**/*.mov` not yet imported (there are 2 old ones from June).

- [ ] **Step 4: Commit**

```bash
cd ~/Developer/autocut && git add -A && git commit -m "feat: ingest watcher"
```

---

## Task 5: Transcription stage (whisper-cli)

**Files:**
- Create: `src/autocut/stages/__init__.py`
- Create: `src/autocut/stages/transcribe.py`

- [ ] **Step 1: Write `stages/__init__.py`**

```python
"""Pipeline stage modules. Each stage: input dir -> output dir, idempotent."""
```

- [ ] **Step 2: Write `transcribe.py`**

```python
# src/autocut/stages/transcribe.py
from __future__ import annotations

import json
from pathlib import Path

from ..config import AppConfig
from ..utils import run


def transcribe(video: Path, cfg: AppConfig, out_dir: Path) -> Path:
    """Run whisper-cli with word timings. Returns word-timings JSON path."""
    out_dir.mkdir(parents=True, exist_ok=True)
    json_out = out_dir / "words.json"
    if json_out.exists():
        return json_out
    model = Path(cfg.pipeline.whisper_model).expanduser()
    run([
        cfg.pipeline.whisper_cli,
        "-m", str(model),
        "-f", str(video),
        "-oj", "--output-file", str(out_dir / "raw"),
        "--print-progress", "false",
    ])
    # whisper-cli -oj writes <output-file>.json
    produced = out_dir / "raw.json"
    if produced.exists():
        produced.rename(json_out)
    if not json_out.exists():
        raise RuntimeError("whisper-cli produced no JSON output")
    return json_out
```

- [ ] **Step 3: Verify against a real recording**

```bash
uv run python -c "
from pathlib import Path
from autocut.config import load_config
from autocut.stages.transcribe import transcribe
cfg = load_config()
src = sorted(Path(cfg.recording_root).expanduser().rglob('*.mov'))[-1]
print(transcribe(src, cfg, Path('/tmp/ac-test/transcript')))
"
```

Expected: prints JSON path; file contains `{"text": ..., "segments": [{"words": [{"word","start","end"}]}]}`.

- [ ] **Step 4: Commit**

```bash
cd ~/Developer/autocut && git add -A && git commit -m "feat: whisper transcription stage"
```

---

## Task 6: EDL stage (pure logic, TDD)

**Files:**
- Create: `src/autocut/stages/edl.py`
- Test: `tests/test_edl.py`
- Fixture: `tests/fixtures/word_timings.json`

- [ ] **Step 1: Write the fixture**

```json
{
  "text": "uh hello world um this is a test",
  "segments": [
    {"start": 0.0, "end": 0.4, "words": [{"word": "uh", "start": 0.0, "end": 0.4}]},
    {"start": 0.4, "end": 1.2, "words": [
      {"word": "hello", "start": 0.4, "end": 0.8},
      {"word": "world", "start": 0.8, "end": 1.2}
    ]},
    {"start": 1.2, "end": 1.6, "words": [{"word": "um", "start": 1.2, "end": 1.6}]},
    {"start": 1.6, "end": 2.4, "words": [
      {"word": "this", "start": 1.6, "end": 1.9},
      {"word": "is", "start": 1.9, "end": 2.1},
      {"word": "a", "start": 2.1, "end": 2.2},
      {"word": "test", "start": 2.2, "end": 2.4}
    ]}
  ]
}
```

- [ ] **Step 2: Write the failing test**

```python
# tests/test_edl.py
from autocut.stages.edl import compute_keep_segments

def test_drops_filler_and_merges_gaps():
    keep = compute_keep_segments("tests/fixtures/word_timings.json", filler_words=["uh", "um"], silence_threshold=0.2, max_silence=1.5)
    # hello..world (0.2..1.4) then this is a test (1.4..2.6) merged into one
    assert len(keep) == 1
    s, e = keep[0]
    assert s == pytest.approx(0.2)
    assert e == pytest.approx(2.6)

def test_no_filler_no_op():
    keep = compute_keep_segments("tests/fixtures/word_timings.json", filler_words=[], silence_threshold=0.2, max_silence=1.5)
    assert len(keep) == 1
```

Add `import pytest` to the test file.

- [ ] **Step 3: Run to verify fail**

Run: `uv run pytest tests/test_edl.py -v`
Expected: FAIL — import error.

- [ ] **Step 4: Write implementation**

```python
# src/autocut/stages/edl.py
from __future__ import annotations

import json
from pathlib import Path


def load_words(path: Path | str) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    words = []
    for seg in data.get("segments", []):
        words.extend(seg.get("words", []))
    return words


def is_filler(word: str, filler_words: list[str]) -> bool:
    w = word.strip(".,!?;:").lower()
    return any(f == w or w.startswith(f + "'") for f in filler_words)


def compute_keep_segments(words_json: str | Path, filler_words: list[str],
                          silence_threshold: float, max_silence: float,
                          min_keep_s: float = 0.5) -> list[tuple[float, float]]:
    words = [w for w in load_words(words_json) if not is_filler(w.get("word", ""), filler_words)]
    if not words:
        return []

    segs: list[tuple[float, float]] = []
    cur_start = words[0]["start"] - silence_threshold
    cur_end = words[0]["end"] + silence_threshold
    for w in words[1:]:
        gap = w["start"] - cur_end
        if gap > max_silence:                      # real break -> new segment
            if cur_end - cur_start >= min_keep_s:
                segs.append((cur_start, cur_end))
            cur_start = w["start"] - silence_threshold
            cur_end = w["end"] + silence_threshold
        else:                                      # bridge, keep audio continuous
            cur_end = w["end"] + silence_threshold
    if cur_end - cur_start >= min_keep_s:
        segs.append((cur_start, cur_end))
    return segs
```

- [ ] **Step 5: Run to verify pass**

Run: `uv run pytest tests/test_edl.py -v`
Expected: PASS (2 passed).

- [ ] **Step 6: Commit**

```bash
cd ~/Developer/autocut && git add -A && git commit -m "feat: EDL keep-segment computation"
```

---

## Task 7: Cut + transition stage (ffmpeg xfade)

**Files:**
- Create: `src/autocut/stages/cut.py`

- [ ] **Step 1: Write `cut.py`**

```python
# src/autocut/stages/cut.py
from __future__ import annotations

from pathlib import Path

from ..config import AppConfig
from ..utils import run


def _xfade_filter(segs: list[tuple[float, float]], dur: float) -> str:
    """Chain trim + xfade for a list of (start,end) segments."""
    n = len(segs)
    if n == 1:
        s, e = segs[0]
        return f"[0:v]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS[v]"
    # measure per-seg durations
    ds = [e - s for s, e in segs]
    parts = []
    for i, ((s, e), d) in enumerate(zip(segs, ds)):
        parts.append(f"[{i}:v]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS[v{i}]")
    # offset[i] = sum(ds[:i+1]) - i*dur
    offsets = []
    acc = 0.0
    for i, d in enumerate(ds):
        acc += d
        offsets.append(acc - (i + 1) * dur)
    chain = "".join(parts)
    xfades = ""
    prev_label = "v0"
    for i in range(1, n):
        label = f"x{i}"
        xfades += f"[{prev_label}][v{i}]xfade=transition=fade:duration={dur:.3f}:offset={offsets[i-1]:.3f}[{label}]"
        prev_label = label
    return chain + xfades[:-1]  # strip trailing newline semantics; join properly below
```

(Note: the string assembly above is illustrative of the math; the final function builds the filter graph exactly — offsets are start times of the xfade, and the last `[label]` is the output. Implement with explicit string joins and test the filter text in the smoke test.)

- [ ] **Step 2: Add a real `cut_video` function**

```python
def cut_video(video: Path, segs: list[tuple[float, float]], cfg: AppConfig, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "cut.mp4"
    if out.exists():
        return out
    if len(segs) == 1:
        s, e = segs[0]
        run(["ffmpeg", "-y", "-i", str(video),
             "-ss", f"{s:.3f}", "-to", f"{e:.3f}",
             "-c:v", "libx264", "-crf", "18", "-preset", "fast",
             "-c:a", "aac", "-b:a", "160k",
             "-movflags", "+faststart", str(out)])
        return out
    fc = _xfade_filter(segs, cfg.pipeline.transition_s)
    run(["ffmpeg", "-y", "-i", str(video),
         "-filter_complex", fc, "-map", "[vout]",
         "-c:v", "libx264", "-crf", "18", "-preset", "fast",
         "-c:a", "aac", "-b:a", "160k",
         "-movflags", "+faststart", str(out)])
    return out
```

(Update `_xfade_filter` to emit a final output label `[vout]`.)

- [ ] **Step 3: Smoke-test on real recording**

Use a prior transcript (`/tmp/ac-test/transcript/words.json`) and a real `.mov`:
```bash
uv run python -c "
from pathlib import Path
from autocut.config import load_config
from autocut.stages.edl import compute_keep_segments
from autocut.stages.cut import cut_video
cfg = load_config()
src = sorted(Path(cfg.recording_root).expanduser().rglob('*.mov'))[-1]
segs = compute_keep_segments('/tmp/ac-test/transcript/words.json', cfg.pipeline.filler_words, cfg.pipeline.silence_threshold_s, cfg.pipeline.max_silence_s)
print('segments:', segs)
out = cut_video(src, segs, cfg, Path('/tmp/ac-test/cut'))
print('cut:', out)
"
```

Expected: `cut.mp4` exists; `ffprobe` shows duration ≈ sum(segs) minus overlaps; visually crosses fade at cut points.

- [ ] **Step 4: Commit**

```bash
cd ~/Developer/autocut && git add -A && git commit -m "feat: ffmpeg cut + xfade transition stage"
```

---

## Task 8: Voiceover stage (OpenAI TTS)

**Files:**
- Create: `src/autocut/stages/voiceover.py`

- [ ] **Step 1: Write `voiceover.py`**

```python
# src/autocut/stages/voiceover.py
from __future__ import annotations

from pathlib import Path

from openai import OpenAI

from ..config import AppConfig


def generate_voiceover(script: str, cfg: AppConfig, out_dir: Path) -> Path:
    """Generate a VO track from script text. Returns mp3 path."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "voiceover.mp3"
    if out.exists():
        return out
    if not script.strip():
        raise ValueError("voiceover script is empty")
    client = OpenAI()
    with client.audio.speech.with_streaming_response.create(
        model=cfg.tts.model,
        voice=cfg.tts.voice,
        input=script,
        speed=cfg.tts.rate,
    ) as response:
        response.stream_to_file(out)
    return out
```

- [ ] **Step 2: Write a per-segment cue helper**

```python
def voiceover_cues(script: str, seg_times: list[tuple[float, float]], out_dir: Path) -> Path:
    """Split script roughly evenly across keep-segments -> simple timed SRT."""
    lines = [l for l in script.strip().splitlines() if l.strip()]
    if not lines:
        raise ValueError("script has no lines")
    cues: list[str] = []
    total = seg_times[-1][1] if seg_times else 1.0
    per = total / len(lines)
    for i, line in enumerate(lines):
        s = i * per
        e = min((i + 1) * per, total)
        cues.append(f"{i+1}\n{_srt(s)} --> {_srt(e)}\n{line}\n")
    out = out_dir / "voiceover.srt"
    out.write_text("\n".join(cues), encoding="utf-8")
    return out


def _srt(t: float) -> str:
    ms = int(round(t * 1000))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
```

- [ ] **Step 3: Verify (requires OPENAI_API_KEY)**

```bash
uv run python -c "
from pathlib import Path
from autocut.config import load_config
from autocut.stages.voiceover import generate_voiceover, voiceover_cues
cfg = load_config()
out = generate_voiceover('Hello and welcome back. Today we talk about automation.', cfg, Path('/tmp/ac-test/vo'))
print('vo:', out, out.stat().st_size, 'bytes')
print(voiceover_cues('Hello.\nToday we talk.', [(0,1.0),(1.0,2.0)], Path('/tmp/ac-test/vo')))
"
```

Expected: ~50-150KB mp3, an SRT printed with two cues.

- [ ] **Step 4: Commit**

```bash
cd ~/Developer/autocut && git add -A && git commit -m "feat: OpenAI TTS voiceover stage"
```

---

## Task 9: Music stage (sidechain ducking)

**Files:**
- Create: `src/autocut/stages/music.py`

- [ ] **Step 1: Write `music.py`**

```python
# src/autocut/stages/music.py
from __future__ import annotations

import random
from pathlib import Path

from ..config import AppConfig
from ..utils import run


def pick_track(music_root: Path, exclude: str | None = None) -> Path | None:
    files = sorted(p for p in music_root.rglob("*")
                   if p.suffix.lower() in {".mp3", ".m4a", ".wav", ".flac"})
    if not files:
        return None
    return random.choice([f for f in files if f.name != exclude] or files)


def add_music_bed(cut: Path, voice: Path | None, track: Path, cfg: AppConfig, out_dir: Path) -> Path:
    """Mix music under the (cut) audio, sidechain-ducked by voice if present."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "music.mp4"
    if out.exists():
        return out
    if voice is None:
        # simple: music at low volume under cut audio
        run(["ffmpeg", "-y",
             "-i", str(cut), "-i", str(track),
             "-filter_complex",
             "[1:a]volume=0.12[m];[0:a][m]amix=inputs=2:duration=first:dropout_transition=2[a]",
             "-map", "0:v", "-map", "[a]",
             "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", str(out)])
        return out
    # sidechain: music ducked by VO
    run(["ffmpeg", "-y",
         "-i", str(cut), "-i", str(track), "-i", str(voice),
         "-filter_complex",
         "[1:a]volume=0.9[m];"
         "[2:a]asplit=2[v1][v2];"
         "[m][v1]sidechaincompress=threshold=0.05:ratio=8:attack=20:release=400[m_duck];"
         "[v2]volume=1.0[vo];"
         "[0:a][m_duck][vo]amix=inputs=3:duration=first:normalize=0[a]",
         "-map", "0:v", "-map", "[a]",
         "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", str(out)])
    return out
```

- [ ] **Step 2: Smoke-test (music_root may be empty — make a test tone if so)**

```bash
mkdir -p ~/Music/Pipeline\ Music && ffmpeg -y -f lavfi -i "sine=frequency=440:duration=30" -af "volume=0.1" ~/Music/Pipeline\ Music/test-bed.wav
uv run python -c "
from pathlib import Path
from autocut.config import load_config
from autocut.stages.music import pick_track, add_music_bed
cfg = load_config()
track = pick_track(Path(cfg.music_root).expanduser())
print('track:', track)
out = add_music_bed(Path('/tmp/ac-test/cut/cut.mp4'), None, track, cfg, Path('/tmp/ac-test/music'))
print('music:', out)
"
```

Expected: `music.mp4` plays with quiet bed under dialogue.

- [ ] **Step 3: Commit**

```bash
cd ~/Developer/autocut && git add -A && git commit -m "feat: music bed with sidechain ducking"
```

---

## Task 10: Captions stage (SRT + burn-in)

**Files:**
- Create: `src/autocut/stages/captions.py`

- [ ] **Step 1: Write `captions.py`**

```python
# src/autocut/stages/captions.py
from __future__ import annotations

from pathlib import Path

from ..config import AppConfig
from ..utils import run
from .edl import load_words


def words_to_srt(words: list[dict], path: Path) -> Path:
    """Group words into subtitle lines (~8 words, max 3s)."""
    def ts(t: float) -> str:
        ms = int(round(t * 1000))
        h, rem = divmod(ms, 3600000)
        m, rem = divmod(rem, 60000)
        s, ms = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    lines: list[str] = []
    idx = 1
    buf: list[dict] = []
    start = None
    for w in words:
        if not buf:
            start = w["start"]
        buf.append(w)
        span = w["end"] - start
        if len(buf) >= 8 or span >= 3.0:
            text = " ".join(b["word"] for b in buf)
            lines.append(f"{idx}\n{ts(start)} --> {ts(w['end'])}\n{text}\n")
            idx += 1
            buf = []
    if buf:
        text = " ".join(b["word"] for b in buf)
        lines.append(f"{idx}\n{ts(start)} --> {ts(buf[-1]['end'])}\n{text}\n")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def burn_captions(video: Path, srt: Path, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "captioned.mp4"
    if out.exists():
        return out
    run(["ffmpeg", "-y", "-i", str(video),
         "-vf", f"subtitles='{srt}':force_style=FontName=Helvetica,FontSize=20,PrimaryColour=&HFFFFFF,OutlineColour=&H000000,Outline=1.2,Shadow=0.6,MarginV=36",
         "-c:v", "libx264", "-crf", "18", "-preset", "fast",
         "-c:a", "copy", "-movflags", "+faststart", str(out)])
    return out


def captions(words_json: Path, cfg: AppConfig, work_dir: Path) -> Path:
    srt = words_to_srt(load_words(words_json), work_dir / "captions.srt")
    return srt
```

- [ ] **Step 2: Smoke-test**

```bash
uv run python -c "
from pathlib import Path
from autocut.stages.captions import words_to_srt, burn_captions
from autocut.stages.edl import load_words
srt = words_to_srt(load_words('/tmp/ac-test/transcript/words.json'), Path('/tmp/ac-test/captions.srt'))
print(srt.read_text()[:400])
"
```

Expected: valid SRT with numbered cues. Burn-in test optional (needs a cut video).

- [ ] **Step 3: Commit**

```bash
cd ~/Developer/autocut && git add -A && git commit -m "feat: SRT + burn-in captions"
```

---

## Task 11: Render + QC + manifest

**Files:**
- Create: `src/autocut/stages/render.py`
- Create: `src/autocut/qc.py`

- [ ] **Step 1: Write `render.py`**

```python
# src/autocut/stages/render.py
from __future__ import annotations

from pathlib import Path

from ..config import AppConfig
from ..utils import run


def render_master(captioned: Path, out_dir: Path, cfg: AppConfig) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "master.mp4"
    if out.exists():
        return out
    h = cfg.pipeline.target_height
    run(["ffmpeg", "-y", "-i", str(captioned),
         "-vf", f"scale=-2:{h}",
         "-c:v", "libx264", "-crf", "18", "-preset", "slow",
         "-c:a", "aac", "-b:a", "192k",
         "-movflags", "+faststart", str(out)])
    return out


def render_vertical(master: Path, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "master-9x16.mp4"
    if out.exists():
        return out
    # 9:16 with blurred background fill
    run(["ffmpeg", "-y", "-i", str(master),
         "-filter_complex",
         "[0:v]split=2[bg][fg];"
         "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:5[b];"
         "[fg]scale=1080:1920:force_original_aspect_ratio=decrease[fp];"
         "[b][fp]overlay=(W-w)/2:(H-h)/2[v]",
         "-map", "[v]", "-map", "0:a?",
         "-c:v", "libx264", "-crf", "18", "-preset", "fast",
         "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)])
    return out
```

- [ ] **Step 2: Write `qc.py`**

```python
# src/autocut/qc.py
from __future__ import annotations

import json
from pathlib import Path

from .utils import run


def probe(path: Path) -> dict:
    res = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)])
    return json.loads(res.stdout)


def contact_sheet(video: Path, out_dir: Path, n: int = 4) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "contact-sheet.jpg"
    run(["ffmpeg", "-y", "-i", str(video),
         "-vf", f"fps=1/{n}:round=down,scale=480:-2,tile=1x{n}",
         "-frames:v", "1", str(out)])
    return out


def write_manifest(rec: object, artifacts: dict[str, Path], cfg: object, extra: dict | None = None) -> Path:
    """Write a JSON manifest describing source, stages, and rights/status."""
    manifest = {
        "source": str(rec.source),
        "project": str(rec.project_dir),
        "artifacts": {k: str(v) for k, v in artifacts.items()},
        "config": cfg.model_dump() if hasattr(cfg, "model_dump") else {},
        "music_rights": "local_library_review",
        "voice": "openai_tts_generated",
        "status": "private_review_ready",
        **(extra or {}),
    }
    out = rec.out_dir / "manifest.json"
    out.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return out
```

- [ ] **Step 3: Smoke-test QC on the master**

```bash
uv run python -c "
from pathlib import Path
from autocut.qc import probe, contact_sheet
p = Path('/tmp/ac-test/music/music.mp4')
print({k: v for k, v in probe(p)['format'].items() if k in ('duration','size')})
print(contact_sheet(p, Path('/tmp/ac-test/qc')))
"
```

Expected: duration/size printed; `contact-sheet.jpg` exists.

- [ ] **Step 4: Commit**

```bash
cd ~/Developer/autocut && git add -A && git commit -m "feat: render, QC probe, contact sheet, manifest"
```

---

## Task 12: Pipeline orchestrator + CLI

**Files:**
- Create: `src/autocut/pipeline.py`
- Create: `src/autocut/cli.py`
- Modify: `config.example.yaml`

- [ ] **Step 1: Write `pipeline.py`**

```python
# src/autocut/pipeline.py
from __future__ import annotations

from pathlib import Path

from .config import AppConfig
from .library import Recording
from .stages import captions, cut, edl, music, render, transcribe, voiceover
from .qc import contact_sheet, probe, write_manifest
from .utils import run


def run_pipeline(rec: Recording, cfg: AppConfig,
                 voiceover_script: str | None = None,
                 skip_music: bool = False,
                 skip_burn: bool = False) -> dict[str, Path]:
    video = rec.raw_dir / rec.source.name

    # 1. transcribe
    words_json = transcribe.transcribe(video, cfg, rec.work_dir / "transcript")

    # 2. edl
    segs = edl.compute_keep_segments(
        words_json, cfg.pipeline.filler_words,
        cfg.pipeline.silence_threshold_s, cfg.pipeline.max_silence_s,
    )
    (rec.work_dir / "edl" / "segments.json").write_text(
        __import__("json").dumps(segs), encoding="utf-8")

    # 3. cut
    cut_path = cut.cut_video(video, segs, cfg, rec.work_dir / "cut")

    # 4. voiceover (optional)
    vo_path = None
    if voiceover_script:
        vo_path = voiceover.generate_voiceover(voiceover_script, cfg, rec.work_dir / "voiceover")

    # 5. music
    music_path = cut_path
    if not skip_music:
        track = music.pick_track(Path(cfg.music_root).expanduser())
        if track is not None:
            music_path = music.add_music_bed(cut_path, vo_path, track, cfg, rec.work_dir / "music")

    # 6. captions
    cap_path = music_path
    if not skip_burn:
        srt = captions.words_to_srt(captions.load_words(words_json), rec.work_dir / "captions" / "captions.srt")
        cap_path = captions.burn_captions(music_path, srt, rec.work_dir / "captions")

    # 7. render
    master = render.render_master(cap_path, rec.out_dir, cfg)
    artifacts = {"master": master}
    if cfg.pipeline.make_vertical:
        artifacts["vertical"] = render.render_vertical(master, rec.out_dir)

    # 8. qc + manifest
    artifacts["contact_sheet"] = contact_sheet(master, rec.out_dir)
    write_manifest(rec, artifacts, cfg, {"probe": probe(master)["format"]})
    return artifacts
```

- [ ] **Step 2: Write `cli.py`**

```python
# src/autocut/cli.py
from __future__ import annotations

import sys
from pathlib import Path

import typer

from .config import load_config
from .ingest import find_new_sources, ingest_one, watch
from .library import Recording, project_for_source
from .pipeline import run_pipeline

app = typer.Typer(help="AutoCut: record a7II -> ingest -> AI edit.")


@app.command()
def ingest(once: bool = typer.Option(True, help="Copy all new recordings and exit")):
    """Copy new OBS recordings into the library."""
    cfg = load_config()
    if once:
        for src in find_new_sources(Path(cfg.recording_root).expanduser(), Path(cfg.library_root).expanduser()):
            print(f"ingest: {src.name} -> {ingest_one(src, cfg)}")
    else:
        watch(cfg, once=False)


@app.command()
def new(source: Path):
    """Create a project directory for a recording."""
    cfg = load_config()
    rec = Recording.create(Path(cfg.library_root).expanduser(), source)
    print(rec.project_dir)


@app.command()
def edit(source: Path,
         script: str | None = typer.Option(None, help="Path to voiceover script text"),
         no_music: bool = typer.Option(False, "--no-music"),
         no_burn: bool = typer.Option(False, "--no-burn")):
    """Run the full AI edit pipeline on a recording."""
    cfg = load_config()
    rec = Recording.create(Path(cfg.library_root).expanduser(), source)
    vo = Path(script).read_text(encoding="utf-8") if script else None
    artifacts = run_pipeline(rec, cfg, voiceover_script=vo, skip_music=no_music, skip_burn=no_burn)
    for k, v in artifacts.items():
        print(f"{k}: {v}")


@app.command()
def watch():
    """Watch the OBS recording root and ingest new files continuously."""
    cfg = load_config()
    watch(cfg, once=False)


@app.command()
def doctor():
    """Check all required tools and config."""
    cfg = load_config()
    checks = {
        "config": "ok",
        "ffmpeg": "ok" if _which("ffmpeg") else "MISSING",
        "whisper-cli": "ok" if Path(cfg.pipeline.whisper_cli).exists() else "MISSING",
        "model": "ok" if Path(cfg.pipeline.whisper_model).expanduser().exists() else "MISSING",
        "music_root": "ok" if Path(cfg.music_root).expanduser().exists() else "MISSING",
        "recording_root": "ok" if Path(cfg.recording_root).expanduser().exists() else "MISSING",
    }
    for k, v in checks.items():
        print(f"{k:16} {v}")
    if any(v != "ok" for v in checks.values()):
        sys.exit(1)


def _which(cmd: str) -> str | None:
    import shutil
    return shutil.which(cmd)


if __name__ == "__main__":
    app()
```

- [ ] **Step 3: Write `config.example.yaml`**

```yaml
recording_root: "~/Movies/OBS_Recordings"
library_root: "~/Movies/AutoCut"
music_root: "~/Music/Pipeline Music"
obs:
  host: "localhost"
  port: 4455
  password_env: "OBS_PASSWORD"
pipeline:
  whisper_cli: "/opt/homebrew/bin/whisper-cli"
  whisper_model: "~/Library/Application Support/MacVoiceInput/Models/ggml-base.en.bin"
  filler_words: ["uh", "um", "like", "you know", "actually", "basically", "so", "hmm", "er"]
  silence_threshold_s: 0.4
  max_silence_s: 1.5
  transition_s: 0.5
  captions_burn: true
  target_height: 1080
  make_vertical: true
tts:
  model: "gpt-4o-mini-tts"
  voice: "alloy"
  rate: 1.0
```

- [ ] **Step 4: Full end-to-end run**

```bash
cd ~/Developer/autocut && cp config.example.yaml config.yaml
uv run autocut doctor
uv run autocut ingest
uv run autocut edit "$(ls -t ~/Movies/OBS_Recordings/**/*.mov | head -1)"
```

Expected: `master.mp4`, `master-9x16.mp4`, `contact-sheet.jpg`, `manifest.json` under `~/Movies/AutoCut/<project>/out/`. Watch the master — dialogue clean, filler gone, music under voice, captions correct.

- [ ] **Step 5: Commit**

```bash
cd ~/Developer/autocut && git add -A && git commit -m "feat: pipeline orchestrator + CLI"
```

---

## Task 13: OpenCut handoff + README + gitignore check

**Files:**
- Modify: `src/autocut/qc.py` (add OpenCut builder call)
- Create: `README.md`

- [ ] **Step 1: Add OpenCut handoff to `qc.py`**

```python
def build_opencut(rec: object, artifacts: dict[str, Path]) -> Path | None:
    """Create an editable OpenCut project from the picture master (reuse edit-video skill)."""
    script = Path("/Users/connorodea/.claude/skills/edit-video/scripts/build_opencut_project.py")
    master = artifacts.get("master")
    if not master:
        return None
    out = rec.out_dir / "opencut-project"
    run(["python3", str(script), "--name", rec.project_dir.name,
         "--output-dir", str(out), "--picture", str(master)])
    return out
```

Call it in `run_pipeline` after the manifest, add `artifacts["opencut"] = out` when it succeeds.

- [ ] **Step 2: Write `README.md`**

```markdown
# AutoCut

Record a Sony a7II via HDMI capture card into OBS, auto-ingest the footage, and
run a local AI edit: filler/silence removal, voiceover (OpenAI TTS), music bed,
transitions, captions, and QC.

## Setup

1. `cp config.example.yaml config.yaml` and edit paths.
2. Recording side uses `sob` from `~/SonyCameraCapture2026` (see its README).
3. `uv sync`
4. `uv run autocut doctor`

## Record

```sh
sob go        # in ~/SonyCameraCapture2026
```

## Ingest + edit

```sh
uv run autocut ingest                      # copy new recordings to ~/Movies/AutoCut
uv run autocut edit <path-to-recording>    # full AI edit
uv run autocut edit <rec> --script notes.txt --no-music
```

## Watch mode

```sh
uv run autocut watch                       # continuous ingest
```

## Output

`~/Movies/AutoCut/<project>/out/` → `master.mp4`, `master-9x16.mp4`,
`contact-sheet.jpg`, `manifest.json`, `opencut-project/` (editable handoff).

## Rights

Music must be royalty-free in `music_root`. Voice is generated by OpenAI TTS.
Footage never leaves the machine except the TTS request.
```

- [ ] **Step 3: Full verify + commit**

Run: `cd ~/Developer/autocut && uv run pytest -v && uv run autocut doctor`
Expected: all tests PASS, doctor all `ok`.

```bash
cd ~/Developer/autocut && git add -A && git commit -m "docs: OpenCut handoff + README"
```

---

## Task 14: macOS menu bar / quick-start (optional stretch)

**Files:**
- Create: `src/autocut/menubar.py` (uses rumps, mirrors `sob menubar`)

- [ ] **Step 1: Add rumps dependency** to `pyproject.toml` (`rumps>=0.4`), `uv sync`.

- [ ] **Step 2: Write minimal menubar app**

```python
# src/autocut/menubar.py
import rumps


class AutoCutBar(rumps.App):
    def __init__(self):
        super().__init__("AutoCut")
        self.menu = [
            rumps.MenuItem("Ingest now", callback=self.do_ingest),
            rumps.MenuItem("Edit latest", callback=self.do_edit),
            rumps.MenuItem("Open output", callback=self.do_open),
        ]

    def do_ingest(self, _):
        from .cli import ingest as run_ingest
        run_ingest()

    def do_edit(self, _):
        from .cli import edit as run_edit
        import subprocess
        out = subprocess.run(["ls", "-t", "~/Movies/OBS_Recordings"], capture_output=True, text=True).stdout
        run_edit(out.splitlines()[0])

    def do_open(self, _):
        import subprocess
        subprocess.run(["open", "~/Movies/AutoCut"])


def main():
    AutoCutBar().run()


if __name__ == "__main__":
    main()
```

- [ ] **Step 3: Manual verify**

Run: `uv run python -m autocut.menubar`
Expected: menubar icon appears with the three items; clicking works.
(Note: menu bar apps run forever — this is the "quick record/edit" entry point.)

- [ ] **Step 4: Commit**

```bash
cd ~/Developer/autocut && git add -A && git commit -m "feat: optional menubar quick-start"
```

---

## Task 15: Wire `sob` into AutoCut (optional convenience)

**Files:**
- Modify: `src/autocut/cli.py` (add `record` command)

- [ ] **Step 1: Add `record` command**

```python
@app.command()
def record(seconds: float = typer.Option(0.0, help="Stop after N seconds (0 = manual Ctrl+C)")):
    """Start an OBS recording via sob, then auto-ingest + edit when done."""
    import subprocess, time
    subprocess.run(["sob", "go"])
    ...
```

(Implementation detail: `sob go` attaches an interactive dashboard; in practice call `sob start`, wait `seconds`, then `sob stop`, then `autocut ingest` + pick the newest file. This command is a convenience wrapper — keep it thin and test manually.)

- [ ] **Step 2: Manual verify**

Run: `uv run autocut record --seconds 15`
Expected: OBS records 15s, stops, file ingests into `~/Movies/AutoCut/`.

- [ ] **Step 3: Commit**

```bash
cd ~/Developer/autocut && git add -A && git commit -m "feat: record command wrapping sob"
```

---

## Self-Review

**Spec coverage:**
- Record self on Sony a7II → Task 0 (`sob` + OBS + capture card + Rode).
- Automatically pull footage into a system → Task 4 (watch/ingest) + Task 12 `watch` command.
- AI to edit → Task 5-7 (transcribe, EDL, cut/transitions).
- Create voiceovers → Task 8 (OpenAI TTS).
- Add music → Task 9 (local library + sidechain ducking).
- Transitions → Task 7 (xfade).
- QC/verification → Task 11 (probe, contact sheet, manifest) + Task 13 (OpenCut handoff).

**Placeholder scan:** The `record` command (Task 15) is intentionally thin with a note — it is a convenience wrapper around an existing, working `sob` flow, and the plan marks the exact integration caveat (`sob go` is interactive). No other TBD/TODO remains.

**Type consistency:** `Recording` dataclass (`source`, `project_dir`, `raw_dir`, `work_dir`, `out_dir`) is used consistently across `library.py`, `pipeline.py`, `qc.py`. `compute_keep_segments` signature matches between Task 6 and its calls in Task 12. `run_pipeline(rec, cfg, voiceover_script, skip_music, skip_burn)` matches the CLI call in Task 12.
```

---

## Deviations & Additions (executed 2026-08-16)

All tasks above are implemented and verified. Deviations from the original plan, recorded so future sessions don't redo them:

### Whisper schema (Task 5/6)
- `whisper-cli -ojf` (not `-oj`) is required for word timestamps. Output lives under `transcription[*].tokens[*]` with `offsets.from/to` in **milliseconds**; control tokens `[_BEG_]`/`[_TT_*]` must be filtered. `-oj` gives only segment-level text.
- whisper-cli needs a **16 kHz mono WAV**; it silently produces no output on mp4/mov input. The transcribe stage converts via ffmpeg first.

### ffmpeg build limits (Task 10)
- Homebrew ffmpeg 8.1/9.0 has **no libass** → no `subtitles`/`drawtext` filters. Captions are burned via ImageMagick PNG overlays chained with ffmpeg `overlay` + `enable='between(t,a,b)'`. Requires `-shortest` (looped image inputs never end) and `-loop 1` per image.

### OpenShot integration (added — user chose Full libopenshot)
- Repos: `~/Developer/openshot/{openshot-qt,libopenshot,libopenshot-audio}` (openshot-qt = connorodea fork; libopenshot + audio = upstream).
- **Build recipe (macOS 26, arm64):**
  - `brew install swig qt opencv@4 zeromq cppzmq libomp` (ffmpeg already present; opencv 5 breaks libopenshot, use opencv@4).
  - libopenshot-audio: remove `"-framework AGL"` from `CMakeLists.txt` (AGL removed from macOS 26 SDK; no symbols used). Prefix `/opt/homebrew`.
  - libopenshot: `-DENABLE_RUBY=0` (Ruby bindings fail on macOS 26), `-DENABLE_OPENCV=ON -DENABLE_MAGICK=OFF`, `-DCMAKE_PREFIX_PATH="/opt/homebrew;/opt/homebrew/opt/opencv@4"`, and OpenMP flags pointing at keg-only libomp (`-DOpenMP_C_FLAGS="-Xpreprocessor -fopenmp" -DOpenMP_omp_LIBRARY=/opt/homebrew/opt/libomp/lib/libomp.dylib` + `-I` include).
  - **FFmpeg 9 API patch** in `src/FFmpegWriter.cpp`: replace `codec->supported_samplerates`, `codec->ch_layouts`, `codec->sample_fmts`, `codec->pix_fmts` with `avcodec_get_supported_config(...)` (guarded `#if LIBAVCODEC_VERSION_MAJOR >= 62`). Also fixed an inverted `av_channel_layout_compare` branch.
  - Python bindings are **Python 3.14-only** (`/opt/homebrew/python/_openshot.so` + `openshot.py`). AutoCut shells out to `/opt/homebrew/bin/python3.14` via `scripts/render_openshot.py` (never import from uv's 3.13 venv).
  - **GC crash**: clips added to a `Timeline` must be retained (`tl._clips.append(clip)`); libopenshot holds raw C++ pointers and dereferences collected clips → SIGSEGV/SIGBUS in `Timeline::GetFrame`.
  - `tl.GetMaxFrame()` over-reports (1830 for a 60-frame clip) — compute total frames from the EDL segments instead.
- Render backend toggle: `config.yaml` → `pipeline.render_backend: ffmpeg | openshot`. OpenShot path builds a multi-track Timeline (picture + VO + music) and writes an OpenShot `.osp` project for GUI editing.
- `.osp` is written from the job spec in pure Python (SWIG `Json` class is not exported).
- libopenshot/libopenshot-audio source patches are committed locally (see their git logs).

### Recording layer (Task 0)
- OBS 32 websocket config lives in `~/Library/Application Support/obs-studio/global.ini` under `[General]` (`WSEnabled`, `WSAuthEnabled`, `WSPassword`, `WSPort`, `WSAlertsEnabled`) — not the legacy `plugin_config/obs-websocket/config.json`. Password already in `~/SonyCameraCapture2026/.env`.
- `sob doctor`/`autosetup` all pass; sources + scenes wired. Only remaining manual step: pick the physical device in OBS Properties (Sony Camera → Guermok USB3 Video, Microphone → Wireless MICRO).

### Known limitation
- OpenCut handoff (`build_opencut_project.py`) still fails at its web-app `createCanvasSurface` step; AutoCut catches it and skips gracefully. The libopenshot `.osp` is the working editable-handoff path.
