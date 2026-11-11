"""
PIQ Engine - Unified Production Entry Point & Real Assertion Self-Test (Upgraded v2)
Fixes Gate 3 synthetic false-positive (`dist == 0` on uniform arrays) and verifies `studio_core` integration.
"""
import ast
import os
import sys
import tempfile
from pathlib import Path
import numpy as np

from .compositor import CompositorGate
from .broll_auditor import BRollAuditor, run_ocr_canary
from .audio_gate import AudioGate
from .beat_planner import BeatPlanner
from .post_audit import PostAuditGate
from .cli import get_build_root, resolve_build_root

__all__ = [
    "CompositorGate",
    "BRollAuditor",
    "AudioGate",
    "BeatPlanner",
    "PostAuditGate",
    "get_build_root",
    "resolve_build_root",
]


def assert_renderer_wiring():
    renderer_path = Path(__file__).parent / "renderer.py"
    source = renderer_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(renderer_path))
    imported_names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported_names.add(alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add(alias.name)
    assert "BeatPlanner" in imported_names, "Wiring Error: renderer.py must import BeatPlanner"
    assert "PlaywrightRenderer" in imported_names, "Wiring Error: renderer.py must import PlaywrightRenderer"


def run_self_test() -> bool:
    print("=" * 64)
    print("STUDIO CORE + PIQ ENGINE: VERIFIED OPERATIONAL SELF-TEST")
    print("=" * 64)

    tpl_dir = Path(__file__).parent / "templates"
    required_tpls = [
        "chapter_banner.html", "pip_dossier_stamp.html", "lower_left_sweep.html",
        "split_screen_5050.html", "progressive_cards.html", "source_badge.html",
        "sponsor_lower_third.html", "end_screen_funnel.html",
    ]
    for t in required_tpls:
        assert (tpl_dir / t).exists(), f"Missing template: {tpl_dir / t}"
    from studio_core.design_system import CORE_COMPONENTS
    assert len(CORE_COMPONENTS) >= 11, f"Expected >=11 studio_core components, got {len(CORE_COMPONENTS)}"
    print(f"OK Gate 1: All {len(required_tpls)} legacy templates + {len(CORE_COMPONENTS)} studio_core components verified.")

    try:
        CompositorGate.audit_ffmpeg_cmd(["ffmpeg", "-vf", "zoompan=z=1.05", "out.mp4"])
        return False
    except RuntimeError:
        print("OK Gate 2: FFmpeg 'zoompan' ban verified.")

    run_ocr_canary()
    # Fixed Gate 3: test horizontally opposing gradients (left->right vs right->left) and assert dist == 64!
    grad_lr = np.tile(np.linspace(0, 255, 100, dtype=np.uint8), (100, 1))
    grad_rl = np.fliplr(grad_lr)
    img_lr = np.stack([grad_lr] * 3, axis=-1)
    img_rl = np.stack([grad_rl] * 3, axis=-1)
    dist = BRollAuditor.hamming_distance(BRollAuditor.dhash(img_lr), BRollAuditor.dhash(img_rl))
    assert dist == 64, f"Gate 3 dHash assertion failed: expected 64 on inverted gradients, got {dist}"
    print(f"OK Gate 3: dHash gradient discrimination asserted (dist={dist}/64).")

    from studio_core.schemas import ChannelProfile
    repo_root = Path(__file__).parent.parent
    piq_prof = ChannelProfile.load(repo_root / "profiles" / "power_in_question.json")
    six_prof = ChannelProfile.load(repo_root / "profiles" / "six_insider.json")
    assert piq_prof.channel_id == "power_in_question" and six_prof.channel_id == "six_insider"
    print("OK Gate 4: Dual-channel profiles (Power In Question + 6ixInsider) loaded and verified.")

    assert_renderer_wiring()
    fusion_dir = repo_root / "assets" / "fusion"
    for s in ("gpu_impact_punch.setting", "gpu_subtle_pull_out.setting", "gpu_subtle_push_in.setting"):
        assert (fusion_dir / s).exists(), f"Missing Fusion asset: {s}"
    print("OK Gate 5: Fusion setting assets & renderer wiring verified.")

    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        unwritable_target = td_p / "g_drive_offload"
        unwritable_target.mkdir()
        os.chmod(unwritable_target, 0o555)
        sym = td_p / "build_assets"
        sym.symlink_to(unwritable_target)
        fb = resolve_build_root(sym)
        os.chmod(unwritable_target, 0o755)
        assert ".piq_cache" in str(fb), f"Expected .piq_cache fallback, got {fb}"
    print("OK Gate 6: Disconnected drive symlink fallback verified.")
    return True


if __name__ == "__main__":
    sys.exit(0 if run_self_test() else 1)
