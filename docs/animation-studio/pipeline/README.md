# Character explainer pipeline

A design that is being built stage by stage. It defines how one topic becomes a 2D cartoon in which original
characters act out how something works. Built today: the five plan stages (`brief`, `research`, `cast`, `script`,
`shotplan`), the audio/timing/binding/validation stages (`voice`, `timing`, `bind`, `validate`), and the last command
(`video-studio publish`). `command.implemented` in the pipeline file says which.

| File | What it is |
| --- | --- |
| `character_explainer.pipeline.json` | The chain: 19 stages, each with its command, inputs, outputs, gate, retries and idempotency key. Also the format numbers, the design decisions and the open risks. |
| `pipeline.schema.json` | The shape every pipeline definition must have. |
| `contracts.schema.json` | The JSON files stages pass to each other (cast, script, rig, voice, timing, QA report, approval, ...). |
| `../episode.schema.json` | The episode itself. Shared with the research kit; not redefined here. |
| `tests/test_animation_pipeline_contract.py` | Proves the chain is whole. |

## How the chain reads

```mermaid
flowchart LR
  brief --> research --> cast --> script --> shotplan
  cast --> rig_build
  cast --> background_build
  script --> voice
  shotplan --> timing
  voice --> timing --> bind --> validate
  rig_build --> bind
  background_build --> bind
  voice --> bind
  validate --> animatic --> render_shots --> assemble
  voice --> mix
  bind --> mix --> assemble --> qa --> approve --> package --> publish
```

Each stage input says where it comes from: `param:<name>` is a run setting, `stage:<id>.<output>` is a
file an earlier stage wrote. A runner needs nothing else to order the work.

- **Models write plans, code writes numbers.** `brief`, `research`, `cast`, `script`, `shotplan`,
  `rig_build` and `package` call a model and must return JSON that passes a schema. `timing`, `bind`, `validate`,
  `render_shots`, `mix`, `assemble` and `qa` are plain code: the same input gives the same bytes.
- **Three gates always need a person:** new character art (`rig_build`), the finished video (`approve`)
  and `publish`. The others are `skippable`: a show with an approved cast and approved locations runs them as
  automatic, so the user types one topic and answers two questions: approve the video, then publish it.
- **Idempotency key.** The listed values are hashed to name a stage's result. Same key, same stored
  output, nothing spent. Changing one line of dialogue re-speaks one line and re-renders the shots that
  use it.

## Run the plan stages

Each command runs on your machine with no API server. It reads the files of the earlier stages from one job
directory and writes its own file there. It needs `VS_OPENROUTER_API_KEY`; models, the cost cap and usage are the
director's (`VS_DIRECTOR_*`).

```bash
DIR=./out/flush/anim
uv run video-studio anim brief    --job-dir $DIR --topic "How a toilet flushes"   # brief.json
uv run video-studio anim research --job-dir $DIR                                  # claims.json
uv run video-studio anim cast     --job-dir $DIR                                  # cast.json
uv run video-studio anim script   --job-dir $DIR                                  # script.json
uv run video-studio anim shotplan --job-dir $DIR                                  # episode.draft.json
uv run video-studio anim voice    --job-dir $DIR --provider espeak                # voice/voice.json + WAVs
uv run video-studio anim timing   --job-dir $DIR --fps 24                         # timing.json + episode.timed.json
uv run video-studio anim bind     --job-dir $DIR                                  # episode.json
uv run video-studio anim validate --job-dir $DIR                                  # validation.json
```

All four VS-14-005 stages (`voice`, `timing`, `bind`, `validate`) also support `--json` for machine output:

- **`voice` (`src/video_studio/anim/voice.py`):** speaks one mono 16-bit PCM WAV per line via the existing TTS adapters
  (`EspeakTTS`, `KokoroProcessTTS`, `DeepgramTTS`, `FishAudioTTS`). Enforces a distinct `voice_profile_id` per
  character (no shared voice in an episode; note eSpeak NG variants share one formant synthesizer, so use Kokoro,
  Deepgram, or Fish Audio for audibly distinct production voices), caches unchanged lines per idempotency key so
  editing one line re-speaks that line only, and checks `--budget-usd` before any paid call.
- **`timing` (`src/video_studio/anim/timing.py`):** measures every WAV directly on disk, extracts word timestamps via
  `video_studio.align.WhisperAligner` (`--aligner whisper`) or `--aligner envelope` (line-level measured, word-level
  estimated from the measured PCM audible span when Whisper is unavailable offline), derives word-time mouth shapes in
  the Rhubarb alphabet (`A`–`H`, `X`) without using Rhubarb Lip Sync (no licence-audit entry), and rewrites every shot,
  dialogue, action, and sound frame from measured audio so no model-written frame survives. Branch
  `feat/unify-animationunlimited` (`2e72268`) was audited first and has no lip-sync code.
- **`bind` (`src/video_studio/anim/bind.py`):** binds verified rig/background hashes and rights into `episode.json`
  (`rights.human_checked` comes strictly from matching `approvals/` records) and sets every line's `audio_ref` and
  `viseme_ref` after verifying frame parity and viseme anchors in `timing.json`.
- **`validate` (`src/video_studio/anim/validate.py`):** checks schema, cross-references, distinct voices, rig/background
  files and hashes on disk, required `timing.json` whenever dialogue exists, `audio_ref` SHA-256 hashes against
  `voice/voice.json`, `viseme_ref` anchors, and `shot.build_shot_plan` drawability, writing `validation.json` and
  exiting non-zero on any missing rig, missing timing, shot gap, or unknown/unsupported action.

What the code does, not the model (`src/video_studio/anim/plan.py`):

- **Checks.** Brief length inside `format.duration_s`. Script words inside `format.words`, every speaker in the
  cast, speaking roles inside `format.speaking_roles`, every cited claim on the fact sheet and checked. Shot count
  inside `format.shots.count`, no shot over `format.shots.max_duration_s`, only action primitives of
  `episode.schema.json`. A reply that fails goes back to the model with the full list of problems, up to the
  stage's `retries.max`; then the command stops with the problems in plain words and writes no file.
- **Numbers.** `word_count`, every id, asset and frame of the draft episode. A line lasts its word count at 150
  words a minute plus a short gap. These frames are estimates; the `timing` stage replaces them with measurements.
- **`checked`.** The writer cannot mark its own claims. A second model call judges each claim, and a claim that is
  not supported fails the attempt. No source page is fetched yet, so `checked` means "a second model judged it
  accurate". A medical topic is refused.
- **`is_new`.** Always true. These commands take a directory and read no asset library; the lookup of a show's
  approved cast in the tenant's library is VS-14-007.

Not built here: the `--job {job_id}` form (the job system), reuse of stored results by idempotency key, the human
gates, and `video-studio anim make`.

## What is not solved

Read `open_risks` in the pipeline file before starting work. The first thing to build is the `rig_build`
spike: nothing in this repository makes layered character art today, and the rest of the chain is only
worth building if that result is good enough to publish.

## Where the format numbers come from

`format` holds measurements of one public video in this style (length, frame rate, shot count, word
count, number of speaking roles). Nothing else from that video is stored or reused: no frames, no script,
no characters, no audio. See `docs/MEDIA_RIGHTS.md`.

## Check it

```bash
uv run pytest -q tests/test_animation_pipeline_contract.py tests/test_anim_contracts.py tests/test_anim_plan.py tests/test_anim_voice_timing.py
```
