"""Source-backed, opt-in takeaway cards without changing headline-only defaults."""

import copy
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from faceless_ig.checkpoints import fingerprint
from faceless_ig.config import ConfigError, load_config
from faceless_ig.content import ContentError, draft_article, validate_grounding, verify_draft
from faceless_ig.creative import render_card
from faceless_ig.creative_plan import choose_format, FORMAT_IDS, DEFAULT_FORMAT
from tests.test_content import ARTICLE, DRAFT


TAKEAWAY = "The product now supports CSV export from every dashboard."


class TakeawayCopyTests(unittest.TestCase):
    def test_grounded_takeaway_reuses_checked_caption_without_extra_claim(self):
        draft = dict(DRAFT, takeaway=TAKEAWAY)
        self.assertEqual(validate_grounding(draft, ARTICLE), [])
        self.assertEqual(validate_grounding(DRAFT, ARTICLE), [])

    def test_rejects_invented_or_malformed_takeaways(self):
        for bad in ("Promise a 90% increase.", "Choose any software to increase sales.",
                    "A" * 111, "", 42, "The product\nnow supports CSV export."):
            with self.subTest(bad=bad):
                draft = dict(DRAFT, takeaway=bad)
                self.assertTrue(validate_grounding(draft, ARTICLE))

    def test_opt_in_writer_requires_text_and_verifier_sees_it(self):
        page = {"niche": "AI productivity", "topic_tags": ["productivity"],
                "creative": {"formats": ["headline", "takeaway"]}}
        with patch("faceless_ig.content._llm_json", return_value=copy.deepcopy(DRAFT)) as model:
            with self.assertRaises(ContentError):
                draft_article(ARTICLE, page, {})
            self.assertIn("EXACTLY", model.call_args.args[0])
        approved_draft = dict(copy.deepcopy(DRAFT), takeaway=TAKEAWAY)
        with patch("faceless_ig.content._llm_json", return_value=approved_draft):
            saved = draft_article(ARTICLE, page, {})
        with patch("faceless_ig.content._llm_json", return_value={"approved": True, "reasons": []}) as verifier:
            self.assertTrue(verify_draft(saved, ARTICLE, {})["approved"])
            self.assertEqual(verifier.call_args.args[1]["draft"]["takeaway"], TAKEAWAY)
            self.assertIn("takeaway", verifier.call_args.args[0])

    def test_headline_only_writer_unchanged_and_legacy_fingerprint_preserved(self):
        page = {"id": "operator-daily", "creative": {"formats": ["headline"]}}
        original = {"id": "operator-daily"}
        self.assertEqual(fingerprint({"llm": {}}, original), fingerprint({"llm": {}}, page))
        self.assertNotEqual(fingerprint({"llm": {}}, original),
                            fingerprint({"llm": {}}, {**page, "creative": {"formats": list(FORMAT_IDS)}}))
        with patch("faceless_ig.content._llm_json", return_value=copy.deepcopy(DRAFT)) as model:
            draft = draft_article(ARTICLE, page, {})
        self.assertNotIn("takeaway", draft)
        self.assertNotIn("Also return a takeaway", model.call_args.args[0])


class TakeawayRotationTests(unittest.TestCase):
    def row(self, fmt, index, page="operator-daily"):
        return {"id": f"p-{index:03d}", "page_id": page, "created_at": f"2026-10-27T12:{index:02d}:00+00:00",
                "payload": json.dumps({"layout": {"format_id": fmt}})}

    def test_absent_config_is_headline_and_other_pages_do_not_contaminate(self):
        base = {"id": "operator-daily"}
        self.assertEqual(choose_format(base, [], "post"), DEFAULT_FORMAT)
        enabled = {"id": "operator-daily", "creative": {"formats": list(FORMAT_IDS)}}
        rows = [self.row("headline", 1), self.row("takeaway", 2, "other-page"), None,
                {"page_id": "operator-daily", "payload": "invalid-json"}]
        self.assertEqual(choose_format(enabled, rows, "post"), "takeaway")

    def test_rotation_is_balanced_and_configuration_order_independent(self):
        page = {"id": "operator-daily", "creative": {"formats": list(FORMAT_IDS)}}
        history, choices = [], []
        for index in range(20):
            selected = choose_format(page, history, f"post-{index}")
            reverse = {**page, "creative": {"formats": list(reversed(FORMAT_IDS))}}
            self.assertEqual(choose_format(reverse, history, f"post-{index}"), selected)
            choices.append(selected)
            history.append(self.row(selected, index))
        counts = Counter(choices)
        self.assertEqual(set(counts), set(FORMAT_IDS))
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)

    def test_legacy_posts_count_as_headline_and_invalid_config_fails(self):
        enabled = {"id": "operator-daily", "creative": {"formats": list(FORMAT_IDS)}}
        legacy = [{"page_id": "operator-daily", "payload": {"layout": {"template_id": "split"}}}]
        self.assertEqual(choose_format(enabled, legacy, "post"), "takeaway")
        for formats in ([], ["takeaway", "takeaway"], ["nonexistent"], "headline", [None]):
            with self.subTest(formats=formats), self.assertRaises(ValueError):
                choose_format({**enabled, "creative": {"formats": formats}}, [], "post")

    def test_loader_rejects_disabled_or_malformed_format_lists(self):
        template = json.loads((Path(__file__).parent.parent / "config.example.json").read_text())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            for value in ([], ["headline", "headline"], ["unknown"], "takeaway"):
                with self.subTest(formats=value):
                    raw = copy.deepcopy(template)
                    raw["pages"][0]["creative"]["formats"] = value
                    path.write_text(json.dumps(raw))
                    with self.assertRaises(ConfigError):
                        load_config(path)


class TakeawayRenderingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def render(self, name, **kwargs):
        values = {"headline": "CSV EXPORT IS AVAILABLE", "highlight": "ON EVERY DASHBOARD",
                  "brand": "OPERATOR DAILY", "category": "PRODUCT NEWS",
                  "output": self.root / name}
        values.update(kwargs)
        return render_card(**values)

    def test_takeaway_text_and_disclosure_are_visible_in_all_templates(self):
        for template in ("photo-headline", "split", "framed"):
            with self.subTest(template=template):
                layout = self.render(f"{template}.jpg", template_id=template, format_id="takeaway",
                                     takeaway=TAKEAWAY, disclosure="Ad • I may earn a commission.",
                                     source_label="Source: official.example")
                self.assertEqual(layout["format_id"], "takeaway")
                self.assertEqual(" ".join(layout["headline_lines"]), "THE PRACTICAL TAKEAWAY")
                self.assertEqual(" ".join(layout["highlight_lines"]), TAKEAWAY.upper())
                roles = [e["role"] for e in layout["elements"]]
                self.assertIn("source", roles)
                self.assertIn("disclosure", roles)
                for left_idx, left in enumerate(layout["elements"]):
                    a = left["box"]
                    for right in layout["elements"][left_idx + 1:]:
                        b = right["box"]
                        overlap = (min(a[2], b[2]) > max(a[0], b[0])
                                   and min(a[3], b[3]) > max(a[1], b[1]))
                        self.assertFalse(overlap, (left, right))
                for item in layout["elements"] + layout.get("regions", []):
                    a, b, c, d = item["box"]
                    self.assertTrue(0 <= a < c <= 1080 and 0 <= b < d <= 1350, item)
                with Image.open(self.root / f"{template}.jpg") as image:
                    self.assertEqual((image.size, image.format), ((1080, 1350), "JPEG"))

    def test_long_takeaway_fits_all_templates_with_disclosure(self):
        long_copy = ("Teams can inspect approval checkpoints before automating repetitive "
                     "workflows and recording changes.")
        self.assertEqual(len(long_copy), 100)
        for template in ("photo-headline", "split", "framed"):
            with self.subTest(template=template):
                layout = self.render(f"long-{template}.jpg", template_id=template,
                                     format_id="takeaway", takeaway=long_copy,
                                     disclosure="Ad • I may earn a commission.")
                self.assertGreaterEqual(layout["headline_font_size"], 62)
                self.assertEqual(" ".join(layout["highlight_lines"]), long_copy.upper())

    def test_headline_mode_pixels_do_not_depend_on_new_text(self):
        a = self.render("before.jpg")
        b = self.render("after.jpg", takeaway="Untrusted extra text")
        self.assertEqual(a, b)
        self.assertEqual((self.root / "before.jpg").read_bytes(), (self.root / "after.jpg").read_bytes())

    def test_takeaway_requires_valid_text_without_writing_file(self):
        for value in (None, "", "W" * 111, "Invalid \u0378 character"):
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError)):
                self.render("invalid.jpg", format_id="takeaway", takeaway=value)
            self.assertFalse((self.root / "invalid.jpg").exists())
        with self.assertRaises(ValueError):
            self.render("unknown.jpg", format_id="unknown")


if __name__ == "__main__":
    unittest.main()
