import json
import tempfile
import unittest
from pathlib import Path

from faceless_ig.affiliate import import_commissions
from faceless_ig.store import Store


class CommissionIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "state.sqlite3")
        for index in (1, 2):
            self.store.add({"id": str(index) * 16, "page_id": "operator", "slot": f"2026-10-0{index}T00:00:00+00:00",
                "source_url": f"https://example.com/{index}", "content_hash": str(index), "status": "published",
                "payload": {"offer": {"id": "tool", "approved": True}}, "image_path": "",
                "caption": "", "offer_id": "tool"})
            self.store.update(str(index) * 16, media_id=str(100 + index))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def load(self, rows, extra=""):
        path = self.root / "commissions.csv"
        path.write_text("external_id,post_id,amount,currency,status" + extra + "\n" + rows)
        return import_commissions(self.store, path)

    def test_idempotent_import_and_provider_namespaces(self):
        row = "sale-1,1111111111111111,12.34,USD,paid,provider-a\n"
        self.assertEqual(self.load(row, ",network"), 1)
        self.assertEqual(self.load(row, ",network"), 1)
        self.assertEqual(self.load(row.replace("provider-a", "provider-b"), ",network"), 1)
        self.assertEqual(self.store.db.execute("SELECT count(*),sum(amount_cents) FROM commissions").fetchone()[:], (2, 2468))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM commission_history").fetchone()[0], 2)

    def test_nonpublished_and_nonaffiliate_posts_rejected(self):
        self.store.update("1111111111111111", status="ready")
        with self.assertRaisesRegex(ValueError, "published affiliate"):
            self.load("sale-1,1111111111111111,12.34,USD,paid\n")
        self.store.update("1111111111111111", status="published")
        with self.store.db:
            self.store.db.execute("UPDATE posts SET offer_id=NULL WHERE id=?", ("1111111111111111",))
        with self.assertRaisesRegex(ValueError, "published affiliate"):
            self.load("sale-1,1111111111111111,12.34,USD,paid\n")

    def test_currency_and_attribution_are_immutable(self):
        self.load("sale-1,1111111111111111,12.34,USD,pending\n")
        for row in ("sale-1,2222222222222222,12.34,USD,paid\n",
                    "sale-1,1111111111111111,12.34,EUR,paid\n"):
            with self.assertRaisesRegex(ValueError, "cannot be reassigned"):
                self.load(row)
        self.assertEqual(self.store.db.execute("SELECT currency,status FROM commissions").fetchone()[:], ("USD", "pending"))

    def test_negative_nan_and_fractional_cents_rejected(self):
        for amount in ("-1", "NaN", "Infinity", "1.001", "99999999999999999999999999"):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                self.load(f"sale-1,1111111111111111,{amount},USD,paid\n")

    def test_stale_export_cannot_overwrite_newer_state(self):
        self.load("sale-1,1111111111111111,12.34,USD,paid,2026-10-20T00:00:00Z\n", ",updated_at")
        self.assertEqual(self.load("sale-1,1111111111111111,12.34,USD,pending,2026-10-19T00:00:00Z\n", ",updated_at"), 0)
        self.assertEqual(self.store.db.execute("SELECT status FROM commissions").fetchone()[0], "paid")
        with self.assertRaisesRegex(ValueError, "newer"):
            self.load("sale-1,1111111111111111,12.34,USD,reversed,2026-10-20T00:00:00Z\n", ",updated_at")

    def test_amount_correction_and_reversal_preserve_history(self):
        self.load("sale-1,1111111111111111,12.34,USD,paid\n")
        with self.assertRaisesRegex(ValueError, "newer"):
            self.load("sale-1,1111111111111111,10.00,USD,paid\n")
        self.load("sale-1,1111111111111111,10.00,USD,paid,2026-10-20T00:00:00Z\n", ",updated_at")
        self.load("sale-1,1111111111111111,10.00,USD,reversed,2026-10-21T00:00:00Z\n", ",updated_at")
        self.assertEqual(self.store.db.execute("SELECT amount_cents,status FROM commissions").fetchone()[:], (1000, "reversed"))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM commission_history").fetchone()[0], 3)

    def test_batch_rolls_back_on_conflicting_transaction(self):
        self.load("existing,1111111111111111,12.34,USD,paid\n")
        with self.assertRaises(ValueError):
            self.load("new,1111111111111111,1.00,USD,paid\nexisting,2222222222222222,12.34,USD,paid\n")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM commissions").fetchone()[0], 1)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM commission_history").fetchone()[0], 1)

    def test_existing_v01_transaction_is_adopted_without_duplication(self):
        with self.store.db:
            self.store.db.execute("INSERT INTO commissions VALUES(?,?,?,?,?,?)",
                ("old-id", "1111111111111111", 1234, "USD", "pending", "2026-10-10T00:00:00+00:00"))
        self.load("old-id,1111111111111111,12.34,USD,paid\n")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM commissions").fetchone()[0], 1)
        self.assertEqual(self.store.db.execute("SELECT network,source_external_id FROM commission_metadata").fetchone()[:], ("legacy", "old-id"))


if __name__ == "__main__":
    unittest.main()
