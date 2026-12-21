# remix

Takes a source post (URL + metadata from `discovery/`), downloads it, and produces a derivative ready for `poster/` to upload — distinct enough that IG doesn't flag it as a clone.

## Pipeline

```
candidate (with media URL)
  → yt_dlp/httpx: download .mp4 / .jpg
  → moviepy: crop bottom 15% (remove TikTok watermark), zoom 1.05x, fade-in 0.2s
  → claude: rewrite caption preserving meaning, niche voice, with our CTA + hashtags
  → (optional) elevenlabs TTS: overlay voiceover on the cropped video
  → write to data/posts/<account>/<candidate_id>/{video.mp4, caption.txt, manifest.json}
```

## CLI

```bash
remix one --candidate-id 1234 --account stoicfuel
remix batch --niche stoicism --limit 10
```

## Why it matters

The single biggest difference between an account that gets to 100k followers vs. one that gets banned at 5k is how *unique* the remix is. Heavy remix = lower ban risk + higher reach (Original Content boost).

Cheapest dial to turn up: **caption rewrite** (free quality bump, no compute).
Next: **voiceover** (~$0.02/clip via OpenAI TTS or ElevenLabs).
Last: **video re-edit** (slow but most defensive).
