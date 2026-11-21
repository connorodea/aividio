"""Phase 8 Content Flywheel (`CM-P8.1`, `CM-P8.2`, `CM-P8.4`) unit, security, migration, and E2E tests."""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import acp
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

import acp_agent
import api
import clipbot_cli
import mcp_server
from clipbot import blog, cards
from clipbot.blog import BlogTurnSection, generate_blog_draft, verify_blog_grounding
from clipbot.cards import (
    FlywheelError,
    FlywheelGroundingError,
    generate_quote_cards,
    verify_cards_grounding,
)
from clipbot.models import ClipDraftRecord, PipelineRunRequest, WordTiming, WordToken
from clipbot.pipeline import ClipBotPipeline
from clipbot.store import SCHEMA_VERSION, ClipBotStore

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _isolate_flywheel_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    out_dir = tmp_path / "flywheel_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLIPBOT_OUTPUT_DIR", str(out_dir))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "")
    monkeypatch.delenv("VS_OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("VS_DEEPGRAM_API_KEY", raising=False)
    monkeypatch.delenv("CLIPBOT_API_TOKEN", raising=False)
    monkeypatch.delenv("CLIPBOT_MEDIA_ROOT", raising=False)
    monkeypatch.delenv("CLIPBOT_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("CLIPBOT_RATE_LIMIT_MUTATE", raising=False)
    monkeypatch.delenv("CLIPBOT_RATE_LIMIT_READ", raising=False)
    api._reset_runtime_state()
    return out_dir


def _build_draft_from_sentences(
    sentences: list[tuple[int, str]],
    *,
    draft_id: str = "draft_fw_01",
    title: str = "Why 90% of Builders Ship Late",
    source: str = "https://example.com/podcast/ep42",
    source_title: str = "Founder Engineering Ep 42",
    qa_passed: bool = True,
    status: str = "draft",
) -> ClipDraftRecord:
    words: list[WordTiming] = []
    cursor_ms = 400
    for spk, sent in sentences:
        for tok in sent.split():
            words.append(WordToken(text=tok, start_ms=cursor_ms, end_ms=cursor_ms + 320, speaker=spk))
            cursor_ms += 360
        cursor_ms += 450

    quote_text = " ".join(w.text for w in words)
    speakers = sorted({w.speaker for w in words})
    start_ms = words[0].start_ms
    end_ms = words[-1].end_ms
    return ClipDraftRecord(
        id=draft_id,
        run_id="run_fw_01",
        source=source,
        source_title=source_title,
        clip_index=1,
        status=status,  # type: ignore[arg-type]
        title=title,
        quote_text=quote_text,
        hashtags="#Builders #PodcastClips #Shorts",
        start_ms=start_ms,
        end_ms=end_ms,
        duration_ms=end_ms - start_ms,
        speakers=speakers,
        asr_provider="srt",
        layout_used="split_screen",
        caption_style="pop",
        virality={"total": 82, "hook_strength": 88, "shareability": 79, "story_quality": 80, "emotional_impact": 75},
        qa={"passed": qa_passed, "verbatim_grounded": True, "speakers_grounded": True, "draft_only": True},
        mp4_path="/tmp/fake.mp4",
        srt_path="/tmp/fake.srt",
        vtt_path="/tmp/fake.vtt",
        words=[w.as_dict() for w in words],
    )


def _make_media_and_srt(root: Path) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    frame = Image.new("RGB", (1280, 720), (16, 20, 32))
    draw = ImageDraw.Draw(frame)
    draw.ellipse([240, 140, 400, 340], fill=(218, 168, 138))
    draw.ellipse([880, 140, 1040, 340], fill=(208, 156, 126))
    still = root / "studio.png"
    frame.save(still)
    mp4 = root / "episode.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-loop",
            "1",
            "-t",
            "28",
            "-i",
            str(still),
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=145:duration=14:sample_rate=16000",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=275:duration=14:sample_rate=16000",
            "-filter_complex",
            "[1:a][2:a]concat=n=2:v=0:a=1,volume=0.35[aout]",
            "-map",
            "0:v",
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-r",
            "30",
            "-c:a",
            "aac",
            "-shortest",
            str(mp4),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    srt = root / "episode.srt"
    srt.write_text(
        """1
00:00:00,400 --> 00:00:06,800
Why do 90 percent of teams ship their best ideas too late?

2
00:00:07,200 --> 00:00:13,800
Because they polish slides internally instead of testing with real users today.

3
00:00:14,300 --> 00:00:20,600
However, the fastest builders validate demand in forty eight hours!

4
00:00:21,000 --> 00:00:27,200
When you listen closely to customers, retention compounds every single week.
""",
        encoding="utf-8",
    )
    return mp4, srt


# ---------- 1. Quote Cards (`clipbot/cards.py` — CM-P8.1) ----------


def test_quote_cards_1080x1350_and_1080x1920_dimensions_sentence_slides_and_font_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = _build_draft_from_sentences(
        [
            (0, "Why do 90 percent of founders delay their first launch?"),
            (1, "Because they hide in stealth instead of talking to ten customers."),
            (1, "However, real momentum starts the day your prototype meets reality!"),
            (0, "Ship small, measure honestly, and iterate every week."),
        ]
    )
    out_dir = tmp_path / "out"
    rendered = generate_quote_cards(draft, out_dir, formats=["1080x1350", "1080x1920"])

    # 4 sentences -> 4 slides per format (within 3..5) x 2 formats = 8 PNGs
    assert len(rendered) == 8
    assert verify_cards_grounding(rendered, draft.words) is True

    c_4x5 = [c for c in rendered if c.format == "1080x1350"]
    c_9x16 = [c for c in rendered if c.format == "1080x1920"]
    assert len(c_4x5) == 4 and len(c_9x16) == 4
    assert [c.slide_index for c in c_4x5] == [1, 2, 3, 4]
    assert all(c.slide_count == 4 for c in rendered)
    assert c_4x5[0].speaker_label == "Speaker 1"
    assert c_4x5[1].speaker_label == "Speaker 2"
    assert re.fullmatch(r"\[\d{2}:\d{2}–\d{2}:\d{2}\]", c_4x5[0].timestamp_pill)

    for slide in rendered:
        assert slide.status == "draft"
        assert slide.draft_only is True
        assert slide.auto_published is False
        p = Path(slide.path)
        assert p.is_file()
        with Image.open(p) as im:
            expected_size = (1080, 1350) if slide.format == "1080x1350" else (1080, 1920)
            assert im.size == expected_size
            assert im.format == "PNG"
            extrema = im.convert("L").getextrema()
            assert extrema[1] - extrema[0] > 100

    # Zero leftover .partial.<uid>.png files
    flywheel_dir = out_dir / "flywheel" / draft.id
    assert list(flywheel_dir.glob("*.partial*")) == []

    # Short 2-sentence clip -> 2 slides (1..N without inventing filler words)
    short_draft = _build_draft_from_sentences(
        [
            (0, "Why wait six months?"),
            (1, "Ship the prototype today."),
        ],
        draft_id="draft_short_2",
    )
    short_cards = generate_quote_cards(short_draft, out_dir, formats=["4:5"])
    assert len(short_cards) == 2
    assert " ".join(c.quote_text for c in short_cards) == short_draft.quote_text

    # 8-sentence clip -> partitioned into 5 balanced sentence-aligned slides
    long_draft = _build_draft_from_sentences(
        [(i % 2, f"Sentence number {i + 1} delivers verbatim spoken value.") for i in range(8)],
        draft_id="draft_long_8",
    )
    long_cards = generate_quote_cards(long_draft, out_dir, formats=["9:16"])
    assert len(long_cards) == 5
    assert " ".join(c.quote_text for c in long_cards) == long_draft.quote_text
    assert verify_cards_grounding(long_cards, long_draft.words) is True

    # Missing system font fallback still renders exact 1080x1350 PNG
    monkeypatch.setattr(cards, "FONT_CANDIDATES", ("/nonexistent/bold.ttf",))
    monkeypatch.setattr(cards, "REGULAR_FONT_CANDIDATES", ("/nonexistent/regular.ttf",))
    with patch("clipbot.captions.FONT_CANDIDATES", ("/nonexistent/bold.ttf",)):
        fb_cards = generate_quote_cards(short_draft, out_dir, formats=["1080x1350"])
    with Image.open(fb_cards[0].path) as im:
        assert im.size == (1080, 1350)


# ---------- 2. Verbatim Anti-Hallucination Grounding Rejection ----------


def test_verbatim_anti_hallucination_rejects_tampered_words_and_slides(tmp_path: Path) -> None:
    draft = _build_draft_from_sentences(
        [
            (0, "Why do teams miss the mark?"),
            (1, "Because they skip customer discovery."),
            (0, "Talk to users every morning."),
        ]
    )
    out_dir = tmp_path / "out"
    valid_slides = generate_quote_cards(draft, out_dir, formats=["1080x1350"])
    assert verify_cards_grounding(valid_slides, draft.words) is True

    # 1. Hallucinated / substituted word in a slide
    bad_word = [dataclasses.replace(valid_slides[0], quote_text="Why do teams invent fake quotes?"), *valid_slides[1:]]
    with pytest.raises(FlywheelGroundingError):
        verify_cards_grounding(bad_word, draft.words)
    assert verify_cards_grounding(bad_word, draft.words, raise_on_error=False) is False

    # 2. Tampered speaker attribution
    bad_spk = [
        dataclasses.replace(valid_slides[0], speakers=(1,), speaker_label="Speaker 2"),
        *valid_slides[1:],
    ]
    with pytest.raises(FlywheelGroundingError):
        verify_cards_grounding(bad_spk, draft.words)

    # 3. Tampered timestamp bounds
    bad_ts = [
        dataclasses.replace(valid_slides[0], start_ms=valid_slides[0].start_ms + 50),
        *valid_slides[1:],
    ]
    with pytest.raises(FlywheelGroundingError):
        verify_cards_grounding(bad_ts, draft.words)

    # 4. Tampered auto_published / draft_only flags
    bad_pub = [dataclasses.replace(valid_slides[0], auto_published=True), *valid_slides[1:]]
    with pytest.raises(FlywheelGroundingError):
        verify_cards_grounding(bad_pub, draft.words)

    # 5. Tampered draft.words diverging from draft.quote_text -> rejected before writing any files
    tampered_draft = _build_draft_from_sentences(
        [(0, "Real spoken sentence one."), (1, "Real spoken sentence two.")],
        draft_id="tampered_01",
    )
    tampered_draft.words[1]["text"] = "HALLUCINATED"
    with pytest.raises(FlywheelGroundingError):
        generate_quote_cards(tampered_draft, out_dir)
    with pytest.raises(FlywheelGroundingError):
        generate_blog_draft(tampered_draft, out_dir)
    assert not (out_dir / "flywheel" / "tampered_01").exists()

    # 6. Tampering both draft.words AND draft.quote_text is caught against run transcript_words
    orig_words = [dict(w) for w in draft.words]
    both_tampered = _build_draft_from_sentences(
        [(0, "Why do teams miss the mark?"), (1, "Because they fabricate quotes.")],
        draft_id="tampered_both",
    )
    with pytest.raises(FlywheelGroundingError):
        generate_quote_cards(both_tampered, out_dir, transcript_words=orig_words)
    with pytest.raises(FlywheelGroundingError):
        generate_blog_draft(both_tampered, out_dir, transcript_words=orig_words)


# ---------- 3. Blog Generator (`clipbot/blog.py` — CM-P8.2) & Zero Postiz ----------


def test_blog_draft_yaml_frontmatter_pull_quote_sections_and_zero_postiz(tmp_path: Path) -> None:
    draft = _build_draft_from_sentences(
        [
            (0, "Why do 90 percent of product launches stall in week two?"),
            (1, "Because teams measure vanity clicks instead of repeat retention."),
            (0, "Focus on real daily workflow habits!"),
        ],
        draft_id="blog_01",
        title='Why "Vanity Metrics": A Founder Trap #1',
        source="https://example.com/watch?v=abc:123",
    )
    artifact = generate_blog_draft(draft, tmp_path / "out")
    assert artifact.status == "draft"
    assert artifact.draft_only is True
    assert artifact.auto_published is False
    assert Path(artifact.path).is_file()

    md = artifact.markdown
    assert md.startswith("---\n")
    fm_end = md.index("\n---\n", 4)
    frontmatter = md[4:fm_end]
    assert 'draft_id: "blog_01"' in frontmatter
    assert "status: draft" in frontmatter
    assert "draft_only: true" in frontmatter
    assert "auto_published: false" in frontmatter
    assert f"start_ms: {draft.start_ms}" in frontmatter
    assert f"end_ms: {draft.end_ms}" in frontmatter
    assert "speakers: [0, 1]" in frontmatter
    assert f'> "{artifact.pull_quote}"' in md
    assert "## [00:00] Speaker 1" in md
    assert "Speaker 2" in md

    # Tampered blog section text rejected by verify_blog_grounding
    bad_sec = BlogTurnSection(
        speaker=0,
        speaker_label="Speaker 1",
        start_ms=draft.start_ms,
        end_ms=draft.end_ms,
        timestamp_tag="[00:00]",
        word_start_idx=0,
        word_end_idx=len(draft.words) - 1,
        verbatim_text="Invented blog paragraph.",
    )
    with pytest.raises(FlywheelGroundingError):
        verify_blog_grounding(artifact.pull_quote, [bad_sec], draft.words)

    # Strict guardrail: ZERO Postiz integration in Phase 8 offline core
    for mod_file in (Path(cards.__file__), Path(blog.__file__)):
        src_text = mod_file.read_text(encoding="utf-8").lower()
        assert "postiz" not in src_text


# ---------- 4. SQLite `v0 -> v2` and `v1 -> v2` Schema Migrations ----------


def test_store_migrates_v0_and_v1_to_schema_v2_losslessly(tmp_path: Path) -> None:
    assert SCHEMA_VERSION >= 2

    # A) Legacy v0 -> current schema
    v0_db = tmp_path / "v0.db"
    with sqlite3.connect(str(v0_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE watchlists (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, source_type TEXT NOT NULL, feed_url TEXT NOT NULL,
                interval_minutes INTEGER NOT NULL, min_seconds INTEGER NOT NULL, max_seconds INTEGER NOT NULL,
                max_clips INTEGER NOT NULL, asr_provider TEXT NOT NULL, layout TEXT NOT NULL,
                caption_style TEXT NOT NULL, status TEXT NOT NULL, seen_ids_json TEXT NOT NULL,
                last_checked_at TEXT, last_error TEXT, created_at TEXT NOT NULL
            );
            CREATE TABLE clip_drafts (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL, source TEXT NOT NULL, source_title TEXT NOT NULL,
                clip_index INTEGER NOT NULL, status TEXT NOT NULL, title TEXT NOT NULL, quote_text TEXT NOT NULL,
                hashtags TEXT NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, duration_ms INTEGER NOT NULL,
                speakers_json TEXT NOT NULL, asr_provider TEXT NOT NULL, layout_used TEXT NOT NULL,
                caption_style TEXT NOT NULL, virality_json TEXT NOT NULL, qa_json TEXT NOT NULL,
                mp4_path TEXT NOT NULL, srt_path TEXT NOT NULL, vtt_path TEXT NOT NULL, words_json TEXT NOT NULL,
                handoff_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            INSERT INTO watchlists VALUES (
                'wl0', 'V0 Cast', 'podcast_rss', 'https://example.com/rss.xml',
                60, 20, 90, 3, 'auto', 'auto', 'pop', 'active', '["ep-a"]', NULL, NULL, '2026-01-01T00:00:00Z'
            );
            INSERT INTO clip_drafts VALUES (
                'd0', 'r0', 's.mp4', 'S', 1, 'draft', 'V0 Clip', 'Hello.', '#Clips', 0, 5000, 5000,
                '[0]', 'srt', 'speaker_crop', 'pop', '{"total":60}', '{"passed":true}',
                'a.mp4', 'a.srt', 'a.vtt', '[{"text":"Hello.","start_ms":0,"end_ms":5000,"speaker":0}]',
                NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
            );
            PRAGMA user_version = 0;
            """
        )
    store_v0 = ClipBotStore(v0_db)
    d0 = store_v0.get_draft("d0")
    assert d0 is not None and d0.title == "V0 Clip" and d0.flywheel is None
    assert store_v0.is_watchlist_item_seen("wl0", "ep-a")
    with store_v0._connect() as c:
        assert int(c.execute("PRAGMA user_version").fetchone()[0]) == SCHEMA_VERSION
        cols = {r["name"] for r in c.execute("PRAGMA table_info(clip_drafts)").fetchall()}
        assert "flywheel_json" in cols

    # B) Schema v1 -> current schema (exact v1 tables without flywheel_json)
    v1_db = tmp_path / "v1.db"
    with sqlite3.connect(str(v1_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE watchlists (
                id TEXT PRIMARY KEY, name TEXT NOT NULL,
                source_type TEXT NOT NULL CHECK (source_type IN ('youtube_channel', 'podcast_rss', 'playlist')),
                feed_url TEXT NOT NULL, interval_minutes INTEGER NOT NULL CHECK (interval_minutes > 0),
                min_seconds INTEGER NOT NULL, max_seconds INTEGER NOT NULL,
                max_clips INTEGER NOT NULL CHECK (max_clips >= 1),
                asr_provider TEXT NOT NULL, layout TEXT NOT NULL, caption_style TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('active', 'paused')),
                seen_ids_json TEXT NOT NULL, last_checked_at TEXT, last_error TEXT, created_at TEXT NOT NULL,
                poll_locked_until TEXT, poll_lock_owner TEXT,
                CHECK (min_seconds >= 5 AND max_seconds <= 300 AND min_seconds <= max_seconds)
            );
            CREATE TABLE watchlist_seen_items (
                watchlist_id TEXT NOT NULL REFERENCES watchlists(id) ON DELETE CASCADE,
                item_id TEXT NOT NULL, seen_at TEXT NOT NULL, PRIMARY KEY (watchlist_id, item_id)
            );
            CREATE TABLE clip_drafts (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL, source TEXT NOT NULL, source_title TEXT NOT NULL,
                clip_index INTEGER NOT NULL CHECK (clip_index >= 1),
                status TEXT NOT NULL CHECK (status IN ('draft', 'approved', 'rejected', 'handed_off')),
                title TEXT NOT NULL, quote_text TEXT NOT NULL, hashtags TEXT NOT NULL,
                start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
                duration_ms INTEGER NOT NULL CHECK (duration_ms > 0),
                speakers_json TEXT NOT NULL, asr_provider TEXT NOT NULL, layout_used TEXT NOT NULL,
                caption_style TEXT NOT NULL, virality_json TEXT NOT NULL, qa_json TEXT NOT NULL,
                mp4_path TEXT NOT NULL, srt_path TEXT NOT NULL, vtt_path TEXT NOT NULL,
                words_json TEXT NOT NULL, handoff_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                watchlist_id TEXT REFERENCES watchlists(id) ON DELETE SET NULL,
                CHECK (start_ms >= 0 AND start_ms < end_ms)
            );
            INSERT INTO watchlists VALUES (
                'wl1', 'V1 Cast', 'podcast_rss', 'https://example.com/v1.xml',
                30, 20, 90, 3, 'auto', 'auto', 'pop', 'active', '[]', NULL, NULL, '2026-06-01T00:00:00Z', NULL, NULL
            );
            INSERT INTO watchlist_seen_items VALUES ('wl1', 'ep-v1', '2026-06-01T00:00:00Z');
            INSERT INTO clip_drafts VALUES (
                'd1', 'r1', 'v1.mp4', 'V1', 1, 'handed_off', 'V1 Clip', 'Ship it.', '#V1', 0, 6000, 6000,
                '[0]', 'srt', 'speaker_crop', 'pop', '{"total":80}', '{"passed":true}',
                'b.mp4', 'b.srt', 'b.vtt', '[{"text":"Ship","start_ms":0,"end_ms":2500,"speaker":0},{"text":"it.","start_ms":2600,"end_ms":6000,"speaker":0}]',
                '{"target":"webhook","ok":true}', '2026-06-01T00:00:00Z', '2026-06-01T00:00:00Z', 'wl1'
            );
            PRAGMA user_version = 1;
            """
        )

    store_v1 = ClipBotStore(v1_db)
    d1 = store_v1.get_draft("d1")
    assert d1 is not None
    assert d1.status == "handed_off"
    assert d1.handoff == {"target": "webhook", "ok": True}
    assert d1.watchlist_id == "wl1"
    assert d1.flywheel is None
    assert store_v1.is_watchlist_item_seen("wl1", "ep-v1")

    updated = store_v1.update_flywheel_atomic("d1", {"status": "draft", "draft_only": True, "cards": []})
    assert updated.flywheel == {"status": "draft", "draft_only": True, "cards": []}
    with store_v1._connect() as c:
        assert int(c.execute("PRAGMA user_version").fetchone()[0]) == SCHEMA_VERSION
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []


# ---------- 5. Trim Invalidation + End-to-End HTTP Lifecycle & Security ----------


def test_http_flywheel_generation_trim_invalidation_auth_csrf_qa409_and_traversal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mp4, srt = _make_media_and_srt(tmp_path / "media")
    client = TestClient(api.app)

    r_run = client.post(
        "/v1/clipbot/runs?sync=true",
        json={"source": str(mp4), "srt_path": str(srt), "min_seconds": 20, "max_seconds": 28, "max_clips": 1},
    )
    assert r_run.status_code == 200, r_run.text
    draft_id = r_run.json()["draft_ids"][0]

    # Before generation, GET /flywheel returns 404
    assert client.get(f"/v1/clipbot/drafts/{draft_id}/flywheel").status_code == 404

    # Auth enforcement when CLIPBOT_API_TOKEN is set
    monkeypatch.setenv("CLIPBOT_API_TOKEN", "flywheel-secret-tok")
    assert client.post(f"/v1/clipbot/drafts/{draft_id}/flywheel").status_code == 401
    assert client.get(f"/v1/clipbot/drafts/{draft_id}/flywheel").status_code == 401
    auth_hdr = {"Authorization": "Bearer flywheel-secret-tok"}

    # CSRF / Cross-Origin rejection (403)
    for csrf_hdr in (
        {**auth_hdr, "Origin": "https://evil.attacker"},
        {**auth_hdr, "Referer": "https://evil.attacker/pwn.html"},
        {**auth_hdr, "Sec-Fetch-Site": "cross-site"},
        {**auth_hdr, "Origin": "http://[::1"},
    ):
        assert client.post(f"/v1/clipbot/drafts/{draft_id}/flywheel", headers=csrf_hdr).status_code == 403

    # Invalid card format -> 422
    assert (
        client.post(
            f"/v1/clipbot/drafts/{draft_id}/flywheel",
            headers=auth_hdr,
            json={"formats": ["800x600"]},
        ).status_code
        == 422
    )

    # Generate full flywheel (1080x1350 + 1080x1920 + blog_draft.md)
    r_fw = client.post(
        f"/v1/clipbot/drafts/{draft_id}/flywheel",
        headers=auth_hdr,
        json={"formats": ["1080x1350", "1080x1920"]},
    )
    assert r_fw.status_code == 200, r_fw.text
    fw = r_fw.json()
    assert fw["status"] == "draft"
    assert fw["draft_only"] is True
    assert fw["auto_published"] is False
    assert fw["slide_count"] == 4
    assert len(fw["cards"]) == 8
    assert "status: draft" in fw["blog_markdown"]

    # GET /flywheel matches generated metadata & markdown
    r_get = client.get(f"/v1/clipbot/drafts/{draft_id}/flywheel", headers=auth_hdr)
    assert r_get.status_code == 200
    assert r_get.json()["blog_markdown"] == fw["blog_markdown"]

    # Stream PNG card and verify image/png + X-Content-Type-Options: nosniff + dimensions
    first_card = fw["cards"][0]
    assert client.get(first_card["url"]).status_code == 401
    r_card = client.get(first_card["url"], headers=auth_hdr)
    assert r_card.status_code == 200
    assert r_card.headers["content-type"].startswith("image/png")
    assert r_card.headers.get("x-content-type-options") == "nosniff"
    with Image.open(io.BytesIO(r_card.content)) as im:
        assert im.size == (1080, 1350)

    # Path traversal, hidden files, bad filenames, and symlink escapes on card endpoint
    assert client.get(f"/v1/clipbot/drafts/{draft_id}/flywheel/cards/..%2fclipbot.db", headers=auth_hdr).status_code == 403
    assert client.get(f"/v1/clipbot/drafts/{draft_id}/flywheel/cards/..%5cclipbot.db", headers=auth_hdr).status_code == 403
    assert client.get(f"/v1/clipbot/drafts/{draft_id}/flywheel/cards/..png", headers=auth_hdr).status_code == 403
    assert client.get(f"/v1/clipbot/drafts/{draft_id}/flywheel/cards/.hidden.png", headers=auth_hdr).status_code == 403
    assert client.get(f"/v1/clipbot/drafts/{draft_id}/flywheel/cards/blog_draft.md", headers=auth_hdr).status_code == 422
    assert client.get(f"/v1/clipbot/drafts/{draft_id}/flywheel/cards/card_1080x1350_99.png", headers=auth_hdr).status_code == 404

    flywheel_dir = api._output_dir() / "flywheel" / draft_id
    symlink_png = flywheel_dir / "card_1080x1350_88.png"
    symlink_png.symlink_to("/etc/passwd")
    assert (
        client.get(f"/v1/clipbot/drafts/{draft_id}/flywheel/cards/card_1080x1350_88.png", headers=auth_hdr).status_code
        == 403
    )
    symlink_png.unlink()

    # Trimming draft MUST clear stale flywheel_json in DB and clean stale flywheel disk files!
    r_trim = client.post(
        f"/v1/clipbot/drafts/{draft_id}/trim",
        headers=auth_hdr,
        json={"start_ms": 0, "end_ms": 14_200},
    )
    assert r_trim.status_code == 200, r_trim.text
    assert r_trim.json()["flywheel"] is None
    assert client.get(f"/v1/clipbot/drafts/{draft_id}/flywheel", headers=auth_hdr).status_code == 404
    assert not flywheel_dir.exists()

    # QA-failed draft MUST be refused with HTTP 409 Conflict
    pipe = api.get_pipeline()
    bad_qa_draft = _build_draft_from_sentences(
        [(0, "QA failed clip quote.")],
        draft_id="qa_failed_draft",
        qa_passed=False,
    )
    pipe.store.save_draft(bad_qa_draft)
    r_409 = client.post("/v1/clipbot/drafts/qa_failed_draft/flywheel", headers=auth_hdr)
    assert r_409.status_code == 409

    # Rejected draft MUST also be refused with HTTP 409 Conflict
    rejected_draft = _build_draft_from_sentences(
        [(0, "Rejected clip quote.")],
        draft_id="rejected_draft",
        status="rejected",
    )
    pipe.store.save_draft(rejected_draft)
    assert client.post("/v1/clipbot/drafts/rejected_draft/flywheel", headers=auth_hdr).status_code == 409


# ---------- 6. CLI, MCP & ACP Parity + Sanitized Errors ----------


def test_cli_mcp_and_acp_flywheel_parity_and_validation(tmp_path: Path) -> None:
    mp4, srt = _make_media_and_srt(tmp_path / "media")
    out_dir = tmp_path / "parity_out"
    pipe = ClipBotPipeline(out_dir)
    draft = pipe.run(
        PipelineRunRequest(source=str(mp4), srt_path=str(srt), min_seconds=20, max_seconds=28, max_clips=1)
    )[0]

    # 1. CLI subcommand `flywheel`
    proc = subprocess.run(
        [
            sys.executable,
            "clipbot_cli.py",
            "--output-dir",
            str(out_dir),
            "flywheel",
            draft.id,
            "--formats",
            "1080x1350",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    cli_bundle = json.loads(proc.stdout)
    assert cli_bundle["draft_id"] == draft.id
    assert cli_bundle["status"] == "draft"
    assert cli_bundle["formats"] == ["1080x1350"]
    assert len(cli_bundle["cards"]) == 4

    # CLI error sanitization & non-zero exit on traversal/missing draft
    assert clipbot_cli.main(["--output-dir", str(out_dir), "flywheel", "../escape"]) == 1
    assert clipbot_cli.main(["--output-dir", str(out_dir), "flywheel", "missing_draft"]) == 1

    # 2. MCP `generate_clipbot_flywheel`
    with patch.dict("os.environ", {"CLIPBOT_OUTPUT_DIR": str(out_dir)}):
        mcp_bundle = mcp_server.generate_clipbot_flywheel(draft.id, formats=["4:5", "9:16"])
        assert mcp_bundle["formats"] == ["1080x1350", "1080x1920"]
        assert len(mcp_bundle["cards"]) == 8
        assert mcp_bundle["auto_published"] is False

        with pytest.raises(PermissionError):
            mcp_server.generate_clipbot_flywheel("../bad")
        with pytest.raises(ValueError):
            mcp_server.generate_clipbot_flywheel(draft.id, formats=["123x456"])  # type: ignore[list-item]

        bad_draft = _build_draft_from_sentences([(0, "Failed QA.")], draft_id="mcp_qa_fail", qa_passed=False)
        ClipBotPipeline(out_dir).store.save_draft(bad_draft)
        with pytest.raises(FlywheelError):
            mcp_server.generate_clipbot_flywheel("mcp_qa_fail")

        # 3. ACP `mode: flywheel`
        parsed = acp_agent.parse_prompt(
            [acp.text_block(f"mode: flywheel\ndraft_id: {draft.id}\nformats: 1080x1920")]
        )
        assert parsed["mode"] == "flywheel"

        class _CaptureConn:
            def __init__(self) -> None:
                self.msgs: list[str] = []

            async def session_update(self, session_id, update, **kwargs):
                self.msgs.append(update.content.text)

        agent = acp_agent.ClipMachineAgent()
        conn = _CaptureConn()
        agent.on_connect(conn)  # type: ignore[arg-type]

        async def _run_acp() -> None:
            sess = await agent.new_session(cwd=str(REPO_ROOT))
            await agent.prompt(
                sess.sessionId,
                [acp.text_block(f"mode: flywheel\ndraft_id: {draft.id}\nformats: 1080x1920")],
            )
            await agent.prompt(
                sess.sessionId,
                [acp.text_block("mode: flywheel\ndraft_id: ../secret/draft")],
            )

        asyncio.run(_run_acp())
        assert any("Generated flywheel draft" in m for m in conn.msgs)
        assert any(m.startswith("error:") and "../secret" not in m for m in conn.msgs)


# ---------- 7. Dashboard HTML Flywheel UI & XSS Audit ----------


def test_dashboard_html_flywheel_controls_blob_hydration_and_xss_clean() -> None:
    client = TestClient(api.app)
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # Zero inline event handlers (`onclick=`, `onerror=`, `onload=`, etc.)
    assert re.search(r"\bon[a-z]+\s*=", html, re.IGNORECASE) is None
    assert 'data-action="flywheel"' in html
    assert "Generate Flywheel (Draft)" in html
    assert 'data-action="copy-flywheel-md"' in html
    assert "data-card-url" in html
    assert "apiFetch(cardUrl)" in html
    assert "URL.createObjectURL(blob)" in html
    assert 'data-role="flywheel-md"' in html

    # Verify no unescaped object field interpolations exist in template literals
    for unsafe_expr in (
        "${d.id}",
        "${d.title}",
        "${d.quote_text}",
        "${d.flywheel",
        "${fw.",
        "${c.",
        "${w.",
        "${mdText}",
        "${cardUrl}",
        "${fname}",
    ):
        assert unsafe_expr not in html
