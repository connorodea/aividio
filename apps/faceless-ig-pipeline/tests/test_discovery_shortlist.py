"""Bounded, niche-aware metadata discovery without live network requests."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import copy
import unittest

from faceless_ig.content import discover
from faceless_ig.editorial import shortlist_feed_metadata


NOW = datetime.now(timezone.utc)
PAGE = {
    "niche": "Practical business automation",
    "topic_tags": ["AI", "workflow"],
    "editorial": {"keywords": ["AI", "workflow"], "exclude_keywords": ["conference"]},
    "allowed_domains": ["official.example"],
    "source_max_age_days": 14,
}
ARTICLE_TEXT = ("Operators can compare the documented limitation with their own needs. " * 9)


def entry(index, title, *, days=1, host="official.example"):
    at = NOW - timedelta(days=days)
    return f"<item><title>{title}</title><link>https://{host}/{index}</link><pubDate>{at.isoformat()}</pubDate></item>"


def feed(*items):
    return ("<rss><channel>" + "".join(items) + "</channel></rss>").encode()


def make_fetch(data, body_matching=()):
    calls = []
    def fetch(url, domains, **kwargs):
        calls.append(url)
        if url.endswith("/feed"):
            return data, "application/rss+xml"
        text = ARTICLE_TEXT
        if url.rsplit("/", 1)[-1] in body_matching:
            text += " AI workflow automation reduces repetitive data entry by using a documented process."
        return ("<html><article>" + text + "</article></html>").encode(), "text/html"
    return fetch, calls


class MetadataShortlistTests(unittest.TestCase):
    def test_older_relevant_title_survives_more_than_fetch_budget_newest_offtopic(self):
        stories = [entry(i, f"Sports results and fixtures {i}", days=0.05+i*0.002)
                   for i in range(100)]
        stories.append(entry("useful", "New AI workflow automation feature", days=4))
        mocked, calls = make_fetch(feed(*stories))
        with patch("faceless_ig.content._fetch", side_effect=mocked):
            result = discover(["https://official.example/feed"], ["official.example"],
                              limit=4, page=PAGE)
        self.assertEqual([a["url"] for a in result], ["https://official.example/useful"])
        self.assertLessEqual(len(calls), 1 + 4 * 4)

    def test_generic_title_with_body_only_relevance_is_sampled_at_old_end(self):
        stories = [entry(i, f"Sports brief {i}", days=0.05+i*0.002)
                   for i in range(95)]
        stories.append(entry("body", "Release notes", days=6))
        mocked, calls = make_fetch(feed(*stories), body_matching={"body"})
        with patch("faceless_ig.content._fetch", side_effect=mocked):
            result = discover(["https://official.example/feed"], ["official.example"],
                              limit=4, page=PAGE)
        self.assertEqual([a["url"] for a in result], ["https://official.example/body"])
        self.assertIn("https://official.example/body", calls)
        self.assertLessEqual(len(calls), 17)

    def test_stale_future_excluded_offdomain_and_duplicate_articles_never_selected(self):
        stories = [entry("exclude", "AI conference tickets", days=1),
                   entry("stale", "AI workflow yesterday", days=20),
                   entry("future", "AI workflow tomorrow", days=-1),
                   entry("outside", "AI workflow release", days=1, host="untrusted.example"),
                   entry("good", "AI workflow documentation update", days=2),
                   entry("good", "AI workflow documentation update", days=2)]
        mocked, calls = make_fetch(feed(*stories))
        with patch("faceless_ig.content._fetch", side_effect=mocked):
            result = discover(["https://official.example/feed"], ["official.example"],
                              limit=4, page=PAGE)
        self.assertEqual([a["url"] for a in result], ["https://official.example/good"])
        self.assertEqual(calls, ["https://official.example/feed", "https://official.example/good"])

    def test_bad_url_port_cannot_abort_other_valid_feed_items(self):
        stories = [
            entry("malformed", "AI wrong port", host="official.example:invalid"),
            entry("good", "AI workflow documentation", days=2),
        ]
        mocked, calls = make_fetch(feed(*stories))
        with patch("faceless_ig.content._fetch", side_effect=mocked):
            result = discover(["https://official.example/feed"], ["official.example"],
                              limit=4, page=PAGE)
        self.assertEqual([a["url"] for a in result], ["https://official.example/good"])
        self.assertEqual(calls, ["https://official.example/feed", "https://official.example/good"])

    def test_metadata_shortlist_is_deterministic_nonmutating_and_reserves_scouts(self):
        values = [{"title": f"Sports round-up {i}", "url": f"https://official.example/{i}"}
                  for i in range(100)]
        values.append({"title": "AI automation update", "url": "https://official.example/ai"})
        original = copy.deepcopy(values)
        first = shortlist_feed_metadata(values, PAGE, 12, 4)
        second = shortlist_feed_metadata(values, PAGE, 12, 4)
        self.assertEqual(first, second)
        self.assertEqual(values, original)
        self.assertIn(values[-1], first)
        self.assertIn(values[0], first)
        self.assertIn(values[-2], first)
        self.assertLessEqual(len(first), 12)


if __name__ == "__main__":
    unittest.main()
