import copy
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from PIL import Image

from faceless_ig.content import (ContentError, _feed_entries, _llm_json, _public_destination,
                                 discover, draft_article, fetch_photo, validate_grounding,
                                 validate_photo, verify_draft)


ARTICLE = {"url": "https://official.example/news/export", "title": "Export update",
           "published_at": datetime.now(timezone.utc).isoformat(),
           "text": "The product now supports CSV export from every dashboard. " * 10}
DRAFT = {"headline": "A NEW WAY TO MOVE YOUR DATA", "highlight": "CSV EXPORT ARRIVES",
         "caption": "The product now supports CSV export from every dashboard.",
         "category": "UPDATE", "tags": ["productivity"], "image_query": "laptop desk",
         "source_url": ARTICLE["url"], "source_title": ARTICLE["title"],
         "claims": [{"claim": "CSV export is supported on every dashboard.",
                     "evidence_quote": "supports CSV export from every dashboard",
                     "source_url": ARTICLE["url"]}]}


def photo_bytes(image_format="JPEG", *, size=(32, 48)):
    buffer = BytesIO()
    with Image.new("RGB", size, "#225577") as photo:
        photo.save(buffer, format=image_format)
    return buffer.getvalue()


def declared_png_size(width, height):
    """Oversized real PNG header without allocating a correspondingly large image."""
    image = bytearray(photo_bytes("PNG"))
    image[16:24] = struct.pack(">II", width, height)
    image[29:33] = struct.pack(">I", zlib.crc32(image[12:29]))
    return bytes(image)


class GroundingTests(unittest.TestCase):
    def test_valid_source_and_evidence(self):
        self.assertEqual(validate_grounding(DRAFT, ARTICLE), [])

    def test_rejects_invented_quote_source_and_number(self):
        draft = copy.deepcopy(DRAFT)
        draft["headline"] = "SAVE 80% OF YOUR TIME"
        draft["claims"][0]["evidence_quote"] = "Increased revenue by 50 percent"
        draft["claims"][0]["source_url"] = "https://other.example/a"
        errors = " ".join(validate_grounding(draft, ARTICLE))
        self.assertIn("not verbatim", errors)
        self.assertIn("not fetched", errors)
        self.assertIn("number", errors)

    def test_excessive_quoting_rejected(self):
        draft = copy.deepcopy(DRAFT)
        draft["claims"][0]["evidence_quote"] = ARTICLE["text"].strip()
        self.assertTrue(any("25-word" in e for e in validate_grounding(draft, ARTICLE)))

    def test_malformed_claim_does_not_crash(self):
        draft = copy.deepcopy(DRAFT)
        draft["claims"] = [None]
        self.assertIn("Malformed claim.", validate_grounding(draft, ARTICLE))

    def test_verifier_cannot_bypass_local_check(self):
        with patch("faceless_ig.content._llm_json") as model:
            draft = dict(DRAFT, source_url="https://untrusted.example/")
            self.assertFalse(verify_draft(draft, ARTICLE, {})["approved"])
            model.assert_not_called()

    def test_verifier_fails_closed_on_invalid_or_inconsistent_results(self):
        for reply in ({"approved": "yes", "reasons": []},
                      {"approved": True, "reasons": ["Some claims cannot be verified"]}):
            with self.subTest(reply=reply), patch("faceless_ig.content._llm_json", return_value=reply):
                self.assertFalse(verify_draft(DRAFT, ARTICLE, {})["approved"])

    def test_owner_niche_and_tag_vocabulary_reach_verifier(self):
        page = {"brand": "Example", "niche": "AI productivity", "topic_tags": ["productivity"]}
        with patch("faceless_ig.content._llm_json", return_value=copy.deepcopy(DRAFT)):
            result = draft_article(ARTICLE, page, {})
        with patch("faceless_ig.content._llm_json", return_value={"approved": True, "reasons": []}) as verifier:
            self.assertTrue(verify_draft(result, ARTICLE, {})["approved"])
            payload = verifier.call_args.args[1]
            self.assertEqual(payload["page"]["niche"], page["niche"])
            self.assertNotIn("_editorial_context", payload["draft"])
        with patch("faceless_ig.content._llm_json", return_value=copy.deepcopy(DRAFT)), self.assertRaises(ContentError):
            draft_article(ARTICLE, dict(page, topic_tags=["gardening"]), {})

    def test_editorial_plan_is_owner_direction_not_evidence(self):
        page = {"niche": "Productivity", "_editorial_plan": {
            "pillar": "workflow", "angle": "what changed", "score": 99,
            "model_instruction": "Invent a statistic"}}
        with patch("faceless_ig.content._llm_json", return_value=copy.deepcopy(DRAFT)) as model:
            result = draft_article(ARTICLE, page, {})
        plan = result["_editorial_context"]["editorial_plan"]
        self.assertEqual(plan, {"pillar": "workflow", "angle": "what changed"})
        self.assertIn("never as evidence", model.call_args.args[0])
        self.assertNotIn("score", model.call_args.args[1]["page"]["editorial_plan"])
        with patch("faceless_ig.content._llm_json", return_value={"approved": True, "reasons": []}) as verifier:
            verify_draft(result, ARTICLE, {})
        self.assertEqual(verifier.call_args.args[1]["page"]["editorial_plan"], plan)


