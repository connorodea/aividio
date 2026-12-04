"""Pipeline context — shared mutable state flowing through pipeline stages."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from vidmation.config.profiles import ChannelProfile
from vidmation.models.video import VideoFormat


@dataclass
class PipelineContext:
    """Shared mutable state that flows through every pipeline stage.

    Each stage reads what it needs and writes its outputs here.  The context
    can be serialised to JSON so a pipeline can be resumed from the last
    successful stage after a failure.
    """

    video_id: str
    channel_profile: ChannelProfile
    topic: str
    format: VideoFormat
    work_dir: Path

    # --- Channel linkage (multi-channel SaaS) ---
    channel_id: str | None = None  # DB Channel UUID for per-channel OAuth

    # --- Accumulated during pipeline ---
    script: dict | None = None
    voiceover_path: Path | None = None
    voiceover_duration: float | None = None
    word_timestamps: list[dict] | None = None
    media_clips: list[dict] | None = None  # [{path, paths, section_index, type, clip_count}]
    music_path: Path | None = None
    final_video_path: Path | None = None
    thumbnail_path: Path | None = None

    # --- Source-video clipping (CLIP_FROM_SOURCE / clipsmachine) ---
    source_video: str | None = None        # URL or local path to clip
    clip_options: dict | None = None       # overrides: num_clips, reframe, captions, ...
    clip_files: list[str] = field(default_factory=list)  # produced clip paths

    # --- State tracking ---
    current_stage: str = ""
    completed_stages: list[str] = field(default_factory=list)
    upload_only: bool = False
    youtube_channel_id: str | None = None
    youtube_video_id: str | None = None

    # ------------------------------------------------------------------
    # Serialisation helpers (for resume / debugging)
    # ------------------------------------------------------------------

    def restore_progress(self) -> None:
        """Load artifacts for this video while retaining the current channel binding."""
        data = json.loads((self.work_dir / "pipeline_context.json").read_text(encoding="utf-8"))
        if data.get("video_id") != self.video_id or data.get("channel_id") not in (None, self.channel_id):
            raise ValueError("Checkpoint belongs to a different video or channel")
        for key in ("script", "voiceover_duration", "word_timestamps", "media_clips", "completed_stages"):
            if key in data:
                setattr(self, key, data[key])
        for key in ("voiceover_path", "music_path", "final_video_path", "thumbnail_path"):
            if data.get(key):
                setattr(self, key, Path(data[key]))

    def to_dict(self) -> dict[str, Any]:
        """Serialise context to a JSON-safe dictionary."""
        data = asdict(self)
        # Convert Path objects to strings
        for key, value in data.items():
            if isinstance(value, Path):
                data[key] = str(value)
        # Convert nested Path values in media_clips
        if data.get("media_clips"):
            for clip in data["media_clips"]:
                if "path" in clip and isinstance(clip["path"], Path):
                    clip["path"] = str(clip["path"])
                # Also convert paths in the multi-clip "paths" list
                if "paths" in clip and isinstance(clip["paths"], list):
                    clip["paths"] = [
                        str(p) if isinstance(p, Path) else p
                        for p in clip["paths"]
                    ]
        # VideoFormat enum -> value
        if isinstance(data.get("format"), VideoFormat):
            data["format"] = data["format"].value
        elif hasattr(data.get("format"), "value"):
            data["format"] = data["format"]
        return data

    def to_json(self) -> str:
        """Serialise context to a JSON string."""
        return json.dumps(self.to_dict(), indent=2, default=str)

    def save(self, path: Path | None = None) -> Path:
        """Persist context to a JSON file inside the work directory.

        Returns:
            The path to the saved file.
        """
        target = path or (self.work_dir / "pipeline_context.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json(), encoding="utf-8")
        return target
