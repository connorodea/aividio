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
