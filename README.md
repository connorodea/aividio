

# Aividio

AI-powered faceless YouTube video automation platform.

Requires Python 3.11 or newer.

The Python package and CLI are named `aividio`. Existing installations can
continue to use the `vidmation` CLI and ASGI entry point. Both
`AIVIDIO_` and `VIDMATION_` settings are accepted, with `AIVIDIO_` taking
priority within the same configuration source. The default SQLite path
remains `data/vidmation.db` to open existing local projects. Install the new
package in a fresh virtual environment and reuse your existing `.env` and
`data` directory.

## Fish Audio narration

Aividio defaults to Fish Audio for narration from the worker, generation CLI,
and agent tools. Set `AIVIDIO_FISH_AUDIO_API_KEY` in your local environment.
The default model is `s2.1-pro-free`. Select a supported model with
`AIVIDIO_FISH_AUDIO_MODEL`. Set `AIVIDIO_FISH_AUDIO_REFERENCE_ID` for a
consistent voice, or set `voice.voice_id` on a channel profile. With no ID,
Fish Audio uses its default voice.

A channel profile can select an existing provider with `voice.provider`.
Keep the provider and voice ID from the same service. The generation CLI
accepts an MP3 or WAV output path for Fish Audio.

[Fish Audio text-to-speech API](https://docs.fish.audio/api-reference/endpoint/openapi-v1/text-to-speech)

## Clip a completed video

With the optional ClipsMachine engine installed on the worker, submit
`POST /api/v1/videos/{source_video_id}/clips` using an authenticated account.
The source must be a completed render owned by that account. The request can
specify clip count, minimum and maximum duration, reframe mode, and caption style.
For example, send `{"num_clips":2,"min_duration":15,"max_duration":45}`.

Poll the returned job through `GET /api/v1/jobs/{job_id}`. After it completes,
use the returned job's `video_id` to list the clip collection at
`GET /api/v1/videos/{video_id}/clips`. Download a verified MP4 with
`GET /api/v1/videos/{video_id}/clips/{index}`, where the index starts at one.
Clip collections are available for review and download. The existing cancel and
retry operations apply to the most recent clip job. A retry uses the saved source
fingerprint and options.
