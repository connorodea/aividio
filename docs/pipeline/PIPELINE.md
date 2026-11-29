# The director pipeline

Why: the one-shot pipeline wrote a script in a single model call, rotated generic search terms across scenes,
never looked at the pictures, never measured the voice and timed captions by character count. The result:
irrelevant visuals (an "octopus" video with no octopus in it), 6-17 s scenes, no hook, captions up to 3 s off.
[DIAGNOSIS.md](DIAGNOSIS.md) has the evidence; [RESULTS.md](RESULTS.md) has the before/after.

New director checkpoints bind the topic, complete template preset, requested duration, seed and explicit voice
selection to the job before the first stage executes. Reusing a bound job directory with changed request
inputs fails without generating new content; create a new job instead. Legacy checkpoints without this
binding retain their previous resume behavior and are not retroactively certified. Provider configuration
and credentials are not included in the binding.

On resume, the voice checkpoint validates the saved narration file's SHA-256 and job-directory containment
before timing or other downstream stages run. New voice approvals also bind the voice JSON (including its
line spans) to the checkpoint; legacy voice artifacts retain the audio hash check without retroactive JSON
attestation. This is not a worker lock or protection against concurrent changes after preflight.

New assembly approvals bind the exact render, timeline and assembly JSON by SHA-256 before final QA. On resume,
changed or missing bound artifacts fail before any provider call. Assembly retries clear the old binding before
rendering; legacy checkpoints without an assembly binding are not retroactively certified.

Before recording a passed local publication, and again on resume, the director requires the six canonical
export files (MP4, captions, timeline, script, media and narration) to be listed exactly once and present as
nonempty files inside the job directory. Listed optional research exports must also be present. New publication
approvals persist streaming SHA-256 digests for all listed exports; changes to their bytes or manifest membership
are rejected on resume without replaying generation. Legacy approvals retain availability-only validation and are
not retroactively attested. This is a local integrity check, not semantic validation, a concurrent-writer lock,
or authorization for external publication.

The per-role observed call-cost estimates are saved alongside usage at each stage checkpoint (including
handled failures), so a resumed job cannot forget a previously expensive call and revert to a lower
default estimate. Older checkpoints without estimates use the configured defaults. This remains an
estimated cap, not a provider-enforced spending limit; an unexpectedly expensive call or a hard worker
crash before a checkpoint can still exceed the estimate or lose uncommitted usage.

The director pipeline makes each decision a separate stage with a typed artifact and a quality gate. A gate is a
set of deterministic checks plus, where judgement is needed, an LLM judge scoring a fixed rubric. A failed gate
sends its feedback back to the stage (at most 2 retries); a stage that still fails ends the job with the gate's
reason, shown to the user.

Code: `src/video_studio/director/` (runner, one module per stage family). Opt-in: `VS_PIPELINE=director` (below); the default is the one-shot pipeline.

## Stages

```
topic
  │
  ├─ 1 brief ────────── audience, goal, tone, length ............ checks: length within the plan
  ├─ 2 research ─────── PR #70 fact sheet (health topics only) .. checks: ≥3 verifiable claims
  ├─ 3 angle ────────── angle + 3 hooks, judge picks one ........ judge ≥ 7 + hook checks
  ├─ 4 outline ──────── beats with roles and timings ............ judge ≥ 7 + structure checks
  ├─ 5 script ┐──────── lines per beat, 140-160 wpm budget ...... checks: budget, line length, rules
  ├─ 6 critic │ retry ─ script editor scores the script ......... judge ≥ 7.5
  ├─ 7 verify ┘ group ─ fact sheet verifier / fact-check ........ coverage, rules, no false lines
  ├─ 8 shots ────────── shots per line + style bible ............ judge ≥ 7 + 1.2-5 s per shot
  ├─ 9 assets ┐ retry ─ N candidates per shot (stock / fal) ..... every beat has candidates
  ├─10 vision ┘ group ─ vision model scores every candidate ..... relevance ≥ 6, quality ≥ 5, no text
  ├─11 voice ────────── Kokoro voice per template, −16 LUFS ..... measured 140-160 wpm, loudness
  ├─12 timing ───────── word-aligned captions, cuts on words .... no gaps/overlaps, shots ≤ 7 s
  ├─13 assembly ┐ retry  timeline + effects + ducked music ...... ffprobe: 1080x1920, h264/aac, duration
  ├─14 final_qa ┘ group  frames, transcript, loudness, black ..... judge ≥ 5 + media checks
  └─15 publish ──────── legacy-compatible files .................. every file present
```

