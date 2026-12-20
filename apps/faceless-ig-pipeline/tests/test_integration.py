"""Offline end-to-end checks with external services replaced at their boundaries."""

import copy
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from faceless_ig.affiliate import import_commissions
from faceless_ig.config import load_config
from faceless_ig.engine import generate_for_slot, tick
from faceless_ig.store import Store
from faceless_ig.web import create_app


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.environment = patch.dict("os.environ", {"OPENAI_API_KEY": "test-only"})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        sample = Path(__file__).resolve().parent.parent / "config.example.json"
        raw = json.loads(sample.read_text())
        raw["data_dir"] = str(self.root / "data")
        raw["images"] = {"provider": "editorial_graphic"}
        raw["public_base_url"] = "https://media.example.com"
        raw["pages"][0]["affiliate_every_n_posts"] = 3
        self.offer = {"id": "workflow-tool", "name": "Workflow Tool", "enabled": True,
                      "approved": True, "page_ids": ["operator-daily"], "tags": ["automation"],
                      "url": "https://example.com/tool?ref=owner", "terms_url": "https://example.com/terms",
                      "allow_redirect": True, "allow_utm": True, "subid_parameter": "subid"}
        raw["offers"] = [self.offer]
        path = self.root / "config.json"
        path.write_text(json.dumps(raw))
        self.config = load_config(path)
        self.page = self.config["pages"][0]
        self.store = Store(Path(self.config["data_dir"]) / "state.sqlite3")
        for index in (1, 2):
            self.store.add({"id": str(index) * 16, "page_id": self.page["id"],
                "slot": f"2026-10-0{index}T17:30:00+00:00", "source_url": f"https://example.com/seed-{index}",
                "content_hash": str(index), "status": "missed", "payload": {}, "image_path": "",
                "caption": "", "offer_id": None})
        self.article = {"url": "https://github.blog/test-story", "title": "Workflow support",
                        "published_at": datetime.now(timezone.utc).isoformat(),
                        "text": "The software now supports reusable workflows. Teams can inspect each workflow before running it."}
        self.draft = {"headline": "The software now supports", "highlight": "REUSABLE WORKFLOWS",
                      "caption": "The publisher says the software now supports reusable workflows.",
                      "category": "WORKFLOW NEWS", "tags": ["automation"], "image_query": "desk notebook",
                      "source_url": self.article["url"], "source_title": self.article["title"],
                      "claims": [{"claim": "Software supports reusable workflows", "evidence_quote": "The software now supports reusable workflows.", "source_url": self.article["url"]}]}

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def generate(self):
        slot = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        with patch("faceless_ig.engine.discover", return_value=[self.article]), \
             patch("faceless_ig.content._llm_json", side_effect=[self.draft, {"approved": True, "reasons": []}]):
            return generate_for_slot(self.config, self.page, slot, self.store)

    def request(self, path, method="GET", user_agent="test-browser"):
        result = {}
        def start(status, headers):
            result.update(status=status, headers=dict(headers))
        result["body"] = b"".join(create_app(self.config)({"PATH_INFO": path,
            "REQUEST_METHOD": method, "HTTP_USER_AGENT": user_agent}, start))
        return result

    def test_sourced_draft_render_affiliate_bio_and_commissions(self):
        post_id = self.generate()
        post = self.store.get(post_id)
        self.assertEqual(post["status"], "ready")
        self.assertEqual(post["offer_id"], "workflow-tool")
        self.assertTrue(post["caption"].startswith("Ad — I may earn a commission"))
        with Image.open(post["image_path"]) as image:
            self.assertEqual(image.size, (1080, 1350))
            self.assertEqual(image.mode, "RGB")
        payload = json.loads(post["payload"])
        self.assertTrue(payload["layout"]["disclosure"])
        self.assertEqual(self.request(f"/go/{post_id}")["status"], "404 Not Found")
        self.assertEqual(self.request(f"/media/{post_id}.jpg")["status"], "200 OK")
        self.store.update(post_id, status="published", media_id="12345")
        self.assertIn(b"Explore Workflow Tool", self.request("/pages/operator-daily")["body"])
        response = self.request(f"/go/{post_id}")
        self.assertEqual(response["status"], "302 Found")
        self.assertIn("ref=owner", response["headers"]["Location"])
        self.assertIn("subid=" + post_id, response["headers"]["Location"])
        self.request(f"/go/{post_id}", method="HEAD")
        self.request(f"/go/{post_id}", user_agent="SomeBot")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM clicks").fetchone()[0], 1)
        csv = self.root / "commissions.csv"
        csv.write_text(f"external_id,post_id,amount,currency,status\nnetwork-1,{post_id},12.34,USD,paid\n")
        self.assertEqual(import_commissions(self.store, csv), 1)
        self.assertEqual(import_commissions(self.store, csv), 1)
        self.assertEqual(self.store.db.execute("SELECT sum(amount_cents),count(*) FROM commissions").fetchone()[:], (1234, 1))

    def test_generation_uses_same_page_offer_history_for_equal_matches(self):
        self.page["affiliate_every_n_posts"] = 4
        other = {**self.offer, "id": "second-workflow-tool",
                 "name": "Second Workflow Tool", "url": "https://example.com/second"}
        self.config["offers"].append(other)
        self.assertTrue(self.store.add({
            "id": "3333333333333333", "page_id": self.page["id"],
            "slot": "2026-10-03T17:30:00+00:00",
            "source_url": "https://example.com/prior-affiliate",
            "content_hash": "prior-affiliate", "status": "published",
            "payload": {"offer": self.offer}, "image_path": "",
            "caption": "Prior promotion", "offer_id": self.offer["id"],
        }))
        post_id = self.generate()
        post = self.store.get(post_id)
        self.assertEqual(post["offer_id"], other["id"])
        self.assertTrue(post["caption"].startswith("Ad — I may earn a commission"))
        self.assertEqual(json.loads(post["payload"])["offer"]["id"], other["id"])

    def test_takeaway_generation_persists_choice_and_recovers_without_new_llm_call(self):
        self.page["creative"]["formats"] = ["takeaway"]
        self.draft["caption"] += " Teams can inspect each workflow before running it."
        self.draft["takeaway"] = "Teams can inspect each workflow before running it."
        self.draft["claims"].append({"claim": self.draft["takeaway"],
                                      "evidence_quote": "Teams can inspect each workflow before running it.",
                                      "source_url": self.article["url"]})
        slot = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        with (patch("faceless_ig.engine.discover", return_value=[self.article]),
              patch("faceless_ig.content._llm_json", side_effect=[self.draft, {"approved": True, "reasons": []}]),
              patch("faceless_ig.engine.render_card", side_effect=ValueError("simulated renderer failure"))):
            with self.assertRaisesRegex(ValueError, "simulated renderer failure"):
                generate_for_slot(self.config, self.page, slot, self.store)
        checkpoint = self.store.db.execute("SELECT record FROM generation_checkpoints WHERE page_id=? AND slot=?",
                                            (self.page["id"], slot)).fetchone()
        record = json.loads(checkpoint[0])
        self.assertEqual(record["stage"], "verified")
        self.assertEqual(record["format_id"], "takeaway")
        with patch("faceless_ig.content._llm_json", side_effect=AssertionError("verified copy must be reused")):
            post_id = generate_for_slot(self.config, self.page, slot, self.store)
        self.assertIsNotNone(post_id)
        post = self.store.get(post_id)
        layout = json.loads(post["payload"])["layout"]
        self.assertEqual(layout["format_id"], "takeaway")
        self.assertEqual(" ".join(layout["highlight_lines"]), self.draft["takeaway"].upper())
        self.assertIn(self.draft["takeaway"], post["caption"])
        self.assertIsNone(self.store.db.execute("SELECT record FROM generation_checkpoints WHERE page_id=? AND slot=?",
                                                  (self.page["id"], slot)).fetchone())

    def test_private_state_and_traversal_not_served(self):
        for path in ("/state.sqlite3", "/media/../state.sqlite3", "/exports/test.json", "/.env"):
            self.assertEqual(self.request(path)["status"], "404 Not Found")

    def test_commission_id_cannot_be_reassigned(self):
        with self.store.db:
            for index in (1, 2):
                self.store.db.execute("UPDATE posts SET status='published',media_id=?,offer_id=?,payload=? WHERE id=?",
                    (str(100 + index), self.offer["id"], json.dumps({"offer": self.offer}), str(index) * 16))
        csv = self.root / "commissions.csv"
        csv.write_text("external_id,post_id,amount,currency,status\nnetwork-1,1111111111111111,12.34,USD,pending\n")
        import_commissions(self.store, csv)
        csv.write_text("external_id,post_id,amount,currency,status\nnetwork-1,2222222222222222,12.34,USD,paid\n")
        with self.assertRaises(ValueError):
            import_commissions(self.store, csv)
        self.assertEqual(self.store.db.execute("SELECT post_id,status FROM commissions").fetchone()[:],
                         ("1111111111111111", "pending"))


if __name__ == "__main__":
    unittest.main()
