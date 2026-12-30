# Glossary

> Reflects `be342ae`

- **Channel bible / format spec** — `specs/<video_id>.json` from
  `format_spec.py`: WPM, scene length, palette, hook/CTA text, chapter beats,
  cadence. The reusable template a channel's videos are patterned on.
- **Channel config** — `channels/<slug>/config.yml`; the single source of
  per-channel truth consumed by every stage.
- **WPM target** — `narration.wpm_target × content.target_duration_min` = the
  word budget `script_gen` must hit (±10% via expansion passes).
- **B-roll cues** — short search-style queries attached to each chapter
  (`broll_cues`) that `video_assemble` fetches from Pexels/Pixabay.
- **timing.json** — per-chapter `start_s`/`duration_s`/`broll_cues` emitted by
  `voice_gen`; the driver for captions and assembly.
- **Ken Burns** — the slow zoom/pan applied to every B-roll segment
  (`zoompan` in ffmpeg).
- **xfade / blend=screen / amix** — the three ffmpeg compositing primitives of
  the assembly passes (crossfade concat, light-leak overlay, audio mix).
- **moov atom** — MP4 index block; its presence means a streamable, valid file
  (checked with `ffprobe` after every render).
- **Provider** — text LLM backend: `claude` / `openrouter` / `fireworks` (root)
  and `claude` / `openai` / `fireworks` (aividio); see llm-providers.md.
- **DeepSeek V4.1 Flash** — `accounts/fireworks/models/deepseek-v4p1-flash`,
  the cheap serverless model backing the `fireworks` provider.
- **Dedup window** — `duplicate_topic_block_days` in the channel config;
  enforced via `channels/<slug>/state/topics.json`.
- **Human review** — `guardrails.human_review_required`: publishes stay
  `private` until a human flips the flag.
- **Segment / STT / WhisperX** — the three caption sources: offline
  proportional timing, Deepgram word-level, local WhisperX word-level.
- **Jev** — TypeSafe decision model used by `--topic-provider jev` to pick a
  topic angle (choice, not prose generation).
- **AIVIDIO_* env prefix** — pydantic-settings namespace for the app layer;
  `_normalized_env` maps them onto the legacy root key names.
