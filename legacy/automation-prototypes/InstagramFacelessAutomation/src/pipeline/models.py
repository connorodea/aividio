from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional


class JobStatus(str, Enum):
    QUEUED = "queued"
    GENERATING = "generating"
    READY = "ready"
    PUBLISHING = "publishing"
    LIVE = "live"
    FAILED = "failed"


@dataclass
class AssetBundle:
    media_type: str  # "image" or "video"
    remote_url: Optional[str] = None
    local_path: Optional[Path] = None
    thumbnail_url: Optional[str] = None
    transcript: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ContentJob:
    id: str
    page_id: str
    niche: str
    scheduled_at: datetime
    script: str
    caption: str
    hashtags: List[str]
    assets: AssetBundle
    status: JobStatus = JobStatus.QUEUED
    metadata: Dict[str, Any] = field(default_factory=dict)
    post_result: Dict[str, Optional[str]] = field(default_factory=dict)


@dataclass
class PageConfig:
    id: str
    handle: str
    niche: str
    daily_posts: int
    credentials: Dict[str, str]
    hashtag_library: List[str] = field(default_factory=list)
    caption_template: Optional[str] = None
    asset_bucket: Optional[str] = None
    asset_prefix: Optional[str] = None
    image_theme: Optional[str] = None
    prompt_style: Optional[str] = None
