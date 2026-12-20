"""Bind explicitly generated pictures to their reviewed shot and to the assets reused by edits."""

import hashlib
import os
import re
import tempfile
from pathlib import Path

from video_studio.director.models import Candidate
from video_studio.providers.base import ProviderError
from video_studio.providers.openrouter_images import JOURNAL


def required(ctx) -> bool:
    """Older offline Director integrations omit this optional mode."""
    return bool(getattr(getattr(ctx, "deps", None), "generated_images_only", False))


def owns_candidate(shot_id: str, candidate: Candidate) -> bool:
    return (
        candidate.source == "openrouter_image"
        and candidate.kind == "image"
        and re.fullmatch(rf"orimage-{re.escape(shot_id)}-p[1-9]\d*", candidate.id) is not None
    )


def stage_image(job_dir: Path, shot_id: str, candidate: Candidate) -> tuple[str, str]:
    import json

    if not owns_candidate(shot_id, candidate):
        raise ProviderError(f"{shot_id}: generated image belongs to a different shot", retryable=False)
    directory = job_dir / "director" / "candidates"
    relative = Path("media") / f"{candidate.id}.png"
    source = directory / relative.name
    target = job_dir / relative
    if job_dir / (candidate.path or "") != source:
        raise ProviderError(f"{shot_id}: chosen image differs from its generated source", retryable=False)
    try:
        row = json.loads((directory / JOURNAL).read_bytes())["shots"][candidate.id.removeprefix("orimage-")]
        data = source.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if row["status"] != "complete" or digest != row["sha256"]:
            raise ValueError
        if target.exists():
            if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                raise ValueError
        else:
            target.parent.mkdir(exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
                temp_path = Path(tmp.name)
                try:
                    tmp.write(data)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                except BaseException:
                    temp_path.unlink(missing_ok=True)
                    raise
            try:
                os.replace(temp_path, target)
            finally:
                temp_path.unlink(missing_ok=True)
    except (KeyError, ValueError, OSError, TypeError) as exc:
        raise ProviderError(f"{shot_id}: selected artwork failed checksum verification", retryable=False) from exc
    return str(relative), digest
