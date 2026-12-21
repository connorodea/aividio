"""Public landing/access rules and honest aggregate request coverage."""

import copy
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from faceless_ig.funnel import build_funnel_report, record_request, sync_tracking
from faceless_ig.store import Store
from faceless_ig.web import create_app


class FunnelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "state.sqlite3")
        self.addCleanup(self.store.close)
        self.post_id = "0000000000000001"
        self.offer = {"id": "tool", "name": "Useful Tool", "url": "https://merchant.example/product",
                      "enabled": True, "approved": True, "allow_redirect": True,
                      "page_ids": ["operator"], "tags": ["workflow"]}
        self.page = {"id": "operator", "brand": "Operator Daily", "enabled": True,
                     "allowed_domains": ["example.com"]}
        self.cfg = {"data_dir": str(self.root), "pages": [self.page], "offers": [self.offer]}
        self.payload = {"draft": {"headline": "Useful <context>", "highlight": "BUILD & TEST",
                                  "caption": "Check <inputs> before automating.\nThen review the result.",
                                  "source_title": "A source & its evidence"},
                        "offer": copy.deepcopy(self.offer),
                        "photo": {"source_url": "https://www.pexels.com/photo/desk-123/",
                                  "credit": "Photo by <A & B> on Pexels"}}
        self.store.add({"id": self.post_id, "page_id": "operator", "status": "published",
                        "slot": "2026-10-01T09:00:00+00:00", "content_hash": "hash",
                        "source_url": "https://example.com/saved-source?edition=1",
                        "payload": self.payload, "image_path": "", "caption": "caption", "offer_id": "tool"})
        self.store.update(self.post_id, media_id="123")
        (self.root / "media").mkdir()
        (self.root / "media" / f"{self.post_id}.jpg").write_bytes(b"example-media")
        self.time = datetime(2026, 10, 1, tzinfo=timezone.utc)

    def request(self, path, *, method="GET", config=None, **headers):
        result = {}

        def start_response(status, response_headers):
            result.update(status=status, headers=dict(response_headers))

        environ = {"REQUEST_METHOD": method, "PATH_INFO": path,
                   "HTTP_USER_AGENT": "Example browser", **headers}
        result["body"] = b"".join(create_app(config or self.cfg)(environ, start_response)).decode()
        return result

    def counts(self):
        return {row["kind"]: row["request_count"] for row in self.store.db.execute("SELECT * FROM funnel_counts")}

    def test_published_post_shows_escaped_context_source_offer_and_photo_credit(self):
        response = self.request(f"/posts/{self.post_id}")
        self.assertEqual(response["status"], "200 OK")
        for expected in ("Useful &lt;context&gt;", "Check &lt;inputs&gt;", "BUILD &amp; TEST",
                         "A source &amp; its evidence", f'href="/read/{self.post_id}"',
                         f'href="/go/{self.post_id}"', f'src="/media/{self.post_id}.jpg"',
                         "Affiliate link — we may earn a commission.",
                         "Photo by &lt;A &amp; B&gt; on Pexels", 'rel="sponsored nofollow noopener"'):
            self.assertIn(expected, response["body"])
        self.assertNotIn("<context>", response["body"])
        self.assertEqual(response["headers"]["Cache-Control"], "no-store")
        self.assertEqual(self.counts(), {"post_view": 1})

    def test_bio_exposes_accessible_per_post_context_link(self):
        response = self.request("/pages/operator")
        self.assertEqual(response["status"], "200 OK")
        self.assertIn(f'href="/posts/{self.post_id}"', response["body"])
        self.assertIn('aria-label="Read context and sources for Useful &lt;context&gt;"', response["body"])
        self.assertIn("Read context and sources", response["body"])
        self.assertEqual(self.counts(), {})

    def test_queued_media_remains_reachable_but_post_and_outbound_links_are_private(self):
        self.store.update(self.post_id, status="ready")
        for route in ("posts", "read", "go"):
            with self.subTest(route=route):
                self.assertEqual(self.request(f"/{route}/{self.post_id}")["status"], "404 Not Found")
        self.assertEqual(self.request(f"/media/{self.post_id}.jpg")["status"], "200 OK")
        self.assertNotIn(f"/posts/{self.post_id}", self.request("/")["body"])
        self.assertEqual(self.counts(), {})

    def test_disabled_or_unknown_pages_hide_every_public_route_and_offer(self):
        for changes in ({"pages": [{**self.page, "enabled": False}]}, {"pages": []}):
            cfg = {**self.cfg, **changes}
            for path in (f"/posts/{self.post_id}", f"/read/{self.post_id}",
                         f"/go/{self.post_id}", f"/media/{self.post_id}.jpg", "/pages/operator"):
                with self.subTest(changes=changes, path=path):
                    self.assertEqual(self.request(path, config=cfg)["status"], "404 Not Found")
            homepage = self.request("/", config=cfg)["body"]
            self.assertNotIn("Useful Tool", homepage)
            self.assertNotIn(self.post_id, homepage)
        self.assertEqual(self.counts(), {})

    def test_expired_revoked_and_retargeted_offers_disappear_from_existing_post(self):
        for change in ({"approved": False}, {"enabled": False}, {"valid_until": "2020-01-01"},
                       {"page_ids": []}, {"url": "https://merchant.example/another-product"},
                       {"name": "Another product"}):
            cfg = {**self.cfg, "offers": [{**self.offer, **change}]}
            with self.subTest(change=change):
                self.assertNotIn("Explore Useful Tool", self.request(f"/posts/{self.post_id}", config=cfg)["body"])
                self.assertEqual(self.request(f"/go/{self.post_id}", config=cfg)["status"], "404 Not Found")

    def test_source_redirect_uses_only_saved_destination_and_validates_allowlist(self):
        response = self.request(f"/read/{self.post_id}", QUERY_STRING="url=https://attacker.example/redirect")
        self.assertEqual(response["status"], "302 Found")
        self.assertEqual(response["headers"]["Location"], "https://example.com/saved-source?edition=1")
        self.assertEqual(self.counts(), {"source_click": 1})
        for source in ("http://example.com/article", "javascript:alert(1)", "https://attacker.example/article",
                       "https://example.com.attacker.example/article", "https://127.0.0.1/article",
                       "https://name:password@example.com/article", "https://example.com:8443/article",
                       "https://example.com/\r\nLocation: https://attacker.example", "https://example.com\\@attacker.example"):
            with self.subTest(source=source):
                with self.store.db:
                    self.store.db.execute("UPDATE posts SET source_url=? WHERE id=?", (source, self.post_id))
                self.assertEqual(self.request(f"/read/{self.post_id}")["status"], "404 Not Found")
                self.assertNotIn(f'href="/read/{self.post_id}"', self.request(f"/posts/{self.post_id}")["body"])
        self.assertEqual(self.counts()["source_click"], 1)

    def test_only_eligible_get_requests_are_counted_and_legacy_offer_count_is_preserved(self):
        for route in ("posts", "read", "go"):
            self.request(f"/{route}/{self.post_id}")
            self.assertEqual(self.request(f"/{route}/{self.post_id}", method="HEAD")["body"], "")
            for headers in ({"HTTP_USER_AGENT": "SomeBot"}, {"HTTP_USER_AGENT": "facebookexternalhit/1.0"},
                            {"HTTP_PURPOSE": "prefetch"}, {"HTTP_SEC_PURPOSE": "prefetch;prerender"},
                            {"HTTP_X_MOZ": "prefetch"}, {"HTTP_DNT": "1"}, {"HTTP_SEC_GPC": "1"}):
                self.request(f"/{route}/{self.post_id}", **headers)
        self.assertEqual(self.counts(), {"post_view": 1, "source_click": 1, "offer_click": 1})
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM clicks").fetchone()[0], 1)
        self.assertEqual(self.request(f"/posts/{self.post_id}", method="POST")["status"], "405 Method Not Allowed")
        for table in ("funnel_state", "funnel_periods", "funnel_counts", "clicks"):
            columns = {row[1] for row in self.store.db.execute(f"PRAGMA table_info({table})")}
            self.assertFalse(columns & {"ip", "ip_address", "cookie", "fingerprint", "referrer", "user_agent"})

    def test_explicit_opt_out_keeps_content_and_redirects_without_recording_requests(self):
        cfg = {**self.cfg, "funnel_tracking": {"enabled": False}}
        self.assertEqual(self.request(f"/posts/{self.post_id}", config=cfg)["status"], "200 OK")
        self.assertEqual(self.request(f"/read/{self.post_id}", config=cfg)["status"], "302 Found")
        self.assertEqual(self.request(f"/go/{self.post_id}", config=cfg)["status"], "302 Found")
        self.assertEqual(self.counts(), {})
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM clicks").fetchone()[0], 0)
        report = build_funnel_report(self.store)
        self.assertFalse(report["tracking_enabled"])
        self.assertIsNone(report["measurement_started_at"])
        self.assertEqual(report["posts"][0]["measurement_status"], "tracking_disabled")
        self.assertEqual(report["posts"][0]["current_period_requests"],
                         {"post_view": None, "source_click": None, "offer_click": None})

    def test_tracking_setup_failure_cannot_block_public_read_only_routes(self):
        # A failed optional initialization is not authority to disclose a
        # draft, change the source destination or skip affiliate eligibility.
        with patch("faceless_ig.web.sync_tracking", side_effect=sqlite3.OperationalError("private URL and SQL data")):
            with self.assertLogs("faceless_ig.web", level="WARNING") as logs:
                expected = {f"/posts/{self.post_id}": "200 OK",
                            f"/read/{self.post_id}": "302 Found",
                            f"/go/{self.post_id}": "302 Found",
                            f"/media/{self.post_id}.jpg": "200 OK",
                            "/pages/operator": "200 OK", "/": "200 OK"}
                for path, status in expected.items():
                    self.assertEqual(self.request(path)["status"], status, path)
                self.assertEqual(self.request(f"/read/{self.post_id}")["headers"]["Location"],
                                 "https://example.com/saved-source?edition=1")
        self.assertIn("operation=sync_tracking error_type=OperationalError", " ".join(logs.output))
        self.assertNotIn("private URL", " ".join(logs.output))
        self.assertEqual(self.counts(), {"post_view": 1, "source_click": 2, "offer_click": 1})

    def test_counter_write_failure_does_not_block_valid_content_or_redirects(self):
        with patch("faceless_ig.web.record_request", side_effect=sqlite3.OperationalError("secret request parameter")):
            with self.assertLogs("faceless_ig.web", level="WARNING") as logs:
                post = self.request(f"/posts/{self.post_id}")
                source = self.request(f"/read/{self.post_id}")
                affiliate = self.request(f"/go/{self.post_id}")
        self.assertEqual(post["status"], "200 OK")
        self.assertIn("Useful &lt;context&gt;", post["body"])
        self.assertEqual(source["status"], "302 Found")
        self.assertEqual(source["headers"]["Location"], "https://example.com/saved-source?edition=1")
        self.assertEqual(affiliate["status"], "302 Found")
        self.assertEqual(affiliate["headers"]["Location"], "https://merchant.example/product")
        self.assertEqual(self.counts(), {})  # Unobserved traffic is NOT an observed zero.
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM clicks").fetchone()[0], 0)
        self.assertTrue(all("operation=record_request error_type=OperationalError" in item for item in logs.output))
        self.assertNotIn("secret", " ".join(logs.output))

    def test_failing_measurement_never_disables_destination_and_post_guards(self):
        with patch("faceless_ig.web.sync_tracking", side_effect=RuntimeError("private configuration")):
            with patch("faceless_ig.web.record_request", side_effect=RuntimeError("private counter")):
                self.assertEqual(self.request(f"/read/{self.post_id}")["status"], "302 Found")
                self.assertEqual(self.request(f"/go/{self.post_id}")["status"], "302 Found")
                cfg = {**self.cfg, "offers": [{**self.offer, "approved": False}]}
                self.assertEqual(self.request(f"/go/{self.post_id}", config=cfg)["status"], "404 Not Found")
                with self.store.db:
                    self.store.db.execute("UPDATE posts SET source_url=? WHERE id=?",
                                          ("https://attacker.example/redirect", self.post_id))
                self.assertEqual(self.request(f"/read/{self.post_id}")["status"], "404 Not Found")
                self.store.update(self.post_id, status="ready")
                for prefix in ("posts", "read", "go"):
                    self.assertEqual(self.request(f"/{prefix}/{self.post_id}")["status"], "404 Not Found")
        self.assertIsNone(self.store.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='funnel_counts'").fetchone())

    def test_concurrent_requests_do_not_lose_increments_or_split_activation_period(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(lambda _: self.request(f"/go/{self.post_id}"), range(16)))
        self.assertEqual({response["status"] for response in responses}, {"302 Found"})
        self.assertEqual(self.counts()["offer_click"], 16)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM clicks").fetchone()[0], 16)
        self.assertEqual(len(build_funnel_report(self.store)["coverage_periods"]), 1)

    def test_unobserved_counts_are_unknown_and_activation_does_not_backfill_history(self):
        before = build_funnel_report(self.store, now=self.time)
        self.assertIsNone(before["tracking_enabled"])
        self.assertIsNone(before["posts"][0]["current_period_requests"]["post_view"])
        self.assertIsNone(before["posts"][0]["recorded_requests_across_tracking_periods"]["source_click"])
        active = build_funnel_report(self.store, enabled=True, now=self.time + timedelta(hours=1))
        self.assertEqual(active["measurement_started_at"], (self.time + timedelta(hours=1)).isoformat())
        self.assertEqual(active["posts"][0]["current_period_requests"],
                         {"post_view": 0, "source_click": 0, "offer_click": 0})
        self.assertEqual(len(active["coverage_periods"]), 1)

    def test_disable_and_resume_keep_distinct_intervals_and_historical_counts(self):
        sync_tracking(self.store, True, self.time)
        self.assertTrue(record_request(self.store, self.post_id, "post_view", {}, enabled=True,
                                       now=self.time + timedelta(minutes=1)))
        paused = build_funnel_report(self.store, enabled=False, now=self.time + timedelta(hours=1))
        self.assertIsNone(paused["posts"][0]["current_period_requests"]["post_view"])
        self.assertEqual(paused["posts"][0]["recorded_requests_across_tracking_periods"]["post_view"], 1)
        self.assertIsNotNone(paused["coverage_periods"][0]["ended_at"])
        self.assertFalse(record_request(self.store, self.post_id, "post_view", {}, enabled=False,
                                        now=self.time + timedelta(hours=2)))
        resumed = build_funnel_report(self.store, enabled=True, now=self.time + timedelta(hours=3))
        self.assertEqual(len(resumed["coverage_periods"]), 2)
        self.assertEqual(resumed["posts"][0]["current_period_requests"]["post_view"], 0)
        self.assertEqual(resumed["posts"][0]["recorded_requests_across_tracking_periods"]["post_view"], 1)

    def test_unpublished_post_never_inherits_zero_from_unrelated_tracking_periods(self):
        self.store.update(self.post_id, status="ready")
        sync_tracking(self.store, True, self.time)
        active = build_funnel_report(self.store, now=self.time + timedelta(minutes=1))["posts"][0]
        self.assertEqual(active["measurement_status"], "not_published")
        self.assertTrue(all(value is None for value in active["current_period_requests"].values()))
        self.assertTrue(all(value is None for value in active["recorded_requests_across_tracking_periods"].values()))
        closed = build_funnel_report(self.store, enabled=False, now=self.time + timedelta(hours=1))["posts"][0]
        self.assertTrue(all(value is None for value in closed["recorded_requests_across_tracking_periods"].values()))

    def test_direct_affiliate_link_remains_unmeasured(self):
        payload = copy.deepcopy(self.payload)
        payload["offer"]["allow_redirect"] = False
        with self.store.db:
            self.store.db.execute("UPDATE posts SET payload=? WHERE id=?", (json.dumps(payload), self.post_id))
        cfg = {**self.cfg, "offers": [{**self.offer, "allow_redirect": False}]}
        response = self.request(f"/posts/{self.post_id}", config=cfg)
        self.assertIn('href="https://merchant.example/product"', response["body"])
        self.assertNotIn(f'href="/go/{self.post_id}"', response["body"])
        self.assertEqual(self.request(f"/go/{self.post_id}", config=cfg)["status"], "404 Not Found")
        row = build_funnel_report(self.store)["posts"][0]
        self.assertIsNone(row["current_period_requests"]["offer_click"])
        self.assertEqual(row["request_availability"]["offer_click"], "direct_link_not_measured")

    def test_strict_flag_and_monotonic_timezone_aware_observation(self):
        with self.assertRaises(ValueError):
            sync_tracking(self.store, "false", self.time)
        with self.assertRaises(ValueError):
            sync_tracking(self.store, True, self.time.replace(tzinfo=None))
        sync_tracking(self.store, True, self.time)
        with self.assertRaisesRegex(ValueError, "backwards"):
            sync_tracking(self.store, False, self.time - timedelta(seconds=1))
        with self.assertRaises(ValueError):
            record_request(self.store, self.post_id, "sale", {}, enabled=True)
        self.assertIsNone(build_funnel_report(self.store, now=self.time)["coverage_periods"][0]["ended_at"])


if __name__ == "__main__":
    unittest.main()
