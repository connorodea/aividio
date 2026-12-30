from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, List

import yaml

from .models import PageConfig


def load_page_configs(path: str | None = None) -> List[PageConfig]:
    config_path = Path(path or os.getenv("PIPELINE_PAGES_CONFIG", "config/pages.yaml"))
    if not config_path.exists():
        example_path = config_path.with_suffix(".example.yaml")
        raise FileNotFoundError(
            f"{config_path} not found. Copy {example_path} to {config_path} and fill in real values."
        )

    with config_path.open("r", encoding="utf-8") as fp:
        data = yaml.safe_load(fp) or {}

    pages = data.get("pages", [])
    if not pages:
        raise ValueError("No pages configured. Add entries under `pages`.")

    page_configs: List[PageConfig] = []
    for entry in pages:
        credentials = entry.get("credentials")
        if not credentials or "ig_user_id" not in credentials or "access_token" not in credentials:
            raise ValueError(f"Missing credentials for page entry: {entry}")
        page_configs.append(
            PageConfig(
                id=entry["id"],
                handle=entry["handle"],
                niche=entry["niche"],
                daily_posts=int(entry.get("daily_posts", 1)),
                credentials=credentials,
                hashtag_library=entry.get("hashtag_library", []),
                caption_template=entry.get("caption_template"),
                asset_bucket=entry.get("asset_bucket"),
                asset_prefix=entry.get("asset_prefix"),
                image_theme=entry.get("image_theme"),
                prompt_style=entry.get("prompt_style"),
            )
        )
    return page_configs

