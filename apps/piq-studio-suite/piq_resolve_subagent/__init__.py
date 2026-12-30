"""
PIQ DaVinci Resolve 21.1+ Autonomous High-CPM Editing Subagent Package (v2)
Dedicated exclusively to Power in Question (`piq_engine`):
- Split-layer broadcast graphics (30fps CSS-eased Playwright ProRes 4444 on V3 + 32-bit GPU Fusion splines on V1/V2)
- DaVinci Resolve 21.1+ native `AddTransition` (with 8-frame head/tail handles) + FCPXML 1.10 offline fallback
- Procedural 3-Act Investigative Score + FFmpeg `sidechaincompress` voice ducking + final-bus `-14 LUFS` master
- Zero-halt `AutonomousSelfHealer` (auto-reframes face occlusions, smooths pan collisions, sanitizes ad-limiting stamps, and bridges near-miss 8:00 mid-roll episodes automatically)
"""
import ast
from pathlib import Path

from .autonomous_healer import AutonomousSelfHealer, HealingReceipt
from .cpm_retention_planner import (
    CPMRetentionPlanner,
    EditDecisionPlan,
    MidRollSlot,
    TrackClipPlacement,
    compute_box_transform,
)
from .fcpxml_exporter import export_fcpxml_1_10
from .overlay_choreographer import OverlayChoreographer, TactileSoundDesigner
from .procedural_score_mixer import ProceduralDocumentaryMixer
from .resolve_timeline_director import ResolveTimelineDirector

__all__ = [
    "AutonomousSelfHealer",
    "HealingReceipt",
    "CPMRetentionPlanner",
    "EditDecisionPlan",
    "TrackClipPlacement",
    "MidRollSlot",
    "compute_box_transform",
    "OverlayChoreographer",
    "TactileSoundDesigner",
    "ProceduralDocumentaryMixer",
    "export_fcpxml_1_10",
    "ResolveTimelineDirector",
    "verify_gate_compliance",
]


def verify_gate_compliance() -> bool:
    """AST & static compliance check: zero PIL.ImageDraw and zero FFmpeg 'zoompan' across package."""
    pkg_dir = Path(__file__).parent
    for py_file in sorted(pkg_dir.glob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "ImageDraw" in alias.name:
                        raise RuntimeError(f"AST Gate Violation in {py_file.name}: PIL.ImageDraw is banned.")
            elif isinstance(node, ast.ImportFrom):
                if node.module and "PIL" in node.module:
                    for alias in node.names:
                        if alias.name == "ImageDraw":
                            raise RuntimeError(f"AST Gate Violation in {py_file.name}: PIL.ImageDraw is banned.")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if py_file.name != "__init__.py" and "zoompan=" in node.value.lower():
                    raise RuntimeError(f"Compositor Gate Violation in {py_file.name}: FFmpeg zoompan is banned.")
    return True
