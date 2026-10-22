"""Tests for the per-tenant template recommendation feedback loop."""

from datetime import UTC, datetime, timedelta

import pytest

from video_studio import experiments
from video_studio.recommend import ExperimentResult, recommend

NOW = datetime(2024, 6, 1, tzinfo=UTC)

TEMPLATES = ["tpl-a", "tpl-b", "tpl-c", "tpl-d"]
DEFAULT = "tpl-default"


def make_result(
    experiment_id: str,
    finished_at: datetime,
    winning_template: str,
    losing_template: str,
    win_rate: int = 300,
    lose_rate: int = 150,
    impressions: int = 1000,
) -> ExperimentResult:
    return ExperimentResult(
        experiment_id=experiment_id,
        finished_at=finished_at,
        variants={"A": winning_template, "B": losing_template},
        observations=[
            experiments.Observation("A", impressions, win_rate, 60.0 * win_rate, win_rate // 2),
            experiments.Observation("B", impressions, lose_rate, 60.0 * lose_rate, lose_rate // 2),
        ],
    )


def test_no_evidence_returns_default():
    result = make_result("e1", NOW - timedelta(days=1), "tpl-a", "tpl-b")
    # Not enough impressions per variant to declare a winner.
    result = ExperimentResult(
        experiment_id=result.experiment_id,
        finished_at=result.finished_at,
        variants=result.variants,
        observations=[
            experiments.Observation("A", 10, 8, 100.0, 4),
            experiments.Observation("B", 10, 2, 30.0, 1),
        ],
    )
    out = recommend([result], TEMPLATES, DEFAULT, NOW)
    assert out["template"] == DEFAULT
    assert out["confidence"] == "none"
    assert out["reason"] == "no significant experiments yet"
    assert out["scores"]["tpl-a"]["win_weight"] == 0.0


def test_single_winner():
    result = make_result("e1", NOW, "tpl-a", "tpl-b")
    out = recommend([result], TEMPLATES, DEFAULT, NOW)
    assert out["template"] == "tpl-a"
    assert out["confidence"] == "low"
    assert out["reason"] is None
    assert out["scores"]["tpl-a"]["wins"] == 1
    assert out["scores"]["tpl-b"]["tried"] == 1


def test_recency_decay_newer_wins():
    old_days = timedelta(days=60)
    new_result = make_result("new", NOW, "tpl-c", "tpl-a")
    old_one = make_result("old1", NOW - old_days, "tpl-b", "tpl-a")
    old_two = make_result("old2", NOW - old_days, "tpl-b", "tpl-c")
    out = recommend(
        [old_one, old_two, new_result], TEMPLATES, DEFAULT, NOW, half_life_days=30.0
    )
    # tpl-b: 0.25 + 0.25 = 0.5 total; tpl-c: 1.0 from the fresh experiment.
    assert out["scores"]["tpl-b"]["win_weight"] == pytest.approx(0.5)
    assert out["scores"]["tpl-c"]["win_weight"] == pytest.approx(1.0)
    assert out["template"] == "tpl-c"


def test_tie_break_by_pooled_view_rate():
    first = make_result("e1", NOW, "tpl-a", "tpl-b", win_rate=300, impressions=1000)
    second = make_result(
        "e2", NOW, "tpl-c", "tpl-d", win_rate=600, impressions=1000
    )
    out = recommend([first, second], TEMPLATES, DEFAULT, NOW)
    # Equal weight (1.0 each); tpl-c pooled rate 0.6 beats tpl-a's 0.3.
    assert out["scores"]["tpl-a"]["win_weight"] == pytest.approx(
        out["scores"]["tpl-c"]["win_weight"]
    )
    assert out["template"] == "tpl-c"


def test_unknown_templates_ignored():
    result = make_result("e1", NOW, "tpl-gone", "tpl-zap")
    out = recommend([result], TEMPLATES, DEFAULT, NOW)
    assert "tpl-gone" not in out["scores"]
    assert out["template"] == DEFAULT
    assert out["confidence"] == "none"
    assert out["scores"]["tpl-a"]["impressions"] == 0


def test_naive_now_rejected():
    result = make_result("e1", NOW, "tpl-a", "tpl-b")
    with pytest.raises(ValueError):
        recommend([result], TEMPLATES, DEFAULT, NOW.replace(tzinfo=None))


def test_experiments_counts_experiments_not_observations():
    result = make_result("e1", NOW, "tpl-a", "tpl-b")
    doubled = ExperimentResult(result.experiment_id, result.finished_at, result.variants,
                               result.observations + result.observations)
    out = recommend([doubled], TEMPLATES, DEFAULT, NOW)
    assert out["scores"]["tpl-a"]["experiments"] == 1
    assert out["scores"]["tpl-a"]["impressions"] == 2000


def test_experiment_with_one_known_variant_pools_but_never_wins():
    removed = make_result("e1", NOW, "tpl-a", "tpl-retired")
    out = recommend([removed], TEMPLATES, DEFAULT, NOW)
    assert out["template"] == DEFAULT and out["confidence"] == "none"
    assert out["scores"]["tpl-a"]["impressions"] == 1000 and out["scores"]["tpl-a"]["wins"] == 0
