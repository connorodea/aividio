"""Offline tests for explicitly selected, read-only public-media commissioning."""

from __future__ import annotations

import hashlib
import io
import json
import socket
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from faceless_ig.media_probe import _download_public_jpeg, probe_public_media
from faceless_ig.store import Store
from PIL import Image


class MediaProbeTests(unittest.TestCase):
    POST_ID = "0123456789abcdef"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        (self.data / "media").mkdir(parents=True)
        self.image_path = self.data / "media" / f"{self.POST_ID}.jpg"
        self.original = self.jpeg()
        self.image_path.write_bytes(self.original)
        self.database = self.data / "state.sqlite3"
        store = Store(self.database)
        store.add(
            {
                "id": self.POST_ID,
                "page_id": "operator-daily",
                "slot": "2026-10-27T17:30:00+00:00",
                "source_url": "https://example.com/story",
                "content_hash": "s07-test",
                "status": "ready",
                "payload": {"draft": {"headline": "Example"}},
                "image_path": str(self.image_path),
                "caption": "Example",
                "offer_id": None,
            }
        )
        store.close()
        self.config = {
            "data_dir": str(self.data),
            "public_base_url": "https://media.example.com",
            "pages": [{"id": "operator-daily", "enabled": True}],
        }

        def resolve_fixture(host, port, **kwargs):
            address = "127.0.0.1" if host == "127.0.0.1" else "1.1.1.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

        self.dns = patch("faceless_ig.media_probe.socket.getaddrinfo", side_effect=resolve_fixture)
        self.dns.start()
        self.addCleanup(self.dns.stop)

    @staticmethod
    def jpeg(color=(42, 55, 66), size=(1080, 1350)):
        out = io.BytesIO()
        Image.new("RGB", size, color).save(out, "JPEG")
        return out.getvalue()

    def stub_http(self, data=None, status=200, content_type="image/jpeg", length=None):
        payload = self.original if data is None else data
        response = Mock(status=status)
        response.getheader.side_effect = lambda key: {
            "Content-Type": content_type,
            "Content-Length": str(len(payload)) if length is None else length,
        }.get(key)
        position = 0

        def chunk(maximum):
            nonlocal position
            answer = payload[position : position + maximum]
            position += len(answer)
            return answer

        response.read1.side_effect = chunk
        connection = Mock()
        connection.getresponse.return_value = response
        patcher = patch("faceless_ig.media_probe.http.client.HTTPSConnection", return_value=connection)
        patcher.start()
        self.addCleanup(patcher.stop)
        return connection

    def test_success_compares_exact_bytes_and_is_read_only(self):
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        self.stub_http()
        with patch("faceless_ig.media_probe.sqlite3.connect", wraps=sqlite3.connect) as connection:
            result = probe_public_media(self.config, self.POST_ID)
        self.assertTrue(connection.call_args.args[0].endswith("?mode=ro"))
        self.assertTrue(connection.call_args.kwargs["uri"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["dimensions"], [1080, 1350])
        self.assertEqual(result["sha256"], hashlib.sha256(self.original).hexdigest())
        self.assertEqual(result["post_status"], "ready")
        self.assertFalse(result["queue_modified"])
        self.assertFalse(result["instagram_publication_checked"])
        self.assertEqual(before, hashlib.sha256(self.database.read_bytes()).hexdigest())
        self.assertEqual(self.image_path.read_bytes(), self.original)

    def test_pins_socket_to_vetted_ip_while_preserving_tls_hostname(self):
        connection = self.stub_http()
        with patch("faceless_ig.media_probe.socket.create_connection", return_value=Mock()) as dial:
            probe_public_media(self.config, self.POST_ID)
            pinned = connection._create_connection
            pinned(("media.example.com", 443), 8)
        dial.assert_called_once_with(("1.1.1.1", 443), timeout=8, source_address=None)
        connection.request.assert_called_once()
        self.assertEqual(connection.request.call_args.args[:2], ("GET", "/media/" + self.POST_ID + ".jpg"))
        self.assertEqual(connection.request.call_args.kwargs["headers"]["Accept-Encoding"], "identity")

    def test_rejects_redirect_and_html_instead_of_jpeg(self):
        for status, mime in [(302, "image/jpeg"), (200, "text/html"), (404, "image/jpeg")]:
            with self.subTest(status=status, mime=mime):
                self.stub_http(data=b"<html>not a JPEG</html>", status=status, content_type=mime)
                with self.assertRaises(ValueError):
                    probe_public_media(self.config, self.POST_ID)

    def test_rejects_byte_mismatch_and_oversized_response(self):
        other = self.jpeg(color=(12, 24, 36))
        self.stub_http(data=other)
        with self.assertRaisesRegex(ValueError, "differ"):
            probe_public_media(self.config, self.POST_ID)
        self.stub_http(data=self.original + b"X")
        with self.assertRaises(ValueError):
            probe_public_media(self.config, self.POST_ID)

    def test_rejects_wrong_local_dimensions_and_corrupt_bytes_before_network(self):
        for content in (self.jpeg(size=(800, 800)), b"\xff\xd8truncated"):
            with self.subTest(content=content[:6]):
                self.image_path.write_bytes(content)
                with patch("faceless_ig.media_probe.http.client.HTTPSConnection") as network:
                    with self.assertRaises(ValueError):
                        probe_public_media(self.config, self.POST_ID)
                    network.assert_not_called()

    def test_refuses_private_or_mixed_dns_and_unsafe_origins(self):
        for ip_list in [("127.0.0.1",), ("1.1.1.1", "10.0.0.1"), ("fe80::1",)]:
            with (
                self.subTest(ip_list=ip_list),
                patch(
                    "faceless_ig.media_probe.socket.getaddrinfo",
                    return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ip_list],
                ),
                patch("faceless_ig.media_probe.http.client.HTTPSConnection") as network,
            ):
                with self.assertRaises(ValueError):
                    probe_public_media(self.config, self.POST_ID)
                network.assert_not_called()
        for origin in (
            "http://media.example.com",
            "https://localhost",
            "https://127.0.0.1",
            "https://media.example.com:8080",
            "https://user:pass@media.example.com",
            "https://media.example.com/subdir",
            "https://media.example.com#frag",
            "https://media.example.com\\\\evil",
        ):
            with self.subTest(origin=origin), patch("faceless_ig.media_probe.http.client.HTTPSConnection") as network:
                self.config["public_base_url"] = origin
                with self.assertRaises(ValueError):
                    probe_public_media(self.config, self.POST_ID)
                network.assert_not_called()

    def test_missing_post_db_disabled_page_and_symlink_fail_without_network(self):
        with self.assertRaises(ValueError):
            probe_public_media(self.config, "not-valid")
        with self.assertRaises(ValueError):
            probe_public_media(self.config, "fedcba9876543210")
        self.config["pages"][0]["enabled"] = False
        with self.assertRaisesRegex(ValueError, "disabled"):
            probe_public_media(self.config, self.POST_ID)
        self.config["pages"][0]["enabled"] = True
        self.image_path.unlink()
        self.image_path.symlink_to(self.database)
        with self.assertRaisesRegex(ValueError, "managed JPEG"):
            probe_public_media(self.config, self.POST_ID)
        self.image_path.unlink()
        self.database.unlink()
        with self.assertRaises(ValueError):
            probe_public_media(self.config, self.POST_ID)
        self.assertFalse(self.database.exists())

    def test_no_following_redirects_and_bounded_read(self):
        connection = self.stub_http()
        _download_public_jpeg("media.example.com", "/media/a.jpg", ["1.1.1.1"], len(self.original))
        self.assertGreater(connection.getresponse.return_value.read1.call_count, 0)
        self.assertTrue(
            all(call.args[0] <= 65_536 for call in connection.getresponse.return_value.read1.call_args_list)
        )
        connection.close.assert_called()

    def test_slow_drip_is_rejected_after_bounded_total_time(self):
        self.stub_http()
        with patch("faceless_ig.media_probe.time.monotonic", side_effect=[100.0, 121.0]):
            with self.assertRaisesRegex(ValueError, "deadline"):
                probe_public_media(self.config, self.POST_ID)

    def test_probe_media_cli_without_meta_or_queue_writes(self):
        from faceless_ig.__main__ import main

        raw = json.loads((Path(__file__).resolve().parent.parent / "config.example.json").read_text())
        raw["data_dir"] = str(self.data)
        raw["public_base_url"] = self.config["public_base_url"]
        path = self.root / "config.json"
        path.write_text(json.dumps(raw))
        self.stub_http()
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--config", str(path), "probe-media", self.POST_ID]), 0)
        self.assertTrue(json.loads(output.getvalue())["verified"])
        self.assertEqual(before, hashlib.sha256(self.database.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
