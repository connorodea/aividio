# Offline director release pilot

On the exact combined candidate (#341), with the repository dependencies already installed:

```bash
uv run --offline python scripts/director_offline_pilot.py var/director-pilot-01
uv run --offline pytest tests/test_director_offline_pilot.py -q
VS_GATE_REMOTE=0 scripts/gate.sh
```

The first command runs only the existing real-FFmpeg director fixture test with scripted
model replies, generated stock images and tone audio. It requires a fresh output directory.
It retains the fixture job, JUnit report, measured ffprobe data, strict video/audio decode
result and export hashes in `evidence.json`, but only if the test passed (not skipped) and
all 15 stages and all six canonical export attestations agree. No API keys, paid calls,
remote gate or publication are needed. The test uses synthetic media, not spoken narration.

This is a short portrait director integration proof, not a multi-minute 16:9 VS-15
benchmark, actual fact verification, human quality approval, or production readiness.
The default short templates still cap narration at 75 seconds. The candidate now supports
an opt-in `Template.director_max_narration_s` (75–180 seconds) at the brief/outline stages,
only when an explicit existing plan budget is supplied. The tail and potential four-second
sources card are reserved before planning. No built-in template opts in yet. This is not
full long-form support: script/shot prompts, illustrated media integration, render evidence,
plan entitlement and quota verification remain required before a multi-minute pilot is credible.
Do not post a local-gate status on the strength of this command alone.

## Verification of the collector (not the director)

On code commit `5454301d93968395a2272c43abb9dad4c5ef1950`, the two
GitHub-readback Python files matched Git blob hashes
`813bf32dbe9e3a9cd8a7e459734a5acfc5137afb` and
`590c975fd0d87ef50c860e70b9e6f017da33cf57`. Standalone pytest without the
repository conftest: 9 passed in 0.04s. The collector also probed and strictly decoded
an actual synthetic MP4 (not produced by the director), with simulated stage and hash
metadata; changing a caption after binding was rejected. Reproduce the synthetic media:

```bash
ffmpeg -hide_banner -loglevel error -y -f lavfi -i color=c=blue:size=1080x1920:rate=30 \\
  -f lavfi -i sine=frequency=440:sample_rate=48000 -t 10 -c:v libx264 \\
  -preset ultrafast -threads 2 -pix_fmt yuv420p -c:a aac fixture.mp4
ffprobe -v error -show_entries stream=codec_type,codec_name,width,height,duration,r_frame_rate:format=duration \\
  -of json fixture.mp4
ffmpeg -v error -xerror -i fixture.mp4 -map 0:v:0 -map 0:a:0 -f null -
```

Measured: 1080×1920, H.264/AAC, 30 fps, both streams and container 10.000 s;
SHA-256 `c8570f467b8658419a68eb34b25a4fe654188029978e933289f7299833f73440`.
This is not a passing full fixture report. The complete test and local gate are still
unexecuted because the isolated environment cannot resolve github.com for checkout.


## Duration planning verification (not an extended video render)

At candidate code head `5710d0ff82e50d00258085d9122bad63a0f4bb3b`, standalone pytest of the exact
GitHub-readback `duration.py` and `test_director_duration.py` passed 15 tests in 0.06 s
(blob SHAs `915a6203d9cf6f700ad0e64b1680c05920cdfb46` and
`749278dd7ebf55760857ce2c3f7362911c6e8a0d`). The tests include 5,310
budget/template combinations (including infeasible budgets), short prompt preservation,
and feasible extended beat counts. No provider calls or render were made in this iteration.
The two added repository gate tests and updated ten-second runner fixture remain unexecuted.

Reproduce on the checkout with installed dependencies:

```bash
uv run --offline pytest tests/test_director_duration.py tests/test_director_gates.py tests/test_director_runner.py -q
```

The full repository gate and offline director pilot remain blocked in the isolated
environment. The extended ceiling is a bounded planning capability, not a commercial
plan change or permission to run a longer production job.

## Extended narration-to-shot feasibility

For an opt-in brief over 75 seconds, the script and verified-script gates reject a line
that cannot fit the existing 1.2–5 second estimated shot limits, or a script requiring
more than the existing 60-shot schema. The shot writer receives the feasible per-line
count ranges and total cap; estimated durations use spoken rather than caption words.
The default short prompts and estimate path are unchanged. This is a planning constraint,
not a reference-profile pace target, an entitlement change, or evidence of a long-form render.

```bash
uv run --offline pytest tests/test_director_pacing.py tests/test_director_gates.py -q
```

The actual timing stage still checks measured voice and shot timings. VS-15 illustration
integration, reference-profile-driven pacing and end-to-end render verification remain open.

Standalone verification at code head `df4c2883044751ebf25ecf83890d7fd8bce77d00`:
12 tests passed in 0.07 s on Python 3.13.5, using exact GitHub-readback blobs
`cc11d3e788054e59cd0e19996cb187637ef67c26` and `61c949b9316034c25a1fb3df96686cb5ec844862`
without repository conftest. The tests compare 6,000 word/shot-count combinations and
check a feasible 450-word, nominal 180-second script budget. No director job or media
was rendered. The three added repository seam tests and full gate remain unexecuted:
direct GitHub checkout again failed DNS; Docker and Celery are not installed here.

## Sparse ASR caption boundary regression

Code head `ee24e5e58bbcf1514a25d7aceec2190c23639e94` preserves all display
phrases and their order when rounded word indices produce the same timestamp or
insufficient display time. The estimated-caption path is unchanged; the existing
timing gate still rejects genuinely too-short cues. This prevents a false overlap
at a collapsed boundary but does not prove the recognized words, caption
legibility, or narration quality.

Standalone pytest (Python 3.13.5, no repository conftest): 8 passed in 0.06 s,
including 2,002 ordered timestamp combinations. The two exact GitHub-readback
blobs matched `git hash-object`:
`a135b61d590c3f6b6f9bd276fd5ec7b4e6a6b3d1` (helper) and
`2611d30a222b472391ef9e3b2a22458c9110e7f1` (tests).
The new actual timing-module seam regression has not run. No new render was
produced. Checkout remains blocked by GitHub DNS resolution; Celery, Docker and
Ruff are unavailable. On the full dependency-installed candidate:

```bash
uv run --offline pytest tests/test_director_caption_schedule.py tests/test_director_gates.py -q
uv run --offline python scripts/director_offline_pilot.py var/director-pilot-01
VS_GATE_REMOTE=0 scripts/gate.sh
```


## Bounded narration-aligned shot cuts

At code head `abde2f29ccc1e3cfef8fcb685a711f56ab829e5e`, the weighted timing allocator reserves a positive interval for every
remaining shot before snapping to a word boundary. The existing short-shot folding remains
in place. The timing gate additionally rejects zero or negative shot lengths even if the
total duration and adjacent boundaries appear consistent.

Standalone Python 3.13.5 pytest (no repository conftest): 14 passed in 0.02 s,
including 648 dense/sparse word-boundary and weight combinations. Exact GitHub-readback
helper and test files matched `git hash-object`:
`2caed87695411fe14e6d496690ba2f41ac32af66` and
`8462088b74c41daead8536bcf9cc00b02753ccb6`.
The prior raw scheduling algorithm reproduced boundaries [0, 1300, 1100, 3000]
(a -200 ms interval); the new allocator returns [0, 1300, 1301, 3000] before folding.
This is a timing-unit proof, not a complete timeline/render proof.

Two new repository timing-gate cases remain unexecuted. Git checkout still fails DNS
resolution; Celery is absent. No new video was rendered, no provider calls were made,
and the full pilot and gate remain unexecuted.

```bash
uv run --offline pytest tests/test_director_shot_schedule.py tests/test_director_gates.py -q
uv run --offline python scripts/director_offline_pilot.py var/director-pilot-01
VS_GATE_REMOTE=0 scripts/gate.sh
```


## Extended final visual review

Extended briefs (over 75 seconds) now review each rendered visual clip's midpoint, not
just eight positions across the episode. Requests use at most eight frames each and
at most 180 frames in total. Local response indices must be complete and unique;
the aggregate preserves global frame indices and the lowest batch score. A budget
refusal stops the stage instead of accepting a partially reviewed extended video.
The existing short-form sample and degraded-pass behavior are retained. This is
midpoint coverage, not a continuous visual inspection or reference-derived scorecard.

```bash
uv run --offline pytest tests/test_director_review_batches.py tests/test_director_final_review.py -q
````

Isolated verification on code `41d640debe0473cd46c22ca28b5dd6e655667df4`: 17 tests
passed in 0.13 s (Python 3.13.5), using GitHub-readback helper and test files whose
Git blob hashes were independently matched (`f663573149a1cb1e0a1373ca918fd8c321a54af4`
and `248162a1b19695ca099aa1e3cbbbcc19ed8c7a80`). The harness used the existing
FrameScore, FinalReview and ProviderError class definitions extracted from GitHub;
the vision responses were test doubles. A max-score negative control reproduced
the weak-batch failure. The three new full-module boundary tests, full pilot and
local gate remain unexecuted; direct GitHub checkout failed DNS and Docker/Celery
are unavailable. No new media render or paid provider call. Actual cost and
visual quality of extended production remain unverified.

## Cooperative cancellation during final visual review

Code head `a1838c62fa17026133c9c2bae9bc00f8f80ed702` connects the existing runner cancellation signal to final QA.
The stage checks before and after measurement, transcription, frame extraction and each
vision batch; cancellation during the last batch or a cap refusal cannot return a partial
approval. In-flight FFmpeg or provider calls are not forcibly interrupted. The runner's
existing exception and usage-accounting path are preserved; full persistence is unverified.

Isolated pytest against the GitHub-readback `run_final_qa` function (FNV-1a 618949209),
with dependency doubles including the batching driver, passed 8 cases in 0.06 s:
pre-start, measurement, transcription, frame extraction, first batch, final batch,
cap refusal with cancellation, and normal completion. This is not the repository suite.
Three new repository seam cases remain unexecuted. Direct checkout still fails DNS.
No media render or paid call was made in this iteration.

Reproduce on the exact candidate with installed dependencies:

```bash
uv run --offline pytest tests/test_director_final_review.py tests/test_director_runner.py -q
VS_GATE_REMOTE=0 scripts/gate.sh
```


## Independent stream coverage evidence (not a director run)

Code commit `5b9c62af251fdcc68388ceafd0a1b63007a65219`: the evidence collector now requires H.264/yuv420p,
30 fps and independently measured audio and video start/end coverage within 150 ms of
container duration. Strict decoding alone does not establish that both streams cover the video.
The nine new regressions passed in 1.57 s on Python 3.13.5 using GitHub-readback
`probe`, `verify_streams`, probe fixture and new tests (FNV-1a 4209875264, 1842289668,
583064964 before formatting-only line wraps). Two cases invoked actual FFmpeg 7.1.5:

| Synthetic fixture | Video | AAC audio | Container | Strict decode | Coverage check |
|---|---:|---:|---:|---|---|
| Complete | 10.000 s | 10.000 s | 10.000 s | passed | passed |
| Truncated | 10.000 s | 2.000 s | 10.000 s | passed | rejected |

Both are 1080×1920 H.264/yuv420p at 30 fps, blue picture and sine tone.
SHA-256 complete: `c8570f467b8658419a68eb34b25a4fe654188029978e933289f7299833f73440`;
truncated: `1b173554a3c83ce2ccf726f91fef13516c266eaa3c1c74971cefba29104afb7a`.
Reproduce both renders with `uv run --offline pytest tests/test_director_offline_pilot.py -k real_fixture_stream_coverage -q`.
Existing collector regressions and the full director fixture were not run in this iteration.
Direct checkout still fails DNS; no local-gate attestation, provider calls or production readiness.


## Combined landscape canvas/motion integration

Code candidate `5f8fbdf8887f9a1ddb424d2d26d9f35066b0316f` integrates the exact
motion/canvas snapshot of #336 (`fd8545e87edcfe67df8428b13a60b32196e3406b`) with #341.
Nine non-overlapping blobs were copied byte-for-byte; four overlapping code/test files
were reconciled. The default portrait canvas is omitted from the saved request fingerprint
for backward compatibility. Non-default canvas and explicit narration ceiling stay bound.
No existing template defaults or commercial duration limits changed.

Reproduce the new repository-level tests on the dependency-installed candidate:

```bash
uv run --offline pytest tests/test_director_runner.py -k 'landscape or canvas_checkpoint' -q
uv run --offline pytest tests/test_director_media.py tests/test_templates.py tests/test_render.py -q
uv run --offline python scripts/director_offline_pilot.py var/director-pilot-01
VS_GATE_REMOTE=0 scripts/gate.sh
```

These repository commands are **not yet executed** on the combined candidate. An isolated
Python 3.13.5 harness executed the exact GitHub-readback `_segment_cmd`,
`_require_same_request` and `Template` class excerpts (FNV-1a 5871684, 2196856871,
2111041866), with timeline/context/settings and effect/style dependencies replaced by
small test doubles. Eleven pytest cases passed in 4.75 s, including four invalid canvas
cases, legacy portrait and landscape/duration request binding, and five actual FFmpeg
2-second 1920x1080 segments for push-in, pull-out, pan-left, pan-right and parallax.
Each segment measured H.264/yuv420p, 30 fps, 60 frames, 2.000 s. The segments were
concatenated and muxed with synthetic 440 Hz tone using FFmpeg 7.1.5:

```bash
printf "file '%s'\\n" push_in.mp4 pull_out.mp4 pan_left.mp4 pan_right.mp4 parallax.mp4 > segments.txt
ffmpeg -hide_banner -loglevel error -y -f concat -safe 1 -i segments.txt \\
  -f lavfi -i sine=frequency=440:sample_rate=48000:duration=10 \\
  -c:v copy -c:a aac -t 10 fixture-landscape.mp4
ffprobe -v error -show_entries stream=codec_type,codec_name,width,height,pix_fmt,avg_frame_rate,nb_frames,start_time,duration:format=duration \\
  -of json fixture-landscape.mp4
ffmpeg -v error -xerror -i fixture-landscape.mp4 -map 0:v:0 -map 0:a:0 -f null -
```

Measured concatenated fixture: 1920x1080, H.264/yuv420p, AAC, 30 fps, 300 frames,
video/audio/container duration 10.000 s, both streams start 0.000 s; strict decode passed.
SHA-256 `d6e15d01fb11b08ba34111ad15e75cb9bc7c2fd2d1ce169f4543cf8b038fe2e1`.
This is a synthetic geometric still and tone, not a director execution or an original
narrated video. #336's reported full gate is not proof of #341. The full checkout remains
blocked by GitHub DNS resolution; Docker/Ruff are absent. The portrait collector is still
portrait-specific. Doodle sanitisation, Chromium capture reconciliation and character lock
(#334/#337/#338/#339), template/scene writing, sourced claims, human review and multi-minute
render are still open. No local-gate status was posted.

## Combined doodle asset/provider integration

Code candidate `b6edc726d643cdd302f7431e06d0c4a4ecf2a0e3` brings the remaining #334/#337/#338 stack
(`bc9c116f11c68f0d64ee55609779f7a726f310ea`) into #341. The 35 changed files include 29
byte-identical source blobs. Reconciled the dependency/lockfile entries without removing
main dependencies, the two director model/context comments, plan evidence and provider
regression. Doodle remains opt-in. The regression now covers explicit AI/stock/default
requests with remote image providers configured and checks that no remote visual provider
is selected. The upstream provider still requires pre-written scene IDs; automatic episode
character-sheet binding, generated scenes and #339's Chromium executable override are not
established by this integration.

Actual isolated Python 3.13.5 pytest: 8 passed in 0.19 s, running the GitHub-readback
`build_director` excerpt (FNV-1a 586240858) with dependency doubles; six doodle cases
(AI/stock/default, supplied/fresh provider), procedural default and missing writer key.
The expanded repository regression was added but not run.

Direct asset-only smoke: Chromium 144.0.7559.96 (Python Playwright, system executable,
network disabled) rendered exact GitHub scene fixtures `s004.svgfrag` and `s011.svgfrag`
(blob SHAs `110228f7c886eed74296184d3870960df07d0488` and
`043a5e18755e785ce02c6cd1fe3124da8c8af9e8`). Seven exact kit definition excerpts
(ink, head-base, head-happy, body-stand, prop-arrow, prop-mirror, prop-heart; combined
FNV-1a 2303129050) were inserted into a local SVG wrapper. Both PNGs were 1920x1080
and nonblank. This direct browser smoke bypassed the repository sanitizer/capture/provider;
it is not a director run or evidence of the security boundary. Two stills, two seconds each,
were encoded and muxed with a synthetic 440 Hz tone using FFmpeg 7.1.5:

```bash
for scene in s004 s011; do
  ffmpeg -hide_banner -loglevel error -y -loop 1 -framerate 30 -i "$scene.png" \\
    -t 2 -c:v libx264 -threads 2 -pix_fmt yuv420p "$scene.mp4"
done
printf "file '%s'\\n" s004.mp4 s011.mp4 > segments.txt
ffmpeg -hide_banner -loglevel error -y -f concat -safe 1 -i segments.txt \\
  -f lavfi -i sine=frequency=440:sample_rate=48000:duration=4 \\
  -c:v copy -c:a aac -t 4 illustrated-fixture.mp4
ffprobe -v error -show_entries stream=codec_type,codec_name,width,height,pix_fmt,avg_frame_rate,nb_frames,start_time,duration:format=duration \\
  -of json illustrated-fixture.mp4
ffmpeg -v error -xerror -i illustrated-fixture.mp4 -map 0:v:0 -map 0:a:0 -f null -
```

Measured: H.264/yuv420p, AAC, 1920x1080, 30 fps, 120 frames, both streams start
0.000 s and video/audio/container each last 4.000 s. Strict decode passed. SHA-256
`f892c6ba30dda4dbecf1c019878e029106111873af1cab81083e74d54fe214bb`.
These are pre-existing illustration fixtures and a tone, not original generated or narrated content.

Reproduce the actual repository path on a dependency-installed checkout with Chromium:

```bash
uv run --offline pytest tests/test_illustrate_sanitize.py tests/test_illustrate_build.py tests/test_illustrate_character.py -q
uv run --offline pytest tests/test_illustrate_raster.py tests/test_illustrate_provider.py tests/test_graphics_render.py -q
uv run --offline pytest tests/test_director_runner.py tests/test_director_media.py -q
VS_GATE_REMOTE=0 scripts/gate.sh
```

These repository commands remain unexecuted on the combined head; direct GitHub checkout
fails DNS, Docker/Ruff absent. No local-gate status or paid provider calls. Source PR gates
apply to their own heads only. No production-ready claim.

## Configured doodle character preflight

Code `280339e8828956664b07c8a70e3259d4e1138cac` binds the default structural character sheet to every
configured pre-written scene, preflights the entire manifest before the director starts, and retains the
same sheet on the provider for every fetch, including cache hits. Non-doodle paths are unchanged.

Isolated Python 3.13.5 pytest: 10 passed in 0.09 s using the exact GitHub-readback `_doodle_media`
excerpt (FNV-1a 2403653133) and doubles for the sheet, lock report and provider. Seven malformed or
missing manifests were refused before sheet creation, two later-scene violations prevented provider
construction, and the valid case retained the exact preflight sheet. This verifies factory control flow,
not actual SVG parsing, character appearance, cache behavior or a complete director run.

Reproduce the five new full-module regression cases with installed dependencies:

```bash
uv run --offline pytest tests/test_illustrate_provider.py -k configured_doodle -q
uv run --offline pytest tests/test_illustrate_character.py tests/test_illustrate_provider.py -q
VS_GATE_REMOTE=0 scripts/gate.sh
```

These repository commands were not executed: `git ls-remote` to GitHub still fails DNS resolution;
Docker/Ruff are absent. No new media render or local-gate status. This is the default sheet for an
operator-authored manifest, not automatically generated cast/scene writing. Manifest identity across
resume, generated episode-specific art, rendered same-character scoring and a multi-minute pilot
remain open. No paid provider calls or commercial plan changes.

## Doodle manifest identity across resume

Code `73b5302d8073b215fd55ab8a9b585b50d29be46f` binds the configured scene mapping, kit definitions and character sheet
by a canonical SHA-256 digest in new director request checkpoints. The provider snapshots the mapping;
reordered keys preserve identity. Changed scenes/sheet, removing the provider, an unbound old request,
and a callable source without a stable manifest are refused before stage replay. Non-doodle request
fingerprints are unchanged.

Isolated Python 3.13.5 pytest: 8 passed in 0.18 s. The exact GitHub-readback provider class header,
constructor/digest, request-binding helper and regression test excerpts matched FNV-1a
1717635563, 1772392009 and 934635374. The harness used State, CharacterSheet, kit, template and
CheckpointError doubles; real SHA-256 and temporary file I/O. This is not a full runner execution,
actual kit rendering or an end-to-end resume test. No new media generated or paid API calls.

Repository reproduction (not executed here):

```bash
uv run --offline pytest tests/test_illustrate_provider.py -k 'manifest_digest or checkpoint_binds_manifest' -q
uv run --offline pytest tests/test_director_runner.py tests/test_illustrate_provider.py -q
VS_GATE_REMOTE=0 scripts/gate.sh
```

Direct GitHub checkout still fails DNS resolution; Docker and Ruff unavailable. No local-gate status
posted and no production readiness claim. Generated scene writing, full original multi-minute
pilot and independent verification remain outstanding.

## Bound illustration vision approval

Code `d9a90749d93a9e84255cc77221d466f23e8bb669` removes the unconditional doodle vision bypass. Each fixed-manifest shot requires exactly one local doodle candidate and exactly one passing score at index zero. Missing budget, missing/duplicate score, low relevance, text in image, missing asset and wrong source fail closed. The director does not substitute another query, borrow another shot or retry a terminal fixed-manifest rejection. Transient provider errors still propagate through the normal error path. Procedural and stock behavior are otherwise unchanged. The existing two-scene render regression now supplies recorded vision verdicts and asserts the real vision gate passed before assembly; it does not call a paid provider.

Actual isolated Python 3.13.5 pytest: **11 passed in 0.05 s**. Exact GitHub-readback `_doodle_mode` / `_judge_doodle` and doodle branch of `gate_vision` matched FNV-1a 2351703026 and 1137554590. The harness exercised these excerpts and the assignment helper with simplified Pydantic model, context, budget and judge doubles; the judge was not a live model. The ten parameterized scenarios and one incomplete/borrowed/empty coverage test passed. Full-module and revised two-scene renderer tests were not executed. This is not evidence of character appearance, source accuracy, generation/repair of scenes, or a real integrated render.

Reproduce on a dependency-installed checkout:

```bash
uv run --offline pytest tests/test_director_media.py -k bound_doodle -q
uv run --offline pytest tests/test_illustrate_provider.py::test_director_doodle_renders_two_scene_landscape_mp4 -q
VS_GATE_REMOTE=0 scripts/gate.sh
```

Direct GitHub checkout continues to fail DNS resolution, and Docker/Ruff are unavailable here; no local-gate status, new video, paid calls or release approval. Next: generated scene writing and its bounded repair policy, actual application capture, complete director fixture and original multi-minute pilot. The fixed manifest intentionally cannot repair by mutating its identity.
