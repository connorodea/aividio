# Publications

A publication is the durable record of one intent: put one rendered video file on one channel profile
(`docs/CHANNELS.md`). Code: `src/video_studio/publications.py`, table `publications` (migration `0023`).

Status: domain layer, HTTP API (`/v1/publications`, `src/video_studio/publication_api.py`; see docs/API.md
"Publications"), social platforms (TikTok, Instagram Reels, X and LinkedIn, `src/video_studio/social.py`; see "Social
platforms" below) and the worker loop (Celery task `video_studio.publish_due` plus the periodic pass), off by default
behind `VS_PUBLISHING_ENABLED`, and the `video-studio publications` CLI (below). No live YouTube upload has been made with it (blocked on the
OAuth client, TASK-0002); every YouTube call in the tests is a fake that raises googleapiclient's real `HttpError`.

## CLI

The CLI calls the HTTP API with your saved login (`video-studio login`), like `channels`:

```bash
video-studio publications create <job id> --next-slot             # draft; or --publish-at 2026-11-02T09:00:00-07:00
video-studio publications edit <id> --title "..." --tags a,b       # a material edit raises the metadata version
video-studio publications submit <id>                              # draft -> awaiting_review
video-studio publications approve <id>                             # shows title, version, sha256; type 'approve'
video-studio publications list [--channel <profile id>] [--state approved]
video-studio publications show <id>                                # full record as JSON
video-studio publications cancel <id>                              # before upload; prints what it cannot undo
video-studio publications reconcile <id>                           # ask YouTube about an interrupted upload
video-studio publications resolve <id> --video-id <id> | --confirmed-absent
```

`approve` sends the metadata version and video sha256 it printed, so an edit made after you read them makes the
server refuse the approval (409) instead of approving text you did not see.

## States

```
draft -> awaiting_review -> approved -> uploading -> processing -> scheduled | published
               ^                |           |
               +---- edit ------+           +-> reconciliation_required -> processing | approved
                                            +-> approved again (retryable, with backoff) | failed
canceled: from draft, awaiting_review, approved, failed or reconciliation_required
```

| Step | Function | Rule |
|---|---|---|
| Create | `create(db, profile, path, metadata, job_id=, publish_at=)` | Hashes the file (SHA-256). Applies the channel's disclosures (`default_metadata`). Fixes the destination channel id. |
| Submit | `submit(pub)` | draft → awaiting_review |
| Edit | `edit(pub, metadata=, publish_at=, set_publish_at=)` | Any change bumps `metadata_version` and drops the approval. |
| Approve | `approve(pub, metadata_version, artifact_sha256)` | Must name the current version and checksum, or it is refused. |
| Claim | `claim_next(db, worker)` | `FOR UPDATE SKIP LOCKED`, 30 min lease, `attempts += 1`. |
| Upload | `run_upload(pub_id, worker, session_factory=, signing_secret=, credentials_for=)` | Re-checks file checksum, destination channel and `publish_at` before sending. |
| Lease expiry | `expire_leases(db)` | A worker that stopped mid-upload → `reconciliation_required`. |
| Processing | `record_processing(pub, videos_list_item)` | Ready only when `status.uploadStatus == processed`. |
| Due task | `publish_due(session_factory, signing_secret)` | Claims one due record under a per-call token, then `run_upload` with that channel's own bound credential (`channel_credentials`). |
| Poll | `poll_youtube(session_factory, signing_secret)` | One `videos.list(part=status,processingDetails)` per channel: `processing` rows, and `scheduled` rows whose `publish_at` passed (→ `published` once `privacyStatus == public`). A failed call only sets `last_error`. |
| Reconcile | `reconcile(pub, signing_secret)` | Asks YouTube about the saved upload session. Never uploads. |
| Resolve | `resolve(pub, video_id=)` or `resolve(pub, confirmed_absent=True)` | An operator's answer after checking the channel. |
| Cancel | `cancel(pub)` | Refused once YouTube holds the video; the error names the video id and says to use YouTube Studio. |

## Worker loop

The worker's 60 s periodic pass (`worker.publication_pass`) always runs `expire_leases`. With
`VS_PUBLISHING_ENABLED=true` it also enqueues up to `VS_PUBLISH_BATCH` (default 3) `video_studio.publish_due` tasks
when approved records are due, and runs `poll_youtube`. The task takes no record id: each delivery claims whatever is
due with its own token, so a duplicate delivery (Celery `acks_late` redelivers after a worker crash) claims a
different record or nothing. A delivery that dies after its claim leaves an expiring lease, and lease expiry sends
the record to `reconciliation_required`, never to a second upload. Credentials come only from the channel
profile's own bound credential; a profile without one fails the record with `last_error_kind = auth` and uploads
nothing. Polling costs 1 quota unit per channel per pass while anything is processing.

## Duplicates and unknown outcomes

- One live record per (channel, artifact checksum): partial unique index `uq_publications_live_intent`
  (`state <> 'canceled'`). A repeated request raises `DuplicateIntent` with the existing id.
- The resumable session URI is sealed (`tenant_secrets`, AES-GCM, tenant id as associated data) and committed in its
  own transaction the moment the uploader reports it. It is a secret: it accepts bytes without OAuth.
- `PublishError.outcome_unknown` or a lost worker → `reconciliation_required`. These rows are never claimed again
  automatically.
- `reconcile` sends an empty `PUT` with `Content-Range: bytes */<size>` to the saved session (Google's resumable
  protocol). 200/201 → the real video id, state `processing`. 308 → the upload never finished, and a resumable
  upload creates the video only on its last byte, so state `approved` (safe to upload again). 404/410 → the session
  is gone; that does not prove absence, so the row stays until an operator resolves it.
- This prevents silent duplicates. It is not exactly-once publishing: no third-party API gives that.

## Retries

| Error kind | Result |
|---|---|
| `network`, retryable, attempts < 5 | `approved`, `next_attempt_at` = now + 5, 10, 20, 40 min (max 6 h) |
| `quota` | `approved`, `next_attempt_at` = now + 6 h (quotas reset at midnight Pacific) |
| `auth`, `rejected`, `missing_file`, or attempts used up | `failed` |
| any `outcome_unknown` | `reconciliation_required` |
| Python errors (TypeError, ...) | propagate; the lease expires into `reconciliation_required` |

## Scheduling and time zones

- `publish_at` is stored in UTC. `display_timezone` keeps the channel's IANA zone for display.
- A scheduled publication must be private: YouTube's `status.publishAt` makes it public at that time.
- `local_to_utc(day, time, tz)`: a skipped local time (spring forward) moves forward by the gap (02:30 → 03:30);
  a repeated local time (fall back) uses the first occurrence.
- `next_slots(channel_config, after, count)` walks the channel cadence in local wall-clock time, so 09:00 stays
  09:00 local across a DST change.

## Metadata sent

`youtube.build_metadata(..., publish_at=, contains_synthetic_media=)` adds `status.publishAt` and
`status.containsSyntheticMedia` (YouTube's altered or synthetic content disclosure). Both are omitted when not set,
so existing callers send the same body as before.

## Quality gate

A publication can be approved only for a job whose scorecard (`scorecard.json`, VS-15-007) passes for that exact
file, and no reviewer has rejected it. A video below the bar is `needs_review` and cannot be approved or uploaded.
Approval refuses with the reason; an upload that finds the scorecard no longer passing goes back to `awaiting_review`
with `last_error_kind` `needs_review`. Batches and schedules create publications the same way, so they meet the same
gate. See docs/CLI.md "Quality scorecard and publish gate".

## Social platforms (TikTok, Instagram Reels, X, LinkedIn)

VS-07-010 and VS-09-001 add four platforms to the same records, approval and queue. Code: `social.py` (accounts, rules,
upload, status), `tiktok.py` (TikTok Content Posting API, direct post), `instagram.py` (Instagram Graph API, Reels),
`x_publisher.py` (X API v2 chunked media upload + `/2/tweets`), `linkedin.py` (LinkedIn Community Management API
`/rest/videos` + `/rest/posts`), `social_api.py` (accounts over HTTP), `cli_social.py` (`video-studio social`),
`mcp_social.py` (MCP tools). Migration `social_publish_01` adds `publications.platform`, `publications.post_url`, and
the table `channel_platform_accounts`.

Official APIs only (docs/MEDIA_RIGHTS.md): TikTok Content Posting API, Instagram Graph API (Reels), X API v2
(`https://api.x.com/2/...`), and LinkedIn Community Management API (`https://api.linkedin.com/rest/...`). No legacy
v1.1/v2 endpoints, no browser automation, no scraping, no unofficial endpoints.

### Accounts (one per channel and platform)

```bash
video-studio social accounts connect --channel <profile id> --platform tiktok --name creator --token-file ~/tt-token.txt
video-studio social accounts connect --channel <profile id> --platform instagram --name reelcreator \
  --account-id 17841400000000001 --token-stdin < ~/ig-token.txt
video-studio social accounts connect --channel <profile id> --platform x --name studio_handle --token-file ~/x-token.txt
video-studio social accounts connect --channel <profile id> --platform linkedin --name acme-video \
  --account-id urn:li:organization:123456789 --token-file ~/li-token.txt
video-studio social accounts list --channel <profile id>
video-studio social accounts show --channel <profile id> --platform x
video-studio social accounts disconnect --channel <profile id> --platform tiktok --yes
```

The token is read from a file (`chmod 600`) or stdin, never from argv. It is sealed with the tenant's key
(`tenant_secrets`, tenant id as associated data), so another tenant's key cannot open it, and no API response
returns it. Connecting does not call the platform: a wrong token shows up at upload time as `auth`.

- **TikTok**: `account_name` is the handle (2-24 letters, digits, `.`, `_`). It builds the post URL
  `https://www.tiktok.com/@<name>/video/<id>`. Unaudited TikTok apps can only post `SELF_ONLY`; the adapter sends
  whatever the record says and TikTok refuses what it does not allow.
- **Instagram Reels**: needs the numeric business account id (`--account-id`). Instagram Reels have no private mode
  through the API, so the record must be `public`.
- **X (Twitter)**: `account_name` is the X handle (1-15 ASCII letters, digits, `_`, no `@`). Do not pass `--account-id`.
  Requires an OAuth 2.0 user-context Bearer token with `tweet.write`, `tweet.read` and `media.write` scopes. X API v2
  posts are always `public`, and post text is clipped to 280 characters. Post URL: `https://x.com/<handle>/status/<id>`.
- **LinkedIn**: `account_name` is the public vanity/company slug (1-64 characters: letters, digits, `.`, `_`, `-`), and
  `--account-id` is required as the author URN (`urn:li:person:<id>` or `urn:li:organization:<id>`). Requires an OAuth
  2.0 Bearer token with `w_member_social` (member) or `w_organization_social` (organization) under the Community
  Management API. Only `public` (`PUBLIC`) is accepted through the API (commentary clipped to 3000 characters). Post URL:
  `https://www.linkedin.com/feed/update/<post_urn>/`.

### Posts

```bash
video-studio social post create <job id> --platform tiktok --privacy private --title "..." --next-slot
video-studio social post create <job id> --platform instagram --privacy public --publish-at 2026-11-02T09:00:00-07:00
video-studio social post create <job id> --platform x --privacy public --title "Launch day" --next-slot
video-studio social post create <job id> --platform linkedin --privacy public --title "Product update" --next-slot
video-studio social post submit <id>
video-studio social post approve <id> --yes          # sends the metadata version and video sha256 it read
video-studio social post schedule <id> --at 2026-11-02T09:00:00-07:00   # a change drops an earlier approval
video-studio social post list --platform x --state published
video-studio social post cancel <id> --yes
```

| Platform | Privacy accepted | Maps to | Caption limit |
|---|---|---|---|
| `tiktok` | `private`, `public` | `SELF_ONLY`, `PUBLIC_TO_EVERYONE` | 2200 UTF-16 units |
| `instagram` | `public` | Reels (no privacy field is sent) | 2200 UTF-16 units |
| `x` | `public` | X API v2 public post | 280 UTF-16 units |
| `linkedin` | `public` | `PUBLIC` (`MAIN_FEED`) | 3000 UTF-16 units |

`unlisted` is refused for all social platforms; `private` is refused for Instagram, X and LinkedIn (both at creation
and on `PATCH`). Captions are the title, then the description, clipped to the platform's limit. Tags are not sent as
hashtags yet.

### Scheduling queue

A social record with `publish_at` waits in the same queue as YouTube until that time (`_due` in `publications.py`), then
the worker's publish task claims it once. YouTube's `publish_at` stays YouTube's own schedule. Nothing about the queue
is in memory, so a worker restart changes nothing: the row is still `approved`, and the next due pass sends it.
`tests/test_social_publish.py::test_a_scheduled_post_waits_for_its_time_then_publishes_exactly_once` checks this with
fresh calls standing in for restarted workers.

### States and outcomes

The record moves through the same states as YouTube. A social post goes `uploading` → `processing` when the platform
accepts it, then the periodic pass (`social.poll`, when `VS_PUBLISHING_ENABLED=true`) asks the platform: `published`
(with `post_url`) or `failed` (with the platform's reason). A failed status check keeps the record `processing`.

| Platform answer | Record |
|---|---|
| Accepted (TikTok `publish_id`, Instagram media id) | `processing` |
| Retryable (rate limit, network, 5xx before the post is made) | `approved`, retried with backoff, at most 5 attempts |
| Unknown outcome (the publish call was sent and its answer lost, or a final TikTok chunk failed) | `reconciliation_required`, never retried automatically |
| Permanent refusal (bad token, scope, invalid media, a rejected post) | `failed` |
| Account changed or disconnected, or the video file changed, after approval | `awaiting_review` with a reason; nothing is sent |

`resolve` is for YouTube in practice: its route accepts `[A-Za-z0-9_-]` video ids, which a TikTok publish id may not
match. For a social post found in `reconciliation_required`, check the account by hand. If nothing was posted, resolve
with `confirmed_absent`. If it was posted, `cancel` the record instead; never resolve it as absent, because the
record would then be approved and sent again.

Instagram's publish step is one call after the container is ready, so its outcome is known at once. TikTok's
post is `processing` until TikTok reports `PUBLISH_COMPLETE`.

### Adapters

- **TikTok** (`tiktok.py`): init (`/v2/post/publish/video/init/`), chunked upload to TikTok's upload URL, status
  (`/v2/post/publish/status/fetch/`). Status reports `publicaly_available_post_id` once complete.
- **Instagram** (`instagram.py`, Graph API `v23.0`): create a Reels container with `upload_type=resumable`, upload
  the bytes to the Graph upload host (no public video URL needed), wait for `status_code=FINISHED` (bounded), publish
  with `media_publish`, then read `permalink`. Errors name Graph's numeric code, never its message.
- **X** (`x_publisher.py`, official X API v2): initialize (`/2/media/upload/initialize`), chunked append
  (`/2/media/upload/{id}/append`, < 5 MiB chunks with transient retries), finalize (`/2/media/upload/{id}/finalize`),
  bounded `STATUS` poll (`/2/media/upload?command=STATUS&media_id={id}`), create post (`POST /2/tweets`; ambiguous
  network/5xx answers mark `outcome_unknown`), and status lookup (`GET /2/tweets/{id}`). Never calls legacy v1.1.
- **LinkedIn** (`linkedin.py`, official LinkedIn Community Management API, `X-Restli-Protocol-Version: 2.0.0`,
  `Linkedin-Version: 202610`): initialize (`/rest/videos?action=initializeUpload`), PUT byte slices to verified
  LinkedIn DMS upload URLs collecting `ETag` headers, finalize (`/rest/videos?action=finalizeUpload`), bounded poll
  (`GET /rest/videos/{urn}` until `AVAILABLE`), create organic post (`POST /rest/posts` reading `x-restli-id`;
  ambiguous network/5xx answers mark `outcome_unknown`), and status lookup (`GET /rest/posts/{urn}`). Never calls
  legacy `/v2/ugcPosts` or `/v2/assets`.

### Live verification: blocked

The acceptance criteria call for a real post on a test account on each platform, recorded as evidence. That needs
owner-held credentials that this build does not have: a TikTok developer app with the Content Posting API approved
for `video.publish`, a TikTok test account's token, an Instagram business account with a token that holds
`instagram_business_content_publish`, a paid X API v2 tier token with `tweet.write`/`media.write` scopes, and a
LinkedIn app approved for the Community Management API with `w_member_social`/`w_organization_social`. Until a human
supplies them and approves a publication, live verification is **blocked: needs owner credentials**. Every test here
stubs the HTTP.

## Not done yet

- A timeout for videos that stay in `processing` for days (today they are polled until YouTube settles them).
- Caption and thumbnail upload; un-scheduling a `scheduled` video through the API.
