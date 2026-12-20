"""Runtime behaviour tests: the celery generate() task, the stale-job reaper thread, heartbeats,
job-execution state transitions and rate-limiter edge paths. Everything is offline and deterministic."""

import contextlib
import dataclasses
import logging
import time
import types
import uuid
from datetime import timedelta

import celery.exceptions
import pytest
import redis.exceptions
from sqlalchemy import update

from video_studio import jobs, ratelimit
from video_studio.config import get_settings
from video_studio.db import Job, JobStatus, session_scope, utcnow
from video_studio.jobs import JobDeferred, RetryableJobError, claim, execute, reap_stale
from video_studio.pipeline import Cancelled
from video_studio.providers.base import ProviderError
from video_studio.ratelimit import LIMITS, Limit, MemoryRateLimiter, RedisRateLimiter, Verdict
from video_studio.render import RenderError

# --------------------------------------------------------------------- fakes / helpers


class FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class _FakeScript:
    """Stands in for the registered Lua script: records calls, returns scripted results or errors."""

    def __init__(self, result=None, error=None) -> None:
        self.result, self.error, self.calls = result, error, []

    def __call__(self, *, keys, args, client):
        self.calls.append({"keys": keys, "args": args, "client": client})
        if self.error is not None:
            raise self.error
        return self.result


class _FakeRedis:
    def __init__(self, script: _FakeScript) -> None:
        self.script, self.scripts_registered = script, []

    def register_script(self, source: str) -> _FakeScript:
        self.scripts_registered.append(source)
        return self.script


class FakeCeleryTask:
    """Stands in for the bound celery task: records retry() requests instead of scheduling them."""

    def __init__(self, retries: int = 0, max_retries: int = 3) -> None:
        self.request = types.SimpleNamespace(retries=retries)
        self.max_retries = max_retries
        self.retry_calls: list[dict] = []

    def retry(self, exc=None, countdown=None, max_retries=None, **_kwargs):
        self.retry_calls.append({"exc": exc, "countdown": countdown, "max_retries": max_retries})
        raise celery.exceptions.Retry() from exc


class _ImmediateEvent:
    """threading.Event stand-in whose wait() never parks, so the reaper loop runs flat out."""

    def wait(self, timeout=None) -> bool:
        return True


def _fake_thread_cls(seen: list):
    class _FakeThread:
        def __init__(self, target=None, name=None, daemon=None) -> None:
            self.target, self.name, self.daemon = target, name, daemon
            self.started = False
            seen.append(self)

        def start(self) -> None:
            self.started = True
            with contextlib.suppress(SystemExit):  # the sentinel ends the loop; a real thread would simply die
                self.target()

    return _FakeThread


def _raw_generate(worker_module):
    """The undecorated task body; its first parameter is the celery task instance (self)."""
    fn = worker_module.generate.__wrapped__
    return getattr(fn, "__func__", fn)


# --------------------------------------------------------------------- worker (no database)


def test_generate_task_success_passes_job_id_and_final_flag(monkeypatch):
    from video_studio import worker

    job_id = uuid.uuid4()
    seen = {}

    def fake_execute(jid, _settings, providers, final_attempt):
        seen.update(job_id=jid, providers=providers, final_attempt=final_attempt)
        return JobStatus.SUCCEEDED

    monkeypatch.setattr(worker, "execute", fake_execute)
    task = FakeCeleryTask(retries=0, max_retries=3)
    result = _raw_generate(worker)(task, str(job_id))
    assert result == JobStatus.SUCCEEDED.value
    assert seen == {"job_id": job_id, "providers": None, "final_attempt": False}
    assert task.retry_calls == []


@pytest.mark.parametrize("retries,final", [(0, False), (2, False), (3, True), (9, True)])
def test_generate_task_flags_final_attempt_at_the_retry_cap(monkeypatch, retries, final):
    from video_studio import worker

    captured = {}

    def fake_execute(_jid, _settings, _providers, final_attempt):
        captured["final_attempt"] = final_attempt
        return JobStatus.FAILED

    monkeypatch.setattr(worker, "execute", fake_execute)
    task = FakeCeleryTask(retries=retries, max_retries=3)
    assert _raw_generate(worker)(task, str(uuid.uuid4())) == JobStatus.FAILED.value
    assert captured["final_attempt"] is final


