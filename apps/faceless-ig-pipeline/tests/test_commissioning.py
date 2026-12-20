"""Read-only commissioning checks must agree with persisted account identity."""

import copy
from contextlib import closing
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from faceless_ig.__main__ import doctor
from faceless_ig.config import load_config
from faceless_ig.store import Store


class CommissioningTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        raw = json.loads((Path(__file__).resolve().parent.parent / "config.example.json").read_text())
        raw["data_dir"] = str(self.root / "data")
        raw["images"] = {"provider": "editorial_graphic"}
        raw["public_base_url"] = "https://example.com"
        raw["graph_api_version"] = "v26.0"
        raw["pages"][0]["instagram"].update(account_id="123", expected_username="operator_daily")
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps(raw))
        self.config = load_config(config_path)
        self.page = self.config["pages"][0]
        self.database = Path(self.config["data_dir"]) / "state.sqlite3"
        self.publisher = Mock()
        self.publisher.identity.return_value = {"id": "123", "username": "operator_daily"}
        self.publisher.quota.return_value = {"remaining": 5}
        environment = patch.dict(os.environ, {"OPENAI_API_KEY": "test-key", "IG_ACCESS_TOKEN": "test-token"}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        factory = patch("faceless_ig.__main__.publisher_for", return_value=self.publisher)
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def binding(self, value, page_id=None):
        store = Store(self.database)
        try:
            store.set_state("account_binding:" + (page_id or self.page["id"]), value)
        finally:
            store.close()

    def saved_state(self):
        with closing(sqlite3.connect(self.database)) as database:
            return database.execute("SELECT * FROM runtime_state ORDER BY name").fetchall()

    def assert_no_publication(self):
        self.publisher.create.assert_not_called()
        self.publisher.publish.assert_not_called()

    def test_changed_account_is_refused_without_rebinding_or_quota_request(self):
        self.binding({"id": "999", "username": "original_owner"})
        before = self.saved_state()
        result = doctor(self.config, live=True)
        self.assertFalse(result["ready_for_live"])
        self.assertFalse(result["configuration_checks_pass"])
        check = next(item for item in result["checks"]
                     if item["check"] == self.page["id"] + ":account_binding")
        self.assertFalse(check["ok"])
        self.assertIn("new page ID", check["detail"])
        self.assertEqual(self.saved_state(), before)
        self.publisher.quota.assert_not_called()
        self.assert_no_publication()

    def test_matching_binding_is_read_only_and_does_not_refresh_metadata(self):
        self.binding({"id": "123", "username": "old_handle", "retained": "original metadata"})
        before = self.saved_state()
        connect = sqlite3.connect
        with patch("faceless_ig.__main__.sqlite3.connect", wraps=connect) as connection:
            result = doctor(self.config, live=True)
        self.assertTrue(result["ready_for_live"])
        self.assertEqual(self.saved_state(), before)
        self.assertEqual(connection.call_count, 1)
        self.assertTrue(connection.call_args.args[0].endswith("?mode=ro"))
        self.assertTrue(connection.call_args.kwargs["uri"])
        self.assert_no_publication()

    def test_missing_database_is_not_created_or_bound(self):
        self.assertFalse(self.database.parent.exists())
        result = doctor(self.config, live=True)
        self.assertTrue(result["ready_for_live"])
        self.assertFalse(self.database.parent.exists())
        self.assert_no_publication()

    def test_existing_database_without_binding_is_not_bound(self):
        store = Store(self.database)
        store.set_state("paused:*", True)
        store.close()
        before = self.saved_state()
        self.assertTrue(doctor(self.config, live=True)["ready_for_live"])
        self.assertEqual(self.saved_state(), before)
        self.assert_no_publication()

    def test_legacy_database_without_runtime_state_is_not_migrated(self):
        self.database.parent.mkdir()
        with closing(sqlite3.connect(self.database)) as database, database:
            database.execute("CREATE TABLE legacy_marker(value TEXT)")
            database.execute("INSERT INTO legacy_marker VALUES('preserve')")
            database.execute("PRAGMA user_version=1")
        self.assertTrue(doctor(self.config, live=True)["ready_for_live"])
        with closing(sqlite3.connect(self.database)) as database:
            tables = database.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            self.assertEqual(tables, [("legacy_marker",)])
            self.assertEqual(database.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(database.execute("SELECT * FROM legacy_marker").fetchall(), [("preserve",)])
        self.assert_no_publication()

    def test_disabled_page_binding_does_not_block_enabled_page(self):
        disabled = copy.deepcopy(self.page)
        disabled["id"] = "disabled-page"
        disabled["enabled"] = False
        self.config["pages"].append(disabled)
        self.binding({"id": "999", "username": "another_owner"}, disabled["id"])
        before = self.saved_state()
        result = doctor(self.config, live=True)
        self.assertTrue(result["ready_for_live"])
        self.assertFalse(any(item["check"].startswith(disabled["id"] + ":") for item in result["checks"]))
        self.factory.assert_called_once_with(self.config, self.page)
        self.assertEqual(self.saved_state(), before)
        self.assert_no_publication()

    def test_missing_expected_username_is_not_live_ready_and_makes_no_identity_call(self):
        self.page["instagram"]["expected_username"] = ""
        result = doctor(self.config, live=True)
        self.assertFalse(result["ready_for_live"])
        self.publisher.identity.assert_not_called()
        self.publisher.quota.assert_not_called()
        self.assertFalse(self.database.exists())
        self.assert_no_publication()

    def test_malformed_stored_binding_is_refused_without_exposing_its_content(self):
        self.binding(["private-stored-value"])
        before = self.saved_state()
        result = doctor(self.config, live=True)
        self.assertFalse(result["ready_for_live"])
        self.assertNotIn("private-stored-value", json.dumps(result))
        self.assertEqual(self.saved_state(), before)
        self.publisher.quota.assert_not_called()
        self.assert_no_publication()

    def test_offline_doctor_never_calls_meta_or_creates_state(self):
        result = doctor(self.config)
        self.assertFalse(result["ready_for_live"])
        self.factory.assert_not_called()
        self.assertFalse(self.database.parent.exists())
        self.assert_no_publication()


if __name__ == "__main__":
    unittest.main()
