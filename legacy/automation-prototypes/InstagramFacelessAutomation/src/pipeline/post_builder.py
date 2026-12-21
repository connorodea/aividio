from __future__ import annotations

from dataclasses import asdict
from typing import Dict

from .models import ContentJob

HASHTAG_JOIN = " "


def build_post(job: ContentJob) -> Dict[str, str]:
    """Construct API payload including caption and hashtags."""
    hashtags = HASHTAG_JOIN.join(job.hashtags)
    caption = job.caption
    if hashtags:
        caption = f"{caption}\n\n{hashtags}"

    payload: Dict[str, str] = {"caption": caption}
    media_type = job.assets.media_type.lower()
    if media_type == "image":
        if not job.assets.remote_url:
            raise ValueError("Image asset is missing remote_url")
        payload["image_url"] = job.assets.remote_url
    elif media_type == "video":
        if not job.assets.remote_url:
            raise ValueError("Video asset is missing remote_url")
        payload["video_url"] = job.assets.remote_url
        if job.assets.thumbnail_url:
            payload["thumb_offset"] = job.assets.extra.get("thumb_offset", 0)
            payload["cover_url"] = job.assets.thumbnail_url
    else:
        raise ValueError(f"Unsupported media_type: {job.assets.media_type}")

    job.metadata["payload"] = asdict(job.assets)
    return payload