def test_generate_task_job_deferred_retries_without_spending_a_retry(monkeypatch):
    from video_studio import worker

    def deferred(_jid, _settings, _providers, final_attempt):
        raise JobDeferred("tenant is at its concurrency limit")

    monkeypatch.setattr(worker, "execute", deferred)
    task = FakeCeleryTask(retries=4, max_retries=3)
    with pytest.raises(celery.exceptions.Retry):
        _raw_generate(worker)(task, str(uuid.uuid4()))
    (call,) = task.retry_calls
    assert call["countdown"] == worker.JOB_DEFER_COUNTDOWN_S
    assert call["max_retries"] == worker.max_defer_retries(get_settings())
    assert call["max_retries"] is not None
    assert call["max_retries"] > task.max_retries
    assert isinstance(call["exc"], JobDeferred)


@pytest.mark.parametrize("retries,countdown", [(0, 15), (1, 30), (2, 60), (4, 240), (5, 300), (11, 300)])
def test_generate_task_retryable_error_backoff_is_exponential_and_capped(monkeypatch, retries, countdown):
    from video_studio import worker

    def boom(_jid, _settings, _providers, final_attempt):
        raise RetryableJobError("transient provider failure")

    monkeypatch.setattr(worker, "execute", boom)
    task = FakeCeleryTask(retries=retries, max_retries=5)
    with pytest.raises(celery.exceptions.Retry):
        _raw_generate(worker)(task, str(uuid.uuid4()))
    (call,) = task.retry_calls
    assert call["countdown"] == countdown  # min(300, 15 * 2 ** retries)
    assert call["max_retries"] is None
    assert isinstance(call["exc"], RetryableJobError)


def test_enqueue_dispatches_the_generate_task_with_a_string_job_id(monkeypatch):
    from video_studio import worker

    dispatched = []

    class _FakeGenerate:
        @staticmethod
        def delay(job_id: str):
            dispatched.append(job_id)

    monkeypatch.setattr(worker, "generate", _FakeGenerate)
    job_id = uuid.uuid4()
    worker.enqueue(job_id)
    assert dispatched == [str(job_id)]  # the broker payload must be a plain string


class _NullScope:
    def __enter__(self):
        return None

    def __exit__(self, *_exc):
        return False


def test_reaper_thread_requeues_reaped_jobs_through_enqueue(monkeypatch):
    from video_studio import worker

    stale = [uuid.uuid4(), uuid.uuid4()]
    passes: list[int] = []

    def fake_reap_stale():
        if passes:
            raise SystemExit  # sentinel: stops the otherwise infinite loop during its second pass
        passes.append(1)
        return stale

    enqueued = []
    monkeypatch.setattr("video_studio.jobs.reap_stale", fake_reap_stale)
    monkeypatch.setattr("video_studio.jobs.requeue_lost", lambda: [])
    monkeypatch.setattr(worker, "enqueue", lambda job_id: enqueued.append(job_id))
    seen: list = []
    monkeypatch.setattr("threading.Thread", _fake_thread_cls(seen))
    monkeypatch.setattr("threading.Event", _ImmediateEvent)

    worker._start_reaper()

    assert passes == [1]
    assert enqueued == stale  # every reaped job id is handed to enqueue, in reap order
    (thread,) = seen
    assert thread.started is True
    assert thread.name == "stale-job-reaper" and thread.daemon is True


def test_periodic_pass_sends_lost_jobs_even_when_the_stale_pass_fails(monkeypatch, caplog):
    from video_studio import worker

    lost = uuid.uuid4()

    def broken():
        raise RuntimeError("stale pass down")

    enqueued = []
    monkeypatch.setattr("video_studio.jobs.reap_stale", broken)
    monkeypatch.setattr("video_studio.jobs.requeue_lost", lambda: [lost])
    monkeypatch.setattr("video_studio.ingest.expire_uploads", lambda *_: 0)
    monkeypatch.setattr("video_studio.db.session_scope", _NullScope)
    monkeypatch.setattr(worker, "enqueue", enqueued.append)

    with caplog.at_level(logging.WARNING, logger="video_studio.worker"):
        worker.periodic_pass()

    assert enqueued == [lost]
    assert "reaper pass failed" in caplog.text


