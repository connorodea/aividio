"""
DaVinci Resolve Studio 21.2+ Color Page, Project Color Science & Channel Signature Look Assembler.

Provides cinema-grade DaVinci Resolve Studio 21.2+ Scripting API (`DaVinciResolveScript`) configuration
for `studio_core` v2.2.0 (`Power In Question` + `6ixInsider`), while strictly preserving any currently
open user project untouched and degrading gracefully on headless/unit-test mock Resolve objects:

1. **Project & Timeline Color / Optical Motion Polish**:
   - `Rec.709 Gamma 2.4` broadcast color science (`davinciYRGB`, `Rec.709` / `Gamma 2.4` tags).
   - `Optical Flow` (`Enhanced Better`) + `Speed Warp` neural retime estimation.
   - Defensive `Smart Reframe` and `Super Scale` (`2x` archival upscale) hooks that never crop or
     over-sharpen primary-source documents, V3 overlays, or `CONFIRMED` screenshot exhibits.
2. **Channel-Specific Signature Look CDL & Color Group Architecture**:
   - `power_in_question`: Deep `#101820` shadow anchor, clean neutral `#F4F6F8` parchment highlights
     (`R == G == B` chroma-neutral CDL) on SEC/court/primary document exhibits so text never tints
     blue or amber, and subtle `#5AC8D8` / `#EAB25B` institutional split-tone cohesion on V1 B-roll.
   - `six_insider`: High-contrast `#0B0E17` Night / `#00F0FF` Vice Cyan / `#FF2A85` Magenta analytical
     grade on V1 motion B-roll, while enforcing **100% ungraded Color-bypass pass-through** on V3
     HUD/evidence overlays and `CONFIRMED` screenshot exhibits so factual evidence is never distorted.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
import os
from pathlib import Path
import sys
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple


RESOLVE_21_2_COLOR_AND_MOTION_PROJECT_SETTINGS: Dict[str, str] = {
    "colorScienceMode": "davinciYRGB",
    "rcmPresetMode": "Custom",
    "timelineColorSpaceTag": "Rec.709",
    "timelineGammaTag": "Gamma 2.4",
    "colorSpaceInput": "Rec.709 Gamma 2.4",
    "colorSpaceTimeline": "Rec.709 Gamma 2.4",
    "colorSpaceOutput": "Rec.709 Gamma 2.4",
    "useColorSpaceAwareGradingTools": "1",
    "limitBroadcastSafeLevels": "0",
    "timelineRetimeProcess": "Optical Flow",
    "timelineMotionEstimationMode": "Enhanced Better",
    "timelineMotionEstimationRange": "Medium",
    "timelineWarpMode": "Speed Warp",
    "timelineFrameInterpolationMode": "Speed Warp",
    "timelineInputResMismatchBehavior": "scaleToFit",
    "superScaleNoiseReduction": "Medium",
    "superScaleSharpness": "Medium",
    "smartReframeMode": "Auto",
}


@dataclass(frozen=True)
class CDLGradeSpec:
    """ASC-CDL + Saturation specification compatible with `TimelineItem.SetCDL` in Resolve 21.2+."""

    node_index: str
    slope: str
    offset: str
    power: str
    saturation: str
    description: str

    def to_resolve_cdl_map(self) -> Dict[str, str]:
        return {
            "NodeIndex": self.node_index,
            "Slope": self.slope,
            "Offset": self.offset,
            "Power": self.power,
            "Saturation": self.saturation,
        }


@dataclass(frozen=True)
class ChannelSignatureColorProfile:
    """Channel-specific Color Page group names, palette anchors, CDL specs, and bypass rules."""

    channel_id: str
    display_name: str
    color_policy: str
    palette_tokens: Dict[str, str]
    v1_group_name: str
    v1_cdl: CDLGradeSpec
    document_group_name: Optional[str] = None
    document_cdl: Optional[CDLGradeSpec] = None
    bypass_confirmed_screenshots: bool = False
    bypass_v3_overlays: bool = True


CHANNEL_SIGNATURE_COLOR_PROFILES: Dict[str, ChannelSignatureColorProfile] = {
    "power_in_question": ChannelSignatureColorProfile(
        channel_id="power_in_question",
        display_name="Power In Question",
        color_policy="preserve_evidence_and_skin_tones",
        palette_tokens={
            "shadow_anchor": "#101820",
            "parchment_highlight": "#F4F6F8",
            "accent_cyan": "#5AC8D8",
            "accent_amber": "#EAB25B",
        },
        v1_group_name="PIQ_V1_Institutional_SplitTone",
        v1_cdl=CDLGradeSpec(
            node_index="1",
            slope="1.020 1.012 0.992",
            offset="-0.010 -0.006 -0.002",
            power="1.028 1.008 0.988",
            saturation="0.940",
            description=(
                "Deep #101820 cool charcoal shadow floor + subtle #5AC8D8/#EAB25B "
                "institutional split-tone cohesion on V1 motion B-roll."
            ),
        ),
        document_group_name="PIQ_Document_Neutral_Parchment",
        document_cdl=CDLGradeSpec(
            node_index="1",
            slope="1.010 1.010 1.010",
            offset="-0.003 -0.003 -0.003",
            power="1.000 1.000 1.000",
            saturation="0.985",
            description=(
                "Strictly chroma-neutral R=G=B parchment highlight preservation (#F4F6F8) "
                "for SEC filings, court records, and primary-source exhibits."
            ),
        ),
        bypass_confirmed_screenshots=False,
        bypass_v3_overlays=True,
    ),
    "six_insider": ChannelSignatureColorProfile(
        channel_id="six_insider",
        display_name="6ixInsider",
        color_policy="preserve_hud_and_screenshot_fidelity",
        palette_tokens={
            "shadow_anchor": "#0B0E17",
            "accent_vice_cyan": "#00F0FF",
            "accent_magenta": "#FF2A85",
            "evidence_bypass": "UNGRADED_REC709_PASSTHROUGH",
        },
        v1_group_name="SIX_V1_Night_Cyan_Magenta",
        v1_cdl=CDLGradeSpec(
            node_index="1",
            slope="1.042 1.024 1.055",
            offset="-0.015 -0.012 -0.006",
            power="1.045 1.005 0.975",
            saturation="1.060",
            description=(
                "High-contrast #0B0E17 Night shadow anchor + #00F0FF Vice Cyan / #FF2A85 "
                "Magenta analytical grade on non-evidence V1 capture B-roll."
            ),
        ),
        document_group_name=None,
        document_cdl=None,
        bypass_confirmed_screenshots=True,
        bypass_v3_overlays=True,
    ),
}


_PIQ_DOCUMENT_TOKENS: Tuple[str, ...] = (
    "sec",
    "10-k",
    "10k",
    "8-k",
    "8k",
    "edgar",
    "filing",
    "court",
    "docket",
    "affidavit",
    "indictment",
    "subpoena",
    "transcript",
    "exhibit",
    "ledger",
    "schedule",
    "table",
    "parchment",
    "rostrum",
    "document",
    "statute",
    "audit",
    "memorandum",
    "foia",
)

_SIX_BYPASS_EVIDENCE_TOKENS: Tuple[str, ...] = (
    "confirmed",
    "official_screenshot",
    "confirmed_gameplay",
    "screenshot",
    "hud",
    "zoom_loupe",
    "screenshot_annotation",
    "evidence_pass",
    "bypass_color",
    "ungraded",
    "rockstar_official",
)

_STILL_IMAGE_EXTENSIONS: Tuple[str, ...] = (".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp")


@dataclass
class ChannelColorPolishReceipt:
    """Structured deterministic receipt returned after applying Resolve 21.2 color/optical polish."""

    status: str
    channel_id: str
    color_policy: str
    color_science: str = "Rec.709 Gamma 2.4"
    retime_process: str = "Optical Flow"
    motion_estimation: str = "Enhanced Better"
    speed_warp_enabled: bool = True
    smart_reframe_hook_ready: bool = True
    superscale_hook_ready: bool = True
    project_settings_applied: Dict[str, str] = field(default_factory=dict)
    timeline_settings_applied: Dict[str, str] = field(default_factory=dict)
    color_groups_ready: List[str] = field(default_factory=list)
    v1_graded_clips: int = 0
    document_neutral_clips: int = 0
    color_bypassed_clips: int = 0
    superscale_clips: int = 0
    smart_reframed_clips: int = 0
    preserved_user_project: Optional[str] = None
    signature_palette: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "channel_id": self.channel_id,
            "color_policy": self.color_policy,
            "color_science": self.color_science,
            "retime_process": self.retime_process,
            "motion_estimation": self.motion_estimation,
            "speed_warp_enabled": self.speed_warp_enabled,
            "smart_reframe_hook_ready": self.smart_reframe_hook_ready,
            "superscale_hook_ready": self.superscale_hook_ready,
            "project_settings_applied": dict(self.project_settings_applied),
            "timeline_settings_applied": dict(self.timeline_settings_applied),
            "color_groups_ready": list(self.color_groups_ready),
            "v1_graded_clips": self.v1_graded_clips,
            "document_neutral_clips": self.document_neutral_clips,
            "color_bypassed_clips": self.color_bypassed_clips,
            "superscale_clips": self.superscale_clips,
            "smart_reframed_clips": self.smart_reframed_clips,
            "preserved_user_project": self.preserved_user_project,
            "signature_palette": dict(self.signature_palette),
        }


def normalize_channel_id(channel_id: Optional[str]) -> str:
    """Normalizes channel aliases to canonical `power_in_question` or `six_insider`."""
    raw = (channel_id or "power_in_question").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in ("six_insider", "6ixinsider", "6ix_insider", "gaming"):
        return "six_insider"
    return "power_in_question"


def get_channel_color_profile(channel_id: Optional[str]) -> ChannelSignatureColorProfile:
    """Returns the `ChannelSignatureColorProfile` for the given channel identifier."""
    return CHANNEL_SIGNATURE_COLOR_PROFILES[normalize_channel_id(channel_id)]


def connect_resolve_21_2() -> Any:
    """Connects to a running DaVinci Resolve Studio 21.2+ instance via IPC without mutating projects."""
    for mod_dir in (
        "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules",
        "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion",
    ):
        if mod_dir not in sys.path:
            sys.path.append(mod_dir)
    os.environ.setdefault(
        "RESOLVE_SCRIPT_LIB",
        "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so",
    )
    try:
        import DaVinciResolveScript as dvr_script  # type: ignore

        return dvr_script.scriptapp("Resolve")
    except Exception:
        return None


def _safe_call(obj: Any, method_name: str, *args: Any) -> Tuple[bool, Any]:
    """Invokes `getattr(obj, method_name)(*args)` defensively, catching mock/API mismatches."""
    if obj is None or not hasattr(obj, method_name):
        return False, None
    fn = getattr(obj, method_name, None)
    if not callable(fn):
        return False, None
    try:
        res = fn(*args)
        return bool(res) if isinstance(res, bool) else (res is not None), res
    except Exception:
        return False, None


def _safe_set_setting(target: Any, key: str, value: str) -> bool:
    ok, _ = _safe_call(target, "SetSetting", str(key), str(value))
    return ok


def _get_or_create_color_group(project: Any, group_name: str) -> Any:
    """Finds an existing `ColorGroup` by name or creates it via `project.AddColorGroup`."""
    if project is None:
        return None
    ok_list, existing = _safe_call(project, "GetColorGroupsList")
    if ok_list and isinstance(existing, (list, tuple)):
        for grp in existing:
            if isinstance(grp, str) and grp == group_name:
                return grp
            ok_name, g_name = _safe_call(grp, "GetName")
            if ok_name and str(g_name) == group_name:
                return grp
    ok_add, created = _safe_call(project, "AddColorGroup", group_name)
    return created if ok_add else None


@contextmanager
def isolated_resolve_project_session(
    resolve_obj: Any,
    base_project_name: str,
    *,
    restore_previous_project: bool = True,
) -> Iterator[Tuple[Any, Optional[str]]]:
    """
    Context manager that strictly protects any open user project in DaVinci Resolve:
    1. Saves the currently open user project (`pm.SaveProject()`) if one exists.
    2. Creates a uniquely named isolated project so the user's open project is NEVER modified.
    3. Saves the newly built isolated project and restores the user's prior project on exit.
    """
    if resolve_obj is None:
        yield None, None
        return

    ok_pm, pm = _safe_call(resolve_obj, "GetProjectManager")
    if not ok_pm or pm is None:
        yield None, None
        return

    _, prev_proj = _safe_call(pm, "GetCurrentProject")
    _, raw_prev_name = _safe_call(prev_proj, "GetName") if prev_proj is not None else (False, None)
    prev_name = str(raw_prev_name) if raw_prev_name else None

    if prev_proj is not None:
        _safe_call(pm, "SaveProject")

    sanitized = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in base_project_name).strip("_")
    if not sanitized:
        sanitized = "studio_isolated_build"
    ts_suffix = datetime.now().strftime("%H%M%S")
    isolated_name = f"{sanitized}_{ts_suffix}" if (prev_name is not None) else sanitized
    if prev_name and isolated_name == prev_name:
        isolated_name = f"{sanitized}_iso_{ts_suffix}"

    _, proj = _safe_call(pm, "CreateProject", isolated_name)
    if proj is None and prev_name != sanitized:
        _, proj = _safe_call(pm, "LoadProject", isolated_name)
        if proj is None:
            _, proj = _safe_call(pm, "CreateProject", f"{sanitized}_{ts_suffix}_b")

    try:
        yield proj, prev_name
        if proj is not None:
            _safe_call(pm, "SaveProject")
    finally:
        if restore_previous_project and prev_name and prev_name != isolated_name:
            _safe_call(pm, "LoadProject", prev_name)


def configure_resolve_21_2_color_and_motion_settings(
    project: Any,
    timeline: Any = None,
    *,
    is_vertical_short: bool = False,
    enable_superscale: bool = False,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """
    Applies Rec.709 Gamma 2.4 color science, Optical Flow (`Enhanced Better`) + Speed Warp retime,
    and Smart Reframe / Super Scale baseline hooks to `project` and `timeline`.
    """
    applied_proj: Dict[str, str] = {}
    applied_tl: Dict[str, str] = {}

    settings = dict(RESOLVE_21_2_COLOR_AND_MOTION_PROJECT_SETTINGS)
    if is_vertical_short:
        settings["timelineInputResMismatchBehavior"] = "centerCrop"
    settings["superScale"] = "1" if enable_superscale else "0"

    if project is not None:
        for k, v in settings.items():
            if _safe_set_setting(project, k, v):
                applied_proj[k] = v

    if timeline is not None:
        tl_keys = (
            "useCustomSettings",
            "colorScienceMode",
            "timelineColorSpaceTag",
            "timelineGammaTag",
            "colorSpaceTimeline",
            "colorSpaceOutput",
            "timelineRetimeProcess",
            "timelineMotionEstimationMode",
            "timelineWarpMode",
            "timelineFrameInterpolationMode",
            "timelineInputResMismatchBehavior",
            "superScale",
            "superScaleNoiseReduction",
            "superScaleSharpness",
        )
        for k in tl_keys:
            v = "1" if k == "useCustomSettings" else settings[k]
            if _safe_set_setting(timeline, k, v):
                applied_tl[k] = v

    return applied_proj, applied_tl


def apply_clip_optical_and_reframe_hooks(
    timeline_item: Any,
    *,
    allow_superscale: bool = False,
    allow_smart_reframe: bool = False,
    timeline_width: int = 1920,
    timeline_height: int = 1080,
) -> Tuple[bool, bool]:
    """
    Applies safe per-clip DaVinci Resolve 21.2 Super Scale (`2x` Enhanced) and Smart Reframe hooks.
    Never modifies V3 overlays, primary documents, or `CONFIRMED` screenshot exhibits unless allowed.
    Returns `(superscale_applied, smart_reframe_applied)`.
    """
    if timeline_item is None:
        return False, False

    superscale_applied = False
    smart_reframe_applied = False

    # Defensive Optical Flow / Speed Warp property hints if supported by TimelineItem
    _safe_call(timeline_item, "SetProperty", "RetimeProcess", 3)  # 3 = Optical Flow in Resolve API
    _safe_call(timeline_item, "SetProperty", "MotionEstimation", 4)  # 4 = Speed Warp / Enhanced Better

    if allow_superscale:
        needs_upscale = False
        _, mp_item = _safe_call(timeline_item, "GetMediaPoolItem")
        if mp_item is not None:
            _, res_str = _safe_call(mp_item, "GetClipProperty", "Resolution")
            if isinstance(res_str, str) and "x" in res_str.lower():
                parts = res_str.lower().split("x", 1)
                if parts[0].strip().isdigit() and parts[1].strip().isdigit():
                    clip_w, clip_h = int(parts[0].strip()), int(parts[1].strip())
                    if 0 < clip_w < timeline_width or 0 < clip_h < timeline_height:
                        needs_upscale = True
        if needs_upscale:
            ok_prop, _ = _safe_call(timeline_item, "SetProperty", "Super Scale", 2)
            ok_mp, _ = _safe_call(mp_item, "SetClipProperty", "Super Scale", "2x") if mp_item is not None else (False, None)
            superscale_applied = bool(ok_prop or ok_mp)

    if allow_smart_reframe:
        ok_sr, _ = _safe_call(timeline_item, "SmartReframe")
        smart_reframe_applied = bool(ok_sr)

    return superscale_applied, smart_reframe_applied


def _extract_item_descriptors(timeline_item: Any, decision_meta: Any = None) -> Dict[str, Any]:
    """Extracts normalized path, clip name, role, epistemic tags, and graphic info for classification."""
    tokens: List[str] = []
    ext = ""
    intentional_still = False
    has_confirmed_epistemic = False
    has_evidence_graphic = False

    _, item_name = _safe_call(timeline_item, "GetName")
    if isinstance(item_name, str) and item_name:
        tokens.append(item_name.lower())
        ext = Path(item_name).suffix.lower() or ext

    _, mp_item = _safe_call(timeline_item, "GetMediaPoolItem")
    if mp_item is not None:
        for prop_key in ("File Path", "Clip Name", "File Name"):
            _, val = _safe_call(mp_item, "GetClipProperty", prop_key)
            if isinstance(val, str) and val:
                tokens.append(val.lower())
                if not ext:
                    ext = Path(val).suffix.lower()

    if decision_meta is not None:
        if isinstance(decision_meta, Mapping):
            for k in (
                "decision_id",
                "clip_id",
                "asset_id",
                "media_path",
                "role",
                "beat_purpose",
                "template_name",
                "note",
                "epistemic_tier",
                "epistemic_badge",
                "provenance_class",
                "footage_provenance",
            ):
                v = decision_meta.get(k)
                if isinstance(v, str) and v:
                    tokens.append(v.lower())
                    if k == "media_path" and not ext:
                        ext = Path(v).suffix.lower()
            if decision_meta.get("intentional_still_hold"):
                intentional_still = True
            if str(decision_meta.get("epistemic_tier", "")).upper() == "CONFIRMED":
                has_confirmed_epistemic = True
            if str(decision_meta.get("bypass_color", "")).lower() in ("true", "1", "yes"):
                has_confirmed_epistemic = True
            payload = decision_meta.get("template_payload")
            if isinstance(payload, Mapping):
                badge = str(payload.get("epistemic_badge") or payload.get("epistemic_tier") or "").upper()
                if badge == "CONFIRMED":
                    has_confirmed_epistemic = True
        else:
            for attr in (
                "decision_id",
                "clip_id",
                "asset_id",
                "media_path",
                "role",
                "beat_purpose",
                "template_name",
                "note",
            ):
                v = getattr(decision_meta, attr, None)
                if isinstance(v, str) and v:
                    tokens.append(v.lower())
                    if attr == "media_path" and not ext:
                        ext = Path(v).suffix.lower()
            if bool(getattr(decision_meta, "intentional_still_hold", False)):
                intentional_still = True

            transform = getattr(decision_meta, "transform", None)
            if transform is not None:
                for t_attr in ("motion_style", "fusion_macro", "preset_name"):
                    tv = getattr(transform, t_attr, None)
                    if isinstance(tv, str) and tv:
                        tokens.append(tv.lower())

            graphic_spec = getattr(decision_meta, "graphic_spec", None)
            if graphic_spec is not None:
                comp_type = str(getattr(graphic_spec, "component_type", "") or "").lower()
                if comp_type:
                    tokens.append(comp_type)
                    if comp_type in ("gaming_screenshot_annotation", "gaming_zoom_loupe", "document_highlight"):
                        has_evidence_graphic = True
                epi = str(getattr(graphic_spec, "epistemic_badge", "") or "").upper()
                if epi == "CONFIRMED":
                    has_confirmed_epistemic = True

            payload = getattr(decision_meta, "template_payload", None)
            if isinstance(payload, Mapping):
                badge = str(payload.get("epistemic_badge") or payload.get("epistemic_tier") or "").upper()
                if badge == "CONFIRMED":
                    has_confirmed_epistemic = True

    joined = " ".join(tokens)
    return {
        "joined": joined,
        "ext": ext,
        "is_still": ext in _STILL_IMAGE_EXTENSIONS or intentional_still,
        "has_confirmed_epistemic": has_confirmed_epistemic,
        "has_evidence_graphic": has_evidence_graphic,
    }


def classify_clip_color_treatment(
    channel_id: str,
    track_index: int,
    timeline_item: Any,
    decision_meta: Any = None,
) -> str:
    """
    Determines the Color Page treatment for a timeline video clip:
    - `"bypass_overlay"`: Video track >= 3 (all V3 Chromium/Fusion HUD, quote, disclosure overlays).
    - `"bypass_evidence"`: `six_insider` `CONFIRMED` screenshot / HUD / official gameplay exhibits (100% ungraded).
    - `"document_neutral"`: `power_in_question` SEC/court/primary document exhibit (`R=G=B` parchment preservation).
    - `"v1_signature_grade"`: Standard V1 (or V2 archival B-roll) channel signature CDL & ColorGroup grade.
    """
    norm_ch = normalize_channel_id(channel_id)
    if track_index >= 3:
        return "bypass_overlay"

    desc = _extract_item_descriptors(timeline_item, decision_meta)
    joined = desc["joined"]

    if norm_ch == "six_insider":
        if (
            desc["has_confirmed_epistemic"]
            or desc["has_evidence_graphic"]
            or any(tok in joined for tok in _SIX_BYPASS_EVIDENCE_TOKENS)
            or (desc["is_still"] and ("official" in joined or "exhibit" in joined or "capture" in joined))
        ):
            return "bypass_evidence"
        return "v1_signature_grade"

    # power_in_question: protect SEC/court/primary documents with neutral parchment highlights
    if desc["is_still"] or any(tok in joined for tok in _PIQ_DOCUMENT_TOKENS):
        return "document_neutral"
    return "v1_signature_grade"


def enforce_ungraded_color_bypass(timeline_item: Any, clip_color_tag: str = "Mint") -> None:
    """
    Enforces 100% ungraded Color-bypass pass-through on a `TimelineItem` so V3 HUD/evidence overlays
    and `six_insider` `CONFIRMED` screenshot exhibits suffer zero color/contrast distortion:
    - Removes clip from any graded ColorGroup (`RemoveFromColorGroup`).
    - Disables all Color Page nodes on `TimelineItem.GetNodeGraph()` (`SetNodeEnabled(idx, False)`).
    - Calls `SetColorEnabled(False)` when supported by Resolve / test mocks and clears any prior mock CDL.
    """
    if timeline_item is None:
        return

    _safe_call(timeline_item, "RemoveFromColorGroup")
    if hasattr(timeline_item, "color_group"):
        try:
            timeline_item.color_group = None
        except Exception:
            pass
    if hasattr(timeline_item, "cdl"):
        try:
            timeline_item.cdl = None
        except Exception:
            pass

    _, node_graph = _safe_call(timeline_item, "GetNodeGraph")
    if node_graph is not None:
        ok_num, num_nodes = _safe_call(node_graph, "GetNumNodes")
        total_nodes = int(num_nodes) if (ok_num and isinstance(num_nodes, int) and num_nodes > 0) else 1
        for node_idx in range(1, total_nodes + 1):
            _safe_call(node_graph, "SetNodeEnabled", node_idx, False)

    _safe_call(timeline_item, "SetColorEnabled", False)
    _safe_call(timeline_item, "SetClipColor", clip_color_tag)


def _index_decisions_for_timeline(
    timeline_origin: int,
    decisions: Optional[Sequence[Any]],
) -> Tuple[Dict[Tuple[int, int], Any], Dict[str, Any]]:
    """Builds `(track_index, record_frame)` and basename/id lookup maps from `EditDecision` or `TrackClipPlacement`."""
    by_track_frame: Dict[Tuple[int, int], Any] = {}
    by_name: Dict[str, Any] = {}
    if not decisions:
        return by_track_frame, by_name

    for dec in decisions:
        t_type = dec.get("track_type") if isinstance(dec, Mapping) else getattr(dec, "track_type", "video")
        if str(t_type).lower() != "video":
            continue
        t_idx = int((dec.get("track_index") if isinstance(dec, Mapping) else getattr(dec, "track_index", 1)) or 1)
        start_f = (
            dec.get("timeline_start_frame", dec.get("record_start_frame"))
            if isinstance(dec, Mapping)
            else getattr(dec, "timeline_start_frame", getattr(dec, "record_start_frame", None))
        )
        if isinstance(start_f, int):
            by_track_frame[(t_idx, timeline_origin + start_f)] = dec
            by_track_frame[(t_idx, start_f)] = dec

        for key_attr in ("decision_id", "clip_id", "asset_id", "media_path"):
            raw = dec.get(key_attr) if isinstance(dec, Mapping) else getattr(dec, key_attr, None)
            if isinstance(raw, str) and raw:
                by_name[raw.lower()] = dec
                by_name[Path(raw).name.lower()] = dec
                by_name[Path(raw).stem.lower()] = dec

    return by_track_frame, by_name


def _match_decision_for_item(
    track_index: int,
    timeline_item: Any,
    by_track_frame: Mapping[Tuple[int, int], Any],
    by_name: Mapping[str, Any],
) -> Any:
    ok_start, item_start = _safe_call(timeline_item, "GetStart")
    if ok_start and isinstance(item_start, int):
        hit = by_track_frame.get((track_index, item_start))
        if hit is not None:
            return hit

    _, item_name = _safe_call(timeline_item, "GetName")
    if isinstance(item_name, str) and item_name:
        for cand in (item_name.lower(), Path(item_name).name.lower(), Path(item_name).stem.lower()):
            if cand in by_name:
                return by_name[cand]

    _, mp_item = _safe_call(timeline_item, "GetMediaPoolItem")
    if mp_item is not None:
        for prop in ("File Path", "Clip Name"):
            _, val = _safe_call(mp_item, "GetClipProperty", prop)
            if isinstance(val, str) and val:
                for cand in (val.lower(), Path(val).name.lower(), Path(val).stem.lower()):
                    if cand in by_name:
                        return by_name[cand]
    return None


def apply_channel_resolve_project_and_color_profile(
    project: Any,
    timeline: Any = None,
    channel_id: str = "power_in_question",
    *,
    plan: Any = None,
    decisions: Optional[Sequence[Any]] = None,
    resolve_obj: Any = None,
    enable_smart_reframe: bool = False,
    enable_superscale: Optional[bool] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """
    Applies cinema-grade DaVinci Resolve Studio 21.2+ Project/Timeline color science (`Rec.709 Gamma 2.4`),
    motion estimation (`Optical Flow` -> `Enhanced Better` + `Speed Warp`), `Smart Reframe` / `Super Scale`
    safe hooks, and channel-specific Color Groups + ASC-CDL grades (`power_in_question` vs `six_insider`).

    Works safely both against live DaVinci Resolve Studio 21.2 IPC objects and lightweight unit-test mocks.
    Never modifies any open user project other than the explicitly passed isolated `project`.
    """
    if plan is not None and (not channel_id or channel_id == "power_in_question"):
        plan_ch = getattr(plan, "channel_id", None)
        if isinstance(plan_ch, str) and plan_ch:
            channel_id = plan_ch

    norm_channel = normalize_channel_id(channel_id)
    profile = get_channel_color_profile(norm_channel)

    if project is None:
        return ChannelColorPolishReceipt(
            status="skipped",
            channel_id=norm_channel,
            color_policy=profile.color_policy,
            signature_palette=dict(profile.palette_tokens),
        ).to_dict()

    if timeline is None:
        _, timeline = _safe_call(project, "GetCurrentTimeline")

    preserved_user_project: Optional[str] = kwargs.get("preserved_user_project")
    if resolve_obj is not None and preserved_user_project is None:
        ok_pm, pm = _safe_call(resolve_obj, "GetProjectManager")
        if ok_pm and pm is not None:
            _, cur_proj = _safe_call(pm, "GetCurrentProject")
            _, cur_name = _safe_call(cur_proj, "GetName") if cur_proj is not None else (False, None)
            _, target_name = _safe_call(project, "GetName")
            if cur_name and target_name and str(cur_name) != str(target_name):
                preserved_user_project = str(cur_name)

    tl_width = int(getattr(plan, "width", 1920) or 1920)
    tl_height = int(getattr(plan, "height", 1080) or 1080)
    if plan is None and project is not None:
        _, w_str = _safe_call(project, "GetSetting", "timelineResolutionWidth")
        _, h_str = _safe_call(project, "GetSetting", "timelineResolutionHeight")
        if isinstance(w_str, str) and w_str.isdigit():
            tl_width = int(w_str)
        if isinstance(h_str, str) and h_str.isdigit():
            tl_height = int(h_str)

    is_vertical_short = tl_width < tl_height
    use_superscale = bool(enable_superscale) if enable_superscale is not None else False

    applied_proj, applied_tl = configure_resolve_21_2_color_and_motion_settings(
        project=project,
        timeline=timeline,
        is_vertical_short=is_vertical_short,
        enable_superscale=use_superscale,
    )

    color_groups_ready: List[str] = []
    v1_group = _get_or_create_color_group(project, profile.v1_group_name)
    if v1_group is not None:
        color_groups_ready.append(profile.v1_group_name)

    doc_group = None
    if profile.document_group_name:
        doc_group = _get_or_create_color_group(project, profile.document_group_name)
        if doc_group is not None:
            color_groups_ready.append(profile.document_group_name)

    resolved_decisions: Optional[Sequence[Any]] = decisions
    if resolved_decisions is None and plan is not None:
        resolved_decisions = getattr(plan, "decisions", None) or getattr(plan, "placements", None)
    if resolved_decisions is None:
        extra_pl = kwargs.get("placements")
        if isinstance(extra_pl, Sequence):
            resolved_decisions = extra_pl

    tl_origin = 0
    if timeline is not None:
        ok_orig, raw_orig = _safe_call(timeline, "GetStartFrame")
        if ok_orig and isinstance(raw_orig, int):
            tl_origin = raw_orig

    by_track_frame, by_name = _index_decisions_for_timeline(tl_origin, resolved_decisions)

    v1_graded = 0
    doc_neutral = 0
    bypassed = 0
    superscaled = 0
    smart_reframed = 0

    if timeline is not None:
        ok_vcount, raw_vcount = _safe_call(timeline, "GetTrackCount", "video")
        v_track_count = int(raw_vcount) if (ok_vcount and isinstance(raw_vcount, int) and raw_vcount > 0) else 0

        for track_idx in range(1, v_track_count + 1):
            ok_items, track_items = _safe_call(timeline, "GetItemListInTrack", "video", track_idx)
            if not ok_items or not isinstance(track_items, (list, tuple)):
                continue

            for tl_item in track_items:
                if tl_item is None:
                    continue
                dec_meta = _match_decision_for_item(track_idx, tl_item, by_track_frame, by_name)
                treatment = classify_clip_color_treatment(norm_channel, track_idx, tl_item, dec_meta)

                if treatment in ("bypass_overlay", "bypass_evidence"):
                    tag = "Cyan" if treatment == "bypass_overlay" else "Mint"
                    enforce_ungraded_color_bypass(tl_item, clip_color_tag=tag)
                    bypassed += 1
                    continue

                if treatment == "document_neutral" and profile.document_cdl is not None:
                    if doc_group is not None:
                        _safe_call(tl_item, "AssignToColorGroup", doc_group)
                    _safe_call(tl_item, "SetColorEnabled", True)
                    _safe_call(tl_item, "SetCDL", profile.document_cdl.to_resolve_cdl_map())
                    _safe_call(tl_item, "SetClipColor", "Beige")
                    doc_neutral += 1
                    continue

                # Standard V1 / V2 motion B-roll channel signature grade + safe optical hooks
                if v1_group is not None:
                    _safe_call(tl_item, "AssignToColorGroup", v1_group)
                _safe_call(tl_item, "SetColorEnabled", True)
                _safe_call(tl_item, "SetCDL", profile.v1_cdl.to_resolve_cdl_map())
                _safe_call(
                    tl_item,
                    "SetClipColor",
                    "Blue" if norm_channel == "power_in_question" else "Violet",
                )
                ss_ok, sr_ok = apply_clip_optical_and_reframe_hooks(
                    tl_item,
                    allow_superscale=(enable_superscale is not False and track_idx == 1),
                    allow_smart_reframe=(enable_smart_reframe and is_vertical_short and track_idx == 1),
                    timeline_width=tl_width,
                    timeline_height=tl_height,
                )
                if ss_ok:
                    superscaled += 1
                if sr_ok:
                    smart_reframed += 1
                v1_graded += 1

    receipt = ChannelColorPolishReceipt(
        status="applied",
        channel_id=norm_channel,
        color_policy=profile.color_policy,
        project_settings_applied=applied_proj,
        timeline_settings_applied=applied_tl,
        color_groups_ready=color_groups_ready,
        v1_graded_clips=v1_graded,
        document_neutral_clips=doc_neutral,
        color_bypassed_clips=bypassed,
        superscale_clips=superscaled,
        smart_reframed_clips=smart_reframed,
        preserved_user_project=preserved_user_project,
        signature_palette=dict(profile.palette_tokens),
    )
    return receipt.to_dict()


class ResolveLiveColorAssembler:
    """
    Object-oriented facade for DaVinci Resolve Studio 21.2+ Color Page & Project Color Science polish,
    preserving open user projects via `isolated_resolve_project_session`.
    """

    def __init__(self, resolve_obj: Any = None):
        self.resolve = resolve_obj

    def connect(self) -> Any:
        if self.resolve is None:
            self.resolve = connect_resolve_21_2()
        return self.resolve

    @contextmanager
    def isolated_project(
        self,
        base_project_name: str,
        *,
        restore_previous_project: bool = True,
    ) -> Iterator[Tuple[Any, Optional[str]]]:
        with isolated_resolve_project_session(
            self.resolve,
            base_project_name,
            restore_previous_project=restore_previous_project,
        ) as ctx:
            yield ctx

    def apply_profile(
        self,
        project: Any,
        timeline: Any,
        channel_id: str = "power_in_question",
        *,
        plan: Any = None,
        decisions: Optional[Sequence[Any]] = None,
        enable_smart_reframe: bool = False,
        enable_superscale: Optional[bool] = None,
    ) -> Dict[str, Any]:
        return apply_channel_resolve_project_and_color_profile(
            project=project,
            timeline=timeline,
            channel_id=channel_id,
            plan=plan,
            decisions=decisions,
            resolve_obj=self.resolve,
            enable_smart_reframe=enable_smart_reframe,
            enable_superscale=enable_superscale,
        )


__all__ = [
    "CDLGradeSpec",
    "ChannelSignatureColorProfile",
    "ChannelColorPolishReceipt",
    "CHANNEL_SIGNATURE_COLOR_PROFILES",
    "RESOLVE_21_2_COLOR_AND_MOTION_PROJECT_SETTINGS",
    "ResolveLiveColorAssembler",
    "normalize_channel_id",
    "get_channel_color_profile",
    "connect_resolve_21_2",
    "isolated_resolve_project_session",
    "configure_resolve_21_2_color_and_motion_settings",
    "apply_clip_optical_and_reframe_hooks",
    "classify_clip_color_treatment",
    "enforce_ungraded_color_bypass",
    "apply_channel_resolve_project_and_color_profile",
]
