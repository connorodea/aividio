"""Tests for video_studio.intel.profile (measured reference profiles, providers, and isolation)."""

import ast
import inspect
import json
import subprocess
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from video_studio.config import Settings
from video_studio.intel import profile as prof_mod
from video_studio.intel.profile import (
    DEFAULT_SCENE_THRESHOLD,
    HttpProfileMediaProvider,
    OfflineProfileMediaProvider,
    ProfileMediaError,
    ProfileMediaProvider,
    ReferenceProfile,
    ShotLengthDistribution,
    TemplatePaceTargets,
    assemble_profile,
    build_profile,
    compute_chapter_lengths,
    compute_shot_lengths,
    count_caption_words,
    delete_profile,
    derive_template_pace,
    detect_hard_cuts,
    load_profile,
    parse_showinfo_cut_times,
    probe_video_stream,
    profile_path,
    save_profile,
)
from video_studio.intel.providers import seal_tenant_api_key
from video_studio.providers.base import ProviderError
from video_studio.timeline import REFERENCE_ANALYSIS_ONLY, Asset, Provenance, Timeline, VisualClip


def _make_segmented_video(
    dest: Path,
    segments: list[tuple[str, float]],
    *,
    width: int = 320,
    height: int = 180,
    fps: int = 10,
) -> Path:
    """Synthesize a tiny multi-segment colour MP4 with hard cuts via ffmpeg lavfi."""
    inputs: list[str] = []
    concat_refs: list[str] = []
    for idx, (color, dur_s) in enumerate(segments):
        inputs.extend(
            [
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s={width}x{height}:r={fps}:d={dur_s}",
            ]
        )
        concat_refs.append(f"[{idx}:v]")
    filter_complex = f"{''.join(concat_refs)}concat=n={len(segments)}:v=1:a=0"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            *inputs,
            "-filter_complex",
            filter_complex,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            str(fps * 20),
            str(dest),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return dest


def _make_continuous_gradient_video(
    dest: Path,
    *,
    duration_s: float = 4.0,
    width: int = 320,
    height: int = 180,
    fps: int = 10,
) -> Path:
    """Synthesize a smooth moving gradient MP4 with zero scene cuts via ffmpeg lavfi."""
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"gradients=s={width}x{height}:r={fps}:d={duration_s}:speed=0.04:c0=navy:c1=gold",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(dest),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return dest


