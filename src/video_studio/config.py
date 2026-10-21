from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="VS_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://video:video@localhost:5432/video_studio"
    redis_url: str = "redis://localhost:6379/0"
    data_dir: Path = Path("./var/data")
    public_base_url: str = "http://localhost:8080"

    signing_secret: str = Field(default="", repr=False)
    signed_url_ttl_s: int = 900

    script_provider: Literal["deterministic", "openrouter"] = "deterministic"
    media_provider: Literal["procedural", "pexels"] = "procedural"
    tts_provider: Literal["espeak"] = "espeak"

    openrouter_api_key: str = Field(default="", repr=False)
    openrouter_model: str = "z-ai/glm-5.3"
    pexels_api_key: str = Field(default="", repr=False)

    celery_eager: bool = False
    render_timeout_s: int = 900
    max_retries: int = 3


@lru_cache
def get_settings() -> Settings:
    return Settings()
