import ipaddress
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

DEFAULT_PUBLIC_BASE_URL = "http://localhost:8080"
PRODUCTION_PUBLIC_BASE_URL = "https://studio.aividio.com"
# The Next.js web UI on 3100 is where Stripe returns the user in development.
DEV_BILLING_SUCCESS_URL = "http://localhost:3100/?billing=success"
DEV_BILLING_CANCEL_URL = "http://localhost:3100/?billing=cancelled"
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


MIN_SIGNING_SECRET_LENGTH = 32
FishReference = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]


def _env_file_disabled(value: str) -> bool:
    """True when VS_ENV_FILE disables loading .env (blank, /dev/null, none, off, false)."""
    return value.strip().lower() in ("", "/dev/null", "none", "off", "false")


class Settings(BaseSettings):
    # hide_input_in_errors: a refused VS_DATABASE_URL holds a password, and startup errors go to the logs.
    model_config = SettingsConfigDict(env_prefix="VS_", env_file=".env", extra="ignore", hide_input_in_errors=True)

    def __init__(self, *args: object, **kwargs: object) -> None:
        if "_env_file" not in kwargs and "VS_ENV_FILE" in os.environ:
            raw = os.environ["VS_ENV_FILE"]
            kwargs["_env_file"] = None if _env_file_disabled(raw) else raw
        super().__init__(*args, **kwargs)

    # The deployment mode. Production refuses to start with unsafe settings (production_problems, UPS-694). The alias
    # keeps the env name VS_ENV: a prefixed field would read VS_VS_ENV.
    vs_env: Literal["development", "staging", "production"] = Field(
        default="development", validation_alias=AliasChoices("VS_ENV", "vs_env")
    )
    database_url: str = "postgresql+psycopg://video:video@localhost:5432/video_studio"
    # One request holds at most one connection, so api_max_inflight must stay at or below the pool's total
    # (backpressure.py says why). 0 turns the limit off. Each process has its own pool; Postgres allows 100 by default.
    db_pool_size: int = Field(default=20, ge=1)
    db_max_overflow: int = Field(default=40, ge=0)
    db_pool_timeout_s: float = Field(default=10.0, gt=0)
    api_max_inflight: int = Field(default=50, ge=0)
    redis_url: str = "redis://localhost:6379/0"
    data_dir: Path = Path("./var/data")
    # The origin the API is reachable at (media links, llms.txt, Stripe return URLs). Stored without a trailing
    # slash; a blank value means unset.
    public_base_url: str = DEFAULT_PUBLIC_BASE_URL
    studio_web_origin: str | None = None
    # Edit-in-Descript partner grants. Each drive has its own exact HTTPS media hosts.
    descript_partner_hosts: dict[UUID, set[str]] = Field(default_factory=dict)
    # A self-hosted operator can export complete existing cuts up to the workspace's source duration allowance.
    studio_full_length_edit_tenants: frozenset[UUID] = Field(default_factory=frozenset)

    signing_secret: str = Field(default="", repr=False)
    signed_url_ttl_s: int = 900
    cdn_base_url: str = ""
    serve_default_retention_ttl_s: int | None = Field(default=None, ge=60, le=365 * 86400)

    script_provider: Literal["deterministic", "openrouter", "openai_compatible"] = "deterministic"
    # replicate and fal both mean "AI visuals": Replicate first when its token is set, then fal when its key is set,
    # then free stock (Pexels, else procedural).
    media_provider: Literal["procedural", "doodle", "pexels", "pixabay", "replicate", "fal", "openrouter_image"] = (
        "procedural"
    )
    doodle_scenes_file: Path | None = None  # operator-provided JSON object mapping scene IDs to SVG fragments
    # fish_audio narrates with Deepgram as the backup when its key is set (pipeline._fish_audio). deepgram alone is
    # also a choice. espeak and kokoro are never used as a fallback.
    tts_provider: Literal["espeak", "kokoro", "fish_audio", "deepgram"] = "espeak"
    fish_api_key: str = Field(default="", repr=False)
    fish_audio_tts_model: str = "s2.1-pro-free"
    fish_audio_voice: str = ""
    fish_audio_public_voices: dict[FishReference, str] = Field(default_factory=dict)
    fish_audio_tenant_voices: dict[UUID, dict[FishReference, str]] = Field(default_factory=dict)
    deepgram_api_key: str = Field(default="", repr=False)
    deepgram_tts_model: str = "aura-2-thalia-en"
    fish_agent_id: str = ""
    fish_webhook_secret: str = Field(default="", repr=False)
    kokoro_command: str = "uv run -q --project services/kokoro_tts python services/kokoro_tts/synth.py"
    kokoro_model: Path = Path("var/models/kokoro-v1.0.onnx")
    kokoro_voices: Path = Path("var/models/voices-v1.0.bin")
    kokoro_voice: str = "af_heart"
    # Bring-your-own Voicebox (docs/VOICEBOX.md): limits for calls to a tenant's own server.
    voicebox_connect_timeout_s: float = Field(default=5.0, gt=0, le=30)
    voicebox_read_timeout_s: float = Field(default=30.0, gt=0, le=120)
    voicebox_generation_timeout_s: float = Field(default=300.0, ge=10, le=1800)
    voicebox_profile_cache_s: float = Field(default=60.0, ge=0, le=3600)
    caption_timing: Literal["estimate", "whisper"] = "estimate"
    whisper_model: str = "base.en"
    # Uploaded videos can be in any language, so their transcription uses a multilingual model by default.
    upload_whisper_model: str = "base"
    # Tenant caption fonts (POST /v1/caption-fonts): largest accepted file and how many one tenant may keep.
    caption_font_max_bytes: int = Field(default=5 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)
    caption_fonts_per_tenant: int = Field(default=20, ge=1, le=500)
    asset_max_bytes: int = Field(default=500 * 1024 * 1024, ge=1024)
    assets_per_tenant: int = Field(default=200, ge=1, le=5000)

    openrouter_api_key: str = Field(default="", repr=False)
    youtube_data_api_key: str = Field(default="", repr=False)
    youtube_daily_quota_free: int = Field(default=300, ge=0)
    youtube_daily_quota_pro: int = Field(default=3000, ge=0)
    youtube_daily_quota_business: int = Field(default=8000, ge=0)
    reference_downloads: bool = False
    reference_max_seconds: int = Field(default=3600, ge=1)
    reference_daily_downloads: int = Field(default=20, ge=0)
    reference_max_bytes: int = Field(default=250 * 1024 * 1024, ge=1)
    style_from_url_daily_quota_free: int = Field(default=5, ge=0)
    style_from_url_daily_quota_pro: int = Field(default=30, ge=0)
    style_from_url_daily_quota_business: int = Field(default=100, ge=0)
    style_from_url_media_ttl_s: int = Field(default=1800, ge=60, le=86400)
    intel_provider: Literal["off", "http"] = "off"
    intel_api_base_url: str = ""
    intel_api_key: str = Field(default="", repr=False)
    openrouter_image_model: str = "black-forest-labs/flux-3-image-klein"
    openrouter_image_max_usd_per_job: float = Field(default=0.10, ge=0, le=100)
    openrouter_image_max_usd_per_image: float = Field(default=0.009, gt=0, le=1)
    # Every worker text role runs on Haiku 5.5 (UPS-686). The orchestrator role below is the one exception.
    openrouter_model: str = "anthropic/claude-haiku-5.5"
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
    # Director pipeline (docs/pipeline/PIPELINE.md): staged, gated production at about $0.63-0.85 a video against
    # $0.04 or less for the one-shot pipeline, so it is opt-in: only VS_PIPELINE=director turns it on. "auto" is
    # kept as a valid value (an older .env may set it) and means legacy.
    pipeline: Literal["auto", "director", "legacy"] = "legacy"
    director_writer_model: str = "anthropic/claude-haiku-5.5"
    director_judge_model: str = "anthropic/claude-haiku-5.5"
    # Keeps the vision model: nothing in the repo shows that Haiku 5.5 accepts images through OpenRouter.
    director_vision_model: str = "google/gemini-3.8-flash"
    # No stage calls this since UPS-686 moved the brief to orchestrator_model; kept as a setting.
    director_cheap_model: str = "anthropic/claude-haiku-5.5"
    # The one top-level coordinator: the director's producer (brief) call, which sets the plan every later stage
    # follows. Workers stay on Haiku 5.5. Any stronger OpenRouter model can replace it (VS_ORCHESTRATOR_MODEL).
    orchestrator_model: str = "z-ai/glm-5.3"
    # AI images when Replicate and fal.ai are unavailable (OpenRouter, ~$0.035 each); empty = stock only in that case.
    director_image_model: str = "google/gemini-3.1-flash-lite-image"
    director_max_ai_shots: int = Field(default=8, ge=0, le=20)
    director_max_usd_per_job: float = Field(default=1.00, gt=0, le=10)
    director_candidates: int = Field(default=3, ge=1, le=6)
    director_max_retries: int = Field(default=2, ge=0, le=4)
    director_music: Literal["auto", "off"] = "auto"  # auto: a ducked music bed when the template has none
    director_align: Literal["auto", "off"] = "auto"  # auto: Whisper word timing when the asr extra is installed
    # Agentic Director production mode (docs/AGENTIC_DIRECTOR.md): open agentic loop on a frontier model
    # (defaults to anthropic/claude-opus-5.5 via OpenRouter), swappable premium generators, pixel vision critic,
    # and human approval gate.
    agentic_director_model: str = "anthropic/claude-opus-5.5"
    agentic_director_repair_model: str = "anthropic/claude-sonnet-5.5"
    agentic_director_vision_model: str = "anthropic/claude-opus-5.5"
    agentic_director_max_usd_free: float = Field(default=1.00, ge=0, le=50)
    agentic_director_max_usd_creator: float = Field(default=5.00, ge=0, le=100)
    agentic_director_max_usd_pro: float = Field(default=15.00, ge=0, le=200)
    agentic_director_max_usd_business: float = Field(default=50.00, ge=0, le=1000)
    agentic_director_max_review_passes: int = Field(default=3, ge=1, le=5)
    agentic_director_local_tmp_dir: Path | None = None
    agentic_director_renderer: Literal["auto", "chromium", "pillow"] = "auto"
    # Swappable premium media providers for Agentic Director (commercial-licensed models only).
    higgsfield_api_key_id: str = Field(default="", repr=False)
    higgsfield_api_key_secret: str = Field(default="", repr=False)
    gemini_api_key: str = Field(default="", repr=False)
    # Unset selects private headless Resolve for full-length composed masters.
    resolve_enabled: bool | None = Field(default=None, validation_alias=AliasChoices("VS_RESOLVE", "vs_resolve"))
    # Conversational agent (docs/AGENT.md). Off unless VS_AGENT_ENABLED=true and a key is set; both are the operator's
    # step. Prices are per million tokens for the route's priced model
    # (platform.claude.com/docs/en/about-claude/pricing, checked 2026-10-31). Changing the route's model alone turns
    # the agent off: its prices must be set and named too.
    agent_enabled: bool = False
    anthropic_api_key: str = Field(default="", repr=False)
    # Provider: "openrouter" (Haiku 5.5 through OpenRouter's Anthropic-compatible endpoint) when only
    # VS_OPENROUTER_API_KEY is set, else "anthropic". VS_AGENT_PROVIDER overrides. Each route has its own model id.
    agent_provider: Literal["anthropic", "openrouter", "ollama"] = "anthropic"
    agent_ollama_origin: str = "http://127.0.0.1:11434"
    agent_ollama_model: str = ""
    agent_model: str = "claude-haiku-5-5"
    agent_priced_model: str = "claude-haiku-5-5"
    agent_openrouter_model: str = "anthropic/claude-haiku-5.5"
    agent_openrouter_priced_model: str = "anthropic/claude-haiku-5.5"
    agent_model_cost_tier: Literal["low", "medium", "high"] | None = None  # compatibility catalog display tier
    agent_price_version: str = "anthropic-2026-10-31"
    agent_input_usd_per_mtok: float = Field(default=0.10, gt=0)
    agent_output_usd_per_mtok: float = Field(default=0.50, gt=0)
    agent_cache_write_usd_per_mtok: float = Field(default=0.125, gt=0)
    agent_cache_read_usd_per_mtok: float = Field(default=0.01, gt=0)
    # Haiku 5.5 bills every token of a request at these prices once its prompt passes the threshold.
    agent_long_prompt_tokens: int = Field(default=100_000, gt=0)
    agent_long_input_usd_per_mtok: float = Field(default=0.50, gt=0)
    agent_long_output_usd_per_mtok: float = Field(default=2.50, gt=0)
    agent_long_cache_write_usd_per_mtok: float = Field(default=0.625, gt=0)
    agent_long_cache_read_usd_per_mtok: float = Field(default=0.05, gt=0)
    # One cap for the whole deployment, per calendar month (UTC); the tenant cap is optional and can only lower it.
    agent_monthly_budget_usd: float = Field(default=50.0, ge=0)
    agent_tenant_monthly_budget_usd: float | None = Field(default=None, ge=0)
    # Persistent provider spend caps across jobs/director/media (shares agent_ledger with entry_kind="provider").
    provider_monthly_budget_usd: float | None = Field(default=None, ge=0)
    provider_tenant_monthly_budget_usd: float | None = Field(default=None, ge=0)
    provider_reservation_stale_seconds: int = Field(default=600, ge=30, le=86400)
    # Unified per-plan monthly USD spend caps across provider, agent, and studio ledger entries.
    # Unset (None) means no hardcoded ceiling; toggle spend_cap_mode between "warn" (soft-warn default)
    # and "enforce" (hard HTTP 429 rejection across paid endpoints).
    spend_cap_mode: Literal["warn", "enforce"] = "warn"
    spend_cap_free_monthly_usd: float | None = Field(default=None, ge=0)
    spend_cap_creator_monthly_usd: float | None = Field(default=None, ge=0)
    spend_cap_pro_monthly_usd: float | None = Field(default=None, ge=0)
    spend_cap_business_monthly_usd: float | None = Field(default=None, ge=0)
    # Configurable Studio usage unit prices (USD per unit). Unset (None) reports null + reason (no fixed prices).
    studio_usd_per_tts_char: float | None = Field(default=None, ge=0)
    studio_usd_per_image: float | None = Field(default=None, ge=0)
    studio_usd_per_animated_minute: float | None = Field(default=None, ge=0)
    studio_usd_per_render: float | None = Field(default=None, ge=0)
    studio_usd_per_media_minute: float | None = Field(default=None, ge=0)
    # Optional per-plan overrides for synchronous heavy-subprocess concurrency (defaults in quotas.PLANS).
    cpu_ops_free_max: int | None = Field(default=None, ge=1, le=64)
    cpu_ops_creator_max: int | None = Field(default=None, ge=1, le=64)
    cpu_ops_pro_max: int | None = Field(default=None, ge=1, le=64)
    cpu_ops_business_max: int | None = Field(default=None, ge=1, le=64)
    # Optional per-plan overrides for max video duration and max export resolution (VS-08-013).
    max_video_seconds_free: int | None = Field(default=None, ge=10, le=3600)
    max_video_seconds_creator: int | None = Field(default=None, ge=10, le=3600)
    max_video_seconds_pro: int | None = Field(default=None, ge=10, le=3600)
    max_video_seconds_business: int | None = Field(default=None, ge=10, le=7200)
    max_export_resolution_free: Literal["1080p", "1440p", "2160p"] | None = None
    max_export_resolution_creator: Literal["1080p", "1440p", "2160p"] | None = None
    max_export_resolution_pro: Literal["1080p", "1440p", "2160p"] | None = None
    max_export_resolution_business: Literal["1080p", "1440p", "2160p"] | None = None
    # Paid LLM calls per tenant per billing period for POST /v1/scripts and POST /v1/research (UPS-694). Every
    # attempted call counts, failed ones included; 0 turns that plan's calls off.
    llm_calls_free_monthly: int = Field(default=20, ge=0)
    llm_calls_creator_monthly: int = Field(default=100, ge=0)
    llm_calls_pro_monthly: int = Field(default=300, ge=0)
    llm_calls_business_monthly: int = Field(default=3000, ge=0)
    agent_max_usd_per_run: float = Field(default=0.25, gt=0)
    agent_max_calls_per_run: int = Field(default=8, ge=1, le=50)
    agent_max_tool_calls_per_run: int = Field(default=20, ge=0, le=200)
    # Actions that start a video or a paid script call, on top of the plan's own quotas.
    agent_max_paid_actions_per_run: int = Field(default=3, ge=0, le=50)
    agent_max_run_seconds: float = Field(default=120.0, gt=0, le=600)
    agent_call_timeout_s: float = Field(default=60.0, gt=0, le=600)
    agent_max_output_tokens: int = Field(default=1024, ge=1, le=16000)
    # Older turns are left out of the prompt to stay under this estimate. Below the long-prompt threshold on purpose.
    agent_max_prompt_tokens: int = Field(default=45_000, ge=1000, le=100_000)
    agent_max_tool_result_chars: int = Field(default=8000, ge=500, le=100_000)
    # Messages sent with wait=false run on a thread in the API process; past this many the API answers 503.
    agent_max_background_runs: int = Field(default=4, ge=1, le=32)
    # Notes go into every model call of this tenant, so this count is also a limit on what each call costs.
    agent_memory_max_notes: int = Field(default=20, ge=1, le=100)
    # Schedules (docs/AGENT.md#schedules). A worker checks for due schedules this often, only while the agent is on.
    agent_schedule_poll_seconds: float = Field(default=30.0, ge=5, le=600)
    # An occurrence found later than this after its time is handled by the schedule's missed-run policy.
    agent_schedule_grace_seconds: int = Field(default=300, ge=30)
    # A queued occurrence no worker took within this time has its message sent again, at most three times in all.
    agent_schedule_queue_lease_seconds: int = Field(default=900, ge=60)
    agent_schedule_min_interval_minutes: int = Field(default=60, ge=1)
    agent_schedule_max_per_tenant: int = Field(default=10, ge=0)
    # This many occurrences in a row that do not succeed pause the schedule.
    agent_schedule_max_failures: int = Field(default=3, ge=1)
    # Continuous schedules (docs/AGENT.md#continuous-mode): the shortest wait between runs, the most runs one may ask
    # for, and the longest wait after failures double it.
    agent_continuous_min_delay_seconds: int = Field(default=300, ge=60)
    agent_continuous_max_runs: int = Field(default=100, ge=1)
    agent_continuous_max_backoff_seconds: int = Field(default=21600, ge=60)
    # Outcomes (docs/AGENT.md#outcomes): how many times a video can go back, the paid actions one revision may use, and
    # how many unfinished outcomes an account can have.
    agent_outcome_max_revisions: int = Field(default=2, ge=0, le=5)
    agent_outcome_max_paid_per_revision: int = Field(default=2, ge=1, le=10)
    agent_outcome_max_open_per_tenant: int = Field(default=10, ge=0)

    pexels_api_key: str = Field(default="", repr=False)
    pixabay_api_key: str = Field(default="", repr=False)
    # Any OpenAI-compatible chat endpoint for scripts (VS_SCRIPT_PROVIDER=openai_compatible): OpenAI, DeepSeek,
    # Groq, Moonshot, a LiteLLM/OneAPI gateway, or a local Ollama at http://localhost:11434/v1 (key optional).
    llm_base_url: str = ""
    llm_api_key: str = Field(default="", repr=False)
    llm_model: str = ""
    # Upload metadata (title, description, hashtags): auto = one short call to the script LLM when one is configured,
    # else a deterministic fallback from the script. 0 USD disables the call.
    metadata_llm: Literal["auto", "off"] = "auto"
    metadata_max_usd_per_job: float = Field(default=0.02, ge=0, le=1)
    # Replicate AI visuals (primary): FLUX schnell images, plus image-to-video clips for the first
    # `replicate_video_scenes` scenes. Prices are per output and must follow the model ids (replicate.com, 2026-10-26).
    replicate_api_token: str = Field(default="", repr=False)
    replicate_image_model: str = "black-forest-labs/flux-schnell"
    replicate_image_price_usd: float = Field(default=0.003, ge=0, le=1)
    replicate_video_model: str = "wan-video/wan-2.2-i2v-fast"
    replicate_video_price_usd: float = Field(default=0.05, ge=0, le=5)
    # image: animate a FLUX still (image-to-video model); text: send the prompt only (text-to-video model).
    replicate_video_input: Literal["image", "text"] = "image"
    replicate_video_scenes: int = Field(default=1, ge=0, le=20)
    replicate_max_usd_per_job: float = Field(default=0.25, gt=0, le=10)
    replicate_timeout_s: float = Field(default=300.0, ge=30, le=1800)
    # HappyWan is an opt-in hosted media tool. The cap applies before each paid submission.
    protoface_api_key: str = Field(default="", repr=False)
    protoface_max_usd_per_job: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    protoface_timeout_s: float = Field(default=600.0, ge=1, le=3600)

    # fal.ai AI visuals (optional backup to Replicate): FLUX schnell images, plus LTX-Video clips for the first
    # `fal_video_scenes` scenes. Per-job quality tiers (`standard`, `high`, `ultra`) map to configurable models,
    # unit prices, optional tighter per-tier caps, and optional per-plan allowlists (VS-08-012).
    fal_api_key: str = Field(default="", repr=False)
    fal_image_model: str = "fal-ai/flux/schnell"
    fal_video_model: str = "fal-ai/ltx-video"
    fal_image_price_per_megapixel_usd: float = Field(default=0.003, ge=0, le=10)
    fal_video_price_usd: float = Field(default=0.02, ge=0, le=10)
    fal_video_scenes: int = Field(default=1, ge=0, le=20)
    fal_max_usd_per_job: float = Field(default=0.25, gt=0, le=10)
    fal_high_image_model: str = "fal-ai/flux/dev"
    fal_high_video_model: str = "fal-ai/ltx-video-13b-distilled"
    fal_high_image_price_per_megapixel_usd: float | None = Field(default=None, ge=0, le=10)
    fal_high_video_price_usd: float | None = Field(default=None, ge=0, le=10)
    fal_high_max_usd_per_job: float | None = Field(default=None, gt=0, le=10)
    fal_ultra_image_model: str = "fal-ai/flux-pro/v1.1"
    fal_ultra_video_model: str = "fal-ai/kling-video/v1.6/standard/text-to-video"
    fal_ultra_image_price_per_megapixel_usd: float | None = Field(default=None, ge=0, le=10)
    fal_ultra_video_price_usd: float | None = Field(default=None, ge=0, le=10)
    fal_ultra_max_usd_per_job: float | None = Field(default=None, gt=0, le=10)
    # Optional comma-separated fal quality tiers per plan (e.g. "standard", "standard,high"). Unset = all allowed.
    fal_plan_tiers_free: str | None = None
    fal_plan_tiers_pro: str | None = None
    fal_plan_tiers_business: str | None = None
    # AI music generation (VS-10-007): commercial-use models only (docs/licenses/AI_MUSIC_MODELS.md).
    # Unit prices are operator-configured (never hard-coded); unset reports null + reason and blocks paid calls.
    elevenlabs_api_key: str = Field(default="", repr=False)
    music_max_usd_per_track: float = Field(default=0.50, ge=0, le=50)
    music_fal_usd_per_second: float | None = Field(default=None, ge=0, le=5)
    music_replicate_usd_per_second: float | None = Field(default=None, ge=0, le=5)
    music_elevenlabs_usd_per_second: float | None = Field(default=None, ge=0, le=5)
    music_tracks_free_monthly: int = Field(default=10, ge=0)
    music_tracks_pro_monthly: int = Field(default=200, ge=0)
    music_tracks_business_monthly: int = Field(default=2000, ge=0)

    # Sentry error tracking; off unless a DSN is set. See video_studio.telemetry for what is scrubbed.
    sentry_dsn: str = Field(default="", repr=False)
    # Blank or unset: follows vs_env (see _derive_sentry_environment).
    sentry_environment: str = ""
    sentry_traces_sample_rate: float = Field(default=0.05, ge=0, le=1)

    storage_backend: Literal["local", "s3"] = "local"
    s3_bucket: str = ""
    s3_endpoint_url: str | None = None
    s3_region: str = "us-east-1"
    s3_access_key: str | None = Field(default=None, repr=False)
    s3_secret_key: str | None = Field(default=None, repr=False)

    payments_provider: Literal["polar", "stripe"] = "polar"
    polar_env: Literal["sandbox", "production"] = Field(
        default="sandbox",
        validation_alias=AliasChoices("VS_POLAR_ENV", "POLAR_ENV", "polar_env"),
    )
    polar_access_token: str = Field(
        default="",
        repr=False,
        validation_alias=AliasChoices("VS_POLAR_ACCESS_TOKEN", "POLAR_ACCESS_TOKEN", "polar_access_token"),
    )
    polar_webhook_secret: str = Field(
        default="",
        repr=False,
        validation_alias=AliasChoices("VS_POLAR_WEBHOOK_SECRET", "POLAR_WEBHOOK_SECRET", "polar_webhook_secret"),
    )
    # Polar product IDs mapped to plans/packs as JSON ({"creator":"...","creator_annual":"...","pro":"...",
    # "pro_annual":"...","business":"...","business_annual":"...","topup_s":"...","topup_m":"...",
    # "topup_l":"...","self_hosted":"..."}) or key=product_id pairs.
    polar_product_ids: str = Field(
        default="",
        validation_alias=AliasChoices("VS_POLAR_PRODUCT_IDS", "POLAR_PRODUCT_IDS", "polar_product_ids"),
    )

    stripe_secret_key: str = Field(default="", repr=False)
    stripe_webhook_secret: str = Field(default="", repr=False)
    # Explicit Stripe Price IDs (price_...) override lookup keys when set; lookup keys remain configurable.
    stripe_price_pro: str = ""
    stripe_price_business: str = ""
    stripe_lookup_pro: str = "vs_pro_monthly"
    stripe_lookup_business: str = "vs_business_monthly"
    # Optional JSON array of plan display definitions for /pricing (never hard-coded amounts in source).
    stripe_plans_json: str = ""
    # Unset, or blank, they follow VS_PUBLIC_BASE_URL (see _derive_billing_urls); an explicit value always wins.
    billing_success_url: str = DEV_BILLING_SUCCESS_URL
    billing_cancel_url: str = DEV_BILLING_CANCEL_URL

    # Self-serve auth sessions and transactional email verification/reset tokens.
    auth_session_ttl_s: int = Field(default=60 * 60 * 24 * 7, ge=300, le=60 * 60 * 24 * 90)
    auth_token_ttl_s: int = Field(default=60 * 60 * 24, ge=300, le=60 * 60 * 24 * 7)
    auth_email_from: str = ""
    resend_api_key: str = Field(default="", repr=False)

    log_level: str = "INFO"
    rate_limit_backend: Literal["redis", "memory", "off"] = "redis"
    metrics_token: str = Field(default="", repr=False)

    # FilmFusion effects pack (scripts/effects_pack.py). Empty = effects off: the offline mode and tests render
    # plain videos, and templates' effect settings are ignored.
    effects_dir: Path | None = None

    celery_eager: bool = False
    # Off by default: when on, the worker uploads approved publications to YouTube with each channel's own bound
    # credential and polls processing status (docs/PUBLICATIONS.md). Lease expiry runs either way.
    publishing_enabled: bool = False
    publish_batch: int = Field(default=3, ge=1, le=20)
    # Agent video-editing API (docs/AGENT_API.md). Animated videos cost provider money, so they are off until the
    # operator picks a generator: "animationunlimited" (the private generator, needs its provider keys) or "fake".
    studio_animation: Literal["off", "fake", "animationunlimited"] = "off"
    studio_animation_render_backend: str = "preview"
    studio_animation_timeout_s: int = Field(default=3600, ge=60, le=14400)
    studio_whisper_model: str = ""  # empty = upload_whisper_model; a request may choose another size
    studio_max_clips: int = Field(default=10, ge=1, le=10)
    # Channel Studio (faceless channel factory): style-drift QA defaults.
    channel_studio_default_drift_threshold: float = Field(default=0.72, ge=0.0, le=1.0)
    channel_studio_max_scene_retries: int = Field(default=2, ge=0, le=5)
    # Owner/internal-only Google Colab GPU compute backend (NEVER a multi-tenant serving backend for paying customers).
    colab_enabled: bool = False
    colab_owner_tenant_ids: frozenset[UUID] = Field(default_factory=frozenset)
    colab_endpoint_url: str = ""
    colab_mcp_url: str = ""
    colab_default_gpu: Literal["T4", "L4", "A100", "H100"] = "L4"
    colab_max_compute_units_per_job: float = Field(default=50.0, gt=0, le=1000.0)
    colab_auto_disconnect: bool = True
    render_timeout_s: int = 900
    render_threads: int = 2
    max_retries: int = 3
    # Maximum wall-clock seconds a queued job may be deferred at its tenant's concurrency limit before failing cleanly.
    job_defer_max_seconds: int = Field(default=3600, ge=20, le=86400)

    @field_validator(
        "effects_dir",
        "agentic_director_local_tmp_dir",
        "agent_tenant_monthly_budget_usd",
        "provider_monthly_budget_usd",
        "provider_tenant_monthly_budget_usd",
        "spend_cap_free_monthly_usd",
        "spend_cap_pro_monthly_usd",
        "spend_cap_business_monthly_usd",
        "studio_usd_per_tts_char",
        "studio_usd_per_image",
        "studio_usd_per_animated_minute",
        "studio_usd_per_render",
        "studio_usd_per_media_minute",
        "cpu_ops_free_max",
        "cpu_ops_pro_max",
        "cpu_ops_business_max",
        "fal_high_image_price_per_megapixel_usd",
        "fal_high_video_price_usd",
        "fal_high_max_usd_per_job",
        "fal_ultra_image_price_per_megapixel_usd",
        "fal_ultra_video_price_usd",
        "fal_ultra_max_usd_per_job",
        "fal_plan_tiers_free",
        "fal_plan_tiers_pro",
        "fal_plan_tiers_business",
        "max_video_seconds_free",
        "max_video_seconds_pro",
        "max_video_seconds_business",
        "max_export_resolution_free",
        "max_export_resolution_pro",
        "max_export_resolution_business",
        mode="before",
    )
    @classmethod
    def _empty_is_off(cls, v: object) -> object:
        return None if v in ("", None) else v

    @field_validator("studio_web_origin")
    @classmethod
    def _web_origin(cls, value: str | None) -> str | None:
        if not value or not value.strip():
            return None
        origin = value.strip().rstrip("/")
        parts = urlsplit(origin)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.path
            or parts.query
            or parts.fragment
        ):
            raise ValueError("expected an HTTP(S) origin for the Studio web app")
        _ = parts.port  # Validate the port before emitting links to clients.
        return origin

    @property
    def web_origin(self) -> str:
        if self.studio_web_origin:
            return self.studio_web_origin
        if urlsplit(self.public_base_url).hostname in LOOPBACK_HOSTS:
            return "http://localhost:3100"
        return self.public_base_url

    @field_validator("public_base_url", mode="after")
    @classmethod
    def _normalize_public_base_url(cls, v: str) -> str:
        """Strip whitespace and trailing slashes, so no link built from it gets a double slash; blank means unset."""
        return v.strip().rstrip("/") or DEFAULT_PUBLIC_BASE_URL

    @field_validator("database_url")
    @classmethod
    def _database_url_parses(cls, v: str) -> str:
        """Refuse to start on a URL SQLAlchemy cannot use; otherwise every keyed route answers 500 at run time."""
        try:
            make_url(v).get_dialect()
        except ArgumentError:
            # from None: the original message and traceback both quote the URL
            raise ValueError(
                "VS_DATABASE_URL is not a usable database URL; expected postgresql+psycopg://user:pass@host:5432/name"
            ) from None
        return v

    @field_validator("agent_ollama_origin")
    @classmethod
    def _private_ollama_origin(cls, value: str) -> str:
        parsed = urlsplit(value)
        # This route is for owner-operated inference. A hosted endpoint belongs on a priced route.
        host = parsed.hostname or ""
        if host not in ("localhost", "host.docker.internal"):
            ip = ipaddress.ip_address(host)
            networks = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
            if not ip.is_loopback and not any(ip in ipaddress.ip_network(net) for net in networks):
                raise ValueError("use a loopback or private LAN address for Ollama")
        if (
            parsed.scheme not in ("http", "https")
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or parsed.port == 0
        ):
            raise ValueError("configure an HTTP origin for Ollama without credentials or a path")
        return value.rstrip("/")

    @field_validator("agent_ollama_model")
    @classmethod
    def _local_ollama_model(cls, value: str) -> str:
        if value and (
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,99}", value)
            or value.lower().endswith((":cloud", "-cloud"))
        ):
            raise ValueError("configure an installed local Ollama model")
        return value

    @model_validator(mode="after")
    def _agent_provider_follows_the_key(self) -> "Settings":
        """Only an OpenRouter key is set: the agent uses OpenRouter. An explicit VS_AGENT_PROVIDER always wins."""
        if "agent_provider" not in self.model_fields_set and self.openrouter_api_key and not self.anthropic_api_key:
            self.agent_provider = "openrouter"
        return self

    @property
    def agent_model_id(self) -> str:
        """The model the agent asks for on its route."""
        if self.agent_provider == "ollama":
            return self.agent_ollama_model
        return self.agent_openrouter_model if self.agent_provider == "openrouter" else self.agent_model

    @property
    def agent_priced_id(self) -> str:
        """The model whose prices are set; a reply from any other model stops the run."""
        if self.agent_provider == "ollama":
            return self.agent_ollama_model
        return self.agent_openrouter_priced_model if self.agent_provider == "openrouter" else self.agent_priced_model

    @property
    def agent_rate_card(self) -> str:
        return "ollama-local" if self.agent_provider == "ollama" else self.agent_price_version

    @property
    def agent_api_key(self) -> str:
        if self.agent_provider == "ollama":
            return "ollama"  # The local SDK requires a placeholder. Never forward a hosted provider key.
        return self.openrouter_api_key if self.agent_provider == "openrouter" else self.anthropic_api_key

    @model_validator(mode="after")
    def _refuse_unsafe_production(self) -> "Settings":
        """Refuse to start in production with any unsafe setting. Every problem is named in one error."""
        problems = production_problems(self)
        if problems:
            detail = "; ".join(f"{name} {reason}" for name, reason in problems)
            raise ValueError(f"VS_ENV=production refuses to start: {detail}")
        return self

    @model_validator(mode="after")
    def _derive_sentry_environment(self) -> "Settings":
        """An unset or blank VS_SENTRY_ENVIRONMENT follows VS_ENV, so staging and production errors stay apart."""
        if not self.sentry_environment.strip():
            self.sentry_environment = self.vs_env
        return self

    @model_validator(mode="after")
    def _inflight_fits_the_pool(self) -> "Settings":
        total = self.db_pool_size + self.db_max_overflow
        if self.api_max_inflight > total:
            raise ValueError(f"VS_API_MAX_INFLIGHT ({self.api_max_inflight}) exceeds the database pool ({total})")
        return self

    @model_validator(mode="after")
    def _payments_provider_follows_the_key(self) -> "Settings":
        """Keep legacy Stripe-only configs working when VS_PAYMENTS_PROVIDER is not explicitly set."""
        if (
            "payments_provider" not in self.model_fields_set
            and self.stripe_secret_key.strip()
            and not self.polar_access_token.strip()
        ):
            self.payments_provider = "stripe"
        return self

    @model_validator(mode="after")
    def _enforce_polar_env_mode(self) -> "Settings":
        # Production Polar API is only allowed in VS_ENV=production so dev/staging stay sandbox-only.
        if self.polar_env == "production" and self.vs_env != "production":
            raise ValueError(
                f"VS_POLAR_ENV=production is not allowed in VS_ENV={self.vs_env}; "
                "use POLAR_ENV=sandbox outside production"
            )
        return self

    @model_validator(mode="after")
    def _enforce_stripe_key_mode(self) -> "Settings":
        # Live Stripe keys (sk_live_/rk_live_) are only allowed in production so dev/staging stay test-mode-only.
        key = self.stripe_secret_key.strip()
        if key and self.vs_env != "production" and key.startswith(("sk_live_", "rk_live_")):
            raise ValueError(
                f"VS_STRIPE_SECRET_KEY cannot use a live Stripe key in VS_ENV={self.vs_env}; "
                "use a test key (sk_test_...) outside production"
            )
        return self

    @model_validator(mode="after")
    def _derive_billing_urls(self) -> "Settings":
        # A billing URL the operator set (non-blank) wins. An unset or blank one follows the public origin. A loopback
        # origin is the local API, which has no web UI, so Stripe keeps returning to the dev web UI on 3100.
        origin = self.public_base_url
        if urlsplit(origin).hostname in LOOPBACK_HOSTS:
            success, cancel = DEV_BILLING_SUCCESS_URL, DEV_BILLING_CANCEL_URL
        else:
            success, cancel = f"{origin}/?billing=success", f"{origin}/?billing=cancelled"
        for name, derived in (("billing_success_url", success), ("billing_cancel_url", cancel)):
            if name not in self.model_fields_set or not getattr(self, name).strip():
                setattr(self, name, derived)
        return self


