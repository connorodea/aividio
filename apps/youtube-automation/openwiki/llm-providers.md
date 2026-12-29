# LLM providers

> Reflects `be342ae`

Every LLM call in the repo goes through one of two switch points, both honoring
a provider name: `claude` | `openrouter` | `fireworks` (root) and
`claude` | `openai` | `fireworks` (aividio).

## Root pipeline — `script_gen.py`

`--provider` / `SCRIPT_PROVIDER` env (`script_gen.py:365-370`):

| Provider | Endpoint | Default model | Key |
| --- | --- | --- | --- |
| `claude` | Anthropic Messages, prompt-cached channel bible + spec | `claude-opus-4-7` | `ANTHROPIC_API_KEY` |
| `openrouter` | `https://openrouter.ai/api/v1` (OpenAI-compatible) | `deepseek/deepseek-chat` | `OPENROUTER_API_KEY` |
| `fireworks` | `https://api.fireworks.ai/inference/v1` (OpenAI-compatible) | `accounts/fireworks/models/deepseek-v4p1-flash` (env `FIREWORKS_MODEL`) | `FIREWORKS_API_KEY` |

The OpenAI-compatible path runs a **word-count enforcement loop**: drafts under
90% of the channel's `wpm_target × duration_min` target are sent back (with the
prior draft in context) for up to 2 expansion passes
(`script_gen.py:_generate_openai_compat`). Claude keeps prompt caching
(`cache_control: ephemeral`).

`pipeline.py --provider` and `filmfusion production run --provider` pass the
choice through.

## aividio — `services/llm.py` + `services/scriptgen/`

`create_llm()` / `create_script_generator()` read
`settings.default_llm_provider` (`AIVIDIO_DEFAULT_LLM_PROVIDER`); individual
CLIs expose `--provider` (`generate script`, `batch ideas`). Fireworks settings:
`AIVIDIO_FIREWORKS_API_KEY`, `AIVIDIO_FIREWORKS_MODEL`,
`AIVIDIO_FIREWORKS_BASE_URL`.

Consumers migrated to the factory: scriptgen (3 providers), batch topic ideas,
SEO optimizer + hashtags, content planner. Still hardcoded-Claude as of
`be342ae`: `effects/*`, `services/scriptgen/prompt_packs.py` + `retention.py`,
`audio_first/pipeline.py`, `agent/orchestrator.py` (complex agent loops — not
simple chat swaps).

## Fireworks notes (learned live, 2026-09-21)

- Model id is **`accounts/fireworks/models/deepseek-v4p1-flash`** (pricing
  $0.30/$0.006/$1.20 per 1M). Endpoint verified with the project key.
- DeepSeek Flash emits `reasoning_content` separately from `content`; with small
  `max_tokens` budgets reasoning can consume the budget and leave `content`
  empty — seen once on the 1024-token hashtag call. Keep `max_tokens` generous
  (≥4k) for JSON outputs.
- `json_object` response format works; top-level arrays were rejected once, so
  batch topic ideas wrap results in `{"ideas": [...]}`.
