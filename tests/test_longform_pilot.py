from __future__ import annotations

import hashlib
import importlib
import json
import shutil
import uuid
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from video_studio import channels
from video_studio.channels import ChannelConfig
from video_studio.config import Settings
from video_studio.db import (
    Batch,
    ChannelProfile,
    ChannelProfileVersion,
    Job,
    JobStatus,
    Publication,
    PublicationState,
    Tenant,
    Upload,
)
from video_studio.pilot import PilotError, parse_srt, register_package


def _lp() -> Any:
    return importlib.import_module("video_studio.longform_pilot")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _long_channel(**overrides: Any) -> ChannelConfig:
    base: dict[str, Any] = {
        "audience": "Backend and infrastructure engineers",
        "niche": "Distributed systems architecture",
        "format": "long",
        "duration_s": 240,
        "series": [
            {"key": "systems-deep-dive", "title": "Systems Deep Dive"},
        ],
        "calls_to_action": ["Subscribe for weekly architecture deep dives."],
        "disclosures": {
            "synthetic_media": True,
            "made_for_kids": False,
            "description_notice": "Narrated with deterministic studio synthesis from verified engineering notes.",
        },
    }
    base.update(overrides)
    return ChannelConfig.model_validate(base)


def _sample_chapters() -> list[dict[str, Any]]:
    return [
        {
            "key": "intro-problem",
            "title": "Why Queue Backlogs Cascade",
            "visual_heading": "Queue Depth vs Tail Latency",
            "accent_hex": "#38BDF8",
            "script": (
                "Every distributed worker queue looks calm until downstream tail latency doubles. "
                "Without bounded retries and admission control, small spikes turn into multi-hour backlogs."
            ),
        },
        {
            "key": "fencing-leases",
            "title": "Monotonic Attempt Fencing",
            "visual_heading": "Prevent Split-Brain Writes",
            "accent_hex": "#22C55E",
            "highlight_for_short": True,
            "script": (
                "When a worker stalls past its visibility timeout, a second consumer claims the job. "
                "Monotonic attempt tokens guarantee only the active lease holder commits state transitions."
            ),
        },
        {
            "key": "load-shedding",
            "title": "Adaptive Fair Scheduling",
            "visual_heading": "Protect Tenant Isolation",
            "accent_hex": "#F59E0B",
            "script": (
                "Weighted fair queuing stops one noisy batch from starving interactive renders. "
                "Pair per-tenant concurrency caps with host load shedding to keep latency predictable."
            ),
        },
    ]


