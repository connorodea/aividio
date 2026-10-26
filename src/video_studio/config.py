from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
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
    media_provider: Literal["procedural", "pexels", "fal"] = "procedural"
    tts_provider: Literal["espeak", "kokoro"] = "espeak"
    kokoro_command: str = "uv run -q --project services/kokoro_tts python services/kokoro_tts/synth.py"
    kokoro_model: Path = Path("var/models/kokoro-v1.0.onnx")
    kokoro_voices: Path = Path("var/models/voices-v1.0.bin")
    kokoro_voice: str = "af_heart"
    caption_timing: Literal["estimate", "whisper"] = "estimate"
    whisper_model: str = "base.en"
    # Uploaded videos can be in any language, so their transcription uses a multilingual model by default.
    upload_whisper_model: str = "base"

    openrouter_api_key: str = Field(default="", repr=False)
    openrouter_model: str = "z-ai/glm-5.3"
    # Research guardrails (docs/research/README.md): auto = on for medical topics when scripts come from OpenRouter.
    research: Literal["auto", "on", "off"] = "auto"
    research_model: str = ""  # entity + synthesis agents; empty = openrouter_model
    research_verify_model: str = ""  # verifier agent; empty = openrouter_model
    research_max_usd_per_job: float = Field(default=0.50, gt=0, le=10)
    research_max_seconds: int = Field(default=600, ge=30, le=1800)
    research_min_coverage: float = Field(default=0.7, ge=0, le=1)
    research_cache_dir: Path | None = None  # empty = <data_dir>/research-cache
    research_cache_ttl_s: int = Field(default=7 * 86400, ge=0)
    research_contact_email: str = ""  # optional; NCBI asks E-utilities callers for a contact address
    pexels_api_key: str = Field(default="", repr=False)
    # fal.ai AI visuals: FLUX schnell images, plus LTX-Video clips for the first `fal_video_scenes` scenes.
    fal_api_key: str = Field(default="", repr=False)
    fal_image_model: str = "fal-ai/flux/schnell"
    fal_video_model: str = "fal-ai/ltx-video"
    fal_video_scenes: int = Field(default=1, ge=0, le=20)
    fal_max_usd_per_job: float = Field(default=0.25, gt=0, le=10)

    # Sentry error tracking; off unless a DSN is set. See video_studio.telemetry for what is scrubbed.
    sentry_dsn: str = Field(default="", repr=False)
    sentry_environment: str = "production"
    sentry_traces_sample_rate: float = Field(default=0.05, ge=0, le=1)

    storage_backend: Literal["local", "s3"] = "local"
    s3_bucket: str = ""
    s3_endpoint_url: str | None = None
    s3_region: str = "us-east-1"
    s3_access_key: str | None = Field(default=None, repr=False)
    s3_secret_key: str | None = Field(default=None, repr=False)

    stripe_secret_key: str = Field(default="", repr=False)
    stripe_webhook_secret: str = Field(default="", repr=False)
    billing_success_url: str = "http://localhost:3100/?billing=success"
    billing_cancel_url: str = "http://localhost:3100/?billing=cancelled"

    log_level: str = "INFO"
    rate_limit_backend: Literal["redis", "memory", "off"] = "redis"
    metrics_token: str = Field(default="", repr=False)

    # FilmFusion effects pack (scripts/effects_pack.py). Empty = effects off: the offline mode and tests render
    # plain videos, and templates' effect settings are ignored.
    effects_dir: Path | None = None

    celery_eager: bool = False
    render_timeout_s: int = 900
    render_threads: int = 2
    max_retries: int = 3

    @field_validator("effects_dir", mode="before")
    @classmethod
    def _empty_is_off(cls, v: object) -> object:
        return None if v in ("", None) else v


@lru_cache
def get_settings() -> Settings:
    return Settings()
