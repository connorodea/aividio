# Original recording → edited videos → social channels

Owner brief: Connor O'Dea, 2026-11-17. Build an authentic personal channel around spirituality, AI,
machine learning, and the human experience, using Connor's recorded face and voice.

Task: **VS-09-010**. Implementation: `src/video_studio/creator/`. Entry point: `video-studio-creator`.

## What is implemented

One original recording can produce a full video at its source aspect ratio and up to three captioned
vertical clips. The local orchestrator calls the existing tenant-scoped Studio APIs for upload,
transcription, pause removal, rendering and highlight selection. It then uses an authenticated
Postiz connection to route the finished files to explicitly selected accounts.

| Stage | Implemented behavior |
|---|---|
| Intake | CLI file input or a watched folder; wait for an unchanged file before ingesting; SHA-256 deduplication |
| Originals | Immutable local copy, source checksum, and a separate Studio upload; source file is never edited |
| Transcript | Existing Studio faster-whisper job, source and edited transcripts, TXT/SRT/VTT exports |
| Edit | Conservative long-pause trimming; filler removal is configurable and off initially; original speech speed |
| Full video | Native Studio render at source aspect ratio, captions, normalization, available timeline exports |
| Clips | Native Studio heuristic highlight finder; default 3 clips of 20–60 seconds; shorter input becomes one complete short |
| Packaging | Transcript-derived titles, platform captions, relevant topic tags, real-frame thumbnails, local HTML review |
| Distribution | Per-account routing, duration checks, shared media uploads, future UTC slots, optional drafts or immediate posts |
| Recovery | Resumable upload sessions, server idempotency keys, edit-receipt reconciliation, durable submission intent |
| Status | Separate prepared, submitted, published, draft, held and uncertain outcomes; live URLs require reconciliation |
| Background | Mac/Linux watch process; optional macOS launch agent that starts at login |

This is a **client of the existing application**. It adds no database migration, second tenant system,
OAuth storage in the API, generative face/voice replacement, or new web dashboard. Studio remains the
owner of media projects and editing jobs. The protected local workspace holds execution receipts and
the optional publisher API credential. Postiz manages the platform authorizations.

The implementation has focused contract, recovery and real-FFmpeg tests. The repository-wide merge
gate, a real Studio deployment, actual speech recognition, and live social delivery still require the
activation evidence below. Synthetic fixtures are never published.

## Repositories inspected and chosen

The initial implementation directly reuses these **merged** `video-studio` interfaces:

- `client.py`: tenant login, job polling, signed-file downloads.
- `upload_api.py`: chunked uploads with server offsets and completion checks.
- `studio_api.py`: projects, timed transcripts, reversible edits, source/9:16 renders and clips.
- `studio/jobs.py`: the native rendering worker and clip results.
- `clips.py`: transcript-grounded title generation and highlight selection.

The owner also has `video-use`, `opensource-clipping`, `vox-director`, and `claude-code-video-toolkit`.
They were inspected as extension candidates. No code from these repositories was copied:

| Candidate | Potential later role | Integration finding |
|---|---|---|
| `video-use` | Advanced transcript/EDL editing | Helper-based workflow; filename-based transcript cache and fixed render assumptions need an adapter |
| `opensource-clipping` | Alternative clip selection and reframing | URL-first runner and another creator's hard-coded target accounts need explicit changes |
| `vox-director` | Occasional illustrative inserts | Generative collage/restyling; changes the visual treatment and uses an external paid provider |
| `claude-code-video-toolkit` | Designed explainers and branded graphics | Optional creative layer; not required for the original-recording path |

Inspected baseline: `video-studio` main `6ba1e601e175b09d43fc149d5f49b7caff0047ff`.
Open feature PRs were treated as proposed work, not as capabilities already available on main.

## One-time setup

Run these from a full checkout of this repository after the change is integrated. Python 3.13,
`uv`, FFmpeg and ffprobe are required. The Studio API and its worker must already be running; the
server needs the `asr` extra for transcription. A Mac can run this client while the server does the
heavy processing elsewhere.

