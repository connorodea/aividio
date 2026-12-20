"""
DaVinci Resolve Studio 21.2+ Bespoke GPU Fusion Macro Registry & Node Generator
(`piq_resolve_subagent/fusion_node_generator.py`, v2.2.0)

Provides deterministic channel-aware preset resolution and GPU-accelerated `.setting` Lua
composition templates for `Power In Question` (`power_in_question`) and `6ixInsider` (`six_insider`).

All 6 presets use:
- Concatenated GPU `Transform` matrices (`FlattenTransform = 1`) with high-order resampling (`FilterMethod = 6`)
- Smooth cubic `BezierSpline` easing (`LH` / `RH` control handles, `Flags = { Linear = false, Smooth = true }`)
- Mathematically verified overscan bounds so lateral/rostrum motion never exposes black frame edges
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_FUSION_ASSETS_DIR: Path = Path(__file__).resolve().parent.parent / "assets" / "fusion"

FUSION_PRESET_NAMES: Tuple[str, ...] = (
    "gpu_subtle_push_in",
    "gpu_subtle_pull_out",
    "gpu_impact_punch",
    "gpu_document_rostrum_drift",
    "gpu_parallax_pan_right",
    "gpu_six_insider_hud_focus",
)


@dataclass(frozen=True)
class FusionPresetSpec:
    preset_id: str
    operator_name: str
    description: str
    supported_channels: Tuple[str, ...]
    default_fps: int
    min_overscan_size: float
    max_overscan_size: float
    has_vignette: bool = False
    flatten_transform: bool = True
    spline_eased: bool = True

    @property
    def filename(self) -> str:
        return f"{self.preset_id}.setting"


FUSION_PRESET_REGISTRY: Dict[str, FusionPresetSpec] = {
    "gpu_subtle_push_in": FusionPresetSpec(
        preset_id="gpu_subtle_push_in",
        operator_name="GPUSubtlePushIn",
        description="Restrained S-curve Bezier optical push-in (1.000 -> 1.045) for spine B-roll.",
        supported_channels=("power_in_question", "six_insider"),
        default_fps=30,
        min_overscan_size=1.0,
        max_overscan_size=1.045,
        has_vignette=False,
    ),
    "gpu_subtle_pull_out": FusionPresetSpec(
        preset_id="gpu_subtle_pull_out",
        operator_name="GPUSubtlePullOut",
        description="Restrained S-curve Bezier optical pull-out (1.045 -> 1.000) for establishing reveals.",
        supported_channels=("power_in_question", "six_insider"),
        default_fps=30,
        min_overscan_size=1.0,
        max_overscan_size=1.045,
        has_vignette=False,
    ),
    "gpu_impact_punch": FusionPresetSpec(
        preset_id="gpu_impact_punch",
        operator_name="GPUImpactPunch",
        description="Kinetic Bezier punch-in with smooth follow-through drift (1.000 -> 1.062 -> 1.074) for hooks and soundbites.",
        supported_channels=("power_in_question", "six_insider"),
        default_fps=30,
        min_overscan_size=1.0,
        max_overscan_size=1.074,
        has_vignette=False,
    ),
    "gpu_document_rostrum_drift": FusionPresetSpec(
        preset_id="gpu_document_rostrum_drift",
        operator_name="GPUDocumentRostrumDrift",
        description="Smooth optical rostrum scan + GPU inverted EllipseMask perimeter vignette for primary filings.",
        supported_channels=("power_in_question", "six_insider"),
        default_fps=30,
        min_overscan_size=1.05,
        max_overscan_size=1.085,
        has_vignette=True,
    ),
    "gpu_parallax_pan_right": FusionPresetSpec(
        preset_id="gpu_parallax_pan_right",
        operator_name="GPUParallaxPanRight",
        description="Cinematic overscan-safe lateral evidence and architectural camera pan right.",
        supported_channels=("power_in_question", "six_insider"),
        default_fps=30,
        min_overscan_size=1.08,
        max_overscan_size=1.095,
        has_vignette=False,
    ),
    "gpu_six_insider_hud_focus": FusionPresetSpec(
        preset_id="gpu_six_insider_hud_focus",
        operator_name="GPUSixInsiderHudFocus",
        description="Crisp 60fps HUD-safe analytical focus zoom + subtle vertical tracking hold for 6ixInsider.",
        supported_channels=("six_insider", "power_in_question"),
        default_fps=60,
        min_overscan_size=1.02,
        max_overscan_size=1.096,
        has_vignette=False,
    ),
}

CHANNEL_PRESET_ROTATION: Dict[str, Tuple[str, ...]] = {
    "power_in_question": (
        "gpu_subtle_push_in",
        "gpu_subtle_pull_out",
        "gpu_parallax_pan_right",
    ),
    "six_insider": (
        "gpu_six_insider_hud_focus",
        "gpu_subtle_push_in",
        "gpu_parallax_pan_right",
        "gpu_subtle_pull_out",
    ),
}

_MOTION_STYLE_ALIASES: Dict[str, str] = {
    "restrained_push": "gpu_subtle_push_in",
    "push_in": "gpu_subtle_push_in",
    "subtle_push_in": "gpu_subtle_push_in",
    "restrained_pull": "gpu_subtle_pull_out",
    "pull_out": "gpu_subtle_pull_out",
    "subtle_pull_out": "gpu_subtle_pull_out",
    "impact_punch": "gpu_impact_punch",
    "punch_in": "gpu_impact_punch",
    "hook_punch": "gpu_impact_punch",
    "rostrum": "gpu_document_rostrum_drift",
    "rostrum_drift": "gpu_document_rostrum_drift",
    "document_drift": "gpu_document_rostrum_drift",
    "document_rostrum": "gpu_document_rostrum_drift",
    "still_exhibit": "gpu_document_rostrum_drift",
    "parallax_pan": "gpu_parallax_pan_right",
    "parallax_pan_right": "gpu_parallax_pan_right",
    "pan_right": "gpu_parallax_pan_right",
    "hud_focus": "gpu_six_insider_hud_focus",
    "six_insider_hud_focus": "gpu_six_insider_hud_focus",
    "analytical_zoom": "gpu_six_insider_hud_focus",
    "zoom_loupe": "gpu_six_insider_hud_focus",
}


def normalize_channel_id(channel: str) -> str:
    raw = (channel or "").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in ("six_insider", "6ixinsider", "6ix_insider", "gaming"):
        return "six_insider"
    return "power_in_question"


def normalize_preset_id(preset_name: str) -> str:
    cleaned = (preset_name or "").strip()
    if cleaned.lower().endswith(".setting"):
        cleaned = cleaned[:-8]
    cleaned = cleaned.strip().lower().replace("-", "_")
    if cleaned in FUSION_PRESET_REGISTRY:
        return cleaned
    if cleaned in _MOTION_STYLE_ALIASES:
        return _MOTION_STYLE_ALIASES[cleaned]
    return ""


def resolve_fusion_preset(
    channel_id: str = "power_in_question",
    beat_index: int = 0,
    *,
    preset: str = "",
    motion_style: str = "",
    is_document: bool = False,
    is_hook: bool = False,
    is_hud: bool = False,
    previous_preset: str = "",
) -> str:
    """
    Deterministically resolves a registered DaVinci Fusion 21.2 GPU `.setting` preset ID
    for both `Power In Question` and `6ixInsider`, avoiding static back-to-back repeats.
    """
    explicit = normalize_preset_id(preset)
    if explicit:
        return explicit

    norm_channel = normalize_channel_id(channel_id)
    prev_norm = normalize_preset_id(previous_preset)

    if is_hook:
        return "gpu_impact_punch"

    if norm_channel == "six_insider" and is_hud:
        return "gpu_six_insider_hud_focus"

    if is_document:
        return "gpu_document_rostrum_drift"

    styled = normalize_preset_id(motion_style)
    if styled:
        if norm_channel == "six_insider" and motion_style.strip().lower() in ("analytical_focus", "gameplay_hud"):
            return "gpu_six_insider_hud_focus"
        return styled

    rotation = CHANNEL_PRESET_ROTATION[norm_channel]
    idx = max(0, int(beat_index)) % len(rotation)
    candidate = rotation[idx]
    if prev_norm and candidate == prev_norm and len(rotation) > 1:
        candidate = rotation[(idx + 1) % len(rotation)]
    return candidate


def resolve_fusion_preset_path(
    preset_or_motion: str = "",
    channel_id: str = "power_in_question",
    assets_dir: Optional[Path] = None,
    beat_index: int = 0,
    **kwargs: Any,
) -> Optional[Path]:
    base_dir = Path(assets_dir) if assets_dir is not None else DEFAULT_FUSION_ASSETS_DIR
    preset_id = resolve_fusion_preset(
        channel_id=channel_id,
        beat_index=beat_index,
        preset=preset_or_motion,
        motion_style=preset_or_motion,
        **kwargs,
    )
    candidate = base_dir / f"{preset_id}.setting"
    return candidate if candidate.exists() else None


_SETTING_TEMPLATES: Dict[str, str] = {
    "gpu_subtle_push_in": """{
\tTools = ordered() {
\t\tMediaIn1 = MediaIn {
\t\t\tExtentSet = true,
\t\t\tInputs = {
\t\t\t\tGlobalIn = Input { Value = 0, },
\t\t\t\tGlobalOut = Input { Value = 359, },
\t\t\t\tLayer = Input { Value = "0", },
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 110, 120 } },
\t\t},
\t\tGPUSubtlePushIn = Transform {
\t\t\tCtrlWZoom = false,
\t\t\tNameSet = true,
\t\t\tInputs = {
\t\t\t\tCenter = Input { Value = { 0.5, 0.5 }, },
\t\t\t\tSize = Input {
\t\t\t\t\tSourceOp = "GPUSubtlePushInSize",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t\tFlattenTransform = Input { Value = 1, },
\t\t\t\tFilterMethod = Input { Value = 6, },
\t\t\t\tInput = Input {
\t\t\t\t\tSourceOp = "MediaIn1",
\t\t\t\t\tSource = "Output",
\t\t\t\t},
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 260, 120 } },
\t\t},
\t\tGPUSubtlePushInSize = BezierSpline {
\t\t\tSplineColor = { Red = 90, Green = 200, Blue = 216 },
\t\t\tNameSet = true,
\t\t\tKeyFrames = {
\t\t\t\t[0] = { 1.0, RH = { 50, 1.0 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[150] = { 1.045, LH = { 100, 1.045 }, Flags = { Linear = false, Smooth = true } }
\t\t\t}
\t\t},
\t\tMediaOut1 = MediaOut {
\t\t\tInputs = {
\t\t\t\tIndex = Input { Value = "0", },
\t\t\t\tInput = Input {
\t\t\t\t\tSourceOp = "GPUSubtlePushIn",
\t\t\t\t\tSource = "Output",
\t\t\t\t},
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 420, 120 } },
\t\t}
\t}
}
""",
    "gpu_subtle_pull_out": """{
\tTools = ordered() {
\t\tMediaIn1 = MediaIn {
\t\t\tExtentSet = true,
\t\t\tInputs = {
\t\t\t\tGlobalIn = Input { Value = 0, },
\t\t\t\tGlobalOut = Input { Value = 359, },
\t\t\t\tLayer = Input { Value = "0", },
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 110, 120 } },
\t\t},
\t\tGPUSubtlePullOut = Transform {
\t\t\tCtrlWZoom = false,
\t\t\tNameSet = true,
\t\t\tInputs = {
\t\t\t\tCenter = Input { Value = { 0.5, 0.5 }, },
\t\t\t\tSize = Input {
\t\t\t\t\tSourceOp = "GPUSubtlePullOutSize",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t\tFlattenTransform = Input { Value = 1, },
\t\t\t\tFilterMethod = Input { Value = 6, },
\t\t\t\tInput = Input {
\t\t\t\t\tSourceOp = "MediaIn1",
\t\t\t\t\tSource = "Output",
\t\t\t\t},
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 260, 120 } },
\t\t},
\t\tGPUSubtlePullOutSize = BezierSpline {
\t\t\tSplineColor = { Red = 234, Green = 178, Blue = 91 },
\t\t\tNameSet = true,
\t\t\tKeyFrames = {
\t\t\t\t[0] = { 1.045, RH = { 50, 1.045 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[150] = { 1.0, LH = { 100, 1.0 }, Flags = { Linear = false, Smooth = true } }
\t\t\t}
\t\t},
\t\tMediaOut1 = MediaOut {
\t\t\tInputs = {
\t\t\t\tIndex = Input { Value = "0", },
\t\t\t\tInput = Input {
\t\t\t\t\tSourceOp = "GPUSubtlePullOut",
\t\t\t\t\tSource = "Output",
\t\t\t\t},
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 420, 120 } },
\t\t}
\t}
}
""",
    "gpu_impact_punch": """{
\tTools = ordered() {
\t\tMediaIn1 = MediaIn {
\t\t\tExtentSet = true,
\t\t\tInputs = {
\t\t\t\tGlobalIn = Input { Value = 0, },
\t\t\t\tGlobalOut = Input { Value = 359, },
\t\t\t\tLayer = Input { Value = "0", },
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 110, 120 } },
\t\t},
\t\tGPUImpactPunch = Transform {
\t\t\tCtrlWZoom = false,
\t\t\tNameSet = true,
\t\t\tInputs = {
\t\t\t\tCenter = Input { Value = { 0.5, 0.5 }, },
\t\t\t\tSize = Input {
\t\t\t\t\tSourceOp = "GPUImpactPunchSize",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t\tFlattenTransform = Input { Value = 1, },
\t\t\t\tFilterMethod = Input { Value = 6, },
\t\t\t\tInput = Input {
\t\t\t\t\tSourceOp = "MediaIn1",
\t\t\t\t\tSource = "Output",
\t\t\t\t},
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 260, 120 } },
\t\t},
\t\tGPUImpactPunchSize = BezierSpline {
\t\t\tSplineColor = { Red = 255, Green = 92, Blue = 92 },
\t\t\tNameSet = true,
\t\t\tKeyFrames = {
\t\t\t\t[0] = { 1.0, RH = { 4, 1.0 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[18] = { 1.062, LH = { 10, 1.06 }, RH = { 52, 1.066 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[120] = { 1.074, LH = { 86, 1.074 }, Flags = { Linear = false, Smooth = true } }
\t\t\t}
\t\t},
\t\tMediaOut1 = MediaOut {
\t\t\tInputs = {
\t\t\t\tIndex = Input { Value = "0", },
\t\t\t\tInput = Input {
\t\t\t\t\tSourceOp = "GPUImpactPunch",
\t\t\t\t\tSource = "Output",
\t\t\t\t},
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 420, 120 } },
\t\t}
\t}
}
""",
    "gpu_document_rostrum_drift": """{
\tTools = ordered() {
\t\tMediaIn1 = MediaIn {
\t\t\tExtentSet = true,
\t\t\tInputs = {
\t\t\t\tGlobalIn = Input { Value = 0, },
\t\t\t\tGlobalOut = Input { Value = 359, },
\t\t\t\tLayer = Input { Value = "0", },
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 110, 120 } },
\t\t},
\t\tGPUDocumentRostrumDrift = Transform {
\t\t\tCtrlWZoom = false,
\t\t\tNameSet = true,
\t\t\tInputs = {
\t\t\t\tCenter = Input {
\t\t\t\t\tSourceOp = "GPUDocumentRostrumCenter",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t\tSize = Input {
\t\t\t\t\tSourceOp = "GPUDocumentRostrumSize",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t\tFlattenTransform = Input { Value = 1, },
\t\t\t\tFilterMethod = Input { Value = 6, },
\t\t\t\tInput = Input {
\t\t\t\t\tSourceOp = "MediaIn1",
\t\t\t\t\tSource = "Output",
\t\t\t\t},
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 260, 120 } },
\t\t},
\t\tGPUDocumentRostrumCenter = XYPath {
\t\t\tShowKeyPoints = false,
\t\t\tDrawMode = "ModifyOnly",
\t\t\tCtrlWZoom = false,
\t\t\tNameSet = true,
\t\t\tInputs = {
\t\t\t\tX = Input {
\t\t\t\t\tSourceOp = "GPUDocumentRostrumCenterX",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t\tY = Input {
\t\t\t\t\tSourceOp = "GPUDocumentRostrumCenterY",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t},
\t\t},
\t\tGPUDocumentRostrumCenterX = BezierSpline {
\t\t\tSplineColor = { Red = 90, Green = 200, Blue = 216 },
\t\t\tNameSet = true,
\t\t\tKeyFrames = {
\t\t\t\t[0] = { 0.494, RH = { 60, 0.494 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[180] = { 0.506, LH = { 120, 0.506 }, Flags = { Linear = false, Smooth = true } }
\t\t\t}
\t\t},
\t\tGPUDocumentRostrumCenterY = BezierSpline {
\t\t\tSplineColor = { Red = 234, Green = 178, Blue = 91 },
\t\t\tNameSet = true,
\t\t\tKeyFrames = {
\t\t\t\t[0] = { 0.516, RH = { 60, 0.516 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[180] = { 0.484, LH = { 120, 0.484 }, Flags = { Linear = false, Smooth = true } }
\t\t\t}
\t\t},
\t\tGPUDocumentRostrumSize = BezierSpline {
\t\t\tSplineColor = { Red = 160, Green = 220, Blue = 240 },
\t\t\tNameSet = true,
\t\t\tKeyFrames = {
\t\t\t\t[0] = { 1.05, RH = { 60, 1.05 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[180] = { 1.085, LH = { 120, 1.085 }, Flags = { Linear = false, Smooth = true } }
\t\t\t}
\t\t},
\t\tGPUDocumentRostrumVignetteMask = EllipseMask {
\t\t\tCtrlWZoom = false,
\t\t\tNameSet = true,
\t\t\tInputs = {
\t\t\t\tSoftEdge = Input { Value = 0.28, },
\t\t\t\tInvert = Input { Value = 1, },
\t\t\t\tMaskWidth = Input { Value = 1920, },
\t\t\t\tMaskHeight = Input { Value = 1080, },
\t\t\t\tPixelAspect = Input { Value = { 1, 1 }, },
\t\t\t\tCenter = Input { Value = { 0.5, 0.5 }, },
\t\t\t\tWidth = Input { Value = 0.92, },
\t\t\t\tHeight = Input { Value = 0.92, },
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 410, 40 } },
\t\t},
\t\tGPUDocumentRostrumVignette = BrightnessContrast {
\t\t\tCtrlWZoom = false,
\t\t\tNameSet = true,
\t\t\tInputs = {
\t\t\t\tEffectMask = Input {
\t\t\t\t\tSourceOp = "GPUDocumentRostrumVignetteMask",
\t\t\t\t\tSource = "Mask",
\t\t\t\t},
\t\t\t\tGain = Input { Value = 0.86, },
\t\t\t\tGamma = Input { Value = 0.96, },
\t\t\t\tInput = Input {
\t\t\t\t\tSourceOp = "GPUDocumentRostrumDrift",
\t\t\t\t\tSource = "Output",
\t\t\t\t},
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 410, 120 } },
\t\t},
\t\tMediaOut1 = MediaOut {
\t\t\tInputs = {
\t\t\t\tIndex = Input { Value = "0", },
\t\t\t\tInput = Input {
\t\t\t\t\tSourceOp = "GPUDocumentRostrumVignette",
\t\t\t\t\tSource = "Output",
\t\t\t\t},
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 570, 120 } },
\t\t}
\t}
}
""",
    "gpu_parallax_pan_right": """{
\tTools = ordered() {
\t\tMediaIn1 = MediaIn {
\t\t\tExtentSet = true,
\t\t\tInputs = {
\t\t\t\tGlobalIn = Input { Value = 0, },
\t\t\t\tGlobalOut = Input { Value = 359, },
\t\t\t\tLayer = Input { Value = "0", },
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 110, 120 } },
\t\t},
\t\tGPUParallaxPanRight = Transform {
\t\t\tCtrlWZoom = false,
\t\t\tNameSet = true,
\t\t\tInputs = {
\t\t\t\tCenter = Input {
\t\t\t\t\tSourceOp = "GPUParallaxPanRightCenter",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t\tSize = Input {
\t\t\t\t\tSourceOp = "GPUParallaxPanRightSize",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t\tFlattenTransform = Input { Value = 1, },
\t\t\t\tFilterMethod = Input { Value = 6, },
\t\t\t\tInput = Input {
\t\t\t\t\tSourceOp = "MediaIn1",
\t\t\t\t\tSource = "Output",
\t\t\t\t},
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 260, 120 } },
\t\t},
\t\tGPUParallaxPanRightCenter = XYPath {
\t\t\tShowKeyPoints = false,
\t\t\tDrawMode = "ModifyOnly",
\t\t\tCtrlWZoom = false,
\t\t\tNameSet = true,
\t\t\tInputs = {
\t\t\t\tX = Input {
\t\t\t\t\tSourceOp = "GPUParallaxPanRightCenterX",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t\tY = Input {
\t\t\t\t\tSourceOp = "GPUParallaxPanRightCenterY",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t},
\t\t},
\t\tGPUParallaxPanRightCenterX = BezierSpline {
\t\t\tSplineColor = { Red = 90, Green = 200, Blue = 216 },
\t\t\tNameSet = true,
\t\t\tKeyFrames = {
\t\t\t\t[0] = { 0.528, RH = { 60, 0.528 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[180] = { 0.472, LH = { 120, 0.472 }, Flags = { Linear = false, Smooth = true } }
\t\t\t}
\t\t},
\t\tGPUParallaxPanRightCenterY = BezierSpline {
\t\t\tSplineColor = { Red = 120, Green = 180, Blue = 140 },
\t\t\tNameSet = true,
\t\t\tKeyFrames = {
\t\t\t\t[0] = { 0.5, RH = { 60, 0.5 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[180] = { 0.5, LH = { 120, 0.5 }, Flags = { Linear = false, Smooth = true } }
\t\t\t}
\t\t},
\t\tGPUParallaxPanRightSize = BezierSpline {
\t\t\tSplineColor = { Red = 234, Green = 178, Blue = 91 },
\t\t\tNameSet = true,
\t\t\tKeyFrames = {
\t\t\t\t[0] = { 1.08, RH = { 60, 1.08 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[180] = { 1.095, LH = { 120, 1.095 }, Flags = { Linear = false, Smooth = true } }
\t\t\t}
\t\t},
\t\tMediaOut1 = MediaOut {
\t\t\tInputs = {
\t\t\t\tIndex = Input { Value = "0", },
\t\t\t\tInput = Input {
\t\t\t\t\tSourceOp = "GPUParallaxPanRight",
\t\t\t\t\tSource = "Output",
\t\t\t\t},
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 420, 120 } },
\t\t}
\t}
}
""",
    "gpu_six_insider_hud_focus": """{
\tTools = ordered() {
\t\tMediaIn1 = MediaIn {
\t\t\tExtentSet = true,
\t\t\tInputs = {
\t\t\t\tGlobalIn = Input { Value = 0, },
\t\t\t\tGlobalOut = Input { Value = 599, },
\t\t\t\tLayer = Input { Value = "0", },
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 110, 120 } },
\t\t},
\t\tGPUSixInsiderHudFocus = Transform {
\t\t\tCtrlWZoom = false,
\t\t\tNameSet = true,
\t\t\tInputs = {
\t\t\t\tCenter = Input {
\t\t\t\t\tSourceOp = "GPUSixInsiderHudFocusCenter",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t\tSize = Input {
\t\t\t\t\tSourceOp = "GPUSixInsiderHudFocusSize",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t\tFlattenTransform = Input { Value = 1, },
\t\t\t\tFilterMethod = Input { Value = 6, },
\t\t\t\tInput = Input {
\t\t\t\t\tSourceOp = "MediaIn1",
\t\t\t\t\tSource = "Output",
\t\t\t\t},
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 260, 120 } },
\t\t},
\t\tGPUSixInsiderHudFocusCenter = XYPath {
\t\t\tShowKeyPoints = false,
\t\t\tDrawMode = "ModifyOnly",
\t\t\tCtrlWZoom = false,
\t\t\tNameSet = true,
\t\t\tInputs = {
\t\t\t\tX = Input {
\t\t\t\t\tSourceOp = "GPUSixInsiderHudFocusCenterX",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t\tY = Input {
\t\t\t\t\tSourceOp = "GPUSixInsiderHudFocusCenterY",
\t\t\t\t\tSource = "Value",
\t\t\t\t},
\t\t\t},
\t\t},
\t\tGPUSixInsiderHudFocusCenterX = BezierSpline {
\t\t\tSplineColor = { Red = 0, Green = 240, Blue = 255 },
\t\t\tNameSet = true,
\t\t\tKeyFrames = {
\t\t\t\t[0] = { 0.5, RH = { 10, 0.5 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[36] = { 0.5, LH = { 22, 0.5 }, RH = { 104, 0.5 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[240] = { 0.5, LH = { 172, 0.5 }, Flags = { Linear = false, Smooth = true } }
\t\t\t}
\t\t},
\t\tGPUSixInsiderHudFocusCenterY = BezierSpline {
\t\t\tSplineColor = { Red = 255, Green = 42, Blue = 133 },
\t\t\tNameSet = true,
\t\t\tKeyFrames = {
\t\t\t\t[0] = { 0.5, RH = { 10, 0.5 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[36] = { 0.512, LH = { 22, 0.511 }, RH = { 104, 0.513 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[240] = { 0.516, LH = { 172, 0.516 }, Flags = { Linear = false, Smooth = true } }
\t\t\t}
\t\t},
\t\tGPUSixInsiderHudFocusSize = BezierSpline {
\t\t\tSplineColor = { Red = 0, Green = 240, Blue = 255 },
\t\t\tNameSet = true,
\t\t\tKeyFrames = {
\t\t\t\t[0] = { 1.02, RH = { 10, 1.02 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[36] = { 1.085, LH = { 22, 1.082 }, RH = { 104, 1.089 }, Flags = { Linear = false, Smooth = true } },
\t\t\t\t[240] = { 1.096, LH = { 172, 1.096 }, Flags = { Linear = false, Smooth = true } }
\t\t\t}
\t\t},
\t\tMediaOut1 = MediaOut {
\t\t\tInputs = {
\t\t\t\tIndex = Input { Value = "0", },
\t\t\t\tInput = Input {
\t\t\t\t\tSourceOp = "GPUSixInsiderHudFocus",
\t\t\t\t\tSource = "Output",
\t\t\t\t},
\t\t\t},
\t\t\tViewInfo = OperatorInfo { Pos = { 420, 120 } },
\t\t}
\t}
}
""",
}


def build_fusion_setting_lua(preset_name: str) -> str:
    preset_id = normalize_preset_id(preset_name)
    if not preset_id or preset_id not in _SETTING_TEMPLATES:
        raise ValueError(f"Unknown Fusion GPU preset '{preset_name}'. Registered: {FUSION_PRESET_NAMES}")
    return _SETTING_TEMPLATES[preset_id]


def validate_fusion_setting_lua(lua_text: str, preset_id: str = "") -> Dict[str, Any]:
    """
    Deterministic syntax & motion-quality audit for DaVinci Fusion 21.2 `.setting` Lua tables:
    - Balanced curly braces & parentheses
    - `Tools = ordered()` container + `MediaIn1` -> GPU `Transform` (`FlattenTransform = 1`) -> `MediaOut1`
    - `BezierSpline` keyframes with smooth `LH` / `RH` Bezier handles and zero `Linear = true` starts/stops
    """
    stripped = lua_text.strip()
    errors: List[str] = []
    if not (stripped.startswith("{") and stripped.endswith("}")):
        errors.append("Root table must start with '{' and end with '}'")

    depth_brace = 0
    depth_paren = 0
    in_str = False
    for ch in stripped:
        if ch == '"':
            in_str = not in_str
        elif not in_str:
            if ch == "{":
                depth_brace += 1
            elif ch == "}":
                depth_brace -= 1
                if depth_brace < 0:
                    errors.append("Unbalanced closing '}' in Lua table")
                    break
            elif ch == "(":
                depth_paren += 1
            elif ch == ")":
                depth_paren -= 1
                if depth_paren < 0:
                    errors.append("Unbalanced closing ')' in Lua table")
                    break
    if depth_brace != 0:
        errors.append(f"Unbalanced curly braces (net={depth_brace})")
    if depth_paren != 0:
        errors.append(f"Unbalanced parentheses (net={depth_paren})")

    if "Tools = ordered()" not in stripped:
        errors.append("Missing 'Tools = ordered()' block")
    if "Transform {" not in stripped:
        errors.append("Missing GPU 'Transform' operator")
    if not re.search(r"FlattenTransform\s*=\s*Input\s*\{\s*Value\s*=\s*1\b", stripped):
        errors.append("Missing 'FlattenTransform = Input { Value = 1 }' GPU matrix concatenation flag")
    if "BezierSpline {" not in stripped:
        errors.append("Missing 'BezierSpline' animation curve")
    if "Smooth = true" not in stripped or ("RH =" not in stripped and "LH =" not in stripped):
        errors.append("Missing smooth Bezier handle tangents ('LH'/'RH' + 'Smooth = true')")
    if re.search(r"Linear\s*=\s*true", stripped):
        errors.append("Harsh linear keyframe interpolation ('Linear = true') is forbidden")
    if "MediaIn1 = MediaIn {" not in stripped or "MediaOut1 = MediaOut {" not in stripped:
        errors.append("Missing MediaIn1/MediaOut1 Fusion clip pipeline endpoints")

    norm_id = normalize_preset_id(preset_id) if preset_id else ""
    if norm_id and norm_id in FUSION_PRESET_REGISTRY:
        spec = FUSION_PRESET_REGISTRY[norm_id]
        if f"{spec.operator_name} = Transform {{" not in stripped:
            errors.append(f"Missing expected Transform operator '{spec.operator_name}'")
        if spec.has_vignette and ("EllipseMask {" not in stripped or "BrightnessContrast {" not in stripped):
            errors.append("Rostrum preset missing GPU EllipseMask + BrightnessContrast subtle edge vignette")

    return {
        "valid": len(errors) == 0,
        "preset_id": norm_id or preset_id,
        "errors": errors,
        "spline_count": len(re.findall(r"\bBezierSpline\s*\{", stripped)),
    }


class FusionNodeGenerator:
    """
    High-level DaVinci Resolve Studio 21.2 GPU Fusion `.setting` macro manager & deterministic resolver.
    """

    def __init__(self, assets_dir: Optional[Path] = None) -> None:
        self.assets_dir: Path = Path(assets_dir) if assets_dir is not None else DEFAULT_FUSION_ASSETS_DIR

    def list_presets(self, channel_id: Optional[str] = None) -> List[str]:
        if not channel_id:
            return list(FUSION_PRESET_NAMES)
        norm_ch = normalize_channel_id(channel_id)
        return [
            name
            for name in FUSION_PRESET_NAMES
            if norm_ch in FUSION_PRESET_REGISTRY[name].supported_channels
        ]

    def get_preset_spec(self, preset_name: str) -> FusionPresetSpec:
        norm_id = normalize_preset_id(preset_name)
        if not norm_id or norm_id not in FUSION_PRESET_REGISTRY:
            raise KeyError(f"Unregistered Fusion preset '{preset_name}'. Available: {FUSION_PRESET_NAMES}")
        return FUSION_PRESET_REGISTRY[norm_id]

    def resolve_preset(
        self,
        channel_id: str = "power_in_question",
        beat_index: int = 0,
        *,
        preset: str = "",
        motion_style: str = "",
        is_document: bool = False,
        is_hook: bool = False,
        is_hud: bool = False,
        previous_preset: str = "",
    ) -> str:
        return resolve_fusion_preset(
            channel_id=channel_id,
            beat_index=beat_index,
            preset=preset,
            motion_style=motion_style,
            is_document=is_document,
            is_hook=is_hook,
            is_hud=is_hud,
            previous_preset=previous_preset,
        )

    def get_setting_path(self, preset_name: str) -> Path:
        spec = self.get_preset_spec(preset_name)
        return self.assets_dir / spec.filename

    def render_setting_lua(self, preset_name: str) -> str:
        return build_fusion_setting_lua(preset_name)

    def write_all_presets(self, out_dir: Optional[Path] = None) -> Dict[str, Path]:
        target_dir = Path(out_dir) if out_dir is not None else self.assets_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        written: Dict[str, Path] = {}
        for preset_id in FUSION_PRESET_NAMES:
            lua_text = build_fusion_setting_lua(preset_id)
            chk = validate_fusion_setting_lua(lua_text, preset_id=preset_id)
            if not chk["valid"]:
                raise RuntimeError(f"Generated invalid Fusion .setting for '{preset_id}': {chk['errors']}")
            out_path = target_dir / f"{preset_id}.setting"
            out_path.write_text(lua_text, encoding="utf-8")
            written[preset_id] = out_path
        return written

    def verify_all_presets(self, assets_dir: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
        target_dir = Path(assets_dir) if assets_dir is not None else self.assets_dir
        report: Dict[str, Dict[str, Any]] = {}
        for preset_id in FUSION_PRESET_NAMES:
            p = target_dir / f"{preset_id}.setting"
            if not p.exists():
                report[preset_id] = {"valid": False, "preset_id": preset_id, "errors": [f"Missing file {p}"], "spline_count": 0}
            else:
                report[preset_id] = validate_fusion_setting_lua(p.read_text(encoding="utf-8"), preset_id=preset_id)
        return report
