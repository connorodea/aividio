# Video Studio CLI — interactive app

`video-studio` with no command opens a full-screen terminal app (built with [Textual](https://textual.textualize.io),
MIT). It runs every product feature through the public API, with colors, charts, live progress, keyboard and mouse.
`video-studio menu` opens the same app. Every existing subcommand (`make`, `jobs`, `watch`, `demo`, …) still works
as before; see `video-studio --help`.

```bash
video-studio                     # open the app (asks you to log in on first run)
video-studio menu                # same
video-studio --no-color          # no colors; NO_COLOR=1 does the same
VS_DOWNLOAD_DIR=~/Movies/vs video-studio   # where downloads go (default ./videos)
```

The app reads the same config file as `video-studio login` (`~/.config/video-studio/config.json`, mode 600; the
`VS_CLI_CONFIG` env var moves it). `VS_API_URL` and `VS_API_KEY` override the file, as for the other commands.

Screenshots of every screen, recorded by `scripts/cli_tour.py` against a local server with real renders, are in
[`docs/cli/screenshots/`](cli/screenshots/) (`01-dashboard.svg` … `09-doctor.svg`, then the job view while
running, succeeded, with storyboard, the caption editor, the purge confirmation, after purge, and help). Open them
in a browser; some SVG rasterizers (e.g. `rsvg-convert`) collapse leading spaces and misplace chart columns.


## Creative design commands

Use `video-studio creative compositions DESIGN... [-q] [--props JSON_OR_FILE]`
to validate versioned design files and print their dimensions and frame clock.
By default it returns one JSON array. Quiet mode returns space-separated IDs.

```sh
video-studio creative compositions report.design.json --props @report.props.json
video-studio creative still report.design.json out/report.png --frame -1 --props @report.props.json
video-studio creative render report.design.json out/report.mp4 --props @report.props.json
```

These commands read local declarative JSON. For active image layers pass
`--asset ID=FILE` once per image. The design's asset digest must match the
file. Use `--output` in place of the output positional argument. Stills support
PNG and JPEG. `--transparent` preserves PNG alpha when authored in the design.
Frame zero is the first frame and `-1` is the last. Video output is a picture-only
H.264 MP4 at the design's original frame rate.

Output must be separate from every input file. Existing files are protected by default. `--overwrite` can replace a regular
file after capture and validation succeed. Diagnostics go to stderr. Successful
renders return a JSON receipt. `--timeout-ms` is the whole render deadline.


Use `--frames` on the render command to select source frames. For example,
`--frames 2-3,6,9-` selects frames 2 and 3, frame 6, and every frame from 9
through the end. Ranges are inclusive, and all frame numbers are zero-based.
List selections in ascending order with no duplicates or overlap.

The MP4 starts at time zero and uses the design's original frame rate. Each frame
uses the animation and layer visibility for its original source frame. The JSON
result includes `source_frame_ranges` with the resolved inclusive endpoints.
Use `creative still --frame` to export a single image.

## Render a saved design from CSV or JSON

```sh
video-studio creative batch examples/creative-batch/departures.design.json examples/creative-batch/departures.csv out/departures
```

Use the adjacent `departures.json` for the same three videos. CSV uses a unique header row. JSON uses an array of objects. Both accept UTF-8 and an optional BOM. Text slots preserve the numeric spelling in both formats, including trailing zeros, signs, and exponent notation. Quote identifiers like platform `"04"` in JSON to preserve leading zeros. Each row supplies the declared text slots by name. Use repeated `--bind SLOT=COLUMN` options to map different column names or bind a subset of slots. Other slots keep their design defaults. Bound values must be strings, numbers, or booleans. Each data file can contain up to 100 rows and 1 MiB.

The saved design can mix native layers with references of the form `{"use":"elements/station-header.json","sha256":"<file digest>"}`. Each referenced file contains one nonempty `layers` array of native layers. Layer IDs must be unique in the expanded design. Keep these files within the design directory, refresh the digest and bump the design revision when editing a saved element. The same references work with `compositions`, `still`, and `render`. Raster inputs use the existing `--asset ID=FILE` option.

Batch output uses a new directory. Studio validates every row before capture, stages the MP4s locally, and publishes the directory once all captures succeed. `manifest.json` records the saved design revision and digest, the dataset digest, column bindings, and the one-based row number, filename, and digest of each finished MP4.

## Make a proxy on a trusted Mac

```bash
video-studio desktop proxy "original.mov" "editing proxy.mp4" --host M1Desktop
```

Use a known SSH host with key-based login and an FFmpeg build that provides the VideoToolbox H.264 hardware encoder. The local computer needs FFmpeg and ffprobe. Both paths are local. Use an MP4, MOV, M4V, WebM or MKV file with a measurable duration. The command streams the first video track through SSH. The desktop writes the encoded video to stdout. The local computer adds the first audio track, if present, then decodes the complete MP4 and checks its tracks, dimensions and duration before creating the output.

The proxy keeps the displayed aspect ratio and full duration. Its long side is at most 1280 pixels. Video uses H.264 with a 2400 kb/s target and 3600 kb/s peak. Compatible AAC packets are copied. Other audio is encoded as AAC. Silent videos stay silent. An existing destination is preserved. The output filesystem must support hard links for atomic creation. Use `--timeout SECONDS` to change the one-hour deadline or press Ctrl-C to cancel.

## Talk to the agent

Type the request in quotes, or use `ask`. Both start an agent conversation on your account (the same one the dashboard's
**Agent** screen uses; see [AGENT.md](AGENT.md)):

```bash
video-studio "make a 60 second video about ocean tides"
video-studio ask "write a script about coffee, then make it into a video"
video-studio ask make a video about tides        # unquoted words also work
```

- Replies and progress print in plain words as they happen (`running make a video...`, then `make a video: done`).
- When a video finishes (`succeeded` with `output.mp4`), its id and signed download link print with the commands to
  watch and download it (`video-studio watch <id>`, `video-studio show <id>`); if the download link cannot be fetched
  right now, while still queued or running, or if it failed, one plain sentence says so with the next step.
- A follow-up line continues the same conversation. An empty line, or Ctrl-D, ends it.
- If the agent is off on the server, the CLI prints one plain sentence with the next step. No traceback.
- A single bare word is never sent to the agent. `video-studio mkae` gets the usual command error with
  `Did you mean 'make'?`. For a one-word request, use `video-studio ask tides`.

## Plan a sequence with production agents

`video-studio production plan` creates an editable sequence before recording or rendering. A local LangGraph runs its five roles in order. The roles share an episode brief and write a checkpoint after each step. LangSmith tracing is disabled for the graph, and retries still require `--retry-stage`.

| Role | Handoff |
|---|---|
| Video research | Selects cited facts from the brief, proposes an angle and identifies missing evidence. A supplied reference video can inform pacing. |
| Keyword research | Ranks observed YouTube suggestions and selects a phrase for the topic. Search volume is unmeasured. |
| Scriptwriting | Turns the selected facts into narration. Fact IDs and required terms carry through to the writing check. |
| Storyboarding | Plans a subject, action and framing for each beat. Timings are estimates until the voice is recorded. |
| Image prompts | Combines the individual shot directions with one episode style and continuity description. |

OpenRouter runs all five roles by default. Set `VS_OPENROUTER_API_KEY` (or `OPENROUTER_API_KEY`) in the runtime. Each run directory belongs to one episode.

```sh
video-studio production plan examples/production-agents/brief.json \
  examples/production-agents/observations.json runs/railway-openrouter
```

The default model is `qwen/qwen3-30b-a3b-instruct-2507`. Use `--model` to select another OpenRouter model with structured outputs. Run `video-studio production costs runs/railway-openrouter` for per-agent totals. Pass all run directories for the same episode to include model changes and failed runs. Use `--json` for machine-readable output. Open `agent-costs.json` for the generation ID, model, input and output tokens, and provider-reported USD for each attempt. The episode total includes rejected creative output and earlier attempts. A replay of a completed episode retains its original total. Interrupted requests appear as unconfirmed until their charges can be reconciled. Image generation, voice and rendering require separate receipts for a full production total. `--max-usd` stops new requests at the recorded spending threshold. A single request can cross the threshold. Use a provider-side key limit for a hard cutoff.

For offline production, try the [railway brief](../examples/production-agents/brief.json) and [saved observations](../examples/production-agents/observations.json) from the repository root. Run Ollama with an installed model that supports structured output. The example uses a specific build of `qwen2.5:3b`. For a different build, use the full digest in the Ollama server's `/api/tags` response.

```sh
video-studio production styles
video-studio production plan examples/production-agents/brief.json \
  examples/production-agents/observations.json runs/railway \
  --provider ollama --model qwen2.5:3b \
  --model-digest 357c53fb659c5076de1d65ccb0b397446227b71a42be9d1603d46168015c9e4b
```

Open `runs/railway/studio-draft.txt` to edit the narration and scene notes for Studio's custom-script input. The same directory contains the source selection, ranked queries, storyboard, Director shot list, style-locked image requests and per-role usage. A completed run verifies and reuses its saved work. To revise a failed role, repeat the command with `--retry-stage script --feedback "Keep the Bristol and London time difference."` Changed briefs or styles need a new run directory.

To update the evidence before a new run, pass the topic to the capture command. It saves current search suggestions. `--youtube-id` adds the title and channel of a reference. `--local-film` measures shot lengths in footage you provide.

```sh
video-studio production capture railway-observations.json \
  --seed "railway time" --seed "greenwich mean time"
```

Use the terminal’s **Episode agents** screen to run a plan or open its costs. Press **F2** to open navigation on a narrow terminal. For transition cues, see [Claude Motion scene transitions](CLAUDE_MOTION.md).

The saved packet is ready for editorial review. Image generation, recording and rendering are separate Studio operations.


## Layout

| Part | What it shows |
|---|---|
| Header (top line) | server URL, account plan, API status (`ok`, `degraded`, `down`, `unauthorized`, `logged out`) with round-trip latency, CLI version. Refreshes every 20 s. |
| Sidebar | the menu sections, numbered. Click one, or press its number. |
| Main area | the current section. |
| Footer | the keys that work on the current screen. |

## Keys

| Key | Where | Action |
|---|---|---|
| `1` … `9` | main screen (focus not in a text field) | go to a section |
| `n` | main screen | Create video |
| `r` | main screen | refresh the current section and the header |
| `?` | anywhere | help (key list) |
| `escape` | main screen | move focus to the sidebar (then digits navigate again) |
| `escape` | job view, caption editor, dialogs | back / cancel |
| `tab` / `shift+tab` | anywhere | move focus |
| `enter` | tables, lists, inputs | open the row / pick the item / submit |
| `q` | main screen | quit |
| `ctrl+p` | anywhere | Textual command palette (theme, quit, screenshot) |
| `d` `o` `s` `e` `c` `x` | job view | download, open in player, storyboard, edit captions, cancel, delete from server |

The mouse works everywhere: click sidebar items, buttons, table rows and column headers; scroll with the wheel.

## Screens

### 1. Home

Server health from `GET /ready` (API, database, Redis) and `GET /health` (version); quota bars from
`GET /v1/account` (render seconds used this billing period, running jobs vs the plan's concurrency limit, period
dates); jobs-per-day sparkline for the last 14 days from `GET /v1/analytics`; the 8 most recent jobs with colored
status chips. Enter on a job opens the live job view. A server without `/v1/account` (older than 0.3.3) shows
"quota unavailable" and everything else still works.

### 2. Create video

Type a topic or pick an example topic (Enter or click copies it into the field). The template list shows each
template's caption font size and a color swatch of its caption style; the template recommended by
`GET /v1/recommendations` has a ★ and its confidence, and is selected by default. `auto` lets the server pick the
recommendation at creation time. **Voice and speed**: the voice list comes from `GET /v1/voices` (name,
language, gender); pick one and press **▶ Preview voice** to download its short sample WAV
(`GET /v1/voices/{id}/preview`, saved under `<download dir>/voice-previews/`) and play it. Leave the voice on
**Server default voice** to keep the server's voice. Type a speed from 0.7 to 1.3 (1.0 = natural pace), or leave
it blank for the template's pace; any other value is refused before anything is sent. On a server that narrates
with espeak the list is disabled. **Captions**: burned-in captions are always on. Leave the style on
**Template captions** to keep the template's own captions, or pick a style from `GET /v1/caption-styles` (its
description shows below). The font list holds your uploaded fonts (`GET /v1/caption-fonts`); it is disabled when
you have none. **Visuals**: the third list in the same row picks **AI images** (paid) or **Free stock** from
`GET /v1/visuals`; the line below it shows the choice's cost note. Leave it on **Server default visuals** to keep the
server's default (AI images on a server set up for them). Enter in the topic field or **Render video** submits `POST /v1/jobs` and opens the live job view.

