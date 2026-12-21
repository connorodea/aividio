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

## Agent harness, global flags, and exit codes

Every CLI command supports machine-friendly flags so AI agents and scripts can drive the entire video pipeline without
interactive prompts or ANSI formatting. Global flags work both before and after any subcommand:

| Flag | Effect |
|---|---|
| `--format <table\|json\|jsonl>` | Output format: `table` (default human tables), `json` (exactly one JSON document on stdout), or `jsonl` (newline-delimited JSON objects for lists and live streams such as `watch`, `make`, `ask`, and `agent events`). |
| `--json` | Alias for `--format json` (one valid JSON document on stdout; no tables, spinners, or ANSI codes). |
| `--no-input` | Never prompt interactively; fail with exit code `2` instead. Automatically active when stdin is not a TTY. Bare `video-studio` without a TTY prints help instead of opening the TUI menu. |
| `--url URL` | Override `VS_API_URL` and the saved config URL. |
| `--api-key KEY` | Override `VS_API_KEY` and the saved config API key. |
| `--idempotency-key KEY` | Pass `Idempotency-Key: KEY` on POST-creating commands (`make`, `batch`, `export`, `drafts create/render`, `channels create`, `publications create`, `experiment create`, `keys create`, etc.). |
| `--timeout SECONDS` | Set the HTTP client request timeout in seconds (default `30`). Works before or after any subcommand; for subcommands with their own wait/deadline `--timeout` (`ask`, `studio`, `publish-adapter`, `creative remote`, `desktop proxy`), pass the HTTP request timeout before the subcommand. |
| `--wait` / `--no-wait` | Supported on `make`, `batch`, and `export` (default `--wait`). `--no-wait` returns immediately after queuing; combined with `--json`, emits the job/batch JSON right away. |
| `--quiet` | Suppress tables and progress chatter; print minimal IDs where applicable. |
| `--no-color` | Disable ANSI colors (same as `NO_COLOR=1`; also disabled automatically when not attached to a TTY). |
| `--llms`, `--llms-full` | Print the machine-readable Markdown command manifest (compact table with `--llms`, full reference with `--llms-full`; pass a group name like `video-studio studio --llms` to scope to one group). |

When `--no-input`, `--json`, or `--format json|jsonl` is set (or stdin is not a TTY), free-text routing to `ask` is disabled so mistyped
subcommands are never hijacked: they exit `2` with a `Did you mean` hint.

### Structured errors (`--format json` / `--json`)

When `--format json`, `--json`, or `--format jsonl` is active, errors are written as one JSON object to `stderr` (with nothing written to `stdout`). Top-level fields include `code`, `message`, `retryable`, `category`, `exitCode` (mapped from the semantic exit code table), `status`, and `request_id`, alongside the backward-compatible nested `error` envelope:

```json
{
  "code": "not_found",
  "message": "HTTP 404: job not found",
  "retryable": false,
  "category": "not_found",
  "exitCode": 4,
  "status": 404,
  "request_id": "req_123",
  "error": {
    "code": "not_found",
    "message": "HTTP 404: job not found",
    "status": 404,
    "retryable": false,
    "request_id": "req_123",
    "category": "not_found",
    "exitCode": 4
  }
}
```

In human mode (`--format table`), successes print `✓ ...` and failures print `✗ ...` to `stderr`.

### CLI layout, help, and interactive rails (screenshots as text)

#### Root help (`video-studio --help`)

Commands are organized into UPPERCASE sections with globally aligned descriptions, respecting `NO_COLOR=1` and non-TTY plain text:

```text
video-studio 0.6.0 — Create, edit, and publish videos from your terminal.

Usage: video-studio <command>

GET STARTED
  menu             Open the interactive full-screen app (the default with no command)
  login            Save API URL and key
  doctor           Check the API, its dependencies and local tools; exit 1 if any fails
  demo             Run a full end-to-end product check with PASS/FAIL results
  commands         List every CLI command with arguments, global flags, exit codes, and examples (--json or --markdown)
  version          Show CLI version (use --json for machine output)
  completion       Print shell completion script for bash, zsh or fish

CREATE
  make             Create a video, watch it render, download and preview it
  batch            Render one video per line of a text file, with a live table
  drafts           Script drafts: write or store a script, edit it, then render it
  ...

RENDER
  jobs             List recent jobs
  watch            Live progress for a job
  show             Download and preview a finished job
  ...
```

#### Group help (`video-studio keys --help`)

```text
video-studio keys — List, create, revoke or rotate this tenant's API keys

Usage: video-studio keys <command>

Commands:
  create  Create a key and print it once (not saved)
  list    Every key: id, created, active or revoked, and which one is in use
  revoke  Revoke a key by id; calls made with it fail at once
  rotate  Create a new key, save it to the CLI config, then revoke the old one

Global Options:
  --format <table|json|jsonl>  Output format (default: table)
  --json                       Alias for --format json
  --no-input                   Never prompt interactively; fail instead (auto on non-TTY)
  ...
```

#### Command help (`video-studio publish --help`)

```text
video-studio publish — Upload a finished video to YouTube (Short or regular video)

Usage: video-studio publish <job-id> [options]

Arguments:
  job-id

Options:
  --privacy <private|unlisted|public>  (default: private)
  --kind <auto|short|video>            (default: auto)
  --title <title>
  --description <description>
  --tag <tag>

Examples:
  video-studio publish <job-id> --privacy unlisted          # Upload as unlisted YouTube Short/video
  video-studio publish <job-id> --kind short --json         # Publish and emit JSON receipt

Global Options:
  --format <table|json|jsonl>  Output format (default: table)
  ...
```

#### Interactive rails (TTY only; never emitted under `--json`, `--format json|jsonl`, or `--no-input`)

Interactive prompts, confirmations, and live job progress render clack-style terminal rails:

```text
│
◆  API URL
│  https://api.example.com
◇  API URL
│  https://api.example.com
│
◇  API key
│  ••••••••
◇  Authorized at https://api.example.com
◇  Saved credentials
│  ~/.config/video-studio/config.json (mode 600)
└

✓ logged in to https://api.example.com — saved to ~/.config/video-studio/config.json (mode 600)
  Run `video-studio --help` to choose what to do next.
```

Radio selection state (before confirming):

```text
│
◆  How do you want to authenticate?
│  ● API key (Paste an existing Video Studio key)
│  ○ Browser sign-in
│  ↑/↓ to navigate • Enter: confirm
└
```

Live stage progress (`video-studio make` / `video-studio watch` on a TTY):

```text
│
●  Job 11111111 — How ocean tides work (running 50%)
│
◇  Research
◇  Script
◇  Visuals
⠋  Narration
│  narration: line 2/6
○  Timeline
○  Render
└
```

#### Streaming JSONL (`--format jsonl`)

```bash
video-studio watch <job-id> --format jsonl
video-studio jobs --format jsonl
video-studio agent events <conv-id> --format jsonl
```

#### LLM command manifest (`--llms` / `--llms-full`)

```bash
video-studio --llms             # Compact Markdown command table (all commands)
video-studio --llms-full        # Full Markdown reference with flags, exit codes, and examples
video-studio studio --llms      # Compact manifest scoped to the `studio` group
```

### Semantic exit codes

| Exit code | Meaning |
|---|---|
| `0` | OK — command succeeded |
| `1` | Generic / unclassified error |
| `2` | Usage error — invalid flags, mistyped command, or interactive prompt refused under `--no-input` |
| `3` | Auth error — HTTP `401` / `403`, or missing credentials |
| `4` | Not found — HTTP `404` |
| `5` | Conflict — HTTP `409` (state conflict or idempotency mismatch) |
| `6` | Rate limited — HTTP `429` (rate limit, concurrency limit, or quota) |
| `7` | Validation error — HTTP `422` |
| `8` | Server or network error — HTTP `5xx` (`server_error`) or HTTP connection/transport failure (`network_error`, `retryable: true`) |
| `9` | Timeout — HTTP request timeout (`timeout`, `retryable: true`) or job wait timeout |
| `130` | Interrupted — SIGINT / Ctrl-C |

### Version and shell completion

```bash
video-studio version                 # plain version string
video-studio version --json          # {"name":"video-studio","version":"...","python":"..."}
video-studio completion bash         # print bash completion script
video-studio completion zsh          # print zsh completion script
video-studio completion fish         # print fish completion script
```

Screenshots of every screen, recorded by `scripts/cli_tour.py` against a local server with real renders, are in
[`docs/cli/screenshots/`](cli/screenshots/) (`01-dashboard.svg` … `09-doctor.svg`, then the job view while
running, succeeded, with storyboard, the caption editor, the purge confirmation, after purge, and help). Open them
in a browser; some SVG rasterizers (e.g. `rsvg-convert`) collapse leading spaces and misplace chart columns.


## Declarative timeline renders (`renders`)

Drive the declarative multi-track render API (`/v1/renders`, see [RENDER_SPEC.md](RENDER_SPEC.md)) directly from the CLI or an agent. Every command supports `--json` (a single JSON document on stdout, nothing else) and returns a non-zero exit code on failure.

```bash
video-studio renders init --preset vertical [--with-fx] -o spec.json  # starter 9:16 RenderSpec (add --with-fx for v2 FX)
video-studio renders schema -o render-spec-v1.schema.json           # fetch GET /v1/schemas/render-spec/1
video-studio renders validate spec.json                             # POST /v1/renders/validate (exits 7 on invalid)
video-studio renders estimate spec.json                             # POST /v1/renders/estimate (duration, quota, cost)
video-studio renders create spec.json --idempotency-key r1 --wait --download out.mp4
video-studio renders show <render_id> [--wait] [--download out.mp4] # GET /v1/renders/{id}
video-studio renders frame <render_id> --t 1.5 -o frame.png         # GET /v1/renders/{id}/frame?t=1.5
```

- `renders validate <spec.json>` (or `-` for stdin) prints every schema, semantic, asset, and plan error with its RFC 6901 JSON pointer and exits **7** when `valid` is `false` (both with and without `--json`).
- `renders estimate <spec.json>` prints duration, frame count, live tenant quota impact, and provider cost breakdown.
- `renders create <spec.json>` enqueues a deterministic render job. Pass `--idempotency-key` for safe retries, `--wait` (with optional `--timeout SECONDS`) to poll until terminal status, and `--download PATH` (file or directory) to save the finished video. Exits non-zero if the render fails, is cancelled, or times out.
- `renders show <id>` prints render status, output metadata, result digest, and signed download links.
- `renders frame <id> --t SECONDS -o out.png` fetches a single-frame PNG preview at timestamp `t` (even while queued or running).
- `renders schema [-o file]` fetches the published Draft 2020-12 JSON Schema from the server.
- `renders init [--preset vertical|landscape|square] -o spec.json` writes a self-contained deterministic starter spec with visual, audio, caption, and text tracks plus a fade transition. Refuses to overwrite an existing file unless `--force` or `--yes` is passed.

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

### Headless / scripted `ask`

For scripts and AI agents, run one turn without interactive prompts:

```bash
video-studio ask --once "write a 30s script about ocean tides"
video-studio ask --once --json "make a 30s video about ocean tides"
video-studio ask --once --json --conversation <conv_id> "add karaoke captions"
video-studio ask --once --json --project-id <project_id> "tighten the intro"
video-studio ask --once --yes --json "delete my oldest draft"
```

- `--once` sends one message, follows the run until it finishes, and exits without asking for follow-up input. Non-TTY stdin implies `--once` automatically.
- `--json` implies `--once` and emits a single JSON document on stdout (`conversation_id`, `run_id`, `status`, `stop_reason`, `reply`, `asks`, `events`, `videos`) with nothing else on stdout; errors go to stderr and exit non-zero.
- When a run pauses for tool approval (`waiting`) in headless mode, pass `--yes`/`--approve` to approve or `--deny` to refuse without prompting. Without either flag, `ask` exits non-zero and prints the `video-studio agent answer ...` command (or `status: "waiting"` with `asks` in `--json` mode).

### Agent control suite (`video-studio agent`)

Every route in `agent_api.py`, `agent_cost_api.py`, `agent_memory_api.py`, and `agent_schedule_api.py` is available over HTTP under `video-studio agent`. Every subcommand supports `--json` (one JSON document on stdout), never prompts with `--yes` / `--json` / non-TTY, and exits non-zero on error.

For backward compatibility with earlier versions where `agent` was an alias for `ask`, if the first token after `video-studio agent` is not a known `agent` control-suite subcommand (or uses `ask`-only flags such as `--once` or `--conversation`), it routes directly to `ask` with the same flags (for example, `video-studio agent "write a script about tides"` or `video-studio agent --once --json "make a video"`).

```bash
video-studio agent status --json
video-studio agent tools --json
video-studio agent conversations list --limit 20 --json
video-studio agent conversations create --title "Tides series" --json
video-studio agent conversations show <conv_id> --json
video-studio agent send <conv_id> "make a video about tides" --no-wait --json
video-studio agent events <conv_id> --after 0 --limit 200 --json
video-studio agent runs list <conv_id> --json
video-studio agent runs show <conv_id> <run_id> --json
video-studio agent runs cancel <conv_id> <run_id> --json
video-studio agent interrupt <conv_id> <run_id> --json
video-studio agent steer <conv_id> <run_id> "use calm template instead" --json
video-studio agent answer <conv_id> <run_id> --approve --json
video-studio agent actions <conv_id> --run-id <run_id> --json
video-studio agent outcomes list <conv_id> --json
video-studio agent outcomes cancel <conv_id> <outcome_id> --json
video-studio agent trace <conv_id> --limit 10 --json
video-studio agent grants list <conv_id> --json
video-studio agent grants set <conv_id> cancel_job delete_draft --json
video-studio agent grants set <conv_id> --clear --json
video-studio agent tool-modes list <conv_id> --json
video-studio agent tool-modes set <conv_id> create_job=ask cancel_job=check_first --json
video-studio agent tool-modes set <conv_id> --clear --json
video-studio agent memory list --json
video-studio agent memory add "Keep videos under 30 seconds" --json
video-studio agent memory delete <note_id> --yes --json
video-studio agent schedules list --json
video-studio agent schedules show <schedule_id> --json
video-studio agent schedules create --name "Morning tides" --prompt "Make a tides video" --cron "0 9 * * 1-5" --time-zone America/Denver --json
video-studio agent schedules pause <schedule_id> --json
video-studio agent schedules resume <schedule_id> --json
video-studio agent schedules delete <schedule_id> --yes --json
video-studio agent schedules occurrences <schedule_id> --json
video-studio agent alerts list --unread --json
video-studio agent alerts read <alert_id> --json
video-studio agent costs --month 2026-12 --json
```

#### Agent API route coverage

| HTTP Route | CLI Command |
|---|---|
| `GET /v1/agent/status` | `video-studio agent status [--json]` |
| `POST /v1/agent/conversations` | `video-studio agent conversations create [--title TEXT] [--project-id ID] [--json]`, `video-studio ask` |
| `GET /v1/agent/conversations` | `video-studio agent conversations list [--limit N] [--json]` |
| `GET /v1/agent/conversations/{conversation_id}` | `video-studio agent conversations show ID [--json]`, `video-studio agent grants list ID`, `video-studio agent tool-modes list ID` |
| `POST /v1/agent/conversations/{conversation_id}/messages` | `video-studio ask [--once] [--json]`, `video-studio agent send ID TEXT... [--wait\|--no-wait] [--json]` |
| `GET /v1/agent/conversations/{conversation_id}/events` | `video-studio agent events ID [--after SEQ] [--limit N] [--json]` |
| `POST /v1/agent/conversations/{conversation_id}/runs/{run_id}/interrupt` | `video-studio agent interrupt CONV_ID RUN_ID [--json]`, `video-studio agent runs cancel CONV_ID RUN_ID [--json]` |
| `POST /v1/agent/conversations/{conversation_id}/runs/{run_id}/steer` | `video-studio agent steer CONV_ID RUN_ID TEXT... [--json]` |
| `POST /v1/agent/conversations/{conversation_id}/runs/{run_id}/answer` | `video-studio agent answer CONV_ID RUN_ID (--approve\|--deny) [--wait\|--no-wait] [--json]` |
| `GET /v1/agent/conversations/{conversation_id}/outcomes` | `video-studio agent outcomes list ID [--limit N] [--json]` |
| `POST /v1/agent/conversations/{conversation_id}/outcomes/{outcome_id}/cancel` | `video-studio agent outcomes cancel CONV_ID OUTCOME_ID [--json]` |
| `GET /v1/agent/conversations/{conversation_id}/runs` | `video-studio agent runs list ID [--limit N] [--json]`, `video-studio agent runs show CONV_ID RUN_ID [--json]` |
| `GET /v1/agent/conversations/{conversation_id}/actions` | `video-studio agent actions ID [--run-id RUN_ID] [--limit N] [--json]` |
| `PUT /v1/agent/conversations/{conversation_id}/grants` | `video-studio agent grants set ID [TOOL...] [--clear] [--json]` |
| `PUT /v1/agent/conversations/{conversation_id}/tool-modes` | `video-studio agent tool-modes set ID [TOOL=MODE...] [--clear] [--json]` |
| `GET /v1/agent/tools` | `video-studio agent tools [--conversation ID] [--json]` |
| `GET /v1/agent/costs` | `video-studio agent costs [--month YYYY-MM] [--json]` |
| `GET /v1/agent/conversations/{conversation_id}/trace` | `video-studio agent trace ID [--limit N] [--json]` |
| `GET /v1/agent/memory` | `video-studio agent memory list [--json]` |
| `POST /v1/agent/memory` | `video-studio agent memory add TEXT... [--json]` |
| `DELETE /v1/agent/memory/{note_id}` | `video-studio agent memory delete NOTE_ID [--yes] [--json]` |
| `POST /v1/agent/schedules` | `video-studio agent schedules create --name NAME --prompt PROMPT ... [--json]` |
| `GET /v1/agent/schedules` | `video-studio agent schedules list [--limit N] [--json]` |
| `GET /v1/agent/schedules/{schedule_id}` | `video-studio agent schedules show ID [--json]` |
| `POST /v1/agent/schedules/{schedule_id}/pause` | `video-studio agent schedules pause ID [--json]` |
| `POST /v1/agent/schedules/{schedule_id}/resume` | `video-studio agent schedules resume ID [--json]` |
| `POST /v1/agent/schedules/{schedule_id}/cancel` | `video-studio agent schedules delete ID [--yes] [--json]` (alias `cancel`) |
| `GET /v1/agent/schedules/{schedule_id}/occurrences` | `video-studio agent schedules occurrences ID [--limit N] [--json]` |
| `GET /v1/agent/alerts` | `video-studio agent alerts list [--unread] [--limit N] [--json]` |
| `POST /v1/agent/alerts/{alert_id}/read` | `video-studio agent alerts read ID [--json]` |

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
(**Local** = `http://localhost:8080`, **Production** = `https://studio.aividio.com`) and/or paste a new key,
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

