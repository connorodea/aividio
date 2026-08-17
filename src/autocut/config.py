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
    filler_words: list[str] = Field(
        default_factory=lambda: [
            "uh",
            "um",
            "like",
            "you know",
            "actually",
            "basically",
            "so",
            "hmm",
            "er",
        ]
    )
    silence_threshold_s: float = 0.4
    max_silence_s: float = 1.5
    transition_s: float = 0.5
    captions_burn: bool = True
    target_height: int = 1080
    make_vertical: bool = True
    render_backend: str = "ffmpeg"  # "ffmpeg" | "openshot"
    openshot_python: str = "/opt/homebrew/bin/python3.14"
    openshot_script: str = "~/Developer/autocut/scripts/render_openshot.py"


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
    candidates = (
        [path]
        if path
        else [
            Path.cwd() / "config.yaml",
            expand_path("~/.config/autocut/config.yaml"),
        ]
    )
    for c in candidates:
        if c and c.exists():
            raw = yaml.safe_load(c.read_text(encoding="utf-8"))
            return AppConfig.model_validate(raw or {})
    raise ConfigError(
        f"config.yaml not found. Searched: {[str(c) for c in candidates if c]}"
    )