| # | Stage | Artifact (`<job>/director/`) | What it decides | Gate | Model role |
|---|---|---|---|---|---|
| 1 | brief | `01_brief.json` | audience, goal, tone, `length_s`, key message | `length_s` within the feasible narration budget (default 25–75 s; shorter plans may allow 5–24 s). Reserve tail + 4 s sources card; an opted-in template may allow up to 180 s only with an explicit plan limit | orchestrator |
| 2 | research | `02_research.json` + `research.json` | PR #70: medical or not; PubMed / ClinicalTrials.gov / openFDA fact sheet | PR #70's own (fails on fewer than 3 claims); research spend counts against the job cap | research models |
| 3 | angle | `03_angle.json` | the take, 3 hooks with different devices, the judge's pick | chosen hook judge total ≥ 7; hook ≤ 14 words, on-screen text ≤ 6 words, 3 different hooks, no clickbait phrases, PR #70 sentence rules on health hooks | writer + judge |
| 4 | outline | `04_outline.json` | beats b1..bn (hook, setup, point, turn, payoff, close) with durations | first beat is the hook and ≤ 3.5 s, last is the close, beats sum to the brief's length ±10 %, each 1.5-15 s; judge ≥ 7 | writer + judge |
| 5 | script | `05_script.json` | lines per beat: caption `text`, optional `say`, claim ids | every beat has a line, beat order, word budget ±15 % (150 wpm × length; codes count as spoken), ≤ 22 words per line (longer lines are split at a clause break first), no filler phrases, nothing unspeakable after `pronounce()`, PR #70 `check_script` on health topics, and the title passes `text_violations` (no number its lines' claims do not hold); when research ran and judged the topic non-medical, a medical script fails the job (`unresearched_medical`, as in the one-shot pipeline) | writer |
| 6 | critic | `06_critic.json` | rubric scores, problems, line-by-line feedback | judge total ≥ 7.5 | judge |
| 7 | verify | `07_verify.json` | the script as it ships | health: PR #70 verifier (supported/partial/unsupported per line; a rewrite that drops the animal/cell label gets it back), coverage ≥ `VS_RESEARCH_MIN_COVERAGE`, rules; general: fact-check with rewrites for imprecise lines, no false line; hook and close beats keep a line; when lines were corrected, the critic re-judges the script as it ships (≥ 7.5) and the writer gets the corrections; health: a `say` that does more than respell names is dropped (the verifier only reads `text`), and `verification.json` is written in the one-shot shape | verify + judge |
| 8 | shots | `08_shots.json` | style bible; per shot: intent, source, subject, exclude terms, query or AI prompt, camera, overlay text, weight | every line covered, estimated shot length 1.2-5 s, 1-6 query words, AI shots have a prompt, overlay ≤ 4 words, adjacent queries differ, no needles/pills/injections on health topics (negations allowed), health overlays pass `text_violations` against their line's claims; judge ≥ 7 | writer + judge |
| 9 | assets | `09_assets.json` | up to N candidates per shot, with 320 px 9:16 thumbnails | every beat has at least one candidate | — |
| 10 | vision | `10_vision.json` | the chosen candidate per shot, downloaded | per candidate: relevance ≥ 6 (scale: 8-10 exact, 6-7 close, 4-5 subject only, 0-3 missing), quality ≥ 5, no prominent text; a failing shot is regenerated twice with the judge's better query/prompt, the last time as an AI image if stock found nothing (within the AI-shot budget); then dropped if its beat has another shot; a beat with no passing shot takes its best subject-only candidate (≥ 4, flagged), else borrows the nearest passing clip not lent before (≤ a third of beats), else the stage fails | vision |
| 11 | voice | `11_voice.json` | voice, speed, measured wpm, loudness, line spans | measured 140-160 wpm (a miss re-synthesises at speed × target / measured), narration −16 ± 1.5 LUFS | — |
| 12 | timing | `12_timing.json` + `words.json` | caption cues, shot cuts | shots contiguous and ≤ 7 s (longer holds are split), captions ≥ 250 ms and not overlapping, no caption stops mid-phrase on a function word, Whisper drift ≤ 400 ms | — |
| 13 | assembly | `13_assembly.json` + `timeline.json`, `output.mp4` | timeline (cards for hook and overlays), template effects + music bed ducked under the voice | before rendering: the timeline (real voice + tail + sources card) fits the plan's maximum length or the job fails with a user-facing message; on health topics an overlay that fails `text_violations` is dropped (`dropped_overlays`) and a failing title fails the job. After: `verify_output`: 1080x1920, h264/yuv420p + aac, duration ±150 ms | — |
| 14 | final_qa | `14_final_qa.json` | sampled frames (one per shot, up to 8) scored with the caption on screen; transcript vs script; media measurements | loudness −26..−14 LUFS, no black > 0.5 s, no frozen > 2.5 s, no caption overlaps, word error rate ≤ 20 % (Whisper), ≤ 1 frame with unreadable captions, no frame scored ≤ 2 for matching the narration, judge ≥ 5 (a safety net: the frame judge varies ±0.5 on the same video; quality is gated per stage) | vision |
| 15 | publish | `15_publish.json` | `script.json`, `media.json`, `narration.json`, `captions.srt`, `verify.json` in the legacy layout so downloads, edits and exports work unchanged | every file present | — |