def production_problems(settings: Settings) -> list[tuple[str, str]]:
    """The settings that make a production deployment unsafe, as (setting name, what it needs). Empty when the
    environment is not production or every check passes. Holds no values, so it is safe to log and to return."""
    if settings.vs_env != "production":
        return []
    problems: list[tuple[str, str]] = []
    if len(settings.signing_secret.strip()) < MIN_SIGNING_SECRET_LENGTH:
        problems.append(("VS_SIGNING_SECRET", f"must be at least {MIN_SIGNING_SECRET_LENGTH} characters"))
    parts = urlsplit(settings.public_base_url)
    if parts.scheme != "https" or not parts.hostname or parts.hostname in LOOPBACK_HOSTS:
        problems.append(("VS_PUBLIC_BASE_URL", "must be an https URL that is not localhost or a loopback address"))
    if not settings.metrics_token.strip():
        problems.append(("VS_METRICS_TOKEN", "must be set, or /metrics cannot be scraped securely"))
    if settings.polar_access_token.strip() and not settings.polar_webhook_secret.strip():
        problems.append(("VS_POLAR_WEBHOOK_SECRET", "must be set when VS_POLAR_ACCESS_TOKEN is set"))
    if settings.stripe_secret_key.strip() and not settings.stripe_webhook_secret.strip():
        problems.append(("VS_STRIPE_WEBHOOK_SECRET", "must be set when VS_STRIPE_SECRET_KEY is set"))
    if settings.fish_api_key.strip() and not settings.fish_webhook_secret.strip():
        problems.append(("VS_FISH_WEBHOOK_SECRET", "must be set when VS_FISH_API_KEY is set"))
    if not settings.resend_api_key.strip():
        problems.append(("VS_RESEND_API_KEY", "must be set in production so verification and reset emails are sent"))
    if not settings.auth_email_from.strip():
        problems.append(("VS_AUTH_EMAIL_FROM", "must be set in production for transactional auth email delivery"))
    return problems


@lru_cache
def get_settings() -> Settings:
    return Settings()
