"""Application settings loaded from environment variables and .env file."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, EnvSettingsSource, PydanticBaseSettingsSource, SettingsConfigDict

_ENV_PREFIX = "AIVIDIO_"
_LEGACY_ENV_PREFIX = "VIDMATION_"


def env_value(name: str, default: str = "") -> str:
    """Read a process environment setting with the previous prefix as a fallback."""
    return os.environ.get(_ENV_PREFIX + name, os.environ.get(_LEGACY_ENV_PREFIX + name, default))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix=_ENV_PREFIX,
        env_file_encoding="utf-8",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Normalize each source on its own so process env still wins over .env.
        # When both names are present in one source, the current prefix wins.
        for source in (env_settings, dotenv_settings):
            if isinstance(source, EnvSettingsSource):
                current = _ENV_PREFIX if source.case_sensitive else _ENV_PREFIX.lower()
                legacy = _LEGACY_ENV_PREFIX if source.case_sensitive else _LEGACY_ENV_PREFIX.lower()
                variables = dict(source.env_vars)
                for key in tuple(variables):
                    if key.startswith(legacy):
                        variables.setdefault(current + key[len(legacy):], variables.pop(key))
                source.env_vars = variables
        return init_settings, env_settings, dotenv_settings, file_secret_settings

    # --- LLM Providers ---
    anthropic_api_key: SecretStr = SecretStr("")
    openai_api_key: SecretStr = SecretStr("")

    # --- TTS ---
    elevenlabs_api_key: SecretStr = SecretStr("")
    fish_audio_api_key: SecretStr = SecretStr("")
    fish_audio_model: Literal["s2.1-pro-free", "s3-pro-free", "s2.1-pro", "s3-pro", "s2-pro", "drama-3", "s1"] = "s2.1-pro-free"
    fish_audio_reference_id: str = ""

    # --- AI Model Platforms ---
    replicate_api_token: SecretStr = SecretStr("")
    fal_key: SecretStr = SecretStr("")

    # --- Stock Media ---
    pexels_api_key: SecretStr = SecretStr("")
    pixabay_api_key: SecretStr = SecretStr("")

    # --- Database ---
    database_url: str = "sqlite:///data/vidmation.db"

    # --- Web ---
    secret_key: SecretStr = SecretStr("change-me-in-production")
    web_host: str = "0.0.0.0"
    web_port: int = 8000

    # --- Queue ---
    use_redis: bool = False
    redis_url: str = "redis://localhost:6379/0"

    # --- Defaults ---
    default_llm_provider: Literal["claude", "openai"] = "claude"
    default_tts_provider: Literal["fish_audio", "elevenlabs", "openai"] = "fish_audio"
    default_image_provider: Literal["dalle", "replicate", "fal"] = "dalle"
    default_video_format: Literal["landscape", "portrait"] = "landscape"

    # --- Notifications ---
    email_provider: Literal["resend", "smtp"] = "resend"
    email_from: str = "noreply@vidmation.io"
    email_to: str = ""  # comma-separated
    resend_api_key: SecretStr = SecretStr("")
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    discord_webhook_url: str = ""
    slack_webhook_url: str = ""

    # --- Social Publishing ---
    tiktok_access_token: SecretStr = SecretStr("")
    instagram_access_token: SecretStr = SecretStr("")
    instagram_account_id: str = ""
    public_base_url: str = ""  # for Instagram video hosting

    # --- Stripe Billing ---
    stripe_secret_key: SecretStr = SecretStr("")
    stripe_publishable_key: str = ""
    stripe_webhook_secret: SecretStr = SecretStr("")
    stripe_price_pro_monthly: str = ""  # Stripe Price ID, e.g. price_xxx
    stripe_price_pro_annual: str = ""
    stripe_price_business_monthly: str = ""
    stripe_price_business_annual: str = ""

    # --- JWT / Auth ---
    jwt_secret: SecretStr = SecretStr("change-me-in-production-use-openssl-rand")
    jwt_access_token_expire_minutes: int = 15
    jwt_refresh_token_expire_days: int = 7

    # --- Cost Budget ---
    monthly_budget: float = 100.0  # USD, for cost alerts

    # --- Paths ---
    data_dir: Path = Path("data")
    assets_dir: Path = Path("assets")
    output_dir: Path = Path("output")
    profiles_dir: Path = Path("channel_profiles")


@lru_cache
def get_settings() -> Settings:
    """Get cached application settings."""
    return Settings()