Run single-purpose media operations across video (`video-trim`, `clip-merge`, `speed-ramp`, `frame-extract`, `color-correct`, `video-diff`, `bg-remove-video`, `video-mask`, `text-behind-subject`, `video-upscale`, `frame-interpolate`, `object-remove-video`, `talking-photo`), image (`social-resize`, `checkerboard`, `color-extract`, `coordinate-find`, `speech-bubble`, `image-board`, `bg-remove-image`, `bg-remove-product`, `depth-map`, `pose-map`, `bg-extend`, `object-remove`), and audio (`extract-audio`, `audio-separate`, `noise-remove`, `stem-split`, `vocal-remove`, `transcribe`, `tts`, `voice-convert`, `sfx-generate`, `beat-analyze`) through the API or locally in-process with `--local`. This `src/video_studio/tools/` media-processing registry is distinct from `src/video_studio/agent/tools.py` (the conversational LLM agent's tool catalog). See [docs/TOOLS.md](TOOLS.md) for the full catalog.

```bash
video-studio tools list --json
video-studio tools show video-trim --json
video-studio tools run video-trim --in clip.mp4 --param start_s=1 --param duration_s=5 -o trimmed.mp4 --wait --json
video-studio tools run extract-audio --in clip.mp4 --param format=wav --local -o out.wav --json
video-studio tools run clip-merge --in a.mp4 --in b.mp4 --param crossfade_s=0.5 --local -o merged.mp4 --json
video-studio tools run sfx-generate --param preset=whoosh --local -o whoosh.wav --json
video-studio tools run beat-analyze --in track.wav --local -o beats.json --json
```

`--in` accepts local files (uploaded automatically in remote mode), upload UUIDs, tenant asset names, or public `https://` URLs, and may be repeated with or without explicit `KEY=` prefixes (`--in video_a=a.mp4 --in video_b=b.mp4`); tools with no required media inputs (`checkerboard`, `tts`, `sfx-generate`) omit `--in`. `--param KEY=VALUE` parses JSON literals (numbers, booleans, arrays) with string fallback; `--params` accepts a JSON object or `@file.json`. Pass `--consent-who` / `--consent-scope` for consent-gated tools (`voice-convert`, `talking-photo`) and `--rights` for rights-gated tools (`object-remove`, `object-remove-video`). All `tools` subcommands support `--json` for single-document stdout output and exit non-zero on error.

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

## Studio commands (`video-studio studio`)

`video-studio studio` exposes the complete HTTP Studio editing API (`src/video_studio/studio_api.py` and
`src/video_studio/studio_workflow_api.py`, 34 routes). Every command calls the API through `Client`, supports
`--json` (one valid JSON document on stdout, nothing else), never prompts when `--yes` is set or stdin is not a TTY,
and exits non-zero on error.

```bash
video-studio studio media add interview.mp4 --name "Interview" --folder /calls --json
video-studio studio transcribe <project-id> --model base --wait --json
video-studio studio transcript show <project-id> --format json --json
video-studio studio edits apply <project-id> --delete-words 0:8 --remove-fillers --remove-silences --json
video-studio studio render start <project-id> --aspect 9:16 --caption-style pop --wait --download ./out --json
video-studio studio timeline export <project-id> --format otio --output edit.otio --json
```

### Studio API route coverage

| Route | CLI command |
|---|---|
| `POST /v1/studio/media` | `video-studio studio media add FILE [--name NAME] [--folder FOLDER]` (alias `upload`) |
| `POST /v1/studio/media/import` | `video-studio studio media import URL [--filename NAME] [--name NAME] [--folder FOLDER] [--wait]` |
| `POST /v1/studio/projects` | `video-studio studio projects create (--upload-id ID \| --job-id ID) [--name NAME] [--folder FOLDER]` |
| `GET /v1/studio/projects` | `video-studio studio projects list [--folder FOLDER] [--recursive] [--query Q] [--limit N] [--before ISO]` (also `studio media list`) |
| `GET /v1/studio/project-folders/{folder_id}` | `video-studio studio folders show FOLDER_ID [--cursor CURSOR] [--limit N]` |
| `GET /v1/studio/folders` | `video-studio studio folders list` |
| `GET /v1/studio/projects/{project_id}` | `video-studio studio projects show PROJECT_ID` |
| `POST /v1/studio/projects/{project_id}/compositions` | `video-studio studio compositions create PROJECT_ID --name NAME (--graph-json JSON \| --graph-file FILE \| --clip ASSET_ID[:mute]...) [--wait]` |
| `GET /v1/studio/projects/{project_id}/markers` | `video-studio studio markers list PROJECT_ID` (alias `show`) |
| `PUT /v1/studio/projects/{project_id}/markers` | `video-studio studio markers set PROJECT_ID (--markers-json JSON \| --file FILE)` (also `markers add`, `markers clear`) |
| `GET /v1/studio/projects/{project_id}/sources/{asset_id}` | `video-studio studio media source PROJECT_ID ASSET_ID` |
| `PATCH /v1/studio/projects/{project_id}` | `video-studio studio projects update PROJECT_ID [--name NAME] [--folder FOLDER]` |
| `DELETE /v1/studio/projects/{project_id}` | `video-studio studio projects delete PROJECT_ID [--yes]` |
| `POST /v1/studio/projects/{project_id}/transcribe` | `video-studio studio transcribe PROJECT_ID [--model MODEL] [--language LANG] [--reference-text TEXT \| --reference-file FILE] [--wait]` |
| `GET /v1/studio/projects/{project_id}/transcript` | `video-studio studio transcript show PROJECT_ID [--format json\|txt\|srt\|vtt] [--edited]` and `studio transcript export PROJECT_ID [--output FILE]` |
| `POST /v1/studio/projects/{project_id}/edits` | `video-studio studio edits apply PROJECT_ID (...)` (also `edits redo`, `cleanup fillers`, `cleanup silence`, `cleanup all`) |
| `GET /v1/studio/projects/{project_id}/edits` | `video-studio studio edits list PROJECT_ID` (also used by `edits redo`) |
| `POST /v1/studio/projects/{project_id}/edits/undo` | `video-studio studio edits undo PROJECT_ID` |
| `POST /v1/studio/projects/{project_id}/render` | `video-studio studio render start PROJECT_ID [--aspect source\|9:16] [--caption-style STYLE] [--wait] [--download DIR]` (plus `render status JOB_ID`, `render download JOB_ID`) |
| `POST /v1/studio/projects/{project_id}/compositions/{composition_id}/render` | `video-studio studio compositions render PROJECT_ID COMPOSITION_ID [--wait] [--download DIR]` |
| `GET /v1/studio/audio-effects` | `video-studio studio audio-effects [--kind music\|sfx] [--limit N]` |
| `POST /v1/studio/projects/{project_id}/clips` | `video-studio studio clips PROJECT_ID [--count N] [--min-seconds N] [--max-seconds N] [--caption-style STYLE \| --no-captions] [--wait] [--download DIR]` |
| `POST /v1/studio/projects/{project_id}/cleanup` | `video-studio studio cleanup audio PROJECT_ID [--no-denoise] [--no-eq] [--target-lufs FLOAT] [--wait]` |
| `POST /v1/studio/projects/{project_id}/revoice` | `video-studio studio revoice PROJECT_ID --from-word N --to-word N --text TEXT [--voice VOICE] [--speed FLOAT] [--wait]` |
| `GET /v1/studio/projects/{project_id}/timeline` | `video-studio studio timeline show PROJECT_ID [--format otio\|fcpxml\|edl]` and `studio timeline export PROJECT_ID [--output FILE]` |
| `POST /v1/studio/projects/{project_id}/instructions` | `video-studio studio instructions PROJECT_ID INSTRUCTION... [--render]` |
| `POST /v1/studio/animations` | `video-studio studio animate TOPIC [--format ...] [--aspect 16:9\|9:16] [--name NAME] [--folder FOLDER] [--wait]` |
| `GET /v1/studio/usage` | `video-studio studio usage [--days N]` |
| `GET /v1/studio/capabilities` | `video-studio studio capabilities` |
| `PUT /v1/studio/projects/{project_id}/editing-workflow` | `video-studio studio workflow start PROJECT_ID --brief BRIEF [--expected-revision N]` and `studio workflow reject PROJECT_ID (--reason TEXT \| --brief TEXT)` |
| `GET /v1/studio/projects/{project_id}/editing-workflow` | `video-studio studio workflow status PROJECT_ID` |
| `POST /v1/studio/projects/{project_id}/editing-workflow/stages` | `video-studio studio workflow run PROJECT_ID (--stage STAGE ... \| --stage-json JSON \| --stage-file FILE) [--wait]` |
| `POST /v1/studio/projects/{project_id}/editing-workflow/stages/{stage}/approve` | `video-studio studio workflow approve PROJECT_ID (look\|motion\|qa) --expected-revision N --artifact-sha256 HASH` |
| `GET /v1/studio/projects/{project_id}/editing-workflow/previews/{stage_hash}/{name}` | `video-studio studio workflow preview PROJECT_ID STAGE_HASH NAME --output FILE` |

## Core API Parity Commands

All commands below call the HTTP API via `Client`, support `--json` (one JSON document on stdout, nothing else), never prompt in non-TTY / `--yes` / `--no-input` mode, and exit non-zero on error.

### Presets and brand kits (`presets`)

Manage saved production presets and brand kits (`/v1/presets` and `POST /v1/jobs/{job_id}/preset`), then pass `--preset-id` or `--brand-kit-id` to `video-studio make`, `video-studio batch`, or `video-studio estimate`:

```bash
video-studio presets list [--kind preset|brand_kit] [--json]
video-studio presets show <preset_id> [--json]
video-studio presets create "Fast Stock" --template minimal --visuals stock --music music-dark-meditations --speed 1.1 [--json]
video-studio presets create "Acme Brand" --kind brand_kit --caption-style neon --primary-color "#112233" --accent-color "#ffaa00" --logo-url "https://cdn.example.com/logo.png" [--json]
video-studio presets save-from-job <job_id> "Editorial Preset" [--music none] [--overrides @ovr.json] [--json]
video-studio presets update <preset_id> --name "New Name" --config @preset.json [--json]
video-studio presets delete <preset_id> --yes [--json]
```

### Custom templates and preview frames (`custom-templates`)

Manage tenant-owned custom video templates alongside built-in templates (`/v1/templates`), with deterministic `540x960` PNG preview frames:

```bash
video-studio custom-templates list [--origin builtin|tenant] [--json]
video-studio custom-templates show <template_id> [--json]
video-studio custom-templates create solaris-editorial --name "Solaris Editorial" --description "Gold captions on indigo pill" --text-color "#FFD166" --box-color "#1D1E4EE0" --transition wipeleft --motion zoom_in,zoom_out [--json]
video-studio custom-templates update solaris-editorial --name "Solaris Pro" [--spec @tpl.json] [--json]
video-studio custom-templates preview solaris-editorial --out solaris.png [--json]
video-studio custom-templates delete solaris-editorial --yes [--json]
```

### Scripts (`scripts`)

Generate or normalize narration sentences via `POST /v1/scripts` without starting a job:

```bash
video-studio scripts create "How tides work" [--json]
video-studio scripts create "How tides work" --script-file script.txt [--json]
```

### Job inspection, edits, and translations (`jobs list`, `jobs show`, `jobs edit`, `jobs translate`)

Inspect a job (`GET /v1/jobs/{id}`), or re-render a finished job with edited captions (`POST /v1/jobs/{id}/edits`) or translated captions (`POST /v1/jobs/{id}/translations`):

```bash
video-studio jobs list --limit 20 [--before ISO] [--json]
video-studio jobs show <job_id> [--download] [--out videos] [--json]
video-studio jobs edit <job_id> --caption "0=New opening line" --caption "2=Fixed typo" [--watch] [--json]
video-studio jobs edit <job_id> --edits-file edits.json [--json]
video-studio jobs translate <job_id> --language es [--captions-file es.txt] [--hook "Mira esto"] [--watch] [--json]
```

### Batches (`batches show`)

Inspect a batch campaign and every job in it (`GET /v1/batches/{batch_id}`):

```bash
video-studio batches show <batch_id> [--json]
```

### Voicebox (`voicebox`)

Configure, inspect, test, or disconnect a tenant-hosted Voicebox server (`/v1/integrations/voicebox`):

```bash
video-studio voicebox show [--json]
video-studio voicebox set https://voicebox.example.com --token-env VOICEBOX_TOKEN [--json]
video-studio voicebox set https://voicebox.example.com --clear-token [--json]
video-studio voicebox test [--json]
video-studio voicebox delete --yes [--json]
```

### Billing (`billing`)

Inspect the live plan/top-up/license catalog, monitor render minutes and AI credit usage, buy one-time credit top-up packs, or create Polar/Stripe checkout and customer portal URLs (`/v1/billing/plans`, `/v1/billing/usage`, `/v1/billing/status`, `/v1/billing/topup`, `/v1/billing/checkout`, `/v1/billing/portal`). All subcommands support `--json` and `--format table|json|jsonl` (Whop style) and never prompt or open a browser when `--yes`, `--no-input`, `--json`, or non-TTY (pass `--open` in an interactive TTY to open in your browser):

```bash
video-studio billing plans [--kind subscription|topup|license] [--interval month|year|one_time] [--url URL] [--json]
video-studio billing usage [--month YYYY-MM] [--ledger-limit 20] [--json]
video-studio billing topup topup_s [--open] [--yes] [--no-input] [--json]
video-studio billing status [--json]
video-studio billing checkout --plan creator [--interval year] [--open] [--no-input] [--json]
video-studio billing portal [--open] [--no-input] [--json]
```

### Remote clip suggestions (`clips suggest`)

Score clip windows against the HTTP API (`POST /v1/clips/suggest`) from an SRT file, inline SRT text, or JSON segments file:

```bash
video-studio clips suggest talk.srt --min 20 --max 60 --count 5 [--json]
video-studio clips suggest --segments-file segments.json --count 3 [--json]
```

### Dry-run job estimation (`estimate` and `make --dry-run`)

Validate a job request and estimate quota, expected duration, and provider cost (`POST /v1/jobs/estimate`) without creating a job. `make` also accepts `--preset-id`, `--brand-kit-id`, `--webhook-url`, `--dry-run`, and `--json`:

```bash
video-studio estimate "How tides work" --preset-id <id> --brand-kit-id <id> [--json]
video-studio make "How tides work" --preset-id <id> --brand-kit-id <id> --webhook-url https://hooks.example.com/done --dry-run [--json]
```

### Core API route -> CLI coverage

| Method & Route | CLI Command |
|---|---|
| `GET /health`, `GET /ready` | `video-studio doctor` |
| `GET /v1/account` | `video-studio account [--json]` |
| `GET /v1/analytics` | `video-studio stats [--days N]` |
| `GET /v1/keys`, `POST /v1/keys`, `POST /v1/keys/{id}/revoke`, `POST /v1/keys/{id}/rotate` | `video-studio keys list\|create\|revoke\|rotate` |
| `POST /v1/jobs` | `video-studio make` (`--preset-id`, `--brand-kit-id`, `--webhook-url`, `--dry-run`, `--json`), `video-studio caption` |
| `POST /v1/jobs/estimate` | `video-studio estimate [--json]`, `video-studio make --dry-run [--json]` |
| `GET /v1/jobs` | `video-studio jobs`, `video-studio jobs list [--json]` |
| `GET /v1/jobs/{job_id}` | `video-studio jobs show <job_id> [--download] [--json]`, `video-studio watch`, `video-studio show` |
| `POST /v1/jobs/{job_id}/cancel` | `video-studio cancel` |
| `POST /v1/jobs/{job_id}/purge` | `video-studio purge` |
| `GET /v1/jobs/{job_id}/files` | `video-studio show`, `video-studio watch --download` |
| `POST /v1/jobs/{job_id}/edits` | `video-studio jobs edit <job_id> [--json]` |
| `POST /v1/jobs/{job_id}/translations` | `video-studio jobs translate <job_id> --language CODE [--json]` |
| `POST /v1/jobs/{job_id}/exports` | `video-studio export <job_id> --preset ...` |
| `POST /v1/scripts` | `video-studio scripts create <topic> [--json]` |
| `POST /v1/batches` | `video-studio batch <file>` |
| `GET /v1/batches/{batch_id}` | `video-studio batches show <batch_id> [--json]` |
| `GET /v1/presets` | `video-studio presets list [--kind ...] [--json]` |
| `POST /v1/presets` | `video-studio presets create <name> [--json]` |
| `GET /v1/presets/{preset_id}` | `video-studio presets show <preset_id> [--json]` |
| `PATCH /v1/presets/{preset_id}` | `video-studio presets update <preset_id> [--json]` |
| `DELETE /v1/presets/{preset_id}` | `video-studio presets delete <preset_id> --yes [--json]` |
| `POST /v1/clips/suggest` | `video-studio clips suggest <srt> [--json]` |
| `GET /v1/integrations/voicebox` | `video-studio voicebox show [--json]` |
| `PUT /v1/integrations/voicebox` | `video-studio voicebox set <url> [--json]` |
| `DELETE /v1/integrations/voicebox` | `video-studio voicebox delete --yes [--json]` |
| `POST /v1/integrations/voicebox/test` | `video-studio voicebox test [--json]` |
| `POST /v1/billing/checkout` | `video-studio billing checkout --plan pro\|business [--json]` |
| `POST /v1/billing/portal` | `video-studio billing portal [--json]` |
| `POST /v1/experiments`, `POST /v1/experiments/{id}/observations`, `GET /v1/experiments/{id}` | `video-studio experiment create\|record\|show` |
| `GET /v1/recommendations` | `video-studio recommend` |
| `GET /v1/templates`, `GET /v1/transitions`, `GET /v1/visuals`, `GET /v1/voices`, `GET /v1/voices/{id}/preview` | `video-studio templates`, `transitions`, `visuals`, `voices` |

## Creative remote commands (`creative remote`)

Publish immutable element revisions, resolve typed overrides, estimate quota, and queue or wait on creative renders and data-bound batches on the connected Studio server. Every `creative remote` subcommand accepts `--json`.

```bash
video-studio creative remote upload manifest.json --json
video-studio creative remote elements --library-id brand --limit 25 --json
video-studio creative remote element brand card 1 --json
video-studio creative remote resolve brand card 1 --sha256 <64-hex> --values @values.json --json
video-studio creative remote estimate render-request.json --json
video-studio creative remote render render-request.json --idempotency-key r1 --wait --json
video-studio creative remote batch batch-request.json --idempotency-key b1 --wait --json
video-studio creative remote batches --limit 20 --json
video-studio creative remote status <batch-id> --json
video-studio creative remote cancel <batch-id> --json
```

With `--wait`, `render` and `batch` poll until terminal state (`--poll-interval` default `2.0` s, `--timeout` default `3600` s). Pass `--json` alongside `--wait` to stream one JSON object per progress update (JSON lines / NDJSON) ending with `{"event": "final", ...}`. Failed, cancelled, or timed-out runs exit non-zero.

### Creative route coverage

| Method & Route | CLI Command |
|---|---|
| `POST /v1/creative/elements` | `video-studio creative remote upload <manifest.json> [--json]` |
| `GET /v1/creative/elements` | `video-studio creative remote elements [--library-id ID] [--offset N] [--limit N] [--json]` |
| `GET /v1/creative/elements/{library_id}/{design_id}/{revision}` | `video-studio creative remote element <library_id> <design_id> <revision> [--json]` |
| `POST /v1/creative/elements/{library_id}/{design_id}/{revision}/resolve` | `video-studio creative remote resolve <library_id> <design_id> <revision> (--sha256 HEX [--values JSON_OR_@FILE] \| --request FILE) [--json]` |
| `POST /v1/creative/renders` | `video-studio creative remote render <request.json> --idempotency-key KEY [--wait] [--poll-interval S] [--timeout S] [--json]` |
| `POST /v1/creative/renders/estimate` | `video-studio creative remote estimate <request.json> [--json]` |
| `POST /v1/creative/batches` | `video-studio creative remote batch <request.json> --idempotency-key KEY [--wait] [--poll-interval S] [--timeout S] [--json]` |
| `GET /v1/creative/batches` | `video-studio creative remote batches [--limit N] [--before ISO] [--json]` |
| `GET /v1/creative/batches/{batch_id}` | `video-studio creative remote status <batch_id> [--json]` |
| `POST /v1/creative/batches/{batch_id}/cancel` | `video-studio creative remote cancel <batch_id> [--json]` |

## Uploads (`uploads`)

Manage resumable chunked uploads (`/v1/uploads`) and signed direct PUT transfers (`/v1/studio/import-uploads/...`, `/v1/studio/drive-media/uploads/...`).

```bash
video-studio uploads list --limit 20 --json
video-studio uploads show <upload-id> --json
video-studio uploads add interview.mp4 --json
video-studio uploads add interview.mp4 --resume <upload-id> --json
video-studio uploads put "<signed-upload-url>" interview.mp4 --retries 5 --json
video-studio uploads delete <upload-id> --yes --json
```

`uploads put` streams the file as `application/octet-stream` with exact `Content-Length`, omits the `Authorization` header (signed URL capability), and retries transient network/5xx/409 interruptions with exponential backoff.

### Uploads route coverage

| Method & Route | CLI Command |
|---|---|
| `POST /v1/uploads` | `video-studio uploads add <file> [--json]` |
| `GET /v1/uploads` | `video-studio uploads list [--limit N] [--json]` |
| `GET /v1/uploads/{upload_id}` | `video-studio uploads show <upload_id> [--json]` |
| `PATCH /v1/uploads/{upload_id}` | `video-studio uploads add <file> [--resume <upload_id>] [--json]` |
| `POST /v1/uploads/{upload_id}/complete` | `video-studio uploads add <file> [--resume <upload_id>] [--json]` |
| `DELETE /v1/uploads/{upload_id}` | `video-studio uploads delete <upload_id> [--yes] [--json]` |
| `PUT /v1/studio/import-uploads/{job_id}/{artifact_id}` | `video-studio uploads put <upload_url> <file> [--retries N] [--json]` |
| `PUT /v1/studio/drive-media/uploads/{job_id}/{artifact_id}` | `video-studio uploads put <upload_url> <file> [--retries N] [--json]` |

## Studio publish & media adapter (`publish-adapter`)

Drive the Studio publish & media compatibility adapter endpoints from the CLI. Wire-level HTTP routes (`/v1/descript/*` and `/v1/studio/*`) are preserved while exposing a neutral AIVIDIO CLI surface. All commands support `--json`; long-running job commands also support `--wait` (streaming JSON lines with `--wait --json`).

```bash
video-studio publish-adapter status --json
video-studio publish-adapter projects list --sort updated_at --limit 20 --json
video-studio publish-adapter projects show <project-id> --json
video-studio publish-adapter search "interview" --type project --match content --json
video-studio publish-adapter jobs list --type import/project_media --json
video-studio publish-adapter jobs show <job-id> --wait --json
video-studio publish-adapter jobs cancel <job-id> --yes --json
video-studio publish-adapter import project --project-name "Field study" --file interview.mp4=./interview.mp4 --upload --wait --json
video-studio publish-adapter import drive --rights customer-owned --file clips/a.mp4=./a.mp4 --upload --wait --json
video-studio publish-adapter drive folder <folder-id> --json
video-studio publish-adapter drive import-assets <job-id> --json
video-studio publish-adapter drive asset <asset-id> --json
video-studio publish-adapter drive download <asset-id> --out ./a.mp4 --json
video-studio publish-adapter agent models --json
video-studio publish-adapter agent run --project-id <project-id> --prompt "Remove filler words" --wait --json
video-studio publish-adapter export transcript <project-id> --format srt --out transcript.srt --json
video-studio publish-adapter publish create <project-id> --media-type Video --resolution 1080p --access-level unlisted --wait --json
video-studio publish-adapter publish private <project-id> --render-job-id <job-id> --json
video-studio publish-adapter publish show <slug> --json
video-studio publish-adapter publish shared <slug> --json
video-studio publish-adapter publish download <slug> --token <token> --out out.mp4 [--shared] [--captions] --json
video-studio publish-adapter publish playback <slug> <revision> --out out.mp4 [--shared] [--captions] --json
video-studio publish-adapter handoff issue --partner-drive-id <uuid> --uri https://media.example.com/clip.mp4 --json
video-studio publish-adapter handoff preview <nonce> --json
video-studio publish-adapter handoff redeem <nonce> --drive-id <uuid> --folder /inbox --json
```

### Publish adapter route coverage

| Method & Route | CLI Command |
|---|---|
| `GET /v1/descript/status` | `video-studio publish-adapter status [--json]` |
| `GET /v1/descript/projects` | `video-studio publish-adapter projects list [filters...] [--json]` |
| `GET /v1/descript/projects/{project_id}` | `video-studio publish-adapter projects show <project_id> [--json]` |
| `GET /v1/descript/search` | `video-studio publish-adapter search <query> [--type ...] [--match ...] [--json]` |
| `GET /v1/descript/jobs` | `video-studio publish-adapter jobs list [--project-id ID] [--type TYPE] [--json]` |
| `GET /v1/descript/jobs/{job_id}` | `video-studio publish-adapter jobs show <job_id> [--wait] [--json]` |
| `DELETE /v1/descript/jobs/{job_id}` | `video-studio publish-adapter jobs cancel <job_id> [--yes] [--json]` |
| `POST /v1/descript/jobs/import/project_media` | `video-studio publish-adapter import project [--request FILE \| --url/--file/--composition ...] [--upload] [--wait] [--json]` |
| `POST /v1/descript/jobs/import/drive_media` | `video-studio publish-adapter import drive --rights RIGHTS [--request FILE \| --url/--file ...] [--upload] [--wait] [--json]` |
| `GET /v1/studio/drive-media/folders/{folder_id}` | `video-studio publish-adapter drive folder <folder_id> [--json]` |
| `GET /v1/studio/drive-media/imports/{job_id}/assets` | `video-studio publish-adapter drive import-assets <job_id> [--json]` |
| `GET /v1/studio/drive-media/assets/{asset_id}` | `video-studio publish-adapter drive asset <asset_id> [--json]` |
| `GET /v1/studio/drive-media/assets/{asset_id}/content` | `video-studio publish-adapter drive download <asset_id> --out PATH [--json]` |
| `GET /v1/descript/agent/models` | `video-studio publish-adapter agent models [--json]` |
| `POST /v1/descript/jobs/agent` | `video-studio publish-adapter agent run --prompt TEXT (--project-id ID \| --project-name NAME) [--wait] [--json]` |
| `POST /v1/descript/export/transcript` | `video-studio publish-adapter export transcript <project_id> --format FMT [--out PATH] [--json]` |
| `POST /v1/descript/jobs/publish` | `video-studio publish-adapter publish create <project_id> [--media-type ...] [--resolution ...] [--access-level ...] [--wait] [--json]` |
| `POST /v1/studio/projects/{project_id}/private-publications` | `video-studio publish-adapter publish private <project_id> --render-job-id JOB_ID [--json]` |
| `GET /v1/descript/published_projects/{publishedProjectSlug}` | `video-studio publish-adapter publish show <slug> [--json]` |
| `GET /v1/studio/published/{slug}/media/{token}` | `video-studio publish-adapter publish download <slug> --token TOKEN --out PATH [--captions] [--json]` |
| `GET /v1/studio/shared/{slug}` | `video-studio publish-adapter publish shared <slug> [--json]` |
| `GET /v1/studio/shared/{slug}/media/{token}` | `video-studio publish-adapter publish download <slug> --token TOKEN --shared --out PATH [--captions] [--json]` |
| `GET /v1/studio/shared/{slug}/playback/{revision}` | `video-studio publish-adapter publish playback <slug> <revision> --shared --out PATH [--captions] [--json]` |
| `GET /v1/studio/published/{slug}/playback/{revision}` | `video-studio publish-adapter publish playback <slug> <revision> --out PATH [--captions] [--json]` |
| `POST /v1/descript/edit_in_descript/schema` | `video-studio publish-adapter handoff issue [--request FILE \| --partner-drive-id ID --uri URL] [--json]` |
| `POST /v1/studio/partner-handoffs/preview` | `video-studio publish-adapter handoff preview <nonce> [--json]` |
| `POST /v1/studio/partner-handoffs/import` | `video-studio publish-adapter handoff redeem <nonce> --drive-id ID [--folder PATH] [--json]` |
## Misc API

Machine-friendly HTTP CLI commands covering `fish_agent_api.py`, `catalog_api.py`, `clips_api.py`, and `graphql_api.py` (implemented in `src/video_studio/cli_misc_api.py`). Every command calls the live HTTP API through `Client`, supports `--json` (a single JSON document on stdout), never prompts interactively, and exits non-zero on error.

```bash
video-studio fish-agent api-status --json
video-studio fish-agent session --timezone America/New_York --json
video-studio fish-agent action list_jobs --args '{"limit": 5}' --json
video-studio research "How ocean tides work" --mode auto --json
video-studio catalog models --wired-only --json
video-studio catalog types --json
video-studio catalog show shorts --json
video-studio catalog make-like shorts --topic "How bees make honey" --json
video-studio clip-suggest --srt talk.srt --min-seconds 20 --max-seconds 60 --count 5 --json
video-studio graphql '{ account { plan } }' --json
```

### Coverage table

| Source module | HTTP route | CLI command | Client method |
|---|---|---|---|
| `fish_agent_api.py` | `GET /v1/fish-agent/status` | `video-studio fish-agent api-status [--json]` | `fish_agent_status()` |
| `fish_agent_api.py` | `POST /v1/fish-agent/session` | `video-studio fish-agent session [--agent-id ID] [--timezone TZ] [--show-token] [--json]` | `fish_agent_session()` |
| `fish_agent_api.py` | `POST /v1/fish-agent/action` | `video-studio fish-agent action ACTION [--args JSON \| --args-file FILE] [--confirm \| --yes] [--json]` | `fish_agent_action()` |
| `fish_agent_api.py` | `POST /v1/research` | `video-studio research TOPIC [--mode auto\|general\|medical] [--json]` | `research()` |
| `fish_agent_api.py` | `POST /v1/fish-agent/webhooks/inbound` | `video-studio fish-agent webhook-inbound [--payload JSON \| --payload-file FILE] [--from-number N] [--to-number N] [--channel CH] [--session-id ID] [--signature SIG \| --secret-stdin \| --webhook-secret-env VAR \| --webhook-secret SECRET] [--json]` | `fish_agent_webhook_inbound()` |
| `fish_agent_api.py` | `POST /v1/fish-agent/webhooks/events` | `video-studio fish-agent webhook-events [--payload JSON \| --payload-file FILE] [--event-id ID] [--event-type TYPE] [--session-id ID] [--channel CH] [--signature SIG \| --secret-stdin \| --webhook-secret-env VAR \| --webhook-secret SECRET] [--json]` | `fish_agent_webhook_events()` |
| `fish_agent_api.py` | `GET /fish-agent/preview` | `video-studio fish-agent preview-page [--out FILE] [--json]` | `fish_agent_preview_page()` |
| `fish_agent_api.py` | `POST /fish-agent/preview/session` | `video-studio fish-agent preview-session [--agent-id ID] [--timezone TZ] [--csrf TOKEN] [--cookie COOKIE] [--show-token] [--json]` | `fish_agent_preview_session()` |
| `fish_agent_api.py` | `GET /fish-agent/preview/feed` | `video-studio fish-agent preview-feed [--csrf TOKEN] [--cookie COOKIE] [--json]` | `fish_agent_preview_feed()` |
| `catalog_api.py` | `GET /v1/catalog/models` | `video-studio catalog models [--wired-only] [--json]` | `catalog_models()` |
| `catalog_api.py` | `GET /v1/catalog/types` | `video-studio catalog types [--json]` | `catalog_types()` |
| `catalog_api.py` | `GET /v1/catalog/types/{id}` | `video-studio catalog show ID [--json]` | `catalog_type()` |
| `catalog_api.py` | `POST /v1/catalog/types/{id}/make-like` | `video-studio catalog make-like ID [--topic TEXT] [--json]` | `make_like()` |
| `clips_api.py` | `POST /v1/clips/suggest` | `video-studio clip-suggest (--srt FILE \| --srt-text TEXT \| --segments-file FILE \| --segments JSON) [--min-seconds 20] [--max-seconds 60] [--count 5] [--json]` | `suggest_clips()` |
| `graphql_api.py` | `POST /v1/graphql` | `video-studio graphql [QUERY] [--query TEXT \| --query-file FILE] [--variables JSON \| --variables-file FILE] [--operation-name NAME] [--json]` | `graphql()` |

Security notes:

- `fish-agent session` and `fish-agent preview-session` mask bearer session tokens in terminal table output by default; pass `--show-token` to display the unredacted token (or `--json` for machine output).
- `fish-agent webhook-inbound` and `fish-agent webhook-events` accept the HMAC signing secret via `--secret-stdin`, `--webhook-secret-env VAR`, or the `VS_FISH_WEBHOOK_SECRET` environment variable (preferred). Passing `--webhook-secret` in argv emits a warning on stderr.

## Social posts: TikTok, Instagram Reels, X and LinkedIn (`social`)

`video-studio social` connects a channel's TikTok, Instagram, X or LinkedIn account and drafts, reviews, schedules and
cancels posts to it (VS-07-010, VS-09-001). It calls `/v1/channels/{id}/platforms` and `/v1/publications` with your
saved login. Rules, states and the queue:
[PUBLICATIONS.md](PUBLICATIONS.md#social-platforms-tiktok-instagram-reels-x-linkedin).

```text
video-studio social accounts list       --channel <profile id> [--json]
video-studio social accounts show       --channel <profile id> --platform tiktok|instagram|x|linkedin [--json]
video-studio social accounts connect    --channel <profile id> --platform tiktok|instagram|x|linkedin --name <handle>
                                        [--account-id <id or LinkedIn URN>] (--token-file <file> | --token-stdin)
video-studio social accounts disconnect --channel <profile id> --platform tiktok|instagram|x|linkedin [--yes]
video-studio social post create         <job id> --platform youtube|tiktok|instagram|x|linkedin [--channel <id>]
                                        [--privacy private|public|unlisted] [--title ...] [--description ...]
                                        [--tags a,b] [--publish-at <ISO 8601 with offset> | --next-slot]
video-studio social post list           [--channel <id>] [--platform ...] [--state ...] [--limit 1-500]
video-studio social post show           <id>
video-studio social post submit         <id>
video-studio social post approve        <id> --yes
video-studio social post schedule       <id> --at <ISO 8601 with offset> | --clear
video-studio social post cancel         <id> [--yes]
```

- **The token never goes in argv.** `--token-file` reads a file holding only the token (a warning prints when the
  file is readable by others; run `chmod 600`). `--token-stdin` reads it from stdin. The token is sent once to the API,
  which seals it, and is never printed.
- **Platform requirements.** Instagram requires `--account-id <numeric business account id>`. LinkedIn requires
  `--account-id <urn:li:person:... or urn:li:organization:...>`. TikTok and X take no `--account-id`. Instagram, X and
  LinkedIn only accept `--privacy public`.
- **Nothing prompts when it cannot.** `disconnect` and `cancel` need `--yes` on a non-TTY or with `--no-input`.
  `approve` always needs `--yes`: approval sends the metadata version and video sha256 that the record shows, and
  without `--yes` the command prints them and exits non-zero without approving.
- **A time needs a timezone.** `--publish-at` and `--at` take ISO 8601 with an offset (`2026-11-02T09:00:00-07:00`); a
  naive time is refused before any request.
- **Exit codes** are the usual ones (docs/CLI.md "Semantic exit codes"): `4` for a record or channel that is not yours
  (tenant isolation returns 404), `5` for a state conflict, `7` for a refused request such as an Instagram, X or
  LinkedIn private post. With `--json`, stdout holds exactly one JSON document; errors go to stderr as JSON.
- **Review, then the queue sends it.** `post create` makes a draft. `submit` and `approve` move it on. With
  `--publish-at` (or `--next-slot`) the worker sends it at that time, once. A `schedule` change after approval drops
  the approval, so approve again.

Example, end to end (test accounts; live verification needs owner credentials, see PUBLICATIONS.md):

```bash
video-studio social accounts connect --channel "$CH" --platform x --name studio_x --token-file ~/x.txt
video-studio social accounts connect --channel "$CH" --platform linkedin --name acme-video \
  --account-id urn:li:organization:123456789 --token-file ~/li.txt
ID=$(video-studio social post create "$JOB" --platform x --privacy public --next-slot --json | jq -r .id)
video-studio social post submit "$ID"
video-studio social post approve "$ID" --yes
video-studio social post show "$ID" --json | jq '{state, post_url, last_error}'
```

MCP agents get the same posts through `list_social_accounts`, `get_social_account`, `create_social_post`,
`list_social_posts`, `get_social_post`, `submit_social_post`, `approve_social_post`, `cancel_social_post` and
`schedule_social_post`. Connecting or disconnecting a token is CLI-only on purpose (docs/MCP.md).

## Command catalog (`video-studio commands`)

Agents can discover every CLI command path, argument schema, global flag, semantic exit code, and usage example without parsing `--help` text (implemented in `src/video_studio/cli_catalog.py`). The command introspects the live `argparse` tree locally and requires no API credentials.

```bash
video-studio commands                         # Rich table of every command
video-studio commands --json                  # single JSON catalog document on stdout
video-studio commands --group studio --json   # filter catalog to one top-level group
video-studio commands --markdown              # print full docs/CLI_REFERENCE.md to stdout
video-studio commands --markdown --write      # regenerate docs/CLI_REFERENCE.md in place
video-studio commands --markdown --check      # exit non-zero if docs/CLI_REFERENCE.md is stale
video-studio commands --json --out cli.json   # save the JSON catalog to a file
```

The same catalog powers the CLI section of `GET /llms.txt` (`src/video_studio/llms.py`), the `cli_catalog` MCP resource (`video-studio://cli/catalog` in `src/video_studio/mcp_server.py`), and the auto-generated full reference in [`docs/CLI_REFERENCE.md`](CLI_REFERENCE.md).

## Stream live job events

`video-studio jobs events <job_id>` opens the server's Server-Sent Events stream (`GET /v1/jobs/{id}/events`) and
follows stage, progress, and terminal transitions without polling. Global flags (`--json`, `--quiet`, `--url`,
`--api-key`, `--timeout`) work before or after the subcommand.

```bash
video-studio jobs events <job_id>                             # live stage/progress line
video-studio jobs events <job_id> --json                      # NDJSON: one JSON event object per line on stdout
video-studio --json jobs events <job_id>                      # same, using the global --json flag
video-studio jobs events <job_id> --quiet                     # wait silently and exit with the terminal status code
video-studio jobs events <job_id> --from-event-id 1700-0      # resume via Last-Event-ID
video-studio jobs events <job_id> --json --from-event-id 1700-0 | jq -c '{stage,progress,status}'
```

- **Human mode** shows a single live-updating line with status icon, job ID prefix, status, current stage, progress
  percentage, elapsed time, and stage detail or failure reason.
- **`--json` mode** writes NDJSON (one compact JSON object per line, flushed immediately) to stdout and structured
  JSON error envelopes (`{"error":{...}}`) to stderr, skipping SSE `: heartbeat` comments. Successful HTTP requests do
  not write access logs to stderr.
- **`--quiet` mode** suppresses the live spinner and exits with the job's terminal status code (or semantic error code).
- **`--from-event-id ID`** sends the `Last-Event-ID` header so the server replays missed events from its bounded Redis
  stream before switching to live updates.

### Exit codes (`video-studio jobs events`)

| Exit code | Meaning |
|---|---|
| `0` | Job reached `succeeded` |
| `1` | Job reached `failed`, or the stream ended before a terminal state (`code: "stream_ended"`) |
| `3`–`9` | Standard semantic CLI error codes (auth `3`, not found `4`, conflict `5`, rate limited `6`, validation `7`, server/network `8`, timeout `9`) |
| `10` | Job reached `cancelled` |
| `130` | Interrupted by user (`Ctrl-C`) |

### SSE-preferred waiting on `make` and `export`

`video-studio make --wait` and `video-studio export --wait` (the default; pass `--no-wait` to return immediately after
queueing) prefer `GET /v1/jobs/{id}/events` when the server supports it (in both human and `--json`/`--quiet` modes)
and automatically fall back to polling `GET /v1/jobs/{id}` when the endpoint is unavailable (`404`, `405`, `406`, `501`,
`502`, `503`, `504`) or if the stream closes before the job finishes.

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

## Budget & recovery (`video-studio budget`)

Inspect persistent provider budget reservations, per-job and per-tenant caps, and reconcile unknown outcomes over the HTTP API (`GET /v1/budget/...`, `POST /v1/budget/reservations/{id}/reconcile`). Every subcommand supports `--json` for single-document machine output and never prompts in non-TTY mode or with `--yes`.

```bash
video-studio budget summary --month 2026-12 --json
video-studio budget list --state uncertain --provider replicate --json
video-studio budget show <reservation-id> --json
video-studio budget reconcile <reservation-id> --usd 0.003 --note "confirmed on provider console" --yes --json
video-studio budget reconcile <reservation-id> --release --note "confirmed unbilled" --yes --json
video-studio account spend --json
video-studio account spend --month 2026-12 --json
```

Use `video-studio account spend [--month YYYY-MM] [--json]` (`GET /v1/account/spend`) to inspect unified monthly USD spend across provider reservations, conversational agent LLM calls, and priced Studio usage against the plan's configured spend cap (`VS_SPEND_CAP_<PLAN>_MONTHLY_USD`, `VS_SPEND_CAP_MODE=warn|enforce`), alongside active synchronous CPU subprocess concurrency (`max_concurrent_cpu_ops`). Unconfigured plan caps and studio unit prices return `null` with a `reason`.

See [docs/BUDGET_RECOVERY.md](BUDGET_RECOVERY.md) for the reservation lifecycle, concurrency locking, crash recovery, and what existing components were reused.

Budget recovery keeps unknown OpenRouter and Replicate calls charged until the provider result is confirmed.
A restart does not resend an unknown paid call. Use `budget list --state uncertain --json`, then inspect
`budget show <reservation-id> --json`. Use `budget reconcile --release` only after confirming no charge.
See [Budget recovery](BUDGET_RECOVERY.md) for restart limits and estimate-overage alerts.

## Self-serve signup, email login, and billing

Create an account, sign in by email (minting an API key automatically), inspect subscription status, or launch Stripe Checkout from the terminal:

```bash
video-studio signup --url https://aividio.com --email you@example.com --password-stdin --yes
video-studio login --url https://aividio.com --email you@example.com --password-stdin --yes
video-studio account                      # shows plan, billing status, limits, and usage (or payment URL if unpaid)
video-studio auth me --json
video-studio auth verify-email --token <token> --json
video-studio auth reset-request --email you@example.com --json
video-studio auth reset-confirm --token <token> --password-stdin --yes --json
video-studio billing plans --json
video-studio billing status --json
video-studio billing checkout --plan pro --json
video-studio billing portal --json
video-studio logout --yes --json
```

Every auth and billing command accepts `--json` for single-document machine output on stdout and `--yes` for non-interactive runs (never prompts when `--yes` or non-TTY; pass `--password`, `--password-stdin`, or `VS_PASSWORD`). API-key login (`video-studio login --url <url> --key <key>`) remains available for agents. See [BILLING.md](BILLING.md) for Stripe configuration and webhook details.

## Parallel chunk render benchmark (`renders benchmark`)

`video-studio renders benchmark` calls `POST /v1/creative/renders/benchmark` to compare serial 1-chunk vs parallel
frame-range chunk Chromium rendering and verify decoded frame-hash parity across chunk seams (see
[PARALLEL_RENDER.md](PARALLEL_RENDER.md)).

```bash
video-studio renders benchmark --json
video-studio renders benchmark --width 1080 --height 1920 --fps 30 --duration 10 --chunk-frames 75 --concurrency 4 --json
```

- `--json` (or `--format json` / `--format jsonl`) emits machine-readable output on stdout (`serial_elapsed_s`,
  `parallel_elapsed_s`, `concat_elapsed_s`, `speedup`, `frame_count_match`, `frame_hashes_identical`, `seam_frames`,
  `seam_hashes_identical`) and writes structured errors to stderr.
- Never prompts (`--yes` is accepted as a no-op for non-interactive automation); returns semantic non-zero exit codes
  on API or transport errors.

## Ingest transforms (`video-studio ingest`)

Transcode a tenant-owned ready upload or a public HTTPS URL into durable Serve renditions (CFR proxy MP4, PCM WAV audio, thumbnail, and/or contact-sheet sprite):

```bash
video-studio ingest transform --upload-id <upload-id> --cfr-proxy --fps 30 --extract-audio --thumbnail --contact-sheet --json
video-studio ingest transform --url https://media.example.com/clip.mp4 --cfr-proxy --retention-ttl-s 86400 --json
```

## Durable Serve asset registry (`video-studio serve`)

List, inspect, look up by render ID, and delete durable hosted assets (metadata, codec, dimensions, SHA-256, signed/CDN URLs, and retention TTL):

```bash
video-studio serve list [--kind render|cfr_proxy|audio|thumbnail|contact_sheet] [--job-id <id>] [--json]
video-studio serve show <asset-id> --json
video-studio serve render <render-id> --json
video-studio serve delete <asset-id> --yes --json
```

## Tenant delivery destinations (`video-studio destinations`)

Configure tenant-owned encrypted external delivery destinations (`s3`, `r2`, `gcs`, `azure_blob`, `mux`, `vimeo`, `http_push`) referenced in `RenderSpec.output.destinations[]`, inspect durable delivery receipts, and retry transient failures:

```bash
video-studio destinations create prod-s3 --kind s3 --bucket my-renders --region us-east-1 --credentials '{"access_key_id":"...","secret_access_key":"..."}' --json
video-studio destinations list [--kind s3] --json
video-studio destinations show <destination-id> --json
video-studio destinations update <destination-id> --no-enabled --json
video-studio destinations deliveries <destination-id> --json
video-studio destinations delivery <delivery-id> --json
video-studio destinations retry <delivery-id> --json
video-studio destinations delete <destination-id> --yes --json
```

Every `ingest`, `serve`, and `destinations` command supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / non-TTY is active, and exits with semantic non-zero codes on error. See [DESTINATIONS.md](DESTINATIONS.md) for full details.

## Parameterized render templates (`video-studio render-templates`)

Manage tenant-scoped reusable `RenderSpec` blueprints with typed `{{merge}}` variables and stamp single or batch renders over the HTTP API (`/v1/render-templates`):

```bash
video-studio render-templates list [--limit 50] [--offset 0] [--json]
video-studio render-templates create blueprint.json --name "Promo Short" [--description TEXT] [--vars-file vars.json] [--json]
video-studio render-templates show <template_id> [--json]
video-studio render-templates update <template_id> [--name NAME] [--description TEXT] [--spec blueprint.json] [--vars-file vars.json] [--json]
video-studio render-templates delete <template_id> [--yes] [--json]
video-studio render-templates preview <template_id> [--var KEY=VAL ...] [--vars-file vars.json] [--vars-json '{}'] [--json]
video-studio render-templates render <template_id> [--var KEY=VAL ...] [--idempotency-key KEY] [--wait] [--download out.mp4] [--json]
video-studio render-templates batch <template_id> rows.json [--format json|csv] [--name TEXT] [--strict] [--idempotency-key KEY] [--json]
```

- Every command calls the live HTTP API via `Client` and supports `--json` (single JSON document on stdout, non-zero exit on error).
- `delete` never prompts when `--yes`, `--json`, or non-TTY stdin is used.
- `preview` exits `7` when the merged `RenderSpec` fails validation.
- See [docs/RENDER_TEMPLATES.md](RENDER_TEMPLATES.md) and [docs/RENDER_SPEC.md](RENDER_SPEC.md) for variable types (`string`, `integer`, `number`, `boolean`, `color`, `uuid`), idempotency, and v2 FX fields.

## Illustrated explainer (`video-studio illustrated`)

Plan, validate, character-check, preview, and render 16:9 (1920x1080) hand-drawn illustrated-explainer episodes over
`/v1/illustrated` (VS-15-002). Every subcommand calls the real HTTP API via `Client`, supports `--json` for single-document
stdout output, never prompts when `--yes` or non-TTY, and returns semantic non-zero exit codes on errors (exit `7` when
`validate` or `character-check` fails).

```bash
video-studio illustrated styles --json
video-studio illustrated style editorial-ink --json
video-studio illustrated plan episode-input.json --profile ref-profile.json --style editorial-ink -o plan.json --yes --json
video-studio illustrated validate plan.json --profile ref-profile.json --words words.json --json
video-studio illustrated character-check plan.json --provider procedural --json
video-studio illustrated contact-sheet plan.json -o contact_sheet.png --yes --json
video-studio illustrated render plan.json --episode-id ep_01 --narration voice.wav --idempotency-key run-1 --json
video-studio illustrated list --json
video-studio illustrated show ep_01 --json
```

- Beat count and shot lengths come from the measured VS-15-001 `ReferenceProfile` (`--profile` or `reference_profile`).
- Fixed palette, typography, and slow `push_in` / `pull_out` / `parallax` camera moves come from a reusable `StyleProfile`.
- Offline `procedural` illustration mode is the default; paid image providers stay opt-in.
- Per-shot immutable caching lets you edit one beat and re-render only that shot by reusing `--episode-id`.
- See [docs/illustrate.md](illustrate.md) for the full template contract, shot vocabulary, cue words, and chapter card modes.

## Quality scorecard and publish gate (`scorecard`)

Every finished video is scored against its template's reference profile (VS-15-001, `intel/profile.py`) and the
director's own gates. The scorecard is saved as `scorecard.json` in the job folder and says whether the video is
`pass` or `needs_review`. A video that is `needs_review` cannot be published.

```bash
video-studio scorecard show <job_id> [--json]                       # saved scorecard and whether publishing is open
video-studio scorecard run <job_id> [--reference PROFILE_ID] [--strict] [--json]
video-studio scorecard verdict <job_id> accept|reject|pending [--note TEXT] [--yes] [--json]
```

- `run` measures the file again: pace (median shot length, cuts per minute, words per minute, chapters, resolution)
  against the reference, the script rubric, claim check and final QA the director recorded for the job, the numeric
  checks (duration, shape, audio, captions) and the technical checks (loudness, black and frozen picture, audio/video
  span). `--reference` defaults to the job's template. `--strict` exits `1` when the video is `needs_review`, for
  pipelines that must stop on a failing video.
- The bar is derived, not typed. Pace bands come from the reference: the median shot length must fall within its
  p10 to p90 shot lengths (widened by one reference frame); cuts per minute and words per minute must fall within two
  standard errors of the reference's own counts. Rubric, claim and final QA thresholds are the ones the director's gates
  used for that job. No reference profile means no bar, so the video is `needs_review`.
- A rubric or claim step the judge did not run (degraded, or claims skipped) is not a pass.
- `verdict reject` closes the publish gate for that video even when it passes; `accept` records that a person read the
  report. Publication still needs its own approval: `video-studio publications approve`.
- Publication approval and the upload worker both check the scorecard of the exact file (sha256). A new render, a
  re-score of a different file, or a rejected verdict makes approval refused (409) and sends an upload back to review.
- `show` and `run` print `publish_gate` (`open` and the `reason` when closed). Every subcommand talks to the HTTP
  API (`GET|POST /v1/jobs/{job_id}/scorecard`, `POST /v1/jobs/{job_id}/scorecard/verdict`) with your tenant key; another
  tenant's job is `404`.
- `--json` emits one JSON document on stdout. `verdict` never prompts when `--yes`, `--json` or a non-TTY stdin is used.
- MCP: `get_scorecard`, `run_scorecard`, `set_scorecard_verdict`.

## Audio polish (`video-studio audio`)

Loudness normalization (`-14 LUFS ± 1.0 LU` verified in `verify.json`), process-isolated speech noise removal (`rnnoise` BSD-3-Clause, `deepfilternet` MIT/Apache-2.0, `fft`, `nlmeans`), and optional waveform overlay renders for audio-led 9:16 videos over `/v1/audio-polish/*`:

```bash
video-studio audio capabilities --json
video-studio audio measure --upload-id <upload-id> --json
video-studio audio normalize --upload-id <upload-id> --target-lufs -14.0 --wait --download polished.wav --yes --json
video-studio audio denoise --upload-id <upload-id> --backend auto --wait --download clean.wav --yes --json
video-studio audio waveform <upload-id> --background-hex '#0B1020' --wf-color '#38BDF8' --wf-position bottom --denoise --wait --download out.mp4 --yes --json
video-studio audio waveform <upload-id> --no-waveform --wait --download out.mp4 --yes --json
video-studio audio verify <job-id> --json
video-studio audio download <job-id> output.mp4 -o out.mp4 --yes --json
```

- Every command calls the live HTTP API via `Client` and supports `--json` (single JSON document on stdout) plus global `--idempotency-key`.
- Never prompts when `--yes` / `--no-input` / non-TTY is active; exits with semantic non-zero codes on API, validation, or overwrite errors.

## Tenant media library (`video-studio media`)

Upload and manage reusable tenant images, clips, RGBA logos, and background music tracks over the HTTP API (`/v1/media`), with mandatory rights attestation stored in asset provenance, per-plan quotas, and strict 404 tenant isolation:

```bash
video-studio media upload hero.png --category image --rights-attested --license-basis customer-owned --attested-by "Jane Doe" --tags "hero,intro" --json
video-studio media upload logo.png --category logo --rights-attested --license-basis customer-owned --json
video-studio media upload bed.wav --category music --rights-attested --license-basis cleared-commercial-license --json
video-studio media list [--category image|clip|logo|music] [--tag TAG] [--q TEXT] [--limit 50] [--offset 0] [--json]
video-studio media show <media-id> [--json]
video-studio media download <media-id> -o ./local-copy.png [--json]
video-studio media render "How ocean tides work" --scene-media <img-id> --scene-media <clip-id> --logo-media <logo-id> --music-media <music-id> [--wait] [--json]
video-studio media delete <media-id> [--yes] [--json]
```

- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error.

## Free public tools (`video-studio public-tools`)

Run the four zero-login, per-IP rate-limited search-traffic tools (offline fallback when no LLM key is set; no platform video downloaders per `docs/MEDIA_RIGHTS.md`) and promote outputs into your authenticated tenant workspace (`/v1/public-tools/*`):

```bash
video-studio public-tools catalog [--json]
video-studio public-tools script "How deep-sea vents work" [--duration 45] [--tone cinematic] [--template bold] [--audience "science viewers"] [--save "Vent Script"] [--json]
video-studio public-tools hooks "Vertical video workflows" [--count 5] [--angle curiosity_gap --angle contrarian] [--save "Workflow Hooks"] [--json]
video-studio public-tools safe-zone --box caption:96:980:760:180 [--boxes-file boxes.json] [--image frame.png] [--platform tiktok --platform youtube_shorts] [--threshold 0.025] [--guide-out guide.png] [--save "Safe Zone Audit"] [--json]
video-studio public-tools safe-zone-guide -o guide.png [--box caption:96:980:760:180] [--image frame.png] [--platform tiktok] [--json]
video-studio public-tools subtitles captions.srt --to vtt [--from auto] [-o captions.vtt] [--save "Clean Captions"] [--json]
video-studio public-tools artifacts list [--kind script|hooks|safe_zone|subtitles] [--json]
video-studio public-tools artifacts show <artifact_id> [--json]
video-studio public-tools artifacts save --kind script --title "My Script" --payload-file out.json [--artifact-id pta_custom] [--json]
video-studio public-tools artifacts delete <artifact_id> [--yes] [--json]
```

- Unauthenticated public commands (`catalog`, `script`, `hooks`, `safe-zone`, `safe-zone-guide`, `subtitles`) work with only `--url` / `VS_API_URL` (no API key required) or with an authenticated CLI login.
- Authenticated `artifacts` commands (and `--save`) store outputs under your tenant with strict `404` cross-tenant isolation.
- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error.
- `upload` requires `--rights-attested` and records `license_basis`, `attested_by`, `attested_at`, and optional `attribution` in both the catalog and every `Timeline` asset's `provenance`.
- `render` queues a job via `POST /v1/jobs` using `scene_media_ids`, `logo_media_id`, and `music_media_id`; cross-tenant IDs return `404` (exit code `4`).

## Multi-format & 2K/4K exports (`video-studio exports` & `video-studio export`)

Inspect your plan's export limits (`1080p` / `1440p` 2K / `2160p` 4K, frame rates, and 10–30 min duration caps), re-render a succeeded job at another aspect ratio (`vertical` 9:16, `portrait45` 4:5, `square` 1:1, `landscape` 16:9), resolution (`1080p`, `1440p`/`2k` on `pro`+, `2160p`/`4k` on `business`), and frame rate (`30` or paid-plan `60` fps), with optional animated palette GIF (`preview.gif`) and chroma-key green-screen caption-only MP4 (`captions_greenscreen.mp4`), and inspect or download signed export artifacts (`output.mp4`, `captions.srt`, `captions.vtt`, `preview.gif`, `captions_greenscreen.mp4`) over the HTTP API:

```bash
video-studio exports capabilities [--json] [--quiet]
video-studio exports create <job_id> --preset landscape --resolution 2160p --fps 60 [--gif] [--greenscreen-captions] [--chroma-hex '#00FF00'] [--gif-width 540] [--gif-fps 15] [--gif-max-duration-ms 15000] [--no-wait] [--out videos] [--json]
video-studio exports files <job_id> [--name captions.vtt --name preview.gif] [--download ./out] [--json]
video-studio export <job_id> --preset vertical --resolution 1440p --fps 60 [--gif] [--greenscreen-captions] [--no-wait] [--json]
```

- Resolution & frame-rate plan gates: `free` allows `1080p` at `30` fps (60 s max video); `pro` adds `1440p` (`2k`) and `60` fps (600 s / 10 min max video); `business` adds `2160p` (`4k`) (1800 s / 30 min max video). Disallowed requests receive HTTP `403` (exit code `3`).
- Another tenant's job ID always returns HTTP `404` (exit code `4`) across both `exports create` and `exports files` (checked before plan gating).
- Every `exports` command calls the live HTTP API via `Client`, supports `--json` (single JSON document on stdout, structured error JSON on stderr), never prompts non-interactively, and returns semantic non-zero exit codes on error.

## Magic Clips (`video-studio magic-clips`)

Turn an uploaded long-form video (`video-studio uploads`) into `N` vertical (`1080x1920@30fps`) captioned Short child jobs over `/v1/clips`, with scores and reasons from `clips.py` and clip-seconds quota accounting:

```bash
video-studio magic-clips create <upload-id> [--count 5] [--min 15] [--max 60] [--srt-file talk.srt | --srt TEXT | --segments-file segs.json] [--caption-style pop] [--language en] [--name "Keynote Shorts"] [--yes] [--json]
video-studio magic-clips list [--upload-id <upload-id>] [--batch-id <batch-id>] [--limit 50] [--json]
video-studio magic-clips show <batch-id> [--json]
```

- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout) and `--format jsonl`, never prompts under `--yes`/`--no-input`/non-TTY, and returns semantic non-zero exit codes (`4` on 404, `6` on 429 quota/plan cap, `7` on 422 validation).
- `list` and `show` return clips sorted strictly by `score` descending; download individual Shorts with `video-studio show <job-id>`.

## Face-tracking auto-reframe (`video-studio reframe`)

Crop landscape videos to `9:16` (`1080x1920@30fps`) following the active speaker's face (MediaPipe Apache-2.0 when installed, with a built-in active-speaker detector and deterministic center-crop fallback recorded in `verify.json`) over `/v1/reframe`:

```bash
video-studio reframe status --json
video-studio reframe create --upload-id <upload-id> [--detector auto|mediapipe|builtin] [--wait] [--download out.mp4] [--yes] [--json]
video-studio reframe create --job-id <job-id> [--idempotency-key <key>] [--json]
video-studio reframe create --file interview_16_9.mp4 --wait --download short_9_16.mp4 --yes --json
video-studio reframe list [--limit 20] [--before 2026-12-13T00:00:00Z] [--json]
video-studio reframe show <job-id> [--wait-s 30] [--json]
video-studio reframe verify <job-id> [--json]
video-studio reframe download <job-id> [--file output.mp4|verify.json] -o out.mp4 [--yes] [--json]
```

- Every command talks to the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error.

## Multimodal source inputs (`video-studio sources`)

Turn an article URL, PDF upload, social post / thread text, or audio upload into a 1080×1920 captioned video via `POST /v1/jobs` (`source`) and `POST /v1/uploads`:

```bash
video-studio sources url https://example.com/article [--topic TEXT] [--template bold] [--dry-run] [--wait] [--download DIR] [--json]
video-studio sources pdf report.pdf [--topic TEXT] [--template bold] [--wait] [--download DIR] [--json]
video-studio sources pdf --upload-id <upload-id> [--template bold] [--json]
video-studio sources social "1/2 Ship fast.\n\n2/2 Measure results." [--author @creator] [--platform x] [--json]
video-studio sources social --file thread.txt [--json]
video-studio sources audio clip.wav [--language en] [--template bold] [--wait] [--download DIR] [--json]
video-studio sources audio --upload-id <upload-id> [--language en] [--json]
```

- Article URLs are validated through `providers/netguard.py` (public HTTPS only; private/loopback/link-local IPs, credentials, and HTTP URLs are rejected with `422` / exit `7`).
- PDF uploads accept `.pdf` files up to 25 MiB and 50 pages (rejecting active content `/JS`/`/JavaScript`/`/Launch`/`/EmbeddedFile`/`/RichMedia` and encrypted PDFs).
- Articles, PDFs, and social posts are summarized into scenes with matched visuals; audio uploads are transcribed into word-timed captions paired with matched visuals.
- Every subcommand calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), `--idempotency-key`, and `--dry-run`, never prompts when non-TTY / `--no-input` / `--json`, and exits non-zero on error.

