"""A tiny synthetic FilmFusion-style library and the effects pack built from it (for effects tests)."""

import importlib.util
import shutil
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "effects_pack.py"
FONT = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "assets" / "fonts" / "DejaVuSans-Bold.ttf"


def load_pack_module():
    spec = importlib.util.spec_from_file_location("effects_pack", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def make_library(root: Path) -> Path:
    """Folders mirror the real 2024 drive so the pack builder's folder rules apply."""
    tr = root / "FILM_FUSION" / "TRANSITIONS"
    gates = root / "VIDMATION" / "overlays" / "Transitions"
    ov = root / "FILM_FUSION" / "OVERLAYS"
    dup = root / "VIDEO_AUTOMATION" / "grain:scratch_overlay"
    for d in (tr, gates, ov, dup, root / "FILM_FUSION" / "SFX", root / "FILM_FUSION" / "BG_MUSIC"):
        d.mkdir(parents=True, exist_ok=True)
    # A dark flash with its own sound (-> screen blend + extracted sfx).
    _ff(
        "-f", "lavfi", "-i", "color=c=black:s=320x180:r=24:d=0.5,drawbox=x=90:y=40:w=140:h=100:color=white:t=fill",
        "-f", "lavfi", "-i", "sine=frequency=660:duration=0.5",
        "-shortest", "-pix_fmt", "yuv420p", "-c:a", "aac", str(tr / "FG_Flash_S.mp4"),
    )  # fmt: skip
    # A white film gate with black edges (-> multiply).
    _ff(
        "-f", "lavfi", "-i", "color=c=white:s=320x180:r=24:d=0.5,drawbox=x=0:y=0:w=320:h=180:color=black:t=12",
        "-pix_fmt", "yuv420p", str(gates / "FG_Gate_M.mp4"),
    )  # fmt: skip
    # Mid-grey grain (-> overlay) and sparse dust on black (-> screen); the dust also exists as a duplicate copy.
    _ff(
        "-f", "lavfi", "-i", "color=c=gray:s=320x180:r=25:d=2,noise=alls=40:allf=t",
        "-pix_fmt", "yuv420p", str(ov / "16mm Grain.mp4"),
    )  # fmt: skip
    _ff(
        "-f", "lavfi", "-i", "color=c=black:s=320x180:r=25:d=2,noise=alls=12:allf=t",
        "-pix_fmt", "yuv420p", str(ov / "Dirt film.mp4"),
    )  # fmt: skip
    shutil.copyfile(ov / "Dirt film.mp4", dup / "Dirt film.mp4")
    _ff(
        "-f", "lavfi", "-i", "color=c=black@0.0:s=320x180,format=rgba,drawbox=x=0:y=0:w=320:h=180:color=black@1:t=10",
        "-frames:v", "1", str(ov / "Frame.png"),
    )  # fmt: skip
    _ff(
        "-f", "lavfi", "-i", "sine=frequency=1200:duration=0.3", "-ar", "44100", str(root / "FILM_FUSION/SFX/click.wav")
    )
    _ff(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=220:duration=40",
        "-ar",
        "44100",
        str(root / "FILM_FUSION/BG_MUSIC/bed.mp3"),
    )
    lut_dir = root / "FILM_FUSION" / "MOTION TEMPLATES" / "LUTS" / "Vintage LUT"
    lut_dir.mkdir(parents=True)
    rows = [
        f"{min(r * 1.0 + 0.05, 1):.3f} {g * 0.95:.3f} {b * 0.8:.3f}" for b in (0, 1) for g in (0, 1) for r in (0, 1)
    ]
    (lut_dir / "Vintage LUT 01.cube").write_text("TITLE warm\nLUT_3D_SIZE 2\n" + "\n".join(rows) + "\n")
    (lut_dir / "Broken.cube").write_text("LUT_3D_SIZE 4\n0 0 0\n")
    fonts = root / "FILM_FUSION" / "FONTS" / "_fonts (.ttf)"
    fonts.mkdir(parents=True)
    shutil.copyfile(FONT, fonts / "DejaVuBold-Ab3x.ttf")
    # Not effects: footage folders and editor templates are skipped.
    (root / "FILM_FUSION" / "STOCK_FOOTAGE").mkdir()
    shutil.copyfile(ov / "Dirt film.mp4", root / "FILM_FUSION" / "STOCK_FOOTAGE" / "clip.mp4")
    return root


def build_test_pack(tmp: Path) -> tuple[Path, dict]:
    pack = load_pack_module()
    lib = make_library(tmp / "library")
    out = tmp / "pack"
    manifest = pack.build_pack(lib, out, log=lambda _m: None)
    return out, manifest