### 3. Live job view

- Stage timeline: Script → Visuals → Narration → Captions → Render, with ✔ for done stages, a spinner on the active
  one, ✘ on a failed or cancelled one.
- Progress bar, elapsed time, ETA (from progress so far), current detail line, and a log of every stage change.
- When the job succeeds: title, resolution, duration, scenes/captions, size, and these actions:

| Button / key | Action |
|---|---|
| Download / `d` | downloads `output.mp4`, `captions.srt`, `timeline.json` to `VS_DOWNLOAD_DIR/<id>-<topic>/` and shows the paths and a caption preview |
| Open in player / `o` | downloads if needed, then `open` (macOS) or `xdg-open` (Linux) |
| Storyboard / `s` | scene/caption timeline strip, audio waveform, half-block thumbnails of scene midpoints, and `contact_sheet.png` (needs `ffmpeg`) |
| Export square / landscape | `POST /v1/jobs/{id}/exports`, then follows the new job |
| Edit captions / `e` | opens the caption editor |
| I downloaded it → delete from server / `x` | purge with confirmation (below) |
| Cancel job / `c` | `POST /v1/jobs/{id}/cancel` while the job is queued or running |

**Delete from server (purge).** A dialog explains what is deleted and says whether you downloaded the job in this
session (a warning if not). The **Delete from server** button stays disabled until you type `delete`. Only then
does the app call `POST /v1/jobs/{id}/purge`. Afterwards the job view shows when the files were deleted and hides
the file actions (the server answers 410 for them).

