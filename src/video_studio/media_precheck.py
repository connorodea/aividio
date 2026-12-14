"""Media dependency, codec/filter, and format pre-flight report (G48).

Inspects installed local media binaries (core ``ffmpeg`` / ``ffprobe`` plus optional CLI tools
such as ``magick``, ``sox``, ``exiftool``, ``gifsicle``, ``optipng``, ``pngquant``, ``jpegoptim``),
their versions, FFmpeg encoders/filters, ImageMagick delegates/formats when present, and any
missing capabilities. Strictly read-only — never installs packages automatically.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from video_studio.proc import run_bounded

CORE_TOOLS: dict[str, str] = {
    "ffmpeg": "FFmpeg",
    "ffprobe": "FFprobe",
}

OPTIONAL_TOOLS: dict[str, str] = {
    "magick": "ImageMagick",
    "sox": "SoX",
    "exiftool": "ExifTool",
    "gifsicle": "Gifsicle",
    "optipng": "OptiPNG",
    "pngquant": "pngquant",
    "jpegoptim": "jpegoptim",
}

_VERSION_FLAGS: dict[str, tuple[str, ...]] = {
    "ffmpeg": ("-version",),
    "ffprobe": ("-version",),
    "magick": ("--version",),
    "sox": ("--version",),
    "exiftool": ("-ver",),
    "gifsicle": ("--version",),
    "optipng": ("--version",),
    "pngquant": ("--version",),
    "jpegoptim": ("--version",),
}

KEY_FFMPEG_ENCODERS: tuple[str, ...] = ("libx264", "aac", "libvpx", "prores_ks")
KEY_FFMPEG_FILTERS: tuple[str, ...] = (
    "xfade",
    "showspectrumpic",
    "showwavespic",
    "loudnorm",
    "vignette",
    "noise",
    "colorbalance",
    "curves",
)


@dataclass(frozen=True)
class ToolStatus:
    """Availability and version probe for one CLI binary."""

    name: str
    label: str
    core: bool
    installed: bool
    path: str = ""
    version: str = ""


@dataclass(frozen=True)
class MediaDependencyReport:
    """Structured media dependency, format, and capability report."""

    tools: dict[str, ToolStatus]
    ffmpeg_encoders: dict[str, bool] = field(default_factory=dict)
    ffmpeg_filters: dict[str, bool] = field(default_factory=dict)
    imagemagick_delegates: tuple[str, ...] = ()
    imagemagick_formats: tuple[str, ...] = ()
    missing_capabilities: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """True when all core media tools (ffmpeg, ffprobe) are installed."""
        return all(t.installed for t in self.tools.values() if t.core)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tools": {name: asdict(status) for name, status in self.tools.items()},
            "ffmpeg_encoders": dict(self.ffmpeg_encoders),
            "ffmpeg_filters": dict(self.ffmpeg_filters),
            "imagemagick_delegates": list(self.imagemagick_delegates),
            "imagemagick_formats": list(self.imagemagick_formats),
            "missing_capabilities": list(self.missing_capabilities),
        }


def _run_text(cmd: list[str], *, timeout_s: int = 10) -> str:
    try:
        res = run_bounded(cmd, timeout=timeout_s)
    except Exception:
        return ""
    out = res.stdout.decode(errors="replace").strip()
    if out:
        return out
    return res.stderr.decode(errors="replace").strip()


def _probe_version(tool: str, binary_path: str) -> str:
    flags = _VERSION_FLAGS.get(tool, ("--version",))
    text = _run_text([binary_path, *flags], timeout_s=10)
    for line in text.splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned
    return "unknown"


def _probe_ffmpeg_table(ffmpeg_path: str, flag: str, names: Iterable[str]) -> dict[str, bool]:
    text = _run_text([ffmpeg_path, "-hide_banner", flag], timeout_s=15)
    tokens: set[str] = set()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            tokens.add(parts[1].strip())
    return {name: (name in tokens) for name in names}


def _probe_imagemagick_delegates(magick_path: str) -> tuple[str, ...]:
    text = _run_text([magick_path, "-list", "delegate"], timeout_s=10)
    delegates: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("-") or stripped.lower().startswith(("path:", "delegate")):
            continue
        parts = stripped.split()
        if parts:
            name = parts[0].rstrip("=").lower()
            if name:
                delegates.append(name)
    return tuple(sorted(set(delegates)))


def _probe_imagemagick_formats(magick_path: str) -> tuple[str, ...]:
    text = _run_text([magick_path, "-list", "format"], timeout_s=10)
    formats: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("-") or stripped.lower().startswith("format "):
            continue
        parts = stripped.split()
        if len(parts) >= 2:
            fmt = parts[0].rstrip("*").upper()
            if fmt.isalpha():
                formats.append(fmt)
    return tuple(sorted(set(formats)))


def media_dependency_report(*, which: Any = shutil.which) -> MediaDependencyReport:
    """Collect a read-only dependency, version, codec/filter, and format report for local media tools."""
    tools: dict[str, ToolStatus] = {}
    for name, label in {**CORE_TOOLS, **OPTIONAL_TOOLS}.items():
        binary = which(name)
        is_core = name in CORE_TOOLS
        if binary:
            tools[name] = ToolStatus(
                name=name,
                label=label,
                core=is_core,
                installed=True,
                path=str(binary),
                version=_probe_version(name, str(binary)),
            )
        else:
            tools[name] = ToolStatus(name=name, label=label, core=is_core, installed=False)

    ffmpeg_encoders: dict[str, bool] = {}
    ffmpeg_filters: dict[str, bool] = {}
    missing_caps: list[str] = []

    if tools["ffmpeg"].installed:
        ffmpeg_encoders = _probe_ffmpeg_table(tools["ffmpeg"].path, "-encoders", KEY_FFMPEG_ENCODERS)
        ffmpeg_filters = _probe_ffmpeg_table(tools["ffmpeg"].path, "-filters", KEY_FFMPEG_FILTERS)
        for enc, present in ffmpeg_encoders.items():
            if not present:
                missing_caps.append(f"ffmpeg encoder unavailable: {enc}")
        for flt, present in ffmpeg_filters.items():
            if not present:
                missing_caps.append(f"ffmpeg filter unavailable: {flt}")
    else:
        missing_caps.append("core video rendering/transcoding unavailable (ffmpeg missing)")

    if not tools["ffprobe"].installed:
        missing_caps.append("media stream inspection unavailable (ffprobe missing)")

    im_delegates: tuple[str, ...] = ()
    im_formats: tuple[str, ...] = ()
    if tools["magick"].installed:
        im_delegates = _probe_imagemagick_delegates(tools["magick"].path)
        im_formats = _probe_imagemagick_formats(tools["magick"].path)
    else:
        missing_caps.append("optional ImageMagick CLI operations unavailable (magick not installed)")

    optional_notes = {
        "sox": "optional SoX CLI effects unavailable (built-in NumPy/FFmpeg synthesis still active)",
        "exiftool": "optional metadata scrubbing/inspection via exiftool unavailable",
        "gifsicle": "optional GIF size optimization unavailable (gifsicle not installed)",
        "optipng": "optional lossless PNG optimization unavailable (optipng not installed)",
        "pngquant": "optional lossy PNG quantization unavailable (pngquant not installed)",
        "jpegoptim": "optional JPEG optimization unavailable (jpegoptim not installed)",
    }
    for name, note in optional_notes.items():
        if not tools[name].installed:
            missing_caps.append(note)

    return MediaDependencyReport(
        tools=tools,
        ffmpeg_encoders=ffmpeg_encoders,
        ffmpeg_filters=ffmpeg_filters,
        imagemagick_delegates=im_delegates,
        imagemagick_formats=im_formats,
        missing_capabilities=tuple(missing_caps),
    )


def format_media_report(report: MediaDependencyReport) -> str:
    """Format a ``MediaDependencyReport`` as a concise human-readable text report."""
    lines = ["Media Dependency & Format Report", "=" * 48, "", "Core tools:"]
    for t in report.tools.values():
        if t.core:
            tag = "OK" if t.installed else "MISSING"
            ver = f" -- {t.version}" if t.version else ""
            lines.append(f"  [{tag:>7}] {t.label:<14} {t.path or ''}{ver}".rstrip())

    lines.extend(["", "Optional tools:"])
    for t in report.tools.values():
        if not t.core:
            tag = "OK" if t.installed else "MISSING"
            ver = f" -- {t.version}" if t.version else ""
            lines.append(f"  [{tag:>7}] {t.label:<14} {ver}".rstrip())

    if report.ffmpeg_encoders or report.ffmpeg_filters:
        enc_ok = [k for k, v in report.ffmpeg_encoders.items() if v]
        flt_ok = [k for k, v in report.ffmpeg_filters.items() if v]
        lines.extend(
            [
                "",
                f"FFmpeg encoders present: {', '.join(enc_ok) or 'none'}",
                f"FFmpeg filters present:  {', '.join(flt_ok) or 'none'}",
            ]
        )

    if report.imagemagick_formats:
        sample = ", ".join(report.imagemagick_formats[:12])
        suffix = f" (+{len(report.imagemagick_formats) - 12} more)" if len(report.imagemagick_formats) > 12 else ""
        lines.append(f"ImageMagick formats:     {sample}{suffix}")
    if report.imagemagick_delegates:
        lines.append(f"ImageMagick delegates:   {', '.join(report.imagemagick_delegates[:12])}")

    if report.missing_capabilities:
        lines.extend(["", "Missing capabilities:"])
        for cap in report.missing_capabilities:
            lines.append(f"  - {cap}")
    return "\n".join(lines)


__all__ = [
    "CORE_TOOLS",
    "KEY_FFMPEG_ENCODERS",
    "KEY_FFMPEG_FILTERS",
    "OPTIONAL_TOOLS",
    "MediaDependencyReport",
    "ToolStatus",
    "format_media_report",
    "media_dependency_report",
]
