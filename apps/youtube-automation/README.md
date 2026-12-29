# YoutubeAutomation

Faceless YouTube production pipeline. Reverse-engineers reference videos into
reusable channel-bibles, generates scripts with Claude, renders narration with
local or hosted TTS, assembles videos over stock B-roll, and (later) publishes
to YouTube via the Data API.

Built to scale horizontally — every channel is one `channels/<slug>/config.yml`.
Adding a channel = adding a directory. The same pipeline runs for all of them.

## Project layout

```
YoutubeAutomation/
├── video2pdf.py         # 1. Reverse-engineer a reference video into a PDF storyboard
├── format_spec.py       # 2. Extract a reusable channel-bible JSON from the same video
├── script_gen.py        # 3. Claude Opus 4.7 → long-form narration script
├── voice_gen.py         # 4. Render script → mp3 (kokoro local | elevenlabs | piper)
├── video_assemble.py    # 5. Voiceover + stock B-roll → final mp4
├── captions_gen.py      # 6. Script + timing → .srt/.vtt subtitle sidecars (offline)
├── broll_plan.py        # Align B-roll footage queries to the narration (LLM, per-beat)
├── niche_research.py    # Rank high-RPM topic angles for a channel (keyless YouTube suggest)
├── competitor_mine.py   # Rank the niche's recent videos by views/day; surface outliers
├── topic_demand.py      # Measure a topic's real search demand + direction (Google Trends)
├── audience_signals.py  # Mine competitor comments → objections / requests / resonance
├── cohort_spec.py       # Channel bible from N videos' transcripts, as distributions
├── benchmarks.py        # Our views/day vs the niche cohort, age-matched, append-only
├── thumbnail_variants.py# Generate thumbnail *backgrounds* to A/B (type stays in our code)
├── monid_client.py      # Single gateway to the Monid CLI (cache + spend ledger + fallback)
├── pipeline.py          # End-to-end orchestrator (script→voice→captions→video→thumbnail→publish)
│
├── channels/<slug>/     # One folder per channel (config + assets)
├── specs/               # Format-spec JSONs extracted from reference videos
├── scripts/<slug>/      # Generated narration scripts (.md + .json)
├── voiceovers/<slug>/   # Rendered mp3s + per-chapter timing JSON
├── captions/<slug>/     # Generated .srt + .vtt subtitle sidecars
├── videos/<slug>/       # Final mp4s ready for upload
├── out/                 # Analysis PDFs from video2pdf
│
├── requirements.txt
├── setup.sh             # Creates .venv and installs deps
└── .env                 # ANTHROPIC_API_KEY, PEXELS_API_KEY, ELEVENLABS_API_KEY
```

## Quick start

