"""Provider setup errors must leave a claimed job in a recoverable state."""

import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from video_studio import jobs
from video_studio.db import Base, Job, JobStatus, Tenant
from video_studio.providers.base import ProviderError


@pytest.fixture
def isolated_job(monkeypatch, tmp_path):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    tenant_id, job_id = uuid.uuid4(), uuid.uuid4()
    with sessions.begin() as db:
        db.add(Tenant(id=tenant_id, name="isolated"))
        db.add(Job(id=job_id, tenant_id=tenant_id, topic="test", template="bold", status=JobStatus.QUEUED))
    monkeypatch.setattr(jobs, "session_scope", sessions.begin)
    render = Mock()
    monkeypatch.setattr(jobs, "run_pipeline", render)
    try:
        yield sessions, job_id, SimpleNamespace(data_dir=tmp_path), render
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("retryable", "final_attempt", "expected"),
    [
        (False, False, JobStatus.FAILED),
        (False, True, JobStatus.FAILED),
        (True, False, JobStatus.QUEUED),
        (True, True, JobStatus.FAILED),
    ],
)
def test_provider_setup_errors_update_persisted_job(monkeypatch, isolated_job, retryable, final_attempt, expected):
    sessions, job_id, settings, render = isolated_job

    def fail_setup(*_args, **_kwargs):
        raise ProviderError("missing provider configuration", retryable=retryable)

    monkeypatch.setattr(jobs, "_job_providers", fail_setup)
    if retryable and not final_attempt:
        with pytest.raises(jobs.RetryableJobError, match="missing provider configuration"):
            jobs.execute(job_id, settings, None, final_attempt)
    else:
        assert jobs.execute(job_id, settings, None, final_attempt) == expected
    with sessions() as db:
        row = db.get(Job, job_id)
        assert row.status == expected
        assert row.error == "missing provider configuration"
        assert (row.finished_at is not None) == (expected == JobStatus.FAILED)
        assert row.result is None
        assert row.attempts == 1
    render.assert_not_called()


def test_unexpected_caption_setup_error_is_sanitized(monkeypatch, isolated_job):
    sessions, job_id, settings, render = isolated_job
    monkeypatch.setattr(jobs, "_caption_choice", Mock(side_effect=ValueError("private setup detail")))
    assert jobs.execute(job_id, settings, SimpleNamespace(director=None), False) == JobStatus.FAILED
    with sessions() as db:
        row = db.get(Job, job_id)
        assert row.status == JobStatus.FAILED
        assert row.error == "internal error: ValueError"
        assert row.finished_at is not None
    render.assert_not_called()


@pytest.mark.parametrize("final_attempt", [False, True])
def test_job_directory_failure_does_not_read_partial_output(monkeypatch, isolated_job, final_attempt):
    sessions, job_id, settings, render = isolated_job
    monkeypatch.setattr(jobs, "job_dir", Mock(side_effect=OSError("storage unavailable")))
    partial = Mock()
    monkeypatch.setattr(jobs, "_partial", partial)
    if final_attempt:
        assert jobs.execute(job_id, settings, None, True) == JobStatus.FAILED
    else:
        with pytest.raises(jobs.RetryableJobError, match="storage unavailable"):
            jobs.execute(job_id, settings, None, False)
    with sessions() as db:
        row = db.get(Job, job_id)
        assert row.status == (JobStatus.FAILED if final_attempt else JobStatus.QUEUED)
        assert row.error == "storage unavailable"
        assert (row.finished_at is not None) == final_attempt
        assert row.result is None
    partial.assert_not_called()
    render.assert_not_called()


def test_provider_failure_before_job_directory_exists_skips_partial(monkeypatch, isolated_job):
    sessions, job_id, settings, render = isolated_job
    monkeypatch.setattr(jobs, "_job_providers", Mock(side_effect=ProviderError("missing key", retryable=False)))
    partial = Mock()
    monkeypatch.setattr(jobs, "_partial", partial)
    assert jobs.execute(job_id, settings, None, False) == JobStatus.FAILED
    with sessions() as db:
        row = db.get(Job, job_id)
        assert row.status == JobStatus.FAILED and row.result is None
    partial.assert_not_called()
    render.assert_not_called()


def test_provider_failure_preserves_existing_partial_as_failed(monkeypatch, isolated_job):
    sessions, job_id, settings, render = isolated_job
    with sessions() as db:
        tenant_id = db.get(Job, job_id).tenant_id
    directory = jobs.job_dir(settings.data_dir, tenant_id, job_id)
    directory.mkdir(parents=True)
    monkeypatch.setattr(jobs, "_job_providers", Mock(side_effect=ProviderError("missing key", retryable=False)))
    partial = Mock(return_value={"director": {"state": "incomplete"}})
    monkeypatch.setattr(jobs, "_partial", partial)
    assert jobs.execute(job_id, settings, None, False) == JobStatus.FAILED
    with sessions() as db:
        row = db.get(Job, job_id)
        assert row.status == JobStatus.FAILED
        assert row.result == {"director": {"state": "incomplete"}}
    partial.assert_called_once_with(directory)
    render.assert_not_called()
