"""Offline regressions for the final publication and retained-image boundaries."""

import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from faceless_ig.checkpoints import load_checkpoint, save_checkpoint
from faceless_ig.config import load_config
from faceless_ig.content import ContentError
from faceless_ig.engine import (
    GenerationDeferred, _publish_due, generate_for_slot, publish_one, recover_publication,
)
from faceless_ig.store import Store


class PublicationBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.now = datetime(2026, 10, 27, 12, tzinfo=timezone.utc)
        self.store._injected_clock = self.now
        self.page = {"id": "operator", "auto_publish": True, "instagram": {
            "account_id": "123", "expected_username": "operator_daily", "login_method": "facebook"}}
        self.cfg = {"publishing_enabled": True, "public_base_url": "https://example.com",
                    "max_publish_lateness_minutes": 120}
        self.post_id = "1234567890abcdef"
        self.store.add({"id": self.post_id, "page_id": "operator",
                        "slot": (self.now - timedelta(minutes=120) + timedelta(seconds=10)).isoformat(),
                        "source_url": "https://example.com/story", "content_hash": "original",
                        "status": "ready", "payload": {}, "image_path": "", "caption": "Original caption",
                        "offer_id": None})
        self.publisher = Mock()
        self.publisher.identity.return_value = {"id": "123", "username": "operator_daily"}
        self.publisher.quota.return_value = {"remaining": 5}
        self.publisher.create.return_value = "456"
        self.publisher.status.return_value = {"code": "FINISHED"}
        self.publisher.publish.return_value = "789"
        self.publisher.recent_media.return_value = []

    def publish(self):
        publish_one(self.cfg, self.page, self.store, self.store.get(self.post_id), self.publisher)

    def test_slow_preflight_cannot_publish_after_grace_deadline(self):
        def delayed_status(_):
            self.store._injected_clock = self.now + timedelta(seconds=11)
            return {"code": "FINISHED"}
        self.publisher.status.side_effect = delayed_status
        result = {"published": [], "errors": 0}
        with patch("faceless_ig.engine.publisher_for", return_value=self.publisher):
            _publish_due(self.cfg, {"operator": self.page}, self.store, result)
        self.publisher.publish.assert_not_called()
        post = self.store.get(self.post_id)
        self.assertEqual((post["status"], post["container_id"], post["media_id"]), ("missed", "456", None))
        self.assertEqual(result, {"published": [], "errors": 0})
        self.assertEqual(self.store.db.execute(
            "SELECT count(*) FROM events WHERE kind='publication_window_expired_before_write'"
        ).fetchone()[0], 1)

    def test_exact_grace_deadline_still_allows_publication(self):
        self.store._injected_clock = self.now + timedelta(seconds=10)
        self.publish()
        self.publisher.publish.assert_called_once_with("456")
        self.assertEqual(self.store.get(self.post_id)["status"], "published")

    def test_slow_intent_commit_cannot_cross_deadline_then_publish(self):
        update = self.store.update
        def delayed_update(post_id, **changes):
            update(post_id, **changes)
            if changes.get("status") == "publishing":
                self.store._injected_clock = self.now + timedelta(seconds=11)
        with patch.object(self.store, "update", side_effect=delayed_update):
            self.publish()
        self.publisher.publish.assert_not_called()
        self.assertEqual(self.store.get(self.post_id)["status"], "missed")
        self.assertFalse(self.store.unsettled("operator"))

    def test_pause_during_intent_commit_retains_unpublished_container(self):
        update = self.store.update
        def paused_update(post_id, **changes):
            update(post_id, **changes)
            if changes.get("status") == "publishing":
                self.store.set_state("paused:*", True)
        with patch.object(self.store, "update", side_effect=paused_update):
            self.publish()
        self.publisher.publish.assert_not_called()
        self.assertEqual(self.store.get(self.post_id)["status"], "container_ready")
        self.assertFalse(self.store.unsettled("operator"))
        self.store.set_state("paused:*", False)
        self.publish()
        self.publisher.create.assert_called_once()
        self.publisher.publish.assert_called_once_with("456")

    def test_request_sent_in_time_stays_uncertain_and_reconciles_after_expiry(self):
        def uncertain(_):
            self.store._injected_clock = self.now + timedelta(days=1)
            raise TimeoutError("response lost")
        self.publisher.publish.side_effect = uncertain
        self.publish()
        self.assertEqual(self.store.get(self.post_id)["status"], "publish_unknown")
        self.publisher.recent_media.return_value = [{"id": "789", "caption": "Original caption"}]
        recover_publication(self.store, self.store.get(self.post_id), self.publisher)
        self.assertEqual(self.store.get(self.post_id)["status"], "published")
        self.publisher.publish.assert_called_once_with("456")

    def test_remote_published_evidence_is_retained_after_deadline(self):
        self.store.update(self.post_id, status="container_ready", container_id="456")
        self.store._injected_clock = self.now + timedelta(days=1)
        self.publisher.status.return_value = {"code": "PUBLISHED"}
        self.publisher.recent_media.return_value = [{"id": "789", "caption": "Original caption"}]
        self.publish()
        self.assertEqual(self.store.get(self.post_id)["status"], "published")
        self.publisher.publish.assert_not_called()


class LegacyPhotoCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        raw = json.loads((Path(__file__).resolve().parents[1] / "config.example.json").read_text())
        raw["data_dir"] = str(self.root / "data")
        raw["images"] = {"provider": "pexels"}
        path = self.root / "config.json"
        path.write_text(json.dumps(raw))
        self.cfg = load_config(path)
        self.page = self.cfg["pages"][0]
        self.store = Store(Path(self.cfg["data_dir"]) / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.now = datetime.now(timezone.utc)
        self.store._injected_clock = self.now
        self.slot = (self.now + timedelta(hours=1)).isoformat()
        self.article = {"url": "https://github.blog/workflows", "title": "Reusable workflows",
                        "published_at": (self.now - timedelta(minutes=30)).isoformat(),
                        "text": "The software now supports reusable workflows."}
        self.draft = {"headline": "The software now supports", "highlight": "REUSABLE WORKFLOWS",
                      "caption": "The publisher says the software now supports reusable workflows.",
                      "category": "WORKFLOW NEWS", "tags": ["automation"], "image_query": "desk notebook",
                      "source_url": self.article["url"], "source_title": self.article["title"],
                      "claims": [{"claim": "Software supports reusable workflows",
                                  "evidence_quote": self.article["text"], "source_url": self.article["url"]}]}
        self.post_id = hashlib.sha256((self.page["id"] + self.slot + self.article["url"]).encode()).hexdigest()[:16]
        self.photo_path = Path(self.cfg["data_dir"]) / "photos" / f"{self.post_id}.jpg"
        self.photo_path.parent.mkdir(parents=True)
        corrupt = b"legacy response stored without decoding"
        self.photo_path.write_bytes(corrupt)
        self.record = {"stage": "verified", "article": self.article, "draft": self.draft,
                       "editorial": {}, "verification": {"approved": True, "reasons": []},
                       "asset_attempts": 1, "photo": {"path": str(self.photo_path)},
                       "photo_sha256": hashlib.sha256(corrupt).hexdigest()}
        save_checkpoint(self.store, self.cfg, self.page, self.slot, self.record, self.now)

    def photo(self, query, destination, key, seed=""):
        Image.new("RGB", (100, 100), (80, 110, 140)).save(destination, "JPEG")
        return {"path": str(destination), "source_url": "https://www.pexels.com/photo/test-1/",
                "credit": "Illustrative photo by Test on Pexels", "license_url": "https://www.pexels.com/license/"}

    def test_matching_corrupt_photo_is_refetched_without_repeating_verified_copy(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": "", "PEXELS_API_KEY": "photo-test"}), \
                patch("faceless_ig.engine.discover") as discovery, \
                patch("faceless_ig.engine.draft_article") as writer, \
                patch("faceless_ig.engine.verify_draft") as verifier, \
                patch("faceless_ig.engine.fetch_photo", side_effect=self.photo) as fetch:
            result = generate_for_slot(self.cfg, self.page, self.slot, self.store)
        self.assertEqual(result, self.post_id)
        fetch.assert_called_once()
        discovery.assert_not_called(); writer.assert_not_called(); verifier.assert_not_called()
        self.assertEqual(self.store.attempts(self.page["id"], self.slot), 0)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM budgets").fetchone()[0], 0)
        with Image.open(self.store.get(result)["image_path"]) as rendered:
            self.assertEqual(rendered.size, (1080, 1350))
        self.assertEqual(self.store.db.execute(
            "SELECT count(*) FROM events WHERE kind='cached_photo_rejected'"
        ).fetchone()[0], 1)

    def test_invalid_photo_metadata_is_cleared_even_when_fetch_is_deferred(self):
        with patch.dict("os.environ", {"PEXELS_API_KEY": ""}), \
                patch("faceless_ig.engine.fetch_photo") as fetch:
            with self.assertRaisesRegex(GenerationDeferred, "photo_api_key"):
                generate_for_slot(self.cfg, self.page, self.slot, self.store)
        fetch.assert_not_called()
        saved = load_checkpoint(self.store, self.cfg, self.page, self.slot, self.now)
        self.assertEqual((saved["stage"], saved["asset_attempts"]), ("verified", 1))
        self.assertNotIn("photo", saved)
        self.assertNotIn("photo_sha256", saved)
        self.assertFalse(self.photo_path.exists())

    def test_invalid_photo_does_not_reset_asset_attempt_limit(self):
        self.cfg["asset_attempts_per_slot"] = 1
        with patch.dict("os.environ", {"PEXELS_API_KEY": "photo-test"}), \
                patch("faceless_ig.engine.fetch_photo") as fetch:
            with self.assertRaisesRegex(GenerationDeferred, "asset_attempt_limit"):
                generate_for_slot(self.cfg, self.page, self.slot, self.store)
        fetch.assert_not_called()
        saved = load_checkpoint(self.store, self.cfg, self.page, self.slot, self.now)
        self.assertEqual(saved["asset_attempts"], 1)
        self.assertFalse(self.photo_path.exists())

    def test_graphic_fallback_after_corrupt_cache_keeps_backup_restorable(self):
        from faceless_ig.backup_restore import inspect_backup
        from faceless_ig.operations import backup
        self.cfg["images"]["allow_editorial_graphic_fallback"] = True
        with patch.dict("os.environ", {"OPENAI_API_KEY": "", "PEXELS_API_KEY": ""}), \
                patch("faceless_ig.engine.draft_article") as writer, \
                patch("faceless_ig.engine.fetch_photo") as fetch:
            result = generate_for_slot(self.cfg, self.page, self.slot, self.store)
        writer.assert_not_called(); fetch.assert_not_called()
        self.assertEqual(result, self.post_id)
        self.assertFalse(self.photo_path.exists())
        self.assertEqual(json.loads(self.store.get(result)["payload"])["photo"], {})
        archive = self.root / "after-fallback.zip"
        backup(self.cfg, archive)
        self.assertTrue(inspect_backup(archive)["valid"])

    def test_cleanup_failure_retains_checkpoint_reference_for_next_retry(self):
        self.cfg["images"]["allow_editorial_graphic_fallback"] = True
        with patch.dict("os.environ", {"PEXELS_API_KEY": ""}), \
                patch.object(Path, "unlink", side_effect=PermissionError("cleanup denied")), \
                patch("faceless_ig.engine.render_card") as render:
            with self.assertRaises(PermissionError):
                generate_for_slot(self.cfg, self.page, self.slot, self.store)
        render.assert_not_called()
        self.assertTrue(self.photo_path.exists())
        saved = load_checkpoint(self.store, self.cfg, self.page, self.slot, self.now)
        self.assertEqual(saved["photo"], self.record["photo"])
        self.assertEqual(saved["photo_sha256"], self.record["photo_sha256"])
        self.assertEqual((saved["stage"], saved["asset_attempts"]), ("verified", 1))

    def test_changed_cache_file_is_not_removed_after_validation(self):
        replacement = b"a different file installed during validation"
        def invalid_but_replaced(_):
            self.photo_path.write_bytes(replacement)
            raise ContentError("original image was invalid")
        with patch("faceless_ig.engine.validate_photo", side_effect=invalid_but_replaced), \
                patch("faceless_ig.engine.fetch_photo") as fetch:
            with self.assertRaisesRegex(GenerationDeferred, "cached_photo_changed"):
                generate_for_slot(self.cfg, self.page, self.slot, self.store)
        fetch.assert_not_called()
        self.assertEqual(self.photo_path.read_bytes(), replacement)

    def test_symlink_replacement_during_validation_is_not_removed(self):
        other = self.root / "unrelated.jpg"
        other.write_bytes(b"unrelated file")
        def invalid_but_linked(_):
            self.photo_path.unlink()
            self.photo_path.symlink_to(other)
            raise ContentError("original image was invalid")
        with patch("faceless_ig.engine.validate_photo", side_effect=invalid_but_linked), \
                patch("faceless_ig.engine.fetch_photo") as fetch:
            with self.assertRaisesRegex(GenerationDeferred, "cached_photo_changed"):
                generate_for_slot(self.cfg, self.page, self.slot, self.store)
        fetch.assert_not_called()
        self.assertTrue(self.photo_path.is_symlink())
        self.assertEqual(other.read_bytes(), b"unrelated file")


if __name__ == "__main__":
    unittest.main()
