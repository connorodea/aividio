"""SQLite-backed durable state store for Clip Bot runs, drafts, and 24/7 watchlists."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .cards import FlywheelError
from .handoff import HandoffError
from .models import ClipDraftRecord, WatchlistRecord

SCHEMA_VERSION = 2

_WATCHLISTS_DDL = """
CREATE TABLE {table_name} (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    source_type TEXT NOT NULL CHECK (source_type IN ('youtube_channel', 'podcast_rss', 'playlist')),
    feed_url TEXT NOT NULL,
    interval_minutes INTEGER NOT NULL CHECK (interval_minutes > 0),
    min_seconds INTEGER NOT NULL,
    max_seconds INTEGER NOT NULL,
    max_clips INTEGER NOT NULL CHECK (max_clips >= 1),
    asr_provider TEXT NOT NULL,
    layout TEXT NOT NULL,
    caption_style TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'paused')),
    seen_ids_json TEXT NOT NULL,
    last_checked_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    poll_locked_until TEXT,
    poll_lock_owner TEXT,
    CHECK (min_seconds >= 5 AND max_seconds <= 300 AND min_seconds <= max_seconds)
)
"""

_CLIP_DRAFTS_DDL = """
CREATE TABLE {table_name} (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    source TEXT NOT NULL,
    source_title TEXT NOT NULL,
    clip_index INTEGER NOT NULL CHECK (clip_index >= 1),
    status TEXT NOT NULL CHECK (status IN ('draft', 'approved', 'rejected', 'handed_off')),
    title TEXT NOT NULL,
    quote_text TEXT NOT NULL,
    hashtags TEXT NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL CHECK (duration_ms > 0),
    speakers_json TEXT NOT NULL,
    asr_provider TEXT NOT NULL,
    layout_used TEXT NOT NULL,
    caption_style TEXT NOT NULL,
    virality_json TEXT NOT NULL,
    qa_json TEXT NOT NULL,
    mp4_path TEXT NOT NULL,
    srt_path TEXT NOT NULL,
    vtt_path TEXT NOT NULL,
    words_json TEXT NOT NULL,
    handoff_json TEXT,
    flywheel_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    watchlist_id TEXT REFERENCES watchlists(id) ON DELETE SET NULL,
    CHECK (start_ms >= 0 AND start_ms < end_ms)
)
"""

_SEEN_ITEMS_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS watchlist_seen_items (
        watchlist_id TEXT NOT NULL REFERENCES watchlists(id) ON DELETE CASCADE,
        item_id TEXT NOT NULL,
        seen_at TEXT NOT NULL,
        PRIMARY KEY (watchlist_id, item_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_watchlist_seen_at ON watchlist_seen_items(watchlist_id, seen_at);",
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class ClipBotStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self, *, write: bool = False):
        @contextmanager
        def _ctx():
            with closing(
                sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
            ) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=5000;")
                conn.execute("PRAGMA foreign_keys=ON;")
                if write:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        yield conn
                        if conn.in_transaction:
                            conn.execute("COMMIT;")
                    except Exception:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK;")
                        raise
                else:
                    yield conn

        return _ctx()

    def _init_schema(self) -> None:
        with closing(
            sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        ) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")

            conn.execute("BEGIN IMMEDIATE;")
            try:
                version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                if version < SCHEMA_VERSION:
                    existing = {
                        r["name"]
                        for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    if "watchlists" not in existing and "clip_drafts" not in existing:
                        conn.execute(_WATCHLISTS_DDL.format(table_name="watchlists"))
                        conn.execute(_CLIP_DRAFTS_DDL.format(table_name="clip_drafts"))
                        for stmt in _SEEN_ITEMS_STATEMENTS:
                            conn.execute(stmt)
                    elif version == 1 and "watchlists" in existing and "clip_drafts" in existing:
                        draft_cols = {
                            r["name"]
                            for r in conn.execute("PRAGMA table_info(clip_drafts)").fetchall()
                        }
                        if "flywheel_json" not in draft_cols:
                            conn.execute("ALTER TABLE clip_drafts ADD COLUMN flywheel_json TEXT;")
                        for stmt in _SEEN_ITEMS_STATEMENTS:
                            conn.execute(stmt)
                        conn.execute("PRAGMA foreign_keys=ON;")
                        fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
                        if fk_issues:
                            raise RuntimeError("foreign key check failed after v1->v2 schema migration")
                    else:
                        conn.execute("PRAGMA foreign_keys=OFF;")

                        seen_backfill: list[tuple[str, str, str]] = []
                        if "watchlists" in existing:
                            wl_cols = {
                                r["name"]
                                for r in conn.execute("PRAGMA table_info(watchlists)").fetchall()
                            }
                            conn.execute(_WATCHLISTS_DDL.format(table_name="watchlists_new"))
                            old_wls = conn.execute("SELECT * FROM watchlists").fetchall()
                            now_str = _now_iso()
                            for row in old_wls:
                                row_d = dict(row)
                                min_s = max(5, min(300, int(row_d["min_seconds"])))
                                max_s = max(min_s, min(300, int(row_d["max_seconds"])))
                                interval_m = max(1, int(row_d["interval_minutes"]))
                                max_c = max(1, int(row_d["max_clips"]))
                                st = row_d["source_type"] if row_d["source_type"] in ("youtube_channel", "podcast_rss", "playlist") else "podcast_rss"
                                status_v = row_d["status"] if row_d["status"] in ("active", "paused") else "active"
                                conn.execute(
                                    """
                                    INSERT INTO watchlists_new (
                                        id, name, source_type, feed_url, interval_minutes, min_seconds, max_seconds,
                                        max_clips, asr_provider, layout, caption_style, status, seen_ids_json,
                                        last_checked_at, last_error, created_at, poll_locked_until, poll_lock_owner
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (
                                        row_d["id"],
                                        row_d["name"],
                                        st,
                                        row_d["feed_url"],
                                        interval_m,
                                        min_s,
                                        max_s,
                                        max_c,
                                        row_d["asr_provider"],
                                        row_d["layout"],
                                        row_d["caption_style"],
                                        status_v,
                                        "[]",
                                        row_d["last_checked_at"],
                                        row_d["last_error"],
                                        row_d["created_at"],
                                        row_d.get("poll_locked_until") if "poll_locked_until" in wl_cols else None,
                                        row_d.get("poll_lock_owner") if "poll_lock_owner" in wl_cols else None,
                                    ),
                                )
                                try:
                                    seen_raw = json.loads(row_d.get("seen_ids_json") or "[]")
                                    if isinstance(seen_raw, list):
                                        for item_id in seen_raw:
                                            if item_id:
                                                seen_backfill.append((row_d["id"], str(item_id), now_str))
                                except ValueError:
                                    pass
                            conn.execute("DROP TABLE watchlists;")
                            conn.execute("ALTER TABLE watchlists_new RENAME TO watchlists;")
                        else:
                            conn.execute(_WATCHLISTS_DDL.format(table_name="watchlists"))

                        for stmt in _SEEN_ITEMS_STATEMENTS:
                            conn.execute(stmt)
                        if seen_backfill:
                            conn.executemany(
                                "INSERT OR IGNORE INTO watchlist_seen_items (watchlist_id, item_id, seen_at) VALUES (?, ?, ?)",
                                seen_backfill,
                            )

                        if "clip_drafts" in existing:
                            draft_cols = {
                                r["name"]
                                for r in conn.execute("PRAGMA table_info(clip_drafts)").fetchall()
                            }
                            valid_wls = {
                                r["id"]
                                for r in conn.execute("SELECT id FROM watchlists").fetchall()
                            }
                            conn.execute(_CLIP_DRAFTS_DDL.format(table_name="clip_drafts_new"))
                            old_drafts = conn.execute("SELECT * FROM clip_drafts").fetchall()
                            for row in old_drafts:
                                row_d = dict(row)
                                wl_id = row_d.get("watchlist_id") if "watchlist_id" in draft_cols else None
                                if wl_id not in valid_wls:
                                    wl_id = None
                                s_ms = max(0, int(row_d["start_ms"]))
                                e_ms = max(s_ms + 1, int(row_d["end_ms"]))
                                d_ms = max(1, int(row_d["duration_ms"]))
                                c_idx = max(1, int(row_d["clip_index"]))
                                d_status = row_d["status"] if row_d["status"] in ("draft", "approved", "rejected", "handed_off") else "draft"
                                conn.execute(
                                    """
                                    INSERT INTO clip_drafts_new (
                                        id, run_id, source, source_title, clip_index, status, title, quote_text, hashtags,
                                        start_ms, end_ms, duration_ms, speakers_json, asr_provider, layout_used, caption_style,
                                        virality_json, qa_json, mp4_path, srt_path, vtt_path, words_json, handoff_json,
                                        flywheel_json, created_at, updated_at, watchlist_id
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (
                                        row_d["id"],
                                        row_d["run_id"],
                                        row_d["source"],
                                        row_d["source_title"],
                                        c_idx,
                                        d_status,
                                        row_d["title"],
                                        row_d["quote_text"],
                                        row_d["hashtags"],
                                        s_ms,
                                        e_ms,
                                        d_ms,
                                        row_d["speakers_json"],
                                        row_d["asr_provider"],
                                        row_d["layout_used"],
                                        row_d["caption_style"],
                                        row_d["virality_json"],
                                        row_d["qa_json"],
                                        row_d["mp4_path"],
                                        row_d["srt_path"],
                                        row_d["vtt_path"],
                                        row_d["words_json"],
                                        row_d["handoff_json"],
                                        row_d.get("flywheel_json") if "flywheel_json" in draft_cols else None,
                                        row_d["created_at"],
                                        row_d["updated_at"],
                                        wl_id,
                                    ),
                                )
                            conn.execute("DROP TABLE clip_drafts;")
                            conn.execute("ALTER TABLE clip_drafts_new RENAME TO clip_drafts;")
                        else:
                            conn.execute(_CLIP_DRAFTS_DDL.format(table_name="clip_drafts"))

                        conn.execute("PRAGMA foreign_keys=ON;")
                        fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
                        if fk_issues:
                            raise RuntimeError("foreign key check failed after schema migration")

                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS ix_clip_drafts_status ON clip_drafts(status, created_at DESC);"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS ix_clip_drafts_watchlist ON clip_drafts(watchlist_id, created_at DESC);"
                    )
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")

                if conn.in_transaction:
                    conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    @staticmethod
    def _row_to_draft(row: sqlite3.Row) -> ClipDraftRecord:
        keys = row.keys()
        return ClipDraftRecord(
            id=row["id"],
            run_id=row["run_id"],
            source=row["source"],
            source_title=row["source_title"],
            clip_index=row["clip_index"],
            status=row["status"],
            title=row["title"],
            quote_text=row["quote_text"],
            hashtags=row["hashtags"],
            start_ms=row["start_ms"],
            end_ms=row["end_ms"],
            duration_ms=row["duration_ms"],
            speakers=json.loads(row["speakers_json"]),
            asr_provider=row["asr_provider"],
            layout_used=row["layout_used"],
            caption_style=row["caption_style"],
            virality=json.loads(row["virality_json"]),
            qa=json.loads(row["qa_json"]),
            mp4_path=row["mp4_path"],
            srt_path=row["srt_path"],
            vtt_path=row["vtt_path"],
            words=json.loads(row["words_json"]),
            handoff=json.loads(row["handoff_json"]) if row["handoff_json"] else None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            watchlist_id=row["watchlist_id"] if "watchlist_id" in keys else None,
            flywheel=json.loads(row["flywheel_json"]) if ("flywheel_json" in keys and row["flywheel_json"]) else None,
        )

    def save_draft(self, draft: ClipDraftRecord) -> ClipDraftRecord:
        now = _now_iso()
        draft.created_at = draft.created_at or now
        draft.updated_at = now
        with self._connect(write=True) as conn:
            if draft.watchlist_id is not None:
                wl_exists = conn.execute(
                    "SELECT 1 FROM watchlists WHERE id = ?",
                    (draft.watchlist_id,),
                ).fetchone()
                if wl_exists is None:
                    draft.watchlist_id = None
            conn.execute(
                """
                INSERT INTO clip_drafts (
                    id, run_id, source, source_title, clip_index, status, title, quote_text, hashtags,
                    start_ms, end_ms, duration_ms, speakers_json, asr_provider, layout_used, caption_style,
                    virality_json, qa_json, mp4_path, srt_path, vtt_path, words_json, handoff_json,
                    flywheel_json, created_at, updated_at, watchlist_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    run_id = excluded.run_id,
                    source = excluded.source,
                    source_title = excluded.source_title,
                    clip_index = excluded.clip_index,
                    status = excluded.status,
                    title = excluded.title,
                    quote_text = excluded.quote_text,
                    hashtags = excluded.hashtags,
                    start_ms = excluded.start_ms,
                    end_ms = excluded.end_ms,
                    duration_ms = excluded.duration_ms,
                    speakers_json = excluded.speakers_json,
                    asr_provider = excluded.asr_provider,
                    layout_used = excluded.layout_used,
                    caption_style = excluded.caption_style,
                    virality_json = excluded.virality_json,
                    qa_json = excluded.qa_json,
                    mp4_path = excluded.mp4_path,
                    srt_path = excluded.srt_path,
                    vtt_path = excluded.vtt_path,
                    words_json = excluded.words_json,
                    handoff_json = excluded.handoff_json,
                    flywheel_json = excluded.flywheel_json,
                    updated_at = excluded.updated_at,
                    watchlist_id = excluded.watchlist_id
                """,
                (
                    draft.id,
                    draft.run_id,
                    draft.source,
                    draft.source_title,
                    draft.clip_index,
                    draft.status,
                    draft.title,
                    draft.quote_text,
                    draft.hashtags,
                    draft.start_ms,
                    draft.end_ms,
                    draft.duration_ms,
                    json.dumps(draft.speakers),
                    draft.asr_provider,
                    draft.layout_used,
                    draft.caption_style,
                    json.dumps(draft.virality),
                    json.dumps(draft.qa),
                    draft.mp4_path,
                    draft.srt_path,
                    draft.vtt_path,
                    json.dumps(draft.words),
                    json.dumps(draft.handoff) if draft.handoff else None,
                    json.dumps(draft.flywheel) if draft.flywheel else None,
                    draft.created_at,
                    draft.updated_at,
                    draft.watchlist_id,
                ),
            )
        return draft

    def review_draft_atomic(self, draft_id: str, decision: str, title: str | None = None) -> ClipDraftRecord:
        if decision not in ("approved", "rejected", "draft"):
            raise ValueError("decision must be 'approved', 'rejected', or 'draft'")
        now = _now_iso()
        with self._connect(write=True) as conn:
            row = conn.execute("SELECT * FROM clip_drafts WHERE id = ?", (draft_id,)).fetchone()
            if row is None:
                raise KeyError(f"draft {draft_id} not found")
            if decision == "approved":
                qa = json.loads(row["qa_json"])
                if not bool(qa.get("passed")):
                    raise ValueError("cannot approve draft that failed QA guardrails")
            new_title = title.strip()[:200] if (title and title.strip()) else row["title"]
            if decision in ("draft", "rejected"):
                conn.execute(
                    "UPDATE clip_drafts SET status = ?, title = ?, handoff_json = NULL, updated_at = ? WHERE id = ?",
                    (decision, new_title, now, draft_id),
                )
            else:
                conn.execute(
                    "UPDATE clip_drafts SET status = ?, title = ?, updated_at = ? WHERE id = ?",
                    (decision, new_title, now, draft_id),
                )
            updated = conn.execute("SELECT * FROM clip_drafts WHERE id = ?", (draft_id,)).fetchone()
            assert updated is not None
            return self._row_to_draft(updated)

    def update_trimmed_draft_atomic(self, draft: ClipDraftRecord) -> ClipDraftRecord:
        now = _now_iso()
        draft.status = "draft"
        draft.handoff = None
        draft.flywheel = None
        draft.updated_at = now
        with self._connect(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE clip_drafts SET
                    title = ?,
                    quote_text = ?,
                    hashtags = ?,
                    start_ms = ?,
                    end_ms = ?,
                    duration_ms = ?,
                    speakers_json = ?,
                    layout_used = ?,
                    caption_style = ?,
                    virality_json = ?,
                    qa_json = ?,
                    words_json = ?,
                    status = 'draft',
                    handoff_json = NULL,
                    flywheel_json = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    draft.title,
                    draft.quote_text,
                    draft.hashtags,
                    draft.start_ms,
                    draft.end_ms,
                    draft.duration_ms,
                    json.dumps(draft.speakers),
                    draft.layout_used,
                    draft.caption_style,
                    json.dumps(draft.virality),
                    json.dumps(draft.qa),
                    json.dumps(draft.words),
                    draft.updated_at,
                    draft.id,
                ),
            )
            if cur.rowcount == 0:
                raise KeyError(f"draft {draft.id} not found")
            row = conn.execute("SELECT * FROM clip_drafts WHERE id = ?", (draft.id,)).fetchone()
            assert row is not None
            return self._row_to_draft(row)

    def update_flywheel_atomic(
        self,
        draft_id: str,
        flywheel_dict: dict,
        *,
        expected_words_json: str | None = None,
    ) -> ClipDraftRecord:
        now = _now_iso()
        with self._connect(write=True) as conn:
            row = conn.execute("SELECT * FROM clip_drafts WHERE id = ?", (draft_id,)).fetchone()
            if row is None:
                raise KeyError(f"draft {draft_id} not found")
            if row["status"] == "rejected":
                raise FlywheelError(
                    f"clip {draft_id} is rejected; cannot generate flywheel",
                    status_code=409,
                )
            qa = json.loads(row["qa_json"])
            if not bool(qa.get("passed")):
                raise FlywheelError(
                    f"clip {draft_id} failed QA guardrails; cannot generate flywheel",
                    status_code=409,
                )
            if expected_words_json is not None and row["words_json"] != expected_words_json:
                raise FlywheelError(
                    f"clip {draft_id} words changed concurrently during flywheel generation; retry",
                    status_code=409,
                )
            conn.execute(
                "UPDATE clip_drafts SET flywheel_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(flywheel_dict), now, draft_id),
            )
            updated = conn.execute("SELECT * FROM clip_drafts WHERE id = ?", (draft_id,)).fetchone()
            assert updated is not None
            return self._row_to_draft(updated)

    def update_handoff_atomic(self, draft_id: str, receipt_dict: dict) -> ClipDraftRecord:
        now = _now_iso()
        with self._connect(write=True) as conn:
            row = conn.execute("SELECT * FROM clip_drafts WHERE id = ?", (draft_id,)).fetchone()
            if row is None:
                raise KeyError(f"draft {draft_id} not found")
            if row["status"] not in ("approved", "handed_off"):
                raise HandoffError(
                    f"clip {draft_id} is {row['status']!r}; approve the draft before handoff",
                    status_code=409,
                )
            qa = json.loads(row["qa_json"])
            if not bool(qa.get("passed")):
                raise HandoffError(f"clip {draft_id} failed QA guardrails; cannot hand off", status_code=409)
            conn.execute(
                "UPDATE clip_drafts SET status = 'handed_off', handoff_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(receipt_dict), now, draft_id),
            )
            updated = conn.execute("SELECT * FROM clip_drafts WHERE id = ?", (draft_id,)).fetchone()
            assert updated is not None
            return self._row_to_draft(updated)

    def get_draft(self, draft_id: str) -> ClipDraftRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM clip_drafts WHERE id = ?", (draft_id,)).fetchone()
            return self._row_to_draft(row) if row else None

    def list_drafts(self, status: str | None = None, run_id: str | None = None, limit: int = 50) -> list[ClipDraftRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if run_id:
            clauses.append("run_id = ?")
            params.append(run_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        safe_limit = max(1, min(500, int(limit)))
        params.append(safe_limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM clip_drafts {where} ORDER BY created_at DESC, clip_index ASC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_draft(r) for r in rows]

    @staticmethod
    def _fetch_seen_ids(conn: sqlite3.Connection, watchlist_id: str) -> list[str]:
        rows = conn.execute(
            "SELECT item_id FROM watchlist_seen_items WHERE watchlist_id = ? ORDER BY rowid ASC",
            (watchlist_id,),
        ).fetchall()
        return [str(r["item_id"]) for r in rows]

    def _row_to_watchlist(self, conn: sqlite3.Connection, row: sqlite3.Row) -> WatchlistRecord:
        seen = self._fetch_seen_ids(conn, row["id"])
        if not seen and row["seen_ids_json"]:
            try:
                legacy = json.loads(row["seen_ids_json"])
                if isinstance(legacy, list):
                    seen = [str(x) for x in legacy if x]
            except ValueError:
                pass
        return WatchlistRecord(
            id=row["id"],
            name=row["name"],
            source_type=row["source_type"],
            feed_url=row["feed_url"],
            interval_minutes=row["interval_minutes"],
            min_seconds=row["min_seconds"],
            max_seconds=row["max_seconds"],
            max_clips=row["max_clips"],
            asr_provider=row["asr_provider"],
            layout=row["layout"],
            caption_style=row["caption_style"],
            status=row["status"],
            seen_ids=seen,
            last_checked_at=row["last_checked_at"],
            last_error=row["last_error"],
            created_at=row["created_at"],
        )

    def save_watchlist(self, wl: WatchlistRecord) -> WatchlistRecord:
        now = _now_iso()
        wl.created_at = wl.created_at or now
        with self._connect(write=True) as conn:
            conn.execute(
                """
                INSERT INTO watchlists (
                    id, name, source_type, feed_url, interval_minutes, min_seconds, max_seconds, max_clips,
                    asr_provider, layout, caption_style, status, seen_ids_json, last_checked_at, last_error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    source_type = excluded.source_type,
                    feed_url = excluded.feed_url,
                    interval_minutes = excluded.interval_minutes,
                    min_seconds = excluded.min_seconds,
                    max_seconds = excluded.max_seconds,
                    max_clips = excluded.max_clips,
                    asr_provider = excluded.asr_provider,
                    layout = excluded.layout,
                    caption_style = excluded.caption_style,
                    status = excluded.status,
                    last_checked_at = excluded.last_checked_at,
                    last_error = excluded.last_error
                """,
                (
                    wl.id,
                    wl.name,
                    wl.source_type,
                    wl.feed_url,
                    wl.interval_minutes,
                    wl.min_seconds,
                    wl.max_seconds,
                    wl.max_clips,
                    wl.asr_provider,
                    wl.layout,
                    wl.caption_style,
                    wl.status,
                    "[]",
                    wl.last_checked_at,
                    wl.last_error,
                    wl.created_at,
                ),
            )
            if wl.seen_ids:
                conn.executemany(
                    "INSERT OR IGNORE INTO watchlist_seen_items (watchlist_id, item_id, seen_at) VALUES (?, ?, ?)",
                    [(wl.id, str(item_id), now) for item_id in wl.seen_ids if item_id],
                )
        return wl

    def mark_watchlist_item_seen(self, watchlist_id: str, item_id: str) -> None:
        with self._connect(write=True) as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO watchlist_seen_items (watchlist_id, item_id, seen_at)
                SELECT ?, ?, ?
                WHERE EXISTS (SELECT 1 FROM watchlists WHERE id = ?)
                """,
                (watchlist_id, item_id, _now_iso(), watchlist_id),
            )

    def is_watchlist_item_seen(self, watchlist_id: str, item_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM watchlist_seen_items WHERE watchlist_id = ? AND item_id = ? LIMIT 1",
                (watchlist_id, item_id),
            ).fetchone()
            return row is not None

    def try_claim_watchlist_poll(
        self, watchlist_id: str, owner_id: str, ttl_seconds: int = 600
    ) -> WatchlistRecord | None:
        now = datetime.now(UTC)
        now_iso = now.isoformat()
        until_iso = (now + timedelta(seconds=max(10, ttl_seconds))).isoformat()
        with self._connect(write=True) as conn:
            exists = conn.execute("SELECT 1 FROM watchlists WHERE id = ?", (watchlist_id,)).fetchone()
            if exists is None:
                raise KeyError(f"watchlist {watchlist_id} not found")
            cur = conn.execute(
                """
                UPDATE watchlists
                SET poll_locked_until = ?, poll_lock_owner = ?
                WHERE id = ? AND (poll_locked_until IS NULL OR poll_locked_until <= ?)
                """,
                (until_iso, owner_id, watchlist_id, now_iso),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM watchlists WHERE id = ?", (watchlist_id,)).fetchone()
            assert row is not None
            return self._row_to_watchlist(conn, row)

    def release_watchlist_poll(
        self,
        watchlist_id: str,
        owner_id: str,
        *,
        last_checked_at: str,
        last_error: str | None,
    ) -> None:
        with self._connect(write=True) as conn:
            conn.execute(
                """
                UPDATE watchlists
                SET poll_locked_until = NULL,
                    poll_lock_owner = NULL,
                    last_checked_at = ?,
                    last_error = ?
                WHERE id = ? AND (poll_lock_owner = ? OR poll_lock_owner IS NULL)
                """,
                (last_checked_at, last_error, watchlist_id, owner_id),
            )

    def get_watchlist(self, watchlist_id: str) -> WatchlistRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM watchlists WHERE id = ?", (watchlist_id,)).fetchone()
            return self._row_to_watchlist(conn, row) if row else None

    def list_watchlists(self) -> list[WatchlistRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM watchlists ORDER BY created_at DESC").fetchall()
            return [self._row_to_watchlist(conn, r) for r in rows]

    def delete_watchlist(self, watchlist_id: str) -> bool:
        with self._connect(write=True) as conn:
            cur = conn.execute("DELETE FROM watchlists WHERE id = ?", (watchlist_id,))
            return cur.rowcount > 0
