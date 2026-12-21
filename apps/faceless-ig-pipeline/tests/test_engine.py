import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from faceless_ig.engine import future_slots, publish_one, recover_publication
from faceless_ig.store import Store


class FakePublisher:
    def __init__(self, uncertain=False):
        self.writes = 0
        self.uncertain = uncertain
        self.code = "FINISHED"
        self.media = []

    def identity(self):
        return {"id": "123", "username": "operator_daily"}

    def quota(self):
        return {"remaining": 5}

    def create(self, *args, **kwargs):
        return "456"

    def status(self, container):
        return {"code": self.code}

    def publish(self, container):
        self.writes += 1
        if self.uncertain:
            raise TimeoutError("uncertain")
        return "789"

    def recent_media(self):
        return self.media


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "state.sqlite3")
        self.post = {
            "id": "abcdef1234567890",
            "page_id": "operator-daily",
            "slot": "2026-10-27T17:30:00+00:00",
            "source_url": "https://example.com/story",
            "content_hash": "a",
            "status": "ready",
            "payload": {},
            "image_path": "x.jpg",
            "caption": "Original caption",
            "offer_id": None,
        }
        self.store.add(self.post)
        self.config = {"publishing_enabled": True, "public_base_url": "https://media.example.com"}
        self.page = {
            "id": "operator-daily",
            "auto_publish": True,
            "instagram": {"expected_username": "operator_daily", "login_method": "facebook", "account_id": "123"},
        }

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_uncertain_publish_is_not_repeated(self):
        self.store._injected_clock = datetime.fromisoformat(self.post["slot"])
        publisher = FakePublisher(uncertain=True)
        publish_one(self.config, self.page, self.store, self.store.get(self.post["id"]), publisher)
        self.assertEqual(self.store.get(self.post["id"])["status"], "publish_unknown")
        publish_one(self.config, self.page, self.store, self.store.get(self.post["id"]), publisher)
        self.assertEqual(publisher.writes, 1)

    def test_reconcile_exact_caption_after_uncertain_write(self):
        publisher = FakePublisher()
        self.store.update(self.post["id"], status="publish_unknown", container_id="456")
        publisher.media = [{"id": "789", "caption": "Original caption", "permalink": "https://instagram.com/p/test"}]
        recover_publication(self.store, self.store.get(self.post["id"]), publisher)
        self.assertEqual(self.store.get(self.post["id"])["status"], "published")
        self.assertEqual(publisher.writes, 0)

    def test_disabled_means_no_external_write(self):
        publisher = FakePublisher()
        self.config["publishing_enabled"] = False
        publish_one(self.config, self.page, self.store, self.store.get(self.post["id"]), publisher)
        self.assertEqual(publisher.writes, 0)

    def test_source_and_slot_deduplication(self):
        self.assertFalse(self.store.add(self.post))
        post = dict(self.post, id="1111111111111111", slot="2026-10-28T17:30:00+00:00")
        self.assertFalse(self.store.add(post))

    def test_spring_forward_nonexistent_time_is_skipped(self):
        page = {"timezone": "America/Denver", "slots": ["02:30", "11:30"]}
        slots = future_slots(page, datetime(2026, 3, 8, 7, tzinfo=UTC))
        self.assertEqual(slots, ["2026-03-08T17:30:00+00:00"])

    def test_fall_back_slot_happens_once(self):
        page = {"timezone": "America/Denver", "slots": ["01:30"]}
        slots = future_slots(page, datetime(2026, 11, 1, 6, tzinfo=UTC))
        self.assertEqual(slots, ["2026-11-01T07:30:00+00:00"])


if __name__ == "__main__":
    unittest.main()
