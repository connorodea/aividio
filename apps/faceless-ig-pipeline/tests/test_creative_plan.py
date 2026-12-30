"""Visual rotation remains deterministic, page-scoped and opt-in."""

from collections import Counter
import json
import unittest

from faceless_ig.creative_plan import DEFAULT_TEMPLATE, TEMPLATE_IDS, choose_template


class CreativePlanTests(unittest.TestCase):
    def setUp(self):
        self.page = {"id": "operator-daily", "creative": {"templates": list(TEMPLATE_IDS)}}

    def row(self, template, index=0, page_id="operator-daily", *, encoded=False):
        payload = {"layout": {"template_id": template, "width": 1080}}
        return {"id": f"post-{index:03d}", "page_id": page_id,
                "created_at": f"2026-10-27T{index // 60:02d}:{index % 60:02d}:00+00:00",
                "payload": json.dumps(payload) if encoded else payload}

    def test_old_configuration_keeps_original_template(self):
        for page in ({"id": "operator-daily"}, {"id": "operator-daily", "creative": {}}):
            self.assertEqual(choose_template(page, [self.row(DEFAULT_TEMPLATE)] * 5, "next"), DEFAULT_TEMPLATE)

    def test_underused_template_wins_with_mixed_payload_formats(self):
        recent = [self.row(DEFAULT_TEMPLATE, 0, encoded=True), self.row(DEFAULT_TEMPLATE, 1),
                  self.row("split", 2, encoded=True)]
        self.assertEqual(choose_template(self.page, recent, "next"), "framed")

    def test_other_pages_and_malformed_payloads_do_not_affect_choice(self):
        history = [self.row(DEFAULT_TEMPLATE), self.row("split", 1)]
        contaminated = history + [self.row("framed", i, page_id="another-page") for i in range(10)]
        contaminated += [{"payload": "broken-json"}, {"payload": None}, {"payload": {"layout": {}}}, None]
        self.assertEqual(choose_template(self.page, history, "next"), "framed")
        self.assertEqual(choose_template(self.page, contaminated, "next"), "framed")

    def test_legacy_layout_counts_as_original_template(self):
        legacy = {"page_id": "operator-daily", "payload": json.dumps({"layout": {"width": 1080}})}
        selected = choose_template(self.page, [legacy], "next")
        self.assertIn(selected, {"split", "framed"})

    def test_choice_is_stable_even_if_allowlist_order_changes(self):
        selected = choose_template(self.page, [], "stable-post-id")
        reordered = {"id": "operator-daily", "creative": {"templates": list(reversed(TEMPLATE_IDS))}}
        self.assertEqual(selected, choose_template(reordered, [], "stable-post-id"))
        self.assertEqual(selected, choose_template(self.page, [], "stable-post-id"))

    def test_rotation_stays_balanced_and_does_not_repeat_consecutively(self):
        recent, selected = [], []
        for index in range(60):
            template = choose_template(self.page, recent, f"new-{index}")
            if selected:
                self.assertNotEqual(template, selected[-1])
            selected.append(template)
            recent.append(self.row(template, index))
        counts = Counter(selected)
        self.assertEqual(set(counts), set(TEMPLATE_IDS))
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)

    def test_only_allowed_templates_rotate(self):
        page = {"id": "operator-daily", "creative": {"templates": ["framed"]}}
        self.assertEqual(choose_template(page, [self.row("framed")], "next"), "framed")

    def test_old_history_does_not_dominate_recent_rotation(self):
        recent = [self.row("framed", index) for index in range(30)]
        recent += [self.row(DEFAULT_TEMPLATE if i % 2 else "split", i) for i in range(30, 60)]
        self.assertEqual(choose_template(self.page, recent, "next"), "framed")

    def test_invalid_configuration_is_rejected(self):
        for templates in ([], ["unknown"], ["split", "split"], "split", [None], [["split"]]):
            with self.subTest(templates=templates), self.assertRaises(ValueError):
                choose_template({"creative": {"templates": templates}}, [], "post")
        with self.assertRaises(ValueError):
            choose_template({"creative": None}, [], "post")
        with self.assertRaises(ValueError):
            choose_template(self.page, [], "")


if __name__ == "__main__":
    unittest.main()