def test_reaper_thread_survives_a_failed_pass_and_keeps_looping(monkeypatch, caplog):
    from video_studio import worker

    passes: list[int] = []

    def fake_reap_stale():
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("database unavailable")
        if len(passes) >= 3:
            raise SystemExit
        return []

    enqueued = []
    monkeypatch.setattr("video_studio.jobs.reap_stale", fake_reap_stale)
    monkeypatch.setattr("video_studio.jobs.requeue_lost", lambda: [])
    monkeypatch.setattr(worker, "enqueue", lambda job_id: enqueued.append(job_id))
    seen: list = []
    monkeypatch.setattr("threading.Thread", _fake_thread_cls(seen))
    monkeypatch.setattr("threading.Event", _ImmediateEvent)

    with caplog.at_level(logging.WARNING, logger="video_studio.worker"):
        worker._start_reaper()

    assert len(passes) == 3  # the failed pass did not stop the loop
    assert enqueued == []
    assert seen[0].started is True
    assert "reaper pass failed" in caplog.text
    assert "database unavailable" in caplog.text  # the traceback is attached via exc_info


# --------------------------------------------------------------------- heartbeat (no database)


def test_heartbeat_thread_stamps_the_job_and_survives_a_missed_write(monkeypatch, caplog):
    beats: list = []
    pending_failure = [True]

    def fake_set(job_id, **values):
        if pending_failure:
            pending_failure.pop()
            raise RuntimeError("connection reset by peer")
        beats.append((job_id, values))

    monkeypatch.setattr(jobs, "_set", fake_set)
    monkeypatch.setattr(jobs, "HEARTBEAT_S", 0.02)
    job_id = uuid.uuid4()
    with caplog.at_level(logging.WARNING, logger="video_studio.jobs"):
        with jobs._Heartbeat(job_id) as hb:
            deadline = time.monotonic() + 5
            while len(beats) < 3 and time.monotonic() < deadline:
                time.sleep(0.005)
    assert len(beats) >= 3  # a failed beat is retried on the next tick
    assert all(jid == job_id and set(values) == {"heartbeat_at"} for jid, values in beats)
    assert "heartbeat failed" in caplog.text and "connection reset by peer" in caplog.text
    assert not hb._thread.is_alive()  # __exit__ stopped and joined the thread
    assert hb._thread.name == f"heartbeat-{job_id}" and hb._thread.daemon is True


# --------------------------------------------------------------------- ratelimit (no database)


def test_redis_limiter_passes_bucket_shape_to_the_script_and_parses_allowed():
    script = _FakeScript(result=(1, 5, 0))
    client = _FakeRedis(script)
    limiter = RedisRateLimiter(client, prefix="vs:test:")
    verdict = limiter.hit("key-1", Limit(30, 0.5), cost=3)
    assert verdict == Verdict(True, 5, 0)
    assert script.calls == [{"keys": ["vs:test:key-1"], "args": [30, 0.5, 3], "client": client}]
    assert any("HMSET" in source and "PEXPIRE" in source for source in client.scripts_registered)


@pytest.mark.parametrize("retry_ms,expected_s", [(0, 0), (1, 1), (1000, 1), (1001, 2), (1500, 2), (59999, 60)])
def test_redis_limiter_rounds_retry_after_up_to_whole_seconds(retry_ms, expected_s):
    verdict = RedisRateLimiter(_FakeRedis(_FakeScript(result=(0, 7, retry_ms)))).hit("k", Limit(4, 2.0))
    assert verdict == Verdict(False, 7, expected_s)


def test_redis_limiter_translates_a_negative_retry_after_to_minus_one():
    verdict = RedisRateLimiter(_FakeRedis(_FakeScript(result=(0, 0, -1)))).hit("k", Limit(5, 0.0))
    assert verdict == Verdict(False, 0, -1)  # no refill: there is no meaningful wait time


@pytest.mark.parametrize(
    "error",
    [
        redis.exceptions.ConnectionError("connection refused"),
        redis.exceptions.TimeoutError("socket timed out"),
    ],
)
def test_redis_limiter_fails_open_on_redis_errors(error):
    verdict = RedisRateLimiter(_FakeRedis(_FakeScript(error=error))).hit("k", Limit(10, 1.0))
    assert verdict == Verdict(True, -1, 0)  # availability beats limiting while Redis is down


def test_redis_limiter_does_not_swallow_non_redis_errors():
    with pytest.raises(ValueError, match="corrupt script result"):
        RedisRateLimiter(_FakeRedis(_FakeScript(error=ValueError("corrupt script result")))).hit("k", Limit(10, 1.0))