## Transcript cuts & configurable filler removal (`video-studio transcript-cuts`)

Inspect per-language filler lexicons, view a finished uploaded-video job's indexed transcript and cut list, dry-run cuts, and queue frame-synced child jobs with deleted words, fillers, retakes, or silences removed (captions and audio stay in sync within one frame):

```bash
video-studio transcript-cuts fillers [--language en|es|fr|de|pt|it|ja] [--json]
video-studio transcript-cuts show <job-id> [--json]
video-studio transcript-cuts preview <job-id> --delete-words 4-6 [--remove-fillers] [--filler-language es] [--filler-word "o sea"] [--replace-default-fillers] [--remove-retakes] [--remove-silences] [--json]
video-studio transcript-cuts apply <job-id> --delete-words 4,5,6 [--delete-range 2000:4000] [--remove-fillers] [--filler-word "basically"] [--no-captions] [--style pop] [--fps 30] [--wait] [--yes] [--json]
```

- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout), never prompts when `--yes` / `--no-input` / non-TTY is active, and exits with semantic non-zero codes on error.

## Brand kits (`video-studio brand-kits`)

Manage tenant-scoped brand kits with RGBA logo watermarks, caption colors and typography, custom `.ttf`/`.otf` fonts, and 0.5–15 s intro/outro video bumpers (`/v1/brand-kits`), then pass `--brand-kit-id <kit_id>` to `video-studio make`:

