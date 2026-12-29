"""Operator controls, verified reconciliation and consistent local backups."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .engine import check_media_owner, check_publisher_identity, generation_readiness, publisher_for
from .checkpoints import checkpoint_status
from .backup_restore import inspect_backup
from .store import Store, worker_lock


def status(config: dict, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    store = Store(Path(config["data_dir"]) / "state.sqlite3")
    try:
        heartbeat = store.state("heartbeat")
        age = None
        if heartbeat:
            age = max(0, int((now - datetime.fromisoformat(heartbeat["at"])).total_seconds()))
        day = now.astimezone(ZoneInfo(config.get("budget_timezone", "America/Denver"))).date().isoformat()
        return {
            "worker_alive": age is not None and age <= config.get("heartbeat_stale_seconds", 1800),
            "heartbeat_age_seconds": age, "last_tick": heartbeat,
            "paused": store.state("paused:*", False),
            "paused_pages": [p["id"] for p in config["pages"] if store.state("paused:" + p["id"], False)],
            "missing_generation_configuration": generation_readiness(config),
            "publishing_enabled": config.get("publishing_enabled", False),
            "daily_budget": {"day": day, "timezone": config.get("budget_timezone", "America/Denver"),
                             "global_limit": config.get("daily_generation_attempts", 12),
                             "used": store.budget_usage(day)},
            "queue": [dict(r) for r in store.db.execute(
                "SELECT page_id,status,count(*) AS posts FROM posts GROUP BY page_id,status")],
            "generation_checkpoints": checkpoint_status(store),
            "asset_attempts_per_slot": config.get("asset_attempts_per_slot", 3),
            "retry_jobs": [dict(r) for r in store.db.execute(
                "SELECT * FROM job_state WHERE failures>0 ORDER BY updated_at DESC LIMIT 20")],
        }
    finally:
        store.close()


def set_paused(config: dict, paused: bool, page_id: str | None = None) -> dict:
    if page_id is not None and page_id not in {p["id"] for p in config["pages"]}:
        raise ValueError("Unknown page ID")
    store = Store(Path(config["data_dir"]) / "state.sqlite3")
    try:
        store.set_state("paused:" + (page_id or "*"), paused)
        store.event("operator_pause" if paused else "operator_resume", {"page_id": page_id})
        return {"paused": paused, "scope": page_id or "all", "effective": "Before the next stage; an in-flight request may already complete"}
    finally:
        store.close()


def reconcile(config: dict, post_id: str, media_id: str) -> dict:
    """Read the exact remote media; only bind matching account + full caption."""
    with worker_lock(Path(config["data_dir"])):
        return _reconcile_locked(config, post_id, media_id)


def _reconcile_locked(config: dict, post_id: str, media_id: str) -> dict:
    store = Store(Path(config["data_dir"]) / "state.sqlite3")
    try:
        post = store.get(post_id)
        if not post or post["status"] not in {"publish_unknown", "publishing", "published_unresolved", "published"}:
            raise ValueError("Only a published or uncertain publication can be reconciled")
        if post.get("media_id") and post["media_id"] != media_id:
            raise ValueError("Post is already bound to a different media ID")
        page = next((p for p in config["pages"] if p["id"] == post["page_id"]), None)
        if page is None:
            raise ValueError("The post's page is absent from current configuration")
        publisher = publisher_for(config, page)
        identity = check_publisher_identity(page, publisher, store)
        media = publisher.media_details(media_id)
        if media.get("caption") != post["caption"] or media.get("id") != media_id:
            raise ValueError("Remote media does not exactly match this post's saved caption/reference")
        check_media_owner(identity, media)
        store.update(post_id, status="published", media_id=media_id, permalink=media.get("permalink"))
        store.clear_job("recovery:" + post_id)
        store.event("operator_verified_reconciliation", {"media_id": media_id}, post_id)
        return {"post_id": post_id, "status": "published", "media_id": media_id,
                "permalink": media.get("permalink"), "new_publication_performed": False}
    finally:
        store.close()


def retry_blocked(config: dict, post_id: str) -> dict:
    """Release a definitively blocked, unpublished item after configuration repair."""
    with worker_lock(Path(config["data_dir"])):
        return _retry_blocked_locked(config, post_id)


def _retry_blocked_locked(config: dict, post_id: str) -> dict:
    store = Store(Path(config["data_dir"]) / "state.sqlite3")
    try:
        post = store.get(post_id)
        if not post or post["status"] != "blocked" or post.get("media_id"):
            raise ValueError("Only definitively blocked, unpublished posts may be retried")
        oldest = datetime.now(timezone.utc) - timedelta(minutes=config.get("max_publish_lateness_minutes", 120))
        if datetime.fromisoformat(post["slot"]) < oldest:
            raise ValueError("The publication grace window has expired; this post will not be replayed")
        # Rebuild a non-published container. All live identity/offer checks run again.
        store.update(post_id, status="ready", container_id=None)
        store.clear_job("publish:" + post_id)
        store.event("operator_retry_blocked", {}, post_id)
        return {"post_id": post_id, "status": "ready"}
    finally:
        store.close()


def backup(config: dict, output: Path) -> dict:
    """Create a snapshot that passes the same full checks required for restoration."""
    data = Path(config["data_dir"])
    output = output.resolve()
    if output.exists():
        raise ValueError("Backup destination exists; choose a new filename")
    output.parent.mkdir(parents=True, exist_ok=True)
    database = data / "state.sqlite3"
    if not database.is_file():
        raise ValueError("No state database exists yet")
    manifest = {"created_at": datetime.now(timezone.utc).isoformat(), "files": [],
                "excludes": ["environment variables", ".env", "API tokens", "configuration",
                             "partial writes and files outside managed artifact names"]}
    # The worker must be stopped for a consistent DB/media set. SQLite's backup API
    # also captures concurrent lightweight click inserts coherently at its snapshot.
    with worker_lock(data), tempfile.TemporaryDirectory() as temporary:
        snapshot = Path(temporary) / "state.sqlite3"
        source = sqlite3.connect(str(database))
        target = sqlite3.connect(str(snapshot))
        try:
            source.backup(target)
            check = target.execute("PRAGMA integrity_check").fetchone()[0]
            if check != "ok":
                raise ValueError("Database integrity check failed")
            required = [r[0] for r in target.execute("SELECT id FROM posts WHERE image_path<>''")]
        finally:
            source.close()
            target.close()
        missing = [pid for pid in required if not (data / "media" / f"{pid}.jpg").is_file()]
        if missing:
            raise ValueError(f"Backup aborted: {len(missing)} referenced media files are missing")
        files = [(snapshot, "state.sqlite3")]
        for folder in ("media", "exports", "photos"):
            directory = data / folder
            if directory.is_dir() and not directory.is_symlink():
                pattern = r"[a-f0-9]{16}\.(?:json|txt)" if folder == "exports" else r"[a-f0-9]{16}\.jpg"
                files.extend((p, str(p.relative_to(data))) for p in sorted(directory.iterdir())
                             if p.is_file() and not p.is_symlink() and re.fullmatch(pattern, p.name))
        temporary_output = output.with_name(output.name + ".partial")
        try:
            with zipfile.ZipFile(temporary_output, "w", zipfile.ZIP_DEFLATED) as archive:
                for file, name in files:
                    raw = file.read_bytes()
                    archive.writestr(name, raw)
                    manifest["files"].append({"path": name, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
                archive.writestr("backup-manifest.json", json.dumps(manifest, indent=2))
            # SQLite integrity and file existence alone cannot establish that a
            # backup can be restored. Validate source-photo references, exports,
            # archive limits and decoded image data before installing the result.
            inspected = inspect_backup(temporary_output)
            temporary_output.chmod(0o600)
            os.replace(temporary_output, output)
        finally:
            temporary_output.unlink(missing_ok=True)
    return {"path": str(output), "files": len(files), "integrity": "ok",
            "restore_validation": inspected["valid"], "schema_version": inspected["schema_version"]}