**Caption editor.** A table of all captions with start times. Select a row, change the text in the field, press
Enter (✎ marks edited rows; setting the original text back removes the edit). **Render edited video** sends
`POST /v1/jobs/{id}/edits` with only the changed captions and follows the new job.

### 4. Library

All your jobs (`GET /v1/jobs`, 50 per page, **Load more** pages back with `before`). Filter by text (topic words,
id prefix, or exact template id) and by status. Click a column header to sort by it; click again to reverse.
Enter or click opens a job.

### 5. Batches

Name, template and one topic per line → **Create batch** (`POST /v1/batches`). The aggregate progress bar, status
counts and a per-job table update live until every job is finished. Paste a batch id into the field and press
Enter to watch an existing batch. Enter on a row opens that job.

### 6. A/B experiments

Create an experiment from a topic and 2-4 templates (`POST /v1/experiments`), or open one by id. Record
observations per variant (impressions, views, watch seconds, likes). Results show per-variant view-rate bars,
average watch time, and the verdict: the winner with `z` and `p` when significant, otherwise the server's reason.

### 7. Analytics

KPIs for 7, 30 or 90 days (jobs, success rate, rendered seconds, median and p95 turnaround, retries, edits, batch
jobs), bar charts of jobs and rendered seconds per template, and a jobs-per-day column chart with succeeded/failed
totals.

### 8. Templates

A card per template: description, a caption sample in the template's colors, font size, stroke, vertical
position. The recommended template has a ★ and a yellow border.

### 9. Account & settings

Shows the server, the API key masked (`vs_ab…wxyz`), account name, plan and config file path. Change the URL
(**Local** = `http://localhost:8080`, **Production** = `https://studio.medicalrxlab.com`) and/or paste a new key,
then **Save & test**: the app calls `/health` and `GET /v1/jobs` with the new values and saves them only if both
work (so it also works against servers older than `/v1/account`). An empty key field keeps the saved key. **Log out** (with confirmation) removes the key from the config file
and keeps the URL.

