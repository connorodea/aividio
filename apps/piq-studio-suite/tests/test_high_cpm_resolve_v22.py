#!/usr/bin/env python3
"""
Comprehensive Deterministic Regression Suite for `studio_core` v2.2.0 + DaVinci Resolve Studio 21.2
High-CPM Architecture (`tests/test_high_cpm_resolve_v22.py`).

Covers:
1. All 6 GPU Fusion 21.2 `.setting` macros, `FusionNodeGenerator`, & Git allowlist (`resolve-fusion`).
2. Resolve 21.2 `apply_channel_resolve_project_and_color_profile` (`PIQ` neutral parchment + `6ixInsider`
   V3 HUD & `CONFIRMED` screenshot bypass + open user project isolation) (`resolve-color`).
3. Smart Bins (`01_V1_Spine_Broll`..`04_Audio_24bit_Stems`), 5-color Resolve/FCPXML 1.10 markers
   (`Blue`/`Yellow`/`Cyan`/`Purple`/`Green`), `A1..A5` Fairlight tracks, & Deliver passthrough (`resolve-edit`, `resolve-choreo`).
4. Clause-boundary cut snapping, dynamic pacing, semantic clip selection, & GPU camera alternation (`master-cuts`).
5. 11-component `tabular-nums`, `blur(14px)`, WCAG contrast, hold guards, & epistemic badges (`master-design`).
6. Restraint-first semantic `.srt`/`.vtt` phrase chunking & reset gaps (`master-captions`).
7. `HighCPMMonetizationEngine` pre-midroll open-loop scoring, cadence, & quote-safe Green-Icon shield (`master-cpm`).
8. `sha256_file` bounded LRU memo + warm `SingleOwnerBrowserWorker` DOM-swap pool (`perf-core`).
"""
from __future__ import annotations

from fractions import Fraction
import hashlib
import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_init_allowlisted_studio_git():
    cand = ROOT / "Tools" / "init_studio_git.py"
    if not cand.exists():
        cand = ROOT / "tools" / "init_studio_git.py"
    spec = importlib.util.spec_from_file_location("init_studio_git", cand)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.init_allowlisted_studio_git


init_allowlisted_studio_git = _load_init_allowlisted_studio_git()

from piq_resolve_subagent.autonomous_healer import AutonomousSelfHealer  # noqa: E402
from piq_resolve_subagent.cpm_retention_planner import (  # noqa: E402
    EditDecisionPlan,
    MidRollSlot,
    ResolveTransformSpec,
    TrackClipPlacement,
)
from piq_resolve_subagent.fcpxml_exporter import (  # noqa: E402
    _frames_rational,
    build_resolve_21_2_markers,
    export_fcpxml_1_10,
)
from piq_resolve_subagent.fusion_node_generator import (  # noqa: E402
    DEFAULT_FUSION_ASSETS_DIR,
    FUSION_PRESET_NAMES,
    FUSION_PRESET_REGISTRY,
    FusionNodeGenerator,
    resolve_fusion_preset,
    resolve_fusion_preset_path,
    validate_fusion_setting_lua,
)
from piq_resolve_subagent.overlay_choreographer import OverlayChoreographer  # noqa: E402
from piq_resolve_subagent.resolve_live_assembler import (  # noqa: E402
    apply_channel_resolve_project_and_color_profile,
    isolated_resolve_project_session,
)
from piq_resolve_subagent.resolve_timeline_director import ResolveTimelineDirector  # noqa: E402
from studio_core.audio_post import (  # noqa: E402
    _finalize_caption_cues_with_reset_gap,
    _partition_words_into_semantic_cues,
)
from studio_core.browser_worker import (  # noqa: E402
    PW_CHECK_ONLY_JS,
    PW_INLINE_DOM_SWAP_AND_CHECK_JS,
    SingleOwnerBrowserWorker,
    _QueuedTask,
)
from studio_core.canonical_planner import (  # noqa: E402
    VALID_GPU_CAMERA_PRESETS,
    CanonicalTimelinePlanner,
    select_gpu_camera_preset,
)
from studio_core.cli import AssetWindowAllocator, _slice_chapter_beat_durations  # noqa: E402
from studio_core.cpm_engine import (  # noqa: E402
    HighCPMMonetizationEngine,
    strip_verbatim_quotes,
)
from studio_core.design_system import (  # noqa: E402
    CORE_COMPONENTS,
    DesignSystemRenderer,
    LayoutReadabilityError,
)
from studio_core.packaging import TruthfulPackagingEngine  # noqa: E402
from studio_core.renderers import ResolveBackendAdapter  # noqa: E402
from studio_core.schemas import (  # noqa: E402
    _SHA256_FILE_LOCK,
    _SHA256_FILE_MEMO,
    AssetRecord,
    CanonicalEditPlan,
    ChannelProfile,
    ChapterMarker,
    EditDecision,
    EpisodeSpec,
    GraphicOverlaySpec,
    MidRollBreakMarker,
    NarrationSegment,
    ShotDecision,
    SourceReference,
    TransformSpec,
    sha256_file,
)
from studio_core.timecode import RationalFrameRate  # noqa: E402


# ---------------------------------------------------------------------------
# Lightweight Deterministic Resolve 21.2 Mock Objects
# ---------------------------------------------------------------------------


class _MockFolder:
    def __init__(self, name: str):
        self.name = name
        self.subfolders: list[_MockFolder] = []

    def GetName(self) -> str:
        return self.name


class _MockMediaPoolItem:
    def __init__(self, path: str, width: int = 1920, height: int = 1080):
        self.path = path
        self.props = {
            "File Path": path,
            "Clip Name": Path(path).name,
            "Resolution": f"{width}x{height}",
            "FPS": "30.0",
            "Frames": "9000",
            "Offline": "No",
        }

    def GetName(self) -> str:
        return Path(self.path).name

    def GetClipProperty(self, key: str | None = None):
        if key is None:
            return dict(self.props)
        return self.props.get(key, "")

    def SetClipProperty(self, key: str, val: str) -> bool:
        self.props[key] = str(val)
        return True


class _MockTimelineItem:
    def __init__(self, clip_info: dict):
        self.clip_info = dict(clip_info)
        self.media_item: _MockMediaPoolItem = clip_info["mediaPoolItem"]
        self.record_frame = int(clip_info.get("recordFrame", 0))
        start_f = int(clip_info.get("startFrame", 0))
        end_f = int(clip_info.get("endFrame", start_f + 90))
        self.duration = max(1, end_f - start_f + 1)
        self.props: dict[str, object] = {"ZoomX": 1.0, "ZoomY": 1.0}
        self.fusion_comps: list[str] = []
        self.color_group: object = None
        self.color_enabled: bool | None = None
        self.cdl: dict[str, str] | None = None
        self.clip_color: str = ""
        self.node_enabled: dict[int, bool] = {}

    def GetName(self) -> str:
        return self.media_item.GetName()

    def GetMediaPoolItem(self) -> _MockMediaPoolItem:
        return self.media_item

    def GetStart(self) -> int:
        return self.record_frame

    def GetEnd(self) -> int:
        return self.record_frame + self.duration

    def GetProperty(self, key: str | None = None):
        if key is None:
            return dict(self.props)
        return self.props.get(key)

    def SetProperty(self, key: str, val: object) -> bool:
        self.props[key] = val
        return True

    def ImportFusionComp(self, path: str) -> bool:
        self.fusion_comps.append(path)
        return True

    def AssignToColorGroup(self, group: object) -> bool:
        self.color_group = group
        return True

    def RemoveFromColorGroup(self) -> bool:
        self.color_group = None
        return True

    def SetColorEnabled(self, enabled: bool) -> bool:
        self.color_enabled = bool(enabled)
        return True

    def SetNodeEnabled(self, idx: int, enabled: bool) -> bool:
        self.node_enabled[int(idx)] = bool(enabled)
        return True

    def GetNumNodes(self) -> int:
        return 2

    def SetCDL(self, cdl_map: dict[str, str]) -> bool:
        self.cdl = dict(cdl_map)
        return True

    def SetClipColor(self, color_name: str) -> bool:
        self.clip_color = color_name
        return True

    def SmartReframe(self) -> bool:
        self.props["SmartReframed"] = True
        return True


