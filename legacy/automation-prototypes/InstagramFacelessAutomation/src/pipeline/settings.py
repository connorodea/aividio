from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass
class Settings:
    graph_api_version: str
    output_dir: Path
    openai_model: str
    media_output_dir: Path
    use_presigned_urls: bool
    jobs_output_dir: Path


def load_settings() -> Settings:
    base_dir = Path(os.getenv("PIPELINE_OUTPUT_DIR", "./var"))
    media_dir = base_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    jobs_dir = base_dir / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)

    return Settings(
        graph_api_version=os.getenv("GRAPH_API_VERSION", "v19.0"),
        output_dir=base_dir,
        openai_model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini"),
        media_output_dir=media_dir,
        use_presigned_urls=os.getenv("PIPELINE_USE_PRESIGNED", "0") == "1",
        jobs_output_dir=jobs_dir,
    )