### 10. Doctor (section 9 in the sidebar)

Runs and shows a PASS/FAIL table: logged in, API reachable (`/health`), clock skew against the server's `Date`
header (fails beyond 30 s, which breaks signed download links), dependencies (`/ready`), API key accepted
(`/v1/account`), median API latency over 5 requests (fails above 1 s), `ffprobe` and `ffmpeg` on PATH.

## Errors

No action shows a traceback. Failures appear as a red notification with one plain sentence:

| Case | Message starts with |
|---|---|
| bad or revoked key | `Not authorized (401): … Check the API key on the Account screen.` (header shows `unauthorized`) |
| job or batch not yours / missing | `Not found (404): …` |
| action not possible in the job's state | `Conflict (409): …` |
| files already purged | `Gone (410): … The files were already deleted from the server.` |
| rate limit or quota | `Too many requests (429): … Retry in N s.` (N from `Retry-After`; batch refusals send none) |
| plan concurrency limit (single video, edit, export) | `Too many requests (429): concurrency limit reached. Your plan's limit of videos are already queued or rendering; wait for one to finish or cancel one. A batch queues more. Retry in 30 s.` |
| server error / DB down | `Server error (503): … Try again shortly.` |
| server unreachable | `Cannot reach the server: … Is it running, and is the URL right?` (header shows `down`) |
| timeout | `The server did not answer in time (timeout).` |

## Examples

Make a video and keep it locally, then free the server space:

1. `video-studio`, press `2`.
2. Type `How tides are created by the moon`, press Enter.
3. Watch the stages. When it says `succeeded`, press `d` (download), then `o` to watch it.
4. Press `x`, type `delete`, click **Delete from server**.

Switch to production: press `8`, click **Production**, paste your production key, **Save & test**.

Check a broken setup: press `9`; every FAIL row says what is wrong.

Replace a leaked or old API key (docs/API.md, "API keys"): `rotate` makes a new key, saves it to the CLI config, then
revokes the old one. `revoke` asks you to type `revoke` unless you pass `--yes`.

```bash
video-studio keys list
video-studio keys rotate
video-studio keys revoke 3f2c0a5e-0000-0000-0000-000000000000
```

Choose the scene transition, or turn the film effects off (`video-studio transitions` lists the names):

```bash
video-studio make "How tides work" --transition film-burn
video-studio make "How tides work" --transition slideup --no-effects
```

`--transition auto` (the default) uses the template's own; `none` gives hard cuts. In the app (`video-studio`),
the Create screen has the same two controls under the template list.

Narrate your own script instead of a written one (the topic is the title):

```bash
video-studio make "How tides work" --script-file tides.txt --open
```

The file may use script markup (docs/API.md, "Script markup"): a blank line starts a new scene with its own
visual, `[a note]` steers that scene's visual and is never spoken, `<break 1s>` (or `0.5s`, `500ms`; at most 5 s)
adds a pause. A malformed file is refused before the job is queued, with the scene that is wrong:

```text
[ocean waves at sunset] The moon pulls on the ocean.

[earth from space] As Earth turns, coasts pass through the bulge. <break 1s> Then the water drops away.
```

Pick the visuals: `ai` (paid AI images and clips) or `stock` (free Pexels/Pixabay footage, no paid media call).
Without `--visuals` the server's default applies (`ai` on a server set up for AI visuals). `--visuals` also works on
`batch` and the server-side `render`. `make` prints the visuals the job used and any warning (an `ai` job on a server
without AI falls back to stock):

```bash
video-studio visuals                                 # the choices, the default and what each costs here
video-studio make "How bees make honey" --visuals stock
video-studio batch topics.txt --visuals stock
```

Pick a narration voice and speed (`--voice` and `--speed` also work on `batch` and the server-side `render`):

```bash
video-studio voices                                  # installed voices: id, name, language, gender
video-studio voices --preview bf_emma --play         # save voice-bf_emma.wav and play it (macOS)
video-studio make "How tides work" --voice bf_emma --speed 1.2 --open
```

`--speed` must be 0.7-1.3. An unknown voice, or any voice on an espeak server, is refused with the reason.
Without `--voice` a job narrates with its template's voice (`vintage-film`: `bm_george`, `calm`: `af_nicole`, … —
see `GET /v1/templates`) when the server has it installed, else the server's voice.