class _MockTimeline:
    def __init__(self, name: str):
        self.name = name
        self.settings: dict[str, str] = {}
        self.tracks: dict[str, dict[int, list[_MockTimelineItem]]] = {
            "video": {1: []},
            "audio": {1: []},
        }
        self.track_names: dict[tuple[str, int], str] = {}
        self.markers: dict[int, dict[str, object]] = {}

    def GetName(self) -> str:
        return self.name

    def GetStartFrame(self) -> int:
        return 0

    def SetSetting(self, key: str, val: str) -> bool:
        self.settings[str(key)] = str(val)
        return True

    def GetSetting(self, key: str) -> str:
        return self.settings.get(str(key), "")

    def GetTrackCount(self, track_type: str) -> int:
        return len(self.tracks.get(track_type, {}))

    def AddTrack(self, track_type: str, sub_type: str = "") -> bool:
        idx = self.GetTrackCount(track_type) + 1
        self.tracks.setdefault(track_type, {})[idx] = []
        return True

    def SetTrackName(self, track_type: str, index: int, name: str) -> bool:
        self.track_names[(track_type, int(index))] = str(name)
        return True

    def GetItemListInTrack(self, track_type: str, index: int) -> list[_MockTimelineItem]:
        return list(self.tracks.get(track_type, {}).get(int(index), []))

    def AddMarker(
        self,
        frame_id: int,
        color: str,
        name: str,
        note: str,
        duration: int,
        custom_data: str = "",
    ) -> bool:
        self.markers[int(frame_id)] = {
            "color": color,
            "name": name,
            "note": note,
            "duration": int(duration),
            "custom_data": custom_data,
        }
        return True


class _MockMediaPool:
    def __init__(self, project: _MockProject):
        self.project = project
        self.root = _MockFolder("Master")
        self.current_folder = self.root
        self.imported_by_folder: list[tuple[str, str]] = []

    def GetRootFolder(self) -> _MockFolder:
        return self.root

    def AddSubFolder(self, parent: _MockFolder, name: str) -> _MockFolder:
        for existing in parent.subfolders:
            if existing.name == name:
                return existing
        sub = _MockFolder(name)
        parent.subfolders.append(sub)
        return sub

    def SetCurrentFolder(self, folder: _MockFolder) -> bool:
        self.current_folder = folder
        return True

    def CreateEmptyTimeline(self, name: str) -> _MockTimeline:
        tl = _MockTimeline(name)
        self.project.timelines.append(tl)
        self.project.current_timeline = tl
        return tl

    def ImportMedia(self, paths: list[str]) -> list[_MockMediaPoolItem]:
        out: list[_MockMediaPoolItem] = []
        for p in paths:
            self.imported_by_folder.append((self.current_folder.name, p))
            out.append(_MockMediaPoolItem(p))
        return out

    def AppendToTimeline(self, clip_infos: list[dict]) -> list[_MockTimelineItem]:
        tl = self.project.current_timeline
        assert tl is not None
        out: list[_MockTimelineItem] = []
        for ci in clip_infos:
            item = _MockTimelineItem(ci)
            t_type = "video" if int(ci.get("mediaType", 1)) == 1 else "audio"
            t_idx = int(ci.get("trackIndex", 1))
            tl.tracks.setdefault(t_type, {}).setdefault(t_idx, []).append(item)
            out.append(item)
        return out

    def ImportTimelineFromFile(self, path: str, opts: dict) -> _MockTimeline:
        return _MockTimeline(opts.get("timelineName", Path(path).stem))


class _MockColorGroup:
    def __init__(self, name: str):
        self.name = name

    def GetName(self) -> str:
        return self.name


class _MockProject:
    def __init__(self, name: str):
        self.name = name
        self.settings: dict[str, str] = {}
        self.render_settings: dict[str, object] = {}
        self.render_format_codec: tuple[str, str] | None = None
        self.timelines: list[_MockTimeline] = []
        self.current_timeline: _MockTimeline | None = None
        self.color_groups: list[_MockColorGroup] = []
        self.media_pool = _MockMediaPool(self)

    def GetName(self) -> str:
        return self.name

    def SetSetting(self, key: str, val: str) -> bool:
        self.settings[str(key)] = str(val)
        return True

    def GetSetting(self, key: str) -> str:
        return self.settings.get(str(key), "")

    def GetMediaPool(self) -> _MockMediaPool:
        return self.media_pool

    def GetCurrentTimeline(self) -> _MockTimeline | None:
        return self.current_timeline

    def GetColorGroupsList(self) -> list[_MockColorGroup]:
        return list(self.color_groups)

    def AddColorGroup(self, name: str) -> _MockColorGroup:
        grp = _MockColorGroup(name)
        self.color_groups.append(grp)
        return grp

    def SetCurrentRenderFormatAndCodec(self, fmt: str, codec: str) -> bool:
        self.render_format_codec = (fmt, codec)
        return True

    def SetRenderSettings(self, settings: dict[str, object]) -> bool:
        self.render_settings.update(settings)
        return True


class _MockProjectManager:
    def __init__(self, active_user_project_name: str = "User_Open_Documentary_Edit"):
        self.projects: dict[str, _MockProject] = {}
        user_proj = _MockProject(active_user_project_name)
        user_proj.settings["userCustomSentinel"] = "UNTOUCHED"
        self.projects[active_user_project_name] = user_proj
        self.current_project: _MockProject | None = user_proj
        self.save_calls: list[str] = []
        self.load_calls: list[str] = []

    def GetCurrentProject(self) -> _MockProject | None:
        return self.current_project

    def SaveProject(self) -> bool:
        if self.current_project is not None:
            self.save_calls.append(self.current_project.name)
        return True

    def CreateProject(self, name: str) -> _MockProject | None:
        if name in self.projects:
            return None
        proj = _MockProject(name)
        self.projects[name] = proj
        self.current_project = proj
        return proj

    def LoadProject(self, name: str) -> _MockProject | None:
        proj = self.projects.get(name)
        if proj is not None:
            self.current_project = proj
            self.load_calls.append(name)
        return proj


class _MockResolve212:
    def __init__(self, active_user_project_name: str = "User_Open_Documentary_Edit"):
        self.pm = _MockProjectManager(active_user_project_name)

    def GetProjectManager(self) -> _MockProjectManager:
        return self.pm

    def GetVersion(self) -> list[object]:
        return [21, 2, 0, 14, ""]


# ---------------------------------------------------------------------------
# Test Suite
# ---------------------------------------------------------------------------