```bash
uv sync
uv run video-studio-creator --config creator.json init
uv run video-studio login --url https://aividio.com
uv run video-studio-creator --config creator.json login-publisher
uv run video-studio-creator --config creator.json channels
```

Use your actual Studio API origin if it differs. The Studio API key and Postiz API key are entered
through hidden local prompts. Environment configuration is also supported: `VS_API_URL`, `VS_API_KEY`,
and `VS_POSTIZ_API_KEY`. Do not commit credentials or paste them into chat.

The generated policy starts with **no accounts**. Connect your channels in the publisher, then add
verified accounts to this workflow:

```bash
uv run video-studio-creator --config creator.json connect-channel youtube --format both
uv run video-studio-creator --config creator.json connect-channel instagram-standalone
uv run video-studio-creator --config creator.json connect-channel tiktok
uv run video-studio-creator --config creator.json doctor
```

Use `instagram` if `channels` reports that provider instead of `instagram-standalone`.
When more than one account matches, pass the exact `--integration-id` returned by `channels`.
Nothing is sent to every account merely because it is connected. Additional supported provider names:
`facebook`, `linkedin`, `linkedin-page`, `x`, and `threads`.

`doctor` shows the tenant's real limits. A full 10-minute episode needs a plan/deployment that allows
that input and output duration. The client refuses an oversized full-video request before uploading;
set `editing.long_video` to `false` for a clips-only workflow or adjust the Studio plan intentionally.

## Day-to-day operation

Run the entire configured workflow for one recording:

```bash
uv run video-studio-creator --config creator.json run ~/Movies/recording.mp4 \
  --topic "Could AI help us understand consciousness?"
```

`run` prepares the recording and applies the configured publishing policy. The default account policy
schedules the first available item about 30 minutes ahead and spaces subsequent posts on that account
by 24 hours. This cadence is a starting policy, not a claim about optimal posting times.

To prepare a package without sending it to the publisher:

```bash
uv run video-studio-creator --config creator.json prepare ~/Movies/recording.mp4
uv run video-studio-creator --config creator.json review RECORDING_ID
uv run video-studio-creator --config creator.json publish RECORDING_ID
```

IDs can be unambiguous prefixes of the full ID shown by `status`. An optional `recording.mp4.json`
beside the input can contain `{"topic": "Your chosen episode title"}`. Otherwise the title is derived
from the actual spoken opening. No generated scientific claim is added to the recording.

For continuous operation:

```bash
uv run video-studio-creator --config creator.json watch
```

Drop recordings into `~/Movies/CreatorInbox`. The watcher checks every 30 seconds and requires at
least 60 seconds of stable file size/modification time across observations. Files ending in a temporary
extension and symbolic links are ignored. Originals and receipts survive removal from the inbox.
Publication checks run no more often than the configured 600 seconds per recording unless its metadata
or routing policy changes. A failure for one recording does not stop the others.

After saving both logins locally, a Mac can start the worker automatically at login:

```bash
uv run video-studio-creator --config creator.json install-service
```

The launch agent uses the installed Python environment and absolute config path. It stores no tokens
in its plist. Keep the checkout/virtual environment at that path. The Mac must be awake and online;
an always-on Linux worker can instead run `watch` under its normal service manager. `watch --once`
performs one pass for a scheduler, but a newly seen file needs a later stable observation before ingest.

Stop the default Mac profile's service with:

```bash
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.aividio.creator.connor.plist"
```

To prevent it starting at the next login, remove that specific plist after stopping it. Source media,
credentials and publication receipts remain in the profile's data directory.

## Platform behavior and actual constraints

| Destination | Output | Connection/control requirement |
|---|---|---|
| YouTube | Full episode and/or vertical Shorts | Authorized channel; explicit audience/visibility settings; configured full-video duration |
| Instagram | Vertical video/Reels | A professional Creator or Business account through the connected publisher |
| TikTok | Vertical video | Approved publisher connection, exact creator controls and per-item consent; see below |
| Facebook | Page videos | An authorized Page connection |
| LinkedIn | Profile or Page video | The appropriate connected account and permissions |
| X / Threads | Short video with shorter caption | Connected account; conservative text/duration settings |

