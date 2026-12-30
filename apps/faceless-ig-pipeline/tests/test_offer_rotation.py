"""Approved offer rotation is relevance-first, page-local and deterministic."""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from faceless_ig.affiliate import offer_matches_snapshot, select_offer
from faceless_ig.store import Store


class OfferRotationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.page = {"id": "operator", "affiliate_every_n_posts": 5}
        self.offers = [
            self.offer("alpha"), self.offer("beta"), self.offer("gamma"),
        ]
        self.config = {"offers": self.offers}
        self.draft = {"tags": ["automation", "workflow"]}
        self.slot = "2026-10-27T17:30:00+00:00"

    @staticmethod
    def offer(name, **changes):
        return {
            "id": name, "name": name.upper(), "url": f"https://example.com/{name}",
            "approved": True, "enabled": True, "page_ids": ["operator"],
            "tags": ["automation"], **changes,
        }

    def add_post(self, number, offer_id, status="published", page_id="operator",
                 slot=None):
        self.assertTrue(self.store.add({
            "id": f"{number:016x}", "page_id": page_id,
            "slot": slot or f"2026-10-{number:02}T17:30:00+00:00",
            "source_url": f"https://example.com/article/{number}",
            "content_hash": f"{page_id}-{number}", "status": status,
            "payload": {"offer": {"id": offer_id} if offer_id else None},
            "image_path": "", "caption": "", "offer_id": offer_id,
        }))

    def choose(self, sequence=5):
        history = self.store.recent_offer_ids("operator", before_slot=self.slot)
        return select_offer(self.config, self.page, self.draft, sequence, history)

    def test_zero_history_defaults_to_lexical_id_independent_of_config_order(self):
        self.assertEqual(self.choose()["id"], "alpha")
        self.config["offers"].reverse()
        self.assertEqual(self.choose()["id"], "alpha")

    def test_equal_tier_rotates_away_from_recently_used_offer(self):
        self.add_post(1, "alpha")
        self.assertEqual(self.choose()["id"], "beta")
        self.add_post(2, "beta")
        self.assertEqual(self.choose()["id"], "gamma")
        self.add_post(3, "gamma")
        # All counts tie: alpha was last used longest ago.
        self.assertEqual(self.choose()["id"], "alpha")
        self.add_post(4, "alpha")
        self.assertEqual(self.choose()["id"], "beta")

    def test_stronger_relevance_outranks_rarely_used(self):
        self.config["offers"][0]["tags"] = ["automation", "workflow"]
        self.add_post(1, "alpha")
        self.add_post(2, "alpha")
        self.add_post(3, "alpha")
        self.assertEqual(self.choose()["id"], "alpha")

    def test_revoked_expired_and_wrong_page_never_enter_rotation(self):
        self.config["offers"][0]["approved"] = False
        self.config["offers"][1]["valid_until"] = "2020-01-01"
        self.config["offers"][2]["page_ids"] = ["other"]
        self.assertIsNone(self.choose())
        self.config["offers"][0]["approved"] = True
        self.assertEqual(self.choose()["id"], "alpha")
        self.assertIsNone(self.choose(sequence=4))
        self.assertIsNone(select_offer(self.config, self.page, {"tags": ["unrelated"]},
                                       5, ["alpha"]))

    def test_history_excludes_other_pages_nonpublic_and_future_slots(self):
        self.add_post(1, "alpha", "ready")
        self.add_post(2, "beta", "container_ready")
        self.add_post(3, "gamma", "publish_unknown")
        self.add_post(4, "beta", "blocked")
        self.add_post(5, "beta", "missed")
        self.add_post(6, "alpha", "published", page_id="different-page")
        self.add_post(7, None, "published")
        self.add_post(8, "alpha", "published", slot="2026-10-28T17:30:00+00:00")
        history = self.store.recent_offer_ids("operator", before_slot=self.slot)
        self.assertEqual(history, ["gamma", "beta", "alpha"])
        self.assertEqual(self.choose()["id"], "alpha")
        self.assertEqual(self.store.recent_offer_ids("operator", before_slot=self.slot, limit=2),
                         ["gamma", "beta"])

    def test_history_is_bounded_and_repeated_reads_are_stable(self):
        for n in range(1, 46):
            slot = f"2026-10-27T{n//60:02}:{n%60:02}:00+00:00"
            self.add_post(n, "alpha" if n % 2 else "beta", "ready", slot=slot)
        first = self.store.recent_offer_ids("operator", before_slot=self.slot)
        self.assertEqual(len(first), 30)
        self.assertEqual(first, self.store.recent_offer_ids("operator", before_slot=self.slot))
        self.assertEqual(self.choose()["id"], self.choose()["id"])
        for value in (0, -1, 101, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.recent_offer_ids("operator", before_slot=self.slot, limit=value)

    def test_saved_offer_snapshot_is_not_rewritten_by_rotation(self):
        original = copy.deepcopy(self.offers[0])
        self.add_post(1, original["id"])
        self.assertEqual(self.choose()["id"], "beta")
        self.assertTrue(offer_matches_snapshot(original, {"offer": original}))
        edited = {**original, "url": "https://example.com/new-product"}
        self.assertFalse(offer_matches_snapshot(edited, {"offer": original}))


if __name__ == "__main__":
    unittest.main()
