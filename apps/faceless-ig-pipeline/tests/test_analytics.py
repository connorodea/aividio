import csv
import json
import tempfile
import unittest
from pathlib import Path

from faceless_ig.affiliate import import_commissions
from faceless_ig.analytics import build_report, export_report, record_insights
from faceless_ig.funnel import record_request
from faceless_ig.store import Store


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "state.sqlite3")
        self.add_post(1)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def add_post(self, index, offer="tool", page="operator"):
        post_id = f"{index:016x}"
        self.store.add({"id": post_id, "page_id": page, "slot": f"2026-10-{index:02d}T00:00:00+00:00",
            "source_url": f"https://example.com/{index}", "content_hash": str(index), "status": "published",
            "payload": {"offer": {"id": offer, "approved": True}, "draft": {"headline": "Useful workflow"}},
            "image_path": "", "caption": "", "offer_id": offer})
        self.store.update(post_id, media_id=str(100 + index))
        return post_id

    def insights(self, metrics, when="2026-10-20T00:00:00Z", post_id="0000000000000001"):
        return record_insights(self.store, post_id, {"media_id": str(100 + int(post_id, 16)),
            "metrics": metrics, "available": [k for k, v in metrics.items() if v is not None],
            "unavailable": [k for k, v in metrics.items() if v is None], "fetched_at": when})

    def commissions(self, rows):
        path = self.root / "commissions.csv"
        path.write_text("external_id,post_id,amount,currency,status\n" + rows)
        import_commissions(self.store, path)

    def test_missing_metrics_differ_from_zero_and_latest_uses_observation_time(self):
        first = self.insights({"reach": 100, "saved": 0, "shares": None})
        self.assertEqual(first, self.insights({"reach": 100, "saved": 0, "shares": None}))
        self.insights({"reach": 70, "saved": 5, "shares": 2}, "2026-10-19T00:00:00Z")
        row = build_report(self.store)["posts"][0]
        self.assertEqual(row["metrics"]["saved"], 0)
        self.assertIsNone(row["metrics"]["shares"])
        self.assertEqual(row["ratios"]["saved_per_reached_account"], 0)
        self.assertIsNone(row["ratios"]["shares_per_reached_account"])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM media_metrics").fetchone()[0], 2)

    def test_invalid_or_wrong_media_data_is_rejected(self):
        for value in (True, -1, float("nan"), float("inf"), "3", {}, 10**1000):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.insights({"reach": value})
        with self.assertRaisesRegex(ValueError, "media ID"):
            record_insights(self.store, "0000000000000001", {"media_id": "999", "metrics": {"reach": 2}})
        with self.assertRaisesRegex(ValueError, "availability"):
            record_insights(self.store, "0000000000000001", {"metrics": {"reach": None}, "available": ["reach"]})

    def test_nonpublished_and_naive_timestamp_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "timezone"):
            self.insights({"reach": 1}, "2026-10-20T00:00:00")
        self.store.update("0000000000000001", status="ready")
        with self.assertRaisesRegex(ValueError, "published"):
            self.insights({"reach": 1})

    def test_ratios_with_zero_or_missing_denominators_remain_unknown(self):
        self.insights({"reach": 0, "saved": 0, "shares": 0})
        report = build_report(self.store)
        self.assertIsNone(report["posts"][0]["ratios"]["saved_per_reached_account"])
        self.assertEqual(report["offer_results"][0]["comparison_status"], "insufficient_data")
        self.assertEqual(report["comparisons"], [])

    def test_reversed_transactions_are_excluded_without_double_subtraction(self):
        self.commissions("sale,0000000000000001,12.34,USD,paid\nother,0000000000000001,5.00,EUR,approved\n")
        self.commissions("sale,0000000000000001,12.34,USD,reversed\n")
        totals = {x["currency"]: x for x in build_report(self.store)["imported_commissions"]}
        self.assertEqual(totals["USD"]["paid_cents"], 0)
        self.assertEqual(totals["USD"]["reversed_cents"], 1234)
        self.assertEqual(totals["EUR"]["approved_cents"], 500)
        self.assertEqual(totals["EUR"]["paid_cents"], 0)

    def test_legacy_invalid_attribution_is_excluded_and_reported(self):
        self.store.update("0000000000000001", status="missed")
        with self.store.db:
            self.store.db.execute("INSERT INTO commissions VALUES(?,?,?,?,?,?)",
                ("legacy-bad", "0000000000000001", 999, "USD", "paid", "2026-10-10T00:00:00+00:00"))
        report = build_report(self.store)
        self.assertEqual(report["imported_commissions"], [])
        self.assertEqual(len(report["attribution_issues"]), 1)

    def test_offer_comparisons_require_observed_sample_and_same_page_currency(self):
        self.add_post(2, offer="other-tool")
        self.add_post(3, offer="separate", page="another-page")
        self.commissions("a,0000000000000001,10.00,USD,paid\nb,0000000000000002,20.00,USD,paid\nc,0000000000000003,50.00,USD,paid\n")
        self.assertEqual(build_report(self.store)["comparisons"], [])
        report = build_report(self.store, min_published_posts=1, min_paid_transactions=1)
        self.assertEqual(len(report["comparisons"]), 1)
        self.assertEqual(report["comparisons"][0]["offers"], ["other-tool", "tool"])
        self.assertEqual(report["comparisons"][0]["page_id"], "operator")
        self.assertIn("No automatic strategy change", report["comparisons"][0]["note"])

    def test_json_and_csv_export_preserve_unknowns(self):
        self.insights({"reach": 10, "saved": 0, "shares": None})
        report = build_report(self.store)
        json_path = export_report(report, self.root / "report.json")
        csv_path = export_report(report, self.root / "report.csv")
        self.assertIsNone(json.loads(json_path.read_text())["posts"][0]["metrics"]["shares"])
        with csv_path.open() as handle:
            row = next(csv.DictReader(handle))
        self.assertEqual(row["saved"], "0")
        self.assertEqual(row["shares"], "")

    def test_direct_link_traffic_is_unknown_not_zero(self):
        self.commissions("sale,0000000000000001,12.34,USD,paid\n")
        report = build_report(self.store)
        self.assertIsNone(report["posts"][0]["click_requests"])
        self.assertEqual(report["posts"][0]["observed_click_requests"], 0)
        self.assertEqual(report["posts"][0]["click_tracking"], "not_measured")
        self.assertIsNone(report["offer_results"][0]["paid_cents_per_click_request"])

    def test_partial_tracking_never_produces_complete_click_yield(self):
        self.add_post(2)
        with self.store.db:
            payload = {"offer": {"id": "tool", "approved": True, "allow_redirect": True}}
            self.store.db.execute("UPDATE posts SET payload=? WHERE id=?",
                                 (json.dumps(payload), "0000000000000001"))
            self.store.db.execute("INSERT INTO clicks(at,post_id,offer_id) VALUES(?,?,?)",
                                 ("2026-10-20T00:00:00+00:00", "0000000000000001", "tool"))
        self.commissions("a,0000000000000001,10.00,USD,paid\nb,0000000000000002,20.00,USD,paid\n")
        group = build_report(self.store)["offer_results"][0]
        self.assertEqual(group["observed_click_requests"], 1)
        self.assertFalse(group["click_tracking_complete"])
        self.assertIsNone(group["click_requests"])
        self.assertIsNone(group["paid_cents_per_click_request"])

    def test_funnel_report_distinguishes_unobserved_disabled_and_current_zero(self):
        before = build_report(self.store)
        self.assertEqual(before["schema_version"], "0.3")
        self.assertIsNone(before["funnel"]["measurement_started_at"])
        row = before["posts"][0]["funnel"]
        self.assertEqual(row["measurement_status"], "tracking_not_observed")
        self.assertIsNone(row["current_period_requests"]["post_view"])
        active = build_report(self.store, funnel_tracking_enabled=True)
        self.assertIsNotNone(active["funnel"]["measurement_started_at"])
        self.assertEqual(active["posts"][0]["funnel"]["current_period_requests"]["post_view"], 0)
        self.assertIsNone(active["posts"][0]["funnel"]["current_period_requests"]["offer_click"])
        disabled = build_report(self.store, funnel_tracking_enabled=False)
        self.assertEqual(disabled["posts"][0]["funnel"]["measurement_status"], "tracking_disabled")
        self.assertIsNone(disabled["posts"][0]["funnel"]["current_period_requests"]["post_view"])
        self.assertEqual(disabled["posts"][0]["funnel"]["recorded_requests_across_tracking_periods"]["post_view"], 0)

    def test_legacy_clicks_and_new_interval_do_not_imply_comparable_commission_window(self):
        post_id = "0000000000000001"
        payload = json.loads(self.store.get(post_id)["payload"])
        payload["offer"]["allow_redirect"] = True
        with self.store.db:
            self.store.db.execute("UPDATE posts SET payload=? WHERE id=?", (json.dumps(payload), post_id))
            self.store.db.execute("INSERT INTO clicks(at,post_id,offer_id) VALUES(?,?,?)",
                                 ("2026-10-01T00:00:00+00:00", post_id, "tool"))
        self.commissions("sale,0000000000000001,12.34,USD,paid\n")
        build_report(self.store, funnel_tracking_enabled=True)
        record_request(self.store, post_id, "offer_click", {}, enabled=True)
        report = build_report(self.store)
        self.assertEqual(report["posts"][0]["observed_click_requests"], 2)
        self.assertEqual(report["posts"][0]["funnel"]["current_period_requests"]["offer_click"], 1)
        self.assertEqual(report["posts"][0]["funnel"]["recorded_requests_across_tracking_periods"]["offer_click"], 1)
        self.assertFalse(report["offer_results"][0]["click_tracking_complete"])
        self.assertIsNone(report["offer_results"][0]["paid_cents_per_click_request"])
        self.assertIn("not comparable", report["offer_results"][0]["click_yield_unavailable_reason"])

    def test_funnel_csv_exposes_period_boundary_and_preserves_unknown(self):
        report = build_report(self.store)
        path = export_report(report, self.root / "unknown.csv")
        with path.open() as handle:
            row = next(csv.DictReader(handle))
        self.assertEqual(row["post_view_requests"], "")
        self.assertEqual(row["funnel_period_started_at"], "")
        self.assertEqual(row["funnel_measurement_status"], "tracking_not_observed")
        active = build_report(self.store, funnel_tracking_enabled=True)
        path = export_report(active, self.root / "active.csv")
        with path.open() as handle:
            row = next(csv.DictReader(handle))
        self.assertEqual(row["post_view_requests"], "0")
        self.assertEqual(row["offer_click_requests"], "")
        self.assertTrue(row["funnel_period_started_at"])


if __name__ == "__main__":
    unittest.main()
