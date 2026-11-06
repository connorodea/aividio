# Channel profiles

A channel profile is one YouTube channel a tenant runs. It drives production (voice, template, captions,
format, length) and will drive publication (destination channel, credential, timezone, cadence, spend limits).
API: [API.md#channel-profiles](API.md#channel-profiles). Code: `src/video_studio/channels.py`,
`src/video_studio/channel_api.py`. Migration `0021`.

## Versioning and job snapshots

- `channel_profiles` holds identity (`slug`, `name`), the destination (`youtube_channel_id`) and the sealed
  credential. `channel_profile_versions` holds each config as an immutable row (`profile_id`, `version`).
- `PATCH` with a changed `config` writes version N+1 under a row lock, so two concurrent edits cannot both
  write the same version. An identical config writes nothing.
- `POST /v1/jobs` with `channel_id` copies the current version's production defaults into the job's own
  `options` (only where the request left them out) and stores `options.channel = {id, slug, version,
  youtube_channel_id}` plus `jobs.channel_profile_id`. The destination is fixed when the job is created.
  Editing or re-pointing the profile later does not change an existing job.

## Config (`ChannelConfig`)

| Field | Meaning |
|---|---|
| `audience`, `niche`, `tone` | Free text used by script planning |
| `language` | `en`, `es`, `pt-BR` … |
| `series` | Up to 20 `{key, title, brief}` recurring series; keys unique |
| `template`, `voice`, `speed`, `caption_style` | Job defaults; same values and checks as `POST /v1/jobs` |
| `visual_style` | Free text for media selection |
| `format`, `duration_s` | `short` or `long`; target length 10–1800 s |
| `research_sources` | Approved source URLs (up to 50) |
| `restrictions` | Topics or claims this channel must not make |
| `calls_to_action` | Up to 10 lines |
| `disclosures` | `synthetic_media` (YouTube "altered or synthetic" flag, default true), `made_for_kids`, `description_notice` |
| `timezone` | IANA name; schedules are generated in this zone and stored in UTC |
| `cadence` | `days` (`mon`…`sun`) and local `times` (`HH:MM`) |
| `spend` | `per_video_usd`, `per_period_usd`, `period` (`day`/`week`/`month`); per-video may not exceed per-period |

Unknown keys are rejected (`422`) so a typo does not silently do nothing.

## Credentials and channel binding

- The credential is an OAuth authorized-user JSON (`client_id`, `client_secret`, `refresh_token`). It is sealed
  with `tenant_secrets` (AES-256-GCM, key from `VS_SIGNING_SECRET`, tenant id as associated data), never
  returned by the API, and never logged.
- `token_uri` is fixed to Google's token endpoint; a caller cannot point the server's token refresh elsewhere.
- Binding: before storing, the server calls `channels.list(part=id, mine=true)` with the credential
  (`youtube.channel_id_for`) and refuses it unless it acts for exactly one channel and that channel is the
  profile's `youtube_channel_id`. This needs the `youtube.readonly` scope, which `video-studio youtube login` now
  requests next to `youtube.upload`. Tokens made before this change lack it; log in again.
- `channels.open_credential` re-checks that the bound channel still equals the profile's destination before
  returning the credential. Changing `youtube_channel_id` clears the credential.
- Each profile has its own credential; two profiles never share one by accident, even under one tenant.

## Not done yet

- Spend limits and cadence are stored and validated but not enforced; publication records (VS-12-003) and the
  cost work will use them.
- No web screen yet; use the API or `video-studio channels` (docs/CLI.md). The live binding call has not run against YouTube (no OAuth client,
  TASK-0002); it is tested with Google's client objects and a fake service.