def test_fail_open_warning_is_throttled_to_once_per_interval(monkeypatch, caplog):
    clock = FakeClock()
    monkeypatch.setattr(ratelimit, "time", types.SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(ratelimit._FailOpen, "_last_warning_ts", 0.0)
    expected = Verdict(True, -1, 0)
    with caplog.at_level(logging.WARNING, logger="video_studio.ratelimit"):
        assert ratelimit._FailOpen.warn() == expected
        clock.advance(1.0)
        assert ratelimit._FailOpen.warn() == expected  # inside the 60 s window: no second warning
        clock.advance(59.0)
        assert ratelimit._FailOpen.warn() == expected
    assert caplog.text.count("RateLimiter unavailable; failing open") == 2


def test_memory_limiter_without_refill_denies_forever():
    clock = FakeClock()
    limiter = MemoryRateLimiter(clock)
    limit = Limit(capacity=2, refill_per_s=0.0)
    assert limiter.hit("k", limit).allowed
    assert limiter.hit("k", limit).allowed
    denied = limiter.hit("k", limit)
    assert not denied.allowed and denied.remaining == 0 and denied.retry_after_s == -1
    clock.advance(3600.0)
    still = limiter.hit("k", limit)
    assert not still.allowed and still.retry_after_s == -1  # nothing ever refills


def test_memory_limiter_denies_cost_above_capacity_without_draining_the_bucket():
    clock = FakeClock()
    limiter = MemoryRateLimiter(clock)
    limit = Limit(capacity=2, refill_per_s=1.0)
    verdict = limiter.hit("k", limit, cost=5)
    assert not verdict.allowed
    assert verdict.remaining == 2  # a denied request leaves the bucket untouched
    assert verdict.retry_after_s == 3  # deficit (5 - 2) tokens at 1 token/s
    clock.advance(10.0)  # fully refilled
    again = limiter.hit("k", limit, cost=5)
    assert not again.allowed and again.remaining == 2 and again.retry_after_s == 3


def test_memory_limiter_tolerates_a_clock_that_steps_backwards():
    clock = FakeClock()
    limiter = MemoryRateLimiter(clock)
    limit = Limit(capacity=5, refill_per_s=10.0)
    assert limiter.hit("k", limit, cost=1).allowed
    clock.advance(-100.0)  # an NTP-style backwards step must not mint tokens
    verdict = limiter.hit("k", limit, cost=1)
    assert verdict.allowed and verdict.remaining == 3


def test_memory_limiter_remaining_truncates_fractional_tokens():
    clock = FakeClock()
    limiter = MemoryRateLimiter(clock)
    limit = Limit(capacity=3, refill_per_s=2.0)
    limiter.hit("k", limit, cost=2)  # tokens: 1
    clock.advance(0.25)  # +0.5 -> 1.5 tokens
    verdict = limiter.hit("k", limit, cost=1)  # tokens: 0.5
    assert verdict.allowed and verdict.remaining == 0


# --------------------------------------------------------------------- jobs (database)


def _make_job(tenant_id: str, **kw) -> uuid.UUID:
    with session_scope() as db:
        job = Job(tenant_id=uuid.UUID(tenant_id), topic="runtime test", **kw)
        db.add(job)
        db.flush()
        return job.id


_FAKE_PROVIDERS = types.SimpleNamespace(role="injected-providers")
_FAKE_TEMPLATE = types.SimpleNamespace(role="injected-template")


def _local_settings():
    """Settings that never take the S3 upload branch, whatever the environment configures."""
    settings = get_settings()
    if getattr(settings, "storage_backend", "local") == "local":
        return settings
    if hasattr(settings, "model_copy"):  # pydantic v2
        return settings.model_copy(update={"storage_backend": "local"})
    if hasattr(settings, "copy"):  # pydantic v1
        return settings.copy(update={"storage_backend": "local"})
    return dataclasses.replace(settings, storage_backend="local")


def _must_not_build_providers(*_args, **_kwargs):
    raise AssertionError("build_providers must not be called when providers are injected")


def _must_not_run_pipeline(*_args, **_kwargs):
    raise AssertionError("run_pipeline must not be reached on this path")


def _provider_error(message: str, retryable: bool) -> ProviderError:
    try:
        return ProviderError(message, retryable=retryable)
    except TypeError:  # ProviderError(message) with the flag set as an attribute
        exc = ProviderError(message)
        exc.retryable = retryable
        return exc


def _raising_pipeline(exc: BaseException):
    def _run(*_args, **_kwargs):
        raise exc

    return _run


_FAKE_BUNDLE = {"title": "t", "source": "fallback"}


def _patch_pipeline(monkeypatch, run_pipeline_fn) -> None:
    # jobs.py binds run_pipeline at import time; build_providers and get_template are imported inside execute().
    monkeypatch.setattr(jobs, "run_pipeline", run_pipeline_fn)
    # The fake pipelines write no timeline; the metadata bundle has its own tests (tests/test_metadata*.py).
    monkeypatch.setattr("video_studio.metadata.write_bundle", lambda *_a, **_k: _FAKE_BUNDLE)
    monkeypatch.setattr("video_studio.pipeline.build_providers", _must_not_build_providers)
    monkeypatch.setattr("video_studio.templates.get_template", lambda _name: _FAKE_TEMPLATE)


@pytest.mark.db
def test_claim_moves_a_queued_job_to_running_and_clears_stale_error(make_tenant):
    tid, _ = make_tenant("rt-claim-ok", plan="business")
    job_id = _make_job(tid, status=JobStatus.QUEUED, error="previous failure")
    job = claim(job_id)
    assert job is not None
    assert job.status == JobStatus.RUNNING and job.attempts == 1
    assert job.error is None and job.heartbeat_at is not None and job.started_at is not None
    with session_scope() as db:
        row = db.get(Job, job_id)
        assert row.status == JobStatus.RUNNING and row.error is None
    assert claim(job_id) is None  # a second worker is refused while the heartbeat is fresh


@pytest.mark.db
def test_claim_guards_cancellation_terminal_and_missing_jobs(make_tenant):
    tid, _ = make_tenant("rt-claim-guards", plan="business")
    assert claim(uuid.uuid4()) is None  # unknown job: nothing to do

    done = _make_job(tid, status=JobStatus.SUCCEEDED)
    assert claim(done) is None
    with session_scope() as db:
        assert db.get(Job, done).status == JobStatus.SUCCEEDED  # terminal jobs are left alone

    cancelled = _make_job(tid, status=JobStatus.QUEUED, cancel_requested=True)
    assert claim(cancelled) is None
    with session_scope() as db:
        row = db.get(Job, cancelled)
        assert row.status == JobStatus.CANCELLED and row.finished_at is not None and row.attempts == 0

    unproven = _make_job(tid, status=JobStatus.RUNNING, started_at=utcnow())  # never heart-beat
    job = claim(unproven)  # without a heartbeat there is no proof of a live worker, so it is reclaimed
    assert job is not None and job.attempts == 1 and job.heartbeat_at is not None


@pytest.mark.db
def test_claim_defers_when_the_plan_concurrency_budget_is_spent(make_tenant, monkeypatch):
    tid, _ = make_tenant("rt-claim-defer", plan="business")
    _make_job(tid, status=JobStatus.RUNNING, started_at=utcnow(), heartbeat_at=utcnow())
    queued = _make_job(tid, status=JobStatus.QUEUED)
    monkeypatch.setattr("video_studio.usage.plan_for", lambda _t: types.SimpleNamespace(max_concurrent_jobs=1))
    with pytest.raises(JobDeferred):
        claim(queued)
    with session_scope() as db:
        row = db.get(Job, queued)
        assert row.status == JobStatus.QUEUED and row.attempts == 0  # the failed claim spent nothing


@pytest.mark.db
def test_execute_success_records_progress_and_result(make_tenant, monkeypatch):
    tid, _ = make_tenant("rt-exec-success", plan="business")
    job_id = _make_job(tid, status=JobStatus.QUEUED)

    def fake_run_pipeline(
        topic,
        _directory,
        providers_arg,
        _settings,
        *,
        on_stage,
        is_cancelled,
        on_progress,
        template,
        max_duration_ms,
        look,
        **_options,
    ):
        assert topic == "runtime test"
        assert providers_arg is _FAKE_PROVIDERS and template is _FAKE_TEMPLATE
        assert max_duration_ms > 0
        assert look.transition == "auto" and look.effects is True  # defaults when the job set neither
        on_stage("scripting")
        on_progress(0.0, "starting")  # the first write always lands
        on_progress(0.005, "tiny")  # throttled: too soon and too small a jump
        on_progress(0.5, "halfway")  # lands: the bar moved by >= 2 points
        with session_scope() as db:
            row = db.get(Job, job_id)
            assert row.status == JobStatus.RUNNING and row.stage == "scripting"
            assert row.progress == 0.5 and row.detail == "halfway"
        assert is_cancelled() is False
        on_progress(1.0, "wrapped")  # completion progress is never throttled
        with session_scope() as db:
            assert db.get(Job, job_id).detail == "wrapped"
        return {"duration_ms": 250, "size_bytes": 1024}

    _patch_pipeline(monkeypatch, fake_run_pipeline)
    assert execute(job_id, _local_settings(), _FAKE_PROVIDERS, final_attempt=False) == JobStatus.SUCCEEDED
    with session_scope() as db:
        row = db.get(Job, job_id)
        assert row.status == JobStatus.SUCCEEDED and row.error is None
        assert row.progress == 1.0 and row.detail == "done" and row.stage is None
        visuals = row.result.pop("visuals")  # every job records the visuals it asked for and used
        assert {"requested", "used"} <= set(visuals)
        assert row.result == {"duration_ms": 250, "size_bytes": 1024, "metadata": _FAKE_BUNDLE}
        assert row.finished_at is not None and row.attempts == 1 and row.heartbeat_at is not None


@pytest.mark.db
def test_execute_cancellation_mid_run_marks_the_job_cancelled(make_tenant, monkeypatch):
    tid, _ = make_tenant("rt-exec-cancel", plan="business")
    job_id = _make_job(tid, status=JobStatus.QUEUED)

    def fake_run_pipeline(
        topic,
        _directory,
        _providers,
        _settings,
        *,
        on_stage,
        is_cancelled,
        on_progress,
        template,
        max_duration_ms,
        look,
        **_options,
    ):
        on_stage("rendering")
        assert is_cancelled() is False
        with session_scope() as db:
            db.execute(update(Job).where(Job.id == job_id).values(cancel_requested=True))
        assert is_cancelled() is True  # the cancel flag is observed through the live callback
        raise Cancelled()

    _patch_pipeline(monkeypatch, fake_run_pipeline)
    assert execute(job_id, _local_settings(), _FAKE_PROVIDERS, final_attempt=False) == JobStatus.CANCELLED
    with session_scope() as db:
        row = db.get(Job, job_id)
        assert row.status == JobStatus.CANCELLED and row.finished_at is not None
        assert row.stage == "rendering" and row.attempts == 1  # mid-run state is preserved


@pytest.mark.db
def test_execute_retryable_provider_error_requeues_the_job(make_tenant, monkeypatch):
    tid, _ = make_tenant("rt-exec-retry", plan="business")
    job_id = _make_job(tid, status=JobStatus.QUEUED)
    _patch_pipeline(monkeypatch, _raising_pipeline(_provider_error("upstream 503", retryable=True)))
    with pytest.raises(RetryableJobError, match="upstream 503"):
        execute(job_id, _local_settings(), _FAKE_PROVIDERS, final_attempt=False)
    with session_scope() as db:
        row = db.get(Job, job_id)
        assert row.status == JobStatus.QUEUED and "upstream 503" in row.error
        assert row.attempts == 1 and row.finished_at is None  # not terminal: it will be retried


@pytest.mark.db
def test_execute_retryable_error_on_the_final_attempt_fails_permanently(make_tenant, monkeypatch):
    tid, _ = make_tenant("rt-exec-final", plan="business")
    job_id = _make_job(tid, status=JobStatus.QUEUED)
    _patch_pipeline(monkeypatch, _raising_pipeline(_provider_error("upstream 503", retryable=True)))
    assert execute(job_id, _local_settings(), _FAKE_PROVIDERS, final_attempt=True) == JobStatus.FAILED
    with session_scope() as db:
        row = db.get(Job, job_id)
        assert row.status == JobStatus.FAILED and "upstream 503" in row.error and row.finished_at is not None


@pytest.mark.db
def test_execute_permanent_provider_error_fails_without_a_retry(make_tenant, monkeypatch):
    tid, _ = make_tenant("rt-exec-perm", plan="business")
    job_id = _make_job(tid, status=JobStatus.QUEUED)
    _patch_pipeline(monkeypatch, _raising_pipeline(_provider_error("script rejected: bad topic", retryable=False)))
    assert execute(job_id, _local_settings(), _FAKE_PROVIDERS, final_attempt=False) == JobStatus.FAILED
    with session_scope() as db:
        row = db.get(Job, job_id)
        assert row.status == JobStatus.FAILED and "script rejected" in row.error and row.finished_at is not None


@pytest.mark.db
def test_execute_render_error_is_not_retryable(make_tenant, monkeypatch):
    tid, _ = make_tenant("rt-exec-render", plan="business")
    job_id = _make_job(tid, status=JobStatus.QUEUED)
    _patch_pipeline(monkeypatch, _raising_pipeline(RenderError("ffmpeg exploded")))
    assert execute(job_id, _local_settings(), _FAKE_PROVIDERS, final_attempt=False) == JobStatus.FAILED
    with session_scope() as db:
        row = db.get(Job, job_id)
        assert row.status == JobStatus.FAILED and "ffmpeg exploded" in row.error


@pytest.mark.db
def test_execute_oserror_is_retryable_by_default(make_tenant, monkeypatch):
    tid, _ = make_tenant("rt-exec-oserr", plan="business")
    job_id = _make_job(tid, status=JobStatus.QUEUED)
    _patch_pipeline(monkeypatch, _raising_pipeline(OSError("disk full")))
    with pytest.raises(RetryableJobError, match="disk full"):
        execute(job_id, _local_settings(), _FAKE_PROVIDERS, final_attempt=False)
    with session_scope() as db:
        row = db.get(Job, job_id)
        assert row.status == JobStatus.QUEUED and "disk full" in row.error


@pytest.mark.db
def test_execute_unexpected_crash_reports_a_sanitised_error(make_tenant, monkeypatch):
    tid, _ = make_tenant("rt-exec-crash", plan="business")
    job_id = _make_job(tid, status=JobStatus.QUEUED)
    _patch_pipeline(monkeypatch, _raising_pipeline(ValueError("secret internal state")))
    assert execute(job_id, _local_settings(), _FAKE_PROVIDERS, final_attempt=False) == JobStatus.FAILED
    with session_scope() as db:
        row = db.get(Job, job_id)
        assert row.error == "internal error: ValueError"  # type only: internals are not leaked
        assert "secret" not in row.error and row.status == JobStatus.FAILED


@pytest.mark.db
def test_execute_returns_current_status_for_unclaimable_jobs(make_tenant):
    tid, _ = make_tenant("rt-exec-unclaim", plan="business")
    done = _make_job(tid, status=JobStatus.SUCCEEDED)
    assert execute(done, _local_settings(), _FAKE_PROVIDERS, final_attempt=False) == JobStatus.SUCCEEDED
    assert execute(uuid.uuid4(), _local_settings(), _FAKE_PROVIDERS, final_attempt=False) == JobStatus.FAILED
    with session_scope() as db:
        assert db.get(Job, done).attempts == 0  # nothing was claimed


@pytest.mark.db
def test_execute_cancels_a_queued_job_with_a_pending_cancel(make_tenant):
    tid, _ = make_tenant("rt-exec-cancelq", plan="business")
    job_id = _make_job(tid, status=JobStatus.QUEUED, cancel_requested=True)
    assert execute(job_id, _local_settings(), _FAKE_PROVIDERS, final_attempt=False) == JobStatus.CANCELLED
    with session_scope() as db:
        row = db.get(Job, job_id)
        assert row.status == JobStatus.CANCELLED and row.finished_at is not None and row.attempts == 0


@pytest.mark.db
def test_execute_propagates_job_deferred_from_claim(make_tenant, monkeypatch):
    tid, _ = make_tenant("rt-exec-defer", plan="business")
    _make_job(tid, status=JobStatus.RUNNING, started_at=utcnow(), heartbeat_at=utcnow())
    queued = _make_job(tid, status=JobStatus.QUEUED)
    monkeypatch.setattr("video_studio.usage.plan_for", lambda _t: types.SimpleNamespace(max_concurrent_jobs=1))
    _patch_pipeline(monkeypatch, _must_not_run_pipeline)
    with pytest.raises(JobDeferred):
        execute(queued, _local_settings(), _FAKE_PROVIDERS, final_attempt=False)
    with session_scope() as db:
        row = db.get(Job, queued)
        assert row.status == JobStatus.QUEUED and row.attempts == 0


@pytest.mark.db
def test_reap_stale_window_is_configurable_and_requeues_are_reported(make_tenant, caplog):
    tid, _ = make_tenant("rt-reap-window", plan="business")
    ancient = utcnow() - timedelta(seconds=200)
    stale = _make_job(tid, status=JobStatus.RUNNING, started_at=ancient, heartbeat_at=ancient)
    fresh = _make_job(tid, status=JobStatus.RUNNING, started_at=utcnow(), heartbeat_at=utcnow())
    with caplog.at_level(logging.WARNING, logger="video_studio.jobs"):
        reaped = reap_stale(stale_after_s=120)
    assert stale in reaped and fresh not in reaped
    assert str(stale)[:8] in caplog.text and "re-queued" in caplog.text
    wider = reap_stale(stale_after_s=3600)  # sweeps every tenant; only this test's jobs are asserted
    assert stale not in wider and fresh not in wider  # neither is older than the wider window
    with session_scope() as db:
        row = db.get(Job, stale)
        assert row.status == JobStatus.QUEUED and row.detail == "worker lost; re-queued"


# --------------------------------------------------------------------- api (database)


@pytest.mark.db
def test_api_write_limit_verdict_drives_status_headers_and_enqueue(client, make_tenant, monkeypatch):
    from video_studio import api, worker

    enqueued = []

    def record_enqueue(job_id):
        enqueued.append(job_id)

    original_enqueue = worker.enqueue
    monkeypatch.setattr("video_studio.worker.enqueue", record_enqueue)
    for attr, value in list(vars(api).items()):  # also cover a direct `from ...worker import enqueue`
        if value is original_enqueue:
            monkeypatch.setattr(api, attr, record_enqueue)

    class _ScriptedLimiter:
        def __init__(self) -> None:
            self.pending, self.calls = [], []

        def hit(self, key, limit, cost=1):
            self.calls.append((key, limit, cost))
            return self.pending.pop(0) if self.pending else Verdict(True, 99, 0)

    limiter = _ScriptedLimiter()
    monkeypatch.setattr(api, "_LIMITER", limiter)
    _tid, headers = make_tenant("rt-verdict", plan="business")

    allowed = client.post("/v1/jobs", json={"topic": "verdict allowed"}, headers=headers)
    assert allowed.status_code == 202
    assert len(enqueued) == 1
    uuid.UUID(str(enqueued[0]))  # the enqueued payload round-trips as a uuid

    limiter.pending.append(Verdict(False, 0, 7))
    denied = client.post("/v1/jobs", json={"topic": "verdict denied"}, headers=headers)
    assert denied.status_code == 429
    assert denied.headers["Retry-After"] == "7"  # the verdict's retry_after_s is passed through verbatim
    assert len(enqueued) == 1  # a denied request never reaches the queue
    assert limiter.calls and all(isinstance(key, str) and key for key, _limit, _cost in limiter.calls)
    assert any(limit is LIMITS["write"] for _key, limit, _cost in limiter.calls)


# --------------------------------------------------------------------- s3 upload after a successful render


class _FailingStore:
    def __init__(self) -> None:
        self.puts: list[tuple] = []

    def put_file(self, key, path, content_type):
        self.puts.append((key, path, content_type))
        raise ConnectionError("s3 unreachable")


def _s3_settings():
    return get_settings().model_copy(update={"storage_backend": "s3"})


@pytest.mark.db
@pytest.mark.parametrize("final_attempt", [False, True])
def test_execute_s3_upload_failure_requeues_or_fails(make_tenant, monkeypatch, final_attempt):
    tid, _ = make_tenant(f"rt-s3-fail-{final_attempt}", plan="business")
    job_id = _make_job(tid, status=JobStatus.QUEUED)
    store = _FailingStore()
    _patch_pipeline(monkeypatch, lambda *_a, **_k: {"duration_ms": 1, "size_bytes": 1})
    monkeypatch.setattr("video_studio.objectstore.from_settings", lambda _s: store)
    if final_attempt:
        assert execute(job_id, _s3_settings(), _FAKE_PROVIDERS, final_attempt=True) == JobStatus.FAILED
    else:
        with pytest.raises(RetryableJobError, match="s3 unreachable"):
            execute(job_id, _s3_settings(), _FAKE_PROVIDERS, final_attempt=False)
    assert len(store.puts) == 1 and store.puts[0][0].endswith("output.mp4")
    with session_scope() as db:
        row = db.get(Job, job_id)
        if final_attempt:
            assert row.status == JobStatus.FAILED and row.error == "upload failed" and row.finished_at is not None
        else:
            assert row.status == JobStatus.QUEUED and row.error == "upload failed: ConnectionError"
            assert row.finished_at is None


# --------------------------------------------------------------------- worker logging hook


def test_worker_logging_signal_configures_json_logging_at_the_configured_level(monkeypatch):
    from video_studio import worker

    levels = []
    monkeypatch.setattr("video_studio.observability.configure_logging", levels.append)
    worker._json_logging(signal=None, sender=None)
    assert levels == [get_settings().log_level]