Narrate with your own recording instead of TTS (`.wav`, `.mp3` or `.m4a`; up to the plan's video length):

```bash
video-studio make "How tides work" --voiceover take2.mp3 --template cinematic --open
```

The file is uploaded first (chunked, resumable), then the job transcribes it with Whisper: captions are its words
at their spoken times and each sentence is one scene. `--voiceover` cannot be combined with `--script-file`,
`--voice` or `--speed` (the server answers `422`). See docs/API.md, "Voiceovers".

Pick a caption style and your own font (burned-in captions stay on; without `--caption-style` the template's
captions are used):

```bash
video-studio caption-styles                           # id, name, animation, position, box, emoji
video-studio caption-styles --preview neon            # save caption-style-neon.png
video-studio fonts upload Inter-Bold.ttf --license "SIL OFL 1.1"   # prints the font id
video-studio fonts list
video-studio make "How tides work" --caption-style neon --caption-font <font id> --open
video-studio make "Save money fast" --caption-style highlight --caption-emoji   # icons on key words
video-studio fonts delete <font id>
video-studio render "How tides work" --out job1 --caption-style bounce --caption-font-file Inter-Bold.ttf  # server-side
```

`--caption-emoji`/`--no-caption-emoji` need `--caption-style`. Fonts must be `.ttf` or `.otf`, at most 5 MiB by
default, and `--license` (your statement that you may use the font) is required.

Channel profiles ([CHANNELS.md](CHANNELS.md)) hold a channel's niche, voice, style, cadence and limits. Jobs
made with `channel_id` (API) take their defaults from the profile's current version:

```bash
video-studio channels create operator-daily --name "OPERATOR DAILY" --config operator-daily.json
video-studio pilot --channel-config docs/pilots/operator-daily/operator-daily.json \
  --brief docs/pilots/operator-daily/ep001-invoice-renamer.json --out pilot1   # server-side; verified package, docs/PILOTS.md
video-studio pilot-register --tenant <id> --channel operator-daily --package pilot1  # job + publication awaiting review
video-studio channels list                                    # id, slug, version, channel, credential
video-studio channels show <profile id>                       # current config as JSON
video-studio channels edit <profile id> --config operator-daily.json --youtube-channel-id UC...   # new version
video-studio channels version <profile id> 2                  # an older config version, as jobs made from it saw it
video-studio channels credential set <profile id> --from-youtube-login   # or --file token.json (never a flag value)
video-studio channels credential remove <profile id>         # asks you to type 'delete'; --yes skips the question
```

Publications ([PUBLICATIONS.md](PUBLICATIONS.md)) take a finished job to YouTube only after you approve the exact
video and metadata version:

```bash
video-studio publications create <job id> --next-slot   # draft at the channel's next cadence slot
video-studio publications submit <id>                    # awaiting review
video-studio publications approve <id>                   # prints title, version, sha256; asks you to type 'approve'
video-studio publications list --state approved
video-studio publications cancel <id>
```

Caption your own talking-head video (no full-screen app needed):

```bash
video-studio caption talk.mp4 --style highlight --open          # upload, live stages, download, storyboard
video-studio caption talk.mov --hook "3 things nobody tells you" --silence-ms 600
video-studio caption talk.mov --silence-pace extra_fast   # natural | fast | extra_fast
video-studio caption talk.webm --local --no-zoom                 # in-process, no API (needs ffmpeg + the asr extra)
```

The upload is chunked and resumes after a dropped connection. Styles: any id from `video-studio caption-styles`
(`pop`, `highlight`, `sweep`, `emoji`, `boxed`, `classic`, `neon`, `typewriter`, `underline`, `minimal`,
`headline`, `bounce`, `fire`, `soft-fade`). `--keep-silences`, `--keep-fillers`, `--no-zoom` and `--no-hook` turn the
automatic edits off. The live view shows the upload stages: Upload, Transcribe, Cut, Captions, Render.

Publish a finished video to YouTube (connect once with `video-studio youtube login`):

```bash
video-studio publish JOB_ID                                   # title, description and tags from metadata.json
video-studio publish JOB_ID --privacy unlisted --title "My own title" --tag bread --tag baking
```

By default the upload uses the job's `metadata.json` (docs/API.md, `GET /v1/jobs/{job_id}/files`): its title, its
description with the hashtags on a last line, and the hashtags (without `#`) as tags. `--title`, `--description`
and `--tag` each replace their part. A job finished before `metadata.json` existed uses its title and topic, as
before. The video's `cover.jpg` is not uploaded as a thumbnail: YouTube does not take custom thumbnails for Shorts
through the API; download it from the job's files to use it elsewhere.

Each successful upload appends one line to `~/.config/video-studio/publications.jsonl` (mode 600): job id, YouTube
video id, kind, privacy, URL and UTC upload time. Use it to find the video again; it is a local log, not the
publication record the server will keep.

How an upload fails (`youtube.PublishError`; `kind`, `retryable`, `outcome_unknown`):

| Situation | Behaviour |
|---|---|
| Dropped connection, timeout, HTTP 429/500/502/503/504, 403 `rateLimitExceeded` | Up to 5 retries with backoff, in the same resumable session: the client asks YouTube how many bytes it holds and continues, so no second video is created |
| 403 `quotaExceeded` / `dailyLimitExceeded` / `uploadLimitExceeded` | Stops at once; `kind=quota`, retryable after the quota resets |
| 401, or the token cannot be refreshed | Stops; `kind=auth`; run `video-studio youtube login` |
| Any other 4xx | Stops; `kind=rejected`; not retryable |
| A bug (`TypeError`, `KeyError`, ...) | Not caught and not retried |
| Retries used up after the session opened, or YouTube answered without an id | `outcome_unknown=True`: YouTube may already have the video. Check the channel before you run `publish` again |

The resumable session lives only in the uploading process. If that process is killed, the next `publish` starts
a new session and a new video. Persisting the session URI (`upload(on_session=...)` reports it; store it as a
secret) and reconciling it after a restart is the job of the server-side publication records.

Make a bar chart video from your own numbers (UPS-682, slice 1). Put the numbers in a CSV file with a header row and
one label,number row per bar. The chart agent words the labels with Haiku 5.5 through OpenRouter
(`VS_OPENROUTER_API_KEY`); the numbers in the video are always the numbers in your file. It makes a 9:16 MP4 of
3 seconds. Only bar charts and whole, zero or positive numbers are supported for now, and the video needs the chart
browser (run `pnpm install` in `web/` once).

```bash
video-studio chart "bar chart of monthly sales" --data sales.csv --out chart.mp4
```

## Character explainer animation (`anim`)

Local stage commands for the character-explainer pipeline ([pipeline README](animation-studio/pipeline/README.md)). Each stage reads upstream files from `--job-dir DIR` and writes its own schema-validated artifact there:

```bash
DIR=./out/flush/anim
video-studio anim brief    --job-dir "$DIR" --topic "How a toilet flushes"
video-studio anim research --job-dir "$DIR"
video-studio anim cast     --job-dir "$DIR"
video-studio anim script   --job-dir "$DIR"
video-studio anim shotplan --job-dir "$DIR" --canvas 1920x1080 --fps 24
video-studio anim voice    --job-dir "$DIR" --provider espeak --budget-usd 0 --json
video-studio anim timing   --job-dir "$DIR" --fps 24 --aligner auto --json
video-studio anim bind     --job-dir "$DIR" --json
video-studio anim validate --job-dir "$DIR" --json
```

- `voice` writes `voice/voice.json` and one mono 16-bit PCM WAV per line using the existing TTS adapters (`espeak`, `kokoro`, `deepgram`, `fish_audio`), enforces a distinct `voice_profile_id` per character, caches unchanged lines, and checks `--budget-usd` before any paid call. Note: distinctness is enforced by `voice_profile_id`; offline eSpeak NG variants (`+f1..+f5`, `+m1..+m5`, `+whisper`, `+croak`) share one formant synthesizer and may sound alike, so use Kokoro, Deepgram, or Fish Audio for audibly distinct production voices.
- `timing` measures every WAV on disk, aligns words via `video_studio.align.WhisperAligner` (`--aligner whisper`, measured word timestamps) or `--aligner envelope` (**line-level measured, word-level estimated**: WAV duration and audible span are measured from PCM while word and viseme positions inside each line are distributed proportionally by character weight), derives word-time Rhubarb-alphabet mouth shapes (`A`–`H`, `X`) without calling Rhubarb Lip Sync, and rewrites every shot, dialogue, action, and sound frame into `timing.json` and `episode.timed.json` so no model-written frame survives. `--json` reports which aligner ran (`"whisper"` or `"envelope"`).
- `bind` verifies rig/background manifests, SVG/image hashes, approval records (`rights.human_checked`), `timing.json` frame parity, and viseme anchors on disk, then writes `episode.json` with `audio_ref` and `viseme_ref` on every line.
- `validate` checks schema, cross-references, distinct voices, rig/background files and hashes on disk, required `timing.json` whenever dialogue exists (so hand-written frames cannot bypass timing), `audio_ref` SHA-256 hashes against `voice/voice.json`, `viseme_ref` anchors, and headless renderer drawability (`shot.build_shot_plan`), writes `validation.json`, and exits non-zero on any missing rig, missing timing, shot gap, or unknown/unsupported action.

## Testing

- `tests/test_menu_app.py` drives every screen with Textual's Pilot against an in-memory fake client
  (`tests/fake_studio.py`); `tests/test_menu_logic.py` covers errors, charts, filtering and the doctor checks.
  Both run offline.
- `scripts/cli_tour.py` drives the app headlessly against a real server, saves the screenshots, and checks the
  core flow (create from the menu → succeeded → download → 1080×1920 with audio → purge → files answer 410):

```bash
uv run python scripts/cli_tour.py --url http://localhost:8080 --key-file KEYFILE \
    --with-batch --with-experiment --out docs/cli/screenshots
```

## Generate stills with OpenRouter Images

Set the media mode on the Studio worker. The same setting applies to the standard and Director pipelines.

```bash
export VS_MEDIA_PROVIDER=openrouter_image
export VS_OPENROUTER_IMAGE_MAX_USD_PER_JOB=0.10
export VS_OPENROUTER_IMAGE_MAX_USD_PER_IMAGE=0.009
video-studio make "What the tide leaves behind" --visuals ai
```

Provide `VS_OPENROUTER_API_KEY` through the worker's secret configuration. The default model is
`black-forest-labs/flux-3-image-klein` at 1K. Studio checks the current endpoint price before admitting a paid
request. To use another fixed-price 1K image model, set `VS_OPENROUTER_IMAGE_MODEL` and its per-image limit.
Studio's explicit AI mode stops if the provider or budget is unavailable. An explicit `--visuals stock`
requests free stock. Director uses its configured AI shot count and total production budget as additional limits.

For a local cut, use the same provider with stable shot IDs and an optional local picture of a character or set:

```python
import os
from pathlib import Path
from video_studio.providers.openrouter_images import OpenRouterImageProvider

images = OpenRouterImageProvider(os.environ["VS_OPENROUTER_API_KEY"], max_job_usd="0.10")
shot = images.draw(
    "The brass bell hangs above the stove. Indigo ink, soft window light.",
    shot_id="bell-01", work_dir=Path("episode/images"), canvas=(1920, 1080),
    seed=42, references=(Path("kitchen-reference.png"),),
)
print(shot.path, shot.cost_usd, shot.dispatch_id, shot.generation_id)
```

The work directory contains the PNGs and `openrouter-image-receipts.json`. Each dispatch reserves its price
before the POST. The ledger records the actual USD charge, provider usage, returned IDs, timestamps and file
checksum. A repeated request with the same shot ID, inputs and reference bytes reuses its checked image.
An interrupted request keeps its reservation. Inspect the ledger and the account's activity before resuming a
shot with an unknown charge. The service can omit its generation ID. The local dispatch ID remains available.
Studio stores legacy job receipts in `media/` and Director receipts in `director/candidates/`.

[OpenRouter Images API](https://openrouter.ai/docs/guides/overview/multimodal/image-generation)

## Style bible commands (`video-studio style-bible`)

Manage per-tenant, versioned style bible documents (`/v1/style-bibles`). Every command calls the HTTP API,
supports `--json` (single JSON document on stdout), never prompts when `--yes` or non-TTY, and exits
non-zero on error.

```bash
video-studio style-bible create "Night Desk" --style pixel_art --activate --json
video-studio style-bible list --json
video-studio style-bible show "Night Desk" --version 1 --json
video-studio style-bible edit "Night Desk" --set narrator_max_words=6 --json
video-studio style-bible use "Night Desk" --json
video-studio style-bible delete "Night Desk" --yes --json
```

## Film director commands (`video-studio film`)

Drive the full no-voiceover animated film workflow, 23-style catalog, side-by-side style comparison,
and cinematic shot reference-frame gates over the HTTP API (see [FILM_WORKFLOW.md](FILM_WORKFLOW.md)).
Every command supports `--json`, never prompts in non-TTY mode, and returns non-zero on error.

```bash
video-studio film styles --json
video-studio film style-test pixel_art paper_cutout ink_wash chalkboard neon_line_art --wait --json
video-studio film ideas --reference channel.png --topic "habits" --wait --json
video-studio film plan "A runner builds a 30-day streak" --style ink_wash --wait --json
video-studio film list --json
video-studio film show <FILM_ID> --json
video-studio film revise <FILM_ID> "Faster montage in the middle" --wait --json
video-studio film approve <FILM_ID> --json
video-studio film render <FILM_ID> --wait --json
video-studio film render <FILM_ID> --skip-frame-gate --wait --json
video-studio film fix <FILM_ID> "Make the title card punchier" --wait --json
video-studio film export <FILM_ID> --wait --json
video-studio film thumbnails <FILM_ID> --wait --json
video-studio film titles <FILM_ID> --wait --json
video-studio film shot preview --film <FILM_ID> --shot-id s1 --wait --json
video-studio film shot show <GATE_ID> --json
video-studio film shot approve <GATE_ID> --json
video-studio film shot reject <GATE_ID> --notes "Too dark" --json
video-studio film shot render <GATE_ID> --wait --json
```

## Media tools

Run single-purpose media operations (`video-trim`, `clip-merge`, `speed-ramp`, `frame-extract`, `extract-audio`, `audio-separate`, `color-correct`, `video-diff`) through the API or locally in-process with `--local`. This `src/video_studio/tools/` media-processing registry is distinct from `src/video_studio/agent/tools.py` (the conversational LLM agent's tool catalog). See [docs/TOOLS.md](TOOLS.md) for the full catalog.

```bash
video-studio tools list --json
video-studio tools show video-trim --json
video-studio tools run video-trim --in clip.mp4 --param start_s=1 --param duration_s=5 -o trimmed.mp4 --wait --json
video-studio tools run extract-audio --in clip.mp4 --param format=wav --local -o out.wav --json
video-studio tools run clip-merge --in a.mp4 --in b.mp4 --param crossfade_s=0.5 --local -o merged.mp4 --json
```

`--in` accepts local files (uploaded automatically in remote mode), upload UUIDs, tenant asset names, or public `https://` URLs, and may be repeated with or without explicit `KEY=` prefixes (`--in video_a=a.mp4 --in video_b=b.mp4`). `--param KEY=VALUE` parses JSON literals (numbers, booleans, arrays) with string fallback; `--params` accepts a JSON object or `@file.json`. All `tools` subcommands support `--json` for single-document stdout output and exit non-zero on error.

## 3D modeling and shots (`model3d`)

Generate 3D models from Sculta-Pipe text (using the external GPL-3.0 Sculta engine on the server, instead of Blender) and render deterministic Three.js camera shots through the sandboxed headless-Chromium renderer. Every subcommand calls the authenticated HTTP API (`/v1/model3d/*`), supports `--json` for single-document machine output, never prompts when `--yes` or non-TTY, and exits non-zero on error. See [docs/3D.md](3D.md).

```bash
video-studio model3d status --json
video-studio model3d eval flange.pipe --out flange.glb --render flange.png --draw flange.svg --json
video-studio model3d shot flange.glb --move turntable --lighting studio --seconds 6 -o shot.mp4 --json
```

- `model3d status [--json]`: checks server availability for external Sculta and headless Chromium.
- `model3d eval <file.pipe|-> [--out x.glb] [--render x.png] [--draw x.svg] [--strict|--no-strict] [--critique] [--scene] [--view quad|front|back|right|left|top|iso] [--size 512] [--unit m|cm|mm|um|in|ft] [--timeout 30] [--yes] [--json]`: evaluates Sculta-Pipe source, saves requested artifacts atomically, and outputs parsed `inspect` and `lint` JSON.
- `model3d shot <file.glb> [--move turntable|dolly|orbit|reveal] [--lighting studio|dramatic|warm|cool|flat] [--seconds 6] [--width 1080] [--height 1080] [--fps 30] [--background #0f141e] -o shot.mp4 [--yes] [--json]`: renders a deterministic H.264 MP4 camera shot with PBR materials from the GLB. The shot is square (1:1) and silent, with no captions or audio; see [3D output scope](3D.md#output-scope-of-3d-shots).

## Translate captions and manage glossaries (`translate`)

Translate a finished video's captions into 26 languages including Latin, Cyrillic, Greek, CJK (`zh`, `ja`, `ko`), and
RTL (`ar`, `he`, `fa`, `ur`) with bundled OFL Noto fonts, per-video summary + terminology extraction, two-pass
faithful-then-expressive polish, and timing length-fitting.

```bash
video-studio translate languages --json
video-studio translate job <job_id> --lang ja --two-pass --summarize --length-fit --json
video-studio translate glossary list --json
video-studio translate glossary add --src "Kubernetes" --tgt "Kubernetes" --note "Keep untranslated" --json
video-studio translate glossary set glossary.json --channel <channel_id> --yes --json
video-studio translate glossary remove "Kubernetes" --yes --json
```

All commands call the HTTP API (`GET /v1/localize/languages`, `POST /v1/jobs/{id}/translations`, `/v1/glossaries`) and
emit a single JSON document on stdout when `--json` is passed.

## Validate, optimize, and export subtitles (`subtitles`)

Validate subtitles against Netflix-style quality rules (max chars/line, max 2 lines, min/max duration, CPS reading
speed, no orphan words, no overlaps), run sentence/meaning splitting and balanced reflow, and export SRT, VTT, or ASS.

```bash
video-studio subtitles validate <job_id> --strict --json
video-studio subtitles validate --file captions.srt --lang ja --json
video-studio subtitles export <job_id> --format ass --reflow --out captions.ass --json
video-studio subtitles optimize <job_id> --llm-split --format srt --out optimized.srt --json
```

## Dub videos into target languages (`dub`)

Synthesize per-segment target-language TTS, fit segment durations via pitch-preserving `atempo` (with LLM re-phrasing
when over budget), preserve background audio via Demucs stem separation (when installed) or sidechain ducking, and mux a
dubbed MP4 plus an isolated `dub_track.wav`. Optional `--voice-match` requires an explicit speaker consent attestation.

```bash
video-studio dub languages --json
video-studio dub create <job_id> --lang es --background auto --wait --json
video-studio dub create <job_id> --lang fr --voice-match \
  --consent-speaker "Jane Doe" --consent-rights-holder "Jane Doe" \
  --consent-statement "I grant permission to match my voice for French dubbing" --json
video-studio dub status <dub_job_id> --wait --json
```
## Stream live job events

`video-studio jobs events <job_id>` opens the server's Server-Sent Events stream (`GET /v1/jobs/{id}/events`) and
follows stage, progress, and terminal transitions without polling.

```bash
video-studio jobs events <job_id>                             # live stage/progress line
video-studio jobs events <job_id> --json                      # NDJSON: one JSON event object per line on stdout
video-studio jobs events <job_id> --from-event-id 1700-0      # resume via Last-Event-ID
video-studio jobs events <job_id> --json --from-event-id 1700-0 | jq -c '{stage,progress,status}'
```

- **Human mode** shows a single live-updating line with status icon, job ID prefix, status, current stage, progress
  percentage, elapsed time, and stage detail or failure reason.
- **`--json` mode** writes NDJSON (one compact JSON object per line, flushed immediately) to stdout and sends all
  errors to stderr, skipping SSE `: heartbeat` comments. Successful HTTP requests do not write access logs to stderr.
- **`--from-event-id ID`** sends the `Last-Event-ID` header so the server replays missed events from its bounded Redis
  stream before switching to live updates.

### Exit codes (`video-studio jobs events`)

| Exit code | Meaning |
|---|---|
| `0` | Job reached `succeeded` |
| `1` | Job reached `failed`, the stream ended before a terminal state, or an HTTP/transport error occurred |
| `10` | Job reached `cancelled` |
| `130` | Interrupted by user (`Ctrl-C`) |

### SSE-preferred waiting on `make` and `export`

`video-studio make --wait` and `video-studio export --wait` (the default; pass `--no-wait` to return immediately after
queueing) prefer `GET /v1/jobs/{id}/events` when the server supports it and automatically fall back to polling
`GET /v1/jobs/{id}` when the endpoint is unavailable (`404`, `405`, `406`, `501`, `502`, `503`, `504`) or if the stream
closes before the job finishes.

## Dead-letter queue (`dlq`)

Jobs that exhaust `max_attempts()` due to repeated worker crashes/OOM kills are marked `quarantined: true` instead of
being retried indefinitely. Inspect and replay them through the tenant-scoped HTTP API:

```bash
video-studio dlq list [--limit N] [--before ISO] [--json]
video-studio dlq show <job_id> [--json]               # alias: `dlq inspect`
video-studio dlq requeue <job_id> [--reason TEXT] [--yes] [--json]
```

- Every subcommand talks to the HTTP API (`GET /v1/jobs/dead-letter`, `GET /v1/jobs/dead-letter/{job_id}`,
  `POST /v1/jobs/{job_id}/requeue`) with your tenant API key (cross-tenant IDs answer `404`).
- `--json` emits one compact JSON document on stdout and nothing else; errors go to stderr with a non-zero exit code.
- `dlq requeue` never prompts when `--yes`, `--json`, or a non-TTY stdin is used.


