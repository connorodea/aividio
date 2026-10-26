"""Terminal visuals for the CLI: live pipeline progress, frame thumbnails, timeline strip, waveform."""

import array
import shutil
import subprocess
import time
from pathlib import Path

from PIL import Image
from rich.console import Group
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

STAGES = [
    ("research", "Research"),
    ("script", "Script"),
    ("media", "Visuals"),
    ("narration", "Narration"),
    ("timeline", "Timeline"),
    ("render", "Render"),
]
# Stages of a job made from an uploaded video (caption_pipeline.STAGES).
UPLOAD_STAGES = [
    ("upload", "Upload"),
    ("transcribe", "Transcribe"),
    ("cut", "Cut"),
    ("captions", "Captions"),
    ("render", "Render"),
]
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPARK = "▁▂▃▄▅▆▇█"
SCENE_COLORS = ["#f59e0b", "#3b82f6", "#ec4899", "#10b981", "#8b5cf6", "#ef4444", "#14b8a6", "#eab308"]


def _fmt_s(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def progress_panel(job: dict, started: float, tick: int) -> Panel:
    status, stage = job["status"], job.get("stage")
    progress = float(job.get("progress") or 0.0)
    stages = UPLOAD_STAGES if job.get("source_upload_id") else STAGES
    done_idx = {"succeeded": len(stages)}.get(status)
    current = next((i for i, (key, _) in enumerate(stages) if key == stage), None)
    if done_idx is None:
        done_idx = current if current is not None else 0
    rows = Table.grid(padding=(0, 1))
    for i, (_, label) in enumerate(stages):
        if i < done_idx:
            rows.add_row(Text("✔", style="green"), Text(label, style="green"))
        elif i == done_idx and status == "running":
            rows.add_row(Text(SPIN[tick % len(SPIN)], style="cyan"), Text(label, style="bold cyan"))
        elif status == "failed" and i == done_idx:
            rows.add_row(Text("✘", style="red"), Text(label, style="red"))
        else:
            rows.add_row(Text("·", style="dim"), Text(label, style="dim"))
    elapsed = time.monotonic() - started
    eta = f"  ETA {_fmt_s(elapsed / progress - elapsed)}" if 0.05 < progress < 1 else ""
    bar = Table.grid(padding=(0, 1))
    bar.add_row(
        ProgressBar(total=1.0, completed=progress, width=40),
        Text(f"{progress:>4.0%}", style="bold"),
        Text(f"{_fmt_s(elapsed)}{eta}", style="dim"),
    )
    status_style = {"succeeded": "green", "failed": "red", "cancelled": "yellow"}.get(status, "cyan")
    detail = job.get("detail") or ("waiting for a worker" if status == "queued" else "")
    title = Text.assemble(("Job ", "bold"), (job["id"][:8], "bold magenta"), "  ", (status, status_style))
    body = Group(Text(job["topic"], style="italic"), Text(""), rows, Text(""), bar, Text(detail, style="dim"))
    return Panel(body, title=title, border_style=status_style, width=72)


def batch_table(batch: dict, started: float) -> Table:
    t = Table(
        title=f"Batch {batch['name']} — {batch['progress']:.0%} — {_fmt_s(time.monotonic() - started)}",
        title_justify="left",
    )
    t.add_column("#", justify="right", style="dim")
    t.add_column("topic", max_width=40)
    t.add_column("status")
    t.add_column("progress", width=24)
    t.add_column("detail", style="dim", max_width=30)
    colors = {"succeeded": "green", "failed": "red", "cancelled": "yellow", "running": "cyan"}
    for i, j in enumerate(batch["jobs"], 1):
        t.add_row(
            str(i),
            j["topic"],
            Text(j["status"], style=colors.get(j["status"], "white")),
            ProgressBar(total=1.0, completed=float(j["progress"] or 0), width=20),
            j.get("detail") or "",
        )
    return t


def summary_table(result: dict, files: dict[str, Path]) -> Table:
    t = Table(title="Output", show_header=False, box=None, padding=(0, 2))
    t.add_column(style="bold")
    t.add_column()
    t.add_row("Title", result.get("title", ""))
    t.add_row("Resolution", f"{result['width']}×{result['height']}")
    t.add_row("Duration", f"{result['duration_ms'] / 1000:.1f} s")
    t.add_row("Codecs", f"{result['video_codec']} / {result['audio_codec']}")
    t.add_row("Scenes / captions", f"{result.get('scenes')} / {result.get('captions')}")
    t.add_row("Size", f"{result['size_bytes'] / 1e6:.1f} MB")
    t.add_row("SHA-256", result.get("sha256", "")[:16] + "…")
    for name, path in files.items():
        t.add_row(name, str(path))
    return t


def half_block(img: Image.Image, cols: int) -> Text:
    """Render an image with ▀ cells: each character shows two vertical pixels."""
    w, h = img.size
    rows = max(1, round(cols * h / w / 2))
    small = img.convert("RGB").resize((cols, rows * 2), Image.Resampling.LANCZOS)
    px = small.load()
    out = Text()
    for y in range(0, rows * 2, 2):
        for x in range(cols):
            top, bot = px[x, y], px[x, y + 1]
            out.append("▀", style=f"rgb({top[0]},{top[1]},{top[2]}) on rgb({bot[0]},{bot[1]},{bot[2]})")
        out.append("\n")
    return out


def extract_frames(video: Path, times_s: list[float], out_dir: Path) -> list[Path]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    frames = []
    for i, t in enumerate(times_s):
        dest = out_dir / f"frame_{i:02d}.png"
        subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{t:.3f}",
                "-i",
                str(video),
                "-frames:v",
                "1",
                "-update",
                "1",
                "-vf",
                "scale=270:-2",
                str(dest),
            ],
            check=True,
            timeout=60,
            capture_output=True,
        )
        frames.append(dest)
    return frames


