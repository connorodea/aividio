# aividio services

> Reflects `be342ae`

## LLM: `services/llm.py` — the single switch point

`create_llm(provider, settings)` returns a `ClaudeProvider` or
`OpenAICompatProvider` (OpenAI or Fireworks), each exposing one method:
`chat_json(system, user, max_tokens) -> str` with built-in retry
(`services/llm.py:31-130`). Consumers migrated onto it: script generators,
batch topic ideas, SEO optimizer, hashtags, content planner. See
[llm-providers.md](llm-providers.md).

## Script generation: `services/scriptgen/`

Factory `create_script_generator(provider, settings)` →
`ClaudeScriptGenerator` / `OpenAIScriptGenerator` / `FireworksScriptGenerator`
(OpenAI-compatible subclass re-pointed at
`https://api.fireworks.ai/inference/v1`, model
`accounts/fireworks/models/deepseek-v4p1-flash`). All implement
`ScriptGenerator.generate(topic, profile) -> dict` matching `SCRIPT_SCHEMA`
(`services/scriptgen/base.py:12-56`).

## TTS: `services/tts/`

`create_tts_provider(settings)` dispatches by channel config
(`narration.voice_provider`): elevenlabs, openai, deepgram, local kokoro/piper.

## Stock media: `services/media/`

`create_media_provider("pexels" | "pixabay")` — search/download for B-roll and
images (`services/media/__init__.py:16-38`).

## Queue & persistence

- `db/engine.py` — cached SQLAlchemy engine from `settings.database_url`
  (sqlite dev / postgres prod), `init_db()` create-all, `get_session()`.
- `db/repos.py` — `ChannelRepo`, `VideoRepo`, `JobRepo` CRUD.
- `queue/tasks.py` — `enqueue_video(topic, channel_name, format, job_type)`
  creates a Video + Job row (`queue/tasks.py:14-20`).
- `queue/worker.py` — `JobWorker.run_forever()` polls for queued jobs and
  drives the pipeline stages.
- `models/` — SQLAlchemy models: `video`, `job`, `channel`, `user`, `asset`,
  `analytics`, `notification`, `schedule`, `voice`, `webhook`, `api_key`.

## Config: `config/settings.py`

Pydantic `BaseSettings` with `AIVIDIO_` env prefix: provider keys (anthropic /
openai / fireworks), TTS keys, media keys, `default_llm_provider`, database URL,
web host/port, JWT, billing, social tokens (`config/settings.py:13-104`).
`config/profiles.py` loads per-channel `ChannelProfile` YAML.

## Post-production & content tooling

`effects/` (magic zoom/b-roll/clips, emoji SFX — LLM-assisted), `seo/`
(optimizer + hashtags), `content/planner.py` (calendars, gaps, series,
trending), `batch/` (CSV/RSS batch queuing), `analytics/` (cost tracking +
usage events), `billing/` (Stripe).