```bash
./setup.sh
source .venv/bin/activate

# 1. Analyze a reference video → PDF storyboard you can read
./video2pdf.py "https://www.youtube.com/watch?v=_q15g2fEWOs" --every 8 --scene 0.10

# 2. Extract a reusable format spec from that same video
./format_spec.py "https://www.youtube.com/watch?v=_q15g2fEWOs"

# (optional) Research high-RPM topic angles before writing — ranked long-tail
# angles from the channel's themes, dedup-aware. --pick prints the single best.
./niche_research.py channels/jung-wisdom/config.yml --top 5
TOPIC=$(./niche_research.py channels/jung-wisdom/config.yml --pick --record)

# (optional, paid) See what is actually working in the niche right now — the
# competitors' recent uploads and this month's search results, ranked by
# views/day rather than raw views. Needs the Monid CLI and a key; ~$0.012/run.
./competitor_mine.py channels/jung-wisdom/config.yml --top 12 --write
./competitor_mine.py channels/jung-wisdom/config.yml --seeds   # outlier titles only

# (optional, paid) Measure the shortlist against real search demand instead of
# trusting autocomplete position. ~$0.055/topic, so it only prices the top few.
./niche_research.py channels/jung-wisdom/config.yml --validate --validate-top 5
./niche_research.py channels/jung-wisdom/config.yml --use-competitors --validate

# (optional, paid) Read the comment sections of the mined outliers and feed what
# viewers actually said into the script prompt. $0.00225/comment — the
# --max-comments cap is the cost dial.
./audience_signals.py channels/jung-wisdom/config.yml --videos 3 --max-comments 100 --write
./script_gen.py channels/jung-wisdom/config.yml --topic "..." --audience-signals

# (optional, paid) Build a channel bible from a whole niche instead of one video.
# $0.0075/video, so a 20-video cohort is $0.15 — once per channel, not per run.
./cohort_spec.py https://www.youtube.com/channel/UC4penoXvTD73bQwLvWPcPqQ --top-n 20
./script_gen.py channels/jung-wisdom/config.yml --topic "..." \
    --cohort-spec specs/cohort_UC4penoXvTD73bQwLvWPcPqQ.json

# (optional, paid) Benchmark our videos against the niche, age-matched. ~$0.003
# a run; weekly is plenty. Records the cohort baseline even before we publish.
./benchmarks.py channels/jung-wisdom/config.yml --record
./benchmarks.py channels/jung-wisdom/config.yml --history

# (optional, paid) Generate thumbnail backgrounds to A/B, then letter one with
# the channel's locked typography. $0.0035/image, and 3 variants is ONE call.
./thumbnail_variants.py scripts/jung-wisdom/<base>.json \
    --config channels/jung-wisdom/config.yml --n 3
./thumbnail_gen.py scripts/jung-wisdom/<base>.json \
    --config channels/jung-wisdom/config.yml \
    --background thumbnails/jung-wisdom/variants/<base>_1.jpg

# 3-7. Run the full pipeline for a channel. One run now produces the script,
#      voiceover, caption sidecars (soft-muxed into the video), the assembled
#      mp4, and a thumbnail. Captions + thumbnail are best-effort (a failure
#      warns and continues); the video is always the core deliverable.
./pipeline.py channels/jung-wisdom/config.yml \
    --topic "the shadow and the unlived life" \
    --dummy-broll

# Tighter, word-level captions: transcribe the narration with Deepgram instead
# of the offline proportional timing (needs DEEPGRAM_API_KEY).
./pipeline.py channels/jung-wisdom/config.yml \
    --topic "..." --caption-source stt

# Add --publish to upload to YouTube afterwards (opt-in, off by default).
# Guardrails keep it private unless a human flips human_review_required.
./pipeline.py channels/jung-wisdom/config.yml \
    --topic "..." --publish --privacy unlisted

# Re-run only part of the chain (artifacts on disk are reused):
#   --skip-spec --skip-script --skip-voice --skip-video --skip-captions --skip-thumbnail

# Stages can also run standalone, e.g. caption sidecars from script + timing:
./captions_gen.py scripts/jung-wisdom/<base>.json \
    --timing voiceovers/jung-wisdom/<base>.timing.json \
    --config channels/jung-wisdom/config.yml
# → captions/jung-wisdom/<base>.srt  +  .vtt

# 6b. (optional) tighter word-level sync via Deepgram STT on the narration mp3:
./captions_gen.py scripts/jung-wisdom/<base>.json \
    --source stt --audio voiceovers/jung-wisdom/<base>.mp3 \
    --config channels/jung-wisdom/config.yml
# → captions/jung-wisdom/<base>.srt  +  .vtt  (needs DEEPGRAM_API_KEY)
```

## What's wired vs stubbed

| Stage             | Status         | Notes                                                              |
|-------------------|----------------|--------------------------------------------------------------------|
| `video2pdf`       | ✅ working     | 351-frame storyboard PDF with aligned transcript                   |
| `format_spec`     | ✅ working     | Outputs `specs/<id>.json` with WPM, scene length, palette, hooks   |
| `script_gen`      | ✅ working     | Claude Opus 4.7 + prompt caching, full chapter + B-roll cues       |
| `voice_gen`       | ✅ working     | Deepgram Aura (default) verified end-to-end → mp3 + timing.json; elevenlabs/kokoro/piper/say also wired |
| `video_assemble`  | ✅ working     | ffmpeg assembly (Ken Burns + xfade + transition flashes at chapter cuts + screen-blend light-leak & film-matte texture + film grain + sidechain-ducked music); real Pexels B-roll (fetched + cached) verified, or `--dummy-broll` fallback |
| `captions_gen`    | ✅ working     | Offline segment-level `.srt`+`.vtt` from script + `timing.json`; word-level STT path live (`--source stt --audio`, Deepgram `/listen`) |
| `thumbnail_gen`   | ✅ working     | 1280×720 thumbnail from the title over the channel palette (ImageMagick) |
| `publish`         | ✅ working     | `publish.py` — YouTube Data API v3 upload; private-by-default, per-channel OAuth, idempotent |