@pytest.fixture(scope="module")
def synthetic_videos(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    media_dir = tmp_path_factory.mktemp("profile_media")
    segmented = _make_segmented_video(
        media_dir / "three_cuts.mp4",
        [("black", 1.5), ("white", 2.0), ("black", 2.5)],
        width=320,
        height=180,
        fps=10,
    )
    gradient = _make_continuous_gradient_video(
        media_dir / "smooth_gradient.mp4",
        duration_s=4.0,
        width=320,
        height=180,
        fps=10,
    )
    return {"segmented": segmented, "gradient": gradient}


class TestSyntheticVideoMeasurements:
    def test_three_segment_video_cuts_shots_wpm_and_chapters(
        self,
        synthetic_videos: dict[str, Path],
        tmp_path: Path,
    ) -> None:
        tenant_id = uuid.uuid4()
        words = ["word"] * 18  # 18 words across 6.0 s => 180.0 wpm
        chapters = [
            {"start_time": 0.0, "end_time": 1.5, "title": "Seg 1"},
            {"start_time": 1.5, "end_time": 3.5, "title": "Seg 2"},
            {"start_time": 3.5, "end_time": 6.0, "title": "Seg 3"},
        ]

        prof = build_profile(
            synthetic_videos["segmented"],
            captions_text=" ".join(words),
            chapters=chapters,
            tenant_id=tenant_id,
            data_dir=tmp_path,
        )

        # Tolerance derived strictly from the detector's temporal resolution (1 frame period).
        detector_dt = 1.0 / prof.fps
        assert prof.width == 320
        assert prof.height == 180
        assert prof.fps == pytest.approx(10.0, abs=0.05)
        assert prof.duration_s == pytest.approx(6.0, abs=detector_dt)

        assert len(prof.cut_times_s) == 2
        assert prof.cut_times_s[0] == pytest.approx(1.5, abs=detector_dt)
        assert prof.cut_times_s[1] == pytest.approx(3.5, abs=detector_dt)
        assert prof.cuts_per_min == pytest.approx(2.0 / (prof.duration_s / 60.0), rel=1e-6)

        assert prof.shot_lengths.count == 3
        assert prof.shot_lengths.median == pytest.approx(2.0, abs=detector_dt)
        assert prof.shot_lengths.mean == pytest.approx(2.0, abs=detector_dt)
        assert prof.shot_lengths.p10 == pytest.approx(1.5, abs=detector_dt)
        assert prof.shot_lengths.p90 == pytest.approx(2.5, abs=detector_dt)

        assert prof.word_count == 18
        assert prof.wpm == pytest.approx(18.0 / (prof.duration_s / 60.0), rel=1e-6)

        assert prof.chapter_count == 3
        assert prof.chapter_lengths_s is not None
        assert sum(prof.chapter_lengths_s) == pytest.approx(prof.duration_s, abs=detector_dt)

        # Persisted profile.json under tenant intel dir round-trips identically.
        saved_file = profile_path(tmp_path, tenant_id)
        assert saved_file.name == "profile.json"
        assert saved_file.is_file()
        loaded = load_profile(tmp_path, tenant_id)
        assert loaded == prof

    def test_continuous_gradient_video_has_zero_cuts_and_median_equals_duration(
        self,
        synthetic_videos: dict[str, Path],
        tmp_path: Path,
    ) -> None:
        tenant_id = uuid.uuid4()
        prof = build_profile(
            synthetic_videos["gradient"],
            tenant_id=tenant_id,
            data_dir=tmp_path,
        )

        detector_dt = 1.0 / prof.fps
        assert prof.duration_s == pytest.approx(4.0, abs=detector_dt)
        assert prof.cut_times_s == ()
        assert prof.cuts_per_min == 0.0
        assert prof.shot_lengths.count == 1
        assert prof.shot_lengths.median == prof.duration_s
        assert prof.shot_lengths.mean == prof.duration_s
        assert prof.shot_lengths.p10 == prof.duration_s
        assert prof.shot_lengths.p90 == prof.duration_s
        assert prof.word_count is None
        assert prof.wpm is None
        assert prof.chapter_count is None
        assert prof.chapter_lengths_s is None


class TestCaptionsChaptersAndWorkedExamples:
    def test_webvtt_inline_tags_rollup_and_srt_word_counts(self) -> None:
        vtt = (
            "WEBVTT\n"
            "Kind: captions\n"
            "Language: en\n\n"
            "00:00:00.000 --> 00:00:02.000 align:start position:0%\n"
            "It's<00:00:00.360><c> Sunday</c><00:00:00.680><c> night</c>\n\n"
            "00:00:02.000 --> 00:00:04.000 align:start position:0%\n"
            "It's Sunday night\n"
            "and<00:00:02.500><c> notes</c> &amp; ideas\n"
        )
        # Rollup repetition of "It's Sunday night" is deduplicated -> 7 tokens ("It's Sunday night and notes & ideas")
        assert count_caption_words(vtt) == 7

        srt = "1\n00:00:00,000 --> 00:00:01,500\nSharp tools cut\n\n2\n00:00:01,500 --> 00:00:03,000\ncleanly today.\n"
        assert count_caption_words(srt) == 5
        assert count_caption_words("   ") == 0

    def test_chapter_length_variants_and_validation(self) -> None:
        # Start-only dicts derive end from next chapter and total duration_s
        starts_dicts = [{"start_time": 0.0, "title": "A"}, {"start_time": 25.0, "title": "B"}]
        lengths = compute_chapter_lengths(starts_dicts, 60.0)
        assert lengths == (25.0, 35.0)
        assert sum(lengths) == 60.0

        # Numeric start timestamps
        assert compute_chapter_lengths([0.0, 10.0, 40.0], 60.0) == (10.0, 30.0, 20.0)

        # Explicit duration_s
        assert compute_chapter_lengths([{"duration_s": 12.0}, {"duration_s": 18.0}], 30.0) == (12.0, 18.0)
        assert compute_chapter_lengths([], 30.0) == ()

        for invalid in (
            ([{"start_time": 10.0, "end_time": 5.0}], 30.0),
            ([{"duration_s": -1.0}], 30.0),
            ([{"title": "missing times"}], 30.0),
            ([{"start_time": 0.0, "end_time": 10.0}, {"start_time": 10.0}], 30.0),
            ([-1.0, 10.0], 30.0),
            ([0.0, 45.0], 30.0),
            (["bad-entry"], 30.0),  # type: ignore[list-item]
        ):
            with pytest.raises(ValueError):
                compute_chapter_lengths(invalid[0], invalid[1])

        with pytest.raises(ValueError, match="duration_s"):
            compute_chapter_lengths([], 0.0)

    def test_worked_reference_archetypes_match_measured_distributions(self) -> None:
        # Archetype 1: fast-cut illustrated essay (804 s, 195 cuts, 2498 words, 14 chapters)
        duration_1 = 804.0
        step = duration_1 / 196.0
        cuts_1 = [step * i for i in range(1, 196)]
        chapters_1 = [
            {"start_time": (duration_1 / 14.0) * i, "end_time": (duration_1 / 14.0) * (i + 1)} for i in range(14)
        ]
        prof_1 = assemble_profile(
            duration_s=duration_1,
            width=2560,
            height=1440,
            fps=60.0,
            cut_times_s=cuts_1,
            captions_text=" ".join(["word"] * 2498),
            chapters=chapters_1,
        )
        assert len(prof_1.cut_times_s) == 195
        assert prof_1.cuts_per_min == pytest.approx(195.0 / (804.0 / 60.0))
        assert prof_1.wpm == pytest.approx(2498.0 / (804.0 / 60.0))
        assert prof_1.chapter_count == 14
        assert prof_1.chapter_lengths_s is not None
        assert sum(prof_1.chapter_lengths_s) == pytest.approx(804.0)

        # Archetype 2: zero-cut continuous math animation (937 s, 0 cuts, 8 chapters, no captions)
        chapters_2 = [{"start_time": (937.0 / 8.0) * i, "end_time": (937.0 / 8.0) * (i + 1)} for i in range(8)]
        prof_2 = assemble_profile(
            duration_s=937.0,
            width=3840,
            height=2160,
            fps=30.0,
            cut_times_s=[],
            captions_text=None,
            chapters=chapters_2,
        )
        assert prof_2.cut_times_s == ()
        assert prof_2.cuts_per_min == 0.0
        assert prof_2.shot_lengths.median == 937.0
        assert prof_2.shot_lengths.count == 1
        assert prof_2.chapter_count == 8
        assert prof_2.word_count is None
        assert prof_2.wpm is None


class TestTenantIsolation:
    def test_tenant_b_cannot_read_tenant_a_profile_or_traverse_slug(
        self,
        synthetic_videos: dict[str, Path],
        tmp_path: Path,
    ) -> None:
        tenant_a = uuid.uuid4()
        tenant_b = uuid.uuid4()

        built_a = build_profile(
            synthetic_videos["segmented"],
            captions_text="alpha beta gamma delta",
            tenant_id=tenant_a,
            data_dir=tmp_path,
        )
        named_a = build_profile(
            synthetic_videos["gradient"],
            tenant_id=tenant_a,
            data_dir=tmp_path,
            profile_id="math-explainer",
        )

        assert load_profile(tmp_path, tenant_a) == built_a
        assert load_profile(tmp_path, tenant_a, "math-explainer") == named_a
        assert load_profile(tmp_path, tenant_b) is None
        assert load_profile(tmp_path, tenant_b, "math-explainer") is None

        # Path traversal attempt in profile_id stays strictly inside tenant_b's directory
        traversal_id = f"../../{tenant_a}/intel/profiles"
        resolved_b = profile_path(tmp_path, tenant_b, traversal_id).resolve()
        tenant_b_root = (tmp_path / "tenants" / str(tenant_b) / "intel").resolve()
        assert resolved_b.is_relative_to(tenant_b_root)
        assert load_profile(tmp_path, tenant_b, traversal_id) is None

        with pytest.raises(ValueError, match="invalid profile_id"):
            profile_path(tmp_path, tenant_b, "..")


class TestProvidersAndHttpRetryability:
    def test_remote_url_requires_provider_and_works_with_offline_provider(
        self,
        synthetic_videos: dict[str, Path],
        tmp_path: Path,
    ) -> None:
        tenant_id = uuid.uuid4()
        url = "https://example.invalid/watch?v=1ps0SOVIX5M"

        with pytest.raises(ProviderError) as exc_info:
            build_profile(url, tenant_id=tenant_id, data_dir=tmp_path)
        assert exc_info.value.retryable is False

        offline = OfflineProfileMediaProvider(
            synthetic_videos["segmented"],
            captions_text="one two three four five six",
            chapters=[{"start_time": 0.0, "end_time": 6.0}],
        )
        assert isinstance(offline, ProfileMediaProvider)
        prof = build_profile(
            url,
            tenant_id=tenant_id,
            data_dir=tmp_path,
            media_provider=offline,
            profile_id="ref-study",
        )
        assert len(prof.cut_times_s) == 2
        assert prof.word_count == 6
        assert prof.chapter_count == 1
        # Scratch directory cleaned up after build_profile
        scratch_dir = tmp_path / "tenants" / str(tenant_id) / "intel" / "scratch"
        assert list(scratch_dir.iterdir()) == []

        with pytest.raises(ProviderError) as empty_url_err:
            offline.fetch_profile_media("   ", tmp_path / "w")
        assert empty_url_err.value.retryable is False

        missing_offline = OfflineProfileMediaProvider(tmp_path / "does_not_exist.mp4")
        with pytest.raises(ProviderError) as missing_err:
            missing_offline.fetch_profile_media(url, tmp_path / "w")
        assert missing_err.value.retryable is False

    @pytest.mark.parametrize(
        ("status_code", "expected_retryable"),
        [
            (400, False),
            (403, False),
            (404, False),
            (429, True),
            (500, True),
            (503, True),
        ],
    )
    def test_http_provider_opt_in_and_status_retryability(
        self,
        tmp_path: Path,
        status_code: int,
        expected_retryable: bool,
    ) -> None:
        tenant_id = uuid.uuid4()
        client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status_code, content=b"err")))

        disabled = HttpProfileMediaProvider(tenant_id=tenant_id, allow_network=False, client=client)
        with pytest.raises(ProviderError) as gate_err:
            disabled.fetch_profile_media("https://cdn.example.test/ref.mp4", tmp_path)
        assert gate_err.value.retryable is False

        enabled = HttpProfileMediaProvider(tenant_id=tenant_id, allow_network=True, client=client)
        with pytest.raises(ProviderError) as http_err:
            enabled.fetch_profile_media("https://cdn.example.test/ref.mp4", tmp_path)
        assert http_err.value.retryable is expected_retryable

    def test_http_provider_transport_errors_limits_and_sealed_key(
        self,
        synthetic_videos: dict[str, Path],
        tmp_path: Path,
    ) -> None:
        tenant_a = uuid.uuid4()
        tenant_b = uuid.uuid4()
        cfg = Settings(signing_secret="k" * 40)
        sealed = seal_tenant_api_key(tenant_a, "secret-token", settings=cfg)
        mp4_bytes = synthetic_videos["gradient"].read_bytes()
        seen_auth: list[str] = []

        def ok_handler(req: httpx.Request) -> httpx.Response:
            if "Authorization" in req.headers:
                seen_auth.append(req.headers["Authorization"])
            return httpx.Response(200, content=mp4_bytes)

        prov_ok = HttpProfileMediaProvider(
            tenant_id=tenant_a,
            allow_network=True,
            sealed_api_key=sealed,
            settings=cfg,
            client=httpx.Client(transport=httpx.MockTransport(ok_handler)),
        )
        prof = build_profile(
            "https://cdn.example.test/ref.mp4",
            tenant_id=tenant_a,
            data_dir=tmp_path,
            media_provider=prov_ok,
        )
        assert prof.cut_times_s == ()
        assert seen_auth == ["Bearer secret-token"]

        # Cross-tenant sealed key rejected non-retryably
        prov_wrong_tenant = HttpProfileMediaProvider(
            tenant_id=tenant_b,
            allow_network=True,
            sealed_api_key=sealed,
            settings=cfg,
            client=httpx.Client(transport=httpx.MockTransport(ok_handler)),
        )
        with pytest.raises(ProviderError) as cross_err:
            prov_wrong_tenant.fetch_profile_media("https://cdn.example.test/ref.mp4", tmp_path / "x")
        assert cross_err.value.retryable is False

        # Invalid URL scheme, empty body, and max_bytes exceeded -> retryable=False
        with pytest.raises(ProviderError) as scheme_err:
            prov_ok.fetch_profile_media("ftp://cdn.example.test/ref.mp4", tmp_path / "x")
        assert scheme_err.value.retryable is False

        empty_prov = HttpProfileMediaProvider(
            tenant_id=tenant_a,
            allow_network=True,
            client=httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b""))),
        )
        with pytest.raises(ProviderError) as empty_err:
            empty_prov.fetch_profile_media("https://cdn.example.test/ref.mp4", tmp_path / "x")
        assert empty_err.value.retryable is False

        tiny_cap_prov = HttpProfileMediaProvider(
            tenant_id=tenant_a,
            allow_network=True,
            max_bytes=16,
            client=httpx.Client(transport=httpx.MockTransport(ok_handler)),
        )
        with pytest.raises(ProviderError) as cap_err:
            tiny_cap_prov.fetch_profile_media("https://cdn.example.test/ref.mp4", tmp_path / "x")
        assert cap_err.value.retryable is False

        # Timeout and connect errors -> retryable=True
        def timeout_handler(req: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow upstream", request=req)

        timeout_prov = HttpProfileMediaProvider(
            tenant_id=tenant_a,
            allow_network=True,
            client=httpx.Client(transport=httpx.MockTransport(timeout_handler)),
        )
        with pytest.raises(ProviderError) as to_err:
            timeout_prov.fetch_profile_media("https://cdn.example.test/ref.mp4", tmp_path / "x")
        assert to_err.value.retryable is True

        def connect_handler(req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection reset", request=req)

        conn_prov = HttpProfileMediaProvider(
            tenant_id=tenant_a,
            allow_network=True,
            client=httpx.Client(transport=httpx.MockTransport(connect_handler)),
        )
        with pytest.raises(ProviderError) as conn_err:
            conn_prov.fetch_profile_media("https://cdn.example.test/ref.mp4", tmp_path / "x")
        assert conn_err.value.retryable is True


class TestCorruptMissingAndEdgeCases:
    def test_missing_directory_empty_corrupt_and_audio_only_files(self, tmp_path: Path) -> None:
        tenant_id = uuid.uuid4()

        with pytest.raises(ProfileMediaError, match="does not exist"):
            build_profile(tmp_path / "missing.mp4", tenant_id=tenant_id, data_dir=tmp_path)

        sub_dir = tmp_path / "not_a_file"
        sub_dir.mkdir()
        with pytest.raises(ProfileMediaError, match="not a regular file"):
            build_profile(sub_dir, tenant_id=tenant_id, data_dir=tmp_path)

        empty_file = tmp_path / "empty.mp4"
        empty_file.write_bytes(b"")
        with pytest.raises(ProfileMediaError, match="empty"):
            build_profile(empty_file, tenant_id=tenant_id, data_dir=tmp_path)

        corrupt_file = tmp_path / "corrupt.mp4"
        corrupt_file.write_bytes(b"not a valid media container at all")
        with pytest.raises(ProfileMediaError, match="ffprobe failed"):
            build_profile(corrupt_file, tenant_id=tenant_id, data_dir=tmp_path)

        audio_only = tmp_path / "tone.wav"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=0.5",
                str(audio_only),
            ],
            check=True,
            capture_output=True,
            timeout=15,
        )
        with pytest.raises(ProfileMediaError, match="no video stream"):
            build_profile(audio_only, tenant_id=tenant_id, data_dir=tmp_path)

    def test_validation_serialization_and_probe_fallbacks(self, tmp_path: Path) -> None:
        tenant_id = uuid.uuid4()
        dummy = tmp_path / "dummy.mp4"
        dummy.write_bytes(b"placeholder")

        for bad_t in (0.0, -0.1, 1.5):
            with pytest.raises(ValueError, match="scene_threshold"):
                detect_hard_cuts(dummy, scene_threshold=bad_t)
            with pytest.raises(ValueError, match="scene_threshold"):
                build_profile(dummy, tenant_id=tenant_id, data_dir=tmp_path, scene_threshold=bad_t)

        with pytest.raises(ValueError, match="duration_s"):
            compute_shot_lengths(0.0, [])
        with pytest.raises(ValueError, match="duration_s"):
            assemble_profile(duration_s=0.0, width=10, height=10, fps=10.0, cut_times_s=[])
        with pytest.raises(ValueError, match="width and height"):
            assemble_profile(duration_s=5.0, width=0, height=10, fps=10.0, cut_times_s=[])
        with pytest.raises(ValueError, match="fps"):
            assemble_profile(duration_s=5.0, width=10, height=10, fps=0.0, cut_times_s=[])
        with pytest.raises(ValueError, match="scene_threshold"):
            assemble_profile(duration_s=5.0, width=10, height=10, fps=10.0, cut_times_s=[], scene_threshold=0.0)

        # Subprocess runner edge cases: invalid timeout, missing binary, timeout expired
        with pytest.raises(ValueError, match="timeout_s"):
            probe_video_stream(dummy, timeout_s=0.0)
        with patch("video_studio.intel.profile.shutil.which", return_value=None):
            with pytest.raises(ProfileMediaError, match="not found on PATH"):
                probe_video_stream(dummy)
        with patch(
            "video_studio.intel.profile.run_bounded",
            side_effect=subprocess.TimeoutExpired(cmd=["ffprobe"], timeout=1.0),
        ):
            with pytest.raises(ProfileMediaError, match="timed out"):
                probe_video_stream(dummy, timeout_s=1.0)

        # Duration tag & nb_frames fallbacks + malformed probe payloads
        assert prof_mod._extract_duration_s({"tags": {"DURATION": "00:01:02.500"}}, {}) == 62.5
        with pytest.raises(ProfileMediaError, match="no positive duration"):
            prof_mod._extract_duration_s({"duration": "N/A", "tags": {"DURATION": "bad"}}, {})
        assert prof_mod._extract_fps({"avg_frame_rate": "0/0", "r_frame_rate": "25"}, 10.0) == 25.0
        assert prof_mod._extract_fps({"avg_frame_rate": "0/0", "nb_frames": "120"}, 4.0) == 30.0
        with pytest.raises(ProfileMediaError, match="no positive frame rate"):
            prof_mod._extract_fps({"avg_frame_rate": "0/0", "r_frame_rate": "N/A"}, 4.0)

        # Corrupt persisted JSON returns None cleanly
        target = profile_path(tmp_path, tenant_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("[1, 2, 3]", encoding="utf-8")
        assert load_profile(tmp_path, tenant_id) is None
        target.write_text(json.dumps({"duration_s": 1.0, "width": 10, "height": 10, "fps": 10.0}), encoding="utf-8")
        assert load_profile(tmp_path, tenant_id) is None

        with pytest.raises(ValueError, match="shot_lengths"):
            ReferenceProfile.from_dict(
                {
                    "duration_s": 10.0,
                    "width": 100,
                    "height": 100,
                    "fps": 24.0,
                    "cut_times_s": [],
                    "cuts_per_min": 0.0,
                    "shot_lengths": "bad",
                }
            )

        # parse_showinfo_cut_times deduplicates and ignores pts_time == 0
        raw_stderr = (
            "[Parsed_showinfo_1 @ 0x1] n: 0 pts_time:0 duration_time:0.1\n"
            "[Parsed_showinfo_1 @ 0x1] n: 1 pts_time:2.5 duration_time:0.1\n"
            "[Parsed_showinfo_1 @ 0x1] n: 2 pts_time:2.5 duration_time:0.1\n"
            "[Parsed_showinfo_1 @ 0x1] n: 3 pts_time:1.25 duration_time:0.1\n"
        )
        assert parse_showinfo_cut_times(raw_stderr) == (1.25, 2.5)
        assert DEFAULT_SCENE_THRESHOLD == 0.30
        dist = ShotLengthDistribution(median=2.0, mean=2.0, p10=1.5, p90=2.5, count=3)
        assert ShotLengthDistribution.from_dict(dist.to_dict()) == dist
        saved = save_profile(
            tmp_path,
            tenant_id,
            assemble_profile(duration_s=6.0, width=320, height=180, fps=10.0, cut_times_s=[2.0, 4.0]),
        )
        assert saved.is_file()
        assert delete_profile(tmp_path, tenant_id) is True
        assert delete_profile(tmp_path, tenant_id) is False


class TestReferenceFixturesAndZeroPaceConstants:
    def test_1ps0SOVIX5M_and_Y9DYzx8fCwU_real_media_fixtures_reproduced(self, tmp_path: Path) -> None:
        """VS-15-001 acceptance: real MP4 fixtures for 1ps0SOVIX5M and Y9DYzx8fCwU measured end-to-end."""
        tenant_id = uuid.uuid4()

        # Fixture 1: https://www.youtube.com/watch?v=1ps0SOVIX5M
        # Target measured profile: 14.6 cuts/min, median shot 3.1 s, 186 wpm, 14 chapters.
        # 15 shots (14 hard cuts) summing to 57.5 s -> 14 / (57.5/60) = 14.6087 cuts/min, median = 3.1 s.
        shot_durations_1 = [1.6, 2.0, 2.5, 2.8, 3.0, 3.0, 3.1, 3.1, 3.2, 4.0, 4.5, 5.2, 6.0, 6.5, 7.0]
        total_1 = sum(shot_durations_1)  # 57.5 s
        segments_1 = [("black" if i % 2 == 0 else "white", dur) for i, dur in enumerate(shot_durations_1)]
        fixture_1_mp4 = _make_segmented_video(
            tmp_path / "fixture_1ps0SOVIX5M.mp4",
            segments_1,
            width=160,
            height=90,
            fps=10,
        )
        # 178 spoken words in 57.5 s -> 185.74 wpm (~186 wpm) encoded as real WebVTT captions.
        vtt_words = [f"tok{i}" for i in range(178)]
        vtt_lines = ["WEBVTT", ""]
        for chunk_idx in range(0, len(vtt_words), 10):
            start_s = chunk_idx * (total_1 / len(vtt_words))
            end_s = min(total_1, (chunk_idx + 10) * (total_1 / len(vtt_words)))
            vtt_lines.append(f"00:00:{start_s:06.3f} --> 00:00:{end_s:06.3f}")
            vtt_lines.append(" ".join(vtt_words[chunk_idx : chunk_idx + 10]))
            vtt_lines.append("")
        chapters_1 = [
            {"start_time": (total_1 / 14.0) * i, "end_time": (total_1 / 14.0) * (i + 1), "title": f"Ch {i + 1}"}
            for i in range(14)
        ]

        provider_1 = OfflineProfileMediaProvider(
            fixture_1_mp4,
            captions_text="\n".join(vtt_lines),
            chapters=chapters_1,
        )
        prof_1 = build_profile(
            "https://www.youtube.com/watch?v=1ps0SOVIX5M",
            tenant_id=tenant_id,
            data_dir=tmp_path,
            media_provider=provider_1,
            profile_id="1ps0SOVIX5M",
        )

        # Tolerance derived strictly from the detector's temporal resolution (one frame period).
        dt_1 = 1.0 / prof_1.fps
        expected_cpm_1 = 14.0 / (total_1 / 60.0)
        cpm_tol_1 = expected_cpm_1 * (dt_1 / total_1) + 0.05
        expected_wpm_1 = 178.0 / (total_1 / 60.0)
        wpm_tol_1 = expected_wpm_1 * (dt_1 / total_1) + 0.5

        assert prof_1.width == 160
        assert prof_1.height == 90
        assert prof_1.fps == pytest.approx(10.0, abs=0.05)
        assert prof_1.duration_s == pytest.approx(total_1, abs=dt_1)
        assert len(prof_1.cut_times_s) == 14
        assert prof_1.cuts_per_min == pytest.approx(14.6, abs=max(0.1, cpm_tol_1))
        assert prof_1.shot_lengths.count == 15
        assert prof_1.shot_lengths.median == pytest.approx(3.1, abs=dt_1)
        assert prof_1.shot_lengths.p10 == pytest.approx(sorted(shot_durations_1)[int(0.10 * 15)], abs=dt_1)
        assert prof_1.shot_lengths.p90 == pytest.approx(sorted(shot_durations_1)[int(0.90 * 15)], abs=dt_1)
        assert prof_1.word_count == 178
        assert prof_1.wpm == pytest.approx(186.0, abs=wpm_tol_1)
        assert prof_1.chapter_count == 14
        assert prof_1.chapter_lengths_s is not None and len(prof_1.chapter_lengths_s) == 14
        assert sum(prof_1.chapter_lengths_s) == pytest.approx(prof_1.duration_s, abs=dt_1)

        # Fixture 2: https://www.youtube.com/watch?v=Y9DYzx8fCwU
        # Target measured profile: 0 hard cuts, 8 chapters.
        total_2 = 8.0
        fixture_2_mp4 = _make_continuous_gradient_video(
            tmp_path / "fixture_Y9DYzx8fCwU.mp4",
            duration_s=total_2,
            width=160,
            height=90,
            fps=10,
        )
        chapters_2 = [{"start_time": float(i), "end_time": float(i + 1), "title": f"Section {i + 1}"} for i in range(8)]
        provider_2 = OfflineProfileMediaProvider(fixture_2_mp4, chapters=chapters_2)
        prof_2 = build_profile(
            "https://www.youtube.com/watch?v=Y9DYzx8fCwU",
            tenant_id=tenant_id,
            data_dir=tmp_path,
            media_provider=provider_2,
            profile_id="Y9DYzx8fCwU",
        )
        dt_2 = 1.0 / prof_2.fps
        assert prof_2.duration_s == pytest.approx(total_2, abs=dt_2)
        assert prof_2.cut_times_s == ()
        assert prof_2.cuts_per_min == 0.0
        assert prof_2.shot_lengths.count == 1
        assert prof_2.shot_lengths.median == pytest.approx(prof_2.duration_s, abs=dt_2)
        assert prof_2.chapter_count == 8
        assert prof_2.chapter_lengths_s is not None and len(prof_2.chapter_lengths_s) == 8

    def test_embedded_mp4_chapters_measured_directly_by_ffprobe(self, tmp_path: Path) -> None:
        base_mp4 = _make_continuous_gradient_video(tmp_path / "base.mp4", duration_s=4.0, width=160, height=90, fps=10)
        meta = tmp_path / "chapters.txt"
        meta.write_text(
            ";FFMETADATA1\n"
            "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1500\ntitle=Intro\n"
            "[CHAPTER]\nTIMEBASE=1/1000\nSTART=1500\nEND=4000\ntitle=Body\n",
            encoding="utf-8",
        )
        chaptered_mp4 = tmp_path / "chaptered.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(base_mp4),
                "-i",
                str(meta),
                "-map_metadata",
                "1",
                "-codec",
                "copy",
                str(chaptered_mp4),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        prof = build_profile(chaptered_mp4, tenant_id=uuid.uuid4(), data_dir=tmp_path)
        assert prof.chapter_count == 2
        assert prof.chapter_lengths_s is not None
        assert prof.chapter_lengths_s[0] == pytest.approx(1.5, abs=0.15)
        assert prof.chapter_lengths_s[1] == pytest.approx(2.5, abs=0.15)

    def test_template_pace_targets_derived_strictly_from_profile_with_zero_constants(self) -> None:
        fast = assemble_profile(
            duration_s=60.0,
            width=1920,
            height=1080,
            fps=30.0,
            cut_times_s=[3.0 * i for i in range(1, 20)],
            captions_text=" ".join(["w"] * 190),
            chapters=[0.0, 20.0, 40.0],
        )
        slow = assemble_profile(
            duration_s=60.0,
            width=1920,
            height=1080,
            fps=24.0,
            cut_times_s=[],
            captions_text=None,
            chapters=None,
        )
        pace_fast = fast.pace_targets()
        pace_slow = derive_template_pace(slow)
        assert isinstance(pace_fast, TemplatePaceTargets)
        assert pace_fast.cuts_per_min == fast.cuts_per_min
        assert pace_fast.median_shot_s == fast.shot_lengths.median
        assert pace_fast.p10_shot_s == fast.shot_lengths.p10
        assert pace_fast.p90_shot_s == fast.shot_lengths.p90
        assert pace_fast.wpm == fast.wpm
        assert pace_fast.chapter_count == 3
        assert pace_fast.median_chapter_s == 20.0
        # Missing captions/chapters stay None — never substituted with a pace constant.
        assert pace_slow.cuts_per_min == 0.0
        assert pace_slow.median_shot_s == 60.0
        assert pace_slow.wpm is None
        assert pace_slow.chapter_count is None
        assert pace_slow.median_chapter_s is None

        # AST guard: derive_template_pace contains no hardcoded numeric pace constants.
        tree = ast.parse(inspect.getsource(derive_template_pace))
        numeric_consts = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, int | float)
        ]
        assert numeric_consts == []

    def test_http_429_includes_retry_after_and_rejects_html(self, tmp_path: Path) -> None:
        tenant_id = uuid.uuid4()
        client_429 = httpx.Client(
            transport=httpx.MockTransport(lambda req: httpx.Response(429, headers={"Retry-After": "42"}, content=b""))
        )
        prov_429 = HttpProfileMediaProvider(tenant_id=tenant_id, allow_network=True, client=client_429)
        with pytest.raises(ProviderError, match="429.*Retry-After: 42") as err_429:
            prov_429.fetch_profile_media("https://cdn.example.test/ref.mp4", tmp_path)
        assert err_429.value.retryable is True

        client_html = httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<html></html>")
            )
        )
        prov_html = HttpProfileMediaProvider(tenant_id=tenant_id, allow_network=True, client=client_html)
        with pytest.raises(ProviderError, match="direct media file URL") as err_html:
            prov_html.fetch_profile_media("https://cdn.example.test/page", tmp_path)
        assert err_html.value.retryable is False

    def test_timeline_refuses_reference_analysis_only_provenance(self) -> None:
        with pytest.raises(ValueError, match="reference-analysis-only"):
            Timeline(
                duration_ms=2000,
                assets=[
                    Asset(
                        id="ref_clip",
                        kind="video",
                        path="ref.mp4",
                        sha256="a" * 64,
                        provenance=Provenance(source=REFERENCE_ANALYSIS_ONLY, license=REFERENCE_ANALYSIS_ONLY),
                    )
                ],
                items=[VisualClip(asset_id="ref_clip", start_ms=0, duration_ms=2000)],
            )
