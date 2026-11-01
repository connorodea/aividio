import uuid

from celery import Celery
from celery.signals import setup_logging, worker_ready

from video_studio.config import get_settings
from video_studio.jobs import JobDeferred, RetryableJobError, execute
from video_studio.telemetry import init_telemetry

_settings = get_settings()
celery_app = Celery("video_studio", broker=_settings.redis_url, backend=None)
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_always_eager=_settings.celery_eager,
    task_eager_propagates=True,
    broker_connection_retry_on_startup=True,
)
app = celery_app
init_telemetry("worker", _settings)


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


@worker_ready.connect
def _start_reaper(**_kwargs) -> None:
    """Every 60 s run periodic_pass, so a crash never leaves a job stuck and abandoned uploads never hold disk."""
    import threading

    def loop() -> None:
        while True:
            periodic_pass()
            threading.Event().wait(60)

    threading.Thread(target=loop, name="stale-job-reaper", daemon=True).start()


@worker_ready.connect
def _start_webhooks(**_kwargs) -> None:
    """Send due job webhooks every 10 s on their own thread, so a slow receiver never delays the reaper."""
    import logging
    import threading

    from video_studio.webhooks import deliver_due

    def loop() -> None:
        while True:
            try:
                deliver_due(get_settings())
            except Exception:
                logging.getLogger(__name__).warning("webhook pass failed", exc_info=True)
            threading.Event().wait(10)

    threading.Thread(target=loop, name="webhook-delivery", daemon=True).start()


@worker_ready.connect
def _start_agent_schedules(**_kwargs) -> None:
    """Dispatch due agent schedules on their own thread: a beat message would wait behind long renders for a worker
    slot and arrive past its time. Does nothing, not even a query, while the agent is off. Row locks make this safe with
    several workers."""
    import threading

    from video_studio.agent import schedules

    def loop() -> None:
        while True:
            schedules.tick(get_settings(), enqueue_agent_occurrence)
            threading.Event().wait(get_settings().agent_schedule_poll_seconds)

    threading.Thread(target=loop, name="agent-schedules", daemon=True).start()


@setup_logging.connect
def _json_logging(**_kwargs) -> None:
    from video_studio.observability import configure_logging

    configure_logging(get_settings().log_level)


@celery_app.task(name="video_studio.generate", bind=True, max_retries=_settings.max_retries)
def generate(self, job_id: str) -> str:
    settings = get_settings()
    final = self.request.retries >= self.max_retries
    try:
        status = execute(uuid.UUID(job_id), settings, None, final_attempt=final)
    except JobDeferred as exc:
        raise self.retry(exc=exc, countdown=20, max_retries=None) from exc
    except RetryableJobError as exc:
        raise self.retry(exc=exc, countdown=min(300, 15 * 2**self.request.retries)) from exc
    return status.value


@celery_app.task(name="video_studio.agent_occurrence")
def agent_occurrence(occurrence_id: str) -> str:
    from video_studio.agent import schedules

    return schedules.run_occurrence(get_settings(), uuid.UUID(occurrence_id))


def enqueue_agent_occurrence(occurrence_id: uuid.UUID) -> None:
    agent_occurrence.delay(str(occurrence_id))


def enqueue(job_id: uuid.UUID) -> None:
    generate.delay(str(job_id))
