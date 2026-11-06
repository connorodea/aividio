"""lanes-mcp's own state (spec 4.2): adapter handles, spend ledger, needs_connor queue.
Rows are never deleted."""

from __future__ import annotations

import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

from lanes_mcp.adapters.base import Handle

SCHEMA = """
create table if not exists handles (
  lane_id text not null, task_id text not null, runtime text not null, host text,
  ref text not null, attempt integer not null, started_at real not null, active integer not null default 1,
  log_path text
);
create table if not exists spend (
  lane_id text not null, runtime text not null, usd real not null, ts real not null
);
create table if not exists brain_usage (
  total_usd real not null, ts real not null
);
create table if not exists needs_connor (
  id integer primary key autoincrement, lane_id text, question text not null, exact_command text,
  created_at real not null, resolved_at real
);
"""


class Store:
    def __init__(self, path: Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        # mcp 2.x runs sync tools in worker threads; server._safe serializes the calls.
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=wal")
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("pragma table_info(needs_connor)")}
        if "notified_at" not in cols:
            with self.db:
                self.db.execute("alter table needs_connor add column notified_at real")
        if "log_path" not in {r[1] for r in self.db.execute("pragma table_info(handles)")}:
            with self.db:
                self.db.execute("alter table handles add column log_path text")

    def record_start(self, lane_id: str, task_id: str, h: Handle) -> None:
        with self.db:
            self.db.execute("update handles set active=0 where lane_id=?", (lane_id,))
            self.db.execute(
                "insert into handles (lane_id, task_id, runtime, host, ref, attempt, started_at, log_path)"
                " values (?,?,?,?,?,?,?,?)",
                (lane_id, task_id, h.runtime, h.host, h.ref, h.attempt, h.started_at, h.log_path),
            )

    def active_handle(self, lane_id: str) -> tuple[str, Handle] | None:
        row = self.db.execute(
            "select * from handles where lane_id=? and active=1 order by rowid desc limit 1", (lane_id,)
        ).fetchone()
        if row is None:
            return None
        return row["task_id"], Handle(
            row["runtime"], row["host"], row["ref"], row["attempt"], row["started_at"], row["log_path"]
        )

    def close_handle(self, lane_id: str) -> None:
        with self.db:
            self.db.execute("update handles set active=0 where lane_id=?", (lane_id,))

    def attempts(self, lane_id: str) -> int:
        return self.db.execute("select count(*) from handles where lane_id=?", (lane_id,)).fetchone()[0]

    def task_id(self, lane_id: str) -> str | None:
        row = self.db.execute(
            "select task_id from handles where lane_id=? order by rowid desc limit 1", (lane_id,)
        ).fetchone()
        return row[0] if row else None

    def add_spend(self, lane_id: str, runtime: str, usd: float, ts: float | None = None) -> None:
        with self.db:
            self.db.execute("insert into spend values (?,?,?,?)", (lane_id, runtime, usd, ts or time.time()))

    def month_to_date(
        self, *, runtime: str | None = None, lane_id: str | None = None, now: datetime | None = None
    ) -> float:
        now = now or datetime.now(UTC)
        start = datetime(now.year, now.month, 1, tzinfo=UTC).timestamp()
        sql, args = "select coalesce(sum(usd),0) from spend where ts>=?", [start]
        if runtime:
            sql, args = sql + " and runtime=?", [*args, runtime]
        if lane_id:
            sql, args = sql + " and lane_id=?", [*args, lane_id]
        return float(self.db.execute(sql, args).fetchone()[0])

    def brain_reading(self, total_usd: float, ts: float | None = None) -> float:
        """Store a cumulative usage reading; the rise since the last one is this tick's brain spend.
        First reading or a drop (new key) is a baseline: 0."""
        row = self.db.execute("select total_usd from brain_usage order by rowid desc limit 1").fetchone()
        cost = total_usd - row[0] if row and total_usd >= row[0] else 0.0
        ts = ts or time.time()
        with self.db:
            self.db.execute("insert into brain_usage values (?,?)", (total_usd, ts))
            if cost > 0:
                self.db.execute("insert into spend values (?,?,?,?)", ("_brain", "brain", cost, ts))
        return cost

    def needs_connor_add(self, question: str, exact_command: str | None, lane_id: str | None = None) -> int:
        with self.db:
            cur = self.db.execute(
                "insert into needs_connor (lane_id, question, exact_command, created_at) values (?,?,?,?)",
                (lane_id, question, exact_command, time.time()),
            )
        return int(cur.lastrowid)

    def needs_connor_list(self) -> list[dict]:
        rows = self.db.execute("select * from needs_connor where resolved_at is null order by id").fetchall()
        return [dict(r) for r in rows]

    def needs_connor_resolve(self, item_id: int) -> None:
        with self.db:
            self.db.execute("update needs_connor set resolved_at=? where id=?", (time.time(), item_id))

    def needs_connor_unnotified(self) -> list[dict]:
        rows = self.db.execute(
            "select * from needs_connor where resolved_at is null and notified_at is null order by id"
        ).fetchall()
        return [dict(r) for r in rows]

    def needs_connor_mark_notified(self, ids: list[int]) -> None:
        with self.db:
            self.db.executemany(
                "update needs_connor set notified_at=? where id=?", [(time.time(), i) for i in ids]
            )