The Postiz adapter uses the documented public API. Its default cloud base is
`https://api.postiz.com/public/v1`. A compatible self-hosted origin can be configured, but self-hosting
does not inherit a hosted provider's platform approvals. No subscription, developer application or
social account was created as part of this implementation.

### TikTok

TikTok Direct Post has account/app eligibility and creator-control requirements. A new private uploader
for only an owner's accounts cannot be assumed to qualify for public Direct Post. Use the supported
workflow of an approved publisher and verify its connection for the actual account.

The pipeline does **not** invent a default privacy choice or claim that a draft is public. Each TikTok
asset requires explicit provider settings and a recorded review of that exact video's metadata and
creator controls. Set the choices in the target or asset override after using the provider's supported
review/consent flow. `payload` exposes what will be transmitted:

```bash
uv run video-studio-creator --config creator.json payload RECORDING_ID clip-1 TARGET_NAME
```

Required settings include `privacy_level`, `duet`, `stitch`, `comment`, `autoAddMusic`,
`brand_content_toggle`, `brand_organic_toggle`, and `content_posting_method`. Disclosures must match the
actual video. Standard captioning of real footage is not automatically a synthetic-person video.

After reviewing the clip and making those choices, the operator can record the already-obtained consent:

```bash
uv run video-studio-creator --config creator.json record-tiktok-consent RECORDING_ID clip-1 TARGET_NAME \
  --payload-sha256 EXACT_DIGEST_FROM_PAYLOAD --creator-controls-confirmed
```

This attestation records the decision; it is not a substitute for the platform's required UX. A different
video checksum, account, title, caption or settings invalidates it. Other configured channels continue
while a TikTok item awaits its controls.

`content_posting_method=UPLOAD` sends a TikTok inbox draft requiring completion in TikTok. The adapter
keeps this in `needs_action` even when the publisher reports upload success. `DIRECT_POST` is the
direct-publication method when the approved connection supports it.

### Sources checked on 2026-11-17

