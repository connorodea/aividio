"""Motion audio binding uses the existing Timeline, not a second mixer."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from video_studio.graphics.motion_audio import AudioCue, StagedAudio, build_motion_timeline
from video_studio.graphics.scene import SceneSpec
from video_studio.timeline import Asset, Provenance, Timeline

VIDEO_DIGEST = "a" * 64
AUDIO_DIGEST = "b" * 64


def _scene(**overrides):
    return SceneSpec(**({"template": "counter", "width": 320, "height": 240, "fps": 30, "duration_s": 1} | overrides))


def _motion(**overrides):
    return Asset(
        **(
            {
                "id": "motion",
                "kind": "video",
                "path": "assets/motion.mp4",
                "sha256": VIDEO_DIGEST,
                "provenance": Provenance(source="render", license="generated"),
            }
            | overrides
        )
    )


def _audio(**overrides):
    return Asset(
        **(
            {
                "id": "voice",
                "kind": "audio",
                "path": "assets/voice.wav",
                "sha256": AUDIO_DIGEST,
                "provenance": Provenance(source="upload", license="user"),
            }
            | overrides
        )
    )


def _cue(**overrides):
    return AudioCue(
        **({"asset_id": "voice", "asset_sha256": AUDIO_DIGEST, "start_frame": 1, "end_frame": 15} | overrides)
    )


def test_silent_motion_uses_canonical_visual_track():
    tl = build_motion_timeline(_scene(), _motion())
    assert isinstance(tl, Timeline)
    assert (tl.width, tl.height, tl.fps, tl.duration_ms) == (320, 240, 30, 1000)
    assert len(tl.visuals()) == 1
    assert tl.visuals()[0].motion == "none"
    assert tl.visuals()[0].duration_ms == 1000
    assert tl.audio() == []
    assert Timeline.model_validate_json(tl.model_dump_json()) == tl


def test_frame_boundaries_and_gain_are_preserved_without_duplicate_assets():
    source = _audio()
    cues = (_cue(end_frame=2, gain_db=-6), _cue(start_frame=2, end_frame=30, gain_db=-12))
    tl = build_motion_timeline(_scene(), _motion(), cues, resolved_audio={"voice": StagedAudio(source, 1000)})
    a, b = tl.audio()
    assert (a.start_ms, a.duration_ms, a.gain_db) == (33, 34, -6)
    assert (b.start_ms, b.duration_ms, b.gain_db) == (67, 933, -12)
    assert a.start_ms + a.duration_ms == b.start_ms
    assert b.start_ms + b.duration_ms == tl.duration_ms
    assert len(tl.assets) == 2
    assert tl.asset("voice").sha256 == AUDIO_DIGEST
    assert tl.asset("voice") is not source


@pytest.mark.parametrize("fps", [12, 24, 25, 29, 30, 59, 60])
def test_round_trip_frame_count(fps):
    scene = _scene(fps=fps, duration_s=17 / fps)
    tl = build_motion_timeline(scene, _motion())
    assert scene.frame_count == 17
    assert round(tl.duration_ms * fps / 1000) == 17


@pytest.mark.parametrize(
    "change",
    [
        {"asset_id": "../voice"},
        {"asset_sha256": "not-a-digest"},
        {"start_frame": True},
        {"start_frame": 15},
        {"end_frame": 0},
        {"gain_db": float("nan")},
        {"gain_db": float("inf")},
        {"gain_db": 13},
        {"gain_db": "0"},
        {"path": "/etc/passwd"},
    ],
)
def test_refuses_invalid_public_cues(change):
    with pytest.raises(ValidationError):
        _cue(**change)


@pytest.mark.parametrize("change", [{"transparent": True}, {"width": 64}, {"fps": 6}])
def test_refuses_incompatible_canonical_video_format(change):
    with pytest.raises(ValueError):
        build_motion_timeline(_scene(**change), _motion())


def test_refuses_missing_extra_wrong_or_short_audio():
    for resolved in (
        {},
        {"voice": StagedAudio(_audio(sha256="c" * 64), 1000)},
        {"voice": StagedAudio(_audio(id="other"), 1000)},
        {"voice": StagedAudio(_audio(kind="video"), 1000)},
        {"voice": StagedAudio(_audio(), 1)},
        {"voice": StagedAudio(_audio(), True)},
        {"voice": StagedAudio(_audio(), 1000), "extra": StagedAudio(_audio(), 1000)},
    ):
        with pytest.raises(ValueError):
            build_motion_timeline(_scene(), _motion(), (_cue(),), resolved_audio=resolved)


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "assets/../voice", "assets//voice", "assets\\voice", "https://host/a", "assets/./voice"]
)
def test_refuses_unsafe_staged_metadata_paths(path):
    with pytest.raises(ValueError, match="relative path"):
        build_motion_timeline(_scene(), _motion(path=path))


def test_refuses_invalid_motion_metadata():
    for motion in (_motion(kind="audio"), _motion(sha256="bad")):
        with pytest.raises(ValueError):
            build_motion_timeline(_scene(), motion)


def test_refuses_conflicts_and_out_of_bounds_tracks():
    audio = {"voice": StagedAudio(_audio(), 1000)}
    for cues in (
        (_cue(end_frame=31),),
        (_cue(asset_id="motion"),),
        (_cue(), _cue(asset_sha256="c" * 64)),
        (_cue(),) * 9,
    ):
        with pytest.raises(ValueError):
            build_motion_timeline(_scene(), _motion(), cues, resolved_audio=audio)
    with pytest.raises(ValueError, match="share a path"):
        build_motion_timeline(
            _scene(),
            _motion(),
            (_cue(),),
            resolved_audio={"voice": StagedAudio(_audio(path="assets/motion.mp4"), 1000)},
        )


def test_allows_overlapping_tracks_for_existing_mixer():
    second_digest = "d" * 64
    tl = build_motion_timeline(
        _scene(),
        _motion(),
        (_cue(), _cue(asset_id="music", asset_sha256=second_digest, gain_db=-18)),
        resolved_audio={
            "voice": StagedAudio(_audio(), 1000),
            "music": StagedAudio(_audio(id="music", sha256=second_digest, path="assets/music.wav"), 1000),
        },
    )
    assert [a.asset_id for a in tl.audio()] == ["voice", "music"]
    assert tl.audio()[0].start_ms == tl.audio()[1].start_ms
    assert tl.audio()[1].gain_db == -18
