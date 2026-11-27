"""Application settings loaded from environment variables and .env file."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_INSECURE_SECRET_DEFAULTS = {
    "change-me-in-production",
    "change-me-in-production-use-openssl-rand",
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="AIVIDIO_",
        env_file_encoding="utf-8",
    )

    environment: Literal["development", "production"] = "development"

    # --- LLM Providers ---
    anthropic_api_key: SecretStr = SecretStr("")
    openai_api_key: SecretStr = SecretStr("")
    fireworks_api_key: SecretStr = SecretStr("")
    fireworks_base_url: str = "https://api.fireworks.ai/inference/v1"
    fireworks_model: str = "accounts/fireworks/models/deepseek-v4p1-flash"

    # --- TTS / speech ---
    deepgram_api_key: SecretStr = SecretStr("")
    elevenlabs_api_key: SecretStr = SecretStr("")

    # --- AI Model Platforms ---
    replicate_api_token: SecretStr = SecretStr("")
    fal_key: SecretStr = SecretStr("")

    # --- Stock Media ---
    pexels_api_key: SecretStr = SecretStr("")
    pixabay_api_key: SecretStr = SecretStr("")

    # --- Browser Agent (Jev Ultrafast: TypeSafe Jev × Browser Harness) ---
    typesafe_api_key: SecretStr = SecretStr("")
    typesafe_model: str = "jev-latest"
    text_model_api_key: SecretStr = SecretStr("")
    text_model_base_url: str = "https://api.deepseek.com/v1"
    text_model: str = "deepseek-chat"

    # --- Database ---
    database_url: str = "sqlite:///data/aividio.db"

    # --- Web ---
    secret_key: SecretStr = SecretStr("change-me-in-production")
    web_host: str = "0.0.0.0"
    web_port: int = 8000

    # --- Queue ---
    use_redis: bool = False
    redis_url: str = "redis://localhost:6379/0"

    # --- Defaults ---
    default_llm_provider: Literal["claude", "openai", "fireworks"] = "claude"
    default_tts_provider: Literal["elevenlabs", "openai"] = "elevenlabs"
    default_image_provider: Literal["dalle", "replicate", "fal"] = "dalle"
    default_video_format: Literal["landscape", "portrait"] = "landscape"

    # --- Notifications ---
    email_provider: Literal["resend", "smtp"] = "resend"
    email_from: str = "noreply@aividio.io"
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

    @model_validator(mode="after")
    def _fail_fast_on_insecure_production_secrets(self) -> "Settings":
        """Refuse to run in production with the shipped placeholder secrets."""
        if self.environment != "production":
            return self
        if self.secret_key.get_secret_value() in _INSECURE_SECRET_DEFAULTS:
            raise ValueError(
                "AIVIDIO_SECRET_KEY is still a placeholder — set a real secret "
                "in production (environment='production')."
            )
        if self.jwt_secret.get_secret_value() in _INSECURE_SECRET_DEFAULTS:
            raise ValueError(
                "AIVIDIO_JWT_SECRET is still a placeholder — set a real secret "
                "in production (environment='production')."
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Get cached application settings."""
    return Settings()
