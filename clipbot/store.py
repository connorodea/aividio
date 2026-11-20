"""SQLite-backed durable state store for Clip Bot runs, drafts, and 24/7 watchlists."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from .models import ClipDraftRecord, WatchlistRecord


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class ClipBotStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self):
        from contextlib import contextmanager

        @contextmanager
        def _ctx():
            with closing(sqlite3.connect(str(self.db_path))) as conn:
                conn.row_factory = sqlite3.Row
                with conn:
                    yield conn

        return _ctx()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS clip_drafts (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    source_title TEXT NOT NULL,
                    clip_index INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    title TEXT NOT NULL,
                    quote_text TEXT NOT NULL,
                    hashtags TEXT NOT NULL,
                    start_ms INTEGER NOT NULL,
                    end_ms INTEGER NOT NULL,
                    duration_ms INTEGER NOT NULL,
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
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_clip_drafts_status ON clip_drafts(status, created_at DESC);

                CREATE TABLE IF NOT EXISTS watchlists (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    feed_url TEXT NOT NULL,
                    interval_minutes INTEGER NOT NULL,
                    min_seconds INTEGER NOT NULL,
                    max_seconds INTEGER NOT NULL,
                    max_clips INTEGER NOT NULL,
                    asr_provider TEXT NOT NULL,
                    layout TEXT NOT NULL,
                    caption_style TEXT NOT NULL,
                    status TEXT NOT NULL,
                    seen_ids_json TEXT NOT NULL,
                    last_checked_at TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _row_to_draft(row: sqlite3.Row) -> ClipDraftRecord:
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
        )

    def save_draft(self, draft: ClipDraftRecord) -> ClipDraftRecord:
        now = _now_iso()
        draft.created_at = draft.created_at or now
        draft.updated_at = now
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO clip_drafts (
                    id, run_id, source, source_title, clip_index, status, title, quote_text, hashtags,
                    start_ms, end_ms, duration_ms, speakers_json, asr_provider, layout_used, caption_style,
                    virality_json, qa_json, mp4_path, srt_path, vtt_path, words_json, handoff_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    draft.created_at,
                    draft.updated_at,
                ),
            )
        return draft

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
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM clip_drafts {where} ORDER BY created_at DESC, clip_index ASC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_draft(r) for r in rows]

    @staticmethod
    def _row_to_watchlist(row: sqlite3.Row) -> WatchlistRecord:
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
            seen_ids=json.loads(row["seen_ids_json"]),
            last_checked_at=row["last_checked_at"],
            last_error=row["last_error"],
            created_at=row["created_at"],
        )

    def save_watchlist(self, wl: WatchlistRecord) -> WatchlistRecord:
        wl.created_at = wl.created_at or _now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO watchlists (
                    id, name, source_type, feed_url, interval_minutes, min_seconds, max_seconds, max_clips,
                    asr_provider, layout, caption_style, status, seen_ids_json, last_checked_at, last_error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    json.dumps(wl.seen_ids[-500:]),
                    wl.last_checked_at,
                    wl.last_error,
                    wl.created_at,
                ),
            )
        return wl

    def get_watchlist(self, watchlist_id: str) -> WatchlistRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM watchlists WHERE id = ?", (watchlist_id,)).fetchone()
            return self._row_to_watchlist(row) if row else None

    def list_watchlists(self) -> list[WatchlistRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM watchlists ORDER BY created_at DESC").fetchall()
            return [self._row_to_watchlist(r) for r in rows]

    def delete_watchlist(self, watchlist_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM watchlists WHERE id = ?", (watchlist_id,))
            return cur.rowcount > 0
