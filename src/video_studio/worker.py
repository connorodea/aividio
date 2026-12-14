import math
import threading
import time
import uuid
from collections.abc import Callable

from celery import Celery
from celery.signals import setup_logging, worker_ready

from video_studio.config import Settings, get_settings
from video_studio.jobs import JobDeferred, RetryableJobError, execute, fail_deferred
from video_studio.telemetry import init_telemetry

RENDER_QUEUE = "render"
FAST_QUEUE = "fast"
PUBLISH_QUEUE = "publish"
ALL_QUEUES = (RENDER_QUEUE, FAST_QUEUE, PUBLISH_QUEUE)
JOB_DEFER_COUNTDOWN_S = 20

TASK_ROUTES: dict[str, dict[str, str]] = {
    "video_studio.generate": {"queue": RENDER_QUEUE},
    "video_studio.agent_*": {"queue": FAST_QUEUE},
    "video_studio.publish_due": {"queue": PUBLISH_QUEUE},
}

_settings = get_settings()
celery_app = Celery("video_studio", broker=_settings.redis_url, backend=None)
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue=RENDER_QUEUE,
    task_routes=TASK_ROUTES,
    task_always_eager=_settings.celery_eager,
    task_eager_propagates=True,
    broker_connection_retry_on_startup=True,
)
app = celery_app
init_telemetry("worker", _settings)


def max_defer_retries(settings: Settings) -> int:
    """Upper bound on Celery JobDeferred retries derived from VS_JOB_DEFER_MAX_SECONDS."""
    return max(1, math.ceil(settings.job_defer_max_seconds / JOB_DEFER_COUNTDOWN_S))


def task_time_limits(settings: Settings) -> tuple[int, int]:
    """Celery (soft, hard) time limits in seconds for a render job.

    The budget is render_timeout_s per ffmpeg call. A job runs a few calls per scene plus the final encode, so the
    allowance is two fixed calls plus one per started minute of the longest video any plan allows. The hard limit is
    5 minutes past the soft one, so the soft handler can fail the job first. The per-process ffmpeg watchdog in
    render.py fires long before either limit for a single stuck ffmpeg.
    """
    from video_studio.quotas import PLANS

    overrides = [
        v
        for v in (
            settings.max_video_seconds_free,
            settings.max_video_seconds_pro,
            settings.max_video_seconds_business,
        )
        if v is not None
    ]
    longest = max([*(plan.max_video_seconds for plan in PLANS.values()), *overrides])
    stages = 2 + math.ceil(longest / 60)
    soft = settings.render_timeout_s * stages
    return soft, soft + 300


_RENDER_SOFT_LIMIT, _RENDER_HARD_LIMIT = task_time_limits(_settings)


def supervise(
    name: str,
    step: Callable[[], object],
    interval: Callable[[], float] | float,
    *,
    passes: int | None = None,
) -> None:
    """Run `step` every `interval` seconds (forever unless `passes` is set). A failing pass is logged with its
    traceback and the loop goes on. The last-run gauge moves after every pass, failed or not, so a loop that stops
    looping shows as a stale timestamp rather than a silent gap."""
    import logging

    from video_studio.observability import worker_loop_last_run_timestamp_seconds
    from video_studio.observability_metrics import publish_worker_loop_heartbeat

    log = logging.getLogger(__name__)
    done = 0
    while passes is None or done < passes:
        try:
            step()
        except Exception:
            log.warning("%s pass failed", name, exc_info=True)
        now_ts = time.time()
        worker_loop_last_run_timestamp_seconds.set(now_ts, name)
        publish_worker_loop_heartbeat(name, now_ts)
        done += 1
        threading.Event().wait(interval() if callable(interval) else interval)


def periodic_pass() -> None:
    """Re-queue jobs whose worker died or whose message was lost; delete expired uploads. Each part fails alone."""
    import logging

    from video_studio.db import session_scope
    from video_studio.ingest import expire_uploads
    from video_studio.jobs import reap_stale, requeue_lost

    log = logging.getLogger(__name__)
    try:
        for job_id in reap_stale():
            enqueue(job_id)
    except Exception:
        log.warning("reaper pass failed", exc_info=True)
    try:
        for job_id in requeue_lost():
            enqueue(job_id)
    except Exception:
        log.warning("lost-job pass failed", exc_info=True)
    try:
        with session_scope() as db:
            expired = expire_uploads(db, get_settings())
        if expired:
            log.info("deleted %d expired upload(s)", expired)
    except Exception:
        log.warning("upload expiry pass failed", exc_info=True)
    try:
        from video_studio import reference_service, style_from_url

        reference_service.sweep(get_settings())
        style_from_url.sweep_expired_scratch(get_settings())
    except Exception:
        log.warning("reference media expiry pass failed", exc_info=True)
    try:
        from video_studio.studio.agent_job import recover_deliveries

        recover_deliveries(get_settings())
    except Exception:
        log.warning("editing job recovery failed", exc_info=True)
    try:
        from video_studio.serve_api import expire_serve_assets

        with session_scope() as db:
            expired_assets = expire_serve_assets(db, get_settings())
        if expired_assets:
            log.info("deleted %d expired serve asset(s)", expired_assets)
    except Exception:
        log.warning("serve asset expiry pass failed", exc_info=True)
    try:
        publication_pass()
    except Exception:
        log.warning("publication pass failed", exc_info=True)