class TestHighCPMResolveV22Suite(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.piq_profile = ChannelProfile.load(ROOT / "profiles" / "power_in_question.json")
        cls.six_profile = ChannelProfile.load(ROOT / "profiles" / "six_insider.json")
        cls.rate30 = RationalFrameRate(30, 1)

    # ------------------------------------------------------------------
    # 1. Bespoke Fusion 21.2 GPU `.setting` Macros & Git Allowlist
    # ------------------------------------------------------------------
    def test_01_fusion_21_2_macros_and_git_allowlist(self) -> None:
        expected_presets = (
            "gpu_subtle_push_in",
            "gpu_subtle_pull_out",
            "gpu_impact_punch",
            "gpu_document_rostrum_drift",
            "gpu_parallax_pan_right",
            "gpu_six_insider_hud_focus",
        )
        self.assertEqual(tuple(FUSION_PRESET_NAMES), expected_presets)
        self.assertEqual(set(FUSION_PRESET_REGISTRY.keys()), set(expected_presets))
        self.assertEqual(VALID_GPU_CAMERA_PRESETS, frozenset(expected_presets))

        gen = FusionNodeGenerator(assets_dir=DEFAULT_FUSION_ASSETS_DIR)
        audit = gen.verify_all_presets()
        self.assertEqual(set(audit.keys()), set(expected_presets))
        self.assertTrue(all(v.get("valid", False) for v in audit.values()), msg=f"Fusion audit failed: {audit}")

        for preset_id in expected_presets:
            setting_path = DEFAULT_FUSION_ASSETS_DIR / f"{preset_id}.setting"
            self.assertTrue(setting_path.is_file(), f"Missing Fusion macro: {setting_path}")
            lua_text = setting_path.read_text(encoding="utf-8")
            val = validate_fusion_setting_lua(lua_text, preset_id=preset_id)
            self.assertTrue(val["valid"], msg=f"Invalid Lua macro {preset_id}: {val}")
            self.assertIn("FlattenTransform = Input { Value = 1", lua_text)
            self.assertIn("FilterMethod = Input { Value = 6", lua_text)
            self.assertIn("BezierSpline", lua_text)
            self.assertIn("Linear = false", lua_text)
            self.assertIn("Smooth = true", lua_text)
            if preset_id == "gpu_document_rostrum_drift":
                self.assertIn("EllipseMask", lua_text)
                self.assertIn("BrightnessContrast", lua_text)

        # Deterministic channel-aware preset resolution
        self.assertEqual(
            resolve_fusion_preset("power_in_question", is_hook=True),
            "gpu_impact_punch",
        )
        self.assertEqual(
            resolve_fusion_preset("power_in_question", is_document=True),
            "gpu_document_rostrum_drift",
        )
        self.assertEqual(
            resolve_fusion_preset("six_insider", is_hud=True),
            "gpu_six_insider_hud_focus",
        )
        p_path = resolve_fusion_preset_path("gpu_parallax_pan_right", channel_id="power_in_question")
        self.assertIsNotNone(p_path)
        assert p_path is not None
        self.assertEqual(p_path.name, "gpu_parallax_pan_right.setting")

        # Verify git initializer tracks all 6 `.setting` files and guards unmounted `/Volumes`
        with tempfile.TemporaryDirectory() as td:
            tmp_repo = Path(td) / "repo"
            (tmp_repo / "assets" / "fusion").mkdir(parents=True)
            for preset_id in expected_presets:
                shutil.copy2(
                    DEFAULT_FUSION_ASSETS_DIR / f"{preset_id}.setting",
                    tmp_repo / "assets" / "fusion" / f"{preset_id}.setting",
                )
            (tmp_repo / "GEMINI.md").write_text("# Test Repo\n", encoding="utf-8")
            unmounted_remote = Path("/Volumes/G-DRIVE_UNMOUNTED_V22_SUITE/PIQ_Studio_Suite.git")
            receipt = init_allowlisted_studio_git(
                repo_root=tmp_repo,
                bare_remote_path=unmounted_remote,
                commit=True,
                push=True,
            )
            self.assertEqual(receipt.get("remote_skipped_reason"), "external_volume_unmounted")
            self.assertEqual(len(receipt.get("fusion_settings_tracked", [])), 6)
            self.assertGreaterEqual(int(receipt.get("tracked_file_count", 0)), 7)

    # ------------------------------------------------------------------
    # 2. Resolve 21.2 Color Science, Neutral Parchment, V3 Bypass & Project Isolation
    # ------------------------------------------------------------------
    def test_02_resolve_21_2_color_profiles_and_open_project_isolation(self) -> None:
        mock_resolve = _MockResolve212("Client_Active_Project_DO_NOT_TOUCH")
        user_proj = mock_resolve.pm.projects["Client_Active_Project_DO_NOT_TOUCH"]

        with isolated_resolve_project_session(mock_resolve, "PIQ_Ep_ColorTest") as (iso_proj, prev_name):
            self.assertEqual(prev_name, "Client_Active_Project_DO_NOT_TOUCH")
            self.assertIsNotNone(iso_proj)
            assert iso_proj is not None
            self.assertNotEqual(iso_proj.GetName(), "Client_Active_Project_DO_NOT_TOUCH")

            mp = iso_proj.GetMediaPool()
            tl = mp.CreateEmptyTimeline("PIQ_Color_TL")
            tl.AddTrack("video")
            tl.AddTrack("video")  # V1, V2, V3

            v1_broll = _MockMediaPoolItem("/tmp/archive_hearing_broll.mp4")
            v1_doc = _MockMediaPoolItem("/tmp/sec_10k_rostrum_exhibit.mp4")
            v3_plate = _MockMediaPoolItem("/tmp/lower_third_overlay.png")
            mp.AppendToTimeline(
                [
                    {"mediaPoolItem": v1_broll, "trackIndex": 1, "recordFrame": 0, "startFrame": 0, "endFrame": 89, "mediaType": 1},
                    {"mediaPoolItem": v1_doc, "trackIndex": 1, "recordFrame": 90, "startFrame": 0, "endFrame": 179, "mediaType": 1},
                    {"mediaPoolItem": v3_plate, "trackIndex": 3, "recordFrame": 15, "startFrame": 0, "endFrame": 104, "mediaType": 1},
                ]
            )

            piq_receipt = apply_channel_resolve_project_and_color_profile(
                project=iso_proj,
                timeline=tl,
                channel_id="power_in_question",
                resolve_obj=mock_resolve,
                preserved_user_project=prev_name,
            )
            self.assertEqual(piq_receipt["status"], "applied")
            self.assertEqual(iso_proj.GetSetting("colorScienceMode"), "davinciYRGB")
            self.assertEqual(iso_proj.GetSetting("colorSpaceTimeline"), "Rec.709 Gamma 2.4")
            self.assertEqual(iso_proj.GetSetting("timelineRetimeProcess"), "Optical Flow")
            self.assertEqual(iso_proj.GetSetting("timelineMotionEstimationMode"), "Enhanced Better")
            self.assertEqual(iso_proj.GetSetting("timelineWarpMode"), "Speed Warp")
            self.assertEqual(piq_receipt["v1_graded_clips"], 1)
            self.assertEqual(piq_receipt["document_neutral_clips"], 1)
            self.assertEqual(piq_receipt["color_bypassed_clips"], 1)

            v1_items = tl.GetItemListInTrack("video", 1)
            doc_cdl = v1_items[1].cdl
            self.assertIsNotNone(doc_cdl)
            assert doc_cdl is not None
            # Neutral parchment CDL must keep R == G == B so primary filing text never tints
            slope_rgb = [float(x) for x in doc_cdl["Slope"].split()]
            offset_rgb = [float(x) for x in doc_cdl["Offset"].split()]
            self.assertEqual(len(set(slope_rgb)), 1)
            self.assertEqual(len(set(offset_rgb)), 1)

            v3_items = tl.GetItemListInTrack("video", 3)
            self.assertFalse(v3_items[0].color_enabled)

        # Open user project must be restored and completely untouched!
        self.assertIs(mock_resolve.pm.GetCurrentProject(), user_proj)
        self.assertEqual(user_proj.settings, {"userCustomSentinel": "UNTOUCHED"})
        self.assertEqual(len(user_proj.timelines), 0)

        # Now verify 6ixInsider V1 Night/Vice grade + V3 HUD & CONFIRMED screenshot bypass
        with isolated_resolve_project_session(mock_resolve, "SIX_Ep_ColorTest") as (six_proj, _):
            assert six_proj is not None
            mp6 = six_proj.GetMediaPool()
            tl6 = mp6.CreateEmptyTimeline("SIX_Color_TL")
            tl6.AddTrack("video")
            tl6.AddTrack("video")

            v1_gameplay = _MockMediaPoolItem("/tmp/vice_city_capture_60fps.mp4")
            v1_confirmed_shot = _MockMediaPoolItem("/tmp/rockstar_confirmed_screenshot_01.png")
            v3_hud_loupe = _MockMediaPoolItem("/tmp/gaming_zoom_loupe_plate.png")
            mp6.AppendToTimeline(
                [
                    {"mediaPoolItem": v1_gameplay, "trackIndex": 1, "recordFrame": 0, "startFrame": 0, "endFrame": 89, "mediaType": 1},
                    {"mediaPoolItem": v1_confirmed_shot, "trackIndex": 1, "recordFrame": 90, "startFrame": 0, "endFrame": 179, "mediaType": 1},
                    {"mediaPoolItem": v3_hud_loupe, "trackIndex": 3, "recordFrame": 10, "startFrame": 0, "endFrame": 99, "mediaType": 1},
                ]
            )
            six_receipt = apply_channel_resolve_project_and_color_profile(
                project=six_proj,
                timeline=tl6,
                channel_id="six_insider",
                resolve_obj=mock_resolve,
            )
            self.assertEqual(six_receipt["v1_graded_clips"], 1)
            self.assertEqual(six_receipt["color_bypassed_clips"], 2)
            v1_six_items = tl6.GetItemListInTrack("video", 1)
            self.assertTrue(v1_six_items[0].color_enabled)
            self.assertFalse(v1_six_items[1].color_enabled)  # CONFIRMED screenshot bypassed!
            self.assertFalse(tl6.GetItemListInTrack("video", 3)[0].color_enabled)  # V3 HUD bypassed!

    # ------------------------------------------------------------------
    # 3. Smart Bins, 5-Color Markers, A1..A5 Fairlight Tracks & FCPXML 1.10
    # ------------------------------------------------------------------
    def test_03_smart_bins_five_color_markers_and_fairlight_conform(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            media_dir = Path(td)
            v1_a = media_dir / "v1_hook.mp4"
            v1_b = media_dir / "v1_body.mp4"
            v2_sb = media_dir / "v2_soundbite.mp4"
            v3_cite = media_dir / "v3_citation.png"
            v3_spon = media_dir / "v3_sponsor.png"
            stems = [media_dir / f"a{i}.wav" for i in range(1, 6)]
            for p in [v1_a, v1_b, v2_sb, v3_cite, v3_spon, *stems]:
                p.write_bytes(b"MOCK_MEDIA_BYTES")

            decisions = [
                EditDecision(
                    decision_id="v1_01",
                    timeline_start_frame=0,
                    timeline_end_frame=150,
                    source_in_frame=0,
                    source_out_frame=150,
                    track_type="video",
                    track_index=1,
                    role="broll_spine",
                    chapter_index=1,
                    asset_id="vid_1",
                    media_path=str(v1_a),
                    source_id="src_sec_10k",
                    transform=TransformSpec(fusion_macro="gpu_impact_punch"),
                ),
                EditDecision(
                    decision_id="v1_02",
                    timeline_start_frame=150,
                    timeline_end_frame=300,
                    source_in_frame=0,
                    source_out_frame=150,
                    track_type="video",
                    track_index=1,
                    role="broll_spine",
                    chapter_index=2,
                    asset_id="vid_2",
                    media_path=str(v1_b),
                    transform=TransformSpec(fusion_macro="gpu_document_rostrum_drift"),
                ),
                EditDecision(
                    decision_id="v2_sb_01",
                    timeline_start_frame=30,
                    timeline_end_frame=120,
                    source_in_frame=0,
                    source_out_frame=90,
                    track_type="video",
                    track_index=2,
                    role="archival_soundbite",
                    chapter_index=1,
                    asset_id="sb_1",
                    media_path=str(v2_sb),
                    source_id="src_hearing",
                ),
                EditDecision(
                    decision_id="v3_cite_01",
                    timeline_start_frame=20,
                    timeline_end_frame=130,
                    source_in_frame=0,
                    source_out_frame=110,
                    track_type="video",
                    track_index=3,
                    role="graphic_overlay",
                    chapter_index=1,
                    asset_id="gfx_1",
                    media_path=str(v3_cite),
                    source_id="src_sec_10k",
                    graphic_spec=GraphicOverlaySpec(
                        graphic_id="gfx_1",
                        component_type="document_highlight",
                        payload={"title": "SEC Form 10-K", "excerpt": '"$4.2B off-ledger"', "source_citation": "SEC Filing"},
                    ),
                ),
                EditDecision(
                    decision_id="v3_spon_01",
                    timeline_start_frame=160,
                    timeline_end_frame=260,
                    source_in_frame=0,
                    source_out_frame=100,
                    track_type="video",
                    track_index=3,
                    role="graphic_overlay",
                    chapter_index=2,
                    asset_id="gfx_spon",
                    media_path=str(v3_spon),
                    graphic_spec=GraphicOverlaySpec(
                        graphic_id="gfx_spon",
                        component_type="sponsor_disclosure_card",
                        payload={"sponsor_name": "Acme Security", "offer_headline": "Enterprise Audit", "cta_url": "acme.test/piq"},
                    ),
                ),
            ]
            roles = ["A1_narration", "A2_interviews", "A3_music", "A4_ambience", "A5_sfx"]
            for idx, (stem_p, r_name) in enumerate(zip(stems, roles), start=1):
                decisions.append(
                    EditDecision(
                        decision_id=f"aud_{idx}",
                        timeline_start_frame=0,
                        timeline_end_frame=300,
                        source_in_frame=0,
                        source_out_frame=300,
                        track_type="audio",
                        track_index=idx,
                        role=r_name,
                        chapter_index=1,
                        asset_id=f"stem_{idx}",
                        media_path=str(stem_p),
                    )
                )

            plan = CanonicalEditPlan(
                schema_version="2.2.0",
                episode_id="piq_v22_conform",
                revision_id="rev1",
                channel_id="power_in_question",
                profile_version="2.2.0",
                spec_sha256="a" * 64,
                frame_rate_num=30,
                frame_rate_den=1,
                width=1920,
                height=1080,
                audio_sample_rate=48000,
                total_frames=300,
                decisions=decisions,
                chapter_markers=[
                    ChapterMarker(chapter_index=1, start_frame=0, title="Cold Open Evidence", is_sponsor=False),
                    ChapterMarker(chapter_index=2, start_frame=150, title="[Sponsor] Acme Security", is_sponsor=True),
                ],
                midroll_markers=[
                    MidRollBreakMarker(
                        slot_id="YT_MIDROLL_SLOT_01",
                        frame=145,
                        timestamp_sec=145.0 / 30.0,
                        youtube_studio_tc="02:05",
                        chapter_index=1,
                        bridge_type="open_loop_chapter_hinge",
                        lead_in_excerpt="Until the internal annex surfaced?",
                    )
                ],
            )

            fcpxml_out = media_dir / "conform.fcpxml"
            ResolveBackendAdapter.export_canonical_fcpxml(plan, fcpxml_out)
            tree = ET.parse(fcpxml_out)
            marker_notes = [m.attrib.get("note", "") for m in tree.findall(".//marker")]
            for expected_color in ("Blue", "Yellow", "Cyan", "Purple", "Green"):
                self.assertTrue(
                    any(f"Color={expected_color}" in n for n in marker_notes),
                    f"Missing {expected_color} marker in FCPXML 1.10: {marker_notes}",
                )
            audio_roles = {
                el.attrib.get("audioRole", "")
                for el in tree.findall(".//asset-clip")
                if "audioRole" in el.attrib
            }
            self.assertEqual(
                audio_roles,
                {
                    "A1_Narration",
                    "A2_Archival_Soundbites",
                    "A3_Music_Bed",
                    "A4_Room_Ambience",
                    "A5_Subtle_Foley",
                },
            )

            mock_resolve = _MockResolve212("Protected_User_Timeline")
            res = ResolveBackendAdapter.assemble_and_verify_resolve(
                mock_resolve,
                plan,
                fcpxml_path=fcpxml_out,
                restore_previous_project=True,
            )
            self.assertEqual(res["status"], "succeeded")
            self.assertEqual(res["preserved_previous_project"], "Protected_User_Timeline")
            self.assertEqual(
                res["media_pool_bins"],
                [
                    "01_V1_Spine_Broll",
                    "02_V2_Archival_Soundbites",
                    "03_V3_Chromium_Overlays",
                    "04_Audio_24bit_Stems",
                ],
            )
            self.assertEqual(
                res["audio_tracks_named"],
                {
                    1: "A1_Narration",
                    2: "A2_Archival_Soundbites",
                    3: "A3_Music_Bed",
                    4: "A4_Room_Ambience",
                    5: "A5_Subtle_Foley",
                },
            )
            self.assertEqual(res["fusion_macros_applied"], 2)
            self.assertTrue(res["deliver_passthrough_configured"])
            self.assertTrue(res["color_profile_applied"])
            for col in ("Blue", "Yellow", "Cyan", "Purple", "Green"):
                self.assertGreaterEqual(res["markers_by_color"].get(col, 0), 1, f"Missing live Resolve marker color {col}")

            # Verify ResolveTimelineDirector._ensure_sub_bins parity
            created_proj = mock_resolve.pm.projects[res["resolve_project_created"]]
            _, sub_bins_dir = ResolveTimelineDirector._ensure_sub_bins(created_proj.GetMediaPool())
            self.assertEqual(len(sub_bins_dir), 4)

    # ------------------------------------------------------------------
    # 4. Clause-Boundary Cut Snapping, Pacing & Semantic Clip / GPU Camera Selection
    # ------------------------------------------------------------------
    def test_04_clause_boundary_snapping_and_semantic_clip_selection(self) -> None:
        # Initial cut at frame 120 (4.000s) lands right in the middle of spoken word "subsidiary" (3.85s..4.28s).
        # Natural clause pause after "ledger," sits at 3.62s..3.85s (230ms breath gap, anchor ~3.735s -> frame 112).
        words = [
            {"word": "Auditors", "start_sec": 0.10, "end_sec": 0.65},
            {"word": "traced", "start_sec": 0.68, "end_sec": 1.15},
            {"word": "the", "start_sec": 1.18, "end_sec": 1.35},
            {"word": "offshore", "start_sec": 1.38, "end_sec": 2.10},
            {"word": "ledger,", "start_sec": 2.15, "end_sec": 3.62},
            {"word": "subsidiary", "start_sec": 3.85, "end_sec": 4.28},
            {"word": "transfers", "start_sec": 4.32, "end_sec": 5.10},
            {"word": "continued", "start_sec": 5.14, "end_sec": 6.20},
            {"word": "unchecked.", "start_sec": 6.25, "end_sec": 7.80},
        ]
        shots = [
            ShotDecision(
                shot_id="s1",
                chapter_index=1,
                segment_id="seg_1",
                beat_purpose="explain_claim",
                duration_sec=4.0,
                duration_rationale="hook",
                asset_id="a1",
                source_in_sec=0.4,
                source_out_sec=4.4,
                claim_id="c1",
                source_id="src1",
            ),
            ShotDecision(
                shot_id="s2",
                chapter_index=1,
                segment_id="seg_1",
                beat_purpose="show_evidence",
                duration_sec=4.0,
                duration_rationale="evidence",
                asset_id="a2",
                source_in_sec=0.4,
                source_out_sec=4.4,
                claim_id="c1",
                source_id="src1",
            ),
        ]
        assets = {
            "a1": AssetRecord(asset_id="a1", kind="video", original_path="/tmp/a1.mp4", duration_sec=20.0),
            "a2": AssetRecord(asset_id="a2", kind="video", original_path="/tmp/a2.mp4", duration_sec=20.0),
        }
        v1_intervals = [(0, 120), (120, 240)]
        snapped = CanonicalTimelinePlanner._snap_v1_intervals_to_clause_boundaries(
            v1_intervals=v1_intervals,
            shots=shots,
            asset_map=assets,
            words_list=words,
            rate=self.rate30,
            min_clip_hold_sec=3.2,
            max_window_sec=Fraction(9, 20),
        )
        self.assertEqual(snapped[0][0], 0)
        self.assertEqual(snapped[-1][1], 240)  # Total segment frames strictly preserved!
        cut_sec = snapped[0][1] / 30.0
        # Must snap into the [3.62, 3.85] breath pause after "ledger,", never inside [3.85, 4.28] "subsidiary"
        self.assertGreaterEqual(cut_sec, 3.60)
        self.assertLessEqual(cut_sec, 3.85)
        self.assertGreaterEqual(snapped[0][1] - snapped[0][0], 96)  # >= 3.2s hold
        self.assertGreaterEqual(snapped[1][1] - snapped[1][0], 96)

        # Dynamic editorial pacing curve check (Cold Open vs Evidence Hold)
        cold_beats = _slice_chapter_beat_durations(18.0, min_clip_sec=3.2, is_cold_open=True)
        ev_beats = _slice_chapter_beat_durations(18.0, min_clip_sec=3.2, has_primary_evidence=True)
        self.assertTrue(all(d >= 3.2 for d in cold_beats))
        self.assertAlmostEqual(sum(cold_beats), 18.0, places=2)
        self.assertGreaterEqual(len(cold_beats), len(ev_beats))

        # Smart semantic clip selection via AssetWindowAllocator
        pool = [
            AssetRecord(asset_id="v_pentagon", kind="video", original_path="/media/pentagon_defense_briefing.mp4", duration_sec=25.0),
            AssetRecord(asset_id="v_sec_10k", kind="video", original_path="/media/sec_10k_ledger_filing.mp4", duration_sec=25.0),
        ]
        allocator = AssetWindowAllocator(pool, [], min_clip_sec=3.2)
        chosen, s_in, s_out, is_still = allocator.allocate_beat_window(
            4.5,
            beat_text="The SEC 10K ledger filing exposed hidden liabilities.",
        )
        self.assertEqual(chosen.asset_id, "v_sec_10k")
        self.assertFalse(is_still)
        self.assertAlmostEqual(s_out - s_in, 4.5, places=2)

        # GPU camera preset alternation: zero consecutive identical presets
        presets_seen: list[str] = []
        prev = ""
        toggle = True
        for idx in range(1, 6):
            p_name, toggle = select_gpu_camera_preset(
                shot_index=idx,
                chapter_index=1 if idx == 1 else 2,
                channel_id="six_insider" if idx == 4 else "power_in_question",
                asset_kind="image" if idx == 3 else "video",
                color_characteristics="document_scan" if idx == 3 else "rec709_live",
                intentional_still_hold=(idx == 3),
                component_type="gaming_zoom_loupe" if idx == 4 else "",
                beat_purpose="show_evidence" if idx in (3, 4) else "explain_claim",
                prev_preset=prev,
                push_toggle=toggle,
            )
            self.assertIn(p_name, VALID_GPU_CAMERA_PRESETS)
            if presets_seen:
                self.assertNotEqual(p_name, presets_seen[-1])
            presets_seen.append(p_name)
            prev = p_name
        self.assertEqual(presets_seen[0], "gpu_impact_punch")
        self.assertEqual(presets_seen[2], "gpu_document_rostrum_drift")
        self.assertEqual(presets_seen[3], "gpu_six_insider_hud_focus")

    # ------------------------------------------------------------------
    # 5. 11-Component Cinema-Grade Design System (`tabular-nums`, `blur(14px)`, Epistemic)
    # ------------------------------------------------------------------
    def test_05_eleven_component_design_system_and_epistemic_guards(self) -> None:
        self.assertEqual(len(CORE_COMPONENTS), 11)
        self.assertEqual(self.piq_profile.audio["fish_voice_id"], "e686ae649ee44f219a108aacba206c1a")
        self.assertEqual(float(self.piq_profile.audio["target_integrated_lufs"]), -14.0)
        self.assertEqual(float(self.piq_profile.audio["max_true_peak_dbtp"]), -1.5)
        self.assertEqual(float(self.six_profile.audio["target_integrated_lufs"]), -14.0)

        # Renderer HTML generation does not require starting a browser worker
        renderer = DesignSystemRenderer.__new__(DesignSystemRenderer)

        sample_payload_base = {
            "title": "FY2025 Institutional Filing",
            "subtitle": "Form 10-K Note 14",
            "source_citation": "SEC EDGAR Filing (2025-11-04)",
            "quote": '"Off-balance-sheet commitments reached $4.28B in Q3."',
            "speaker": "Audit Committee Report",
            "excerpt": " Commitments totaling $4.28B were excluded from consolidated debt.",
            "events": [{"date": "2024 Q1", "label": "$1.1B Facility"}, {"date": "2025 Q3", "label": "$4.28B Peak"}],
            "rows": [{"metric": "Reported Debt", "left": "$1.2B", "right": "$5.48B"}],
            "left_header": "Public Deck",
            "right_header": "10-K Footnote",
            "location_name": "Wilmington, Delaware",
            "coordinates": "39.7447° N, 75.5484° W",
            "bars": [{"label": "Q1", "value": 32, "display": "$1.2B"}, {"label": "Q3", "value": 88, "display": "$4.28B"}],
            "chapter_title": "Chapter 2: The Hidden Annex",
            "next_tease": "How the Cayman entity absorbed the loss",
            "annotation_label": "Frame 1402 Minimap Coordinate",
            "sponsor_name": "Sentinel Analytics",
            "offer_headline": "Institutional Filing Monitor",
            "cta_url": "sentinel.example/piq",
            "promo_code": "PIQ",
            "hold_sec": 4.2,
        }

        for profile, status in ((self.piq_profile, "DOCUMENTED_FACT"), (self.six_profile, "CONFIRMED")):
            for comp in CORE_COMPONENTS:
                for aspect in ("16:9", "9:16"):
                    payload = dict(sample_payload_base)
                    payload["epistemic_status"] = status
                    spec = GraphicOverlaySpec(
                        graphic_id=f"{profile.channel_id}_{comp}_{aspect}",
                        component_type=comp,
                        payload=payload,
                        aspect_ratio=aspect,
                    )
                    html_doc, w, h = renderer.build_component_html(profile, spec)
                    self.assertEqual((w, h), (1080, 1920) if aspect == "9:16" else (1920, 1080))
                    self.assertIn("backdrop-filter: blur(14px)", html_doc)
                    self.assertIn("font-variant-numeric: tabular-nums", html_doc)

        # 6ixInsider must reject missing epistemic_status on non-sponsor overlays
        with self.assertRaises(LayoutReadabilityError):
            bad_payload = dict(sample_payload_base)
            bad_payload.pop("epistemic_status", None)
            renderer.build_component_html(
                self.six_profile,
                GraphicOverlaySpec(
                    graphic_id="six_missing_badge",
                    component_type="gaming_screenshot_annotation",
                    payload=bad_payload,
                ),
            )

        # Evidence hold guard: quotation_card & document_highlight require >= 3.2s
        with self.assertRaises(LayoutReadabilityError):
            short_hold = dict(sample_payload_base, epistemic_status="DOCUMENTED_FACT", hold_sec=2.1)
            renderer.build_component_html(
                self.piq_profile,
                GraphicOverlaySpec(
                    graphic_id="piq_too_fast_quote",
                    component_type="quotation_card",
                    payload=short_hold,
                ),
            )

    # ------------------------------------------------------------------
    # 6. Restraint-First Semantic `.srt`/`.vtt` Phrase Chunking
    # ------------------------------------------------------------------
    def test_06_semantic_caption_phrase_chunking_and_reset_gap(self) -> None:
        sentence = (
            'Internal treasury memos stated "zero liquidity remained in the reserve," '
            "yet executives transferred forty million dollars to the offshore trust before dawn."
        )
        tokens = sentence.split()
        seg_words = []
        cursor = 0.20
        for tok in tokens:
            dur = max(0.24, len(tok) * 0.048)
            seg_words.append({"word": tok, "start_sec": round(cursor, 3), "end_sec": round(cursor + dur, 3)})
            cursor += dur + (0.28 if tok.endswith((",", ',"', ".")) else 0.05)

        raw_cues = _partition_words_into_semantic_cues(seg_words, seg_end_sec=cursor + 0.4, max_chars_per_line=42, max_lines=2)
        self.assertGreaterEqual(len(raw_cues), 2)

        orphan_words = {"the", "a", "an", "of", "in", "to", "for"}
        reconstructed_tokens: list[str] = []
        speaker_tagged: list[tuple[float, float, float, str, str]] = []
        for idx, (st_s, en_s, next_st, text) in enumerate(raw_cues):
            lines = text.split("\n")
            self.assertLessEqual(len(lines), 2, f"Exceeded 2 lines: {text!r}")
            for ln in lines:
                self.assertLessEqual(len(ln), 42, f"Line > 42 chars ({len(ln)}): {ln!r}")
            # Check non-final cue / line1 does not strand an orphan article/preposition
            if len(lines) == 2:
                end_w = lines[0].split()[-1].lower().strip("\"'.,;!?")
                self.assertNotIn(end_w, orphan_words, f"Orphan word stranded on line 1: {lines[0]!r}")
            if idx < len(raw_cues) - 1:
                cue_end_w = lines[-1].split()[-1].lower().strip("\"'.,;!?")
                self.assertNotIn(cue_end_w, orphan_words, f"Orphan word stranded at cue end: {text!r}")
            reconstructed_tokens.extend(text.replace("\n", " ").split())
            speaker_tagged.append((st_s, en_s, next_st, text, "Narrator"))

        # 100% verbatim preservation including `"..."` quote!
        self.assertEqual(reconstructed_tokens, tokens)

        final_cues = _finalize_caption_cues_with_reset_gap(
            speaker_tagged,
            rate=self.rate30,
            timeline_duration_sec=cursor + 1.0,
        )
        self.assertEqual(len(final_cues), len(raw_cues))
        for prev_c, next_c in zip(final_cues, final_cues[1:]):
            # Non-overlapping with >= 2-frame visual reset gap where spacing permits
            self.assertGreaterEqual(next_c.start_frame - prev_c.end_frame, 2)

        # Verify 16:9 soft-sidecar vs 9:16 y:280..1460 vertical safe-zone policy
        self.assertFalse(TruthfulPackagingEngine.LONGFORM_CAPTION_POLICY["burn_in_longform"])
        self.assertEqual(TruthfulPackagingEngine.SHORT_SAFE_ZONE_9X16["y_min"], 280)
        self.assertEqual(TruthfulPackagingEngine.SHORT_SAFE_ZONE_9X16["y_max"], 1460)
        safe_res = TruthfulPackagingEngine.enforce_short_vertical_safe_zone(
            stage_y0=360,
            stage_y1=1380,
            overlay_boxes={"badge": (80, 320, 820, 440)},
        )
        self.assertTrue(safe_res.get("safe", True))

    # ------------------------------------------------------------------
    # 7. HighCPMMonetizationEngine Open-Loop Scoring, Cadence & Quote-Safe Shield
    # ------------------------------------------------------------------
    def test_07_high_cpm_open_loop_midrolls_and_quote_safe_ad_shield(self) -> None:
        flat_score, flat_ol, flat_type, _ = HighCPMMonetizationEngine.score_open_loop_bridge(
            "The quarterly meeting concluded on Tuesday afternoon.",
            is_chapter_hinge=False,
        )
        hook_score, hook_ol, hook_type, signals = HighCPMMonetizationEngine.score_open_loop_bridge(
            "Every ledger matched on paper — until auditors opened the internal annex buried on page 47?",
            is_chapter_hinge=True,
            next_text="Within 24 hours, the board froze every wire.",
        )
        self.assertFalse(flat_ol)
        self.assertEqual(flat_type, "natural_clause_valley")
        self.assertTrue(hook_ol)
        self.assertEqual(hook_type, "open_loop_chapter_hinge")
        self.assertGreater(hook_score, flat_score + 1.5)
        self.assertGreaterEqual(len(signals), 2)
        self.assertTrue(HighCPMMonetizationEngine.has_open_loop_tension("What happened next changed the probe?"))

        # Quote-safe Green-Icon ad suitability check: verbatim quoted filing protected!
        stripped = strip_verbatim_quotes('The DOJ indictment alleged "cartel violence and extortion" on page 4.')
        self.assertNotIn("extortion", stripped)

        segments = [
            NarrationSegment(
                segment_id="seg_1",
                chapter_index=1,
                chapter_title="Cold Open",
                text="Federal securities filings reveal a four billion dollar accounting discrepancy.",
                duration_sec=130.0,
            ),
            NarrationSegment(
                segment_id="seg_2",
                chapter_index=2,
                chapter_title="The Filing",
                text='Court Exhibit 9 states "explosion of debt losses" — but what happened next buried on page 19?',
                duration_sec=150.0,
            ),
            NarrationSegment(
                segment_id="seg_sponsor",
                chapter_index=3,
                chapter_title="[Sponsor] Sentinel",
                text="This investigation is supported by Sentinel Analytics.",
                is_sponsor_segment=True,
                duration_sec=40.0,
            ),
            NarrationSegment(
                segment_id="seg_4",
                chapter_index=4,
                chapter_title="The Counter-Argument",
                text="Defense counsel countered that market volatility drove the write-down — until an internal email surfaced?",
                duration_sec=220.0,
            ),
            NarrationSegment(
                segment_id="seg_5",
                chapter_index=5,
                chapter_title="The Verdict",
                text="Regulators mandated structural custody reforms across every clearinghouse.",
                duration_sec=240.0,
            ),
            NarrationSegment(
                segment_id="seg_6",
                chapter_index=6,
                chapter_title="Resolution",
                text="Institutional disclosures now require real-time collateral reporting.",
                duration_sec=220.0,
            ),
        ]
        spec = EpisodeSpec(
            schema_version="2.2.0",
            channel_id="power_in_question",
            profile_version="2.2.0",
            episode_id="piq_cpm_test",
            revision_id="r1",
            title_working="How Off-Ledger Vehicles Hid $4.2B in Institutional Debt",
            frame_rate_num=30,
            frame_rate_den=1,
            width=1920,
            height=1080,
            audio_sample_rate=48000,
            script_sha256="b" * 64,
            sources_sha256="c" * 64,
            narration_segments=segments,
            claims=[],
            sources=[
                SourceReference(
                    source_id="src1",
                    title="SEC Form 10-K",
                    provenance="SEC EDGAR",
                    date="2025-11-01",
                    url_or_locator="https://sec.gov/edgar/example",
                    rights_basis="Public Domain Federal Record",
                )
            ],
            assets=[],
            shot_decisions=[],
        )
        ad_audit = HighCPMMonetizationEngine.audit_green_icon_ad_suitability(spec, self.piq_profile)
        self.assertTrue(ad_audit.green_icon_ready, msg=f"Ad suitability failed: {ad_audit}")
        self.assertGreaterEqual(ad_audit.verbatim_quotes_protected, 1)

        timings = []
        t_cur = 0.0
        for s in segments:
            timings.append(
                {
                    "segment_id": s.segment_id,
                    "chapter_index": s.chapter_index,
                    "start_sec": t_cur,
                    "end_sec": t_cur + s.duration_sec,
                    "text": s.text,
                    "is_sponsor": s.is_sponsor_segment,
                }
            )
            t_cur += s.duration_sec

        markers, near_miss = HighCPMMonetizationEngine.plan_midroll_ad_breaks(
            spec=spec,
            rate=self.rate30,
            segment_timings=timings,
            soundbite_windows=[],
            total_frames=self.rate30.sec_to_frames(t_cur),
        )
        self.assertEqual(near_miss, "")
        self.assertGreaterEqual(len(markers), 3)
        sponsor_st, sponsor_en = 280.0, 320.0
        for idx, mk in enumerate(markers):
            self.assertGreaterEqual(mk.timestamp_sec, 90.0)
            # Enforce +/- 45s sponsor exclusion buffer!
            self.assertFalse((sponsor_st - 45.0) < mk.timestamp_sec < (sponsor_en + 45.0))
            if idx > 0:
                self.assertGreaterEqual(mk.timestamp_sec - markers[idx - 1].timestamp_sec, 125.0 - 1.0)

    # ------------------------------------------------------------------
    # 8. `sha256_file` Bounded LRU Memo & Warm `SingleOwnerBrowserWorker`
    # ------------------------------------------------------------------
    def test_08_sha256_lru_memo_and_warm_browser_worker_dom_swap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "payload.bin"
            raw_1 = b"studio_core_v22_perf_payload_" * 2048
            p.write_bytes(raw_1)
            expected_1 = hashlib.sha256(raw_1).hexdigest()

            d1 = sha256_file(p)
            self.assertEqual(d1, expected_1)
            with _SHA256_FILE_LOCK:
                memo_keys_after_1 = list(_SHA256_FILE_MEMO.keys())
            self.assertTrue(any(k[0] == str(p.resolve()) for k in memo_keys_after_1))

            # Warm hit returns identical digest
            self.assertEqual(sha256_file(p), expected_1)

            # Mutating file size/content must invalidate stat-keyed memo immediately
            raw_2 = raw_1 + b"_mutated_tail"
            p.write_bytes(raw_2)
            expected_2 = hashlib.sha256(raw_2).hexdigest()
            self.assertEqual(sha256_file(p), expected_2)
            self.assertNotEqual(expected_1, expected_2)

            # Verify SingleOwnerBrowserWorker warm inline DOM swap vs <script> full-load path deterministically
            worker = SingleOwnerBrowserWorker(cache=None)
            eval_scripts: list[str] = []
            set_content_calls: list[str] = []

            class _FakePage:
                def evaluate(self, js_code: str, arg: object = None):
                    eval_scripts.append(js_code)
                    return {
                        "ok": True,
                        "minFontPx": 22.0,
                        "boxes": {"card": [96, 760, 780, 960]},
                    }

                def set_content(self, html_str: str, wait_until: str = "load") -> None:
                    set_content_calls.append(html_str)

                def screenshot(self, type: str = "png", omit_background: bool = True) -> bytes:
                    return b"\x89PNG\r\n\x1a\nMOCK_PNG"

            fake_page = _FakePage()
            out_png_1 = Path(td) / "plate_warm.png"
            from concurrent.futures import Future

            t_warm = _QueuedTask(
                html_content="<html><body><div data-studio-card='1'>Clean Static HTML</div></body></html>",
                width=1920,
                height=1080,
                out_png=out_png_1,
                min_body_px=20,
                min_heading_px=28,
                future=Future(),
            )
            res_warm = worker._capture_via_playwright(fake_page, t_warm, use_dom_swap=True)
            self.assertEqual(len(set_content_calls), 0)
            self.assertEqual(eval_scripts[-1], PW_INLINE_DOM_SWAP_AND_CHECK_JS)
            self.assertEqual(res_warm.bounding_boxes["card"], (96, 760, 780, 960))

            out_png_2 = Path(td) / "plate_script.png"
            t_script = _QueuedTask(
                html_content="<html><body><script>window.x=1;</script><div data-studio-card='1'>Dynamic</div></body></html>",
                width=1920,
                height=1080,
                out_png=out_png_2,
                min_body_px=20,
                min_heading_px=28,
                future=Future(),
            )
            worker._capture_via_playwright(fake_page, t_script, use_dom_swap=False)
            self.assertEqual(len(set_content_calls), 1)
            self.assertEqual(eval_scripts[-1], PW_CHECK_ONLY_JS)

    # ------------------------------------------------------------------
    # 9. `resolve-choreo` Subagent FCPXML 1.10, Soundbite Guard & Self-Healer
    # ------------------------------------------------------------------
    def test_09_resolve_choreo_fcpxml_and_self_healer(self) -> None:
        self.assertEqual(_frames_rational(90, 30), "3/1s")
        self.assertEqual(_frames_rational(45, 30), "3/2s")

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            v1_m = td_p / "spine.mp4"
            v2_m = td_p / "soundbite.mp4"
            v3_q = td_p / "quote.png"
            v3_lt = td_p / "lower_third.png"
            stems = [td_p / f"stem_{i}.wav" for i in range(1, 6)]
            for f in [v1_m, v2_m, v3_q, v3_lt, *stems]:
                f.write_bytes(b"MOCK")

            placements = [
                TrackClipPlacement(
                    track_type="video",
                    track_index=1,
                    clip_id="v1_01",
                    media_path=str(v1_m),
                    record_start_frame=0,
                    record_end_frame=18000,
                    source_start_frame=0,
                    source_end_frame=18000,
                    chapter_index=1,
                    beat_index=0,
                    role="broll",
                    transform=ResolveTransformSpec(fusion_macro="invalid_unknown_macro"),
                ),
                TrackClipPlacement(
                    track_type="video",
                    track_index=2,
                    clip_id="v2_sb",
                    media_path=str(v2_m),
                    record_start_frame=60,
                    record_end_frame=180,
                    source_start_frame=0,
                    source_end_frame=120,
                    chapter_index=1,
                    beat_index=1,
                    role="soundbite",
                ),
                # Short 1.5s (45f) quotation_card colliding over V2 soundbite -> must be healed/blocked, while lower_third is allowed
                TrackClipPlacement(
                    track_type="video",
                    track_index=3,
                    clip_id="v3_clutter_quote",
                    media_path=str(v3_q),
                    record_start_frame=70,
                    record_end_frame=115,
                    source_start_frame=0,
                    source_end_frame=45,
                    chapter_index=1,
                    beat_index=1,
                    role="overlay",
                    template_name="quotation_card",
                    template_payload={"quote": '"Exhibit A"', "source_citation": "SEC"},
                ),
                TrackClipPlacement(
                    track_type="video",
                    track_index=3,
                    clip_id="v3_allowed_lt",
                    media_path=str(v3_lt),
                    record_start_frame=65,
                    record_end_frame=165,
                    source_start_frame=0,
                    source_end_frame=100,
                    chapter_index=1,
                    beat_index=1,
                    role="overlay",
                    template_name="lower_third_source_badge",
                    template_payload={"title": "Witness Testimony"},
                ),
            ]
            for idx, st_p in enumerate(stems, start=1):
                placements.append(
                    TrackClipPlacement(
                        track_type="audio",
                        track_index=idx,
                        clip_id=f"a_{idx}",
                        media_path=str(st_p),
                        record_start_frame=0,
                        record_end_frame=18000,
                        source_start_frame=0,
                        source_end_frame=18000,
                        chapter_index=1,
                        beat_index=0,
                        role=f"a{idx}",
                    )
                )

            sub_plan = EditDecisionPlan(
                project_name="PIQ_Subagent_V22",
                episode_stem="ep_v22",
                fps=30,
                resolution="1920x1080",
                total_duration_sec=600.0,
                total_frames=18000,
                midroll_eligible=True,
                cpm_diagnostics={},
                placements=placements,
                midroll_slots=[
                    MidRollSlot(
                        slot_index=1,
                        timeline_sec=120.0,
                        timeline_frame=3600,
                        timecode="00:02:00:00",
                        chapter_index=1,
                        reason="open_loop_chapter_hinge",
                        natural_pause_sec=0.35,
                        open_loop_prompt="Until the filing surfaced?",
                        mmss="02:00",
                        open_loop_score=3.8,
                    )
                ],
                retention_markers=[
                    {"frame": 0, "color": "Blue", "name": "Ch 1", "note": "Opening"},
                    {"frame": 9000, "color": "Purple", "name": "Sponsor", "note": "+/-45s exclusion"},
                ],
            )

            OverlayChoreographer.enforce_choreography_rules(sub_plan, channel_id="power_in_question")
            healer = AutonomousSelfHealer()
            with patch.object(AutonomousSelfHealer, "_read_sample_frame", return_value=None):
                with patch.object(AutonomousSelfHealer, "_estimate_horizontal_flow", return_value=0.0):
                    healer.heal_plan(sub_plan)

            v1_pl = [p for p in sub_plan.placements if p.track_type == "video" and p.track_index == 1][0]
            assert v1_pl.transform is not None
            self.assertIn(v1_pl.transform.fusion_macro, VALID_GPU_CAMERA_PRESETS)

            # V3 lower_third_source_badge preserved over V2 soundbite; non-lower-third V3 clutter shifted or removed off V2
            v3_remaining = [p for p in sub_plan.placements if p.track_type == "video" and p.track_index == 3]
            self.assertTrue(any(p.clip_id == "v3_allowed_lt" for p in v3_remaining))
            for p3 in v3_remaining:
                if p3.template_name != "lower_third_source_badge":
                    overlaps_v2 = not (p3.record_end_frame <= 60 or p3.record_start_frame >= 180)
                    self.assertFalse(overlaps_v2, f"Clutter overlay {p3.clip_id} still overlaps V2 soundbite!")

            mk_list = build_resolve_21_2_markers(sub_plan)
            mk_colors = {m["color"] for m in mk_list}
            self.assertTrue({"Blue", "Yellow", "Purple", "Green"}.issubset(mk_colors))

            out_xml = export_fcpxml_1_10(sub_plan, td_p / "subagent.fcpxml")
            xml_tree = ET.parse(out_xml)
            sub_roles = {
                el.attrib.get("audioRole", "")
                for el in xml_tree.findall(".//asset-clip")
                if "audioRole" in el.attrib
            }
            self.assertEqual(
                sub_roles,
                {
                    "A1_Narration",
                    "A2_Archival_Soundbites",
                    "A3_Music_Bed",
                    "A4_Room_Ambience",
                    "A5_Subtle_Foley",
                },
            )


if __name__ == "__main__":
    unittest.main()
