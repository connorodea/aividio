"""Regression tests for spend bounds, live authorization and publish recovery."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from faceless_ig.affiliate import offer_eligible, offer_matches_snapshot
from faceless_ig.config import ConfigError, load_config
from faceless_ig.engine import (check_publisher_identity, generate_for_slot,
                               publish_one, recover_publication, tick)
from faceless_ig.store import Store
from faceless_ig.web import create_app


class ReviewRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.environment = patch.dict("os.environ", {"OPENAI_API_KEY": "test-only"})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.store = Store(self.root / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.page = {
            "id": "operator", "brand": "OPERATOR DAILY", "niche": "AI workflows",
            "timezone": "UTC", "slots": ["09:00", "11:00", "13:00", "15:00"],
            "feeds": ["https://example.com/feed"], "allowed_domains": ["example.com"],
            "auto_publish": True, "affiliate_every_n_posts": 5,
            "instagram": {"account_id": "123", "expected_username": "operator.daily",
                          "login_method": "facebook"},
        }
        self.cfg = {
            "version": 1, "data_dir": str(self.root), "pages": [self.page],
            "offers": [], "publishing_enabled": True, "public_base_url": "https://example.com",
            "max_posts_per_tick": 2, "generation_attempts_per_slot": 4, "llm": {"model": "test-model"},
            "images": {"provider": "editorial_graphic"}, "daily_generation_attempts": 12,
        }
        self.offer = {
            "id": "workflow-tool", "name": "Workflow Tool", "url": "https://example.com/offer",
            "terms_url": "https://example.com/terms", "enabled": True, "approved": True,
            "allow_redirect": True, "page_ids": ["operator"], "tags": ["automation"],
        }

    def post(self, *, number=1, status="ready", offer=None, slot=None):
        row = {
            "id": f"{number:016x}", "page_id": "operator",
            "slot": slot or f"2026-10-27T{8 + number:02}:00:00+00:00",
            "source_url": f"https://example.com/article-{number}",
            "content_hash": f"hash-{number}", "status": status,
            "payload": {"draft": {"headline": "Plan your workflow", "highlight": "THEN BUILD.",
                                      "caption": "Define its inputs and outputs."}, "offer": offer},
            "image_path": str(self.root / "media" / f"{number:016x}.jpg"),
            "caption": f"Original caption. Post reference: {number:016x}",
            "offer_id": offer["id"] if offer else None,
        }
        self.assertTrue(self.store.add(row))
        return self.store.get(row["id"])

    def request(self, app, path):
        response = {}

        def start(status, headers):
            response.update(status=status, headers=dict(headers))

        response["body"] = b"".join(app({"REQUEST_METHOD": "GET", "PATH_INFO": path,
                                      "HTTP_USER_AGENT": "human-browser"}, start)).decode()
        return response

    def test_expiry_respects_timestamp_and_inclusive_utc_date(self):
        now = datetime(2026, 10, 27, 10, 0, tzinfo=timezone.utc)
        offer = copy.deepcopy(self.offer)
        offer["valid_until"] = "2026-10-27T09:00:00+00:00"
        self.assertFalse(offer_eligible(offer, "operator", now))
        offer["valid_until"] = "2026-10-27T06:00:00-06:00"
        self.assertTrue(offer_eligible(offer, "operator", now))
        offer["valid_until"] = "2026-10-27"
        self.assertTrue(offer_eligible(offer, "operator", now))
        self.assertFalse(offer_eligible(offer, "operator", datetime(2026, 10, 28, tzinfo=timezone.utc)))
        offer["valid_until"] = "2026-10-27T12:00:00"
        self.assertFalse(offer_eligible(offer, "operator", now))
        self.assertFalse(offer_eligible(self.offer, "another-page", now))

    def test_expired_revoked_or_retargeted_offers_never_publish(self):
        for number, change in enumerate((
            {"valid_until": "2020-01-01"}, {"approved": False}, {"page_ids": []},
            {"url": "https://example.com/different-product"}, {"name": "Different product"},
        ), 1):
            with self.subTest(change=change):
                post = self.post(number=number, offer=copy.deepcopy(self.offer))
                current = {**self.offer, **change}
                self.cfg["offers"] = [current]
                publisher = Mock()
                publish_one(self.cfg, self.page, self.store, post, publisher)
                self.assertEqual(self.store.get(post["id"])["status"], "blocked")
                publisher.create.assert_not_called()
                publisher.publish.assert_not_called()
                self.assertEqual(self.store.get(post["id"])["caption"], post["caption"])

    def test_public_links_recheck_expiry_page_authorization_and_snapshot(self):
        post = self.post(status="published", offer=copy.deepcopy(self.offer))
        self.cfg["offers"] = [self.offer]
        self.assertEqual(self.request(create_app(self.cfg), f"/go/{post['id']}")["status"], "302 Found")
        for change in ({"valid_until": "2020-01-01"}, {"page_ids": []},
                       {"url": "https://example.com/changed"}, {"approved": False}):
            with self.subTest(change=change):
                self.cfg["offers"] = [{**self.offer, **change}]
                app = create_app(self.cfg)
                response = self.request(app, f"/go/{post['id']}")
                self.assertEqual(response["status"], "404 Not Found")
                self.assertNotIn("Explore Workflow Tool", self.request(app, "/pages/operator")["body"])

    def test_snapshot_required_and_matching_product_retained(self):
        self.assertTrue(offer_matches_snapshot(self.offer, {"offer": self.offer}))
        self.assertFalse(offer_matches_snapshot(self.offer, {}))
        self.assertFalse(offer_matches_snapshot(self.offer, "malformed-json"))

    def test_photo_credit_links_to_source_and_escapes_text(self):
        post = self.post(status="published")
        payload = json.loads(post["payload"])
        payload["photo"] = {"source_url": "https://www.pexels.com/photo/desk-123/",
                            "credit": "Photo by <A & B> on Pexels"}
        with self.store.db:
            self.store.db.execute("UPDATE posts SET payload=? WHERE id=?", (json.dumps(payload), post["id"]))
        result = self.request(create_app(self.cfg), "/pages/operator")
        self.assertIn('href="https://www.pexels.com/photo/desk-123/"', result["body"])
        self.assertIn("Photo by &lt;A &amp; B&gt; on Pexels", result["body"])
        self.assertIn("Read the source", result["body"])

    def test_failed_generation_consumes_tick_budget_after_slot_eligibility(self):
        now = datetime(2026, 10, 27, 8, tzinfo=timezone.utc)
        self.cfg["publishing_enabled"] = False
        self.post(slot="2026-10-27T09:00:00+00:00")
        for _ in range(4):
            self.store.attempt("operator", "2026-10-27T11:00:00+00:00")
        for index in range(4):
            extra = copy.deepcopy(self.page)
            extra["id"] = f"page-{index}"
            self.cfg["pages"].append(extra)
        with patch("faceless_ig.engine.generate_for_slot", return_value=None) as generation:
            result = tick(self.cfg, now)
        self.assertEqual(result["generation_attempts"], 2)
        self.assertEqual(generation.call_count, 2)
        self.assertEqual([call.args[2] for call in generation.call_args_list],
                         ["2026-10-27T13:00:00+00:00", "2026-10-27T15:00:00+00:00"])

    def test_source_transient_failures_retry_once_then_rotate(self):
        published = datetime.now(timezone.utc).isoformat()
        articles = [{"url": "https://example.com/newest", "title": "AI workflow update", "text": "AI workflow automation", "published_at": published},
                    {"url": "https://example.com/next", "title": "Software reliability methods", "text": "AI workflow automation", "published_at": published}]
        slot = "2026-10-27T09:00:00+00:00"
        with patch("faceless_ig.engine.discover", return_value=articles), \
                patch("faceless_ig.engine.draft_article", side_effect=RuntimeError("temporary")) as writer:
            for _ in range(3):
                with self.assertRaises(RuntimeError):
                    generate_for_slot(self.cfg, self.page, slot, self.store)
        self.assertEqual([c.args[0]["url"] for c in writer.call_args_list],
                         [articles[0]["url"], articles[0]["url"], articles[1]["url"]])
        self.assertFalse(self.store.source_retryable("operator", articles[0]["url"]))
        self.assertTrue(self.store.source_retryable("another-page", articles[0]["url"]))

    def test_verifier_rejection_is_terminal_for_source(self):
        published = datetime.now(timezone.utc).isoformat()
        articles = [{"url": "https://example.com/rejected", "title": "AI workflow update", "text": "AI workflow automation", "published_at": published},
                    {"url": "https://example.com/next", "title": "Software reliability methods", "text": "AI workflow automation", "published_at": published}]
        with patch("faceless_ig.engine.discover", return_value=articles), \
                patch("faceless_ig.engine.draft_article", return_value={}) as writer, \
                patch("faceless_ig.engine.verify_draft", return_value={"approved": False, "reasons": ["unsupported"]}):
            generate_for_slot(self.cfg, self.page, "2026-10-27T09:00:00+00:00", self.store)
            generate_for_slot(self.cfg, self.page, "2026-10-27T11:00:00+00:00", self.store)
        self.assertEqual([c.args[0]["url"] for c in writer.call_args_list],
                         [articles[0]["url"], articles[1]["url"]])

    def test_numeric_configuration_rejects_strings_floats_and_bools(self):
        for key in ("max_posts_per_tick", "generation_attempts_per_slot", "tick_seconds", "lookahead_hours"):
            for value in ("60", True, 2.5):
                with self.subTest(key=key, value=value):
                    cfg = copy.deepcopy(self.cfg)
                    cfg[key] = value
                    path = self.root / "config.json"
                    path.write_text(json.dumps(cfg))
                    with self.assertRaises(ConfigError):
                        load_config(path)

    def test_published_unresolved_keeps_known_success_and_retries_read_only(self):
        post = self.post(status="published_unresolved")
        self.store.update(post["id"], container_id="456")
        post = self.store.get(post["id"])
        self.assertIn(post["id"], [r["id"] for r in self.store.recovery_rows()])
        publisher = Mock()
        publisher.recent_media.return_value = []
        publisher.status.return_value = {"code": "EXPIRED"}
        recover_publication(self.store, post, publisher)
        self.assertEqual(self.store.get(post["id"])["status"], "published_unresolved")
        publisher.status.assert_not_called()
        publisher.publish.assert_not_called()
        publisher.recent_media.return_value = [{"id": "789", "caption": post["caption"], "permalink": "https://example.com/p/789"}]
        recover_publication(self.store, self.store.get(post["id"]), publisher)
        self.assertEqual(self.store.get(post["id"])["status"], "published")
        self.assertEqual(self.store.get(post["id"])["media_id"], "789")

    def test_wrong_account_or_missing_expected_name_blocks_all_writes(self):
        post = self.post()
        for identity in ({"id": "999", "username": "operator.daily"},
                         {"id": "123", "username": "another.page"}):
            with self.subTest(identity=identity):
                publisher = Mock()
                publisher.identity.return_value = identity
                with self.assertRaises(ValueError):
                    publish_one(self.cfg, self.page, self.store, post, publisher)
                publisher.create.assert_not_called()
                publisher.publish.assert_not_called()
        page = copy.deepcopy(self.page)
        del page["instagram"]["expected_username"]
        with self.assertRaises(ValueError):
            check_publisher_identity(page, Mock())
        publisher = Mock()
        publisher.identity.return_value = {"id": "123", "username": "OPERATOR.DAILY"}
        self.assertEqual(check_publisher_identity(self.page, publisher)["id"], "123")


if __name__ == "__main__":
    unittest.main()