def test_brief_validation_aspect_dimensions_and_youtube_chapter_rules() -> None:
    lp = _lp()
    assert issubclass(lp.PilotNotFoundError, LookupError)
    assert lp.ASPECT_DIMENSIONS == {"16:9": (1920, 1080), "9:16": (1080, 1920)}

    chapters = _sample_chapters()

    # Fewer than 3 chapters rejected
    with pytest.raises(ValidationError):
        lp.LongformPilotBrief(
            series="systems-deep-dive",
            title="Too Few Chapters",
            chapters=chapters[:2],
            no_sources_reason="synthetic architecture walkthrough",
        )

    # Duplicate chapter keys rejected
    dup = [chapters[0], {**chapters[1], "key": chapters[0]["key"]}, chapters[2]]
    with pytest.raises(ValidationError):
        lp.LongformPilotBrief(
            series="systems-deep-dive",
            title="Duplicate Keys",
            chapters=dup,
            no_sources_reason="synthetic architecture walkthrough",
        )

    # min_duration_s > max_duration_s and 9:16 exceeding SHORTS_MAX_S rejected
    with pytest.raises(ValidationError):
        lp.LongformPilotBrief(
            series="systems-deep-dive",
            title="Inverted Bounds",
            chapters=chapters,
            no_sources_reason="synthetic",
            min_duration_s=240,
            max_duration_s=180,
        )
    with pytest.raises(ValidationError):
        lp.LongformPilotBrief(
            series="systems-deep-dive",
            title="Too Long For Portrait Short",
            chapters=chapters,
            no_sources_reason="synthetic",
            aspect_ratio="9:16",
            min_duration_s=60,
            max_duration_s=240,
        )

    # Unknown extra keys rejected
    with pytest.raises(ValidationError):
        lp.ChapterBrief.model_validate({**chapters[0], "typo_field": 123})

    valid_16_9 = lp.LongformPilotBrief(
        series="systems-deep-dive",
        title="Resilient Worker Queues",
        chapters=chapters,
        no_sources_reason="worked architecture model",
        aspect_ratio="16:9",
        min_duration_s=33,
        max_duration_s=90,
    )
    assert lp.validate_longform_brief(_long_channel(), valid_16_9) == (1920, 1080)

    # channel.format == "short" rejected for 16:9
    with pytest.raises(PilotError, match="long"):
        lp.validate_longform_brief(_long_channel(format="short"), valid_16_9)

    # 9:16 preserves (1080, 1920) unchanged
    valid_9_16 = valid_16_9.model_copy(update={"aspect_ratio": "9:16"})
    assert lp.validate_longform_brief(_long_channel(format="short"), valid_9_16) == (1080, 1920)

    # Missing sources AND blank no_sources_reason rejected
    no_src = valid_16_9.model_copy(update={"sources": [], "no_sources_reason": "   "})
    with pytest.raises(PilotError, match="sources"):
        lp.validate_longform_brief(_long_channel(), no_src)

    # Unknown series and out-of-range CTA rejected
    with pytest.raises(PilotError, match="series"):
        lp.validate_longform_brief(_long_channel(), valid_16_9.model_copy(update={"series": "unknown-series"}))
    with pytest.raises(PilotError, match="call_to_action"):
        lp.validate_longform_brief(_long_channel(), valid_16_9.model_copy(update={"call_to_action": 9}))

    # YouTube chapter formatter rules
    formatted = lp.format_youtube_chapters(
        [
            {"start_ms": 0, "duration_ms": 48_000, "title": "Intro"},
            {"start_ms": 48_000, "duration_ms": 52_000, "title": "Fencing"},
            {"start_ms": 100_000, "duration_ms": 45_000, "title": "Fairness"},
        ]
    )
    assert formatted == "00:00 Intro\n00:48 Fencing\n01:40 Fairness"

    # Over 1 hour -> HH:MM:SS formatting
    over_hour = lp.format_youtube_chapters(
        [
            {"start_ms": 0, "duration_ms": 1_800_000, "title": "Part One"},
            {"start_ms": 1_800_000, "duration_ms": 1_865_000, "title": "Part Two"},
            {"start_ms": 3_665_000, "duration_ms": 600_000, "title": "Part Three"},
        ]
    )
    assert over_hour.splitlines()[0] == "00:00 Part One"
    assert over_hour.splitlines()[2] == "01:01:05 Part Three"

    # Violating 00:00 start, <3 chapters, or <10s chapter duration raises PilotError (ValueError)
    with pytest.raises(PilotError):
        lp.format_youtube_chapters(
            [
                {"start_ms": 5_000, "duration_ms": 20_000, "title": "Late Start"},
                {"start_ms": 25_000, "duration_ms": 20_000, "title": "Two"},
                {"start_ms": 45_000, "duration_ms": 20_000, "title": "Three"},
            ]
        )
    with pytest.raises(PilotError):
        lp.format_youtube_chapters(
            [
                {"start_ms": 0, "duration_ms": 20_000, "title": "One"},
                {"start_ms": 20_000, "duration_ms": 20_000, "title": "Two"},
            ]
        )
    with pytest.raises(PilotError):
        lp.format_youtube_chapters(
            [
                {"start_ms": 0, "duration_ms": 8_000, "title": "Too Short"},
                {"start_ms": 8_000, "duration_ms": 20_000, "title": "Two"},
                {"start_ms": 28_000, "duration_ms": 20_000, "title": "Three"},
            ]
        )