```bash
video-studio brand-kits list [--json]
video-studio brand-kits default [--json]
video-studio brand-kits show <kit_id|default> [--json]
video-studio brand-kits create "Acme Tech" --default --primary-color "#00F5D4" --stroke-color "#050816" [--logo logo.png --logo-position top-right --logo-opacity 0.85] [--font brand.ttf] [--intro intro.mp4] [--outro outro.mp4] [--json]
video-studio brand-kits update <kit_id> [--name NAME] [--default|--no-default] [--primary-color HEX] [--no-box] [--logo-position POS] [--logo-opacity 0.85] [--clear-logo|--clear-font|--clear-intro|--clear-outro] [--json]
video-studio brand-kits set-logo <kit_id> logo.png [--position top-left|top-right|bottom-left|bottom-right|top-center] [--opacity 0.85] [--scale 0.18] [--margin 48] [--json]
video-studio brand-kits set-font <kit_id> brand.ttf [--json]
video-studio brand-kits set-intro <kit_id> intro.mp4 [--json]
video-studio brand-kits set-outro <kit_id> outro.mp4 [--json]
video-studio brand-kits delete <kit_id> [--yes] [--json]
```

- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error.
## Per-job visual style presets & model quality tiers (`video-studio visual-styles`)

Inspect built-in visual styles (`photorealistic`, `anime`, `watercolor`, `claymation`, `cinematic`, `comic`, `3d-render`, `oil-painting`, `minimalist`, `retro-pixel`), manage tenant-owned custom visual style presets, inspect fal.ai quality tiers (`standard`, `high`, `ultra`) with their mapped models and per-job caps, and pass `--visual-style` and `--quality-tier` on `make`, `batch`, `estimate`, `drafts render`, and `presets create|update`:

