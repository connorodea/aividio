from datetime import UTC, datetime, timedelta

import pytest

from video_studio.analytics import JobRow, summarize


def make(
    status="succeeded",
    template="bold",
    created=None,
    finished=None,
    duration_ms=None,
    attempts=1,
    batch_id=None,
    source_job_id=None,
):
    created = created or datetime(2025, 1, 15, 12, tzinfo=UTC)
    return JobRow(
        status=status,
        template=template,
        created_at=created,
        started_at=created,
        finished_at=finished,
        duration_ms=duration_ms,
        attempts=attempts,
        batch_id=batch_id,
        source_job_id=source_job_id,
    )


NOW = datetime(2025, 1, 15, 13, tzinfo=UTC)


def row(day_offset, **kw):
    kw["created"] = NOW - timedelta(days=day_offset)
    return make(**kw)


class TestWindowFiltering:
    def test_excludes_outside_window(self):
        rows = [row(0), row(29, status="failed"), row(30), row(100)]
        out = summarize(rows, NOW, days=30)
        assert out["jobs_total"] == 3

    def test_includes_boundary(self):
        boundary = make(created=NOW - timedelta(days=30))
        assert summarize([boundary], NOW, 30)["jobs_total"] == 1


class TestStatusCounts:
    def test_by_status(self):
        rows = [make(), make(status="failed"), make(status="failed"), make(status="queued")]
        out = summarize(rows, NOW, 30)
        assert out["by_status"] == {"succeeded": 1, "failed": 2, "queued": 1}


class TestSuccessRate:
    def test_none_when_no_finished(self):
        out = summarize([make(status="running")], NOW, 30)
        assert out["success_rate"] is None

    def test_value(self):
        rows = [make(), make(), make(status="failed")]
        assert summarize(rows, NOW, 30)["success_rate"] == pytest.approx(2 / 3)


class TestTurnaround:
    def test_percentiles(self):
        rows = [make(created=NOW - timedelta(seconds=s), finished=NOW) for s in (10, 20, 30, 40, 100)]
        out = summarize(rows, NOW, 30)
        # nearest-rank: median -> 3rd of 5 sorted, p95 -> 5th of 5
        assert out["median_turnaround_s"] == 30
        assert out["p95_turnaround_s"] == 100

    def test_none_when_no_succeeded(self):
        assert summarize([make(status="failed")], NOW, 30)["median_turnaround_s"] is None


class TestRetries:
    def test_retries(self):
        rows = [make(attempts=3), make(attempts=1), make(attempts=2, status="failed")]
        assert summarize(rows, NOW, 30)["retries"] == 3


class TestByTemplate:
    def test_by_template(self):
        rows = [
            make(template="bold", duration_ms=1500),
            make(template="bold", duration_ms=500),
            make(template="calm", status="failed"),
        ]
        out = summarize(rows, NOW, 30)
        assert out["by_template"]["bold"] == {"jobs": 2, "succeeded": 2, "rendered_seconds": 2.0}
        assert out["by_template"]["calm"] == {"jobs": 1, "succeeded": 0, "rendered_seconds": 0.0}
        assert out["rendered_seconds"] == 2.0


class TestDaily:
    def test_length_and_zero_fill(self):
        out = summarize([row(0), row(0), row(1, status="failed")], NOW, days=7)
        daily = out["daily"]
        assert len(daily) == 7
        assert daily[0]["date"] == (NOW - timedelta(days=6)).date().isoformat()
        assert daily[-1]["date"] == NOW.date().isoformat()
        assert daily[-1] == {"date": NOW.date().isoformat(), "created": 2, "succeeded": 2, "failed": 0}
        assert daily[-2] == {
            "date": (NOW - timedelta(days=1)).date().isoformat(),
            "created": 1,
            "succeeded": 0,
            "failed": 1,
        }
        assert all(d["created"] == 0 for d in daily[:-2])


class TestEditsAndBatches:
    def test_counts(self):
        rows = [make(batch_id="b1"), make(source_job_id="j1"), make(batch_id="b2", source_job_id="j2"), make()]
        out = summarize(rows, NOW, 30)
        assert out["edits"] == 2
        assert out["batch_jobs"] == 2


class TestNaiveNow:
    def test_rejected(self):
        with pytest.raises(ValueError):
            summarize([], datetime(2025, 1, 15, 13))


@pytest.mark.db
def test_analytics_api_is_tenant_scoped(client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    _, ha = make_tenant("stats-a")
    _, hb = make_tenant("stats-b")
    client.post("/v1/jobs", json={"topic": "one"}, headers=ha)
    client.post("/v1/jobs", json={"topic": "two", "template": "calm"}, headers=ha)
    a = client.get("/v1/analytics?days=7", headers=ha).json()
    assert a["jobs_total"] == 2 and a["by_status"]["queued"] == 2 and len(a["daily"]) == 7
    assert set(a["by_template"]) == {"bold", "calm"}
    assert client.get("/v1/analytics", headers=hb).json()["jobs_total"] == 0
    assert client.get("/v1/analytics?days=0", headers=ha).status_code == 422
