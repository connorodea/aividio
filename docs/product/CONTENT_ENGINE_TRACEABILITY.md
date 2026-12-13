# Content engine traceability

Maps every numbered requirement in sections 2–7 of [AIVIDIO_CONTENT_ENGINE.md](AIVIDIO_CONTENT_ENGINE.md) (with the owner adjustments of 2026-12-12) to the `plan.json` tasks and the code that cover it.

Status key:

- **HAVE**: code exists in the repo and is exercised by tests; the requirement as written is met.
- **PARTIAL**: some of the requirement exists in code, or a task covers the rest but is not Done.
- **MISSING**: no code for the requirement.

Task ids `VS-15-008` to `VS-15-012` were added by this document (status Backlog). Task ids not listed in `plan.json` do not exist.

Baseline: branch `docs/content-engine-spec`, based on `origin/main`. Paths are relative to `src/video_studio/` unless shown otherwise.

## Summary

| Status | Rows |
|---|---:|
| HAVE | 17 |
| PARTIAL | 28 |
| MISSING | 16 |
| Total | 61 |

## Section 2: production modes

| Requirement | Task id(s) | Code path | Status |
|---|---|---|---|
| Mode A: deterministic programmatic animation (typography, vector graphics, diagrams, characters, explainers, narrated stories) | VS-14-002, VS-14-003, VS-14-005, VS-14-006, VS-10-009, VS-15-005 | `anim/rig.py`, `anim/shot.py`, `graphics/`, `illustrate/`, `render.py` | PARTIAL |
| Mode A: reuse of approved visual components and channel style rules | VS-14-002, VS-12-002 | `anim/rigs/`, `channels.py` (`visual_style`, `caption_style`) | PARTIAL |
| Mode B: reference-conditioned image and video generation through provider adapters | VS-11-008, VS-10-008 | `providers/openrouter_images.py` (reference images, at most ten), `providers/fal.py`, `providers/replicate.py`, `director/generated_images.py` | PARTIAL |
| Mode B: persistent character sheets, locations, props and wardrobes | VS-10-008, VS-15-009 | none for generative references (`anim/rig.py` covers 2D rigs only) | MISSING |
| Mode B: start and end anchor reference frames per shot | VS-15-009 | none | MISSING |
| Mode B: persistent, versioned Film State | VS-15-009 | none; `timeline.py` is versioned for the timeline only | MISSING |
| Mode B: validate drafts before production rendering | VS-15-010 | `director/runner.py` gates only; no draft-tier generation | MISSING |
| Mode C: choose deterministic or generative media per shot by requirement, quality and budget | VS-08-012, VS-11-008 | `director/models.py` (`source`: `stock_video`, `stock_photo`, `ai_image`), `director/shots.py`, `pipeline.py` (per-job budget tiers) | PARTIAL |

## Section 3: opportunity discovery

| Requirement | Task id(s) | Code path | Status |
|---|---|---|---|
| Outlier score = video views / median comparable video views | VS-09-011, VS-15-008 | `intel/cohort.py` (`compare_videos`: views per day against the age-bucket cohort median; not raw views over median) | PARTIAL |
| Criterion 1: relative video performance | VS-09-011, VS-15-008 | `intel/cohort.py` (`compare_videos`, `percentile_rank`); not used by any ranking | PARTIAL |
| Criterion 2: view velocity and comparable publication age | VS-09-011 | `intel/cohort.py` (`views_per_day`, `age_bucket`) | HAVE |
| Criterion 3: search demand | VS-09-011 | `intel/topic_demand.py` (`demand_score`, `trend_slope`, `measure_topics`) | HAVE |
| Criterion 4: competition | VS-15-008 | none | MISSING |
| Criterion 5: topic freshness and seasonality | VS-15-008, VS-09-011 | `intel/niche_research.py` (`blocked_topics`: repeat window only); `intel/topic_demand.py` (`trend_slope`); no seasonality | PARTIAL |
| Criterion 6: suitability for programmatic or generative production | VS-15-008 | none | MISSING |
| Criterion 7: estimated production cost | VS-15-008 | `commissioning/fixtures.py` (static `estimated_cost_usd` per fixture topic) | PARTIAL |
| Criterion 8: originality and audience value | VS-12-005 | `intel/niche_research.py` (forbidden terms, used-topic history); no originality or claim-source check | PARTIAL |
| Ranked opportunity field: topic | none (covered by commissioning slate) | `commissioning/service.py` (`build_slate`: `title`, `topic_key`) | HAVE |
| Ranked opportunity field: audience | VS-15-008 | none in the slate; `channels.py` `audience` is profile-level only | MISSING |
| Ranked opportunity field: original angle | none (covered by commissioning slate) | `commissioning/service.py` (`angle`) | HAVE |
| Ranked opportunity field: comparable evidence | VS-09-011, VS-15-008 | `commissioning/service.py` (`evidence_citations`, synthetic items only; not linked to cohort data) | PARTIAL |
| Ranked opportunity field: estimated effort | VS-15-008 | none; only `estimated_cost_usd` and `target_length_seconds` | MISSING |
| Ranked opportunity field: format | none (covered by commissioning slate) | `commissioning/service.py` (`format`) | HAVE |
| Ranked opportunity field: confidence | VS-15-008 | `commissioning/service.py` (`confidence` is the constant `synthetic_only`) | PARTIAL |
| Ranked opportunity field: rationale | none (covered by commissioning slate) | `commissioning/service.py` (`why_now`, `assumptions`) | HAVE |

