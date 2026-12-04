

# Vidmation

AI-powered faceless YouTube video automation platform.

Requires Python 3.11 or newer.


## Fish Audio narration

Aividio defaults to Fish Audio for narration from the worker, generation CLI,
and agent tools. Set `VIDMATION_FISH_AUDIO_API_KEY` in your local environment.
The default model is `s2.1-pro-free`. Select a supported model with
`VIDMATION_FISH_AUDIO_MODEL`. Set `VIDMATION_FISH_AUDIO_REFERENCE_ID` for a
consistent voice, or set `voice.voice_id` on a channel profile. With no ID,
Fish Audio uses its default voice.

A channel profile can select an existing provider with `voice.provider`.
Keep the provider and voice ID from the same service. The generation CLI
accepts an MP3 or WAV output path for Fish Audio.

[Fish Audio text-to-speech API](https://docs.fish.audio/api-reference/endpoint/openapi-v1/text-to-speech)
