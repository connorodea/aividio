import math

import pytest

from video_studio.experiments import Observation, Variant, plan_variants, summarize

VALID = ["bold", "minimal", "karaoke", "calm", "extra"]


class TestPlanVariants:
    def test_two_variants_get_keys_a_b(self):
        variants = plan_variants(["bold", "minimal"], VALID)
        assert variants == [
            Variant(key="A", template="bold"),
            Variant(key="B", template="minimal"),
        ]

    def test_duplicates_collapse(self):
        variants = plan_variants(["bold", "bold", "minimal"], VALID)
        assert [v.key for v in variants] == ["A", "B"]

    def test_four_variants(self):
        variants = plan_variants(["bold", "minimal", "karaoke", "calm"], VALID)
        assert [v.key for v in variants] == ["A", "B", "C", "D"]

    def test_too_few_distinct(self):
        with pytest.raises(ValueError, match="distinct"):
            plan_variants(["bold", "bold"], VALID)

    def test_too_many_distinct(self):
        with pytest.raises(ValueError, match="distinct"):
            plan_variants(VALID[:4] + ["extra"], VALID)

    def test_unknown_template_named(self):
        with pytest.raises(ValueError, match="unknown template id at position 2") as exc:
            plan_variants(["bold", "nope"], VALID)
        assert "nope" not in str(exc.value)

    def test_frozen_variant(self):
        variant = Variant(key="A", template="bold")
        with pytest.raises(AttributeError):
            variant.key = "B"


def two_variants():
    return plan_variants(["bold", "minimal"], VALID)


class TestSummarizeMath:
    def test_hand_computed_totals(self):
        variants = two_variants()
        observations = [
            Observation("A", impressions=100, views=50, watch_seconds=200.0, likes=10),
            Observation("A", impressions=50, views=25, watch_seconds=90.0, likes=5),
            Observation("B", impressions=150, views=30, watch_seconds=100.0, likes=3),
        ]
        result = summarize(variants, observations)
        a = result["variants"]["A"]
        assert a["impressions"] == 150
        assert a["views"] == 75
        assert a["watch_seconds"] == pytest.approx(290.0)
        assert a["likes"] == 15
        assert a["view_rate"] == pytest.approx(75 / 150)
        assert a["avg_watch_s"] == pytest.approx(290.0 / 75)
        assert a["like_rate"] == pytest.approx(15 / 75)
        b = result["variants"]["B"]
        assert b["view_rate"] == pytest.approx(30 / 150)
        assert b["avg_watch_s"] == pytest.approx(100.0 / 30)
        assert b["like_rate"] == pytest.approx(3 / 30)

    def test_zero_impressions_give_none_rates(self):
        variants = two_variants()
        result = summarize(variants, [Observation("A", 0, 0, 0.0, 0)])
        a = result["variants"]["A"]
        assert a["view_rate"] is None
        assert a["avg_watch_s"] is None
        assert a["like_rate"] is None
        assert result["winner"] is None

    def test_known_z_example(self):
        # 200/1000 vs 150/1000: unpooled two-sided p is about 0.0052.
        variants = two_variants()
        observations = [
            Observation("A", impressions=1000, views=200, watch_seconds=4000.0, likes=40),
            Observation("B", impressions=1000, views=150, watch_seconds=3000.0, likes=30),
        ]
        result = summarize(variants, observations)
        z = result["z"]
        p = result["p"]
        se = math.sqrt(0.2 * 0.8 / 1000 + 0.15 * 0.85 / 1000)
        expected_z = 0.05 / se
        assert z == pytest.approx(expected_z)
        expected_p = math.erfc(abs(expected_z) / math.sqrt(2))
        assert p == pytest.approx(expected_p)
        assert 0.001 < p < 0.01
        assert result["winner"] == "A"
        assert result["reason"] is None

    def test_insufficient_data(self):
        variants = two_variants()
        observations = [
            Observation("A", impressions=99, views=99, watch_seconds=1.0, likes=1),
            Observation("B", impressions=50, views=1, watch_seconds=1.0, likes=1),
        ]
        result = summarize(variants, observations)
        assert result["winner"] is None
        assert result["reason"] == "not enough data"
        assert "z" not in result

    def test_tie_means_no_significant_difference(self):
        variants = two_variants()
        observations = [
            Observation("A", impressions=1000, views=100, watch_seconds=1.0, likes=1),
            Observation("B", impressions=1000, views=100, watch_seconds=1.0, likes=1),
        ]
        result = summarize(variants, observations)
        assert result["winner"] is None
        assert result["reason"] == "no significant difference"

    def test_close_rates_not_significant(self):
        variants = two_variants()
        observations = [
            Observation("A", impressions=1000, views=100, watch_seconds=1.0, likes=1),
            Observation("B", impressions=1000, views=99, watch_seconds=1.0, likes=1),
        ]
        result = summarize(variants, observations)
        assert result["winner"] is None
        assert result["reason"] == "no significant difference"
        assert result["p"] > 0.05

    def test_unknown_variant_observation(self):
        variants = two_variants()
        with pytest.raises(ValueError, match="unknown variant 'Z'"):
            summarize(variants, [Observation("Z", 10, 1, 1.0, 0)])

    @pytest.mark.parametrize(
        "obs",
        [
            Observation("A", -1, 0, 0.0, 0),
            Observation("A", 10, -1, 0.0, 0),
            Observation("A", 10, 5, -1.0, 0),
            Observation("A", 10, 5, 1.0, -1),
        ],
    )
    def test_negative_numbers_raise(self, obs):
        variants = two_variants()
        with pytest.raises(ValueError, match="negative"):
            summarize(variants, [obs])