def publication_pass() -> dict:
    """Send stopped uploads to reconciliation; when publishing is on, start due uploads and poll YouTube."""
    import logging

    from video_studio import publications
    from video_studio.db import session_scope

    settings = get_settings()
    with session_scope() as db:
        lost = publications.expire_leases(db)
        due = publications.due_count(db)
    if lost:
        logging.getLogger(__name__).warning("%d publication upload(s) need reconciliation", len(lost))
    if not settings.publishing_enabled:
        return {"lost": len(lost), "started": 0, "changed": 0}
    started = min(due, settings.publish_batch)
    for _ in range(started):
        publish_due.delay()
    changed = publications.poll_youtube(session_scope, settings.signing_secret)
    from video_studio import social

    changed_social = social.poll(session_scope, settings.signing_secret)
    return {"lost": len(lost), "started": started, "changed": len(changed) + len(changed_social)}


@worker_ready.connect
def _start_reaper(**_kwargs) -> None:
    """Every 60 s run periodic_pass, so a crash never leaves a job stuck and abandoned uploads never hold disk."""

    def loop() -> None:
        supervise("reaper", periodic_pass, 60)

    threading.Thread(target=loop, name="stale-job-reaper", daemon=True).start()


@worker_ready.connect
def _start_webhooks(**_kwargs) -> None:
    """Send due job webhooks every 10 s on their own thread, so a slow receiver never delays the reaper."""
    from video_studio.destinations import deliver_due_destinations
    from video_studio.webhooks import deliver_due

    def _tick() -> None:
        s = get_settings()
        deliver_due(s)
        deliver_due_destinations(s)

    def loop() -> None:
        supervise("webhook", _tick, 10)

    threading.Thread(target=loop, name="webhook-delivery", daemon=True).start()


@worker_ready.connect
def _start_agent_schedules(**_kwargs) -> None:
    """Dispatch due agent schedules on their own thread: a beat message would wait behind long renders for a worker
    slot and arrive past its time. Does nothing, not even a query, while the agent is off. Row locks make this safe with
    several workers."""
    from video_studio.agent import outcomes, schedules

    def tick() -> None:
        schedules.tick(get_settings(), enqueue_agent_occurrence)
        outcomes.tick(get_settings(), enqueue_agent_outcome)

    def loop() -> None:
        supervise("agent-schedules", tick, lambda: get_settings().agent_schedule_poll_seconds)

    threading.Thread(target=loop, name="agent-schedules", daemon=True).start()


@setup_logging.connect
def _json_logging(**_kwargs) -> None:
    from video_studio.observability import configure_logging

    configure_logging(get_settings().log_level)


@celery_app.task(
    name="video_studio.generate",
    bind=True,
    max_retries=_settings.max_retries,
    soft_time_limit=_RENDER_SOFT_LIMIT,
    time_limit=_RENDER_HARD_LIMIT,
)
def generate(self, job_id: str) -> str:
    settings = get_settings()
    final = self.request.retries >= self.max_retries
    try:
        status = execute(uuid.UUID(job_id), settings, None, final_attempt=final)
    except JobDeferred as exc:
        defer_limit = max_defer_retries(settings)
        retries = int(getattr(self.request, "retries", 0) or 0)
        exceeded = exc.deferred_seconds is not None and exc.deferred_seconds >= settings.job_defer_max_seconds
        if exceeded or retries >= defer_limit:
            waited = (
                exc.deferred_seconds if exc.deferred_seconds is not None else float(retries * JOB_DEFER_COUNTDOWN_S)
            )
            return fail_deferred(
                uuid.UUID(job_id),
                waited_seconds=waited,
                max_seconds=settings.job_defer_max_seconds,
            ).value
        raise self.retry(exc=exc, countdown=JOB_DEFER_COUNTDOWN_S, max_retries=defer_limit) from exc
    except RetryableJobError as exc:
        raise self.retry(exc=exc, countdown=min(300, 15 * 2**self.request.retries)) from exc
    return status.value


@celery_app.task(name="video_studio.agent_occurrence")
def agent_occurrence(occurrence_id: str) -> str:
    from video_studio.agent import schedules

    return schedules.run_occurrence(get_settings(), uuid.UUID(occurrence_id))


def enqueue_agent_occurrence(occurrence_id: uuid.UUID) -> None:
    agent_occurrence.delay(str(occurrence_id))


@celery_app.task(name="video_studio.agent_outcome")
def agent_outcome(outcome_id: str) -> str:
    from video_studio.agent import outcomes

    return outcomes.run_revision(get_settings(), uuid.UUID(outcome_id))


def enqueue_agent_outcome(outcome_id: uuid.UUID) -> None:
    agent_outcome.delay(str(outcome_id))


def enqueue(job_id: uuid.UUID) -> None:
    generate.delay(str(job_id))


@celery_app.task(name="video_studio.publish_due")
def publish_due() -> str | None:
    """Upload one due publication. Takes no id on purpose: each delivery claims its own record (publications.py)."""
    from video_studio import publications
    from video_studio.db import session_scope

    result = publications.publish_due(session_scope, get_settings().signing_secret)
    return None if result is None else f"{result[0]}:{result[1].value}"