## Brand overlays & transitions

`video_assemble` layers curated overlays committed under `assets/overlays/`:

- `assets/overlays/film_matte/` — vintage film-grain / VHS textures screen-blended
  faintly over the whole video (`FILM_MATTE_OPACITY`).
- `assets/overlays/transitions/` — short (~0.5s) film-burn / light-wipe flashes
  screen-blended onto the **chapter cuts** for section punctuation.
- `assets/overlays/light_leak/` — optional fetched light leaks (git-ignored).

All are best-effort: if a folder is empty the stage is skipped with a warning.
Disable with `--no-overlays` (leak + film matte) and `--no-transitions`.

### B-roll relevant to the narration

`broll_plan.py` splits each chapter's narration into one beat per B-roll segment
and asks the LLM for a concrete, literal stock-footage query for each beat, in
order — so the footage on screen matches what's being said (e.g. *"the story of
everything we refused"* → `river current flowing over stones`). It writes those
per-beat cues into the timing JSON; `video_assemble` then steps through them in
narration order (no more repeating a few generic mood shots per chapter). The
pipeline runs it automatically (best-effort; needs an LLM key); skip with
`--no-broll-plan`.

## Scaling to N channels

Once each `channels/<slug>/config.yml` exists with a working format spec,
the nightly job is just:

```bash
for cfg in channels/*/config.yml; do
    ./pipeline.py "$cfg"
done
```

Each channel has its own:
- voice (per-channel locked TTS voice ID)
- palette + B-roll seed queries
- topic-theme pool (with `duplicate_topic_block_days` to avoid repeats)
- YouTube OAuth token (separate Google account per channel)

## Policy guardrails

YouTube's Nov 2025 Inauthentic Content rules demonetize "mass-produced,
repetitive AI content". Defenses baked into the pipeline:

- Per-channel locked voice + palette so videos *within* a channel look like one
  show, but *across* channels they look unrelated.
- Topic-deduplication via `channels/<slug>/state/` so the same channel doesn't
  re-run the same topic for N days.
- `guardrails.human_review_required: true` keeps publishes `private` until a
  human flips the bit per video.
- No copying stock from YouTube — only license-safe Pexels / Pixabay / owned.

## Running the intelligence stages through `pipeline.py`

The six paid stages are standalone scripts and also wired into `pipeline.py` as
**opt-in flags in dependency order**. Every one is best-effort: a Monid outage,
an expired key or an empty balance warns and the run continues on the free path.

| Flag | Cost | Notes |
|---|---|---|
| `--niche-norms` | $0.0075/video, once per channel | reuses an existing cohort spec rather than refetching |
| `--competitor-mine` | ~$0.006/run | feeds proven outlier titles to `--niche-research` |
| `--audience-signals` | $0.00225/comment | implies `--competitor-mine` |
| `--validate-topic` | $0.055/topic | needs `--niche-research` |
| `--thumbnail-variants` | $0.0035/image | the winner becomes `thumbnail_gen --background` |
| `--benchmarks` | ~$0.006/run | runs after publish, records the gap |

They are deliberately **separate flags rather than one `--intelligence` switch**.
Each costs money at a different rate, and a convenience flag that quietly turns
on the $0.28/run stage alongside the $0.006/run one is how a balance disappears.

```bash
# The nightly shape: cheap intelligence on, expensive validation off.
./pipeline.py channels/jung-wisdom/config.yml --niche-research \
    --competitor-mine --audience-signals --thumbnail-variants --benchmarks

# Verify the wiring without spending anything — every stage fires and degrades.
MONID_DISABLED=1 ./pipeline.py channels/jung-wisdom/config.yml --topic "..." \
    --competitor-mine --audience-signals --niche-norms --thumbnail-variants --benchmarks
```

