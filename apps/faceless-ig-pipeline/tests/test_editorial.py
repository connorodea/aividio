import copy
from datetime import datetime, timedelta, timezone
import json
import unittest

from faceless_ig.editorial import headline_similarity, is_near_duplicate, plan_candidates


NOW = datetime(2026, 10, 27, 12, tzinfo=timezone.utc)
PAGE = {"niche": "Practical AI automation", "topic_tags": ["AI", "automation"],
        "allowed_domains": ["official.example", "preferred.example"],
        "source_max_age_days": 14,
        "editorial": {"keywords": ["AI", "automation", "workflow"],
                      "preferred_domains": ["preferred.example"],
                      "pillars": [{"id": "workflow", "keywords": ["workflow"],
                                   "angles": ["what changed", "one useful limitation"]},
                                  {"id": "tools", "keywords": ["software"],
                                   "angles": ["a practical capability", "a documented trade-off"]}]}}


def article(name="a", title="AI workflow automation", age=1, host="official.example", text=None):
    return {"url": f"https://{host}/{name}", "title": title,
            "published_at": (NOW - timedelta(days=age)).isoformat(),
            "text": text or "The AI software adds automation support for reusable workflows."}


def post(headline="", highlight="", pillar="workflow", angle="what changed", source_title="", encoded=True):
    payload = {"draft": {"headline": headline, "highlight": highlight, "source_title": source_title},
               "editorial": {"pillar": pillar, "angle": angle}}
    return {"payload": json.dumps(payload) if encoded else payload, "slot": NOW.isoformat()}


class EditorialRankingTests(unittest.TestCase):
    def test_ranked_selection_skips_unrelated_latest_story(self):
        unrelated = article("sports", "Football championship results", 0,
                            text="Teams played a championship game with a late winning goal.")
        result = plan_candidates([unrelated, article()], PAGE, [], NOW)
        self.assertEqual([r["article"]["url"] for r in result], [article()["url"]])
        detail = result[0]["editorial"]
        self.assertEqual(detail["score"], round(sum(detail["score_breakdown"].values()), 2))
        self.assertGreater(detail["score_breakdown"]["niche_fit"], 0)
        self.assertIn("AI", detail["matched_keywords"])

    def test_newer_and_owner_preferred_sources_have_traceable_effect(self):
        old = article("old", age=12)
        fresh = article("fresh", age=1)
        preferred = article("preferred", age=1, host="preferred.example")
        result = plan_candidates([old, fresh, preferred], PAGE, [], NOW)
        self.assertEqual([r["article"]["url"] for r in result],
                         [preferred["url"], fresh["url"], old["url"]])
        self.assertEqual(result[0]["editorial"]["score_breakdown"]["source_preference"], 10)

    def test_topic_matching_handles_acronyms_without_substring_matches(self):
        page = {"niche": "AI", "source_max_age_days": 14}
        good = article("good", "Artificial intelligence for operators", text="The assistant supports tool selection.")
        bad = article("bad", "New chair designs", text="A chair factory introduces padded seats.")
        self.assertEqual(len(plan_candidates([bad, good], page, [], NOW)), 1)

    def test_explicit_keywords_override_niche_fallback(self):
        page = copy.deepcopy(PAGE)
        page["editorial"]["keywords"] = ["invoice"]
        result = plan_candidates([article(), article("invoice", "Invoice workflow update")], page, [], NOW)
        self.assertEqual(len(result), 1)
        self.assertIn("invoice", result[0]["article"]["url"])

    def test_source_allowlist_dates_exclusions_and_duplicate_urls(self):
        page = copy.deepcopy(PAGE)
        page["editorial"]["exclude_keywords"] = ["conference"]
        good = article()
        rows = [article("future", age=-1), article("stale", age=15),
                article("outsider", host="unlisted.example"),
                article("exclude", "AI conference tickets"), good, dict(good),
                dict(article("bad-date"), published_at="not a timestamp"),
                dict(article("naive"), published_at="2026-10-27T10:00:00")]
        result = plan_candidates(rows, page, [], NOW)
        self.assertEqual([r["article"]["url"] for r in result], [good["url"]])

    def test_seen_source_and_lightly_rewritten_source_title_are_suppressed(self):
        history = [dict(post(source_title="Automate weekly invoice processing with reusable workflows"),
                        source_url=article()["url"])]
        reworded = article("reworded", "Reusable workflows automate weekly invoice processing")
        result = plan_candidates([article(), reworded, article("fresh", "New AI model supports coding")], PAGE, history, NOW)
        self.assertEqual([r["article"]["url"] for r in result], ["https://official.example/fresh"])

    def test_pillars_and_angles_rotate_without_forcing_unrelated_pillar(self):
        # Both pillars match equally, so a less-used relevant pillar wins.
        history = [post(pillar="workflow", angle="what changed")]
        result = plan_candidates([article()], PAGE, history, NOW)
        self.assertEqual(result[0]["editorial"]["pillar"], "tools")
        # A workflow-only story retains its relevant pillar and changes angle.
        result = plan_candidates([article("workflow", "Workflow change", text="AI automation creates a reusable workflow.")], PAGE, history, NOW)
        self.assertEqual(result[0]["editorial"]["pillar"], "workflow")
        self.assertEqual(result[0]["editorial"]["angle"], "one useful limitation")

    def test_tie_breaks_are_deterministic_and_inputs_are_unchanged(self):
        items = [article("z"), article("a")]
        originals = copy.deepcopy(items)
        first = plan_candidates(items, PAGE, [], NOW)
        second = plan_candidates(list(reversed(items)), PAGE, [], NOW)
        self.assertEqual(first, second)
        self.assertEqual(items, originals)

    def test_malformed_history_is_ignored_and_naive_now_rejected(self):
        result = plan_candidates([article()], PAGE, [None, {"payload": "not json"}], NOW)
        self.assertEqual(len(result), 1)
        with self.assertRaises(ValueError):
            plan_candidates([article()], PAGE, [], datetime(2026, 10, 27))


class DuplicateTests(unittest.TestCase):
    def test_reordering_and_light_rewording_are_duplicates(self):
        history = [post("Automate your weekly invoice workflow", "START SMALL")]
        self.assertTrue(is_near_duplicate("Start small: automate the weekly", "INVOICE WORKFLOW", history))
        self.assertTrue(is_near_duplicate("Automate your weekly invoice workflows", "START SMALL", history))

    def test_distinct_topics_numbers_and_negations_are_preserved(self):
        self.assertFalse(is_near_duplicate("AI tools simplify weekly code reviews", "CHECK THE DIFF", [post("AI tools simplify weekly invoice processing", "CHECK THE TOTAL")]))
        self.assertEqual(headline_similarity("Process 10 invoices using reusable AI workflows", "Process 20 invoices using reusable AI workflows"), 0)
        self.assertEqual(headline_similarity("Do not automate approval of customer refunds", "Automate approval of customer refunds"), 0)

    def test_decoded_payload_and_short_exact_match(self):
        self.assertTrue(is_near_duplicate("Track Every Action", "", [post("TRACK EVERY ACTION!", encoded=False)]))
        self.assertFalse(is_near_duplicate("Track every workflow", "", [post("Track every action")]))

    def test_bad_threshold_and_empty_history(self):
        for threshold in (True, .2, 2, "0.9"):
            with self.subTest(threshold=threshold), self.assertRaises(ValueError):
                is_near_duplicate("headline", "", [], threshold)
        self.assertFalse(is_near_duplicate("headline", "", []))


if __name__ == "__main__":
    unittest.main()
