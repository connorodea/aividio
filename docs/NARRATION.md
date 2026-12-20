# Narration (text to speech)

A video's voice-over comes from one engine, chosen by `VS_TTS_PROVIDER`. Nothing else is set up before the first video.

| `VS_TTS_PROVIDER` | Voice | Cost | Notes |
| --- | --- | --- | --- |
| `espeak` (default) | eSpeak NG, built in | free, offline | Robotic. Always works with no keys. |
| `kokoro` | Kokoro-82M, local | free, offline | Needs the model files (`VS_KOKORO_MODEL`, `VS_KOKORO_VOICES`). |
| `fish_audio` | Fish Audio (the main voice) | paid per request, or free tier | Needs `VS_FISH_API_KEY`. Falls back to Deepgram when `VS_DEEPGRAM_API_KEY` is set. |
| `deepgram` | Deepgram Aura | paid per character | Needs `VS_DEEPGRAM_API_KEY`. Voice is set by `VS_DEEPGRAM_TTS_MODEL`. |

## Fish Audio, then Deepgram

When `VS_TTS_PROVIDER=fish_audio` and `VS_DEEPGRAM_API_KEY` is set, a job narrates like this:

1. Fish Audio is tried.
2. If Fish answers with a server error (5xx) or a rate limit (429), Fish is tried once more. A request that
   gets no answer at all is not retried, because Fish may already have billed it.
3. If Fish still fails, Deepgram narrates the job. Once it has switched, the rest of that job stays on Deepgram,
   so one video never changes voice in the middle.
4. If both fail, the job stops with one plain sentence that says to try again or check the voice keys.

espeak and kokoro are never used as a fallback. A job's narration record (`narration.json`, the timeline's
narration asset, and the director's voice artifact) names the service that actually narrated, for example
`"engine": "deepgram"`.

Without `VS_DEEPGRAM_API_KEY`, a Fish failure stops the job with the Fish reason in plain words.

## Deepgram settings

- `VS_DEEPGRAM_API_KEY`: the key from the Deepgram console. Kept in `.env`, never in source control.
- `VS_DEEPGRAM_TTS_MODEL`: an Aura voice model, default `aura-2-thalia-en`. Models look like
  `aura-2-<name>-<language>` (for example `aura-2-orion-en` or `aura-2-sirio-es`). The list is at
  developers.deepgram.com under Text to Speech.

The adapter sends `POST https://api.deepgram.com/v1/speak` with `Authorization: Token <key>`, asks for 16-bit mono
WAV at 24 kHz, and checks the audio before it is saved. Deepgram voices are models, so a job's `voice` option is
not used with Deepgram; the job's speed is.