def test_longform_package_resumability_verify_register_and_vertical_derivative(tmp_path: Path) -> None:
    lp = _lp()
    channel = _long_channel()
    brief = lp.LongformPilotBrief(
        series="systems-deep-dive",
        title="Designing Resilient Media Render Queues",
        chapters=_sample_chapters(),
        sources=[
            {
                "url": "https://datatracker.ietf.org/doc/html/rfc9110",
                "publisher": "IETF",
                "claim": "Idempotent request semantics and retry boundaries.",
            }
        ],
        call_to_action=0,
        aspect_ratio="16:9",
        min_duration_s=33,
        max_duration_s=90,
    )

    episode_dir = tmp_path / "episode_landscape"
    manifest1 = lp.build_longform_package(channel, brief, episode_dir, channel_slug="systems-lab", fps=30)

    assert manifest1["verification"]["ok"] is True
    assert manifest1["publish_ready"] is False
    assert manifest1["review"]["required"] is True
    assert manifest1["review"]["publish_ready"] is False
    assert manifest1["chapter_reuse"] == {
        "intro-problem": False,
        "fencing-leases": False,
        "load-shedding": False,
    }

    ver1 = json.loads((episode_dir / "verification.json").read_text(encoding="utf-8"))
    assert ver1["ok"] is True
    assert {c["name"] for c in ver1["checks"]} == {
        "checksum",
        "decode",
        "resolution",
        "duration",
        "audio",
        "caption_timing",
        "caption_text",
        "frames",
    }
    assert all(c["ok"] for c in ver1["checks"])

    tl1 = json.loads((episode_dir / "timeline.json").read_text(encoding="utf-8"))
    assert (tl1["width"], tl1["height"]) == (1920, 1080)

    meta1 = json.loads((episode_dir / "metadata.json").read_text(encoding="utf-8"))
    assert meta1["kind"] == "video"
    assert "00:00 Why Queue Backlogs Cascade" in meta1["description"]
    assert len(meta1["chapters"]) == 3
    assert channel.disclosures.description_notice in meta1["description"]
    assert (episode_dir / "captions.vtt").read_text(encoding="utf-8").startswith("WEBVTT\n\n")

    # Record per-chapter MP4 sha256 and mtime_ns before mutating ONLY chapter 2
    ch_paths = [
        episode_dir / "chapters" / "00-intro-problem" / "chapter.mp4",
        episode_dir / "chapters" / "01-fencing-leases" / "chapter.mp4",
        episode_dir / "chapters" / "02-load-shedding" / "chapter.mp4",
    ]
    before_stats = [(_sha256_file(p), p.stat().st_mtime_ns) for p in ch_paths]

    updated_chapters = _sample_chapters()
    updated_chapters[2] = {
        **updated_chapters[2],
        "script": (
            "Adaptive weighted fair scheduling isolates every tenant lane during traffic bursts. "
            "Combining token-bucket admission with host load shedding keeps render queues responsive."
        ),
    }
    brief2 = lp.LongformPilotBrief.model_validate({**brief.model_dump(mode="json"), "chapters": updated_chapters})
    manifest2 = lp.build_longform_package(channel, brief2, episode_dir, channel_slug="systems-lab", fps=30)

    assert manifest2["verification"]["ok"] is True
    assert manifest2["chapter_reuse"] == {
        "intro-problem": True,
        "fencing-leases": True,
        "load-shedding": False,
    }
    after_stats = [(_sha256_file(p), p.stat().st_mtime_ns) for p in ch_paths]
    assert after_stats[0] == before_stats[0], "chapter 0 must be reused byte-for-byte without re-writing"
    assert after_stats[1] == before_stats[1], "chapter 1 must be reused byte-for-byte without re-writing"
    assert after_stats[2][0] != before_stats[2][0], "mutated chapter 2 must re-render with a new sha256"

    # Verify pilot.register_package registers Job (1920x1080, SUCCEEDED) + Publication (AWAITING_REVIEW) cleanly
    engine = create_engine("sqlite:///:memory:")
    for tbl in (
        Tenant.__table__,
        Batch.__table__,
        Upload.__table__,
        ChannelProfile.__table__,
        ChannelProfileVersion.__table__,
        Job.__table__,
        Publication.__table__,
    ):
        tbl.create(engine)

    tenant_id = uuid.uuid4()
    yt_channel_id = "UC" + "L" * 22
    settings = Settings(data_dir=tmp_path / "studio_data")
    with Session(engine) as db:
        db.add(Tenant(id=tenant_id, name="Systems Lab Tenant", plan="pro"))
        db.flush()
        channels.create(db, tenant_id, "systems-lab", "Systems Lab", channel, yt_channel_id)
        job, pub = register_package(db, settings, tenant_id, "systems-lab", episode_dir)
        db.commit()
        assert job.status == JobStatus.SUCCEEDED
        assert (job.result["width"], job.result["height"]) == (1920, 1080)
        assert pub.state == PublicationState.AWAITING_REVIEW
        assert pub.meta["kind"] == "video"
        assert "00:00 Why Queue Backlogs Cascade" in pub.meta["description"]

    # Build coherent vertical Short derivative (1080x1920) from the landscape episode
    short_dir = tmp_path / "episode_vertical_short"
    short_manifest = lp.build_vertical_derivative(episode_dir, short_dir, fps=30)
    assert short_manifest["verification"]["ok"] is True
    assert short_manifest["derived_from_chapter"] == "fencing-leases"
    assert short_manifest["parent_episode_sha256"] == _sha256_file(episode_dir / "output.mp4")
    assert short_manifest["review"]["required"] is True
    assert short_manifest["publish_ready"] is False

    short_ver = json.loads((short_dir / "verification.json").read_text(encoding="utf-8"))
    assert short_ver["ok"] is True
    assert all(c["ok"] for c in short_ver["checks"])
    short_tl = json.loads((short_dir / "timeline.json").read_text(encoding="utf-8"))
    assert (short_tl["width"], short_tl["height"]) == (1080, 1920)
    short_meta = json.loads((short_dir / "metadata.json").read_text(encoding="utf-8"))
    assert short_meta["kind"] == "short"
    assert short_meta["parent_episode_sha256"] == short_manifest["parent_episode_sha256"]
    short_srt_joined = " ".join(t for _, _, t in parse_srt((short_dir / "captions.srt").read_text(encoding="utf-8")))
    assert "full breakdown in the main episode" in short_srt_joined.lower()


