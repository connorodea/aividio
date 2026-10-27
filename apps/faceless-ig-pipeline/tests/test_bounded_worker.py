"""Bounded backlog processing must not postpone worker heartbeats indefinitely."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from faceless_ig.config import ConfigError, load_config
from faceless_ig.engine import tick
from faceless_ig.store import Store


class BoundedWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state.sqlite3"
        self.now = datetime(2026, 10, 27, 12, 0, tzinfo=timezone.utc)
        self.config = {
            "data_dir": self.temp.name,
            "publishing_enabled": True,
            "public_base_url": "https://cdn.example.org",
            "reconcile_interval_minutes": 15,
            "max_publish_lateness_minutes": 120,
            "pages": [{"id": "page-one", "enabled": True, "auto_publish": True,
                       "slots": ["22:00"], "timezone": "UTC",
                       "instagram": {"account_id": "123", "expected_username": "op"}}],
        }
        self.store = Store(self.path)
        self.addCleanup(self.store.close)

    def insert(self, status, count, *, minutes_ago=30, index_base=0):
        for i in range(index_base, index_base + count):
            self.assertTrue(self.store.add({
                "id": f"{i:016x}", "page_id": "page-one",
                "slot": (self.now - timedelta(minutes=minutes_ago) + timedelta(seconds=i-index_base)).isoformat(),
                "source_url": f"https://example.org/{i}", "content_hash": f"content-{i}",
                "status": status, "payload": {}, "image_path": "unused.jpg",
                "caption": f"Caption {i}", "offer_id": None,
            }))
            if status in {"publish_unknown", "publishing"}:
                self.store.update(f"{i:016x}", container_id=f"{1000+i}")

    def tick_without_generation(self):
        with patch("faceless_ig.engine.future_slots", return_value=[]), \
             patch("faceless_ig.engine.checkpoint_slots", return_value=[]), \
             patch("faceless_ig.engine.repair_exports", return_value={"repaired": [], "errors": 0}):
            return tick(self.config, self.now)

    def test_large_unknown_queue_limits_recovery_and_advances_without_starvation(self):
        self.insert("publish_unknown", 250)
        pub = Mock()
        pub.identity.return_value = {"id": "123", "username": "op"}
        pub.status.return_value = {"code": "IN_PROGRESS"}
        pub.recent_media.return_value = []
        with patch("faceless_ig.engine.publisher_for", return_value=pub):
            self.tick_without_generation()
            first = pub.status.call_count
            self.assertGreater(first, 0)
            self.assertLessEqual(first, 6, "one pass cannot perform unbounded recovery reads")
            self.assertIsNotNone(self.store.state("heartbeat"))
            self.tick_without_generation()
        self.assertEqual(pub.status.call_count, first * 2,
                         "subsequent passes must advance to deferred-free unknown posts")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM job_state WHERE job_key LIKE 'recovery:%'").fetchone()[0],
                         first * 2)

    def test_publish_backlog_has_shared_limit_across_two_phase_passes_and_rotates(self):
        self.insert("ready", 250)
        attempted = []
        with patch("faceless_ig.engine.publish_one", side_effect=lambda cfg, page, store, post: attempted.append(post["id"])):
            self.tick_without_generation()
            first = list(attempted)
            self.assertTrue(first)
            self.assertLessEqual(len(first), 6, "pre/post generation must share one publish limit")
            self.tick_without_generation()
        second = attempted[len(first):]
        self.assertEqual(len(second), len(first))
        self.assertTrue(set(first).isdisjoint(second), "persisted progress must prevent starvation")

    def test_single_stalled_post_is_not_retried_twice_in_one_tick(self):
        self.insert("ready", 1)
        attempted = []
        with patch("faceless_ig.engine.publish_one", side_effect=lambda cfg, page, store, post: attempted.append(post["id"])):
            self.tick_without_generation()
        self.assertEqual(attempted, ["0000000000000000"])

    def test_deferred_oldest_jobs_cannot_hide_eligible_posts(self):
        self.insert("ready", 80)
        self.insert("ready", 1, index_base=1000, minutes_ago=5)
        for i in range(80):
            self.store.defer(f"publish:{i:016x}", self.now, 3600, reason="account_cooldown")
        attempted = []
        with patch("faceless_ig.engine.publish_one", side_effect=lambda cfg, page, store, post: attempted.append(post["id"])):
            self.tick_without_generation()
        self.assertEqual(attempted, [f"{1000:016x}"])

    def test_unsettled_publication_holds_same_page_writes_during_recovery(self):
        self.insert("publish_unknown", 1)
        self.insert("ready", 1, index_base=1000, minutes_ago=5)
        pub = Mock()
        pub.identity.return_value = {"id": "123", "username": "op"}
        pub.status.return_value = {"code": "IN_PROGRESS"}
        pub.recent_media.return_value = []
        with patch("faceless_ig.engine.publisher_for", return_value=pub):
            self.tick_without_generation()
        self.assertEqual(pub.status.call_count, 1)
        pub.publish.assert_not_called()
        pub.create.assert_not_called()
        self.assertEqual(self.store.get("0000000000000000")["status"], "publish_unknown")
        self.assertEqual(self.store.get(f"{1000:016x}")["status"], "ready")

    def test_expired_backlog_cleanup_is_bounded_without_hiding_live_due_posts(self):
        self.insert("ready", 240, minutes_ago=180)
        self.insert("ready", 1, minutes_ago=5, index_base=1000)
        attempted = []
        with patch("faceless_ig.engine.publish_one", side_effect=lambda cfg, page, store, post: attempted.append(post["id"])):
            self.tick_without_generation()
        missed = self.store.db.execute("SELECT count(*) FROM posts WHERE status='missed'").fetchone()[0]
        self.assertGreater(missed, 0)
        self.assertLessEqual(missed, 100, "expiry maintenance must not traverse the complete restored queue")
        self.assertIn(f"{1000:016x}", attempted, "a valid due post should not wait for stale backlog cleanup")
        self.assertIsNotNone(self.store.state("heartbeat"))


class QueueLimitConfigTests(unittest.TestCase):
    def test_queue_limits_are_validated_and_defaulted(self):
        raw = json.loads((Path(__file__).resolve().parents[1] / "config.example.json").read_text())
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            path.write_text(json.dumps(raw))
            parsed = load_config(path)
            self.assertEqual([parsed[k] for k in ("max_recovery_per_tick", "max_publish_per_tick", "max_expired_per_tick")],
                             [6, 6, 100])
            for key, invalid in (("max_recovery_per_tick", 0), ("max_recovery_per_tick", True),
                                 ("max_publish_per_tick", 51), ("max_expired_per_tick", 1001)):
                with self.subTest(key=key, invalid=invalid):
                    changed = dict(raw, **{key: invalid})
                    path.write_text(json.dumps(changed))
                    with self.assertRaises(ConfigError):
                        load_config(path)


if __name__ == "__main__":
    unittest.main()
