"""Operational regressions: budgets, configuration, restart and explicit recovery."""

import copy
from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from faceless_ig.config import load_config
from faceless_ig.engine import GenerationDeferred, collect_insights, generate_for_slot, publish_one, tick
from faceless_ig.operations import backup, reconcile, retry_blocked, set_paused, status
from faceless_ig.publisher import PublisherError
from faceless_ig.store import Store, worker_lock


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        raw = json.loads((Path(__file__).resolve().parent.parent / "config.example.json").read_text())
        raw["data_dir"] = str(self.root / "data")
        raw["images"] = {"provider": "editorial_graphic"}
        raw["public_base_url"] = "https://example.com"
        raw["graph_api_version"] = "v26.0"
        raw["pages"][0]["instagram"].update(account_id="123", expected_username="operator_daily")
        self.config_path = self.root / "config.json"
        self.config_path.write_text(json.dumps(raw))
        self.cfg = load_config(self.config_path)
        self.page = self.cfg["pages"][0]
        self.store = Store(Path(self.cfg["data_dir"]) / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.now = datetime.now(timezone.utc)

    def post(self, state="ready"):
        post = {"id": "1234567890abcdef", "page_id": self.page["id"],
                "slot": (self.now + timedelta(hours=1)).isoformat(), "source_url": "https://example.com/source",
                "content_hash": "abc", "status": state, "payload": {}, "image_path": "",
                "caption": "A supported caption. Post reference: 1234567890abcdef", "offer_id": None}
        self.store.add(post)
        return self.store.get(post["id"])

    def publisher(self):
        pub = Mock()
        pub.identity.return_value = {"id": "123", "username": "operator_daily"}
        pub.quota.return_value = {"remaining": 5}
        pub.create.return_value = "456"
        pub.status.return_value = {"code": "FINISHED"}
        pub.publish.return_value = "789"
        return pub

    def test_budgets_persist_across_restart_and_scopes_are_atomic(self):
        day = "2026-10-27"
        self.assertTrue(self.store.reserve_generation_budget(day, "one", 3, 2))
        self.assertTrue(self.store.reserve_generation_budget(day, "one", 3, 2))
        self.assertFalse(self.store.reserve_generation_budget(day, "one", 3, 2))
        self.assertEqual(self.store.budget_usage(day)["global"], 2)
        reopened = Store(Path(self.cfg["data_dir"]) / "state.sqlite3")
        try:
            self.assertTrue(reopened.reserve_generation_budget(day, "two", 3, 2))
            self.assertFalse(reopened.reserve_generation_budget(day, "three", 3, 2))
            self.assertTrue(reopened.reserve_generation_budget("2026-10-28", "one", 3, 2))
            self.assertNotIn("page:three", reopened.budget_usage(day))
        finally:
            reopened.close()

    def test_missing_photo_key_prevents_paid_work_and_does_not_burn_slot(self):
        self.cfg["images"] = {"provider": "pexels"}
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test", "PEXELS_API_KEY": ""}), \
                patch("faceless_ig.engine.draft_article") as draft, \
                patch("faceless_ig.engine.discover") as discover:
            with self.assertRaises(GenerationDeferred):
                generate_for_slot(self.cfg, self.page, self.now.isoformat(), self.store)
        draft.assert_not_called()
        discover.assert_not_called()
        self.assertEqual(self.store.attempts(self.page["id"], self.now.isoformat()), 0)

    def test_retry_backoff_survives_restart_and_honors_server_delay(self):
        self.assertEqual(self.store.fail("x", self.now, "Timeout", 30, 600), 30)
        self.assertFalse(self.store.due("x", self.now + timedelta(seconds=29)))
        self.assertTrue(self.store.due("x", self.now + timedelta(seconds=30)))
        self.assertEqual(self.store.fail("x", self.now, "Timeout", 30, 600), 60)
        self.assertEqual(self.store.fail("x", self.now, "RateLimit", 30, 600, retry_after=900), 900)
        reopened = Store(Path(self.cfg["data_dir"]) / "state.sqlite3")
        try:
            self.assertFalse(reopened.due("x", self.now + timedelta(seconds=600)))
        finally:
            reopened.close()

    def test_global_pause_stops_network_and_updates_heartbeat(self):
        set_paused(self.cfg, True)
        with patch("faceless_ig.engine.generate_for_slot") as generation, \
                patch("faceless_ig.engine.publisher_for") as publisher:
            result = tick(self.cfg, self.now)
        self.assertTrue(result["paused"])
        generation.assert_not_called()
        publisher.assert_not_called()
        self.assertTrue(status(self.cfg, self.now)["worker_alive"])
        self.assertFalse(status(self.cfg, self.now + timedelta(hours=1))["worker_alive"])

    def test_definite_publish_rejection_is_blocked_not_unknown(self):
        self.cfg["publishing_enabled"] = self.page["auto_publish"] = True
        post = self.post()
        pub = self.publisher()
        pub.publish.side_effect = PublisherError("Rejected", http_status=400, api_code=190)
        publish_one(self.cfg, self.page, self.store, post, pub)
        self.assertEqual(self.store.get(post["id"])["status"], "blocked")
        self.assertFalse(self.store.unsettled(self.page["id"]))

    def test_pause_after_container_creation_prevents_publication(self):
        self.cfg["publishing_enabled"] = self.page["auto_publish"] = True
        post = self.post()
        pub = self.publisher()
        def finish(_):
            self.store.set_state("paused:*", True)
            return {"code": "FINISHED"}
        pub.status.side_effect = finish
        publish_one(self.cfg, self.page, self.store, post, pub)
        pub.publish.assert_not_called()
        self.assertEqual(self.store.get(post["id"])["status"], "container_ready")

    def test_page_cannot_be_retargeted_to_another_account(self):
        self.cfg["publishing_enabled"] = self.page["auto_publish"] = True
        self.store.set_state("account_binding:" + self.page["id"], {"id": "999", "username": "old"})
        pub = self.publisher()
        with self.assertRaises(ValueError):
            publish_one(self.cfg, self.page, self.store, self.post(), pub)
        pub.create.assert_not_called()

    def test_manual_reconciliation_requires_matching_all_owner_fields(self):
        post = self.post("publish_unknown")
        pub = self.publisher()
        pub.media_details.return_value = {"id": "789", "caption": post["caption"],
                                          "username": "operator_daily", "owner": {"id": "999"}}
        with patch("faceless_ig.operations.publisher_for", return_value=pub):
            with self.assertRaises(ValueError):
                reconcile(self.cfg, post["id"], "789")
            pub.media_details.return_value["owner"] = {"id": "123"}
            result = reconcile(self.cfg, post["id"], "789")
        self.assertFalse(result["new_publication_performed"])
        pub.publish.assert_not_called()

    def test_unknown_publication_cannot_use_retry_command(self):
        post = self.post("publish_unknown")
        with self.assertRaises(ValueError):
            retry_blocked(self.cfg, post["id"])

    def test_definitively_blocked_due_post_can_retry_inside_grace_window(self):
        post = self.post("blocked")
        with self.store.db:
            self.store.db.execute("UPDATE posts SET slot=? WHERE id=?",
                                 ((self.now - timedelta(minutes=5)).isoformat(), post["id"]))
        self.assertEqual(retry_blocked(self.cfg, post["id"])["status"], "ready")

    def test_manual_queue_repairs_refuse_running_worker(self):
        post = self.post("blocked")
        with worker_lock(Path(self.cfg["data_dir"])):
            with self.assertRaises(RuntimeError):
                retry_blocked(self.cfg, post["id"])
            with self.assertRaises(RuntimeError):
                reconcile(self.cfg, post["id"], "123")

    def test_insights_account_rate_limit_stops_other_posts_on_same_account(self):
        first = self.post("published")
        self.store.update(first["id"], media_id="501")
        second = dict(first, id="1234567890abcdee", source_url="https://example.com/source2",
                      content_hash="def", slot=self.now.isoformat(), payload={})
        self.store.add(second)
        self.store.update(second["id"], media_id="502")
        pub = self.publisher()
        pub.media_details.return_value = {"owner": {"id": "123"}, "username": "operator_daily"}
        pub.media_insights.side_effect = PublisherError("Rate limited", http_status=429,
                                                       retryable=True, retry_after=900)
        with patch("faceless_ig.engine.publisher_for", return_value=pub):
            result = collect_insights(self.cfg, store=self.store, now=self.now, force=True)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(pub.media_insights.call_count, 1)

    def test_insights_rejects_changed_account_binding(self):
        post = self.post("published")
        self.store.update(post["id"], media_id="501")
        self.store.set_state("account_binding:" + self.page["id"], {"id": "999"})
        pub = self.publisher()
        with patch("faceless_ig.engine.publisher_for", return_value=pub):
            result = collect_insights(self.cfg, store=self.store, now=self.now, force=True)
        self.assertEqual(result["errors"], 1)
        pub.media_insights.assert_not_called()

    def test_due_publication_precedes_content_generation(self):
        self.cfg["publishing_enabled"] = self.page["auto_publish"] = True
        post = self.post()
        with self.store.db:
            self.store.db.execute("UPDATE posts SET slot=? WHERE id=?", (self.now.isoformat(), post["id"]))
        order = []
        def published(config, page, store, row):
            order.append("publish")
            store.update(row["id"], status="published", media_id="500")
        with patch("faceless_ig.engine.publish_one", side_effect=published), \
                patch("faceless_ig.engine.generate_for_slot", side_effect=lambda *_: order.append("generate")):
            tick(self.cfg, self.now)
        self.assertEqual(order[0], "publish")

    def test_zero_quota_has_account_cooldown(self):
        self.cfg["publishing_enabled"] = self.page["auto_publish"] = True
        post = self.post()
        pub = self.publisher()
        pub.quota.return_value = {"remaining": 0}
        publish_one(self.cfg, self.page, self.store, post, pub)
        publish_one(self.cfg, self.page, self.store, post, pub)
        self.assertEqual(pub.quota.call_count, 1)
        pub.create.assert_not_called()

    def test_backup_is_consistent_and_excludes_credentials(self):
        self.post()
        (Path(self.cfg["data_dir"]) / ".env").write_text("PRIVATE_TOKEN=do-not-copy")
        output = self.root / "backup.zip"
        result = backup(self.cfg, output)
        self.assertEqual(result["integrity"], "ok")
        with zipfile.ZipFile(output) as archive:
            self.assertEqual(set(archive.namelist()), {"state.sqlite3", "backup-manifest.json"})
            destination = self.root / "restored.sqlite3"
            destination.write_bytes(archive.read("state.sqlite3"))
        with closing(sqlite3.connect(destination)) as restored:
            self.assertEqual(restored.execute("SELECT count(*) FROM posts").fetchone()[0], 1)
        with self.assertRaises(ValueError):
            backup(self.cfg, output)

    def test_backup_refuses_running_worker_lock(self):
        with worker_lock(Path(self.cfg["data_dir"])):
            with self.assertRaises(RuntimeError):
                backup(self.cfg, self.root / "blocked.zip")

    def test_backup_excludes_crash_partials_and_unmanaged_private_files(self):
        from faceless_ig.backup_restore import inspect_backup
        self.post()
        data = Path(self.cfg["data_dir"])
        for folder in ("media", "photos", "exports"):
            (data / folder).mkdir()
            (data / folder / "1234567890abcdef.jpg.partial").write_text("incomplete")
            (data / folder / ".env").write_text("PRIVATE_TOKEN=do-not-copy")
            (data / folder / "config.json").write_text('{"secret":"do-not-copy"}')
        output = self.root / "without-partials.zip"
        backup(self.cfg, output)
        self.assertTrue(inspect_backup(output)["valid"])
        with zipfile.ZipFile(output) as archive:
            self.assertEqual(set(archive.namelist()), {"state.sqlite3", "backup-manifest.json"})

    def test_cached_discovery_does_not_repeat_network_for_same_source_set(self):
        article = {"url": "https://github.blog/article", "title": "New workflow software",
                   "text": "New workflow automation software.", "published_at": self.now.isoformat()}
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test"}), \
                patch("faceless_ig.engine.discover", return_value=[article]) as discovery, \
                patch("faceless_ig.engine.draft_article", side_effect=TimeoutError):
            for _ in range(2):
                with self.assertRaises(TimeoutError):
                    generate_for_slot(self.cfg, self.page, self.now.isoformat(), self.store)
        self.assertEqual(discovery.call_count, 1)


if __name__ == "__main__":
    unittest.main()
