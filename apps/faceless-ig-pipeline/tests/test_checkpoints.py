"""Fault-injection tests for resuming work without repeating paid generation."""

import copy
import json
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from faceless_ig.checkpoints import load_checkpoint, save_checkpoint
from faceless_ig.config import load_config
from faceless_ig.engine import GenerationDeferred, generate_for_slot, tick
from faceless_ig.exports import repair_exports
from faceless_ig.store import Store
from PIL import Image


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        raw = json.loads((Path(__file__).resolve().parents[1] / "config.example.json").read_text())
        raw["data_dir"] = str(self.root / "data")
        raw["images"] = {"provider": "editorial_graphic"}
        self.config_path = self.root / "config.json"
        self.config_path.write_text(json.dumps(raw))
        self.cfg = load_config(self.config_path)
        self.page = self.cfg["pages"][0]
        self.now = datetime.now(UTC)
        self.slot = (self.now + timedelta(hours=1)).isoformat()
        self.store = Store(Path(self.cfg["data_dir"]) / "state.sqlite3")
        self.store._injected_clock = self.now
        self.addCleanup(lambda: self.store.close())
        self.env = patch.dict("os.environ", {"OPENAI_API_KEY": "test-only", "PEXELS_API_KEY": "photo-test"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.article = {
            "url": "https://github.blog/workflow-test",
            "title": "Reusable AI workflows",
            "published_at": (self.now - timedelta(minutes=30)).isoformat(),
            "text": "The software now supports reusable workflows. Teams can inspect workflows before running them.",
        }
        self.draft = {
            "headline": "The software now supports",
            "highlight": "REUSABLE WORKFLOWS",
            "caption": "The publisher says the software now supports reusable workflows.",
            "category": "WORKFLOW NEWS",
            "tags": ["automation"],
            "image_query": "desk notebook",
            "source_url": self.article["url"],
            "source_title": self.article["title"],
            "claims": [
                {
                    "claim": "Software supports reusable workflows",
                    "evidence_quote": "The software now supports reusable workflows.",
                    "source_url": self.article["url"],
                }
            ],
        }
        self.verdict = {"approved": True, "reasons": []}

    def providers(self):
        return (
            patch("faceless_ig.engine.discover", return_value=[self.article]),
            patch("faceless_ig.engine.draft_article", return_value=copy.deepcopy(self.draft)),
            patch("faceless_ig.engine.verify_draft", return_value=self.verdict),
        )

    def photo(self, query, destination, key, seed=""):
        destination.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (800, 1000), (80, 110, 140)).save(destination, "JPEG")
        return {
            "path": str(destination),
            "source_url": "https://www.pexels.com/photo/test-1/",
            "credit": "Illustrative photo by Test on Pexels",
            "license_url": "https://www.pexels.com/license/",
        }

    def record(self, stage="verified"):
        return {
            "stage": stage,
            "article": self.article,
            "draft": self.draft,
            "editorial": {"pillar": "practical-workflows", "angle": "Documented capability"},
            "verification": self.verdict,
            "asset_attempts": 0,
        }

    def test_photo_failure_resumes_after_restart_without_model_or_budget_reuse(self):
        self.cfg["images"] = {"provider": "pexels"}
        self.cfg["generation_attempts_per_slot"] = 1
        self.cfg["daily_generation_attempts"] = self.page["daily_generation_attempts"] = 1
        discovery, writer, verifier = self.providers()
        with (
            discovery,
            writer as write,
            verifier as verify,
            patch("faceless_ig.engine.fetch_photo", side_effect=OSError("temporary")),
        ):
            with self.assertRaises(OSError):
                generate_for_slot(self.cfg, self.page, self.slot, self.store)
        self.assertEqual(write.call_count, 1)
        self.assertEqual(verify.call_count, 1)
        self.store.close()
        self.store = Store(Path(self.cfg["data_dir"]) / "state.sqlite3")
        self.store._injected_clock = self.now
        with (
            patch.dict("os.environ", {"OPENAI_API_KEY": ""}),
            patch("faceless_ig.engine.discover") as discover,
            patch("faceless_ig.engine.draft_article") as write,
            patch("faceless_ig.engine.verify_draft") as verify,
            patch("faceless_ig.engine.fetch_photo", side_effect=self.photo),
        ):
            post_id = generate_for_slot(self.cfg, self.page, self.slot, self.store)
        self.assertTrue(post_id)
        discover.assert_not_called()
        write.assert_not_called()
        verify.assert_not_called()
        self.assertEqual(self.store.attempts(self.page["id"], self.slot), 1)
        day = self.now.astimezone(ZoneInfo("America/Denver")).date().isoformat()
        self.assertEqual(self.store.budget_usage(day)["global"], 1)
        self.assertEqual(self.store.budget_usage(day)["page:" + self.page["id"]], 1)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM generation_checkpoints").fetchone()[0], 0)

    def test_verifier_retry_reuses_written_draft_but_reserves_another_paid_attempt(self):
        discovery, writer, _ = self.providers()
        with (
            discovery,
            writer as write,
            patch("faceless_ig.engine.verify_draft", side_effect=[OSError("temporary"), self.verdict]) as verify,
        ):
            with self.assertRaises(OSError):
                generate_for_slot(self.cfg, self.page, self.slot, self.store)
            self.assertEqual(load_checkpoint(self.store, self.cfg, self.page, self.slot, self.now)["stage"], "written")
            post_id = generate_for_slot(self.cfg, self.page, self.slot, self.store)
        self.assertTrue(post_id)
        self.assertEqual(write.call_count, 1)
        self.assertEqual(verify.call_count, 2)
        self.assertEqual(self.store.attempts(self.page["id"], self.slot), 2)
        self.assertEqual(self.store.db.execute("SELECT count FROM source_attempts").fetchone()[0], 1)

    def test_verifier_retry_cannot_bypass_daily_budget(self):
        self.cfg["daily_generation_attempts"] = 1
        discovery, writer, _ = self.providers()
        with discovery, writer, patch("faceless_ig.engine.verify_draft", side_effect=OSError("temporary")) as verify:
            with self.assertRaises(OSError):
                generate_for_slot(self.cfg, self.page, self.slot, self.store)
            with self.assertRaisesRegex(GenerationDeferred, "daily_generation_budget"):
                generate_for_slot(self.cfg, self.page, self.slot, self.store)
        self.assertEqual(verify.call_count, 1)

    def test_asset_retries_are_bounded_and_photo_is_reused(self):
        self.cfg["images"] = {"provider": "pexels"}
        self.cfg["asset_attempts_per_slot"] = 2
        discovery, writer, verifier = self.providers()
        with (
            discovery,
            writer as write,
            verifier as verify,
            patch("faceless_ig.engine.fetch_photo", side_effect=self.photo) as photo,
            patch("faceless_ig.engine.render_card", side_effect=OSError("disk error")) as render,
        ):
            for _ in range(2):
                with self.assertRaises(OSError):
                    generate_for_slot(self.cfg, self.page, self.slot, self.store)
            with self.assertRaisesRegex(GenerationDeferred, "asset_attempt_limit"):
                generate_for_slot(self.cfg, self.page, self.slot, self.store)
        self.assertEqual((write.call_count, verify.call_count, photo.call_count, render.call_count), (1, 1, 1, 2))
        self.cfg["asset_attempts_per_slot"] = 3
        with patch("faceless_ig.engine.draft_article") as write, patch("faceless_ig.engine.fetch_photo") as photo:
            self.assertTrue(generate_for_slot(self.cfg, self.page, self.slot, self.store))
        write.assert_not_called()
        photo.assert_not_called()

    def test_changed_photo_bytes_are_not_silently_reused(self):
        self.cfg["images"] = {"provider": "pexels"}
        discovery, writer, verifier = self.providers()
        with (
            discovery,
            writer,
            verifier,
            patch("faceless_ig.engine.fetch_photo", side_effect=self.photo),
            patch("faceless_ig.engine.render_card", side_effect=OSError("temporary")),
        ):
            with self.assertRaises(OSError):
                generate_for_slot(self.cfg, self.page, self.slot, self.store)
        saved = load_checkpoint(self.store, self.cfg, self.page, self.slot, self.now)
        Path(saved["photo"]["path"]).write_bytes(b"changed")
        with (
            patch("faceless_ig.engine.fetch_photo", side_effect=self.photo) as photo,
            patch("faceless_ig.engine.draft_article") as writer,
        ):
            self.assertTrue(generate_for_slot(self.cfg, self.page, self.slot, self.store))
        self.assertEqual(photo.call_count, 1)
        writer.assert_not_called()

    def test_policy_change_and_expiry_invalidate_without_resetting_budgets(self):
        self.store.reserve_generation_budget("2026-10-27", self.page["id"], 12, 4)
        save_checkpoint(self.store, self.cfg, self.page, self.slot, self.record(), self.now)
        changed = {**self.page, "niche": "Different audience"}
        self.assertIsNone(load_checkpoint(self.store, self.cfg, changed, self.slot, self.now))
        save_checkpoint(self.store, self.cfg, self.page, self.slot, self.record(), self.now - timedelta(hours=25))
        self.assertIsNone(load_checkpoint(self.store, self.cfg, self.page, self.slot, self.now))
        self.assertEqual(self.store.budget_usage("2026-10-27")["global"], 1)

    def test_unsupported_or_unapproved_cached_copy_is_rejected(self):
        for tamper in ("verdict", "claim", "source"):
            record = copy.deepcopy(self.record())
            if tamper == "verdict":
                record["verification"]["approved"] = False
            elif tamper == "claim":
                record["draft"]["headline"] = "Revenue increased 900%"
            else:
                record["article"]["url"] = "https://unapproved.example/story"
            save_checkpoint(self.store, self.cfg, self.page, self.slot, record, self.now)
            self.assertIsNone(load_checkpoint(self.store, self.cfg, self.page, self.slot, self.now))

    def test_pause_after_writing_preserves_work_without_verification_or_assets(self):
        def written(*args):
            self.store.set_state("paused:*", True)
            return self.draft

        with (
            patch("faceless_ig.engine.discover", return_value=[self.article]),
            patch("faceless_ig.engine.draft_article", side_effect=written),
            patch("faceless_ig.engine.verify_draft") as verify,
            patch("faceless_ig.engine.render_card") as render,
        ):
            with self.assertRaisesRegex(GenerationDeferred, "operator_paused"):
                generate_for_slot(self.cfg, self.page, self.slot, self.store)
        verify.assert_not_called()
        render.assert_not_called()
        self.assertEqual(load_checkpoint(self.store, self.cfg, self.page, self.slot, self.now)["stage"], "written")

    def test_pending_source_is_not_written_for_another_slot(self):
        save_checkpoint(self.store, self.cfg, self.page, self.slot, self.record(), self.now)
        another = {
            **self.article,
            "url": "https://github.blog/different-story",
            "title": "Software deployment automation",
            "text": "Automated software deployment and testing workflows.",
        }
        next_slot = (self.now + timedelta(hours=2)).isoformat()
        with (
            patch("faceless_ig.engine.discover", return_value=[self.article, another]),
            patch("faceless_ig.engine.draft_article", side_effect=OSError("stop after selection")) as writer,
        ):
            with self.assertRaises(OSError):
                generate_for_slot(self.cfg, self.page, next_slot, self.store)
        self.assertEqual(writer.call_args.args[0]["url"], another["url"])

    def test_expired_publication_window_releases_checkpoint(self):
        old_slot = (self.now - timedelta(minutes=121)).isoformat()
        save_checkpoint(self.store, self.cfg, self.page, old_slot, self.record(), self.now - timedelta(hours=3))
        self.assertIsNone(load_checkpoint(self.store, self.cfg, self.page, old_slot, self.now))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM generation_checkpoints").fetchone()[0], 0)

    def test_asset_capped_slot_does_not_monopolize_tick_budget(self):
        record = self.record()
        record["asset_attempts"] = self.cfg["asset_attempts_per_slot"]
        save_checkpoint(self.store, self.cfg, self.page, self.slot, record, self.now)
        next_slot = (self.now + timedelta(hours=2)).isoformat()
        self.cfg["max_posts_per_tick"] = 1
        with (
            patch("faceless_ig.engine.future_slots", return_value=[self.slot, next_slot]),
            patch("faceless_ig.engine.generate_for_slot", return_value=None) as generate,
        ):
            result = tick(self.cfg, self.now)
        self.assertEqual(result["generation_attempts"], 1)
        self.assertEqual(generate.call_args.args[2], next_slot)

    def test_due_checkpoint_resumes_inside_grace_window(self):
        slot = (self.now - timedelta(minutes=5)).isoformat()
        save_checkpoint(self.store, self.cfg, self.page, slot, self.record(), self.now - timedelta(minutes=10))
        with (
            patch("faceless_ig.engine.future_slots", return_value=[]),
            patch("faceless_ig.engine.draft_article") as write,
            patch("faceless_ig.engine.verify_draft") as verify,
        ):
            result = tick(self.cfg, self.now)
        self.assertEqual(len(result["generated"]), 1)
        write.assert_not_called()
        verify.assert_not_called()

    def test_export_failure_does_not_discard_committed_post_and_repairs_without_generation(self):
        discovery, writer, verifier = self.providers()
        with discovery, writer, verifier, patch("faceless_ig.engine.export_post", side_effect=OSError("disk error")):
            post_id = generate_for_slot(self.cfg, self.page, self.slot, self.store)
        self.assertEqual(self.store.get(post_id)["status"], "ready")
        self.assertEqual(repair_exports(self.cfg)["repaired"], [post_id])
        self.assertEqual(repair_exports(self.cfg)["repaired"], [])
        path = Path(self.cfg["data_dir"]) / "exports" / f"{post_id}.txt"
        path.write_text("partial")
        self.assertEqual(repair_exports(self.cfg)["repaired"], [post_id])
        self.assertEqual(path.read_text(), self.store.get(post_id)["caption"])

    def test_future_database_schema_is_refused_without_downgrade(self):
        path = self.root / "future.sqlite3"
        connection = sqlite3.connect(path)
        connection.execute("CREATE TABLE marker (value TEXT)")
        connection.execute("PRAGMA user_version=999")
        connection.close()
        with self.assertRaisesRegex(ValueError, "newer application"):
            Store(path)
        connection = sqlite3.connect(path)
        try:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 999)
            self.assertEqual(
                connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [("marker",)]
            )
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
