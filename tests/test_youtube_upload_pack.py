from __future__ import annotations

import ast
import json
import secrets
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from PIL import Image, ImageDraw

from video_studio.youtube_upload_pack import (
    YOUTUBE_API_COSTS,
    QueuedUploadJob,
    YouTubeChapter,
    YouTubeMetadataInput,
    YouTubeQuotaScheduler,
    YouTubeUploadPackNotFoundError,
    YouTubeUploadPackStore,
    YouTubeUploadPackValidationError,
    build_signed_upload_pack_manifest,
    compose_youtube_thumbnail,
    compute_upload_idempotency_key,
    estimate_upload_quota_units,
    plan_upload_schedule,
    select_best_cover_frame,
    validate_youtube_metadata,
    verify_upload_pack_manifest,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "src" / "video_studio" / "youtube_upload_pack.py"
TEST_PATH = Path(__file__).resolve()
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


def _make_synthetic_frames(folder: Path) -> list[Path]:
    # 0: near-black fade-in frame
    black_path = folder / "frame_00_black.png"
    Image.new("RGB", (640, 360), (4, 4, 6)).save(black_path)

    # 1: blown-out white flash frame
    white_path = folder / "frame_01_clipped.png"
    Image.new("RGB", (640, 360), (252, 253, 255)).save(white_path)

    # 2: low-contrast blurry mid-gray frame
    flat_path = folder / "frame_02_flat.png"
    flat = Image.new("RGB", (640, 360), (118, 120, 122))
    ImageDraw.Draw(flat).rectangle((100, 80, 540, 280), fill=(124, 126, 128))
    flat.save(flat_path)

    # 3: sharp, well-exposed, high-contrast subject frame (expected winner)
    sharp_path = folder / "frame_03_sharp.png"
    sharp = Image.new("RGB", (640, 360), (34, 52, 84))
    draw = ImageDraw.Draw(sharp)
    for gx in range(0, 640, 32):
        for gy in range(0, 360, 32):
            tone = 210 if ((gx // 32 + gy // 32) % 2 == 0) else 48
            draw.rectangle((gx + 4, gy + 4, gx + 28, gy + 28), fill=(tone, 145, 70), outline=(18, 22, 30))
    sharp.save(sharp_path)

    return [black_path, white_path, flat_path, sharp_path]


def test_youtube_metadata_validator_shorts_and_longform_rules() -> None:
    valid_short = validate_youtube_metadata(
        YouTubeMetadataInput(
            format_kind="short",
            title="Why Jet Engines Never Melt at 1700C #Shorts",
            description="Single-crystal superalloy cooling film physics explained.",
            tags=["aerospace", "engineering", "physics", "Aerospace"],
            category_id="28",
            privacy_status="public",
            self_declared_made_for_kids=False,
            contains_synthetic_media=True,
            duration_s=58.4,
            width=1080,
            height=1920,
        )
    )
    assert valid_short.format_kind == "short"
    assert valid_short.tags == ("aerospace", "engineering", "physics")
    assert valid_short.contains_synthetic_media is True

    # Reject '<' or '>' in title (YouTube invalidTitle):
    with pytest.raises(YouTubeUploadPackValidationError) as exc_angle:
        validate_youtube_metadata(
            YouTubeMetadataInput(
                format_kind="short",
                title="Fast <Rocket> Physics #Shorts",
                description="ok",
                duration_s=45.0,
                width=1080,
                height=1920,
            )
        )
    assert exc_angle.value.status_code == 422

    # Reject Short missing #Shorts hashtag or wrong aspect / duration > 60s default:
    with pytest.raises(YouTubeUploadPackValidationError):
        validate_youtube_metadata(
            YouTubeMetadataInput(
                format_kind="short",
                title="Missing Hashtag Vertical Clip",
                description="No tag here",
                duration_s=45.0,
                width=1080,
                height=1920,
            )
        )

    with pytest.raises(YouTubeUploadPackValidationError):
        validate_youtube_metadata(
            YouTubeMetadataInput(
                format_kind="short",
                title="Landscape Clip Marked #Shorts",
                description="",
                duration_s=45.0,
                width=1920,
                height=1080,
            )
        )

    with pytest.raises(YouTubeUploadPackValidationError):
        validate_youtube_metadata(
            YouTubeMetadataInput(
                format_kind="short",
                title="Too Long For 60s Default #Shorts",
                description="",
                duration_s=75.0,
                width=1080,
                height=1920,
            )
        )

    # Longform chapters: valid >=3 ascending >=10s apart starting at 00:00:
    valid_long = validate_youtube_metadata(
        YouTubeMetadataInput(
            format_kind="longform",
            title="How Submarine Nuclear Reactors Run 30 Years Without Refueling",
            description="Deep dive into naval pressurized water reactor cores.",
            tags=["engineering", "energy", "history"],
            category_id="27",
            privacy_status="unlisted",
            self_declared_made_for_kids=False,
            contains_synthetic_media=True,
            duration_s=620.0,
            width=1920,
            height=1080,
            chapters=[
                YouTubeChapter(timestamp_s="00:00", title="Cold Open"),
                YouTubeChapter(timestamp_s="01:15", title="Core Geometry"),
                YouTubeChapter(timestamp_s="04:30", title="Natural Circulation"),
            ],
        )
    )
    assert len(valid_long.chapters) == 3
    assert valid_long.chapters[0].start_s == 0
    assert valid_long.chapters[1].formatted_timestamp == "01:15"

    # Reject longform chapters when first chapter != 00:00 or < 10s spacing:
    with pytest.raises(YouTubeUploadPackValidationError):
        validate_youtube_metadata(
            YouTubeMetadataInput(
                format_kind="longform",
                title="Bad Chapter Start",
                description="desc",
                duration_s=300.0,
                width=1920,
                height=1080,
                chapters=[
                    YouTubeChapter(timestamp_s="00:05", title="Late Start"),
                    YouTubeChapter(timestamp_s="00:30", title="Part 2"),
                    YouTubeChapter(timestamp_s="01:00", title="Part 3"),
                ],
            )
        )

    with pytest.raises(YouTubeUploadPackValidationError):
        validate_youtube_metadata(
            YouTubeMetadataInput(
                format_kind="longform",
                title="Chapters Too Close",
                description="desc",
                duration_s=300.0,
                width=1920,
                height=1080,
                chapters=[
                    YouTubeChapter(timestamp_s="00:00", title="Intro"),
                    YouTubeChapter(timestamp_s="00:06", title="Too Soon"),
                    YouTubeChapter(timestamp_s="01:00", title="End"),
                ],
            )
        )


def test_pure_pil_keyframe_picker_and_under_2mib_thumbnail_composer(tmp_path: Path) -> None:
    frames = _make_synthetic_frames(tmp_path)
    picked = select_best_cover_frame(frames)
    assert picked.selected_index == 3
    assert picked.best_score > picked.frame_scores[0]
    assert picked.best_score > picked.frame_scores[1]
    assert picked.best_score > picked.frame_scores[2]

    # Symlinked frame rejected with 422:
    sym_frame = tmp_path / "sym_frame.png"
    sym_frame.symlink_to(frames[3])
    with pytest.raises(YouTubeUploadPackValidationError) as exc_sym:
        select_best_cover_frame([sym_frame])
    assert exc_sym.value.status_code == 422

    # Compose 16:9 longform (1280x720) & 9:16 short (1080x1920) JPEG covers <= 2 MiB:
    long_thumb = tmp_path / "thumb_longform.jpg"
    long_res = compose_youtube_thumbnail(
        frames[picked.selected_index],
        headline="30 YEARS ZERO REFUEL",
        output_path=long_thumb,
        format_kind="longform",
        hook_badge="DEEP DIVE",
    )
    assert (long_res.width, long_res.height) == (1280, 720)
    assert 0 < long_res.byte_size <= 2_097_152
    assert long_res.wcag_contrast_ratio >= 4.5
    with Image.open(long_thumb) as im_long:
        assert im_long.size == (1280, 720)
        assert im_long.format == "JPEG"

    short_thumb = tmp_path / "thumb_short.jpg"
    short_res = compose_youtube_thumbnail(
        frames[picked.selected_index],
        headline="1700C TURBINE SECRET",
        output_path=short_thumb,
        format_kind="short",
        hook_badge="60S SCIENCE",
    )
    assert (short_res.width, short_res.height) == (1080, 1920)
    assert 0 < short_res.byte_size <= 2_097_152
    assert short_res.wcag_contrast_ratio >= 4.5

    # Low WCAG contrast rejected with 422:
    with pytest.raises(YouTubeUploadPackValidationError) as exc_contrast:
        compose_youtube_thumbnail(
            frames[3],
            headline="UNREADABLE TEXT",
            output_path=tmp_path / "bad_contrast.jpg",
            text_rgb=(40, 42, 46),
            scrim_rgb=(25, 28, 34),
        )
    assert exc_contrast.value.status_code == 422


def test_pacific_midnight_10k_quota_scheduler() -> None:
    assert YOUTUBE_API_COSTS["videos.insert"] == 1600
    assert YOUTUBE_API_COSTS["thumbnails.set"] == 50
    assert YOUTUBE_API_COSTS["captions.insert"] == 400
    assert YOUTUBE_API_COSTS["playlistItems.insert"] == 50
    assert YOUTUBE_API_COSTS["channels.list"] == 1
    assert estimate_upload_quota_units(include_thumbnail=True, caption_tracks=1, playlist_count=1) == 2100

    # 2026-11-11 22:30 UTC == 2026-11-11 14:30 PST (UTC-8).
    # Next Pacific midnight is 2026-11-12 00:00 PST == 2026-11-12 08:00 UTC!
    now_utc = datetime(2026, 11, 11, 22, 30, tzinfo=UTC)
    # Usable daily budget = 10_000 - 400 reserve = 9_600 units.
    # With 6_300 already consumed today, remaining today = 3_300 units -> fits 2 uploads of 1_650 (=3_300),
    # and defers upload #3 to 2026-11-12 08:00 UTC (2026-11-12 00:00 America/Los_Angeles)!
    jobs = [
        QueuedUploadJob(job_id="vid-1", include_thumbnail=True),
        QueuedUploadJob(job_id="vid-2", include_thumbnail=True),
        QueuedUploadJob(job_id="vid-3", include_thumbnail=True, caption_tracks=1),
    ]
    scheduler = YouTubeQuotaScheduler(daily_quota_units=10_000, safety_reserve_units=400)
    plan = scheduler.plan_schedule(jobs, now_utc=now_utc, consumed_units_today=6_300)
    assert plan.scheduled_today_count == 2
    assert plan.deferred_count == 1

    by_job = {slot.job_id: slot for slot in plan.slots}
    assert by_job["vid-1"].deferred is False
    assert by_job["vid-1"].pacific_day == "2026-11-11"
    assert by_job["vid-2"].deferred is False
    assert by_job["vid-2"].pacific_day == "2026-11-11"
    assert by_job["vid-3"].deferred is True
    assert by_job["vid-3"].pacific_day == "2026-11-12"
    assert by_job["vid-3"].scheduled_at_utc == datetime(2026, 11, 12, 8, 0, tzinfo=UTC)
    assert by_job["vid-3"].scheduled_at_utc.astimezone(PACIFIC_TZ).hour == 0

    # Verify standalone helper works identically:
    plan2 = plan_upload_schedule(jobs, now_utc=now_utc, consumed_units_today=6_300)
    assert plan2.deferred_count == 1


def test_idempotent_manifest_hmac_tamper_and_sqlite_wal_store(tmp_path: Path) -> None:
    sign_secret = secrets.token_urlsafe(32)
    real_db = tmp_path / "real.sqlite3"
    real_db.write_bytes(b"")
    sym_db = tmp_path / "sym.sqlite3"
    sym_db.symlink_to(real_db)
    with pytest.raises(YouTubeUploadPackValidationError) as exc_sym_db:
        YouTubeUploadPackStore(sym_db, signing_secret=sign_secret)
    assert exc_sym_db.value.status_code == 422

    db_path = tmp_path / "yt_packs.sqlite3"
    store = YouTubeUploadPackStore(db_path, signing_secret=sign_secret)
    assert store.wal_mode() == "wal"

    video_sha = "a" * 64
    idem_a = compute_upload_idempotency_key(
        tenant_id="tenant-alpha",
        channel_id="UC_ALPHA_01",
        video_sha256=video_sha,
        format_kind="short",
    )
    idem_b = compute_upload_idempotency_key(
        tenant_id="tenant-alpha",
        channel_id="UC_ALPHA_01",
        video_sha256=video_sha,
        format_kind="short",
    )
    assert idem_a == idem_b

    meta = validate_youtube_metadata(
        YouTubeMetadataInput(
            format_kind="short",
            title="How Gyroscopes Defy Gravity #Shorts",
            description="Angular momentum precession.",
            tags=["physics", "science"],
            category_id="28",
            privacy_status="public",
            contains_synthetic_media=True,
            duration_s=52.0,
            width=1080,
            height=1920,
        )
    )
    manifest = build_signed_upload_pack_manifest(
        tenant_id="tenant-alpha",
        channel_id="UC_ALPHA_01",
        video_sha256=video_sha,
        thumbnail_sha256="b" * 64,
        metadata=meta,
        quota_units=1650,
        pacific_day="2026-11-11",
        scheduled_at_utc=datetime(2026, 11, 11, 22, 30, tzinfo=UTC),
        signing_secret=sign_secret,
    )
    assert manifest.idempotency_key == idem_a
    assert verify_upload_pack_manifest(manifest, signing_secret=sign_secret) is True

    # Tampered manifest rejected (422):
    forged = manifest.model_copy(update={"quota_units": 1})
    with pytest.raises(YouTubeUploadPackValidationError) as exc_forged:
        verify_upload_pack_manifest(forged, signing_secret=sign_secret)
    assert exc_forged.value.status_code == 422

    saved_1 = store.save_pack(manifest)
    assert store.get_consumed_units(tenant_id="tenant-alpha", pacific_day="2026-11-11") == 1650

    # Retried worker submission with identical idempotency_key does NOT double-charge quota!
    retry_manifest = build_signed_upload_pack_manifest(
        tenant_id="tenant-alpha",
        channel_id="UC_ALPHA_01",
        video_sha256=video_sha,
        thumbnail_sha256="b" * 64,
        metadata=meta,
        quota_units=1650,
        pacific_day="2026-11-11",
        scheduled_at_utc=datetime(2026, 11, 11, 22, 35, tzinfo=UTC),
        signing_secret=sign_secret,
    )
    saved_2 = store.save_pack(retry_manifest)
    assert saved_2.pack_id == saved_1.pack_id
    assert store.get_consumed_units(tenant_id="tenant-alpha", pacific_day="2026-11-11") == 1650

    loaded = store.get_pack(saved_1.pack_id, tenant_id="tenant-alpha")
    assert loaded.idempotency_key == idem_a
    assert len(store.list_packs(tenant_id="tenant-alpha")) == 1
    assert store.list_packs(tenant_id="tenant-beta") == []

    # Cross-tenant 404 isolation:
    with pytest.raises(YouTubeUploadPackNotFoundError) as exc_cross:
        store.get_pack(saved_1.pack_id, tenant_id="tenant-beta")
    assert exc_cross.value.status_code == 404

    with pytest.raises(YouTubeUploadPackNotFoundError) as exc_del_cross:
        store.delete_pack(saved_1.pack_id, tenant_id="tenant-beta")
    assert exc_del_cross.value.status_code == 404

    # On-disk SQLite tamper rejected on get_pack (422):
    with sqlite3.connect(db_path) as raw_conn:
        row = raw_conn.execute(
            "SELECT payload_json FROM youtube_upload_packs WHERE pack_id = ?",
            (saved_1.pack_id,),
        ).fetchone()
        obj = json.loads(row[0])
        obj["quota_units"] = 50
        raw_conn.execute(
            "UPDATE youtube_upload_packs SET payload_json = ? WHERE pack_id = ?",
            (json.dumps(obj), saved_1.pack_id),
        )
    with pytest.raises(YouTubeUploadPackValidationError) as exc_db_tamp:
        store.get_pack(saved_1.pack_id, tenant_id="tenant-alpha")
    assert exc_db_tamp.value.status_code == 422

    store.delete_pack(saved_1.pack_id, tenant_id="tenant-alpha")
    with pytest.raises(YouTubeUploadPackNotFoundError):
        store.get_pack(saved_1.pack_id, tenant_id="tenant-alpha")

    # AST import boundary guard: stdlib + pydantic + PIL ONLY
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"), filename=str(MODULE_PATH))
    allowed_roots = set(sys.stdlib_module_names) | {"pydantic", "PIL"}
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
    assert imported_roots.issubset(allowed_roots), f"Disallowed imports: {imported_roots - allowed_roots}"

    forbidden_tokens = (
        "".join(("V", "S_")),
        "".join(("s", "k-")),
        "".join(("gh", "p_")),
        "".join(("AK", "IA")),
    )
    for path in (MODULE_PATH, TEST_PATH):
        text = path.read_text(encoding="utf-8")
        for tok in forbidden_tokens:
            assert tok not in text
