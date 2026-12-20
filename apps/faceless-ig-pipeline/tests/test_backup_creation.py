"""A successful backup must be accepted by the restoration validator."""

import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from faceless_ig.backup_restore import BackupError, inspect_backup
from faceless_ig.operations import backup
from faceless_ig.store import Store


class BackupCreationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        self.config = {"data_dir": str(self.data)}
        self.store = Store(self.data / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.post_id = "1234567890abcdef"
        self.output = self.root / "backup.zip"
        for folder in ("media", "photos", "exports"):
            (self.data / folder).mkdir()

    def add_post(self, *, image_path="", payload=None):
        self.store.add({
            "id": self.post_id, "page_id": "test-page",
            "slot": "2026-10-27T12:00:00+00:00",
            "source_url": "https://example.com/source", "content_hash": "fixture",
            "status": "ready", "image_path": str(image_path), "caption": "Saved caption",
            "payload": payload or {}, "offer_id": None,
        })

    def assert_not_installed(self):
        self.assertFalse(self.output.exists())
        self.assertFalse(self.output.with_name(self.output.name + ".partial").exists())

    def test_missing_checkpoint_photo_rejects_backup_before_install(self):
        photo = self.data / "photos" / f"{self.post_id}.jpg"
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO generation_checkpoints VALUES(?,?,?,?,?,?)",
                ("test-page", "2026-10-27T12:00:00+00:00",
                 json.dumps({"stage": "verified", "photo": {"path": str(photo)}}),
                 "fixture", "2026-10-27T11:00:00+00:00", "2026-10-27T11:00:00+00:00"),
            )
        with self.assertRaisesRegex(BackupError, "missing a referenced"):
            backup(self.config, self.output)
        self.assert_not_installed()
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM generation_checkpoints").fetchone()[0], 1)

    def test_existing_but_corrupt_rendered_media_rejects_backup(self):
        image = self.data / "media" / f"{self.post_id}.jpg"
        image.write_bytes(b"corrupt image bytes")
        self.add_post(image_path=image)
        with self.assertRaisesRegex(BackupError, "damaged image"):
            backup(self.config, self.output)
        self.assert_not_installed()
        self.assertEqual(image.read_bytes(), b"corrupt image bytes")

    def test_invalid_managed_export_rejects_backup(self):
        self.add_post()
        (self.data / "exports" / f"{self.post_id}.json").write_text("{broken")
        with self.assertRaisesRegex(BackupError, "invalid JSON"):
            backup(self.config, self.output)
        self.assert_not_installed()

    def test_valid_snapshot_with_png_photo_passes_restore_validation(self):
        image = self.data / "media" / f"{self.post_id}.jpg"
        photo = self.data / "photos" / f"{self.post_id}.jpg"
        Image.new("RGB", (108, 135), "#224466").save(image, "JPEG")
        Image.new("RGB", (80, 100), "#112233").save(photo, "PNG")
        self.add_post(image_path=image, payload={"photo": {"path": str(photo)}})
        result = backup(self.config, self.output)
        self.assertTrue(result["restore_validation"])
        self.assertEqual(result["schema_version"], 3)
        inspected = inspect_backup(self.output)
        self.assertTrue(inspected["valid"])
        self.assertEqual(inspected["referenced_images"], 2)


if __name__ == "__main__":
    unittest.main()