`state.json` holds every stage's record: status, attempts, every gate result, tokens, cost, seconds. `summary.json`
is the same summary the job result carries (`result.director`), also written when a job fails.

## Retry groups and feedback

A resumed script repair recovers the last available schema-valid draft from its own job directory, when a
previous attempt recorded one. The writer receives that draft and the saved feedback, just as in a same-process
retry. The draft is only revision input: it does not restore an approval or skip any gate. A missing, invalid or
out-of-job draft falls back to feedback-only regeneration for an unapproved stage.

A failed gate restarts its retry group from the group's first stage, with the gate's problems and the judge's
feedback, and the previous draft: retries revise, they do not start over (a fresh draft fixed the old problems
and brought new ones in early runs). Groups: script → critic → verify; assets → vision; assembly → final QA. Every
other stage is its own group. At most 2 retries per group (`VS_DIRECTOR_MAX_RETRIES`), then `GateFailed`:
"Quality gate '<stage>' failed after 3 attempt(s): <first three problems>". Gate failures are not retried by the
worker.

Deterministic fixes are applied instead of failing where the fix is mechanical: `pronounce()` spells out codes,
units and slashes before the voice reads a line ("BPC-157" → "B P C one fifty-seven", "200 ng/ml" → "200
nanograms per milliliter"); long stock queries are trimmed; a final-QA loudness miss sets the narration gain on
the re-render; unreadable captions get a background box.

## Rubrics

Judges score 0-10 per dimension and give an overall total (their judgement, not an average). Thresholds above.

| Judge | Dimensions |
|---|---|
| hooks (angle) | stop (would a scroller stop in 2 s), curiosity, specific, honest, brief |
| outline | one idea per beat, progression, payoff, ending, timing |
| script critic | hook, clarity, specific, spoken, flow, ending, restraint (health topics: never ask for facts beyond the cited claims) |
| shot list | literal, findable, variety, consistency, safety ("overlay" text is drawn by the editor, not in the image) |
| vision QA | relevance (the named subject must be visible), quality (sharp, no artifacts, no warped anatomy), text in image, style |
| final QA | visual, caption legible, matches narration |

The exact wording is in `src/video_studio/director/prompts.py`; the same dictionaries feed the judges.

## Stock and AI images

`ai_image` shots go to Replicate (FLUX schnell by default, up to 4 images per prediction at $0.003 each,
Apache-2.0) when `VS_MEDIA_PROVIDER` is `replicate` or `fal` and `VS_REPLICATE_API_TOKEN` is set; then to fal.ai
(FLUX schnell, N images per request) when `VS_FAL_API_KEY` is set; else to an OpenRouter image model (one 9:16 image
per request, outputs owned by the requester under Google's API terms). When Replicate refuses the account (401, 402
insufficient credit, 403) every worker skips it for an hour (`<data_dir>/replicate-status.json`); fal does the same
with `<data_dir>/fal-status.json` after any outright refusal. With none available, shot lists are
planned with stock only. A stock shot that no search could match gets one AI image as its last regeneration.

Pexels (Pexels License) is searched once per subject and kind, 80 results, every orientation (portrait-only
results hold almost no footage of many subjects). Every result is filtered on the shot's `subject` and `exclude`
words using Pexels' own descriptions (photo alt text, video page slug), then ranked for each shot by how many of
its query and intent words the description contains, portrait first on ties. Only the top N get a thumbnail,
cut to the 9:16 centre crop the render will show, so the vision judge sees the real framing; video files are
picked so that crop is at least 1600 px tall. Regenerating a rejected shot searches the judge's better query
and goes deeper into the subject's results.

Free Pexels keys allow about 200 searches per rolling hour, and every request while throttled extends the
throttle. Searches are cached (memory and `<data_dir>/stock-cache`, 7 days), identical concurrent searches share
one request, requests are paced one per 1.2 s, and after a repeated HTTP 429 the job stops searching for two
minutes: a throttled first pass fails the job as retryable (the worker retries later), a throttled regeneration
leaves the shot to be dropped or borrowed. Without a Pexels key (offline mode) each shot gets a procedural still
and vision QA is skipped.

## Models and cost

| Setting | Default | Used for |
|---|---|---|
| `VS_PIPELINE` | `legacy` | opt-in: `director` runs this pipeline (about $0.33-0.51 a video on Haiku 5.5, estimated, see below); `legacy` (and `auto`, kept for older `.env` files) runs the one-shot pipeline (<= $0.04 a video) |
| `VS_ORCHESTRATOR_MODEL` | `z-ai/glm-5.3` | the one top-level coordinator: the brief (the producer's plan for the whole video). Any stronger OpenRouter model can replace it; the price of GLM 5.3 is not in the repo |
| `VS_DIRECTOR_WRITER_MODEL` | `anthropic/claude-haiku-5.5` | angle, outline, script, shot list (workers) |
| `VS_DIRECTOR_JUDGE_MODEL` | `anthropic/claude-haiku-5.5` | hook, outline, critic, general fact-check, shot-list judges (workers) |
| `VS_DIRECTOR_VISION_MODEL` | `google/gemini-3.8-flash` | vision QA, final QA (kept: no evidence in the repo that Haiku 5.5 accepts images via OpenRouter) |
| `VS_DIRECTOR_CHEAP_MODEL` | `anthropic/claude-haiku-5.5` | no stage calls it since the brief moved to `VS_ORCHESTRATOR_MODEL`; kept as a setting |
| `VS_DIRECTOR_IMAGE_MODEL` | `google/gemini-3.1-flash-lite-image` | AI images when fal.ai is unavailable (OpenRouter, ~$0.035 each); empty = stock only |
| `VS_DIRECTOR_MAX_AI_SHOTS` | `8` | AI images per video, planned plus rescued |
| `VS_RESEARCH_VERIFY_MODEL` | `VS_DIRECTOR_JUDGE_MODEL` in director jobs | health-topic verifier (PR #70); the one-shot pipeline keeps `VS_OPENROUTER_MODEL` |
| `VS_OPENROUTER_MODEL` | `anthropic/claude-haiku-5.5` | one-shot scripts, research agents (unless `VS_RESEARCH_MODEL` is set), metadata |
| `VS_DIRECTOR_MAX_USD_PER_JOB` | `1.00` | hard cap on OpenRouter + fal spend per job |
| `VS_DIRECTOR_CANDIDATES` | `3` | candidates per shot |
| `VS_DIRECTOR_MAX_RETRIES` | `2` | retries per gate group |
| `VS_DIRECTOR_MUSIC` | `auto` | a music bed ducked under the voice when the template has none; `off` |
| `VS_DIRECTOR_ALIGN` | `auto` | Whisper word timing when the `asr` extra is installed; `off` |

Every LLM call logs `research llm call` (step, model, tokens, cost, seconds) and every stage logs `director
stage` (attempt, passed, score, cost, tokens, seconds, total spent). Costs come from OpenRouter's `usage.cost`.

**Cap and graceful degrade.** A call starts only if its expected cost fits under the cap: the role's typical cost
(writer $0.05, judge $0.03, verify $0.02, image $0.04, vision $0.008, cheap and orchestrator $0.002; the text
values were set for Sonnet and stay as a conservative cap, the orchestrator value is the brief's old one) or the largest call of that
role seen in the job, whichever is higher. Past 70 % of the cap the job switches to saver mode: judges are skipped
(their gates pass on deterministic checks and are marked `degraded`), one candidate per shot, no AI images; the
cent-sized vision checks keep running until a call no longer fits, and a cap hit there falls back to unjudged
rather than failing. If even a writer call does not fit before the script exists, the job fails with "the
per-job cost cap ($1.00) was reached before <stage>". The health-topic fact-check is never skipped: without
budget for it the job fails. Measured costs per stage: [RESULTS.md](RESULTS.md#cost-per-video-per-stage). Those figures were measured on the
Sonnet writer and judges (2026-10-25) and are history; they are not the current estimate.

**Estimated cost on Haiku 5.5 (UPS-686).** Haiku 5.5 is $0.10 per Mtok in and $0.50 per Mtok out. A typical writer
call (6,000 in, 2,000 out) costs 6,000 x $0.10/M + 2,000 x $0.50/M = $0.0016; a judge call (4,000 in, 600 out) costs
$0.0007. The token counts are assumptions, not measurements. Applied to the call counts of the five measured videos
(7 writer and 7 judge calls on BPC-157, and similar on the others), all text calls come to about $0.01-0.02 a video.
The measured text stages were $0.20-0.49 a video on Sonnet. Images, vision QA and research are not changed by this
switch, so the estimate is the measured non-text spend plus the Haiku text spend: $0.33-0.51 a video. Two caveats
make it a floor until re-measured: Haiku 5.5 uses a tokenizer that yields about 30 % more tokens than Haiku 4.5, and
without a reasoning setting it thinks at `medium` effort, which bills thinking tokens as output (the calls here do
not set one). The GLM 5.3 orchestrator price is not in the repo; its one brief call is not included.

## Resume

Every stage writes its artifact and record before the next starts. When the worker retries a job (a transient
error, a crash, a lost worker), the runner loads every passed stage's artifact and continues at the first stage
that has not passed; spend so far is kept, so the cap covers all attempts. Newly passed script, critic and verify
artifacts are bound to their exact JSON bytes by SHA-256 in state.json; a changed bound artifact stops resume
before further generation. Older unbound artifacts retain schema validation only. This detects artifact replacement,
not deliberate modification of both the artifact and its state record. Edit and export jobs carry a finished
timeline and no director state: they re-render through the one-shot path unchanged.

## Dashboard

The job page lists the 15 stages while a director job runs, and for finished or failed jobs a "Quality gates"
panel: each gate's score against its bar, retries, and the job's cost against its cap.

## Production notes (2026-10-25)

- fal.ai answers HTTP 403 "Exhausted balance": AI shots use OpenRouter images (~6x fal's price) until the balance
  is topped up.
- The Pexels key allows about 200 searches per rolling hour. The five sample jobs used 10-86 searches each
  (cached pages are free), so roughly 2-10 director videos an hour; a throttled first search is retried by the
  worker. Pexels raises the limit for free on request.
- Word timing needs the `asr` extra (faster-whisper), which the image installs since #71. Without it, captions
  fall back to exact per-line spans spread by length inside each line (timing gate marked `degraded`).

## Running it

```bash
uv run pytest tests/test_director_*.py                         # offline: scripted and recorded LLM replies
uv run pytest -m live tests/test_director_live.py              # opt-in: brief to shot list on OpenRouter (~$0.15)
uv run python scripts/director_samples.py OUT --topic "TOPIC" --template cinematic [--record DIR]
VS_PIPELINE=director VS_SCRIPT_PROVIDER=openrouter uv run video-studio render "TOPIC" --out DIR
```

### Combined director QA and recovery candidate (2026-11-28)

The isolated integration branch combines the checkpoint recovery work in #328 with
final media measurement, review coverage, researched export checks and cancellation
in #332. Path containment and saved checkpoint validation run before cached
publication checks. A substituted completed render is attributed to the earlier
assembly checkpoint, while changed captions or other exports fail publication.
The final media probe is followed by another export-byte comparison, so a
sidecar changed during probing cannot produce a successful verification receipt.
Older checkpoints without final QA or export attestations are not silently
promoted to verified completed jobs. This is an unverified integration candidate;
run the full offline director render and local gate before release.
