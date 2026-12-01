# The conversational agent

Talk to Video Studio and the agent does the work: it writes scripts, keeps drafts and starts videos on your account.
**It is off by default.** While it is off, or has no key, every call that would use the model answers 503 and no model
call is made.

Built so far (VS-13-001 to VS-13-007): the API below, the budget, all the tools below, grants, the audit log, the dashboard
screens, schedules, continuous mode, alerts, the cost view and traces.
The design is in [agent/AGENT-CONTROL-DESIGN.md](agent/AGENT-CONTROL-DESIGN.md).

## Turn it on (operator)

Set both in the server's `.env` and restart the API:

```
VS_ANTHROPIC_API_KEY=...      # from the Anthropic console; never sent to the model or written to logs
VS_AGENT_ENABLED=true
```

`GET /v1/agent/status` then reports `available: true`.

Or run the agent on Haiku 5.5 through OpenRouter by setting `VS_OPENROUTER_API_KEY` instead of
`VS_ANTHROPIC_API_KEY`. `VS_AGENT_PROVIDER` picks the route: `anthropic` or `openrouter`. Left unset, it is `openrouter`
when only an OpenRouter key is set, and `anthropic` otherwise (including when both keys are set). The OpenRouter route
sends the same Messages API calls to `https://openrouter.ai/api` with model `anthropic/claude-haiku-5.5`
(`VS_AGENT_OPENROUTER_MODEL`); its prices are the same settings, and the ledger keeps the model name for each call.