def test_portrait_9_16_mode_preserves_1080x1920_dimensions(tmp_path: Path) -> None:
    lp = _lp()
    short_channel = _long_channel(format="short", duration_s=60)
    brief_9_16 = lp.LongformPilotBrief(
        series="systems-deep-dive",
        title="Three Rules For Safe Retries",
        chapters=_sample_chapters(),
        no_sources_reason="condensed portrait walkthrough",
        aspect_ratio="9:16",
        min_duration_s=33,
        max_duration_s=60,
    )
    out_dir = tmp_path / "portrait_pkg"
    manifest = lp.build_longform_package(short_channel, brief_9_16, out_dir, channel_slug="portrait-lab", fps=30)
    assert manifest["verification"]["ok"] is True
    tl = json.loads((out_dir / "timeline.json").read_text(encoding="utf-8"))
    assert (tl["width"], tl["height"]) == (1080, 1920)


def test_tenant_pilot_dir_isolation_and_subprocess_env_scrub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lp = _lp()
    monkeypatch.setenv("DUMMY_SECRET_CANARY", "super-secret-pilot-token")
    scrubbed = lp._scrubbed_env()
    assert "DUMMY_SECRET_CANARY" not in scrubbed
    assert set(scrubbed).issubset({"PATH", "TMPDIR", "LANG", "LC_ALL", "HOME"})

    env_exe = shutil.which("env")
    assert env_exe is not None
    proc = lp._run_media_cmd([env_exe], timeout_s=10)
    child_keys = {line.partition("=")[0] for line in proc.stdout.splitlines() if "=" in line}
    assert "DUMMY_SECRET_CANARY" not in child_keys

    engine = create_engine("sqlite:///:memory:")
    Tenant.__table__.create(engine)
    ChannelProfile.__table__.create(engine)

    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    storage_root = tmp_path / "storage"

    with Session(engine) as session:
        session.add_all(
            [
                Tenant(id=tenant_a, name="Tenant A", plan="pro"),
                Tenant(id=tenant_b, name="Tenant B", plan="pro"),
                ChannelProfile(tenant_id=tenant_a, slug="alpha-channel", name="Alpha", version=1),
                ChannelProfile(tenant_id=tenant_b, slug="beta-channel", name="Beta", version=1),
            ]
        )
        session.commit()

        resolved_a = lp.resolve_tenant_pilot_dir(storage_root, tenant_a, "alpha-channel", session=session)
        assert resolved_a == (storage_root.resolve() / str(tenant_a) / "pilots" / "alpha-channel")

        # Cross-tenant slug -> 404 PilotNotFoundError
        with pytest.raises(lp.PilotNotFoundError):
            lp.resolve_tenant_pilot_dir(storage_root, tenant_a, "beta-channel", session=session)

        # Missing slug -> 404 PilotNotFoundError
        with pytest.raises(lp.PilotNotFoundError):
            lp.resolve_tenant_pilot_dir(storage_root, tenant_a, "missing-channel", session=session)

        # Path traversal / invalid slugs -> 404 PilotNotFoundError
        for bad_slug in ("../beta-channel", "alpha/../../etc", "bad\x00slug", "UPPERCASE", ""):
            with pytest.raises(lp.PilotNotFoundError):
                lp.resolve_tenant_pilot_dir(storage_root, tenant_a, bad_slug, session=session)

        # Symlink escape outside tenant_root -> 404 PilotNotFoundError
        outside = tmp_path / "outside_secret"
        outside.mkdir()
        pilots_dir = storage_root / str(tenant_a) / "pilots"
        pilots_dir.mkdir(parents=True, exist_ok=True)
        (pilots_dir / "alpha-channel").symlink_to(outside)
        with pytest.raises(lp.PilotNotFoundError):
            lp.resolve_tenant_pilot_dir(storage_root, tenant_a, "alpha-channel", session=session)
