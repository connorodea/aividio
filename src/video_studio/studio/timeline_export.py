"""Export an edit list to desktop-editor interchange formats: OTIO JSON, FCPXML 1.10 and CMX3600 EDL.

Pure and deterministic: no I/O, no timestamps, ids derived from the clip index. Every cut is snapped to whole
frames of the source rate (exact rationals, so 29.97 is 30000/1001), and record positions are accumulated in frames
so clips are contiguous with no drift.

Choices worth knowing:
- OTIO captions are `Marker.2` entries on the video track (track time), not a separate caption track.
- FCPXML captions are `<marker>` children of the clip that holds the caption's start (not `<title>`, to stay DTD-valid).
- EDL is always NON-DROP FRAME with a timecode base of round(fps); at 29.97/59.94 its timecode drifts from wall
  clock by about 0.1%. Video events are numbered 001..N, then audio events continue at N+1.
- Relative media paths are written as given; absolute paths become `file://` URLs in FCPXML.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from urllib.parse import quote

from video_studio.edit_ops import Edl


@dataclass(frozen=True)
class ExportSource:
    name: str
    path: str
    duration_ms: int
    width: int
    height: int
    fps: float
    has_audio: bool = True


@dataclass(frozen=True)
class ExportCaption:
    text: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class _Clip:
    src_in: int
    frames: int
    rec_in: int


@dataclass(frozen=True)
class _Plan:
    num: int
    den: int
    clips: tuple[_Clip, ...]
    source_frames: int

    @property
    def total_frames(self) -> int:
        return sum(c.frames for c in self.clips)

    @property
    def rate(self) -> float:
        return self.num / self.den

    def frames(self, ms: int) -> int:
        return _ms_to_frames(ms, self.num, self.den)


def _rational_rate(fps: float) -> tuple[int, int]:
    if fps <= 0:
        raise ValueError(f"fps must be positive, got {fps}")
    if abs(fps - round(fps)) < 1e-6 and round(fps) > 0:
        return round(fps), 1
    n = round(fps * 1.001)
    if n > 0 and abs(fps - n / 1.001) < 0.01:
        return n * 1000, 1001
    f = Fraction(fps).limit_denominator(1001)
    return f.numerator, f.denominator


def _ms_to_frames(ms: int, num: int, den: int) -> int:
    """Nearest whole frame (ties up) for a millisecond position at num/den frames per second."""
    return (2 * ms * num + den * 1000) // (2 * den * 1000)


def _plan(edl: Edl, source: ExportSource) -> _Plan:
    if not edl.segments:
        raise ValueError("cannot export an empty edit list")
    num, den = _rational_rate(source.fps)
    clips: list[_Clip] = []
    rec = 0
    for i, seg in enumerate(edl.segments):
        if seg.src_start_ms < 0 or seg.src_end_ms > source.duration_ms or seg.src_end_ms <= seg.src_start_ms:
            raise ValueError(
                f"segment {i} [{seg.src_start_ms}, {seg.src_end_ms}) ms is outside the source "
                f"(0..{source.duration_ms} ms)"
            )
        a = _ms_to_frames(seg.src_start_ms, num, den)
        b = _ms_to_frames(seg.src_end_ms, num, den)
        n = max(1, b - a)
        clips.append(_Clip(a, n, rec))
        rec += n
    return _Plan(num, den, tuple(clips), max(1, _ms_to_frames(source.duration_ms, num, den)))


def _check_captions(captions: Sequence[ExportCaption]) -> None:
    for c in captions:
        if c.start_ms < 0 or c.end_ms < c.start_ms:
            raise ValueError(f"caption {c.text!r} has an invalid range {c.start_ms}..{c.end_ms} ms")


_XML_BAD = re.compile("[^\x09\x0a\x0d\x20-퟿-�\U00010000-\U0010ffff]")


def _xml_text(s: str) -> str:
    return _XML_BAD.sub("", s)


def _rt(frames: int, rate: float) -> dict:
    return {"OTIO_SCHEMA": "RationalTime.1", "rate": rate, "value": float(frames)}


def _tr(start: int, frames: int, rate: float) -> dict:
    return {"OTIO_SCHEMA": "TimeRange.1", "duration": _rt(frames, rate), "start_time": _rt(start, rate)}


def to_otio(edl: Edl, source: ExportSource, captions: Sequence[ExportCaption] = (), name: str = "Edit") -> str:
    """OpenTimelineIO JSON: a Stack with a video track (and an audio track if the source has audio)."""
    plan = _plan(edl, source)
    _check_captions(captions)
    rate = plan.rate

    def clip(i: int, c: _Clip) -> dict:
        return {
            "OTIO_SCHEMA": "Clip.1",
            "name": source.name,
            "source_range": _tr(c.src_in, c.frames, rate),
            "media_reference": {
                "OTIO_SCHEMA": "ExternalReference.1",
                "name": source.name,
                "available_range": _tr(0, plan.source_frames, rate),
                "available_image_bounds": None,
                "target_url": source.path,
                "metadata": {},
            },
            "effects": [],
            "markers": [],
            "enabled": True,
            "metadata": {"clip_index": i},
        }

    def track(kind: str, track_name: str, markers: list[dict]) -> dict:
        return {
            "OTIO_SCHEMA": "Track.1",
            "name": track_name,
            "kind": kind,
            "source_range": None,
            "children": [clip(i, c) for i, c in enumerate(plan.clips)],
            "effects": [],
            "markers": markers,
            "enabled": True,
            "metadata": {},
        }

    markers = [
        {
            "OTIO_SCHEMA": "Marker.2",
            "name": cap.text,
            "color": "GREEN",
            "marked_range": _tr(
                min(plan.frames(cap.start_ms), plan.total_frames),
                max(1, plan.frames(cap.end_ms) - plan.frames(cap.start_ms)),
                rate,
            ),
            "metadata": {},
        }
        for cap in captions
    ]
    tracks = [track("Video", "Video 1", markers)]
    if source.has_audio:
        tracks.append(track("Audio", "Audio 1", []))
    doc = {
        "OTIO_SCHEMA": "Timeline.1",
        "name": name,
        "global_start_time": None,
        "metadata": {},
        "tracks": {
            "OTIO_SCHEMA": "Stack.1",
            "name": "tracks",
            "source_range": None,
            "children": tracks,
            "effects": [],
            "markers": [],
            "enabled": True,
            "metadata": {},
        },
    }
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def _t(frames: int, plan: _Plan) -> str:
    return "0s" if frames == 0 else f"{frames * plan.den}/{plan.num}s"


def _file_url(path: str) -> str:
    if "://" in path:
        return path
    if path.startswith("/"):
        return "file://" + quote(path)
    return quote(path)


def to_fcpxml(edl: Edl, source: ExportSource, captions: Sequence[ExportCaption] = (), name: str = "Edit") -> str:
    """FCPXML 1.10: one asset, one spine of contiguous asset-clips, captions as clip markers."""
    plan = _plan(edl, source)
    _check_captions(captions)
    root = ET.Element("fcpxml", version="1.10")
    res = ET.SubElement(root, "resources")
    ET.SubElement(
        res,
        "format",
        id="r1",
        name=f"FFVideoFormat{source.height}p",
        frameDuration=f"{plan.den}/{plan.num}s",
        width=str(source.width),
        height=str(source.height),
    )
    asset = ET.SubElement(
        res,
        "asset",
        id="r2",
        name=_xml_text(source.name),
        start="0s",
        duration=_t(plan.source_frames, plan),
        hasVideo="1",
        hasAudio="1" if source.has_audio else "0",
        format="r1",
    )
    ET.SubElement(asset, "media-rep", kind="original-media", src=_xml_text(_file_url(source.path)))
    lib = ET.SubElement(root, "library")
    event = ET.SubElement(lib, "event", name=_xml_text(name))
    project = ET.SubElement(event, "project", name=_xml_text(name))
    seq = ET.SubElement(
        project, "sequence", format="r1", duration=_t(plan.total_frames, plan), tcStart="0s", tcFormat="NDF"
    )
    spine = ET.SubElement(seq, "spine")
    elems = [
        ET.SubElement(
            spine,
            "asset-clip",
            ref="r2",
            name=_xml_text(source.name),
            offset=_t(c.rec_in, plan),
            start=_t(c.src_in, plan),
            duration=_t(c.frames, plan),
            format="r1",
        )
        for c in plan.clips
    ]
    for cap in captions:
        pos = min(plan.frames(cap.start_ms), plan.total_frames - 1)
        idx = max(i for i, c in enumerate(plan.clips) if c.rec_in <= pos)
        c = plan.clips[idx]
        ET.SubElement(
            elems[idx],
            "marker",
            start=_t(c.src_in + pos - c.rec_in, plan),
            duration=_t(max(1, plan.frames(cap.end_ms) - plan.frames(cap.start_ms)), plan),
            value=_xml_text(cap.text),
        )
    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + ET.tostring(root, encoding="unicode") + "\n"


def _tc(frames: int, base: int) -> str:
    s, f = divmod(frames, base)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}:{f:02d}"


def to_cmx3600(edl: Edl, source: ExportSource, name: str = "Edit") -> str:
    """CMX3600 EDL, NON-DROP FRAME, reel AX, record timecode starting at 01:00:00:00."""
    plan = _plan(edl, source)
    base = round(source.fps)
    rec0 = 3600 * base
    one_line = " ".join(_xml_text(name).split())
    clip_name = " ".join(_xml_text(source.name).split())
    lines = [f"TITLE: {one_line}", "FCM: NON-DROP FRAME", ""]
    tracks = ["V", "A"] if source.has_audio else ["V"]
    n = 0
    for kind in tracks:
        for c in plan.clips:
            n += 1
            lines.append(
                f"{n:03d}  AX       {kind:<5} C        "
                f"{_tc(c.src_in, base)} {_tc(c.src_in + c.frames, base)} "
                f"{_tc(rec0 + c.rec_in, base)} {_tc(rec0 + c.rec_in + c.frames, base)}"
            )
            lines.append(f"* FROM CLIP NAME: {clip_name}")
    return "\n".join(lines) + "\n"


EXPORTERS: dict[str, tuple[Callable[..., str], str, str]] = {
    "otio": (to_otio, "application/json", ".otio"),
    "fcpxml": (to_fcpxml, "application/xml", ".fcpxml"),
    "edl": (to_cmx3600, "text/plain; charset=utf-8", ".edl"),
}