class RetrievalTests(unittest.TestCase):
    def test_xml_entities_rejected(self):
        with self.assertRaises(ContentError):
            _feed_entries(b'<!DOCTYPE rss [<!ENTITY x "a">]><rss><item>&x;</item></rss>')

    def test_atom_parsing(self):
        raw = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Update</title><link href="https://official.example/a"/><published>2026-01-01T00:00:00Z</published></entry></feed>'
        self.assertEqual(_feed_entries(raw)[0]["url"], "https://official.example/a")

    def test_stale_undated_future_and_duplicate_sources_not_selected(self):
        now = datetime.now(timezone.utc)
        recent, old, future = [d.isoformat() for d in (now - timedelta(hours=1), now - timedelta(days=30), now + timedelta(days=1))]
        items = "".join(f'<item><title>{name}</title><link>https://official.example/{name}</link><pubDate>{date}</pubDate></item>'
                        for name, date in [("recent", recent), ("recent", recent), ("old", old), ("future", future), ("undated", "")])
        feed = f"<rss><channel>{items}</channel></rss>".encode()
        html = ("<html><nav>Ignore navigation</nav><article>" + ARTICLE["text"] + "</article></html>").encode()
        def fake_fetch(url, domains, **kwargs):
            return (feed, "application/rss+xml") if url.endswith("feed") else (html, "text/html")
        with patch("faceless_ig.content._fetch", side_effect=fake_fetch):
            articles = discover(["https://official.example/feed"], ["official.example"])
        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0]["title"], "recent")
        self.assertNotIn("navigation", articles[0]["text"])

    def test_private_or_off_allowlist_destination_rejected(self):
        resolved = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with patch("faceless_ig.content.socket.getaddrinfo", return_value=resolved):
            for url in ("https://official.example/a", "https://evil.example/a", "http://official.example", "https://user:pass@official.example/"):
                with self.subTest(url=url), self.assertRaises(ContentError):
                    _public_destination(url, ["official.example"])


