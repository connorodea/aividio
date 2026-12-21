"""Meaningful publishing boundaries, including uncertain write recovery signals."""

import io
from http.client import IncompleteRead
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
import socket
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs

from faceless_ig.publisher import InstagramPublisher, PublisherError, PublishUncertain


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.publisher = InstagramPublisher("v26.0", "12345", "test-secret-token")
        self.dns = patch(
            "faceless_ig.publisher.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))],
        )
        self.dns.start()
        self.addCleanup(self.dns.stop)

    def response(self, payload):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.publisher._opener.open = Mock(return_value=response)
        return self.publisher._opener.open

    def test_invalid_config_never_builds_an_arbitrary_api_url(self):
        for version in ("", "v26.0/evil", "https://evil.invalid", "26.0"):
            with self.subTest(version=version), self.assertRaises(PublisherError):
                InstagramPublisher(version, "12345", "token")
        for identifier in ("12345/media", "me", "-1", "", 12345):
            with self.subTest(identifier=identifier), self.assertRaises(PublisherError):
                InstagramPublisher("v26.0", identifier, "token")
        with self.assertRaises(PublisherError):
            InstagramPublisher("v26.0", "12345", "token\nsecret")
        with self.assertRaises(PublisherError):
            InstagramPublisher("v26.0", "12345", "token", "other")

    def test_editorial_create_has_no_ad_label(self):
        with patch.object(self.publisher, "_request", return_value={"id": "99887"}) as request:
            self.assertEqual(self.publisher.create("https://cdn.example.com/image.jpg", "Original story"), "99887")
        args = request.call_args.args
        self.assertEqual(args[:2], ("POST", "12345/media"))
        self.assertNotIn("is_paid_partnership", args[2])

    def test_affiliate_requires_supported_login_and_sets_label(self):
        with patch.object(self.publisher, "_request") as request, self.assertRaises(PublisherError):
            self.publisher.create("https://cdn.example.com/image.jpg", "Ad. Commission disclosure.", True)
        request.assert_not_called()
        publisher = InstagramPublisher("v26.0", "12345", "token", "facebook")
        with patch.object(publisher, "_request", return_value={"id": "99887"}) as request:
            publisher.create("https://cdn.example.com/image.jpg", "Ad. Commission disclosure.", True)
        self.assertEqual(request.call_args.args[2]["is_paid_partnership"], "true")

    def test_bad_image_urls_fail_before_create(self):
        urls = (
            "http://cdn.example.com/img.jpg", "https://localhost/img.jpg",
            "https://127.0.0.1/img.jpg", "https://10.0.0.1/img.jpg",
            "https://[::1]/img.jpg", "https://[fc00::1]/img.jpg",
            "https://cdn.local/img.jpg", "https://user:pass@cdn.example.com/img.jpg",
            "https://cdn.example.com:8000/img.jpg", "https://cdn.example.com/img.jpg#fragment",
            "https://cdn.example.com/img.jpg\n", "https://cdn/img.jpg",
        )
        with patch.object(self.publisher, "_request") as request:
            for url in urls:
                with self.subTest(url=url), self.assertRaises(PublisherError):
                    self.publisher.create(url, "Original story")
        request.assert_not_called()

    def test_private_dns_and_failed_dns_rejected(self):
        for resolution in (
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))],
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443)),
             (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
            [],
        ):
            with patch("faceless_ig.publisher.socket.getaddrinfo", return_value=resolution):
                with self.assertRaises(PublisherError):
                    self.publisher.create("https://cdn.example.com/image.jpg", "Story")
        with patch("faceless_ig.publisher.socket.getaddrinfo", side_effect=socket.gaierror("secret")):
            with self.assertRaises(PublisherError) as context:
                self.publisher.create("https://cdn.example.com/image.jpg", "Story")
            self.assertNotIn("secret", str(context.exception))

    def test_caption_limits(self):
        with patch.object(self.publisher, "_request") as request:
            for caption in ("", "   ", "x" * 2201, None):
                with self.subTest(caption=repr(caption)[:20]), self.assertRaises(PublisherError):
                    self.publisher.create("https://cdn.example.com/image.jpg", caption)
        request.assert_not_called()

    def test_publish_uses_bearer_header_and_fixed_host(self):
        transport = self.response({"id": "123456789"})
        self.assertEqual(self.publisher.publish("99887"), "123456789")
        request = transport.call_args.args[0]
        self.assertEqual(request.full_url, "https://graph.instagram.com/v26.0/12345/media_publish")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-secret-token")
        self.assertEqual(parse_qs(request.data.decode()), {"creation_id": ["99887"]})
        self.assertNotIn("test-secret-token", request.full_url)
        transport.assert_called_once()

    def test_post_timeout_is_uncertain_and_not_retried(self):
        self.publisher._opener.open = Mock(side_effect=URLError("test-secret-token"))
        with self.assertRaises(PublishUncertain) as context:
            self.publisher.publish("99887")
        self.assertNotIn("test-secret-token", str(context.exception))
        self.publisher._opener.open.assert_called_once()

    def test_truncated_post_response_is_uncertain(self):
        transport = self.response({"id": "123456789"})
        transport.return_value.read.side_effect = IncompleteRead(b'{"id":', 12)
        with self.assertRaises(PublishUncertain):
            self.publisher.publish("99887")
        transport.assert_called_once()

    def test_post_5xx_is_uncertain_and_redacted(self):
        error = HTTPError(
            "https://graph.instagram.com/path?secret=bad", 503, "private message", {},
            io.BytesIO(b'{"error":{"message":"test-secret-token","code":2}}'),
        )
        self.publisher._opener.open = Mock(side_effect=error)
        with self.assertRaises(PublishUncertain) as context:
            self.publisher.publish("99887")
        self.assertIn("503", str(context.exception))
        self.assertNotIn("test-secret-token", str(context.exception))
        self.assertNotIn("private message", str(context.exception))
        self.publisher._opener.open.assert_called_once()

    def test_explicit_400_rejection_is_redacted_and_not_retried(self):
        error = HTTPError("https://graph.instagram.com/", 400, "secret", {}, io.BytesIO(
            b'{"error":{"message":"test-secret-token","code":190,"error_subcode":463}}'
        ))
        self.publisher._opener.open = Mock(side_effect=error)
        with self.assertRaises(PublisherError) as context:
            self.publisher.publish("99887")
        self.assertNotIsInstance(context.exception, PublishUncertain)
        self.assertIn("190", str(context.exception))
        self.assertNotIn("test-secret-token", str(context.exception))
        self.publisher._opener.open.assert_called_once()

    def test_malformed_post_response_is_uncertain(self):
        for body in (b"not-json", b"[]", b"{}", b'{"id":"wrong/id"}'):
            with self.subTest(body=body):
                transport = self.response(body)
                with self.assertRaises(PublishUncertain):
                    self.publisher.publish("99887")
                transport.assert_called_once()

    def test_read_failure_is_not_an_ambiguous_write(self):
        self.publisher._opener.open = Mock(side_effect=TimeoutError("test-secret-token"))
        with self.assertRaises(PublisherError) as context:
            self.publisher.status("99887")
        self.assertNotIsInstance(context.exception, PublishUncertain)
        self.assertNotIn("test-secret-token", str(context.exception))

    def test_published_status_is_preserved_for_reconciliation(self):
        with patch.object(self.publisher, "_request", return_value={"status_code": "PUBLISHED"}):
            self.assertEqual(self.publisher.status("99887")["code"], "PUBLISHED")
        with patch.object(self.publisher, "_request", return_value={"status_code": "mystery"}):
            with self.assertRaises(PublisherError):
                self.publisher.status("99887")

    def test_recent_media_does_not_follow_paging_urls(self):
        payload = {"data": [{"id": "77777", "caption": "[ref-123]", "permalink": "https://www.instagram.com/p/example/"}],
                   "paging": {"next": "https://evil.invalid/?access_token=secret"}}
        with patch.object(self.publisher, "_request", return_value=payload) as request:
            rows = self.publisher.recent_media()
        self.assertEqual(rows[0]["id"], "77777")
        self.assertEqual(rows[0]["timestamp"], "")
        request.assert_called_once()

    def test_identity_is_a_read_of_the_configured_account(self):
        with patch.object(self.publisher, "_request", return_value={"user_id": "12345", "username": "operator.daily"}) as request:
            identity = self.publisher.identity()
        self.assertEqual(identity, {"id": "12345", "username": "operator.daily"})
        request.assert_called_once_with("GET", "12345", {"fields": "user_id,username"})
        for payload in ({"user_id": "12345"}, {"user_id": "bad", "username": "operator.daily"},
                        {"user_id": "12345", "username": "bad\nsecret"}):
            with patch.object(self.publisher, "_request", return_value=payload):
                with self.assertRaises(PublisherError):
                    self.publisher.identity()

    def test_facebook_identity_uses_its_own_id_field(self):
        publisher = InstagramPublisher("v26.0", "12345", "token", "facebook")
        with patch.object(publisher, "_request", return_value={"id": "12345", "username": "operator.daily"}) as request:
            self.assertEqual(publisher.identity()["id"], "12345")
        request.assert_called_once_with("GET", "12345", {"fields": "id,username"})

    def test_media_details_preserves_unavailable_counts(self):
        payload = {"id": "77777", "caption": "Original", "media_type": "IMAGE", "username": "operator.daily",
                   "media_product_type": "FEED", "like_count": 0}
        with patch.object(self.publisher, "_request", return_value=payload) as request:
            result = self.publisher.media_details("77777")
        self.assertEqual(result["like_count"], 0)
        self.assertIsNone(result["comments_count"])
        self.assertEqual(result["username"], "operator.daily")
        self.assertEqual(request.call_args.args[0:2], ("GET", "77777"))
        for payload in ({"id": "77778"}, {"id": "77777", "like_count": True},
                        {"id": "77777", "caption": []}):
            with patch.object(self.publisher, "_request", return_value=payload), self.assertRaises(PublisherError):
                self.publisher.media_details("77777")

    def test_media_details_requires_verifiable_owner(self):
        for owner in ({"id": "12345"}, "12345", 12345):
            with patch.object(self.publisher, "_request", return_value={"id": "77777", "owner": owner}):
                self.assertEqual(self.publisher.media_details("77777")["owner"], {"id": "12345"})
        for extra in ({}, {"owner": {}}, {"owner": "bad"}, {"username": "bad\nname"}):
            with patch.object(self.publisher, "_request", return_value={"id": "77777", **extra}), self.assertRaises(PublisherError):
                self.publisher.media_details("77777")

    def test_insights_zero_missing_and_aggregate_envelopes(self):
        replies = [
            {"data": [{"name": "reach", "period": "lifetime", "values": [{"value": 0}]}]},
            {"data": []},
            {"data": [{"name": "shares", "period": "lifetime", "total_value": {"value": 8}}]},
        ]
        with patch.object(self.publisher, "_request", side_effect=replies) as request:
            result = self.publisher.media_insights("77777")
        self.assertEqual(result["metrics"], {"reach": 0, "saved": None, "shares": 8})
        self.assertEqual(result["available"], ["reach", "shares"])
        self.assertEqual(result["unavailable"], ["saved"])
        self.assertEqual(result["media_id"], "77777")
        self.assertIsNotNone(datetime.fromisoformat(result["fetched_at"]).tzinfo)
        self.assertEqual(request.call_count, 3)
        self.assertTrue(all(call.args[0] == "GET" for call in request.call_args_list))

    def test_unavailable_metric_does_not_hide_other_results(self):
        unavailable = PublisherError("Metric rejected", http_status=400, api_code=100)
        replies = [unavailable, {"data": [{"name": "saved", "values": [{"value": 3}]}]}]
        with patch.object(self.publisher, "_request", side_effect=replies):
            result = self.publisher.media_insights("77777", ["reach", "saved"])
        self.assertEqual(result["metrics"], {"reach": None, "saved": 3})
        self.assertEqual(result["unavailable_reasons"]["reach"], "metric_unavailable_or_unsupported")

    def test_auth_rate_limit_and_missing_object_errors_are_not_empty_insights(self):
        for error in (PublisherError("Expired", http_status=400, api_code=190),
                      PublisherError("Limited", http_status=429, retryable=True),
                      PublisherError("Missing object", http_status=400, api_code=100, api_subcode=33)):
            with patch.object(self.publisher, "_request", side_effect=error), self.assertRaises(PublisherError):
                self.publisher.media_insights("77777")

    def test_insight_names_are_explicit_not_silent_aliases(self):
        for metrics in (["views"], ["reach", "reach"], [], "reach", ["impressions"], ["reach/evil"]):
            with patch.object(self.publisher, "_request") as request, self.assertRaises(PublisherError):
                self.publisher.media_insights("77777", metrics)
            request.assert_not_called()
        with patch.object(self.publisher, "_request", return_value={"data": [
            {"name": "total_views", "values": [{"value": 14}]}]}):
            self.assertEqual(self.publisher.media_insights("77777", ["total_views"])["metrics"], {"total_views": 14})

    def test_ambiguous_malformed_and_non_lifetime_values_are_not_totals(self):
        variants = [
            {"values": [{"value": 2}, {"value": 4}]},
            {"period": "day", "values": [{"value": 3}]},
            {"values": [{"value": True}]},
            {"values": [{"value": -1}]},
            {"values": [{"value": float("nan")}]},
            {"values": [{"value": 10**1000}]},
            {"values": [{"value": {"breakdown": 2}}]},
            {"values": [{"value": 5}], "total_value": {"value": 6}},
        ]
        for variant in variants:
            with self.subTest(variant=variant), patch.object(self.publisher, "_request",
                    return_value={"data": [{"name": "reach", **variant}]}):
                result = self.publisher.media_insights("77777", ["reach"])
            self.assertIsNone(result["metrics"]["reach"])
            self.assertEqual(result["available"], [])

    def test_malformed_insight_dataset_raises(self):
        for payload in ({"data": {}}, {"data": [3]}, {"data": [
                {"name": "reach", "values": [{"value": 1}]},
                {"name": "reach", "values": [{"value": 2}]}]}):
            with patch.object(self.publisher, "_request", return_value=payload), self.assertRaises(PublisherError):
                self.publisher.media_insights("77777", ["reach"])

    def test_error_metadata_and_retry_after_are_safe(self):
        error = HTTPError("https://graph.instagram.com/?secret=x", 429, "private", {"Retry-After": "90"},
                          io.BytesIO(b'{"error":{"message":"test-secret-token","code":4,"error_subcode":7}}'))
        self.publisher._opener.open = Mock(side_effect=error)
        with self.assertRaises(PublisherError) as context:
            self.publisher.quota()
        failure = context.exception
        self.assertEqual((failure.http_status, failure.api_code, failure.api_subcode), (429, 4, 7))
        self.assertTrue(failure.retryable)
        self.assertEqual(failure.retry_after, 90.0)
        self.assertNotIn("test-secret-token", str(failure))
        self.publisher._opener.open.assert_called_once()

    def test_http_date_retry_after_and_uncertain_post_override(self):
        stamp = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=120), usegmt=True)
        error = HTTPError("https://graph.instagram.com/", 503, "private", {"Retry-After": stamp},
                          io.BytesIO(b'{"error":{"is_transient":true,"code":2}}'))
        self.publisher._opener.open = Mock(side_effect=error)
        with self.assertRaises(PublishUncertain) as context:
            self.publisher.publish("77777")
        self.assertFalse(context.exception.retryable)
        self.assertGreater(context.exception.retry_after, 115)
        self.assertLessEqual(context.exception.retry_after, 120)

    def test_truncated_error_body_still_returns_structured_failure(self):
        stream = Mock()
        stream.read.side_effect = IncompleteRead(b'{"error":', 100)
        error = HTTPError("https://graph.instagram.com/", 503, "secret", {}, stream)
        self.publisher._opener.open = Mock(side_effect=error)
        with self.assertRaises(PublisherError) as context:
            self.publisher.status("77777")
        self.assertTrue(context.exception.retryable)
        self.assertEqual(context.exception.http_status, 503)
        self.assertNotIn("secret", str(context.exception))

    def test_live_quota_not_a_hardcoded_number(self):
        for total in (25, 50, 100):
            payload = {"data": [{"quota_usage": 20, "config": {"quota_total": total, "quota_duration": 86400}}]}
            with patch.object(self.publisher, "_request", return_value=payload):
                quota = self.publisher.quota()
            self.assertEqual(quota["quota_total"], total)
            self.assertEqual(quota["remaining"], total - 20)
        with patch.object(self.publisher, "_request", return_value={"data": []}):
            with self.assertRaises(PublisherError):
                self.publisher.quota()

    def test_redirect_handler_never_forwards_bearer(self):
        handlers = [handler for handler in self.publisher._opener.handlers if type(handler).__name__ == "_NoRedirect"]
        self.assertEqual(len(handlers), 1)
        self.assertIsNone(handlers[0].redirect_request(None, None, 302, "", {}, "https://other.example"))


if __name__ == "__main__":
    unittest.main()