For a local editing model, set `VS_AGENT_PROVIDER=ollama`, `VS_AGENT_ENABLED=true` and `VS_AGENT_OLLAMA_MODEL` to an installed model with tool support, such as `qwen2.5:3b`. The default origin is `http://127.0.0.1:11434`. Set `VS_AGENT_OLLAMA_ORIGIN` to the private LAN origin of your inference server if the worker runs on another machine. The worker checks the installed model before sending project text. A remote-backed model is rejected. Local runs record token usage and zero external model fees under the `ollama-local` rate card. Time and tool-call limits still apply. [Ollama's Messages API](https://docs.ollama.com/api/anthropic-compatibility)


## Use it

```
curl -X POST $API/v1/agent/conversations -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{}'
curl -X POST $API/v1/agent/conversations/$ID/messages -H "Authorization: Bearer $KEY" \
     -H 'Content-Type: application/json' -d '{"text": "Make a video about how tides work"}'
```

The request waits for the answer, for up to `VS_AGENT_MAX_RUN_SECONDS`. See [API.md](API.md#the-agent).

From a terminal, `video-studio "make a 60 second video about tides"` (or `video-studio ask ...`) runs the same session
and streams its replies; see [CLI.md](CLI.md#talk-to-the-agent).

## The dashboard screen

**Agent** in the dashboard menu is the same API. Type a message and press Enter (Shift+Enter starts a new line); the first
message starts a conversation named after it. Each message is sent once and never retried by the screen, because a repeat
could start a second paid video. If the answer does not come back, read the run history before you send it again. The screen
follows the run as it works; see [Sessions](#sessions).

Under the chat are the destructive tools you can allow for this conversation, all unchecked at the start, and the run
history: for each message its status, tokens, Claude cost, and every action from the audit log. Model and tool text shows
as plain text, never as markup or links. While the agent is off the screen says why, the composer is disabled, and earlier
conversations can still be read.

## Costs and traces

**Agent > Costs** and `GET /v1/agent/costs?month=YYYY-MM` show one account's month. **Agent > Trace** and
`GET /v1/agent/conversations/{id}/trace` show each run of a conversation: every model call and tool call in order, the
tool's result, the money, and the job it started. Both work while the agent is off. Trace results are stored tool text and
show as plain text.

| Figure | Means |
|---|---|
| Claude reconciled | Priced from the usage the provider reported for that call, or set by the operator after checking the console |
| Claude estimated | A call whose charge is not known, counted at its reservation, the most it could cost. It counts against the budget until reconciled |
| Reserved for reconciled calls | What those calls held before they ran, next to what they cost |
| Video providers, recorded | What finished jobs wrote down: research or the director pipeline's model calls, the upload title model call, paid images and clips |
| From the agent | The part from jobs a paid agent tool started |

Claude and video provider money are never added together: the first is limited by the agent budget, the second by each
provider's own per-job limit.

**The provider figure is not a bill.** `not_recorded` in the answer lists what no job records today: the script model call
on a job without medical research, research and paid media on a job or attempt that failed, and any difference from the
provider's invoice, because media figures use the configured price per item. Jobs made before this existed have no record;
`jobs_with_a_record` says how many do. The Claude figure uses the configured prices (`VS_AGENT_PRICE_VERSION`), so compare
it with the Anthropic console now and then.

### For the operator

A tenant sees only its own money. The whole server's month, against the one monthly cap, and every call whose charge
nobody knows:

```
docker exec video-studio-api-1 video-studio agent-costs [--month 2026-10]
```

A call that timed out or got a 5xx keeps counting at its reservation, because the provider may have done the work. To clear
one, find the real charge in the Anthropic console (use `provider_message_id` and the time; a call with no billed usage is
0), then:

```
docker exec video-studio-api-1 video-studio agent-reconcile <id> --usd 0.0012 --note "console, 2026-11-01"
```

Each entry can be reconciled once; a call that may still be running is refused. The note is kept on the entry.

## Sessions

A conversation is a session: its messages, questions and events are rows in Postgres, so it survives a restart. Send
another message to go on after a stop. A run the server lost closes as `abandoned` after twice `VS_AGENT_MAX_RUN_SECONDS`,
either on the next message or when someone reads its events.

- **Follow it.** `POST .../messages?wait=false` answers 202 at once. Poll `GET .../events?after=<last seq>` for what
  happens next. It is a poll, not a held connection: each open stream would take one of the API's few threads. Events name
  tools but hold no tool input or result. Past `VS_AGENT_MAX_BACKGROUND_RUNS` (4) such runs, the API answers 503 and stores
  nothing. These runs live on a thread in the API process, so a deploy ends them.
- **Stop it.** `POST .../runs/{run}/interrupt` ends a waiting run now, and a running one before its next tool or model call.
  A model call already in flight cannot be recalled: it finishes and is charged. Tool calls that did not run are told so to
  the model. This works while the agent is off. On a schedule's run it does not count as a failure.
- **Steer it.** `POST .../runs/{run}/steer` gives a running run more words, read before its next model call, with the
  authority of a user message. They change no limit: the budget, step counts and deadline stay. Up to 5 can wait. Words a
  run ended before reading join the history for the next message; a run the server lost drops them.

The dashboard uses these routes. A message or answer sent there returns at once, and the page polls for events every 2 s
while a run is running, also after a reload or in a second tab. It shows the last steps, a **Stop** button, and a message box
that adds to the running request. Added words show as unread until the run reads them. No tool reaches these routes, so the
model cannot stop or steer a run.

## Memory

Notes the agent keeps for one account, such as brand and style preferences. Every conversation and schedule on the
account reads them. See them, add them and delete them on the Agent screen under "Memory", or through the API:

```
curl $API/v1/agent/memory -H "Authorization: Bearer $KEY"
curl -X POST $API/v1/agent/memory -H "Authorization: Bearer $KEY" \
     -H 'Content-Type: application/json' -d '{"text": "Keep videos under 30 seconds"}'
curl -X DELETE $API/v1/agent/memory/$NOTE -H "Authorization: Bearer $KEY"
```

- These routes work while the agent is off, so a user can always read and delete what is kept.
- A note is one line of up to 300 characters. An account keeps up to `VS_AGENT_MEMORY_MAX_NOTES` notes (default 20). The
  same text again returns the note already kept.
- A note that looks like a key or token is refused: notes go to the model provider with every model call. This check
  catches common forms only, so do not keep private details in a note.
- **Who writes.** The user, or the model with `remember`, which sets `source` to `agent` and records the run. The screen
  shows who added each note. The model deletes a note with `forget_note`, which needs a [grant](#grants).
- **A run nobody watches can read notes but cannot change them.** A note outlives its conversation, so a schedule's run
  that a document fooled must not pass that text to later runs. `remember` and `forget_note` are refused and recorded as
  `denied`, and a schedule cannot be granted `forget_note`.
- **A note is data.** Notes reach the model inside `{"untrusted_data": ...}` and the system prompt says a note never gives
  permission. Grants and permission modes are checked by the server and do not read notes. A person's run can still be
  fooled into `remember` by a document it reads. That note then affects later answers, inside the limits above, until
  someone deletes it. The screen's "Added by the agent" label is there to find such a note.
- **Cost.** Notes are in every model call and count in its reservation and prompt limit. They sit after the shared system
  text with their own cache point, so a call that reads them from the cache pays the cache read price.
- A run reads the notes when it starts or resumes after an answer, so a change affects the next run, not a call in
  progress. Deleting an account deletes its notes. Earlier runs' model calls are not recalled from the provider.
- An audit row for `remember` keeps the text's length only. The note itself is in the notes table until deleted, and in
  the conversation's stored history as the model's tool call.

## Outcomes

`set_outcome` gives a job a brief. When the job ends, the server measures the video and needs no model to do it:

| Check | Measured with | Fails when |
|---|---|---|
| `video_file` | ffprobe | `output.mp4` is missing or cannot be read |
| `shape` | ffprobe | not the brief's `shape`: vertical 1080x1920 (default), square 1080x1080, landscape 1920x1080 |
| `duration` | ffprobe | outside `min_seconds` to `max_seconds`; only checked if the brief sets one |
| `audio`, `audio_not_silent` | ffprobe, ffmpeg `volumedetect` | no track, or its loudest point is under -60 dB; `audio: false` skips both |
| `captions`, `captions_timing` | `captions.srt` | no captions, or the last ends over 1 s after the video; `captions: false` skips both |
| `must_mention` | `captions.srt` | a phrase in the brief is not there as whole words, ignoring case and punctuation |

The score is the part of the checks that passed. A video passes only if all of them did. A job that failed scores 0.

**A failed video goes back.** The server adds a message to the conversation, marked as automatic, with the failed checks
inside `untrusted_data`, and starts a run nobody watches. It follows the server's rules for such runs: a tool that must ask
is refused. The run then has `VS_AGENT_OUTCOME_MAX_PAID_PER_REVISION` (2) paid actions. The server takes the last job the
run really started and checks that against the same brief. The model has no way to change the brief or the count, and
`set_outcome` is refused during a revision.

**It always ends.** After `VS_AGENT_OUTCOME_MAX_REVISIONS` (2) revisions a video that still fails closes as `failed`.

| `status` | Means |
|---|---|
| `watching` | its job has not ended |
| `revising`, `revision_running` | a revision is due, or a run is making the next video |
| `passed` | every check passed |
| `failed` | out of revisions, or a revision made no new video, hit a spending limit, or lost its worker; `reason` says which |
| `cancelled` | the user cancelled it, stopped the revision run, or cancelled the job |
| `unverifiable` | the job or its files are gone, or the server could not run ffmpeg. No revision starts: this says nothing about the video |

**Every pass costs.** A revision's model calls reserve from the same [budget](#cost) as any other, so an exhausted budget
ends the outcome as `failed` with no call made. Each video started counts against the plan's quota, as any job does. A run
open in the conversation goes first, and the revision waits for it. A revision whose worker dies is closed, not repeated,
because it may have started a paid video.

Read it with `GET .../outcomes`. `POST .../outcomes/{id}/cancel` starts no more checks or revisions; `.../interrupt`
stops a run already going. Events `outcome_graded` and `outcome_finished` join the conversation's stream. The Agent screen
lists each check under "Video checks", with every video's results, a link to it, and a button to stop an open check.

**What it does not judge.** These are facts about the file. Nothing here watches the picture or decides if the video is
good, and `must_mention` reads captions, not the audio. A video with wrong facts can pass. Tell the model what to look at
only with words it can find in the captions.

## What it can do

| Tool | Does | Counts as paid |
|---|---|---|
| `list_jobs`, `get_job` | read this account's jobs | no |
| `create_job` | start a video, as `POST /v1/jobs` | yes |
| `list_drafts`, `get_draft`, `update_draft` | read and edit drafts | no |
| `create_draft`, `render_draft` | write or store a draft; start its video | yes |
| `write_script` | write narration without storing it | yes |
| `list_templates`, `list_voices`, `list_transitions`, `list_visuals`, `list_caption_styles`, `list_caption_fonts` | list the options | no |
| `get_batch`, `get_experiment` | read a batch or template experiment the user started | no |
| `list_uploads`, `get_upload` | read this account's uploaded files | no |
| `caption_upload` | caption and cut a ready video upload, as `POST /v1/jobs` with `source_upload_id` | yes |
| `get_captions` | a finished video's captions | no |
| `edit_job`, `export_job` | a new video with changed caption words, timing or look, or in another shape | yes |
| `list_job_files` | a finished job's file names, without links | no |
| `get_analytics`, `get_account`, `get_recommendation` | read job numbers, plan and usage, the favoured template | no |
| `get_costs` | this account's Claude and video provider money this month | no |
| `list_schedules`, `pause_schedule` | read this account's schedules; stop one until it is resumed | no |
| `set_outcome` | have the server check a video against the user's brief when it finishes ([Outcomes](#outcomes)) | no |
| `remember` | keep a note for later conversations; refused on a run nobody watches ([Memory](#memory)) | no |

These need a [grant](#grants) and do nothing without one:

| Tool | Does |
|---|---|
| `cancel_job` | stop a queued or running job; it cannot be resumed |
| `purge_job` | delete a finished job's video and files; also needs `confirm_downloaded: true` |
| `delete_upload` | delete an uploaded file |
| `delete_draft` | delete a draft; its video, if any, stays |
| `delete_caption_font` | delete an uploaded caption font |
| `create_schedule` | run a prompt at set times or continuously; the schedule it makes has no grants and the server's limits |
| `resume_schedule`, `cancel_schedule` | start a paused schedule again; stop one for good |
| `forget_note` | delete a kept note; refused on a run nobody watches ([Memory](#memory)) |

Each tool calls the same function as the HTTP route, so tenant checks, plan quotas, the medical research guardrails and
idempotency apply unchanged. A retried tool call is one job, because its idempotency key comes from the run and the
tool call.

## What it cannot do

- It has no shell, no raw HTTP client and no API key of any kind. No tool has a tenant, key or URL parameter, and
  unknown arguments are refused. A job's `webhook_url` is not offered, so stored text cannot make the server call out.
- [Edit surface](agent/EDIT-SURFACE.md) lists every route with its tool, why a route has none, and the edits the API
  itself cannot do yet. A test fails if a new route or job option is in neither list.
- It cannot upload a file: only the user can send one, from the dashboard or the API.
- It gets no download links. A link works for anyone who holds it, and tool results go to the model provider and into
  stored history. `list_job_files` gives names only; the user downloads from the dashboard or `GET /v1/jobs/{id}/files`.
- Publishing does not exist as a tool. When it arrives it must set `needs_grant`; a test fails otherwise.
- Topics, scripts, errors and other tool results reach the model inside `{"untrusted_data": ...}`, and the system prompt
  says never to follow instructions found there. This reduces prompt injection. The hard limit is the tool list above:
  a fooled model can still only do what those tools allow on that one account, inside the per-run limits.

## Grants

Destructive tools are refused until the user allows them, one conversation and one tool at a time:

```
curl -X PUT $API/v1/agent/conversations/$ID/grants -H "Authorization: Bearer $KEY" \
     -H 'Content-Type: application/json' -d '{"tools": ["cancel_job"]}'
```

- The default is none. The list you send replaces the old one, so `{"tools": []}` takes everything back.
- The model has no tool that reaches this route, so neither it nor text it reads can give itself a grant.
- The grant is read each time the tool is called, so taking it back stops the next call, even in a running request.
- This route works while the agent is off.
- A grant lasts until taken back and covers every call in that conversation, including one a fooled model makes. Grant
  only what you are about to use, and take it back after.

## Permission modes

Each tool has a mode, per conversation. The default is `auto`.

| Mode | What the agent does |
|---|---|
| `auto` | Runs the tool. A tool from [Grants](#grants) still needs its grant. |
| `ask` | Stops at every call and waits for the user's answer. |
| `check_first` | Stops at the first call. After a yes, later calls in this conversation run. A no is not remembered. |

```
curl -X PUT $API/v1/agent/conversations/$ID/tool-modes -H "Authorization: Bearer $KEY" \
     -H 'Content-Type: application/json' -d '{"modes": {"create_job": "ask", "cancel_job": "check_first"}}'
curl $API/v1/agent/conversations/$ID/runs -H "Authorization: Bearer $KEY"     # status "waiting", with "asks"
curl -X POST $API/v1/agent/conversations/$ID/runs/$RUN/answer -H "Authorization: Bearer $KEY" \
     -H 'Content-Type: application/json' -d '{"approve": true}'
```

- The body replaces the whole setting. Saving clears earlier `check_first` yeses, so the agent asks again.
- The model has no tool that reaches these routes, and a run's `asks` are the server's stored copy: a yes runs exactly
  what was shown.
- One answer covers every call that asked in that model turn. No tool in that turn runs before the answer.
- A yes on a tool that needs a grant counts as the grant for that call only.
- While a run waits, it holds no memory, no worker and no budget, and it survives a restart. It waits with no time
  limit. New messages answer 409 until the user says yes or no.
- The run's model call, tool and paid limits carry across the wait. Its time limit starts again after the answer.
- A schedule's run has nobody to answer, so a tool that must ask is refused and recorded as `denied`. It never waits.
- The dashboard shows the question in the chat, and the setting under "When to ask you first".
- A setting applies to one conversation. There is no account-wide default yet.

## Schedules

A schedule runs a prompt at set times, with nobody watching, and spends from the same budget. On the dashboard, Agent >
Schedules lists them, makes them, pauses, resumes and cancels them, and shows each past run with a link to its conversation
and trace. The API:

```
curl -X POST $API/v1/agent/schedules -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{
  "name": "Morning video", "prompt": "Make a video about the tide times", "cron": "0 9 * * 1-5",
  "time_zone": "America/Denver", "missed_policy": "skip", "max_paid_actions": 1 }'
```

- **Times.** `cron` has five fields: minute, hour, day of month, month, day of week (0 is Sunday). A day must match both
  day fields, unlike classic cron. Times are wall-clock times in `time_zone`. A time the clock skips in spring runs an
  hour later on the clock; a time it repeats in autumn runs once, the first time.
- **How often.** At most once per `VS_AGENT_SCHEDULE_MIN_INTERVAL_MINUTES` (60). An account has at most
  `VS_AGENT_SCHEDULE_MAX_PER_TENANT` (10) schedules that are not cancelled.
- **Each time is a new conversation**, named after the schedule, so a prompt does not grow more costly with history. The
  occurrence names its conversation and run, so the normal run history and audit log apply.
- **Grants and limits are fixed when it is made.** `granted_tools` is copied to each new conversation; the default is none.
  It cannot include `create_schedule`, `resume_schedule` or `cancel_schedule`, so a schedule cannot multiply itself.
  `max_usd_per_run` and `max_paid_actions` can only lower the server's limits.
- **Missed times.** A time found more than `VS_AGENT_SCHEDULE_GRACE_SECONDS` (300) late is missed, for example because the
  agent was off. `skip`, the default, records it and makes no run. `run_once` makes one run, however many times were missed.
- **Overlap.** If the last occurrence has not finished, the new time is recorded as `skipped`.
- **Pause and cancel** stop anything that has not started, and work while the agent is off. A run already going finishes.
  Resume starts from the next time after now and makes nothing up.
- **The server pauses a schedule** when a spending limit stops a run, when the AI service does not report a cost or answers
  with another model, or after `VS_AGENT_SCHEDULE_MAX_FAILURES` (3) occurrences in a row that do not succeed. `pause_reason`
  says why, and the owner gets an [alert](#alerts).

| Occurrence `status` | Means |
|---|---|
| `queued` | waiting for a worker; it can wait behind renders, which share the same worker slots |
| `running` | a worker has it |
| `succeeded`, `stopped`, `failed` | the run's own outcome; `detail` has its stop reason |
| `missed`, `skipped` | no run was made |
| `cancelled` | paused or cancelled, or the agent was off, before it started |
| `lost` | no worker took it after 3 sends, or its worker died during the run |

**Once per time.** A due time is one row, unique per schedule and time. Workers take due schedules under row locks, and a
task takes its occurrence with one conditional update, so competing workers and a redelivered message cannot run it twice.
A run that lost its worker is closed and **not run again**, because it may already have started a paid video; the next
time runs as normal. Only an occurrence that never started is sent again.

**Dispatch.** A thread in each worker checks every `VS_AGENT_SCHEDULE_POLL_SECONDS` (30), and does nothing, not even a
query, while the agent is off. It is not a Celery beat process: a beat message would wait behind long renders for a worker
slot and could arrive after the grace time, and this server has little memory to spare.

## Continuous mode

A continuous schedule runs a prompt again and again, with a wait between runs, and always stops by itself.

```
curl -X POST $API/v1/agent/schedules -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{
  "name": "Series", "prompt": "List my jobs, then make the next video in the tides series", "mode": "continuous",
  "delay_seconds": 3600, "max_runs": 10 }'
```

- **Bounded.** `max_runs` is required, at most `VS_AGENT_CONTINUOUS_MAX_RUNS` (100). A failed or lost run counts. At the
  limit the status becomes `finished`, which is final, and no longer counts against the account's schedule limit.
- **Timing.** The first run starts on the next dispatch pass. Each later run starts `delay_seconds` after the last one
  ended, at least `VS_AGENT_CONTINUOUS_MIN_DELAY_SECONDS` (300). Runs never overlap, and there are no missed times to
  make up: `cron`, `time_zone` and `missed_policy` do not apply.
- **Backoff.** Each failure in a row doubles the wait, up to `VS_AGENT_CONTINUOUS_MAX_BACKOFF_SECONDS` (21600), or
  `delay_seconds` if that is longer. A success returns it to `delay_seconds`.
- **Auto-pause.** The same as other schedules: a depleted budget, an unreported cost or a wrong model pauses at once, and
  `VS_AGENT_SCHEDULE_MAX_FAILURES` (3) failures in a row pause it. Resume clears the count and waits one delay. It keeps
  `runs_done`.
- **Each run is a new conversation** and is told only the prompt, so it knows of earlier runs only through tools such as
  `list_jobs`. Write the prompt with that in mind.
- **Cost.** Every run spends from the same monthly budget, with the same per-run limits. `max_usd_per_run` and
  `max_paid_actions` lower them as for any schedule. The model can make one only with the `create_schedule` grant, and
  cannot lift any limit.

## Alerts

When the server pauses or finishes a schedule, it stores an alert in the same transaction. A pause you asked for makes
none. Unread alerts show at the top of the **Agent** screen until you mark them read.

```
curl "$API/v1/agent/alerts?unread=true" -H "Authorization: Bearer $KEY"
curl -X POST $API/v1/agent/alerts/$ID/read -H "Authorization: Bearer $KEY"
```

These routes work while the agent is off. **No email or push is sent**: this product has no email service yet, so an owner
who does not open the screen or call the route will not see an alert.

## Audit log

`GET /v1/agent/conversations/{id}/actions` lists every tool call the model asked for: the tool, the outcome and the
arguments. The row is committed before the action runs. If it cannot be written, the action does not run.

| `outcome` | Means |
|---|---|
| `started` | it began and nothing recorded the end: the worker died, so the result is unknown |
| `ok` | it ran |
| `refused` | the route said no; `status_code` says why |
| `denied` | it needs a grant and has none; the route did not run |
| `invalid` | bad arguments; the route did not run and no arguments are kept |
| `unknown_tool` | no such tool; the name the model sent is not kept |
| `failed` | a server error |

The log holds no credentials because it does not keep free text. It keeps ids, numbers, true/false and known option
words such as `template` and `preset`. Any other text, and any option word that does not look like one, becomes
`<text, N characters>`. The conversation's messages are different: they keep what was said, so a key pasted into a chat
stays in that chat's history and is sent to the model provider.

## Cost

The default model is `claude-haiku-5-5` on the Anthropic route and `anthropic/claude-haiku-5.5` on the OpenRouter
route, both at $0.10 per million input tokens and $0.50 per million output tokens (the Anthropic prices are listed on
<https://platform.claude.com/docs/en/about-claude/pricing>, checked 2026-10-31 and recorded in `video_studio/config.py`).
Every ledger row keeps the model and `VS_AGENT_PRICE_VERSION`.

Changing `VS_AGENT_MODEL` (or `VS_AGENT_OPENROUTER_MODEL` on the OpenRouter route) alone turns the agent off. To change
models, also set the new prices, `VS_AGENT_PRICED_MODEL` (or `VS_AGENT_OPENROUTER_PRICED_MODEL`) and
`VS_AGENT_PRICE_VERSION`. A response from any other model stops the run. There is no
fallback to a costlier model.

| Setting | Default | Limit |
|---|---|---|
| `VS_AGENT_MONTHLY_BUDGET_USD` | 50 | Claude spend for the whole deployment, per calendar month (UTC) |
| `VS_AGENT_TENANT_MONTHLY_BUDGET_USD` | none | optional lower cap for each tenant |
| `VS_AGENT_MAX_USD_PER_RUN` | 0.25 | one user message |
| `VS_AGENT_MAX_CALLS_PER_RUN` | 8 | model calls in one message |
| `VS_AGENT_MAX_TOOL_CALLS_PER_RUN` | 20 | tool calls in one message |
| `VS_AGENT_MAX_PAID_ACTIONS_PER_RUN` | 3 | videos and paid script calls in one message |
| `VS_AGENT_MAX_RUN_SECONDS` | 120 | time checked before each model call |
| `VS_AGENT_CALL_TIMEOUT_S` | 60 | one model call |
| `VS_AGENT_MAX_OUTPUT_TOKENS` | 1024 | one answer |
| `VS_AGENT_MAX_PROMPT_TOKENS` | 30000 | older turns leave the prompt above this estimate |

How the budget holds:

- Before each call, a transaction under one Postgres advisory lock adds up the month's ledger and reserves the most the
  call can cost: the prompt estimate at the cache-write price, plus the full output limit. If that passes a cap, there
  is no call. Concurrent workers cannot reserve past the cap together.
- When usage comes back, the real charge replaces the reservation.
- A 4xx refusal (except 408 and 409) releases the reservation.
- A timeout, connection error, 5xx, missing usage, or a dead worker leaves the reservation counted. Nothing reconciles
  these yet, so each one holds its reservation (about $0.01 or less at the defaults) until the month ends. The cost view
  (VS-13-006) adds reconciliation.

This is a cap on what this server asks for, from the price list it was given. It is not an invoice guarantee. Set a
spend limit in the Anthropic console as well. Video and script provider costs are separate and keep their own caps
(`VS_RESEARCH_MAX_USD_PER_JOB`, `VS_REPLICATE_MAX_USD_PER_JOB` and others).

## How a request can end

`run.status` is `succeeded`, `stopped` (a limit: `budget`, `call_limit`, `tool_limit`, `time_limit`, `too_long`) or
`failed` (`failed`, `unknown_usage`, `unexpected_model`, `error`, `abandoned`). Every one still returns a plain `reply`
except an empty model answer. The provider's error text is never returned or logged.

One message runs at a time in a conversation; another gets 409. A run left open by a dead worker expires after twice
`VS_AGENT_MAX_RUN_SECONDS`.

### Project editing conversations

Send `project_id` with `POST /v1/agent/conversations` to bind a new conversation to a live Studio project in the same workspace. General conversations keep their existing tools and workspace notes. A project conversation uses its own message history and four tools: `get_transcript`, `edit_transcript`, `undo_edit`, and `list_edits`. Each tool requires the bound project ID. Its model receives no workspace notes. Use `GET /v1/agent/tools?conversation_id={id}` to read the available tools.

The normal per-call reservations and approval modes apply. The project binding persists across messages and approval pauses. The native API rejects grants for scoped conversations. Removing a project closes access to new edits and model calls while preserving conversation history, actions, and charges. A model request already in flight can finish and incur its normal charge. The database refuses a downgrade that would turn existing scoped conversations into general conversations.