- [Postiz API overview](https://docs.postiz.com/public-api/introduction)
- [Create posts](https://docs.postiz.com/public-api/posts/create)
- [Upload media](https://docs.postiz.com/public-api/uploads/upload-file)
- [List posts and reconcile](https://docs.postiz.com/public-api/posts/list)
- [YouTube provider settings](https://docs.postiz.com/public-api/providers/youtube)
- [TikTok provider settings](https://docs.postiz.com/public-api/providers/tiktok)
- [TikTok content sharing requirements](https://developers.tiktok.com/docs/en/content-sharing-guidelines)
- [YouTube upload API](https://developers.google.com/youtube/data/reference/rest/v3/videos/insert)
- [Instagram content publishing](https://developers.facebook.com/documentation/instagram-platform/content-publishing)

## Where the evidence lives

Each profile defaults to `~/.local/share/video-studio/creator/connor/`. Its `recordings/<ID>/` directory contains:

- `source.*`, immutable original; `state.json`, checkpoint and per-destination receipts.
- `source-transcript.json`, edited `transcript.json`, `transcript.txt`, `transcript.srt`, `transcript.vtt`.
- `long.mp4` where enabled and `clip-1.mp4` etc.; a real-frame JPEG for each output.
- `manifest.json`, editable titles/captions/settings/consent records and asset hashes.
- `review.html`, local playable review; available native cut and timeline exports.

Review a current state or update known scheduler receipts:

```bash
uv run video-studio-creator --config creator.json status
uv run video-studio-creator --config creator.json reconcile
uv run video-studio-creator --config creator.json resume RECORDING_ID
```

Editing an already-submitted item's metadata never creates another post automatically. Changing the
editing policy requires an explicit new `edition`, which creates a new production. Treat that as an
intentional new edition; it can be published again if its routes are enabled.

### Failure recovery

`submitted` means the publisher accepted the request. Only a verified matching receipt with a supported
platform URL can become `published`. The local status does not claim that API acceptance proves public
viewability, recommendation placement, or audience growth.

A crash after a submission intent is saved, a lost HTTP response, a server error, or a malformed success
response yields `reconciliation_required`. Inspect the publisher first. If the corresponding post exists,
link its real scheduler ID; the CLI checks its account and provider before adopting it:

```bash
uv run video-studio-creator --config creator.json link-post RECORDING_ID DELIVERY_KEY POST_ID
```

Rate-limit refusals can retry after `Retry-After`. Other definite HTTP 4xx refusals remain stopped until
their cause is corrected. Then `retry-rejected RECORDING_ID DELIVERY_KEY` can retry that refused delivery.
It refuses any item with an existing post ID or uncertain outcome. A provider-side failed post that already
has an ID needs inspection in the publisher; it is not blindly recreated.

Interrupted Studio edits/projects are reconciled against their known receipts. If no receipt is visible
and the outcome is uncertain, processing stops for inspection instead of duplicating an edit. An upload
session whose creation response was lost can leave an unused server upload; the server's normal retention
process handles it. That staging event cannot by itself create a social post.

## Content direction

The cohesive editorial theme is **understanding the mind while building intelligent tools**. Keep three
series recognizable:

1. Personal experience: meditation, awareness, meaning, and how your perspective changes.
2. Practical AI/ML: a model, agent, automation or experiment you can demonstrate.
3. The intersection: questions about intelligence, consciousness, attention and human agency.

A useful recording structure is one clear opening question, one personal example or demonstrable result,
one explanation, and one question for the audience. Distinguish personal interpretations from established
technical facts. The first version generates literal, transcript-grounded packaging rather than rewriting
your beliefs or manufacturing scientific support.

Record two focused conversations a week as a starting experiment. Publish the complete episodes and
spread their best excerpts over the following days. Adjust titles, format and cadence after observing
actual retention and audience responses. Analytics-driven optimization is a later integration; this
change does not claim an automatic growth or revenue system.

## Verification and activation checklist

Focused checks:

```bash
PYTHONPATH=src python -m pytest -q --confcutdir=tests/creator tests/creator
ruff check src/video_studio/creator tests/creator
ruff format --check src/video_studio/creator tests/creator
```

`--confcutdir` isolates the standalone client tests in a partial connector checkout. It does **not** replace
the project's complete fixtures, migrations, renderer gates or `local-gate` requirement. On a full capable
checkout, run `scripts/gate.sh --post-status` against the pushed PR head before merging.

Evidence required before calling this live:

1. Full gate passes on the precise PR head; change merges to remote main.
2. Authenticated Studio tenant has sufficient limits and the server's speech model is available.
3. Actual owned channel IDs are resolved; publisher API access and platform eligibility are verified.
4. One real recording completes transcription, edits, full render and clips through the running API.
5. Watch/listen to that real package; verify framing, captions, clip meaning and audio.
6. A selected real post reaches each activated destination; store its scheduler ID and platform URL.
7. Restart the worker and replay the same file; verify that no duplicate posts appear.

Synthetic proof used during implementation: 2-second 1080×1920 H.264/AAC video with explicit test captions
and a 440 Hz tone. Full decode, frame inspection and audio measurement passed. This proves the new local
media checks and thumbnail extraction, not transcription or a live Studio/social integration.

## Agent handoff

When Connor supplies a recording, use the configured `video-studio-creator` worker. Inspect `doctor` and
the profile's exact channel IDs, then run the source through `run` once. Honor the existing auto-publish
policy, preserve his real voice and meaning, and reconcile receipts before reporting URLs. If credentials,
eligibility or a required creator choice is missing, retain the prepared package and report the specific
missing input. Never turn a scheduler acknowledgment into a claim that the video is live.