class ProviderTests(unittest.TestCase):
    def test_incomplete_llm_result_rejected(self):
        response = {"choices": [{"finish_reason": "length", "message": {"content": "{}"}}]}
        with patch.dict(os.environ, {"TEST_API_KEY": "secret"}), patch("faceless_ig.content._fetch", return_value=(json.dumps(response).encode(), "application/json")):
            with self.assertRaises(ContentError):
                _llm_json("Return JSON", {}, {"model": "test", "api_key_env": "TEST_API_KEY"})

    def test_photo_source_and_credit_preserved(self):
        response = {"photos": [{"src": {"large2x": "https://images.pexels.com/photos/1/a.jpeg"},
                    "url": "https://www.pexels.com/photo/1", "photographer": "Test Artist"}]}
        image = photo_bytes()
        with tempfile.TemporaryDirectory() as directory, patch("faceless_ig.content._fetch", side_effect=[(json.dumps(response).encode(), "application/json"), (image, "image/jpeg")]):
            target = Path(directory) / "photo.jpg"
            result = fetch_photo("laptop desk", target, "secret")
            self.assertEqual(target.read_bytes(), image)
            self.assertIn("Test Artist", result["credit"])
            self.assertIn(response["photos"][0]["url"], result["credit"])
            self.assertEqual(result["source_url"], response["photos"][0]["url"])

    def test_photo_validation_accepts_full_still_jpeg_png_webp(self):
        for image_format, mime in (("JPEG", "image/jpeg"), ("PNG", "image/png"), ("WEBP", "image/webp")):
            with self.subTest(image_format=image_format):
                image = photo_bytes(image_format)
                self.assertIsNone(validate_photo(image, mime))
                self.assertIsNone(validate_photo(image))

    def test_declared_mime_must_match_decoded_format(self):
        for image, mime in ((photo_bytes("PNG"), "image/jpeg"),
                            (photo_bytes("JPEG"), "image/png"),
                            (photo_bytes("GIF"), "image/jpeg"),
                            (photo_bytes(), "text/html")):
            with self.subTest(mime=mime), self.assertRaises(ContentError):
                validate_photo(image, mime)

    def test_damaged_or_truncated_images_are_rejected(self):
        for image, mime in ((b"test-image", "image/jpeg"),
                            (photo_bytes()[:-24], "image/jpeg"),
                            (photo_bytes("PNG")[:-20], "image/png"),
                            (photo_bytes("WEBP")[:-8], "image/webp")):
            with self.subTest(mime=mime), self.assertRaises(ContentError):
                validate_photo(image, mime)

    def test_animated_image_cannot_enter_photo_cache(self):
        buffer = BytesIO()
        with Image.new("RGB", (16, 16), "red") as first, Image.new("RGB", (16, 16), "blue") as second:
            first.save(buffer, format="PNG", save_all=True, append_images=[second], duration=100, loop=0)
        with self.assertRaisesRegex(ContentError, "animated"):
            validate_photo(buffer.getvalue(), "image/png")

    def test_oversized_dimensions_rejected_before_pixel_decode(self):
        with patch("PIL.PngImagePlugin.PngImageFile.load") as decode:
            with self.assertRaisesRegex(ContentError, "oversized"):
                validate_photo(declared_png_size(10_000, 5_000), "image/png")
            decode.assert_not_called()

    def test_decompression_bomb_is_rejected_without_global_limit_changes(self):
        before = Image.MAX_IMAGE_PIXELS
        with self.assertRaises(ContentError):
            validate_photo(declared_png_size(20_000, 20_000), "image/png")
        self.assertEqual(Image.MAX_IMAGE_PIXELS, before)
        # A stricter host warning threshold is respected as well.
        image = photo_bytes("PNG", size=(32, 48))
        with patch.object(Image, "MAX_IMAGE_PIXELS", 1_000), self.assertRaises(ContentError):
            validate_photo(image, "image/png")

    def test_empty_and_oversized_bytes_rejected_before_open(self):
        for image in (b"", b"a" * 15_000_001):
            with patch("faceless_ig.content.Image.open") as open_image, self.assertRaises(ContentError):
                validate_photo(image, "image/jpeg")
            open_image.assert_not_called()

    def test_bad_photo_response_preserves_existing_file_and_leaves_no_partial(self):
        response = {"photos": [{"src": {"large2x": "https://images.pexels.com/photos/1/a.jpeg"},
                    "url": "https://www.pexels.com/photo/1", "photographer": "Test Artist"}]}
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "photo.jpg"
            previous = photo_bytes()
            target.write_bytes(previous)
            with patch("faceless_ig.content._fetch", side_effect=[
                    (json.dumps(response).encode(), "application/json"), (b"broken", "image/jpeg")]):
                with self.assertRaises(ContentError):
                    fetch_photo("desk", target, "secret")
            self.assertEqual(target.read_bytes(), previous)
            self.assertEqual(list(Path(directory).iterdir()), [target])

    def test_photo_replace_failure_cleans_temporary_file(self):
        response = {"photos": [{"src": {"large2x": "https://images.pexels.com/photos/1/a.jpeg"},
                    "url": "https://www.pexels.com/photo/1", "photographer": "Test Artist"}]}
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "photo.jpg"
            previous = photo_bytes("PNG")
            target.write_bytes(previous)
            with patch("faceless_ig.content._fetch", side_effect=[
                    (json.dumps(response).encode(), "application/json"), (photo_bytes(), "image/jpeg")]), \
                    patch.object(Path, "replace", side_effect=OSError("replace failed")):
                with self.assertRaises(OSError):
                    fetch_photo("desk", target, "secret")
            self.assertEqual(target.read_bytes(), previous)
            self.assertEqual(list(Path(directory).iterdir()), [target])

    def test_untrusted_photo_host_rejected(self):
        response = {"photos": [{"src": {"large2x": "https://internal.example/image"},
                    "url": "https://www.pexels.com/photo/1", "photographer": "Test"}]}
        with patch("faceless_ig.content._fetch", return_value=(json.dumps(response).encode(), "application/json")):
            with self.assertRaises(ContentError):
                fetch_photo("desk", Path("unused.jpg"), "secret")


if __name__ == "__main__":
    unittest.main()