## Section 4: Channel State

| Requirement | Task id(s) | Code path | Status |
|---|---|---|---|
| Channel State: Brand (name, target audience, positioning, identity) | VS-12-002 | `channels.py` (`ChannelConfig.audience`, `niche`, `tone`); no brand name, positioning or identity fields | PARTIAL |
| Channel State: Visual style (colours, fonts, original characters, animation rules) | VS-12-002, VS-14-002 | `channels.py` (`visual_style` free text, `template`, `caption_style`); no structured fields | PARTIAL |
| Channel State: Narrative style (pacing, tone, structure, storytelling principles) | VS-12-002, VS-15-001 | `channels.py` (`tone`, `series`, `restrictions`); `intel/profile.py` measures a reference, not channel state | PARTIAL |
| Channel State: Audio (approved narrator, music preferences, sound design) | VS-12-002, VS-11-005, VS-11-006 | `channels.py` (`voice`, `speed`), `voicebox.py`; no approved-narrator lock or music and sound-design preferences | PARTIAL |
| Channel State: Topic registry (proposed, approved, rejected, published) | VS-09-011, VS-12-003 | `intel/niche_research.py` (used-topic file), `commissioning/service.py` (`decide`: approve and reject), `publications.py`; no single registry | PARTIAL |
| Channel State: Performance (impressions, CTR, retention, watch time, revenue) | VS-12-007, VS-09-002, VS-06-004 | `experiments.py`; `analytics.py` (job runtimes only); no post-publication data | PARTIAL |
| Channel State: Production (budget, asset versions, publishing schedule, approval state) | VS-12-002, VS-12-003 | `channels.py` (`SpendLimits`, `Cadence`), `publications.py` (approval state), `timeline.py`; spend limits are stored but not enforced (see section 7) | PARTIAL |
| Channel configuration is versioned, reusable and inspectable | VS-12-002 | `channels.py` (immutable profile versions, `job_snapshot`) | HAVE |

## Section 5: workflow requirements

| Requirement | Task id(s) | Code path | Status |
|---|---|---|---|
| 1. Discover and rank original video concepts | VS-09-011, VS-09-008, VS-12-005, VS-15-008 | `intel/*`, `commissioning/service.py` (synthetic fixtures) | PARTIAL |
| 2. Approve a topic and generate a screenplay or scene list | VS-09-009, VS-09-011 | `commissioning/service.py` (`decide`), `director/script.py`, `director/shots.py` | HAVE |
| 3. Generate voiceover with the approved channel voice | VS-11-005, VS-11-006, VS-03-003 | `director/voice.py`, `voicebox.py`, `channels.py` (`voice`) | HAVE |
| 4. Align spoken words to precise timestamps | VS-03-004 | `align.py` (faster-whisper; kept per owner adjustment 2) | HAVE |
| 5. Editable scene and shot timeline with visuals, text, transitions and sound cues | VS-01-003, VS-04-004, VS-11-001 | `timeline.py` (visual, caption, card and audio clips; `sfx`, `music`, `transition` kinds) | HAVE |
| 6. Render each shot programmatically, generatively or both | VS-14-003, VS-14-006, VS-11-008 | `anim/shot.py`, `providers/*`, `director/media.py`, `render.py` | PARTIAL |
| 7. Evaluate content, continuity, audio synchronisation and visual quality | VS-03-007, VS-13-012, VS-15-007 | `director/measure.py` (loudness, black and frozen stretches), `director/assemble.py` (final QA), `director/review_batches.py`; no automated continuity check | PARTIAL |
| 8. Correct defects with targeted timeline changes or bounded regeneration | VS-13-012, VS-08-004 | `director/runner.py` (bounded retry groups, `max_retries`); no targeted timeline repair | PARTIAL |
| 9. Export a final MP4 with platform-ready title, description, thumbnail and captions | VS-07-008, VS-07-005, VS-12-004 | `render.py`, `metadata.py`, `caption_pipeline.py` | HAVE |
| 10. Review and approve publishing actions | VS-12-003, VS-15-007 | `publications.py` (`approve` binds artifact sha256 and metadata version) | HAVE |
| 11. Measure post-publication performance and use it for future experiments | VS-12-007, VS-09-002 | `analytics.py` (job runtimes only); `experiments.py` (no post-publication input) | MISSING |