```bash
video-studio visual-styles list [--origin builtin|tenant] [--json]
video-studio visual-styles tiers [--json]
video-studio visual-styles show <id-or-slug> [--json]
video-studio visual-styles create studio-noir --name "Studio Noir" --prompt-suffix "high contrast noir ink" --default-quality-tier high --json
video-studio visual-styles update studio-noir --prompt-suffix "chiaroscuro noir cinema" --json
video-studio visual-styles delete studio-noir --yes --json
video-studio make "How tides work" --visuals ai --visual-style anime --quality-tier high --no-wait --json
```

- Every command calls the live HTTP API via `Client`, supports `--json` / `--format table|json|jsonl` / `--quiet`, never prompts when `--yes` / `--no-input` / non-TTY is active, and exits non-zero on error.
- Another tenant's custom visual style ID returns HTTP 404 (exit code `4`).
## Auto B-roll for uploaded footage (`video-studio broll`)

Plan, composite, and inspect multi-layout auto/manual B-roll (`cover`, `split-50` / `split_50_50`, `pip` / `pip-br`, `pip-tr`, `split-35`, `rounded`) inserted over uploaded talking-head footage with full canonical `timeline.json` provenance over the HTTP API (`/v1/broll/*`):

```bash
video-studio broll layouts --json
video-studio broll plan <upload_id> --frequency 60 --layout cover --layout-cycle cover,split_50_50,pip --words-file words.json --json
video-studio broll compose <upload_id> --frequency 60 --layout cover --layout-cycle cover,split_50_50,pip --manual-file inserts.json --idempotency-key broll-1 --wait --download ./out --json
video-studio broll manifest <job_id> --json
```

- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts on non-TTY, and exits with semantic non-zero codes (`4` on 404/cross-tenant, `7` on 422, `5` on 409).
- Upload tenant B-roll library clips first with `video-studio assets upload <clip.mp4> --tags ocean,waves --license CC0` or pin ready video uploads per insert via `asset_upload_id`.
## Scene editor (`video-studio scene-editor`)

Inspect scenes, reorder scenes, replace one scene's visual with a ready tenant upload, regenerate one scene from a new prompt, apply compound atomic edits, and inspect the verified version history (`v1..vK`) over the HTTP API (`/v1/jobs/{id}/scenes`, `/v1/jobs/{id}/versions`):

```bash
video-studio scene-editor list <job_id> [--json]
video-studio scene-editor reorder <job_id> --order 2,0,1 [--wait] [--json]
video-studio scene-editor replace <job_id> --scene 1 --upload-id <upload_id> [--motion zoom_out] [--wait] [--json]
video-studio scene-editor regenerate <job_id> --scene 2 --prompt "Neon skyline" [--motion zoom_in] [--wait] [--json]
video-studio scene-editor edit <job_id> --ops @ops.json [--wait] [--json]
video-studio scene-editor versions <job_id> [--json]
```

