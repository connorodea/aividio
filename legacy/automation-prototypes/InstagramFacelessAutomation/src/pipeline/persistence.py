from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

from .models import ContentJob
from .settings import Settings


def _serialize_path(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    return value


def _serialize_job(job: ContentJob) -> Dict[str, Any]:
    data = asdict(job)
    data["scheduled_at"] = job.scheduled_at.isoformat()
    data["status"] = job.status.value
    data["assets"]["local_path"] = _serialize_path(job.assets.local_path)
    data["metadata"] = job.metadata
    data["post_result"] = job.post_result
    data["script"] = job.script
    return data


def write_job_snapshot(job: ContentJob, settings: Settings) -> Path:
    payload = _serialize_job(job)
    timestamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    filename = f"{timestamp}-{job.id}.json"
    output_path = settings.jobs_output_dir / filename
    with output_path.open("w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    return output_path

