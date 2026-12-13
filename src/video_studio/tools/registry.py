"""Registry of media tools. Each lane adds its own entries to TOOLS (one line per tool)."""

from __future__ import annotations

import importlib

from video_studio.tools.base import Tool

# fmt: off
TOOLS: dict[str, str] = {
    "video-trim": "video_studio.tools.video_basic:VideoTrimTool",
    "clip-merge": "video_studio.tools.video_basic:ClipMergeTool",
    "speed-ramp": "video_studio.tools.video_basic:SpeedRampTool",
    "frame-extract": "video_studio.tools.video_basic:FrameExtractTool",
    "extract-audio": "video_studio.tools.video_basic:ExtractAudioTool",
    "audio-separate": "video_studio.tools.video_basic:AudioSeparateTool",
    "color-correct": "video_studio.tools.video_basic:ColorCorrectTool",
    "video-diff": "video_studio.tools.video_basic:VideoDiffTool",
}
# fmt: on


def get_tool(name: str) -> Tool:
    """Instantiate a registered tool lazily by its kebab-case name. Raises KeyError if unknown."""
    spec = TOOLS[name]
    mod_name, _, cls_name = spec.partition(":")
    mod = importlib.import_module(mod_name)
    cls = getattr(mod, cls_name)
    return cls()
