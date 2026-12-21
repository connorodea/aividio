import json
import xml.etree.ElementTree as ET
from fractions import Fraction

import pytest

from video_studio.edit_ops import Edl, Segment
from video_studio.studio.timeline_export import (
    EXPORTERS,
    ExportCaption,
    ExportSource,
    to_cmx3600,
    to_fcpxml,
    to_otio,
)


def src(fps: float = 24, **kw) -> ExportSource:
    base = dict(name="talk.mp4", path="/media/talk.mp4", duration_ms=60_000, width=1080, height=1920, fps=fps)
    base.update(kw)
    return ExportSource(**base)


def edl(*ranges: tuple[int, int], duration: int = 60_000) -> Edl:
    segs, out = [], 0
    for a, b in ranges:
        segs.append(Segment(a, b, out))
        out += b - a
    return Edl(duration, tuple(segs), ())


BASIC = edl((1000, 3000), (5000, 9500), (20_000, 21_000))


def fcp_clips(xml: str):
    root = ET.fromstring(xml.split("\n", 2)[2])  # noqa: S314 - our own output
    fd = Fraction(root.find("resources/format").get("frameDuration").rstrip("s"))
    clips = root.findall("library/event/project/sequence/spine/asset-clip")
    return root, fd, clips


def secs(s: str) -> Fraction:
    return Fraction(0) if s == "0s" else Fraction(s.rstrip("s"))


def test_otio_structure_24fps():
    doc = json.loads(to_otio(BASIC, src(24)))
    assert doc["OTIO_SCHEMA"] == "Timeline.1"
    assert doc["tracks"]["OTIO_SCHEMA"] == "Stack.1"
    v, a = doc["tracks"]["children"]
    assert (v["OTIO_SCHEMA"], v["kind"]) == ("Track.1", "Video")
    assert a["kind"] == "Audio"
    first = v["children"][0]
    assert first["OTIO_SCHEMA"] == "Clip.1"
    sr = first["source_range"]
    assert sr["OTIO_SCHEMA"] == "TimeRange.1"
    assert sr["start_time"] == {"OTIO_SCHEMA": "RationalTime.1", "rate": 24.0, "value": 24.0}
    assert sr["duration"]["value"] == 48.0
    ref = first["media_reference"]
    assert ref["OTIO_SCHEMA"] == "ExternalReference.1"
    assert ref["target_url"] == "/media/talk.mp4"
    assert ref["available_range"]["duration"]["value"] == 60 * 24


def test_otio_2997_rate_is_exact_rational():
    doc = json.loads(to_otio(BASIC, src(29.97)))
    clip = doc["tracks"]["children"][0]["children"][0]
    assert clip["source_range"]["start_time"]["rate"] == 30000 / 1001
    assert clip["source_range"]["start_time"]["value"] == 30.0


def test_otio_no_audio_track():
    doc = json.loads(to_otio(BASIC, src(has_audio=False)))
    assert [t["kind"] for t in doc["tracks"]["children"]] == ["Video"]


def test_otio_captions_are_markers():
    caps = [ExportCaption("Hello world", 500, 1500), ExportCaption("Second", 2500, 3000)]
    v = json.loads(to_otio(BASIC, src(24), caps))["tracks"]["children"][0]
    assert [m["OTIO_SCHEMA"] for m in v["markers"]] == ["Marker.2", "Marker.2"]
    assert v["markers"][0]["name"] == "Hello world"
    assert v["markers"][0]["marked_range"]["start_time"]["value"] == 12.0
    assert v["markers"][0]["marked_range"]["duration"]["value"] == 24.0


def test_otio_reordered_segments_keep_output_order():
    e = edl((20_000, 21_000), (1000, 2000))
    clips = json.loads(to_otio(e, src(24)))["tracks"]["children"][0]["children"]
    assert [c["source_range"]["start_time"]["value"] for c in clips] == [480.0, 24.0]


def test_otio_deterministic():
    assert to_otio(BASIC, src(), name="x") == to_otio(BASIC, src(), name="x")


def test_otio_readback_with_library():
    otio = pytest.importorskip("opentimelineio")
    tl = otio.adapters.read_from_string(to_otio(BASIC, src(29.97)), "otio_json")
    assert len(tl.video_tracks()) == 1
    assert len(tl.video_tracks()[0]) == 3
    assert tl.duration().rate == pytest.approx(30000 / 1001)


