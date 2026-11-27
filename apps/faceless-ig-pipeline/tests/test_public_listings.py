"""Public card listings select only eligible rows before Python hydration."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from faceless_ig.store import Store
from faceless_ig.web import create_app


class PublicListingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.pages = [
            {"id": "alpha", "brand": "Alpha", "enabled": True, "allowed_domains": ["example.com"]},
            {"id": "bravo", "brand": "Bravo", "enabled": True, "allowed_domains": ["example.com"]},
            {"id": "hidden", "brand": "Hidden", "enabled": False, "allowed_domains": ["example.com"]},
        ]
        self.config = {"data_dir": str(self.root), "pages": self.pages, "offers": [],
                       "funnel_tracking": {"enabled": False}}
        self.origin = datetime(2026, 9, 1, tzinfo=timezone.utc)

    def bulk_insert(self, size=600):
        """Alternate published, queued, disabled and corrupt/unsuitable JSON."""
        created = []
        with self.store.db:
            for i in range(size):
                page = ("hidden" if i % 7 == 0 else "alpha" if i % 2 else "bravo")
                status = "ready" if i % 11 == 0 else "published"
                payload = ("not-json" if i % 13 == 0 else
                           json.dumps({"draft": []}) if i % 17 == 0 else
                           json.dumps({"draft": {"headline": f"Headline {i}", "caption": "Detail"}}))
                slot = (self.origin + timedelta(minutes=i)).isoformat()
                post_id = f"{i+10000:016x}"
                self.store.db.execute("""INSERT INTO posts
                    (id,page_id,slot,source_url,content_hash,status,payload,image_path,caption,offer_id,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (post_id, page, slot, f"https://example.com/{i}", f"hash-{i}",
                     status, payload, "", "", None, slot, slot))
                if (page != "hidden" and status == "published" and payload.startswith('{"draft": {')):
                    created.append((slot, post_id, page))
        return sorted(created, key=lambda row: (row[0], row[1]), reverse=True)

    def request(self, path):
        response = {}
        def start_response(status, headers):
            response["status"] = status
            response["headers"] = dict(headers)
        result = create_app(self.config)({"REQUEST_METHOD": "GET", "PATH_INFO": path}, start_response)
        response["body"] = b"".join(result).decode()
        return response

    def test_large_mixed_history_returns_only_thirty_valid_hydrated_rows(self):
        expected = self.bulk_insert()
        queries = []
        self.store.db.set_trace_callback(queries.append)
        try:
            result = self.store.published_listing(["alpha", "bravo"], limit=30)
        finally:
            self.store.db.set_trace_callback(None)
        self.assertEqual([post["id"] for post in result], [row[1] for row in expected[:30]])
        self.assertEqual(len(result), 30)
        self.assertEqual(len([query for query in queries if "SELECT * FROM posts" in query]), 1)
        query = next(query for query in queries if "SELECT * FROM posts" in query)
        self.assertIn("LIMIT 30", query)
        self.assertIn("json_valid(payload)", query)
        self.assertIn("status='published'", query)
        self.assertNotIn("not-json", "".join(post["payload"] for post in result))

    def test_public_routes_preserve_visible_cards_when_newer_rows_are_ineligible(self):
        expected = self.bulk_insert()
        with patch.object(Store, "rows", side_effect=AssertionError("unbounded listing used")):
            homepage = self.request("/")
            self.assertEqual(homepage["status"], "200 OK")
            for slot, post_id, page in expected[:30]:
                self.assertIn(f"/posts/{post_id}", homepage["body"])
            for _, post_id, _ in expected[30:50]:
                self.assertNotIn(f"/posts/{post_id}", homepage["body"])
            for page_id in ("alpha", "bravo"):
                response = self.request(f"/pages/{page_id}")
                self.assertEqual(response["status"], "200 OK")
                chosen = [item for item in expected if item[2] == page_id][:30]
                for _, post_id, _ in chosen:
                    self.assertIn(f"/posts/{post_id}", response["body"])
                other = "alpha" if page_id == "bravo" else "bravo"
                self.assertNotIn(f"/posts/{next(item[1] for item in expected if item[2] == other)}", response["body"])
            self.assertEqual(self.request("/pages/hidden")["status"], "404 Not Found")

    def test_shared_slot_is_stably_ordered_and_empty_selection_is_safe(self):
        slot = self.origin.isoformat()
        payload = {"draft": {"headline": "Identical slot"}}
        self.store.add({"id": "000000000000000a", "page_id": "alpha", "slot": slot,
                        "source_url": "https://example.com/a", "content_hash": "a", "status": "published",
                        "payload": payload, "image_path": "", "caption": "", "offer_id": None})
        self.store.add({"id": "000000000000000b", "page_id": "bravo", "slot": slot,
                        "source_url": "https://example.com/b", "content_hash": "b", "status": "published",
                        "payload": payload, "image_path": "", "caption": "", "offer_id": None})
        self.assertEqual([row["id"] for row in self.store.published_listing(["alpha", "bravo"])],
                         ["000000000000000b", "000000000000000a"])
        self.assertEqual(self.store.published_listing([]), [])
        self.assertEqual(self.request("/pages/not-configured")["status"], "404 Not Found")
        cfg = {**self.config, "pages": []}
        result = {}
        b = b"".join(create_app(cfg)({"REQUEST_METHOD": "GET", "PATH_INFO": "/"},
                                     lambda status, headers: result.update(status=status)))
        self.assertEqual(result["status"], "200 OK")
        self.assertNotIn("Identical slot", b.decode())
        for invalid in (0, -1, 1.0, True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.published_listing(["alpha"], limit=invalid)


if __name__ == "__main__":
    unittest.main()