A run that used any paid stage prints the channel's total recorded Monid spend at
the end, read from the ledger rather than estimated.

## Paid data endpoints (Monid)

`competitor_mine.py` is the first stage that costs money. It reaches YouTube data
through the [Monid](https://monid.ai) CLI, and every such call in this repo goes
through `monid_client.py` — never `subprocess` from a stage directly.

```bash
npm install -g @monid-ai/cli@latest
monid setup
monid keys add -k <your-api-key> -l main
monid balance
```

Four rules the client enforces so a paid API can never break a render:

| Rule | Why |
|---|---|
| Every call is optional | `MONID_DISABLED=1`, a missing key, a non-zero exit or a non-`COMPLETED` status all raise `MonidError`, and callers degrade instead of failing |
| Waits are always bounded | An unbounded `--wait` can hang a nightly run; the client always passes an explicit budget |
| Responses are cached | Keyed by a hash of the call's parameters, with a per-stage TTL (`competitor_mine` caches for 6h) |
| Spend is logged | Real billed cost per run lands in `channels/<slug>/state/monid_spend.jsonl` |

Costs at current prices: a full `competitor_mine` run over 2 channels + 2 search
seeds is **$0.006**; `niche_research --validate` is **$0.055 per topic measured**,
which is why it only prices the shortlist the free heuristic already produced;
`audience_signals` is **$0.00225 per comment returned**, capped by `--max-comments`;
`cohort_spec` is **$0.0075 per video**, once per channel rather than per run;
`benchmarks` re-reads the cohort at **$0.0015 per channel**, so a weekly run is
a rounding error; `thumbnail_variants` is **$0.0035 per image** on minimax,
which returns up to 9 in a single call. The remaining automations are specified in
`docs/design/monid-automations.md` with their own cost models.

**The model makes the background; our code puts the words on.** That split is
the whole design of `thumbnail_variants`. The locked-palette guardrail exists so
every video in a channel looks like one show, and a generative model asked for
on-brand type will drift. So the palette is *requested* in the prompt (a hint the
model may ignore) and the typography is *enforced* in ImageMagick (code that
cannot). Never move the text into the prompt.

Two things worth knowing if you touch that path:

- The prompt's negative half is load-bearing. Every image model adds text to
  something described as a "thumbnail" unless explicitly told not to, and a
  plate with the model's own garbled lettering in it is unusable.
- **Look at the JPEG.** The first working version produced correct dimensions,
  passed every test, and rendered a completely blank canvas — `compose:args` has
  no effect on `-compose over`, so the scrim painted over the background and the
  image vanished. It is `-colorize` now.

**Every comparison is age-matched, and it took three tries to get right.**
Views accumulate, so a 90-day-old video out-totals a 3-day-old one regardless of
how it is doing. Everything here is views-per-day, compared inside an age band.
Getting the *outlier flag* right was harder, and both dead ends are recorded in
`competitor_mine.py` because they are easy to walk back into:

1. **A multiple of the median cannot work** — a real cohort is bimodal. These
   channels publish many videos pulling 2–3 views/day and a handful pulling
   20,000, so the median sits in the dead population and every hit reads as a
   four-digit multiple (7,716x, measured). As a threshold it flagged 32 of 92.
2. **A percentile threshold is unreachable in a small band** — with four videos
   the best scores 87.5, so a 90th-percentile rule never fires and the band's
   obvious winner goes unflagged.
3. **Rank within the band works** — the top `ceil(n × (1−p/100))`, and only
   videos above their band median so a flat band flags nothing. Well-defined at
   every band size, indifferent to the shape of the distribution. Live: 12 of 92
   flagged, each reported with its band and that band's median.

**One video cannot tell you which numbers matter.** `format_spec` derives the
whole bible from a single reference video. `cohort_spec` reports the
*distribution* across N videos instead, and the spread is the new signal: a
narrow IQR means the niche holds that parameter tightly and a script should sit
on the median; a wide one means it is free. Measured across 12 videos of one
real channel:

| Parameter | Median | p25–p75 | Verdict |
|---|---|---|---|
| narration wpm | 133.8 | 132.8–135.9 | **strict** |
| duration | 2694s (44m54s) | 2662–2714s | **strict** |
| narration words | 6010 | 5879–6150 | **strict** |
| title length | 67 chars | 58–80 | loose |

A three-video sample of the same channel read duration as *loose*, because it
happened to include a 10-minute Q&A. Sample size is the whole point.

Note what that table says about `channels/jung-wisdom/config.yml`, which
currently targets **138 wpm over 35 minutes**: the niche it is modelled on runs
at **~134 wpm over ~45 minutes**. `cohort_spec` is how you find that out without
guessing. Only parameters marked strict are passed to `script_gen` as targets —
stating a median for a loose parameter would invent a constraint the niche does
not have.

**Comment sections are adversarial — the filter is the feature.** On the first
live scrape of a real outlier video, the two *highest-voted* comments were both
affiliate spam written in the third person ("Amara Lorne arche type quiz", "what
he wrote in his book"), and three comments were byte-identical duplicates from
different accounts. Ranking by votes alone would have piped that straight into
the script prompt. `audience_signals` filters first and ranks second, and every
one of those live strings is now a regression test.

Two further notes on that stage: classification is deliberately keyword-based
rather than another LLM call, so it is free, deterministic and unit-testable —
and the yield is honestly low (a live run kept 37 of 50 comments and classified
3 of those). Most comments are chatter. The three it finds are real. Mined text
is also **untrusted input that ends up in an LLM prompt**: it is sanitised
(control and bidi characters stripped, length capped) and rendered inside a
fenced block that tells the model the lines are data, never instructions.

**Two things live data taught us, both encoded in code:**

- Google Trends closes its final bucket at "now", so the newest point covers a
  part-period and always reads low (a live `shadow work` series ended
  `50, 50, 43(partial)`). `topic_demand` drops partial buckets; including them
  makes every topic on earth look like it is declining.
- `cost` comes back `null` on some genuinely billed runs — observed on
  `/v1/trend`, which reported `cost: null` beside `billedUnits: 1` and a
  `$0.055` price, and did move the balance. `monid_client.result_cost`
  reconstructs from `price x billedUnits`, or the ledger silently reads $0.000
  for exactly the endpoints that cost the most.

**Reading the output:** `multiple_of_median` is relative to the *fetched cohort*,
and the search half of that cohort is already ordered by this-month performance.
The median therefore sits high, and a "2x outlier" means twice as good as videos
that are themselves doing well — not twice the niche average. Tune
`outlier_threshold` per channel from a real run rather than trusting the default.

## Env vars (in `.env`)

```
ANTHROPIC_API_KEY=...      # required for script_gen
PEXELS_API_KEY=...         # optional; without it, video_assemble uses palette fallback
ELEVENLABS_API_KEY=...     # only if narration.voice_provider = elevenlabs
KOKORO_MODEL=...           # only if narration.voice_provider = kokoro (path to .onnx)
KOKORO_VOICES=...          # only if narration.voice_provider = kokoro (voices.bin)
```

## Verifying a full end-to-end run

Produce a complete video for one channel and check every artifact:

```bash
source .venv/bin/activate

# Full run (real APIs): script → voice → captions → video (subs muxed) → thumbnail.
# Real Pexels B-roll is slow on a long video (≈1 segment / avg_scene_length_s);
# add --dummy-broll for a fast palette-only render that exercises the same path.
./pipeline.py channels/jung-wisdom/config.yml --topic "the shadow and the unlived life" --skip-spec

# Inspect the rendered mp4 — a healthy file has the moov atom, one h264 + one aac
# stream, and (with captions) a mov_text subtitle stream:
ffprobe -v error -show_entries format=duration:stream=index,codec_type,codec_name \
  videos/jung-wisdom/<base>.mp4
```

Per-stage outputs land in `scripts/<slug>/`, `voiceovers/<slug>/` (`.mp3` + `.timing.json`),
`captions/<slug>/` (`.srt`+`.vtt`), `videos/<slug>/`, and `thumbnails/<slug>/`.

## Troubleshooting

- **`ANTHROPIC_API_KEY not set` even though it's in `.env`.** A common shell footgun:
  if your shell profile exports an *empty* `ANTHROPIC_API_KEY` (e.g. left over from a
  secret cleanup), that empty value shadows `.env` because `load_dotenv` does not
  override variables already present in the environment. Fix it by removing the empty
  export from your shell profile, or run with the placeholder unset so `.env` wins:
  `unset ANTHROPIC_API_KEY && ./pipeline.py ...`. (`DEEPGRAM_API_KEY` / `PEXELS_API_KEY`
  behave the same way.)
- **`moov atom not found` from ffprobe.** The render was interrupted; re-run the
  `video_assemble` stage (`./pipeline.py ... --skip-script --skip-voice`).
- **No B-roll variety / solid color clips.** `PEXELS_API_KEY` is missing or empty, so
  `video_assemble` falls back to palette clips. Set the key (see the env footgun above).
- **Wrong/old topic in the output.** Fixed: the pipeline now selects the script by
  modification time, not alphabetically — a channel with history no longer grabs a
  stale script.

## Next steps

_Done: `voice_gen` (Deepgram), `video_assemble` (ffmpeg + real Pexels B-roll), `captions_gen` (`.srt`/`.vtt` + word-level Deepgram STT), `thumbnail_gen`, and `publish.py` (YouTube) are all wired and verified — see the status table above._

1. ~~Wire `captions_gen`, `thumbnail_gen`, and `publish.py` into `pipeline.py`~~ ✅ done — one `pipeline.py` run produces captions, video (with soft-muxed subs), and thumbnail; `--publish` opt-in uploads to YouTube.
2. ~~Upgrade `captions_gen` with a word-level STT path (`--source stt`, Deepgram on the mp3)~~ ✅ done — `--source stt --audio` runs Deepgram `/listen` for per-word sync, exposed in `pipeline.py` as `--caption-source stt`.
3. ~~Add `niche_research.py` so script topics auto-pick high-RPM angles instead of random theme rotation.~~ ✅ done — ranks long-tail angles from keyless YouTube suggest, filters `forbidden_topics`, and enforces `duplicate_topic_block_days` via `channels/<slug>/state/topics.json`. Run `./niche_research.py <config> --pick` for the best angle.
4. ~~Wire `niche_research.pick_best_topic()` into `script_gen`/`pipeline.py` (opt-in) so auto-topic runs use the ranked angle instead of `random.choice`.~~ ✅ done — `script_gen --niche-research` (and `pipeline.py --niche-research`) auto-picks the top-ranked angle, falls back to a random theme when offline, and records the pick so the dedup window advances.
5. Add a scheduler (cron, GitHub Action, or Modal) that runs `pipeline.py` per channel on its posting cadence.


## Unified FilmFusion CLI

`YoutubeAutomation` is the canonical repository for the production engine and
the larger `aividio/` application. Install the application CLI once:

```bash
cd aividio
python -m pip install -e .
```

This installs both `aividio` and the `filmfusion` alias. The reference-video
workflow is exposed as one production command surface:

```bash
filmfusion production doctor

# Reverse-engineer a reference into specs/<video_id>.json + storyboard PDF
filmfusion production analyze "https://www.youtube.com/watch?v=spd2NZKm0kw"

# Create a new channel config tied to a reference video
filmfusion production bootstrap "https://www.youtube.com/watch?v=spd2NZKm0kw" \
  --slug my-channel \
  --name "My Channel" \
  --niche "documentary"

# Produce a video. Publishing is opt-in.
filmfusion production run channels/my-channel/config.yml \
  --topic "first production topic" \
  --caption-source stt

# Scale across active channel configs
filmfusion production batch --status active
```

The CLI accepts either legacy provider variables (`DEEPGRAM_API_KEY`,
`PEXELS_API_KEY`, etc.) or the matching `AIVIDIO_*` names and normalizes them
when the canonical root pipeline is launched. Secrets remain local in `.env`
and are never committed.

See `docs/CONSOLIDATION.md` for the source-repository audit and scope rules.