- Every command calls the live HTTP API via `Client`, supports `--json` (exactly one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / non-TTY is active, and exits with semantic non-zero codes on error.
- Unchanged visual and audio assets are hardlinked into the child job without regeneration, and `versions` verifies the tamper-evident lineage hash chain across every generation.

## Team workspaces, invites, server-side sessions, and OIDC SSO (`video-studio team`)

Manage workspace membership roles (`owner`, `editor`, `viewer`), email invitations, server-side `vs_session` sessions (replacing raw API-key cookies), multi-workspace listings, and business-plan OIDC SSO over the HTTP API (`/v1/team/*`, `/v1/auth/sessions*`, `/v1/auth/invites/accept`, `/v1/auth/oidc/*`):

```bash
video-studio team workspace --json                                                    # workspace summary & live counts
video-studio team workspaces --json                                                   # workspaces the user belongs to
video-studio team members list --json                                                 # list members & roles
video-studio team members show <user_id> --json                                       # inspect one member
video-studio team members set-role <user_id> --role editor --json                     # change member role (owner)
video-studio team members remove <user_id> --yes --json                               # remove member & revoke sessions
video-studio team invites create --email dev@example.com --role editor --json            # create email invite (owner)
video-studio team invites list [--status pending|accepted|revoked|expired] --json     # list invites (owner)
video-studio team invites show <invite_id> --json                                     # inspect one invite
video-studio team invites revoke <invite_id> --yes --json                             # revoke pending invite (owner)
video-studio team invites accept --token <vsi_...> --password <pw> --yes --json       # accept invite token
video-studio team sessions create --json                                              # exchange credentials for server session
video-studio team sessions list [--user-id <uuid>] [--include-revoked] --json         # list active server sessions
video-studio team sessions revoke <session_id> --yes --json                           # revoke one server session
video-studio team sessions revoke-all [--user-id <uuid>] [--all-tenant] --yes --json  # revoke sessions in bulk
video-studio team sso show --json                                                     # read OIDC config (no secret)
video-studio team sso set --slug acme --issuer https://idp.acme.com --client-id vs --allowed-domain acme.com --json
video-studio team sso start --slug acme [--return-to /] --json                        # start OIDC PKCE login flow
video-studio team sso delete --yes --json                                             # remove OIDC config (owner)
```

- Every command calls the live HTTP API via `Client`, emits one valid JSON document on stdout under `--json`, never prompts when `--yes` / `--no-input` / non-TTY is active, and exits with semantic non-zero exit codes on errors (e.g., `3` for `403` role or plan violations, `4` for cross-tenant `404`).

## Post analytics (`video-studio post-analytics`)

Pull published post metrics from YouTube Analytics API v2, TikTok, and Instagram into A/B experiments and per-post stats over the HTTP API (`/v1/analytics/posts*`, `/v1/experiments/{id}/publications`, `/v1/experiments/{id}/sync-analytics`):

```bash
video-studio post-analytics stats [--days 30] [--platform youtube|tiktok|instagram] [--json]
video-studio post-analytics show <publication_id> [--days 30] [--json]
video-studio post-analytics sync --dry-run [--days 30] [--platform youtube] [--json]
video-studio post-analytics sync --yes [--start-date 2026-12-01 --end-date 2026-12-13] [--publication-id <pub_id>] [--fail-fast] [--json]
video-studio post-analytics bind <experiment_id> --publication <pub_id> --variant A [--json]
video-studio post-analytics list-experiment <experiment_id> [--json]
video-studio post-analytics sync-experiment <experiment_id> --dry-run [--json]
video-studio post-analytics sync-experiment <experiment_id> --yes [--days 30] [--platform youtube] [--fail-fast] [--json]
```

- Live pulls (`sync`, `sync-experiment`) require explicit `--yes` to authorize external platform API calls (or `--dry-run` to preview eligible publications without network requests). Missing both exits with code `2` without prompting.
- Synced metrics update daily snapshots idempotently (`source="auto_sync"`) while leaving manual observations (`video-studio experiment record`) untouched.
- Honest CTR: `ctr` is computed strictly from real impression-backed platform rows and is `null` (`n/a`) whenever a platform omits impressions.
- Another tenant's experiment or publication ID always returns HTTP `404` (exit code `4`).

## YouTube Analytics (`video-studio youtube-analytics`)

Ingest and inspect job-linked YouTube Analytics API v2 metrics (views, watch time, average view duration, subscribers gained/lost, and `elapsedVideoTimeRatio` retention curves where available) with strictly separated Shorts vs long-form rollups over `/v1/analytics/youtube*`:

```bash
video-studio youtube-analytics list [--video-format short|long_form] [--job-id <id>] [--publication-id <id>] [--channel-id <id>] [--start-date YYYY-MM-DD] [--end-date YYYY-MM-DD] [--limit 100] [--json]
video-studio youtube-analytics summary [--channel-id <id>] [--start-date YYYY-MM-DD] [--end-date YYYY-MM-DD] [--json]
video-studio youtube-analytics job <job_id> [--json]
video-studio youtube-analytics show <record_id> [--json]
video-studio youtube-analytics ingest --dry-run [--days 28] [--job-id <id>] [--channel-id <id>] [--json]
video-studio youtube-analytics ingest --yes [--start-date 2026-12-01 --end-date 2026-12-13] [--publication-id <id>] [--job-id <id>] [--no-retention] [--fail-fast] [--json]
video-studio youtube-analytics definitions [--json]
```

- Live ingestion (`ingest`) requires explicit `--yes` to authorize calls to YouTube Analytics API v2 (or `--dry-run` to preview targets and format classification without external network calls). Missing both exits with code `2` without prompting.
- Re-ingesting the same `(tenant, external_video_id, period_start, period_end)` window updates metrics, retention curve, retrieval time, and metric definitions in-place while preserving `record_id` (idempotent).
- Shorts vs long-form stay strictly separated in `summary.shorts` and `summary.long_form`; Shorts always keep `impressions: null` and `impressions_ctr: null`, and long-form never synthesizes CTR from `views / impressions` or defaults missing CTR to `0.0`.
- Another tenant's `job_id`, `publication_id`, `channel_id`, or `record_id` always returns HTTP `404` (exit code `4`).

## Retention at timeline events (`video-studio retention-timeline`)

Configure per-format hook/opening retention window specs (never hardcoded constants) and deterministically map authorized retention curves onto production timeline scenes or shots over `/v1/analytics/retention/*`:

```bash
video-studio retention-timeline definitions [--json]
video-studio retention-timeline format-specs list [--json]
video-studio retention-timeline format-specs show <format_key> [--json]
video-studio retention-timeline format-specs set <format_key> --hook-window-s 3.0 [--opening-window-s 10.0] [--description "..."] [--json]
video-studio retention-timeline format-specs delete <format_key> --yes [--json]
video-studio retention-timeline map --record-id <record_id> --format-key short [--json]
video-studio retention-timeline map --external-video-id <id> --format-spec-file spec.json --events-file events.json --retention-file ret.json --duration-ms 30000 --retrieved-at 2026-12-13T18:00:00+00:00 [--json]
video-studio retention-timeline map --record-id <record_id> --format-key short --retention-unavailable [--json]
video-studio retention-timeline list [--job-id <id>] [--publication-id <id>] [--format-key <key>] [--retention-status available|unavailable] [--external-video-id <id>] [--limit 100] [--json]
video-studio retention-timeline show <snapshot_id> [--json]
video-studio retention-timeline job <job_id> [--json]
video-studio retention-timeline delete <snapshot_id> --yes [--json]
```

- Hook windows are strictly per-format settings from a saved `format_key`, an inline `--format-spec-file` (supporting both direct format specs and `intel.format_spec` JSON), or a tenant `--intel-format-spec-id`.
- Points beyond `video_duration_ms` or with negative time are rejected with HTTP `422` (exit code `7`).
- Missing retention curves are stored explicitly as `retention_status: "unavailable"` with `null` ratios (never `0.0`), while preserving `retrieved_at` and `metric_definitions`.
- Destructive deletes require `--yes` (exiting `2` without prompting otherwise); cross-tenant lookups return `404` (exit code `4`).

## Repeatable Playwright demo capture (`video-studio demo-capture`)

Capture scripted product workflows against deterministic synthetic fixtures (`@synthetic.invalid` / `@example.test`, zero live credentials), fail visibly with high-contrast red-bannered `diagnostic_frame.png` + `failure_report.json` on broken assertions, keep target controls 100% inside the `1080x1920` vertical frame, sync narration & captions, and record canonical `Timeline` `Asset` `Provenance` over `/v1/demo-captures/*`:

```bash
video-studio demo-capture fixture --seed 42 --json
video-studio demo-capture script --seed 42 -o capture_runner.mjs --yes --json
video-studio demo-capture plan-crop --boxes-file boxes.json --safe-margin 48 --json
video-studio demo-capture run --seed 42 --download-vertical demo_vertical.mp4 --yes --json
video-studio demo-capture list --limit 20 --json
video-studio demo-capture show <run_id> --json
video-studio demo-capture timeline <run_id> --variant vertical -o timeline.json --yes --json
video-studio demo-capture verify <run_id> --json
video-studio demo-capture download <run_id> diagnostic_frame.png -o failure.png --yes --json
```

- Every command calls the real HTTP API via `Client`, supports `--json` (one JSON document on stdout), never prompts when `--yes` / `--no-input` / non-TTY is active, and exits non-zero on error.
- Cross-tenant run IDs and traversal/symlink artifact probes always return HTTP `404` (exit code `4`).
- MCP tools: `demo_capture_fixture`, `demo_capture_script`, `demo_capture_run`, `list_demo_capture_runs`, `get_demo_capture_run`, `get_demo_capture_timeline`, `get_demo_capture_verify`.

## General research sources & originality (`video-studio sources`)

Fetch approved public HTTPS web pages and RSS/Atom feeds with SSRF, size, redirect, and timeout limits, verify claim-to-source links (verbatim excerpts, SHA-256 checksums, retrieval timestamps), and run channel-history repetition and source-copy originality checks over the HTTP API (`/v1/research/sources*`, `/v1/research/claims/verify`, `/v1/research/originality/check`):

```bash
video-studio sources fetch https://reuters.com/article --allow-domain reuters.com [--channel <channel-id>] [--kind web_page|feed] [--max-bytes 2000000] [--max-redirects 3] [--timeout-s 15] --json
video-studio sources list [--channel <channel-id>] [--kind web_page|feed_entry] [--limit 50] --json
video-studio sources show <source-id> --json
video-studio sources delete <source-id> --yes --json
video-studio sources verify-claims --claims-file claims.json [--source-id <id>] [--strict] --json
video-studio sources check-originality --title "Ocean currents" --hook "Deep currents move heat." --script-file script.txt [--channel <channel-id>] [--source-id <id>] [--strict] --json
```

- Every command calls the real HTTP API via `Client`, supports `--json` (single JSON document on stdout, structured error JSON on stderr), never prompts when `--yes` / `--no-input` / non-TTY is active, and returns semantic non-zero exit codes on error or `--strict` failure.
- Tenant isolation is enforced on every call: another tenant's `channel_id` or `source_id` returns HTTP `404` (exit code `4`).
## Multi-speaker podcast/dialogue & AI news scripts (`video-studio dialogues`)

Create, inspect, edit, delete, and render multi-speaker podcast/dialogue videos (distinct per-speaker voices and optional speaker caption labels) and source-cited AI news briefings (inline public `https://` sources or SSRF-guarded RSS/Atom feeds with automatic `Sources:` citations in `description.txt`, `metadata.json`, and a closing `Sources` card) over `/v1/dialogues`:

```bash
video-studio dialogues voices [--json]
video-studio dialogues create "Why solar microgrids scale" --mode dialogue [--speakers-file speakers.json] [--markup-file script.txt | --turns-file turns.json] [--turn-count 6] [--json]
video-studio dialogues create "Solid-state battery progress" --mode news [--sources-file sources.json] [--feed-url https://news.example.com/rss.xml] [--json]
video-studio dialogues list [--mode dialogue|news] [--limit 50] [--json]
video-studio dialogues show <dialogue_id> [--json]
video-studio dialogues edit <dialogue_id> [--title "New Title"] [--speakers-file speakers.json] [--turns-file turns.json | --markup-file script.txt] [--sources-file sources.json] [--json]
video-studio dialogues render <dialogue_id> [--template bold] [--visuals stock|ai] [--speaker-labels|--no-speaker-labels] [--wait|--no-wait] [--out videos] [--json]
video-studio dialogues delete <dialogue_id> [--yes] [--json]
```

- Custom/cloned `voicebox:` speaker voices require an explicit `consent_attestation` (at least 10 characters confirming the voice owner's permission).
- News mode requires at least one public `https://` source (via `--sources-file` or `--feed-url`); `http://`, `javascript:`, localhost, and private/link-local addresses are rejected (`422`).
- Every command calls the HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / non-TTY is active, and returns non-zero on error. Another tenant's dialogue ID always returns `404`.
## Motion-graphics scenes (`video-studio motion-graphics`)

Create, validate, preview, and render animated text and diagram motion-graphics scenes (`kinetic_text`, `diagram`, `bar_chart_d3`, `counter`, `filmstyles`, `pixelfx`, `three_title`) over the HTTP API (`/v1/motion-graphics/*`):

```bash
video-studio motion-graphics templates [--json]
video-studio motion-graphics template <template_id> [--json]
video-studio motion-graphics validate <spec.json | '{...}' | -> [--json]
video-studio motion-graphics create --name "Intro Card" --spec scene.json [--description "..."] [--json]
video-studio motion-graphics list [--template kinetic_text|diagram|...] [--limit 50] [--json]
video-studio motion-graphics show <scene_id> [--json]
video-studio motion-graphics update <scene_id> [--name NAME] [--description DESC] [--spec scene.json] [--json]
video-studio motion-graphics delete <scene_id> [--yes] [--json]
video-studio motion-graphics preview <scene_id> [--t 1.0] [-o preview.png] [--yes] [--json]
video-studio motion-graphics render <scene_id> [--renderer auto|pillow|chromium] [--audio-cue auto|whoosh|pop|hit|typewriter|ui_click|riser|silent] [-o output.mp4] [--yes] [--json]
video-studio motion-graphics download <scene_id> <output.mp4|preview.png> -o <path> [--yes] [--json]
```

- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / non-TTY is active, and exits with non-zero codes on error (`validate` exits `7` when invalid).
- Rendered MP4s default to `1080x1920` 30 fps H.264 `yuv420p` + synthesized AAC stereo audio verified by `ffprobe`, with strict `404` tenant isolation across every scene and artifact route.
## Example gallery & remixes (`video-studio gallery`)

Browse Video Studio-owned curated sample showcase projects (every asset carries verified first-party provenance), build `'Use this'` prefill payloads (`topic`, `template`, `voice`, `script`), download deterministic `540x960` posters or verified `1080x1920` sample MP4s, and manage tenant-isolated remix projects over `/v1/gallery`:

```bash
video-studio gallery list [--category stem_explainer] [--template cinematic] [--json]
video-studio gallery show <sample_id> [--json]
video-studio gallery poster <sample_id> -o poster.png [--json]
video-studio gallery video <sample_id> -o sample.mp4 [--json]
video-studio gallery use <sample_id> [--topic "..."] [--template minimal] [--voice af_sky] [--save-remix] [--title "..."] [--json]
video-studio gallery remix list [--json]
video-studio gallery remix create <sample_id> [--title "..."] [--topic "..."] [--template minimal] [--voice af_sky] [--json]
video-studio gallery remix show <remix_id> [--json]
video-studio gallery remix update <remix_id> [--title "..."] [--topic "..."] [--template minimal] [--voice af_sky] [--script "..."] [--json]
video-studio gallery remix render <remix_id> [-o remix.mp4] [--json]
video-studio gallery remix download <remix_id> -o remix.mp4 [--json]
video-studio gallery remix verify <remix_id> [--json]
video-studio gallery remix delete <remix_id> [--yes] [--json]
```

- Every command calls the live HTTP API via `Client`, supports `--json` (one valid JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error (`4` for `404`, `7` for `422`, `3` for `401`).
- Tenant isolation: another tenant's remix ID returns HTTP `404` (exit code `4`) across every `gallery remix` command.
- MCP tools: `list_gallery_samples`, `get_gallery_sample`, `prefill_gallery_sample`, `create_gallery_remix`, `list_gallery_remixes`, `get_gallery_remix`, `update_gallery_remix`, `delete_gallery_remix`, `render_gallery_remix`, `get_gallery_remix_verify`.
## Automation integrations (`video-studio integrations`)

Export and validate Zapier, Make, and n8n connector definitions, verify `X-VS-Signature` webhook payloads, and manage tenant-isolated REST Hook subscriptions over the HTTP API (`/v1/integrations/*` and `/v1/webhooks/subscriptions*`; see [docs/INTEGRATIONS.md](INTEGRATIONS.md)):

```bash
video-studio integrations connectors [--json]
video-studio integrations export <zapier|make|n8n> [--base-url https://studio.example.com] [-o ./out] [--json]
video-studio integrations validate [--base-url https://studio.example.com] [--json]
video-studio integrations verify-webhook --signature "t=...,v1=..." (--body JSON | --body-file payload.json) [--tolerance 300] [--json]
video-studio integrations subscriptions list [--connector zapier|make|n8n] [--json]
video-studio integrations subscriptions create --connector <zapier|make|n8n> --target-url https://... [--event job.succeeded] [--json]
video-studio integrations subscriptions show <subscription_id> [--json]
video-studio integrations subscriptions delete <subscription_id> [--yes] [--json]
video-studio integrations subscriptions deliveries <subscription_id> [--json]
video-studio integrations subscriptions test <subscription_id> [--yes] [--json]
```

- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error.
- `subscriptions create` requires a tenant signing secret (`video-studio webhooks secret create`) and a public HTTPS URL (`422` otherwise); another tenant's subscription ID always returns `404` (exit code `4`).
## Trend, reference profiles, and idea research (`video-studio intel`)

Measure a reference video's pace, shot-length distribution, WPM, chapters, and geometry into `profile.json`, extract reusable format profiles, suggest video topics from official YouTube Data API v3 search with explicit source attribution, discover breakout outlier videos, inspect reference videos, monitor daily YouTube API quota, and configure a tenant-owned sealed YouTube Data API key over the HTTP API (`/v1/intel/*`):

```bash
video-studio intel profile <url|file> [--captions-file captions.vtt] [--chapters-file chapters.json] [--scene-threshold 0.30] [--out profile.json] [--no-wait] --json
video-studio intel profiles list [--limit 20] --json
video-studio intel profiles show <profile_id> [--out profile.json] --json
video-studio intel profiles delete <profile_id> --yes --json

video-studio intel format-profiles analyze (--reference-profile-id <id> | --transcript "..." | --transcript-file transcript.txt) [--url-or-id <yt>] --json
video-studio intel format-profiles list [--limit 20] --json
video-studio intel format-profiles show <profile_id> --json

video-studio intel topic-demand "hand tool joinery" "woodworking bench" [--geo US] [--timeframe today_3m] --json
video-studio intel niche "woodworking" --seed "joinery" --forbid "chainsaw" --json

video-studio intel trends suggest "woodworking tips" "workshop storage" --min-views 10000 --max-topics 10 [--channel-id <uuid>] --json
video-studio intel trends list --json
video-studio intel trends show <report_id> --json
video-studio intel trends delete <report_id> --yes --json

video-studio intel outliers discover "woodworking tips" --per-query 25 --min-views 100000 --shorts include --json
video-studio intel outliers list --json
video-studio intel outliers show <report_id> --json
video-studio intel outliers delete <report_id> --yes --json

video-studio intel reference "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --json
video-studio intel quota --json
video-studio intel youtube-key set --key-file ./yt.key --json
video-studio intel youtube-key clear --yes --json
```

- Every command calls the live HTTP API via `Client` (no local DB shortcuts), supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / non-TTY is active, and exits with semantic non-zero codes on error.
- Every suggested topic includes explicit `source` attribution (`provider`, `license_type`, `video_id`, `video_url`, `channel_title`, `views`, `outlier_score`, `views_per_sub`).
- `video-studio intel profile <url|file>` uploads local files via `/v1/uploads` or submits remote URLs to `POST /v1/intel/reference-profiles`, waits for the `reference_profile` job to complete (unless `--no-wait`), fetches the measured profile via `GET /v1/intel/reference-profiles/{id}`, and writes `profile.json` (`--out` changes the path; `--no-write` skips writing).
- Reference profiles, format profiles, trend reports, and outlier reports are strictly tenant-isolated (another tenant's key receives `404` / exit code `4`).
- Saved trend and outlier reports are strictly tenant-isolated (another tenant's key receives `404` / exit code `4`) and expire after 30 days per YouTube API Services policy.

## Free public tools (`video-studio public-tools`)

Run the four zero-login, per-IP rate-limited search-traffic tools (offline fallback when no LLM key is set; no platform video downloaders per `docs/MEDIA_RIGHTS.md`) and promote outputs into your authenticated tenant workspace (`/v1/public-tools/*`):

```bash
video-studio public-tools catalog [--json]
video-studio public-tools script "How deep-sea vents work" [--duration 45] [--tone cinematic] [--template bold] [--audience "science viewers"] [--save "Vent Script"] [--json]
video-studio public-tools hooks "Vertical video workflows" [--count 5] [--angle curiosity_gap --angle contrarian] [--save "Workflow Hooks"] [--json]
video-studio public-tools safe-zone --box caption:96:980:760:180 [--boxes-file boxes.json] [--image frame.png] [--platform tiktok --platform youtube_shorts] [--threshold 0.025] [--guide-out guide.png] [--save "Safe Zone Audit"] [--json]
video-studio public-tools safe-zone-guide -o guide.png [--box caption:96:980:760:180] [--image frame.png] [--platform tiktok] [--json]
video-studio public-tools subtitles captions.srt --to vtt [--from auto] [-o captions.vtt] [--save "Clean Captions"] [--json]
video-studio public-tools artifacts list [--kind script|hooks|safe_zone|subtitles] [--json]
video-studio public-tools artifacts show <artifact_id> [--json]
video-studio public-tools artifacts save --kind script --title "My Script" --payload-file out.json [--artifact-id pta_custom] [--json]
video-studio public-tools artifacts delete <artifact_id> [--yes] [--json]
```

- Unauthenticated public commands (`catalog`, `script`, `hooks`, `safe-zone`, `safe-zone-guide`, `subtitles`) work with only `--url` / `VS_API_URL` (no API key required) or with an authenticated CLI login.
- Authenticated `artifacts` commands (and `--save`) store outputs under your tenant with strict `404` cross-tenant isolation.
- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error.

## Music videos with beat & lyric sync (`video-studio music-videos`)

Create and render beat-synced music videos (`/v1/music-videos`) whose scene cuts land on `librosa` (ISC) detected beats within one frame and whose lyric captions are timed per word by local ASR (`faster-whisper`):

```bash
video-studio music-videos capabilities --json
video-studio music-videos list [--limit 50] [--json]
video-studio music-videos create "Neon Pulse" --audio-media-id <media_id> [--scene-media-id <img1> --scene-media-id <img2>] [--cut-every-n-beats 2] [--fps 30] [--caption-style sweep] [--sync-lyrics] [--json]
video-studio music-videos create "Licensed Groove" --licensed-track-id <track_id> [--json]
video-studio music-videos show <music_video_id> [--json]
video-studio music-videos update <music_video_id> [--cut-every-n-beats 4] [--caption-style pop] [--transition fade] [--json]
video-studio music-videos analyze <music_video_id> [--cut-every-n-beats 2] [--fps 30] [--json]
video-studio music-videos sync-lyrics <music_video_id> [--language en] [--json]
video-studio music-videos beats <music_video_id> [--json]
video-studio music-videos lyrics <music_video_id> [--export-format json|srt|vtt] [-o lyrics.srt] [--json]
video-studio music-videos render <music_video_id> [--caption-style sweep] [--resync-lyrics] [--idempotency-key <key>] [--wait] [--download ./out] [--json]
video-studio music-videos delete <music_video_id> [--yes] [--json]
```

- Requires rights-attested tenant music (`video-studio media upload song.wav --category music --rights-attested`) or a licensed track from the effects library.
- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error.

## Google Drive folder automation (`video-studio gdrive`)

Connect a tenant-owned Google Drive OAuth account restricted strictly to the least-privilege `https://www.googleapis.com/auth/drive.file` scope, watch an input/output folder pair to automatically catalog and queue jobs for new videos, and write finished renders back to the output folder after explicit approval (`/v1/gdrive/*`):

```bash
video-studio gdrive authorize-url --client-id <id> --redirect-uri https://app.example.com/callback --state <csrf> --code-challenge <pkce> [--json]
video-studio gdrive connections create --token-file ~/.config/gdrive.tok [--refresh-token-file ~/.config/gdrive.ref] [--email ops@example.com] [--verify-remote-scopes] [--json]
video-studio gdrive connections list [--json]
video-studio gdrive connections show <connection_id> [--json]
video-studio gdrive connections update <connection_id> --token-stdin [--verify-remote-scopes] [--json]
video-studio gdrive connections delete <connection_id> [--yes] [--json]
video-studio gdrive watches create --connection-id <conn_id> --input-folder <in_id> --output-folder <out_id> [--name "Daily Intake"] [--template bold] [--clips 3] [--json]
video-studio gdrive watches list [--json]
video-studio gdrive watches show <watch_id> [--json]
video-studio gdrive watches update <watch_id> [--name NAME] [--template bold] [--pause|--resume] [--json]
video-studio gdrive watches delete <watch_id> [--yes] [--json]
video-studio gdrive watches sync <watch_id> [--verify-remote-scopes] [--license-basis customer-owned] [--json]
video-studio gdrive items list [--watch-id <watch_id>] [--json]
video-studio gdrive items show <item_id> [--json]
video-studio gdrive items writeback <item_id> --approve [--no-captions] [--include-manifest] [--verify-remote-scopes] [--json]
```

- OAuth tokens are never passed in argv: supply `--token-file PATH` or `--token-stdin`.
- Writeback requires explicit approval (`--approve` or `--yes` in non-interactive/JSON mode).
- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error.

## Consistent characters (`video-studio characters`)

Create, train once, inspect, and reuse tenant-owned consistent characters across video jobs (`/v1/characters`, backed by VS-14 SVG rigs + pose sheets, VS-15 doodle character-lock sheets, and consented photo reference packs):

```bash
video-studio characters rigs [--json]
video-studio characters list [--json]
video-studio characters show <character_id> [--json]
video-studio characters create "Captain Bobbin" --kind rig --rig-id bobbin [--appearance-notes "..."] [--default-voice VOICE] [--train] [--json]
video-studio characters create "Jane Presenter" --kind photo_reference --real-person --consent-who "Jane" --consent-when 2026-12-13T10:00:00Z --consent-scope "Brand videos" --reference front.png [--train] [--json]
video-studio characters update <character_id> [--name NAME] [--description TEXT] [--appearance-notes TEXT] [--default-voice VOICE] [--json]
video-studio characters add-reference <character_id> photo.png [--label front] [--json]
video-studio characters set-rig <character_id> --svg character.svg --manifest rig.json [--json]
video-studio characters train <character_id> [--force] [--json]
video-studio characters pose-sheet <character_id> -o pose_sheet.png [--json]
video-studio characters render-job <character_id> "How clouds form" [--template bold] [--script TEXT] [--voice VOICE] [--idempotency-key KEY] [--json]
video-studio characters delete <character_id> [--yes] [--json]
```

## Photo-to-effect clips (`video-studio photo-effects`)

Render verified 1080x1920 (or 4:5, 1:1, 16:9) H.264 + AAC playable MP4 clips from one still photo, media library image, or trained character using the canonical motion renderer (`/v1/photo-effects`):

```bash
video-studio photo-effects presets [--json]
video-studio photo-effects create --image portrait.png --effect parallax_drift --duration 4.0 --aspect vertical --caption "Launch Day" --real-person --consent-who "Jane" --consent-when 2026-12-13T10:00:00Z --consent-scope "Promo clip" [--download out.mp4] [--json]
video-studio photo-effects create --character-id <character_id> --effect noir_push --duration 3.0 [--download out.mp4] [--json]
video-studio photo-effects list [--json]
video-studio photo-effects show <clip_id> [--json]
video-studio photo-effects download <clip_id> [--file output.mp4|verify.json] -o out.mp4 [--json]
video-studio photo-effects delete <clip_id> [--yes] [--json]
```

- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error.
## Long-form 16:9 jobs (`video-studio longform`)

Inspect plan long-form policy and duration caps (governed by `docs/DECISIONS.md` and `VS_MAX_VIDEO_SECONDS_<PLAN>`), list 16:9 long-form templates (built-in + tenant custom), dry-run validate orientation/duration/quotas, queue and cancel multi-minute 16:9 jobs (pipeline or chaptered), inspect `verify.json`, and download verified outputs over `/v1/longform/*`:

```bash
video-studio longform policy --json
video-studio longform templates --json
video-studio longform validate --template landscape-explainer --orientation 16:9 --duration 300 --json
video-studio longform create --template landscape-explainer --topic "Distributed worker queues" --duration 240 [--idempotency-key ep-001] [--wait] --json
video-studio longform create --spec episode.json --json
video-studio longform list [--limit 20] [--status queued|running|succeeded|failed|cancelled] --json
video-studio longform show <job_id> --json
video-studio longform cancel <job_id> --yes --json
video-studio longform verify <job_id> --json
video-studio longform download <job_id> --file output.mp4 -o episode.mp4 --yes --json
```

- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes (`3` for `403`, `4` for `404`, `6` for `429`, `7` for `422`).
- 9:16 short templates (`bold`, `minimal`, `karaoke`, `calm`, `vintage-film`, `vhs`, `cinematic`) stay unchanged and are refused for 16:9 / long-form requests (`422`).
- Plans whose `max_video_seconds` is capped at shorts length (`free` = 60 s per `docs/DECISIONS.md`) receive `403` on long-form creation; `pro` (600 s) and `business` (1800 s) enforce `max_video_seconds`, `max_concurrent_jobs`, and `monthly_render_seconds` quotas.
- MCP tools: `get_longform_policy`, `list_longform_templates`, `validate_longform_job`, `create_longform_job`, `list_longform_jobs`, `get_longform_job`, `cancel_longform_job`, `get_longform_verify`.

## Talking AI avatar presenters (`video-studio avatars`)

Create and render talking AI avatar presenter scenes with commercially licensed stock avatars or consented tenant-private custom avatars, audio-driven lip-sync, mandatory AI-generated disclosure metadata + visual watermark, anti-impersonation enforcement, and strict 404 cross-tenant isolation over `/v1/avatars/*`:

```bash
video-studio avatars stock --json
video-studio avatars stock-show aria-studio --json
video-studio avatars providers --json
video-studio avatars provider-set musetalk_http --base-url https://lipsync.example.com --api-key "$KEY" --approve-live --cost-per-minute 0.15 --json
video-studio avatars provider-delete musetalk_http --yes --json
video-studio avatars custom-create --name "Alex Presenter" --image portrait.png --license-attestation "Owned studio portrait for commercial use" --subject-name "Alex Rivera" --attested-by "Alex Rivera" --attested-at 2026-12-13T12:00:00Z --consent-scope "Recorded consent for commercial talking avatar videos" --json
video-studio avatars custom-list --json
video-studio avatars custom-show <avatar_id> --json
video-studio avatars custom-delete <avatar_id> --yes --json
video-studio avatars create --avatar aria-studio --title "Q4 Update" --script "Welcome to our Q4 product update." --provider native_lipsync --json
video-studio avatars list --json
video-studio avatars show <scene_id> --json
video-studio avatars update <scene_id> --title "Q4 Product Launch" --json
video-studio avatars render <scene_id> --json
video-studio avatars disclosure <scene_id> --json
video-studio avatars download <scene_id> --file output.mp4 -o avatar.mp4 --json
video-studio avatars delete <scene_id> --yes --json
```

- Every command calls the real HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / non-TTY is active, and exits non-zero on error.
- Commercial-license models only (`native_lipsync` Apache-2.0, `musetalk_http` MIT, `heygen_api` Commercial API); non-commercial models (`wav2lip`, `sadtalker`) are rejected.
- Custom avatars require recorded consent attestation; `voicebox:` profiles require `--voice-consent` (reusing VS-10-011 rules); public-figure impersonation is prohibited.
- MCP tools: `list_stock_avatars`, `get_stock_avatar`, `list_avatar_providers`, `create_custom_avatar`, `list_custom_avatars`, `get_custom_avatar`, `delete_custom_avatar`, `create_avatar_scene`, `list_avatar_scenes`, `get_avatar_scene`, `update_avatar_scene`, `delete_avatar_scene`, `render_avatar_scene`, `get_avatar_scene_disclosure`.

## Voice Studio (`video-studio voice-studio`)

Tenant-private commercial-licensed voice cloning (self-only with a recorded consent phrase), text-to-voice design, and voice changer over the HTTP API (`/v1/voice-studio/*`):

```bash
video-studio voice-studio models [--capability clone|design|change] [--json]
video-studio voice-studio consent-phrase [--speaker-name "Alex Rivera"] [--json]
video-studio voice-studio list [--kind cloned|designed] [--json]
video-studio voice-studio show <voice-id> [--json]
video-studio voice-studio clone "My Voice" --sample-upload-id <uuid> --consent-upload-id <uuid> \
  --consent-phrase-id <phrase-id> --speaker-name "Alex Rivera" --rights-holder "Alex Rivera" \
  --recorded-transcript "I, Alex Rivera, am the account holder and I authorize Video Studio to clone my voice for my private workspace." \
  --statement "I am the account holder and authorize cloning my own voice." --account-holder [--model openvoice-v2] [--json]
video-studio voice-studio design "Warm Narrator" --description "Warm calm British female documentary narrator" \
  [--model kokoro-design] [--gender female] [--tone warm] [--pitch 1.5] [--pace 0.95] [--json]
video-studio voice-studio update <voice-id> [--name "New Name"] [--pitch 1.0] [--json]
video-studio voice-studio delete <voice-id> --yes [--json]
video-studio voice-studio preview <voice-id> -o preview.wav [--json]
video-studio voice-studio synthesize <voice-id> --text "Welcome to Video Studio." [-o speech.wav] [--json]
video-studio voice-studio change --source-upload-id <uuid> --target-voice custom:<uuid> \
  --speaker-name "Alex Rivera" --rights-holder "Alex Rivera" \
  --statement "I hold voice rights and consent to this voice conversion." [--model openvoice-v2] [--json]
video-studio voice-studio changes [--limit 50] [--json]
video-studio voice-studio change-show <run-id> [--json]
video-studio voice-studio change-download <run-id> -o converted.mp4 [--json]
video-studio voice-studio change-delete <run-id> --yes [--json]
```

- **Commercial licenses only**: only MIT / Apache-2.0 models (`openvoice-v2`, `voicebox-clone`, `qwen3-tts-clone`, `chatterbox-tts`, `kokoro-design`, `qwen3-tts-design`, `voicebox-design`) are permitted; non-commercial models (`xtts-v2`, `fish-speech-cc-by-nc`, etc.) fail with exit code `7` (`HTTP 422`).
- **Self-only cloning & anti-impersonation**: cloning requires `--account-holder`, a server-issued consent phrase (`consent-phrase`), a separate audible consent recording upload, and a matching transcript. Public-figure impersonation is refused across all commands.
- **Tenant privacy & deletion**: cloned and designed voices (`custom:<uuid>`) appear in `GET /v1/voices`, work directly in `video-studio make --voice custom:<uuid>`, return `404` (exit code `4`) to other tenants, and are permanently scrubbed on `delete`.
- **Watermarking & provenance**: every preview, synthesized clip, voice-changer output, and rendered MP4 carries embedded container AI-disclosure metadata, watermark `vs-audio-wm-v1`, and canonical provenance JSON.
## Custom avatar of yourself (`video-studio self-avatars`)

Enroll a tenant-private AI avatar of the account holder strictly from their own recorded video plus a separate audible recorded consent statement, render 9:16 H.264+AAC talking-head MP4s with mandatory AI disclosure watermarks and provenance, and permanently delete all recordings and renders on request over `/v1/self-avatars`:

```bash
video-studio self-avatars consent-template --json
video-studio self-avatars create --name "My Studio Self" --account-holder "Alex Rivera" \
  --video me.mp4 --consent-recording consent.wav --confirm-self \
  --spoken-statement "I, Alex Rivera, consent to creating an AI avatar of myself from my own recording." \
  --rights-confirmation "I own this video recording and my likeness." --json
video-studio self-avatars list [--limit 50] --json
video-studio self-avatars show <avatar_id> --json
video-studio self-avatars update <avatar_id> [--name NAME] [--voice af_bella] [--style studio_clean] [--watermark "AI-GENERATED SELF-AVATAR"] --json
video-studio self-avatars consent <avatar_id> --json
video-studio self-avatars media <avatar_id> <portrait.png|source_video|consent_recording> -o out.png --yes --json
video-studio self-avatars render <avatar_id> --title "Weekly Recap" --script "Welcome back..." [-o out.mp4] --yes --json
video-studio self-avatars renders <avatar_id> [--limit 50] --json
video-studio self-avatars render-show <avatar_id> <render_id> --json
video-studio self-avatars provenance <avatar_id> <render_id> --json
video-studio self-avatars download <avatar_id> <render_id> <output.mp4|preview.png|metadata.json|provenance.json|captions.srt> -o out.mp4 --yes --json
video-studio self-avatars render-delete <avatar_id> <render_id> --yes --json
video-studio self-avatars delete <avatar_id> --yes --json
```

- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error (`4` for `404`, `7` for `422`, `3` for `401`).
- Self-only consent enforcement: `create` requires both a recorded video (video+audio) and a distinct audible consent recording plus `--confirm-self` and a first-person `--spoken-statement`; public figures, third parties, and non-commercial lip-sync models (`wav2lip`, `sadtalker`, `roop`) are rejected with HTTP `422`. Custom `voicebox:` voices reuse the VS-10-011 `--voice-consent` attestation check.
- `delete` permanently removes the avatar record, all render records, source video, consent recording, portrait, and rendered MP4s on disk and returns a JSON deletion receipt. Another tenant's ID always returns `404` (exit code `4`).

## AI music generation (`video-studio music`)

Generate commercial-licensed original instrumental AI music tracks (`/v1/music/*`), inspect commercial model licenses and quotas, estimate spend, download verified WAV audio, save tracks to the Tenant Media Library, and render 9:16 videos with a generated track mixed as the ducked background soundtrack:

```bash
video-studio music models [--json]
video-studio music estimate "uplifting electronic pulse for a tech explainer" [--model procedural-music-v1] [--duration-s 15] [--mood upbeat] [--genre electronic] [--bpm 122] [--json]
video-studio music generate "uplifting electronic pulse for a tech explainer" [--title "Tech Pulse"] [--model procedural-music-v1] [--duration-s 15] [--mood upbeat] [--genre electronic] [--bpm 122] [--seed 42] [--approve-paid] [--no-save-to-library] [--idempotency-key KEY] [-o track.wav] [--json]
video-studio music list [--model MODEL] [--mood MOOD] [--genre GENRE] [--q TEXT] [--limit 50] [--offset 0] [--json]
video-studio music show <track_id> [--json]
video-studio music download <track_id> -o track.wav [--json]
video-studio music save-to-library <track_id> [--json]
video-studio music render <track_id> "How ocean tides work" [--template bold] [--script TEXT|--script-file FILE] [--music-gain-db -18] [--no-music-duck] [--wait] [-o ./out] [--json]
video-studio music delete <track_id> [--yes] [--json]
```

- Only commercial-use models listed in `docs/licenses/AI_MUSIC_MODELS.md` are accepted (non-commercial weights such as Meta MusicGen CC-BY-NC-4.0 are rejected with `422`).
- Paid hosted models require `--approve-paid`, server provider credentials, and operator-configured per-second pricing (`VS_MUSIC_*_USD_PER_SECOND`), and reserve/settle through the shared `agent_ledger`.
- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error.

## Owner-attested YouTube & social link imports (`video-studio link-imports`)

Import videos from YouTube, TikTok, Instagram, X, Vimeo, LinkedIn, Reddit, Twitch, Facebook, or direct HTTPS links **only** when you explicitly attest ownership or licensed rights, with SSRF protection, no-DRM enforcement, dynamic plan limits, stored provenance, and 9:16 captioned rendering over `/v1/link-imports*`:

```bash
video-studio link-imports platforms --json
video-studio link-imports inspect "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --json
video-studio link-imports create "https://www.youtube.com/watch?v=dQw4w9WgXcQ" \
  --rights-attested \
  --rights-statement "I own the copyright to this video and authorize Video Studio to import and process it." \
  --attested-by "creator@example.com" \
  --license-basis owner [--create-project] [--wait] --json
video-studio link-imports list [--status succeeded] [--platform youtube] [--limit 50] --json
video-studio link-imports show <import_id> --json
video-studio link-imports provenance <import_id> --json
video-studio link-imports caption <import_id> [--style pop] [--aspect 9:16] [--wait] [--download ./out] --json
video-studio link-imports delete <import_id> --yes --json
```

- Every command calls the live HTTP API via `Client` (no local DB shortcuts), supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error.
- `create` requires `--rights-attested`, `--rights-statement` (10–1000 chars), and `--attested-by`; server-side validation rejects missing/false attestations (`422`), private/loopback/link-local SSRF URLs (`422`), and DRM-protected media.
- `caption` queues a 9:16 captioned render job whose `timeline.json` and `provenance.json` preserve the exact stored rights attestation statement. Another tenant's key always receives `404` (exit code `4`).

## Storyboard / Production Timeline (`video-studio storyboard`)

Plan every component of a video before rendering (scenes, timecodes, speaker-attributed dialogue, visual assets/layout/crop/motion, typed overlays, caption style, music bed ducking & absolute-timed SFX, and transitions), import/export the 7-column Markdown or CSV scene table, validate with RFC 6901 JSON pointers, approve revisions bound to `content_hash`, and deterministically compile or render via `RenderSpec v1` over `/v1/storyboards`:

```bash
video-studio storyboard schema [-o storyboard-schema.json] --json
video-studio storyboard create ./storyboard.json --json
video-studio storyboard draft --title "Solis Mini Launch" --brief "Pocket solar lantern for dark trails." --json
video-studio storyboard import ./storyboard.md [-f md|csv] [--dry-run] --json
video-studio storyboard list [--limit 50] --json
video-studio storyboard show <storyboard_id> --json
video-studio storyboard validate <storyboard_id> --json
video-studio storyboard validate --file ./storyboard.json --json
video-studio storyboard approve <storyboard_id> [--hash <sha256>] [--notes "LGTM"] --yes --json
video-studio storyboard compile <storyboard_id> [--seed 0] [-o render-spec.json] --json
video-studio storyboard render <storyboard_id> [--seed 0] --yes --json
video-studio storyboard export <storyboard_id> [-f md|csv|json] [-o storyboard.md] --json
video-studio storyboard delete <storyboard_id> --yes --json
```

- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits non-zero on error (`validate` exits `7` when invalid).
- `compile` and `render` require prior human approval on the current `content_hash` (`409` otherwise). Cross-tenant IDs always return `404` (exit code `4`). Details: [docs/STORYBOARD.md](STORYBOARD.md).

## Internet clip sourcing & fair-use guardrails (`video-studio clips search|fetch|list|takedown|policy|plan`)

Search official APIs (YouTube Creative Commons & standard, Wikimedia Commons, NASA/gov public domain, Internet Archive, stock libraries) and optional web video pages, fetch bounded segments under SSRF/DRM/fair-use guardrails into the media library with full provenance, manage takedowns and tenant guardrail policies, and build approval-gated commentary storyboard drafts over `/v1/clips/*` (see [docs/CLIP_SOURCING.md](CLIP_SOURCING.md)):

```bash
video-studio clips search "Artemis rocket launch" [--sources youtube_cc,wikimedia,public_domain,internet_archive] [--cc-only] [--limit 15] [--json]
video-studio clips fetch "https://www.youtube.com/watch?v=..." --in-s 2 --out-s 8 [--channel "NewsDesk"] [--title "Launch Clip"] [--license standard] [--yes] [--json]
video-studio clips list [--use-mode licensed|fair_use_excerpt] [--platform youtube] [--include-taken-down] [--limit 50] [--json]
video-studio clips takedown (--clip-id <uuid> | --url <url> | --domain <domain> | --channel <name>) --reason "Rights holder request" [--claimant "..."] [--no-block-future] [--yes] [--json]
video-studio clips policy [show | set --max-excerpt-seconds 8 --max-unlicensed-ratio 0.25 --reason "Editorial rule" | audit --limit 50] [--yes] [--json]
video-studio clips plan create "Breaking Topic" --brief "Editorial analysis" [--clip-id <uuid>] [--trend-report-id <uuid>] [--realtime] [--json]
video-studio clips plan list [--limit 50] [--json]
video-studio clips plan approve <plan_id> --hash <content_hash> [--queue-render] [--yes] [--json]
```

- Preserves existing `video-studio clips <srt>` (local transcript scan) and `video-studio clips suggest` (`POST /v1/clips/suggest`).
- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / non-TTY is active, and returns semantic non-zero exit codes on error.
- Defaults enforce transformative-commentary guardrails (`<= 10 s` per unlicensed excerpt, `<= 30%` total unlicensed runtime, original commentary + on-screen attribution required, no full reposts, no music-only clips). Policy changes are logged in an immutable audit trail; another tenant's clip, blocked source, or plan returns `404` (exit code `4`).


## Style from URL (`video-studio templates from-url*`)

Extract a reusable VS-08-008 custom template, storyboard skeleton, measurement-cited style report, and 10–15 s placeholder sample from any public video URL (see `docs/STYLE_FROM_URL.md`). Bare `video-studio templates [--json]` continues to list built-in and tenant custom templates.

```bash
video-studio templates from-url "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --name "Explainer Look" --wait --json
video-studio templates from-url-list [--limit 20] --json
video-studio templates from-url-status <style_job_id> [--events] [--wait-s 20] --json
video-studio templates from-url-report <style_job_id> [--markdown] --json
video-studio templates from-url-edit <style_job_id> --name "Renamed Look" --text-color "#FFE600" --wpm 170 --json
video-studio templates from-url-save <style_job_id> [--id my-look] [--name "My Look"] [--overwrite] --json
video-studio templates from-url-rerun <style_job_id> --from-stage synthesize --wait --json
video-studio templates from-url-preview <style_job_id> [--sample] [--out preview.png] --json
video-studio templates from-url-delete <style_job_id> --yes --json
```

- Staged resumable pipeline (`fetch` -> `analyze` -> `synthesize` -> `preview`), draft-tier quota with zero paid model calls, analysis-only temporary downloads deleted after TTL, and strict `404` tenant isolation.


## Channel Studio (`video-studio channel-studio`)

Faceless YouTube channel factory with setup wizard, persistent Channel Brain (style frame + `StyleBible`, narrator voice, 5-beat script template, consistent character), autonomous episode pipeline with style-drift QA and self-review, batch topics, phone-size thumbnail legibility checks, region-targeted edits, and channel art (`/v1/channel-studio`):

```bash
video-studio channel-studio wizard research "animal facts" "stoic philosophy" "science what ifs" [--json]
video-studio channel-studio wizard style-frame --niche "animal facts" --look "stylized 3D animated axolotl in warm underwater light" [--aspect vertical] [--json]
video-studio channel-studio wizard voice-samples --niche "animal facts" --styles calm,playful [--json]
video-studio channel-studio create --slug animal-facts --name "Animal Facts" --niche "animal facts" --style-frame-id <uuid> --voice af_bella --voice-style playful [--character-id <uuid>] [--json]
video-studio channel-studio list [--json]
video-studio channel-studio show <channel_id> [--json]
video-studio channel-studio update <channel_id> [--drift-threshold 0.75] [--max-retries 3] [--json]
video-studio channel-studio delete <channel_id> [--yes] [--json]
video-studio channel-studio art <channel_id> [--cast "Axolotl,Tardigrade,Mantis Shrimp,Wood Frog"] [--json]
video-studio channel-studio episode create <channel_id> --topic "The axolotl can regrow its own legs and heart" [--no-render] [--json]
video-studio channel-studio episode list [--channel-id <channel_id>] [--json]
video-studio channel-studio episode show <episode_id> [--json]
video-studio channel-studio episode approve <episode_id> [--notes "Ready to publish"] [--json]
video-studio channel-studio episode reject <episode_id> [--notes "Redo intro"] [--json]
video-studio channel-studio episode download <episode_id> output.mp4 -o episode1.mp4 [--json]
video-studio channel-studio batch create <channel_id> --topics "Tardigrade in space" "Mantis shrimp punch" "Wood frog freezes" [--render] [--json]
video-studio channel-studio batch list [--channel-id <channel_id>] [--json]
video-studio channel-studio batch show <batch_id> [--json]
video-studio channel-studio packaging generate <episode_id> [--json]
video-studio channel-studio packaging legibility thumb.png --text "IT GREW BACK!" [--json]
video-studio channel-studio packaging edit-region <episode_id> --thumbnail-index 1 --instruction "brighten only the glowing leg" --region bottom_right --operation brighten --strength 1.5 [--json]
```

## Colab GPU compute (`video-studio colab`)

Owner/internal-only Google Colab GPU compute backend (`googlecolab/colab-mcp`) gated behind `VS_COLAB_ENABLED=true`. Consumer Colab is strictly for owner production and R&D (never for serving paying customers). Only audited commercially-licensed open models (`flux.1-schnell`, `wan-2.2-ti2v-5b`, `ltx-video-2b`, etc.) and headless Blender Cycles OptiX are allowed; runtimes auto-disconnect and delete after each job:

```bash
video-studio colab status [--json]
video-studio colab models [--json]
video-studio colab usage [--json]
video-studio colab jobs list [--json]
video-studio colab jobs show <job_id> [--json]
video-studio colab comfyui-image --model flux.1-schnell --prompt "curious axolotl on smooth stone, warm underwater light" --gpu L4 [--json]
video-studio colab comfyui-video --model wan-2.2-ti2v-5b --prompt "slow orbit around glowing axolotl" --gpu L4 [--json]
video-studio colab blender-render --script scene.py --gpu L4 --samples 144 [--json]
video-studio colab disconnect <session_id> [--json]
```

## Researched scripts (`video-studio researched-scripts`)

Generate, verify, rubric-check, inspect, delete, and render cited researched scripts for general science/psychology (or medical) topics over the HTTP API (`/v1/researched-scripts/*`):

```bash
video-studio researched-scripts generate "Why loss aversion shapes everyday choices" --domain general --outline-file outline.json --strict --json
video-studio researched-scripts generate "How the Zeigarnik effect affects memory" --format-profile format.json --study-chapter 1 --source-id web-1 --json
video-studio researched-scripts rubric --run-id <run_id> --strict --json
video-studio researched-scripts rubric --script-file script.json --outline-file outline.json --fact-sheet research.json --json
video-studio researched-scripts list [--status passed|failed] [--domain general|medical] --json
video-studio researched-scripts show <run_id> --json
video-studio researched-scripts render <run_id> --template bold --visuals stock --wait --json
video-studio researched-scripts delete <run_id> --yes --json
```

- Every subcommand calls the live HTTP API via `Client` (no local DB shortcuts), supports `--json` (one valid JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits non-zero on error.
- Scripts may use only claims in the fact sheet, citing study, author, and year whenever the source gives them. Any script that still contains an unsupported claim after one rewrite fails with a clear user-facing reason and cannot be rendered.
- Structure is evaluated against the reference outline (or converted `FormatProfile`) by a structured rubric checking named effect/study placement in the chapters where the reference uses them — never by counting words.

## Opportunity ranker & format cost envelopes (`video-studio opportunities`)

Rank candidate video opportunities against comparable videos (same format, age bucket, and channel scale), stored search-demand series (competition and seasonality), and declared programmatic/generative format cost envelopes over `/v1/intel/format-envelopes` and `/v1/intel/opportunities`:

```bash
video-studio opportunities envelopes set illustrated-explainer --prog-min 5 --prog-max 25 --gen-min 40 --gen-max 120 --preferred-mode programmatic --max-budget 100 --json
video-studio opportunities envelopes list --json
video-studio opportunities envelopes show illustrated-explainer --json
video-studio opportunities envelopes delete illustrated-explainer --yes --json

video-studio opportunities rank --input ./candidates.json [--channel-id <uuid>] [--use-offline-provider] --json
cat ./candidates.json | video-studio opportunities rank --input-stdin --json
video-studio opportunities list --json
video-studio opportunities show <report_id> --json
video-studio opportunities delete <report_id> --yes --json
```

- Every command calls the live HTTP API via `Client` (no local DB shortcuts), supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / non-TTY is active, and exits non-zero on error.
- Candidates whose format declares no cost envelope are returned under `unranked` with `reason: "format declares no cost envelope"`, never defaulted.
- All format envelopes and opportunity ranking reports are strictly tenant-isolated (`404` / exit code `4` across tenants).

## Agentic Director (`video-studio director`)

Run the frontier-model Agentic Director production mode (`/v1/director/runs`) with open task planning, evergreen/cutoff topic gate, pre-narration independent fact-check, code-drawn sandboxed HTML5 Canvas motion graphics (never Remotion), swappable premium generators (Higgsfield, fal.ai, Gemini, owner-only Colab GPU), per-scene audio QC + multi-act ducked mix, pixel vision critic with bounded retries, publish-grade TV-range `yuv420p` `bt709` master kit, and human approval gate:

```bash
video-studio director run "Why the U.S. House has been frozen at 435 seats since 1929" --format 16:9 --duration 300 --style "Editorial Engraving" --budget 10 [--provider fal --provider higgsfield] [--voice-model fal-ai/gemini-tts:gemini-2.5-pro-tts] [--voice Charon] [--music auto|fal|cc0|off] [--offline-fixture] [--json]
video-studio director list [--status awaiting_approval] [--limit 50] [--json]
video-studio director status <run_id> [--events] [--after 0] [--json]
video-studio director log <run_id> [--section all|topic_gate|factcheck|critiques|costs|audio|publish|not_verified] [--json]
video-studio director approve <run_id> [--decision approve|reject|revise] [--note "Verified frames & citations"] [--instructions TEXT] [--yes] [--json]
video-studio director download <run_id> output.mp4 -o ./final.mp4 [--json]
```

- Supports both 16:9 long-form (`1920x1080`, up to 720 s) and 9:16 shorts (`1080x1920`, up to 90 s).
- Live `OpenRouterDirectorBrain` implements all `DirectorBrain` methods (`plan_tasks`, `design_style_frame`, `write_beat_sheet`, `write_motion_code`, `refine_scene`) with strict JSON schemas, error-guided retries, per-call `CostBudget` reservation, and sandboxed headless Chromium execution (`VS_AGENTIC_DIRECTOR_RENDERER=chromium|pillow|auto`; defaults to `chromium` when Playwright Chromium is installed, with Pillow as the offline/test fallback).
- Live audio, music, and fact-check paths:
  - Per-scene narration via `fal-ai/gemini-tts:gemini-2.5-pro-tts` (default paid fal, dedicated `style_instructions` field never spoken), Fish Audio (`fish_audio:s2-pro`), Deepgram Aura (`deepgram:aura-2-thalia-en`), or paid Gemini (`gemini:gemini-2.5-pro-tts`) — stock synthetic voices only, single model per video, Whisper word alignment (`fal-ai/whisper` or local `WhisperAligner`), bounded transcript-mismatch rerecording, pace normalize + `-17 LUFS` per-scene QC.
  - Multi-act music beds via `fal-ai/elevenlabs/music` (commercial license recorded) with bundled CC0 1.0 fallback (`--music auto|fal|cc0|off`), mixed with side-chain ducking + `apad` + `-14 LUFS` master via the unified `video_studio.audio_polish` path.
  - Live `IndependentFactChecker` using `video_studio.research` (OpenAlex, Crossref, VS-12-005 `ApprovedWebPageAdapter`) + OpenRouter LLM verifier on the app key, rewriting narrowed/corrected beats before narration.
- For standalone in-process live runs without starting the HTTP server:
  `uv run python scripts/director_live_run.py --brief "..." --format 16:9 --duration 180 --budget 15 --voice-model fal-ai/gemini-tts:gemini-2.5-pro-tts --voice Charon --music auto --out-dir ./var/director-live-run [--json]`
- Every command calls the live HTTP API via `Client`, supports `--json` (one JSON document on stdout, nothing else), never prompts when `--yes` / `--no-input` / `--json` / non-TTY is active, and exits with semantic non-zero codes on error. Details: `docs/AGENTIC_DIRECTOR.md`.

## Live Aividio activity

`aividio ask "edit my video"` shows public assistant messages and completed actions in order. While the agent is
working, a terminal status shows the current action, elapsed time and number of completed actions. The status
pauses before an approval choice and closes on success, failure, timeout or interruption. Unknown-length work
uses an activity indicator, not a guessed percentage. Upload and video-job watchers retain their live progress bars.

Interactive approval menus support arrow keys and Enter. Denial is the default. `--once`, `--no-input`, JSON and
JSONL never force a prompt; waiting requests return the approval instructions and session identifiers. Continue
a saved session with `aividio ask --conversation ID "continue"`. Plain redirected output has no animation.
`--quiet` disables activity, and `NO_COLOR` / `--no-color` disable color. JSON/JSONL output remains machine-readable.
