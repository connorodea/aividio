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
    "social-resize": "video_studio.tools.image_basic:SocialResizeTool",
    "checkerboard": "video_studio.tools.image_basic:CheckerboardTool",
    "color-extract": "video_studio.tools.image_basic:ColorExtractTool",
    "coordinate-find": "video_studio.tools.image_basic:CoordinateFindTool",
    "speech-bubble": "video_studio.tools.image_basic:SpeechBubbleTool",
    "image-board": "video_studio.tools.image_basic:ImageBoardTool",
    "bg-remove-image": "video_studio.tools.segment:BgRemoveImageTool",
    "bg-remove-product": "video_studio.tools.segment:BgRemoveProductTool",
    "bg-remove-video": "video_studio.tools.segment:BgRemoveVideoTool",
    "video-mask": "video_studio.tools.segment:VideoMaskTool",
    "text-behind-subject": "video_studio.tools.segment:TextBehindSubjectTool",
    "video-upscale": "video_studio.tools.enhance:VideoUpscaleTool",
    "frame-interpolate": "video_studio.tools.enhance:FrameInterpolateTool",
    "depth-map": "video_studio.tools.enhance:DepthMapTool",
    "pose-map": "video_studio.tools.enhance:PoseMapTool",
    "noise-remove": "video_studio.tools.enhance:NoiseRemoveTool",
    "stem-split": "video_studio.tools.audio_ai:StemSplitTool",
    "vocal-remove": "video_studio.tools.audio_ai:VocalRemoveTool",
    "transcribe": "video_studio.tools.audio_ai:TranscribeTool",
    "tts": "video_studio.tools.audio_ai:TTSTool",
    "voice-convert": "video_studio.tools.audio_ai:VoiceConvertTool",
    "sfx-generate": "video_studio.tools.audio_ai:SfxGenerateTool",
    "beat-analyze": "video_studio.tools.beats:BeatAnalyzeTool",
    "happywan-generate": "video_studio.tools.happywan:HappyWanGenerate",
    "happywan-animate": "video_studio.tools.happywan:HappyWanAnimate",
    "happywan-edit": "video_studio.tools.happywan:HappyWanEdit",
    "happywan-reference": "video_studio.tools.happywan:HappyWanReference",
    "bg-extend": "video_studio.tools.generative:BgExtendTool",
    "object-remove": "video_studio.tools.generative:ObjectRemoveTool",
    "object-remove-video": "video_studio.tools.generative:ObjectRemoveVideoTool",
    "talking-photo": "video_studio.tools.generative:TalkingPhotoTool",
    "post-recipe": "video_studio.tools.post_tools:PostRecipeTool",
    "post-transition": "video_studio.tools.post_tools:PostTransitionTool",
    "post-split-screen": "video_studio.tools.post_tools:PostSplitScreenTool",
    "post-title-card": "video_studio.tools.post_tools:PostTitleCardTool",
    "post-lower-third": "video_studio.tools.post_tools:PostLowerThirdTool",
    "post-soundscape": "video_studio.tools.post_tools:PostSoundscapeTool",
    "audio-spectrogram": "video_studio.tools.post_tools:AudioSpectrogramTool",
}
# fmt: on


def get_tool(name: str, *, tenant_id: object | None = None, settings: object | None = None) -> Tool:
    """Instantiate a registered tool lazily by its kebab-case name, optionally binding tenant context."""
    spec = TOOLS[name]
    mod_name, _, cls_name = spec.partition(":")
    mod = importlib.import_module(mod_name)
    cls = getattr(mod, cls_name)
    tool = cls()
    if tenant_id is not None and hasattr(tool, "bind_tenant"):
        tool.bind_tenant(tenant_id, settings=settings)
    return tool