@pytest.mark.parametrize("fps", [24, 29.97, 30, 25, 60, 23.976, 59.94])
def test_fcpxml_contiguous_and_frame_aligned(fps):
    root, fd, clips = fcp_clips(to_fcpxml(BASIC, src(fps)))
    assert len(clips) == 3
    pos = Fraction(0)
    for c in clips:
        off, start, dur = (secs(c.get(k)) for k in ("offset", "start", "duration"))
        assert off == pos
        for v in (off, start, dur):
            assert (v / fd).denominator == 1
        assert dur > 0
        pos += dur
    seq = root.find("library/event/project/sequence")
    assert secs(seq.get("duration")) == pos


def test_fcpxml_total_matches_edl_within_one_frame_per_cut():
    _, fd, clips = fcp_clips(to_fcpxml(BASIC, src(29.97)))
    total = sum(secs(c.get("duration")) for c in clips)
    assert abs(total - Fraction(BASIC.duration_ms, 1000)) <= fd * len(clips)


def test_fcpxml_header_and_resources():
    xml = to_fcpxml(BASIC, src(29.97))
    assert xml.startswith('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n')
    root, _, _ = fcp_clips(xml)
    assert root.get("version") == "1.10"
    fmt = root.find("resources/format")
    assert fmt.get("frameDuration") == "1001/30000s"
    assert (fmt.get("width"), fmt.get("height")) == ("1080", "1920")
    asset = root.find("resources/asset")
    assert (asset.get("hasVideo"), asset.get("hasAudio")) == ("1", "1")
    rep = asset.find("media-rep")
    assert rep.get("kind") == "original-media"
    assert rep.get("src") == "file:///media/talk.mp4"


def test_fcpxml_no_audio_flag():
    root, _, _ = fcp_clips(to_fcpxml(BASIC, src(has_audio=False)))
    assert root.find("resources/asset").get("hasAudio") == "0"


def test_fcpxml_url_passthrough_and_space_quoting():
    root, _, _ = fcp_clips(to_fcpxml(BASIC, src(path="https://cdn.example.com/a.mp4")))
    assert root.find("resources/asset/media-rep").get("src") == "https://cdn.example.com/a.mp4"
    root, _, _ = fcp_clips(to_fcpxml(BASIC, src(path="/media/my talk.mp4")))
    assert root.find("resources/asset/media-rep").get("src") == "file:///media/my%20talk.mp4"


def test_fcpxml_caption_markers_land_in_containing_clip():
    caps = [ExportCaption("one", 100, 900), ExportCaption("three", 6700, 7200)]
    _, _, clips = fcp_clips(to_fcpxml(BASIC, src(24), caps))
    assert [m.get("value") for m in clips[0].findall("marker")] == ["one"]
    # output 6.7 s falls in the third clip (output 6.5 s..7.5 s): source start 20 s plus 5 frames
    m = clips[2].find("marker")
    assert m.get("value") == "three"
    assert secs(m.get("start")) == Fraction(20) + Fraction(5, 24)


def test_fcpxml_reordered_segments():
    e = edl((20_000, 21_000), (1000, 2000))
    _, _, clips = fcp_clips(to_fcpxml(e, src(24)))
    assert [secs(c.get("start")) for c in clips] == [20, 1]
    assert [secs(c.get("offset")) for c in clips] == [0, 1]


def test_fcpxml_escapes_special_characters_and_unicode():
    s = src(name='Tom & "Jerry" <1>.mp4')
    caps = [ExportCaption("Café — <b>&amp;</b> 日本語 \U0001f600", 0, 1000)]
    xml = to_fcpxml(BASIC, s, caps, name="A&B <c>")
    root, _, clips = fcp_clips(xml)
    assert root.find("resources/asset").get("name") == 'Tom & "Jerry" <1>.mp4'
    assert clips[0].find("marker").get("value") == "Café — <b>&amp;</b> 日本語 \U0001f600"
    assert root.find("library/event").get("name") == "A&B <c>"


def test_fcpxml_strips_invalid_xml_control_chars():
    caps = [ExportCaption("a\x00b\x0cc", 0, 500)]
    _, _, clips = fcp_clips(to_fcpxml(BASIC, src(), caps))
    assert clips[0].find("marker").get("value") == "abc"