def storyboard(frames: list[Path], labels: list[str], cols: int = 16) -> Table:
    grid = Table.grid(padding=(0, 1))
    for _ in frames:
        grid.add_column()
    grid.add_row(*[half_block(Image.open(f), cols) for f in frames])
    grid.add_row(*[Text(lbl[:cols], style="dim") for lbl in labels])
    return grid


def contact_sheet(frames: list[Path], dest: Path) -> Path:
    imgs = [Image.open(f).convert("RGB") for f in frames]
    w, h = imgs[0].size
    sheet = Image.new("RGB", (w * len(imgs) + 8 * (len(imgs) + 1), h + 16), (17, 17, 17))
    for i, im in enumerate(imgs):
        sheet.paste(im, (8 + i * (w + 8), 8))
    sheet.save(dest)
    return dest


def timeline_strip(timeline: dict, width: int = 64) -> Group:
    total = timeline["duration_ms"]
    scale = width / total
    scenes = sorted((i for i in timeline["items"] if i["type"] == "visual"), key=lambda i: i["start_ms"])
    caps = sorted((i for i in timeline["items"] if i["type"] == "caption"), key=lambda i: i["start_ms"])
    scene_line = Text()
    cursor = 0
    for n, s in enumerate(scenes):
        end = round((s["start_ms"] + s["duration_ms"]) * scale) if n < len(scenes) - 1 else width
        scene_line.append(
            f"{n + 1}".center(max(end - cursor, 0), " ")[: max(end - cursor, 0)],
            style=f"black on {SCENE_COLORS[n % len(SCENE_COLORS)]}",
        )
        cursor = end
    cue_line = [" "] * width
    for c in caps:
        cue_line[min(width - 1, round(c["start_ms"] * scale))] = "│"
    axis = Text(f"0:00{' ' * (width - 9)}{_fmt_s(total / 1000):>5}", style="dim")
    return Group(
        Text("scenes   ", style="bold") + scene_line,
        Text("captions ", style="bold") + Text("".join(cue_line), style="yellow"),
        Text("         ") + axis,
    )


def waveform(video: Path, width: int = 64) -> Text | None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    raw = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(video), "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout
    samples = array.array("h", raw[: len(raw) // 2 * 2])
    if not samples:
        return None
    step = max(1, len(samples) // width)
    peaks = [max((abs(x) for x in samples[i : i + step]), default=0) for i in range(0, step * width, step)]
    top = max(peaks) or 1
    return Text("audio    ", style="bold") + Text(
        "".join(SPARK[min(len(SPARK) - 1, p * len(SPARK) // (top + 1))] for p in peaks), style="green"
    )
