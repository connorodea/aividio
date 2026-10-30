"""An in-memory stand-in for video_studio.client.Client, for offline menu tests."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from video_studio.client import ClientConfig, ClientError

TEMPLATES = [
    {
        "id": "bold",
        "name": "Bold",
        "description": "Big punchy captions",
        "caption_style": {
            "font_size": 68,
            "text_color": "#FFFFFF",
            "stroke_width": 6,
            "box_color": "#000000A0",
            "y_ratio": 0.72,
        },
    },
    {
        "id": "minimal",
        "name": "Minimal",
        "description": "Clean small type",
        "caption_style": {
            "font_size": 52,
            "text_color": "#F5F5F0",
            "stroke_width": 2,
            "box_color": None,
            "y_ratio": 0.8,
        },
    },
]
STAGES = ["script", "media", "narration", "timeline", "render"]
TIMELINE = {
    "duration_ms": 6000,
    "items": [
        {"type": "visual", "start_ms": 0, "duration_ms": 3000},
        {"type": "visual", "start_ms": 3000, "duration_ms": 3000},
        {"type": "caption", "start_ms": 0, "duration_ms": 1500, "text": "Bees visit flowers"},
        {"type": "caption", "start_ms": 1500, "duration_ms": 1500, "text": "They carry nectar home"},
        {"type": "caption", "start_ms": 3000, "duration_ms": 3000, "text": "Then they fan it dry"},
    ],
}
RESULT = {
    "title": "How bees make honey",
    "width": 1080,
    "height": 1920,
    "duration_ms": 6000,
    "video_codec": "h264",
    "audio_codec": "aac",
    "scenes": 2,
    "captions": 3,
    "size_bytes": 1_200_000,
    "sha256": "ab" * 32,
}


def _now(minutes: int = 0) -> str:
    return (datetime(2026, 10, 23, 12, 0, tzinfo=UTC) - timedelta(minutes=minutes)).isoformat()


def make_job(topic="How bees make honey", status="succeeded", template="bold", minutes=0, **extra) -> dict:
    job = {
        "id": str(uuid.uuid4()),
        "topic": topic,
        "template": template,
        "source_job_id": None,
        "status": status,
        "stage": None,
        "progress": 1.0 if status == "succeeded" else 0.0,
        "detail": None,
        "attempts": 1,
        "error": None,
        "result": dict(RESULT) if status == "succeeded" else None,
        "created_at": _now(minutes),
        "started_at": None,
        "finished_at": None,
        "purged_at": None,
    }
    job.update(extra)
    return job


class FakeClient:
    """Mirrors Client's methods. New jobs advance one stage per `job()` call until they succeed."""

    def __init__(
        self, url="http://fake:8080", key="vs_fake_key_1234567890", fail: dict | None = None, ready_status="ok"
    ) -> None:
        self.cfg = ClientConfig(url, key)
        self.fail = fail or {}
        self.calls: list[str] = []
        self.ready_status = ready_status
        self.jobs_by_id: dict[str, dict] = {}
        for i, (status, topic, tpl) in enumerate(
            [
                ("succeeded", "How bees make honey", "bold"),
                ("failed", "Why the sky is blue", "minimal"),
                ("running", "How volcanoes form", "bold"),
                ("cancelled", "Octopus hearts", "minimal"),
            ]
        ):
            j = make_job(topic, status, tpl, minutes=10 * (i + 1))
            if status == "failed":
                j["error"] = "render failed"
            if status == "running":
                j.update(stage="narration", progress=0.3, detail="narration: speaking")
            self.jobs_by_id[j["id"]] = j
        self.batches: dict[str, dict] = {}
        self.experiments: dict[str, dict] = {}
        self.polls: dict[str, int] = {}

    def _maybe_fail(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail:
            exc = self.fail[name]
            raise exc() if isinstance(exc, type) else exc

    # ------------------------------------------------------------ status
    def health(self):
        self._maybe_fail("health")
        return {"status": "ok", "version": "0.3.2"}

    def ready(self):
        self._maybe_fail("ready")
        return {"status": self.ready_status, "database": "ok", "redis": "ok" if self.ready_status == "ok" else "down"}

    def probe(self):
        self._maybe_fail("probe")
        return {"status": "ok", "version": "0.3.2"}, 0.012, datetime.now(UTC).strftime("%a, %d %b %Y %H:%M:%S GMT")

    def account(self):
        self._maybe_fail("account")
        return {
            "tenant_id": "t1",
            "name": "Connor",
            "plan": "pro",
            "limits": {"monthly_render_seconds": 6000, "max_concurrent_jobs": 3, "max_video_seconds": 180},
            "usage": {
                "period_start": "2026-10-01",
                "period_end": "2026-11-01",
                "render_seconds_used": 4500,
                "jobs_running": 1,
            },
        }

    # ------------------------------------------------------------ jobs
    def create_job(
        self,
        topic,
        idempotency_key=None,
        template="bold",
        script=None,
        voice=None,
        speed=None,
        caption_style=None,
        caption_font=None,
        caption_emoji=None,
        visuals=None,
        **options,
    ):
        self._maybe_fail("create_job")
        self.created_options = options
        job = make_job(topic, "queued", "bold" if template == "auto" else template)
        given = {
            "voice": voice,
            "speed": speed,
            "caption_style": caption_style,
            "caption_font": caption_font,
            "caption_emoji": caption_emoji,
            "visuals": visuals,
        }
        opts = {k: v for k, v in given.items() if v is not None}
        job["options"] = opts or None
        self.jobs_by_id[job["id"]] = job
        return dict(job)

    def _advance(self, job: dict) -> None:
        if job["status"] in {"succeeded", "failed", "cancelled"} or job["topic"].startswith("stuck"):
            return
        n = self.polls.get(job["id"], 0)
        self.polls[job["id"]] = n + 1
        if n < len(STAGES):
            job.update(
                status="running", stage=STAGES[n], progress=(n + 0.5) / len(STAGES), detail=f"{STAGES[n]}: working"
            )
        else:
            job.update(status="succeeded", stage=None, progress=1.0, detail="done", result=dict(RESULT))

    def job(self, job_id):
        self._maybe_fail("job")
        if job_id not in self.jobs_by_id:
            raise ClientError("HTTP 404: job not found", status=404)
        job = self.jobs_by_id[job_id]
        self._advance(job)
        return dict(job)

    def jobs(self, limit=20, before=None):
        self._maybe_fail("jobs")
        rows = sorted(self.jobs_by_id.values(), key=lambda j: j["created_at"], reverse=True)
        if before:
            rows = [j for j in rows if j["created_at"] < before]
        return [dict(j) for j in rows[:limit]]

    def cancel(self, job_id):
        self._maybe_fail("cancel")
        job = self.jobs_by_id[job_id]
        job.update(status="cancelled")
        return dict(job)

    def purge(self, job_id):
        self._maybe_fail("purge")
        job = self.jobs_by_id[job_id]
        job["purged_at"] = job.get("purged_at") or _now()
        return dict(job)

    def files(self, job_id):
        self._maybe_fail("files")
        return {
            "output.mp4": f"http://fake/media/{job_id}/mp4",
            "captions.srt": f"http://fake/media/{job_id}/srt",
            "timeline.json": f"http://fake/media/{job_id}/tl",
        }

    def download(self, url, dest: Path):
        self._maybe_fail("download")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if url.endswith("/tl"):
            dest.write_text(json.dumps(TIMELINE))
        else:
            dest.write_bytes(b"fake")
        return dest

    def export(self, job_id, preset):
        self._maybe_fail("export")
        child = make_job(self.jobs_by_id[job_id]["topic"], "queued", source_job_id=job_id)
        self.jobs_by_id[child["id"]] = child
        return dict(child)

    def edit(self, job_id, captions, caption_style=None):
        self._maybe_fail("edit")
        self.last_edit = captions
        child = make_job(self.jobs_by_id[job_id]["topic"], "queued", source_job_id=job_id)
        self.jobs_by_id[child["id"]] = child
        return dict(child)

    # ------------------------------------------------------------ other
    def templates(self):
        self._maybe_fail("templates")
        return [dict(t) for t in TEMPLATES]

    def voices(self):
        self._maybe_fail("voices")
        return [
            {"id": "af_heart", "name": "Heart", "language": "en-us", "language_name": "American English",
             "gender": "female", "preview_url": "/v1/voices/af_heart/preview"},
            {"id": "bm_george", "name": "George", "language": "en-gb", "language_name": "British English",
             "gender": "male", "preview_url": "/v1/voices/bm_george/preview"},
        ]  # fmt: skip

    def voice_preview(self, voice_id, dest):
        self._maybe_fail("voice_preview")
        self.calls.append(f"voice_preview:{voice_id}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"RIFF fake wav")
        return dest

    def caption_styles(self):
        self._maybe_fail("caption_styles")
        from video_studio.caption_styles import catalog

        return catalog()

    def visuals(self):
        self._maybe_fail("visuals")
        return {
            "default": "ai",
            "options": [
                {"id": "ai", "name": "AI images", "available": True, "cost_note": "paid: about $0.003 per AI image"},
                {"id": "stock", "name": "Free stock", "available": True, "cost_note": "free: no paid media calls"},
            ],
        }

    def caption_fonts(self):
        self._maybe_fail("caption_fonts")
        return [{"id": "font-1", "name": "Blocks", "format": "ttf"}]

    def recommendation(self, half_life_days=30.0):
        self._maybe_fail("recommendation")
        return {"template": "minimal", "confidence": "medium", "reason": "", "scores": {}}

    def analytics(self, days=30):
        self._maybe_fail("analytics")
        daily = [
            {
                "date": (datetime(2026, 10, 23) - timedelta(days=days - 1 - i)).date().isoformat(),
                "created": i % 5,
                "succeeded": i % 4,
                "failed": i % 2,
            }
            for i in range(days)
        ]
        return {
            "window_days": days,
            "jobs_total": 42,
            "by_status": {"succeeded": 40, "failed": 2},
            "success_rate": 0.95,
            "rendered_seconds": 1234.5,
            "median_turnaround_s": 41.0,
            "p95_turnaround_s": 88.0,
            "retries": 1,
            "edits": 3,
            "batch_jobs": 6,
            "by_template": {
                "bold": {"jobs": 30, "succeeded": 29, "rendered_seconds": 900.0},
                "minimal": {"jobs": 12, "succeeded": 11, "rendered_seconds": 334.5},
            },
            "daily": daily,
        }

    def create_batch(self, name, topics, template="bold"):
        self._maybe_fail("create_batch")
        jobs = [make_job(t, "queued", template) for t in topics]
        for j in jobs:
            self.jobs_by_id[j["id"]] = j
        batch = {
            "id": str(uuid.uuid4()),
            "name": name,
            "template": template,
            "created_at": _now(),
            "job_ids": [j["id"] for j in jobs],
        }
        self.batches[batch["id"]] = batch
        return self._batch_out(batch)

    def _batch_out(self, batch):
        jobs = [dict(self.jobs_by_id[i]) for i in batch["job_ids"]]
        counts: dict[str, int] = {}
        for j in jobs:
            counts[j["status"]] = counts.get(j["status"], 0) + 1
        return {
            **{k: v for k, v in batch.items() if k != "job_ids"},
            "counts": counts,
            "progress": sum(float(j["progress"]) for j in jobs) / len(jobs),
            "jobs": jobs,
        }

    def batch(self, batch_id):
        self._maybe_fail("batch")
        if batch_id not in self.batches:
            raise ClientError("HTTP 404: batch not found", status=404)
        batch = self.batches[batch_id]
        for i in batch["job_ids"]:
            self._advance(self.jobs_by_id[i])
        return self._batch_out(batch)

    def create_experiment(self, topic, templates):
        self._maybe_fail("create_experiment")
        if len(templates) < 2:
            raise ClientError("HTTP 422: need 2-4 templates", status=422)
        exp = {
            "id": str(uuid.uuid4()),
            "topic": topic,
            "variants": [
                {"key": "ABCD"[i], "template": t, "job_id": str(uuid.uuid4()), "status": "queued"}
                for i, t in enumerate(templates)
            ],
            "results": {"variants": {}, "winner": None, "reason": "needs >= 100 impressions per variant"},
        }
        self.experiments[exp["id"]] = exp
        return exp

    def record_observation(self, experiment_id, **numbers):
        self._maybe_fail("record_observation")
        exp = self.experiments[experiment_id]
        exp["results"]["variants"][numbers["variant"]] = {
            "impressions": numbers["impressions"],
            "views": numbers["views"],
            "view_rate": numbers["views"] / numbers["impressions"] if numbers["impressions"] else None,
            "avg_watch_s": numbers["watch_seconds"] / numbers["views"] if numbers["views"] else None,
        }
        if len(exp["results"]["variants"]) == len(exp["variants"]):
            exp["results"].update(winner="A", z=3.1, p=0.002, reason=None)
        return exp

    def experiment(self, experiment_id):
        self._maybe_fail("experiment")
        if experiment_id not in self.experiments:
            raise ClientError("HTTP 404: experiment not found", status=404)
        return self.experiments[experiment_id]