def test_otio_unicode_roundtrips():
    caps = [ExportCaption('日本語 "q" \n', 0, 500)]
    v = json.loads(to_otio(BASIC, src(name="ü.mp4"), caps))["tracks"]["children"][0]
    assert v["markers"][0]["name"] == '日本語 "q" \n'
    assert v["children"][0]["name"] == "ü.mp4"


def test_edl_format_24fps():
    lines = to_cmx3600(BASIC, src(24), name="My Edit").splitlines()
    assert lines[0] == "TITLE: My Edit"
    assert lines[1] == "FCM: NON-DROP FRAME"
    events = [ln for ln in lines if ln[:3].isdigit()]
    assert len(events) == 6  # 3 video + 3 audio
    assert events[0] == "001  AX       V     C        00:00:01:00 00:00:03:00 01:00:00:00 01:00:02:00"
    assert events[1] == "002  AX       V     C        00:00:05:00 00:00:09:12 01:00:02:00 01:00:06:12"
    assert events[2].endswith("01:00:06:12 01:00:07:12")
    assert events[3].startswith("004  AX       A     C")
    assert events[3].split()[-4:] == events[0].split()[-4:]
    assert lines[lines.index(events[0]) + 1] == "* FROM CLIP NAME: talk.mp4"


def test_edl_video_only():
    events = [ln for ln in to_cmx3600(BASIC, src(has_audio=False)).splitlines() if ln[:3].isdigit()]
    assert len(events) == 3
    assert all(" V " in e for e in events)


def test_edl_2997_uses_30_base_timecode():
    events = [ln for ln in to_cmx3600(BASIC, src(29.97, has_audio=False)).splitlines() if ln[:3].isdigit()]
    f = events[0].split()
    # 1.000 s at 30000/1001 -> frame 30 -> 00:00:01:00; 3.000 s -> frame 90 (89.91 rounded)
    assert f[4] == "00:00:01:00"
    assert f[5] == "00:00:03:00"
    assert f[6] == "01:00:00:00"


def test_edl_record_timecode_contiguous():
    events = [ln for ln in to_cmx3600(BASIC, src(25, has_audio=False)).splitlines() if ln[:3].isdigit()]
    outs = [e.split()[-1] for e in events]
    ins = [e.split()[-2] for e in events]
    assert ins[1:] == outs[:-1]


def test_edl_title_and_clip_name_are_single_line():
    text = to_cmx3600(BASIC, src(name="a\nb.mp4"), name="x\ny")
    assert text.splitlines()[0] == "TITLE: x y"
    assert "* FROM CLIP NAME: a b.mp4" in text


def test_edl_hour_rollover():
    e = edl((0, 59_000), (0, 59_000), (0, 59_000), duration=60_000)
    events = [ln for ln in to_cmx3600(e, src(24, has_audio=False)).splitlines() if ln[:3].isdigit()]
    assert events[2].split()[-1] == "01:02:57:00"


def test_empty_edl_raises():
    for fn in (to_otio, to_fcpxml, to_cmx3600):
        with pytest.raises(ValueError, match="empty"):
            fn(Edl(60_000, (), ()), src())


@pytest.mark.parametrize("fps", [0, -24])
def test_bad_fps_raises(fps):
    for fn in (to_otio, to_fcpxml, to_cmx3600):
        with pytest.raises(ValueError, match="fps"):
            fn(BASIC, src(fps))


def test_segment_outside_source_raises():
    bad = edl((59_000, 61_000))
    for fn in (to_otio, to_fcpxml, to_cmx3600):
        with pytest.raises(ValueError, match="outside the source"):
            fn(bad, src())


def test_bad_caption_raises():
    with pytest.raises(ValueError, match="caption"):
        to_otio(BASIC, src(), [ExportCaption("x", 900, 100)])
    with pytest.raises(ValueError, match="caption"):
        to_fcpxml(BASIC, src(), [ExportCaption("x", -1, 100)])


def test_exporters_registry():
    assert set(EXPORTERS) == {"otio", "fcpxml", "edl"}
    assert EXPORTERS["otio"][1:] == ("application/json", ".otio")
    assert EXPORTERS["fcpxml"][2] == ".fcpxml"
    assert EXPORTERS["edl"][1:] == ("text/plain; charset=utf-8", ".edl")
    assert EXPORTERS["edl"][0](BASIC, src()).startswith("TITLE:")
