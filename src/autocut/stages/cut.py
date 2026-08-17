from __future__ import annotations

from pathlib import Path

from ..config import AppConfig
from ..utils import run


def _xfade_filter(segs: list[tuple[float, float]], dur: float) -> str:
    """Build a chained trim + xfade filtergraph for N keep-segments.

    Each segment i of the same input is trimmed to (start_i, end_i) into
    [v_i], then chained with `xfade`. xfade k (between clip k and k+1) starts
    at sum(d0..dk) - (k+1)*dur so every transition lands `dur` before the
    current clip ends. Output label is [vout].
    """
    n = len(segs)
    if n == 1:
        s, e = segs[0]
        return f"[0:v]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS[vout]"

    ds = [e - s for s, e in segs]
    chains: list[str] = []
    for i, (s, e) in enumerate(segs):
        chains.append(
            f"[0:v]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS[v{i}]"
        )
        chains.append(
            f"[0:a]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS[a{i}]"
        )

    offsets: list[float] = []
    acc = 0.0
    for i, d in enumerate(ds):
        acc += d
        offsets.append(acc - (i + 1) * dur)

    prev = "v0"
    for i in range(1, n):
        label = "vout" if i == n - 1 else f"x{i}"
        chains.append(
            f"[{prev}][v{i}]xfade=transition=fade:duration={dur:.3f}:"
            f"offset={offsets[i - 1]:.3f}[{label}]"
        )
        prev = label

    # audio: concat the trimmed segments (video fades have no audio counterpart)
    a_labels = "".join(f"[a{i}]" for i in range(n))
    chains.append(f"{a_labels}concat=n={n}:v=0:a=1[aout]")
    return ";".join(chains)


def cut_video(
    video: Path,
    segs: list[tuple[float, float]],
    cfg: AppConfig,
    out_dir: Path,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "cut.mp4"
    if out.exists():
        return out
    if not segs:
        raise RuntimeError("no keep-segments to cut")
    if len(segs) == 1:
        s, e = segs[0]
        run([
            "ffmpeg", "-y", "-i", str(video),
            "-ss", f"{s:.3f}", "-to", f"{e:.3f}",
            "-c:v", "libx264", "-crf", "18", "-preset", "fast",
            "-c:a", "aac", "-b:a", "160k",
            "-movflags", "+faststart", str(out),
        ])
        return out

    fc = _xfade_filter(segs, cfg.pipeline.transition_s)
    run([
        "ffmpeg", "-y", "-i", str(video),
        "-filter_complex", fc, "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-crf", "18", "-preset", "fast",
        "-c:a", "aac", "-b:a", "160k",
        "-movflags", "+faststart", str(out),
    ])
    return out
