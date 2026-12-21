"""Restore regression tests use real SQLite snapshots and locally generated pixels."""

from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import unittest
import warnings
import zipfile
from functools import partial
from pathlib import Path
from unittest.mock import patch

from faceless_ig.analytics import init_analytics
from faceless_ig.backup_restore import BackupError, inspect_backup, restore_backup
from faceless_ig.funnel import init_funnel
from faceless_ig.operations import backup
from faceless_ig.store import Store, worker_lock
from PIL import Image


class BackupRestoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data = self.root / "original"
        self.store = Store(self.data / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.created = "2026-10-20T12:34:56.123456+00:00"
        self.updated = "2026-10-21T03:04:05.654321+00:00"
        for folder in ("media", "photos", "exports"):
            (self.data / folder).mkdir()
        self.post_ids = [f"{number:016x}" for number in range(1, 5)]
        self.first_id = self.post_ids[0]
        photo = self.data / "photos" / f"{self.first_id}.jpg"
        # fetch_photo accepts these bytes despite its historical .jpg suffix.
        Image.new("RGB", (64, 80), "#124578").save(photo, "PNG")
        self.photo = photo
        self.posts = []
        for number, state in enumerate(("ready", "publishing", "publish_unknown", "published_unresolved")):
            post_id = self.post_ids[number]
            media = self.data / "media" / f"{post_id}.jpg"
            Image.new("RGB", (108, 135), "#AABBCC").save(media, "JPEG")
            payload = {
                "draft": {
                    "headline": "A supported original headline",
                    "facts": [{"text": "Source-supported fact", "url": "https://source.example/fact"}],
                },
                "article": {
                    "url": "https://source.example/article",
                    "text": f"The literal path {self.data}/media is part of the source text.",
                },
                "offer": {
                    "id": "offer-one",
                    "url": "https://affiliate.example/?ref=preserve-exactly",
                    "disclosure": "Ad / affiliate link",
                },
                "photo": {
                    "path": str(photo),
                    "credit": "Illustrative licensed photo",
                    "source_url": "https://pexels.com/photo/source",
                },
                "layout": {
                    "path": str(media),
                    "background_path": str(photo),
                    "elements": [{"text": str(media), "box": [1, 2, 3, 4]}],
                },
            }
            post = {
                "id": post_id,
                "page_id": "page-one",
                "slot": f"2026-11-{number + 1:02d}T12:00:00+00:00",
                "source_url": f"https://source.example/{number}",
                "content_hash": f"content-{number}",
                "status": state,
                "payload": payload,
                "image_path": str(media),
                "caption": "An exact caption. Ad / affiliate link. " + post_id,
                "offer_id": "offer-one",
            }
            self.store.add(post)
            self.posts.append(copy.deepcopy(post))
        with self.store.db:
            self.store.db.execute(
                "UPDATE posts SET created_at=?,updated_at=?,container_id='container-123',media_id='media-456'",
                (self.created, self.updated),
            )
            self.store.db.execute(
                "INSERT INTO runtime_state(name,value,updated_at) VALUES(?,?,?)",
                ("account_binding:page-one", json.dumps({"id": "ig-123", "username": "bound_owner"}), self.updated),
            )
            self.store.db.execute(
                "INSERT INTO runtime_state(name,value,updated_at) VALUES(?,?,?)", ("paused:*", "false", self.updated)
            )
            self.store.db.execute(
                "INSERT INTO events(at,post_id,kind,detail) VALUES(?,?,?,?)",
                (self.created, self.first_id, "original_audit", '{"keep":"exact bytes"}'),
            )
            self.store.db.execute(
                "INSERT INTO job_state VALUES(?,?,?,?,?)",
                ("publish:page-one", 2, "2026-11-11T00:00:00+00:00", "TimeoutError", self.updated),
            )
            self.store.db.execute("INSERT INTO budgets VALUES(?,?,?)", ("2026-10-21", "global", 3))
            self.store.db.execute(
                "INSERT INTO commissions VALUES(?,?,?,?,?,?)",
                ("sale-1", self.first_id, 1234, "USD", "paid", self.created),
            )
            self.store.db.execute(
                "CREATE TABLE IF NOT EXISTS generation_checkpoints ("
                "page_id TEXT NOT NULL,slot TEXT NOT NULL,record TEXT NOT NULL,"
                "fingerprint TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,"
                "PRIMARY KEY(page_id,slot))"
            )
            record = {
                "article": copy.deepcopy(self.posts[0]["payload"]["article"]),
                "draft": {"headline": "Verified earlier"},
                "verdict": {"approved": True},
                "photo": {"path": str(photo)},
                "layout": {"path": self.posts[0]["image_path"]},
            }
            self.store.db.execute(
                "INSERT INTO generation_checkpoints VALUES(?,?,?,?,?,?)",
                (
                    "page-one",
                    "2026-12-01T12:00:00+00:00",
                    json.dumps(record),
                    "fingerprint-unchanged",
                    self.created,
                    self.updated,
                ),
            )
            self.store.db.execute("PRAGMA user_version=3")
        init_analytics(self.store)
        init_funnel(self.store)
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO media_metrics(post_id,media_id,observed_at,recorded_at,"
                "response_hash,metrics_json,unavailable_json) VALUES(?,?,?,?,?,?,?)",
                (
                    self.first_id,
                    "media-456",
                    self.created,
                    self.updated,
                    "observation-fingerprint",
                    '{"reach":0,"saved":null}',
                    '["saved"]',
                ),
            )
            self.store.db.execute("INSERT INTO funnel_state VALUES(1,1,?)", (self.updated,))
            self.store.db.execute("INSERT INTO funnel_periods VALUES(1,?,NULL)", (self.created,))
            self.store.db.execute(
                "INSERT INTO funnel_counts VALUES(?,?,?,?,?,?)",
                (1, self.first_id, "post_view", 0, self.created, self.updated),
            )
        (self.data / "exports" / f"{self.first_id}.json").write_text(
            json.dumps(self.posts[0], indent=2), encoding="utf-8"
        )
        (self.data / "exports" / f"{self.first_id}.txt").write_text(self.posts[0]["caption"], encoding="utf-8")
        (self.data / ".env").write_text("SENSITIVE_API_TOKEN=must-not-restore")
        (self.data / "config.json").write_text('{"secret":"must-not-restore"}')
        self.archive = self.root / "backup.zip"
        backup({"data_dir": str(self.data)}, self.archive)
        self.archive_hash = hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def rewrite(self, transform, name="changed.zip"):
        with zipfile.ZipFile(self.archive) as archive:
            payload = {entry.filename: archive.read(entry) for entry in archive.infolist()}
        transform(payload)
        destination = self.root / name
        with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
            for path, raw in payload.items():
                archive.writestr(path, raw)
        return destination

    @staticmethod
    def manifest_for(payload):
        manifest = json.loads(payload["backup-manifest.json"])
        manifest["files"] = [
            {"path": path, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
            for path, raw in payload.items()
            if path != "backup-manifest.json"
        ]
        payload["backup-manifest.json"] = json.dumps(manifest).encode()

    def edit_database(self, payload, sql, parameters=None):
        database = self.root / "edited.sqlite3"
        database.write_bytes(payload["state.sqlite3"])
        connection = sqlite3.connect(database)
        try:
            connection.execute("PRAGMA journal_mode=DELETE")
            if parameters is None:
                connection.executescript(sql)
            else:
                connection.execute(sql, parameters)
            connection.commit()
        finally:
            connection.close()
        payload["state.sqlite3"] = database.read_bytes()
        self.manifest_for(payload)
        database.unlink()

    def test_inspection_validates_real_snapshot_without_disclosing_content(self):
        result = inspect_backup(self.archive)
        self.assertTrue(result["valid"])
        self.assertEqual(result["schema_version"], 3)
        self.assertEqual(result["posts"], 4)
        self.assertEqual(result["post_statuses"]["publish_unknown"], 1)
        self.assertEqual(result["checkpoints"], 1)
        self.assertEqual(result["referenced_images"], 5)
        self.assertFalse(result["config_included"])
        encoded = json.dumps(result)
        for secret in ("bound_owner", "ig-123", "affiliate.example", "An exact caption", "must-not-restore"):
            self.assertNotIn(secret, encoded)
        self.assertEqual(result["archive_sha256"], self.archive_hash)
        self.assertEqual(hashlib.sha256(self.archive.read_bytes()).hexdigest(), self.archive_hash)

    def test_restore_preserves_queue_bindings_timestamps_and_content(self):
        destination = self.root / "restored"
        original_rows = [dict(row) for row in self.store.db.execute("SELECT * FROM posts ORDER BY id")]
        original_events = [tuple(row) for row in self.store.db.execute("SELECT * FROM events ORDER BY id")]
        original_checkpoint = dict(self.store.db.execute("SELECT * FROM generation_checkpoints").fetchone())
        result = restore_backup(self.archive, destination)
        self.assertTrue(result["globally_paused"])
        self.assertTrue(result["requires_config"])
        self.assertEqual(result["posts_rebased"], 4)
        self.assertEqual(result["checkpoint_records_rebased"], 1)
        self.assertEqual(result["exports_rebased"], 1)
        restored = sqlite3.connect(destination / "state.sqlite3")
        restored.row_factory = sqlite3.Row
        self.addCleanup(restored.close)
        for previous, row in zip(original_rows, restored.execute("SELECT * FROM posts ORDER BY id"), strict=True):
            current = dict(row)
            old_payload = json.loads(previous.pop("payload"))
            new_payload = json.loads(current.pop("payload"))
            previous.pop("image_path")
            self.assertEqual(current.pop("image_path"), str(destination / "media" / f"{current['id']}.jpg"))
            self.assertEqual(previous, current)
            for key in ("draft", "article", "offer"):
                self.assertEqual(old_payload[key], new_payload[key])
            self.assertEqual(old_payload["layout"]["elements"], new_payload["layout"]["elements"])
            self.assertEqual(new_payload["photo"]["path"], str(destination / "photos" / self.photo.name))
            self.assertEqual(new_payload["layout"]["path"], str(destination / "media" / f"{current['id']}.jpg"))
        binding = restored.execute(
            "SELECT value,updated_at FROM runtime_state WHERE name='account_binding:page-one'"
        ).fetchone()
        self.assertEqual(json.loads(binding["value"]), {"id": "ig-123", "username": "bound_owner"})
        self.assertEqual(binding["updated_at"], self.updated)
        paused = restored.execute("SELECT value,updated_at FROM runtime_state WHERE name='paused:*'").fetchone()
        self.assertTrue(json.loads(paused["value"]))
        self.assertEqual(paused["updated_at"], self.updated)
        for previous in original_events:
            self.assertEqual(
                tuple(restored.execute("SELECT * FROM events WHERE id=?", (previous[0],)).fetchone()), previous
            )
        self.assertEqual(restored.execute("SELECT count(*) FROM events WHERE kind='backup_restored'").fetchone()[0], 1)
        for query in (
            "SELECT * FROM commissions",
            "SELECT * FROM commission_metadata",
            "SELECT * FROM commission_history",
            "SELECT * FROM media_metrics",
            "SELECT * FROM budgets",
            "SELECT * FROM job_state",
            "SELECT * FROM funnel_state",
            "SELECT * FROM funnel_periods",
            "SELECT * FROM funnel_counts",
        ):
            self.assertEqual(
                [tuple(row) for row in restored.execute(query)],
                [tuple(row) for row in self.store.db.execute(query)],
                query,
            )
        checkpoint = dict(restored.execute("SELECT * FROM generation_checkpoints").fetchone())
        new_record = json.loads(checkpoint.pop("record"))
        previous_record = json.loads(original_checkpoint.pop("record"))
        self.assertEqual(checkpoint, original_checkpoint)
        self.assertEqual(new_record["article"], previous_record["article"])
        self.assertEqual(new_record["photo"]["path"], str(destination / "photos" / self.photo.name))
        self.assertEqual(restored.execute("PRAGMA user_version").fetchone()[0], 3)
        exported = json.loads((destination / "exports" / f"{self.first_id}.json").read_text())
        self.assertEqual(exported["image_path"], str(destination / "media" / f"{self.first_id}.jpg"))
        self.assertEqual(exported["caption"], self.posts[0]["caption"])
        self.assertEqual(
            (destination / "exports" / f"{self.first_id}.txt").read_bytes(),
            (self.data / "exports" / f"{self.first_id}.txt").read_bytes(),
        )
        self.assertEqual((destination / "photos" / self.photo.name).read_bytes(), self.photo.read_bytes())
        for name in ("config.json", ".env", "worker.lock", "backup-manifest.json"):
            self.assertFalse((destination / name).exists())
        self.assertEqual(stat.S_IMODE((destination / "state.sqlite3").stat().st_mode), 0o600)
        self.assertEqual(hashlib.sha256(self.archive.read_bytes()).hexdigest(), self.archive_hash)

    def test_existing_truly_empty_destination_is_supported(self):
        destination = self.root / "empty"
        destination.mkdir()
        self.assertTrue(restore_backup(self.archive, destination)["restored"])
        self.assertTrue((destination / "state.sqlite3").is_file())

    def test_hash_corruption_cleans_staging_and_does_not_install(self):
        def corrupt(payload):
            name = f"media/{self.first_id}.jpg"
            payload[name] = payload[name][:-1] + b"X"

        archive = self.rewrite(corrupt)
        destination = self.root / "restored"
        with self.assertRaisesRegex(BackupError, "checksum"):
            restore_backup(archive, destination)
        self.assertFalse(destination.exists())
        self.assertEqual(list(self.root.glob(".restored.restore-*/")), [])

    def test_complete_manifest_cannot_hide_missing_referenced_media(self):
        def remove(payload):
            del payload[f"media/{self.first_id}.jpg"]
            self.manifest_for(payload)

        with self.assertRaisesRegex(BackupError, "missing a referenced"):
            inspect_backup(self.rewrite(remove))

    def test_photo_reference_is_required_even_with_valid_rendered_jpegs(self):
        def remove(payload):
            del payload[f"photos/{self.first_id}.jpg"]
            self.manifest_for(payload)

        with self.assertRaisesRegex(BackupError, "missing a referenced"):
            inspect_backup(self.rewrite(remove))

    def test_every_archive_file_must_be_covered_once_by_manifest(self):
        for change in ("omit", "duplicate", "boolean_size"):
            with self.subTest(change=change):

                def corrupt(payload, change=change):
                    manifest = json.loads(payload["backup-manifest.json"])
                    if change == "omit":
                        manifest["files"].pop()
                    elif change == "duplicate":
                        manifest["files"].append(manifest["files"][0])
                    else:
                        manifest["files"][0]["bytes"] = True
                    payload["backup-manifest.json"] = json.dumps(manifest).encode()

                with self.assertRaises(BackupError):
                    inspect_backup(self.rewrite(corrupt))

    def test_unsafe_paths_and_unexpected_files_never_extract(self):
        for name in (
            "../escape.jpg",
            "media/../../escape.jpg",
            "/absolute.jpg",
            "media\\escape.jpg",
            "C:/escape.jpg",
            "media//escape.jpg",
            "media/./escape.jpg",
            ".env",
            "config.json",
            "credentials.json",
            "exports/config.json",
            "photos/key.pem",
            "state.sqlite3-wal",
        ):
            with self.subTest(name=name):

                def add(payload, name=name):
                    payload[name] = b"must-never-write"
                    self.manifest_for(payload)

                with self.assertRaises(BackupError):
                    restore_backup(self.rewrite(add), self.root / "destination")
                self.assertFalse((self.root / "escape.jpg").exists())
                self.assertFalse((self.root / "destination").exists())

    def test_duplicate_zip_entries_are_rejected(self):
        archive = self.rewrite(lambda _: None)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(archive, "a") as output:
                output.writestr("state.sqlite3", b"duplicate")
        with self.assertRaisesRegex(BackupError, "duplicate"):
            inspect_backup(archive)

    def test_zip_symlinks_are_rejected(self):
        archive = self.rewrite(lambda _: None)
        info = zipfile.ZipInfo("photos/link.jpg")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        with zipfile.ZipFile(archive, "a") as output:
            output.writestr(info, "/etc/passwd")
        with self.assertRaisesRegex(BackupError, "symlink"):
            inspect_backup(archive)

    def test_hash_valid_but_truncated_jpeg_is_rejected(self):
        def corrupt(payload):
            name = f"media/{self.first_id}.jpg"
            payload[name] = payload[name][:-150]
            self.manifest_for(payload)

        with self.assertRaisesRegex(BackupError, "image"):
            inspect_backup(self.rewrite(corrupt))

    def test_hash_valid_non_sqlite_database_is_rejected(self):
        def corrupt(payload):
            payload["state.sqlite3"] = b"not a SQLite database"
            self.manifest_for(payload)

        with self.assertRaisesRegex(BackupError, "SQLite"):
            inspect_backup(self.rewrite(corrupt))

    def test_future_schema_and_executable_schema_are_rejected(self):
        for sql in (
            "PRAGMA user_version=99;",
            "CREATE TRIGGER delete_history AFTER UPDATE ON posts BEGIN DELETE FROM events; END;",
            "CREATE VIEW external_data AS SELECT 1;",
            "DROP TABLE generation_checkpoints;",
        ):
            with self.subTest(sql=sql):
                with self.assertRaises(BackupError):
                    inspect_backup(self.rewrite(partial(self.edit_database, sql=sql)))

    def test_saved_paths_cannot_traverse_or_point_to_another_post_image(self):
        for value in ("../../etc/passwd", "/previous/media/0000000000000002.jpg"):
            with self.subTest(value=value):
                update = partial(
                    self.edit_database,
                    sql="UPDATE posts SET image_path=? WHERE id=?",
                    parameters=(value, self.first_id),
                )
                with self.assertRaises(BackupError):
                    inspect_backup(self.rewrite(update))

    def test_legacy_database_restores_paused_without_inventing_configuration(self):
        sql = "DROP TABLE generation_checkpoints; DROP TABLE runtime_state; PRAGMA user_version=0;"
        archive = self.rewrite(partial(self.edit_database, sql=sql))
        destination = self.root / "legacy"
        result = restore_backup(archive, destination)
        self.assertEqual(result["schema_version"], 0)
        connection = sqlite3.connect(destination / "state.sqlite3")
        try:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(
                connection.execute("SELECT value FROM runtime_state WHERE name='paused:*'").fetchone()[0], "true"
            )
        finally:
            connection.close()
        self.assertFalse((destination / "config.json").exists())

    def test_nonempty_file_and_symlink_destinations_are_rejected(self):
        destination = self.root / "occupied"
        destination.mkdir()
        sentinel = destination / "important.txt"
        sentinel.write_text("preserve me")
        with self.assertRaisesRegex(BackupError, "not empty"):
            restore_backup(self.archive, destination)
        self.assertEqual(sentinel.read_text(), "preserve me")
        with self.assertRaises(BackupError):
            restore_backup(self.archive, sentinel)
        linked = self.root / "linked"
        linked.symlink_to(destination, target_is_directory=True)
        with self.assertRaisesRegex(BackupError, "symlink"):
            restore_backup(self.archive, linked)

    def test_worker_lock_refuses_restore_without_changing_worker_data(self):
        destination = self.root / "worker-data"
        with worker_lock(destination):
            with self.assertRaisesRegex(BackupError, "worker locks"):
                restore_backup(self.archive, destination)
            self.assertEqual([path.name for path in destination.iterdir()], ["worker.lock"])

    def test_concurrent_restore_lock_refuses_second_owner(self):
        destination = self.root / "concurrent"
        lock = self.root / ".concurrent.restore.lock"
        with lock.open("a+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(BackupError, "Another restore"):
                restore_backup(self.archive, destination)
        self.assertFalse(destination.exists())
        self.assertTrue(lock.exists())

    def test_destination_becoming_nonempty_at_rename_is_not_overwritten(self):
        destination = self.root / "race"
        original_rename = os.rename

        def race(source, target):
            Path(target).mkdir()
            (Path(target) / "worker.lock").write_text("another owner")
            return original_rename(source, target)

        with patch("faceless_ig.backup_restore.os.rename", side_effect=race):
            with self.assertRaises(BackupError):
                restore_backup(self.archive, destination)
        self.assertEqual((destination / "worker.lock").read_text(), "another owner")
        self.assertFalse((destination / "state.sqlite3").exists())
        self.assertEqual(list(self.root.glob(".race.restore-*/")), [])

    def test_archive_limits_are_checked_before_extraction(self):
        for setting, maximum in (
            ("MAX_FILES", 1),
            ("MAX_ARCHIVE_BYTES", 100),
            ("MAX_TOTAL_BYTES", 100),
            ("MAX_DATABASE_BYTES", 100),
            ("MAX_FILE_BYTES", 100),
        ):
            with self.subTest(setting=setting), patch(f"faceless_ig.backup_restore.{setting}", maximum):
                with self.assertRaises(BackupError):
                    inspect_backup(self.archive)

    def test_failed_rebase_does_not_install_partial_data(self):
        destination = self.root / "rebase-error"
        destination.mkdir()
        with patch("faceless_ig.backup_restore._rebase_and_pause", side_effect=BackupError("Staged mutation failed")):
            with self.assertRaises(BackupError):
                restore_backup(self.archive, destination)
        self.assertEqual(list(destination.iterdir()), [])
        self.assertEqual(list(self.root.glob(".rebase-error.restore-*/")), [])
        self.assertEqual(hashlib.sha256(self.archive.read_bytes()).hexdigest(), self.archive_hash)


if __name__ == "__main__":
    unittest.main()
