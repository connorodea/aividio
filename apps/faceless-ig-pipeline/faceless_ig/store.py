"""Durable SQLite queue and audit events. One worker process owns mutations."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=20)
        self.db.row_factory = sqlite3.Row
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > 3:
            self.db.close()
            raise ValueError("State was created by a newer application; use its matching version")
        self.db.executescript("""
            PRAGMA trusted_schema=OFF;
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS posts (
                id TEXT PRIMARY KEY, page_id TEXT NOT NULL,
                slot TEXT NOT NULL, source_url TEXT NOT NULL,
                content_hash TEXT NOT NULL, status TEXT NOT NULL,
                payload TEXT NOT NULL, image_path TEXT NOT NULL,
                caption TEXT NOT NULL, offer_id TEXT,
                container_id TEXT, media_id TEXT, permalink TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                UNIQUE(page_id, slot), UNIQUE(page_id, source_url),
                UNIQUE(page_id, content_hash)
            );
            CREATE TABLE IF NOT EXISTS slot_attempts (
                page_id TEXT NOT NULL, slot TEXT NOT NULL,
                count INTEGER NOT NULL, last_error TEXT,
                PRIMARY KEY(page_id, slot)
            );
            CREATE TABLE IF NOT EXISTS source_attempts (
                page_id TEXT NOT NULL, source_url TEXT NOT NULL,
                count INTEGER NOT NULL, terminal INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(page_id, source_url)
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, at TEXT NOT NULL,
                post_id TEXT, kind TEXT NOT NULL, detail TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS clicks (
                id INTEGER PRIMARY KEY, at TEXT NOT NULL,
                post_id TEXT NOT NULL, offer_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS commissions (
                external_id TEXT PRIMARY KEY, post_id TEXT NOT NULL,
                amount_cents INTEGER NOT NULL, currency TEXT NOT NULL,
                status TEXT NOT NULL, recorded_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS budgets (
                day TEXT NOT NULL, scope TEXT NOT NULL, attempts INTEGER NOT NULL,
                PRIMARY KEY(day,scope)
            );
            CREATE TABLE IF NOT EXISTS job_state (
                job_key TEXT PRIMARY KEY, failures INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT NOT NULL, last_error TEXT, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS runtime_state (
                name TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cache (
                cache_key TEXT PRIMARY KEY, payload TEXT NOT NULL, expires_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS generation_checkpoints (
                page_id TEXT NOT NULL, slot TEXT NOT NULL, record TEXT NOT NULL,
                fingerprint TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY(page_id,slot)
            );
            CREATE INDEX IF NOT EXISTS posts_page_status_slot ON posts(page_id,status,slot);
            CREATE INDEX IF NOT EXISTS clicks_post_at ON clicks(post_id,at);
            CREATE INDEX IF NOT EXISTS events_post_kind ON events(post_id,kind,id);
            PRAGMA user_version=3;
        """)

    def close(self):
        self.db.close()

    def event(self, kind: str, detail: dict, post_id: str | None = None):
        with self.db:
            self.db.execute("INSERT INTO events(at,post_id,kind,detail) VALUES(?,?,?,?)",
                            (utc_now(), post_id, kind, json.dumps(detail, ensure_ascii=False)))

    def attempts(self, page_id: str, slot: str) -> int:
        row = self.db.execute("SELECT count FROM slot_attempts WHERE page_id=? AND slot=?",
                              (page_id, slot)).fetchone()
        return row[0] if row else 0

    def attempt(self, page_id: str, slot: str):
        with self.db:
            self.db.execute("""INSERT INTO slot_attempts(page_id,slot,count) VALUES(?,?,1)
                ON CONFLICT(page_id,slot) DO UPDATE SET count=count+1""", (page_id, slot))

    def source_seen(self, page_id: str, url: str) -> bool:
        return bool(self.db.execute("SELECT 1 FROM posts WHERE page_id=? AND source_url=?",
                                    (page_id, url)).fetchone())

    def source_retryable(self, page_id: str, url: str) -> bool:
        if self.source_seen(page_id, url):
            return False
        row = self.db.execute("SELECT count,terminal FROM source_attempts WHERE page_id=? AND source_url=?",
                              (page_id, url)).fetchone()
        return row is None or (row["count"] < 2 and not row["terminal"])

    def attempt_source(self, page_id: str, url: str) -> bool:
        """Reserve at most two paid attempts per page/source before calling the LLM."""
        with self.db:
            cursor = self.db.execute("""INSERT INTO source_attempts(page_id,source_url,count,terminal,updated_at)
                VALUES(?,?,1,0,?) ON CONFLICT(page_id,source_url) DO UPDATE SET
                count=count+1,updated_at=excluded.updated_at
                WHERE source_attempts.count<2 AND source_attempts.terminal=0""", (page_id, url, utc_now()))
        return cursor.rowcount == 1

    def reject_source(self, page_id: str, url: str):
        with self.db:
            self.db.execute("""INSERT INTO source_attempts(page_id,source_url,count,terminal,updated_at)
                VALUES(?,?,0,1,?) ON CONFLICT(page_id,source_url) DO UPDATE SET
                terminal=1,updated_at=excluded.updated_at""", (page_id, url, utc_now()))

    def slot_exists(self, page_id: str, slot: str) -> bool:
        return bool(self.db.execute("SELECT 1 FROM posts WHERE page_id=? AND slot=?",
                                    (page_id, slot)).fetchone())

    def count_posts(self, page_id: str) -> int:
        return self.db.execute("SELECT count(*) FROM posts WHERE page_id=?", (page_id,)).fetchone()[0]

    def recent_offer_ids(self, page_id: str, *, before_slot: str, limit: int = 30) -> list[str]:
        """Bounded history of earlier same-page promotions, newest first.

        Include queued and possibly submitted promotions to avoid repeatedly
        choosing one offer while a page is drafting ahead of publication.
        Exclude missed or blocked posts that are known not to have published.
        """
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Offer history limit must be between 1 and 100")
        return [row[0] for row in self.db.execute("""SELECT offer_id FROM posts
            WHERE page_id=? AND slot<? AND offer_id IS NOT NULL
            AND status IN ('ready','container_ready','publishing',
                           'publish_unknown','published_unresolved','published')
            ORDER BY slot DESC,id DESC LIMIT ?""", (page_id, before_slot, limit))]

    def add(self, post: dict) -> bool:
        fields = ("id", "page_id", "slot", "source_url", "content_hash", "status",
                  "payload", "image_path", "caption", "offer_id")
        values = [json.dumps(post[f], ensure_ascii=False) if f == "payload" else post.get(f)
                  for f in fields]
        with self.db:
            cursor = self.db.execute(
                f"INSERT OR IGNORE INTO posts({','.join(fields)},created_at,updated_at) "
                f"VALUES({','.join('?' for _ in fields)},?,?)", (*values, utc_now(), utc_now()))
        return cursor.rowcount == 1

    def get(self, post_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        return dict(row) if row else None

    def rows(self, *, page_id: str | None = None, limit: int | None = None) -> list[dict]:
        query = "SELECT * FROM posts"
        args = []
        if page_id:
            query += " WHERE page_id=?"
            args.append(page_id)
        query += " ORDER BY slot DESC"
        if limit is not None:
            if type(limit) is not int or limit < 1:
                raise ValueError("Post limit must be a positive integer")
            query += " LIMIT ?"
            args.append(limit)
        return [dict(r) for r in self.db.execute(query, args)]

    def published_listing(self, enabled_page_ids: list[str], *, limit: int = 30) -> list[dict]:
        """Hydrate only visible, well-formed public cards, not the full queue.

        JSON validation happens before LIMIT so invalid historical payloads
        cannot displace valid cards. SQLite's JSON functions are required.
        """
        if type(limit) is not int or limit < 1:
            raise ValueError("Public listing limit must be a positive integer")
        if not enabled_page_ids:
            return []
        placeholders = ",".join("?" for _ in enabled_page_ids)
        query = f"""SELECT * FROM posts
            WHERE status='published' AND page_id IN ({placeholders})
            AND CASE WHEN json_valid(payload)
                THEN json_type(payload, '$.draft')='object' ELSE 0 END
            ORDER BY slot DESC, id DESC LIMIT ?"""
        return [dict(row) for row in self.db.execute(query, [*enabled_page_ids, limit])]

    def reserve_generation_budget(self, day: str, page_id: str, global_limit: int,
                                  page_limit: int) -> bool:
        """Reserve both scopes atomically before any paid generation call."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            scopes = (("global", global_limit), (f"page:{page_id}", page_limit))
            for scope, limit in scopes:
                row = self.db.execute("SELECT attempts FROM budgets WHERE day=? AND scope=?",
                                      (day, scope)).fetchone()
                if row and row[0] >= limit:
                    self.db.rollback()
                    return False
            for scope, _ in scopes:
                self.db.execute("""INSERT INTO budgets VALUES(?,?,1)
                    ON CONFLICT(day,scope) DO UPDATE SET attempts=attempts+1""", (day, scope))
            self.db.commit()
            return True
        except BaseException:
            self.db.rollback()
            raise

    def budget_usage(self, day: str) -> dict:
        return {r["scope"]: r["attempts"] for r in self.db.execute(
            "SELECT scope,attempts FROM budgets WHERE day=?", (day,))}

    def due(self, key: str, now: datetime) -> bool:
        row = self.db.execute("SELECT next_attempt_at FROM job_state WHERE job_key=?", (key,)).fetchone()
        return row is None or datetime.fromisoformat(row[0]) <= now

    def defer(self, key: str, now: datetime, seconds: int, *, reason: str = "deferred",
              failed: bool = False):
        next_at = (now + timedelta(seconds=seconds)).isoformat()
        with self.db:
            self.db.execute("""INSERT INTO job_state VALUES(?,?,?,?,?)
                ON CONFLICT(job_key) DO UPDATE SET failures=job_state.failures+?,
                next_attempt_at=excluded.next_attempt_at,last_error=excluded.last_error,
                updated_at=excluded.updated_at""",
                (key, int(failed), next_at, reason[:80], now.isoformat(), int(failed)))

    def fail(self, key: str, now: datetime, error_type: str, base_seconds: int = 300,
             max_seconds: int = 21600, retry_after: int | None = None) -> int:
        row = self.db.execute("SELECT failures FROM job_state WHERE job_key=?", (key,)).fetchone()
        failures = row[0] if row else 0
        delay = min(max_seconds, base_seconds * (2 ** min(failures, 12)))
        if isinstance(retry_after, (int, float)) and retry_after > 0:
            delay = max(delay, min(86400, int(retry_after)))
        self.defer(key, now, delay, reason=error_type, failed=True)
        return delay

    def clear_job(self, key: str):
        with self.db:
            self.db.execute("DELETE FROM job_state WHERE job_key=?", (key,))

    def state(self, name: str, default=None):
        row = self.db.execute("SELECT value FROM runtime_state WHERE name=?", (name,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_state(self, name: str, value, now: datetime | None = None):
        with self.db:
            self.db.execute("""INSERT INTO runtime_state VALUES(?,?,?) ON CONFLICT(name)
                DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                (name, json.dumps(value, ensure_ascii=False), (now.isoformat() if now else utc_now())))

    def cache_get(self, key: str, now: datetime):
        row = self.db.execute("SELECT payload,expires_at FROM cache WHERE cache_key=?", (key,)).fetchone()
        if row and datetime.fromisoformat(row["expires_at"]) > now:
            return json.loads(row["payload"])
        return None

    def cache_set(self, key: str, payload, now: datetime, ttl_seconds: int):
        with self.db:
            self.db.execute("""INSERT INTO cache VALUES(?,?,?) ON CONFLICT(cache_key)
                DO UPDATE SET payload=excluded.payload,expires_at=excluded.expires_at""",
                (key, json.dumps(payload, ensure_ascii=False),
                 (now + timedelta(seconds=ttl_seconds)).isoformat()))

    def queued(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM posts WHERE status IN ('ready','container_ready') ORDER BY slot")]

    def recovery_batch(self, page_ids: list[str], now: datetime, *, limit: int = 6,
                       after_id: str | None = None) -> list[dict]:
        """Cycle through currently due uncertain outcomes with bounded DB hydration.

        Cursor is a stable post ID, not a row offset; newly inserted rows and
        removed/reconciled posts therefore cannot cause permanent skips.
        """
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("Recovery batch limit must be between 1 and 50")
        if not page_ids:
            return []
        marks = ",".join("?" for _ in page_ids)
        base = f"""FROM posts AS p LEFT JOIN job_state AS j
            ON j.job_key='recovery:' || p.id
            WHERE p.page_id IN ({marks})
              AND p.status IN ('publishing','publish_unknown','published_unresolved')
              AND (j.next_attempt_at IS NULL OR j.next_attempt_at<=?)"""
        args = [*page_ids, now.isoformat()]

        def fetch(bound: str, count: int) -> list[dict]:
            clause = f" AND p.id {bound} ?" if bound else ""
            values = [*args, after_id] if bound else args
            return [dict(r) for r in self.db.execute(
                f"SELECT p.* {base}{clause} ORDER BY p.id LIMIT ?", [*values, count])]

        if not isinstance(after_id, str):
            return fetch("", limit)
        rows = fetch(">", limit)
        if len(rows) < limit:
            rows += fetch("<=", limit - len(rows))
        return rows

    def publish_batch(self, page_ids: list[str], now: datetime, oldest: datetime,
                      *, limit: int = 6, after: dict | None = None,
                      exclude_ids: set[str] | None = None) -> list[dict]:
        """Only currently due in-window jobs, with rotating (slot,id) cursor."""
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("Publishing batch limit must be between 1 and 50")
        if not page_ids:
            return []
        marks = ",".join("?" for _ in page_ids)
        base = f"""FROM posts AS p LEFT JOIN job_state AS j
            ON j.job_key='publish:' || p.id
            WHERE p.page_id IN ({marks}) AND p.status IN ('ready','container_ready')
              AND p.slot>=? AND p.slot<=?
              AND (j.next_attempt_at IS NULL OR j.next_attempt_at<=?)"""
        args = [*page_ids, oldest.isoformat(), now.isoformat(), now.isoformat()]
        if exclude_ids:
            # At most one tick's bounded work can be excluded; this keeps the
            # second due pass from reprocessing a stuck post already visited.
            if len(exclude_ids) > 50:
                raise ValueError("Publishing exclusions exceed one tick's work cap")
            base += f" AND p.id NOT IN ({','.join('?' for _ in exclude_ids)})"
            args.extend(sorted(exclude_ids))
        if (not isinstance(after, dict) or not isinstance(after.get('slot'), str)
                or not isinstance(after.get('id'), str)):
            after = None

        def fetch(afterward: bool | None, count: int) -> list[dict]:
            clause = ""
            values = list(args)
            if afterward is not None:
                operator = ">" if afterward else "<"
                tie_operator = ">" if afterward else "<="
                clause = f" AND (p.slot {operator} ? OR (p.slot=? AND p.id {tie_operator} ?))"
                values.extend([after['slot'], after['slot'], after['id']])
            return [dict(r) for r in self.db.execute(
                f"SELECT p.* {base}{clause} ORDER BY p.slot,p.id LIMIT ?", [*values, count])]

        if after is None:
            return fetch(None, limit)
        rows = fetch(True, limit)
        if len(rows) < limit:
            rows += fetch(False, limit - len(rows))
        return rows

    def expired_batch(self, page_ids: list[str], oldest: datetime,
                      *, limit: int = 100) -> list[dict]:
        """Bounded maintenance of definitely missed, never-submitted posts."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Expiration batch limit must be between 1 and 1000")
        if not page_ids:
            return []
        marks = ",".join("?" for _ in page_ids)
        return [dict(r) for r in self.db.execute(f"""SELECT * FROM posts
            WHERE page_id IN ({marks}) AND status IN ('ready','container_ready')
              AND slot<? ORDER BY slot,id LIMIT ?""", [*page_ids, oldest.isoformat(), limit])]

    def update(self, post_id: str, **changes):
        allowed = {"status", "container_id", "media_id", "permalink"}
        if not changes or set(changes) - allowed:
            raise ValueError("Unsupported queue update")
        changes["updated_at"] = utc_now()
        with self.db:
            self.db.execute(f"UPDATE posts SET {','.join(k+'=?' for k in changes)} WHERE id=?",
                            (*changes.values(), post_id))

    def recovery_rows(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM posts WHERE status IN ('publishing','publish_unknown','container_ready','published_unresolved')")]

    def unsettled(self, page_id: str) -> bool:
        return bool(self.db.execute("SELECT 1 FROM posts WHERE page_id=? AND status IN "
                                    "('publishing','publish_unknown')", (page_id,)).fetchone())


@contextmanager
def worker_lock(data_dir: Path):
    """Linux/macOS process lock; OS releases it after a crash."""
    import fcntl
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / "worker.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another worker already owns this data directory") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
