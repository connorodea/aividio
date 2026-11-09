"""Job execution must not contaminate later requests or audit records."""

import io
import json
import logging
import uuid

import pytest

from video_studio import jobs, observability


def test_explicit_audit_job_id_wins_over_context():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(observability.JsonFormatter())
    logger = logging.getLogger("video_studio.audit")
    old_handlers, old_propagate, old_level = logger.handlers, logger.propagate, logger.level
    token = observability.job_id_var.set("previous-job")
    logger.handlers, logger.propagate, logger.level = [handler], False, logging.INFO
    try:
        observability.audit("job.created", job_id="current-job", api_key="synthetic-secret")
        entries = [json.loads(line) for line in stream.getvalue().splitlines()]
        event = next(entry for entry in entries if entry["msg"] == "job.created")
        assert event["job_id"] == "current-job"
        assert "synthetic-secret" not in stream.getvalue()
    finally:
        observability.job_id_var.reset(token)
        logger.handlers, logger.propagate, logger.level = old_handlers, old_propagate, old_level


@pytest.mark.parametrize("fails", [False, True])
def test_job_execution_restores_context_on_return_and_failure(monkeypatch, fails):
    token = observability.job_id_var.set("caller-job")

    def execute_job(*args):
        observability.bind(job_id="worker-job")
        if fails:
            raise RuntimeError("synthetic failure")
        return jobs.JobStatus.SUCCEEDED

    monkeypatch.setattr(jobs, "_execute", execute_job)
    try:
        if fails:
            with pytest.raises(RuntimeError, match="synthetic failure"):
                jobs.execute(uuid.uuid4(), None, None, True)
        else:
            assert jobs.execute(uuid.uuid4(), None, None, True) == jobs.JobStatus.SUCCEEDED
        assert observability.job_id_var.get() == "caller-job"
    finally:
        observability.job_id_var.reset(token)


@pytest.mark.parametrize("fails", [False, True])
def test_job_execution_isolates_sentry_scope_and_restores_tags(monkeypatch, fails):
    import sentry_sdk

    from video_studio.telemetry import set_job_context

    # Fake no-network Sentry environment
    monkeypatch.setattr(sentry_sdk, "is_initialized", lambda: True)

    outer_scope = sentry_sdk.get_isolation_scope()
    original_tags = dict(outer_scope._tags)
    outer_scope.set_tag("outer_key", "outer_value")

    def execute_job(*args):
        assert observability.job_id_var.get() == "caller-job"
        set_job_context("inner-job-id", "tenant-uuid")
        observability.bind(job_id="inner-job-id")
        assert sentry_sdk.get_isolation_scope()._tags.get("job_id") == "inner-job-id"
        if fails:
            raise RuntimeError("synthetic failure")
        return jobs.JobStatus.SUCCEEDED

    monkeypatch.setattr(jobs, "_execute", execute_job)
    token = observability.job_id_var.set("caller-job")
    try:
        if fails:
            with pytest.raises(RuntimeError, match="synthetic failure"):
                jobs.execute(uuid.uuid4(), None, None, True)
        else:
            assert jobs.execute(uuid.uuid4(), None, None, True) == jobs.JobStatus.SUCCEEDED

        current_outer_tags = sentry_sdk.get_isolation_scope()._tags
        assert "job_id" not in current_outer_tags
        assert "tenant" not in current_outer_tags
        assert current_outer_tags.get("outer_key") == "outer_value"
        assert observability.job_id_var.get() == "caller-job"
    finally:
        observability.job_id_var.reset(token)
        outer_scope._tags = original_tags


def test_job_isolation_scope_survives_broken_enter_without_swallowing_body_errors(monkeypatch):
    import sentry_sdk

    class BrokenScope:
        def __enter__(self):
            raise RuntimeError("sentry enter broken")

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(sentry_sdk, "isolation_scope", lambda: BrokenScope())
    monkeypatch.setattr(jobs, "_execute", lambda *args: (_ for _ in ()).throw(ValueError("job body failed")))
    with pytest.raises(ValueError, match="job body failed"):
        jobs.execute(uuid.uuid4(), None, None, True)
