"""Offline tests for the public render interface and meaningful layout limits."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PIL import Image

from faceless_ig.creative import render_card
from faceless_ig.creative_plan import DEFAULT_TEMPLATE, TEMPLATE_IDS


class CreativeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def render(self, **kwargs):
        settings = {
            "headline": "Before you buy another AI tool, map the task you repeat every week.",
            "highlight": "AUTOMATE THAT FIRST.",
            "brand": "OPERATOR DAILY",
            "category": "WORKFLOW IDEA",
            "output": self.root / "post.jpg",
        }
        settings.update(kwargs)
        return render_card(**settings)

    def test_jpeg_dimensions_and_all_text_in_bounds(self):
        result = self.render()
        with Image.open(self.root / "post.jpg") as image:
            self.assertEqual(image.size, (1080, 1350))
            self.assertEqual(image.mode, "RGB")
            self.assertEqual(image.format, "JPEG")
        self.assertLess(result["bytes"], 8 * 1024 * 1024)
        self.assertEqual(result["background_kind"], "editorial_graphic")
        for element in result["elements"]:
            x0, y0, x1, y1 = element["box"]
            self.assertGreaterEqual(x0, 0)
            self.assertGreaterEqual(y0, 0)
            self.assertLessEqual(x1, 1080)
            self.assertLessEqual(y1, 1350)

    def test_long_headline_shrinks_and_remains_readable(self):
        result = self.render(headline="Before putting your next automation on a schedule, define the inputs, the decisions, the review steps, and the recovery path for an interrupted run.", highlight="MAKE EVERY STEP COUNT.")
        self.assertGreaterEqual(result["headline_font_size"], 62)
        self.assertGreater(len(result["headline_lines"]), 2)
        all_lines = " ".join(result["headline_lines"])
        self.assertIn("INTERRUPTED RUN.", all_lines)

    def test_disclosure_is_visible_separate_banner(self):
        result = self.render(disclosure="Ad • I may earn a commission.", source_label="Source: example.com • Retrieved 2026-10-26")
        self.assertEqual(result["disclosure"], "Ad • I may earn a commission.")
        self.assertIsNotNone(result["disclosure_box"])
        roles = [entry["role"] for entry in result["elements"]]
        self.assertIn("disclosure", roles)
        self.assertIn("source", roles)
        self.assertLess(result["disclosure_box"][3], 350)

    def test_extreme_headline_and_unbreakable_word_fail(self):
        with self.assertRaises(ValueError):
            self.render(headline="very long " * 100)
        with self.assertRaises(ValueError):
            self.render(headline="W" * 200)
        self.assertFalse((self.root / "post.jpg").exists())

    def test_photo_is_transposed_and_cropped_to_feed(self):
        image_path = self.root / "background.jpg"
        Image.new("RGB", (1200, 700), "#8C9BA2").save(image_path)
        result = self.render(background=image_path)
        self.assertEqual(result["background_kind"], "provided_image")
        self.assertIn("ILLUSTRATIVE IMAGE", [entry["text"] for entry in result["elements"]])

    def test_unsupported_emoji_and_bad_extension_fail(self):
        with self.assertRaises(ValueError):
            self.render(headline="Build your next workflow 🚀")
        with self.assertRaises(ValueError):
            self.render(output=self.root / "post.png")

    def test_default_and_explicit_original_template_are_identical(self):
        implicit = self.render()
        original_bytes = (self.root / "post.jpg").read_bytes()
        explicit = self.render(template_id=DEFAULT_TEMPLATE, output=self.root / "explicit.jpg")
        self.assertEqual(implicit["template_id"], DEFAULT_TEMPLATE)
        self.assertEqual(implicit, explicit)
        self.assertEqual(original_bytes, (self.root / "explicit.jpg").read_bytes())

    def test_every_template_preserves_copy_with_long_title_and_disclosures(self):
        headline = ("Before putting your next automation on a schedule, define the inputs, "
                    "the decisions, the review steps, and the recovery path for an interrupted run.")
        highlight = "MAKE EVERY STEP COUNT."
        disclosure = ("Ad — I may earn a commission if you buy through this link. "
                      "Check the provider's terms and eligibility before buying.")
        source = ("Source: example.com/news/automation — Retrieved 2026-10-27. "
                  "Read the original explanation for context.")
        photo = self.root / "photo.jpg"
        Image.new("RGB", (1400, 900), "white").save(photo)
        for template in TEMPLATE_IDS:
            with self.subTest(template=template):
                result = self.render(template_id=template, headline=headline, highlight=highlight,
                                     disclosure=disclosure, source_label=source, background=photo,
                                     output=self.root / f"{template}.jpg")
                self.assertEqual(" ".join(result["headline_lines"]), headline.upper())
                self.assertEqual(" ".join(result["highlight_lines"]), highlight)
                self.assertGreaterEqual(result["headline_font_size"], 62)
                self.assertEqual(result["template_id"], template)
                for role, expected in (("disclosure", disclosure), ("source", source)):
                    actual = " ".join(item["text"] for item in result["elements"] if item["role"] == role)
                    self.assertEqual(actual, expected)
                self.assertIn("ILLUSTRATIVE IMAGE", [item["text"] for item in result["elements"]])
                for element in result["elements"] + result.get("regions", []):
                    x0, y0, x1, y1 = element["box"]
                    self.assertTrue(0 <= x0 < x1 <= 1080, element)
                    self.assertTrue(0 <= y0 < y1 <= 1350, element)
                # Text ink must not collide, even when disclosure/source wrap.
                for index, left in enumerate(result["elements"]):
                    a = left["box"]
                    for right in result["elements"][index + 1:]:
                        b = right["box"]
                        overlap = min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])
                        self.assertFalse(overlap, (left, right))
                with Image.open(self.root / f"{template}.jpg") as image:
                    self.assertEqual(image.size, (1080, 1350))
                    self.assertEqual(image.mode, "RGB")
                    # White disclosure banner stays visible on a bright photograph.
                    self.assertGreater(min(image.getpixel((72, 147))), 220)

    def test_templates_have_distinct_layouts_and_deterministic_pixels(self):
        layouts, pixels = {}, {}
        for template in TEMPLATE_IDS:
            output = self.root / f"{template}.jpg"
            result = self.render(template_id=template, output=output)
            layouts[template] = [e["box"] for e in result["elements"] if e["role"] == "headline"]
            pixels[template] = output.read_bytes()
            repeated = self.render(template_id=template, output=output)
            self.assertEqual(result, repeated)
            self.assertEqual(pixels[template], output.read_bytes())
        self.assertEqual(len(set(pixels.values())), len(TEMPLATE_IDS))
        self.assertNotEqual(layouts["split"], layouts[DEFAULT_TEMPLATE])
        self.assertNotEqual(layouts["framed"], layouts[DEFAULT_TEMPLATE])
        for box in layouts["framed"]:
            self.assertLessEqual(abs((box[0] + box[2]) / 2 - 540), .5)

    def test_rejects_unknown_template_dark_accent_and_missing_font_glyph(self):
        for template in TEMPLATE_IDS:
            for settings in ({"accent": "#0000FF"}, {"accent": "#111111"},
                             {"headline": "Unsupported character \u0378"},
                             {"headline": "Invisible text\u202e direction"},
                             {"disclosure": "W" * 120}, {"source_label": "W" * 180}):
                with self.subTest(template=template, settings=settings):
                    with self.assertRaises(ValueError):
                        self.render(template_id=template, **settings)
        with self.assertRaises(ValueError):
            self.render(template_id="unknown")
        self.assertFalse((self.root / "post.jpg").exists())


if __name__ == "__main__":
    unittest.main()