## Section 6: closed-loop optimisation

| Requirement | Task id(s) | Code path | Status |
|---|---|---|---|
| Track topic and format performance | VS-06-004, VS-09-002 | `experiments.py`, `recommend.py` | PARTIAL |
| Track hook and opening-segment retention | VS-12-007, VS-15-011 | none | MISSING |
| Track audience retention at specific timeline events | VS-15-011 | none | MISSING |
| Track thumbnail and title click-through rate | VS-12-007 | none ("no fake CTR" rule in VS-12-007) | MISSING |
| Track watch time and audience feedback | VS-12-007 | none | MISSING |
| Track cost per completed video and per usable minute | VS-15-012 | `director/runner.py` (per-job cost in `state.json`), `production/costs.py`; no per-video or per-minute aggregate | MISSING |
| Track revenue when authenticated analytics are available | VS-15-012 | none | MISSING |
| Treat hypotheses as experiments; no causal claims from one video or automatic overwrite | VS-06-004 | `experiments.py` (two-proportion z-test; winner only at p < 0.05), `recommend.py` (evidence decay) | HAVE |

## Section 7: product guardrails

| Requirement | Task id(s) | Code path | Status |
|---|---|---|---|
| Original content, editorial value and documented asset rights | VS-01-004, VS-12-005, VS-03-002 | `docs/MEDIA_RIGHTS.md`, `timeline.py` (provenance), `director/media.py` (source records); no originality check | PARTIAL |
| Authorised APIs for analytics and publishing | VS-06-003, VS-12-001, VS-12-007 | `publisher.py`, `youtube.py`, `tiktok.py`; analytics ingestion not built | PARTIAL |
| Verify platform eligibility, disclosure and monetisation against official documentation | VS-12-002 | `channels.py` (`Disclosures`: `synthetic_media`, `description_notice`); no eligibility record | PARTIAL |
| Separate draft and final rendering | VS-15-010 | none for render tiers (VS-07-007 is script review only) | MISSING |
| Per-production spending limits | VS-12-002 | `providers/budget.py` (per-job USD for paid media), `director/runner.py` (per-job cost cap), `llm_budget.py` (per-plan monthly LLM cap); `channels.py` `SpendLimits` is never read | PARTIAL |
| Bounded retries | VS-13-012 | `director/runner.py` (`max_retries`), `llm_budget.py` | HAVE |
| Preserve editable timelines and reference assets | VS-01-003, VS-08-006, VS-15-009 | `timeline.py`, `asset_library.py`; no versioned reference-asset store for films | PARTIAL |
| Avoid publishing without the authorised approval policy | VS-12-003, VS-15-007 | `publications.py` (`approve`, `test_material_edit_invalidates_approval`) | HAVE |
| Keep provider credentials server-side and protect media access | VS-02-003, VS-02-005 | `tenant_secrets.py`, `objectstore.py` (signed URLs) | HAVE |

## Gaps and new tasks

Each MISSING row that had no planned task is covered by one task added to `plan.json`:

| New task | Priority | Rows covered |
|---|---|---|
| VS-15-008 Opportunity ranker | P2 | Criteria 4 and 6, outlier score, audience, effort (plus PARTIAL rows: criteria 5 and 7, confidence) |
| VS-15-009 Film manifest and locked references | P1 | Mode B character sheets, anchor frames, Film State (blocks the P1 reference-aware generation slice) |
| VS-15-010 Generation contract | P1 | Mode B draft validation, draft and final separation (blocks the P1 reference-aware generation slice) |
| VS-15-011 Retention at timeline events | P2 | Hook retention, timeline-event retention |
| VS-15-012 Unit economics | P1 | Cost per completed video and per usable minute, revenue (blocks the P1 feedback-loop slice) |

MISSING rows that already have a planned task do not get a new one: post-publication measurement (VS-12-007, VS-09-002), CTR and watch time (VS-12-007), and character sheets (VS-10-008, plus VS-15-009 for locations, props and wardrobes).

Known gaps not turned into tasks:

- Per-production channel spend limits are stored in `ChannelConfig` but nothing reads them. Per-job media caps and monthly LLM caps do enforce limits. This is PARTIAL and is flagged for owner decision.
- Platform eligibility and monetisation checks are a human process against official documentation. They are recorded as human follow-ups, not code tasks.
- Sculta (Blender replacement) and the Higgsfield adapter are not tracked as tasks. The Higgsfield adapter is a possible implementation of the VS-15-010 contract. Sculta is not a numbered requirement.
