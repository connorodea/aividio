# AIVIDIO — AI Content Production & Monetization Engine

## Owner adjustments (2026-12-12)

These decisions from the owner override the original text below wherever they conflict. The rest of the document is unchanged from the owner's spec.

1. **Remotion → our own native composition engine.** No Remotion licence is bought or used. Programmatic composition runs on our deterministic renderer: SVG/Chromium scenes (`src/video_studio/anim/`, `src/video_studio/graphics/`) and FFmpeg (`src/video_studio/render.py`). The "parity work" that brings this renderer to the Remotion-style examples is tracked by VS-14-003, VS-14-005, VS-14-006, VS-10-009 and VS-15-005. Mode A and workflow requirement 6 are judged against that native engine.
2. **WhisperX → keep the existing `src/video_studio/align.py` (faster-whisper).** No replacement by default. Any change needs a benchmark on the same fixtures (word-timing error against measured speech, runtime, licence) recorded before it is adopted.
3. **Blender → Sculta.** Where any 3D step is planned, Sculta is used instead of Blender. Sculta is GPL-3.0 and is only ever run as an external subprocess, never imported or linked. Its licence is audited before any use (VS-01-001 and the AGENTS.md rule to pin and audit FOSS licences).
4. **Higgsfield → optional provider adapter.** Higgsfield is one optional provider behind the generative-media contract (VS-15-010), not a dependency. Paid Higgsfield calls happen only with explicit owner approval for the specific run and budget. No default and no automatic spend.
5. **Priority order** is still set by `docs/agent/AIVIDIO_NATIVE_PRODUCTION_PROMPT.md` at commit `7673d629b21a4e2b1c27976e1629aa74a56825b8`, section 7 (execution order): P0 baseline, native animation, long-form and budget/recovery; then P1 reference-aware generation, commercial vertical slice, commissioning and channel state, and feedback loop. The plan.json priorities are not changed by this document.

Requirement-by-requirement status against this spec is in `docs/product/CONTENT_ENGINE_TRACEABILITY.md`.

## Executive summary

AIVIDIO should support automated content businesses, not just individual AI-generated videos. Combine cinematic film generation with market intelligence, programmatic animation, publishing, and performance measurement to produce original, coherent content at controlled costs.

**Positioning:** AIVIDIO — The AI-native production studio, from imagination to finished film.

**Source:** [Hey Claude, Build Me a $400/Day Faceless Channel](https://www.youtube.com/watch?v=9AEl1WTpdJ8), timestamped English auto-generated captions (0:00–13:31). This document extrapolates engineering principles from the tutorial and the previously discussed cinematic animation workflow. Revenue figures and other creator claims are not independently verified and do not establish expected results.

## 1. Technology stack

| Technology | Function | Application in AIVIDIO |
|---|---|---|
| Claude / OpenAI | Creative reasoning and structured planning | Production orchestration, scripts, shot specifications |
| vidIQ or authorized YouTube data sources | Content market intelligence | Topic discovery and opportunity scoring |
| ElevenLabs | Text-to-speech | Consistent narrator voices |
| WhisperX | Word-level audio alignment | Synchronize visuals, captions, and effects |
| Remotion | Programmatic video composition | Automated editing and rendering |
| Higgsfield | Generative image and video infrastructure | Cinematic visual production through a provider adapter |
| FFmpeg | Media processing | Encoding, audio mixing, normalization, and export |

Remotion and WhisperX are particularly valuable: they enable deterministic, time-aligned production without requiring expensive AI-generated video for every shot. Verify provider availability, commercial terms, licenses, and current API pricing before production rollout.

## 2. Production modes

### Mode A — Programmatic animation

Use Remotion to produce animated typography, vector graphics, diagrams, original characters, educational explainers, and narrated stories. Reuse approved visual components and channel-specific style rules.

**Goal:** High-volume, lower-generation-cost production with editable, deterministic timelines.

### Mode B — Generative cinematography

Use Higgsfield and compatible providers to generate reference-conditioned image and video assets. Maintain character sheets, locations, props, wardrobes, and anchor references in a persistent Film State. Validate drafts before production rendering.

**Goal:** Premium, character-driven cinematic storytelling.

### Mode C — Hybrid

Use deterministic animations for ordinary sequences and generative cinematography for shots with high creative value. Select the mode based on shot requirements, quality targets, and the available budget.

## 3. YouTube opportunity discovery

Continuously identify videos that outperform comparable content. The simple baseline:

```
Outlier Score = Video Views / Median Comparable Video Views
```

Illustrative example reported by the tutorial:

| Metric | Value |
|---|---:|
| Typical video views | 60,000 |
| Outlier video views | 2,800,000 |
| Relative performance | 46.7× |

This is evidence of possible audience interest, not a guarantee of repeatable results, and the figures are creator-reported.

### Ranking criteria

- Relative video performance.
- View velocity and comparable publication age.
- Search demand.
- Competition.
- Topic freshness and seasonality.
- Suitability for programmatic or generative production.
- Estimated production cost.
- Originality and audience value.

Compare videos of similar format, publication age, and channel scale. Use authorized data access, retain source provenance, and avoid copying other creators' scripts, characters, visual assets, or presentation.

A ranked opportunity should include a topic, audience, original angle, comparable evidence, estimated effort, format, confidence, and rationale.

**Concept:** MarketIntel applied to content production.

## 4. Persistent Channel State

Every channel has structured, versioned configuration rather than relying on an unstructured conversation or rediscovering its creative identity for each video.

| State | Contents |
|---|---|
| Brand | Name, target audience, positioning, identity |
| Visual style | Colors, fonts, original characters, animation rules |
| Narrative style | Pacing, tone, structure, storytelling principles |
| Audio | Approved narrator, music preferences, sound design |
| Topic registry | Proposed, approved, rejected, published concepts |
| Performance | Impressions, click-through rate, retention, watch time, revenue where available |
| Production | Budget, asset versions, publishing schedule, approval state |

Channel State defines the recurring configuration. Film State stores the specific screenplay, timeline, shot registry, references, assets, costs, evaluations, and approvals for a particular production.

Keep channel and film configurations versioned, reusable, and inspectable.

## 5. End-to-end automated pipeline

```mermaid
flowchart TD
    A[Market intelligence] --> B[Rank original video ideas]
    B --> C[Approve concept]
    C --> D[Screenplay and narration]
    D --> E[Generate voiceover]
    E --> F[WhisperX word alignment]
    F --> G[Scene and timeline planning]
    G --> H[Remotion animation]
    G --> I[Higgsfield generation]
    H --> J[Media assembly]
    I --> J
    J --> K[Quality assurance]
    K -->|Pass| L[Title and thumbnail generation]
    K -->|Fix| G
    L --> M[Publishing approval]
    M --> N[Performance analytics]
    N --> A
```

For wordless films, replace narration and word alignment with timed scene beats, visual events, and sound cues.

### Workflow requirements

1. Discover and rank original video concepts.
2. Approve a topic and generate a screenplay or scene list.
3. Generate voiceover using the approved channel voice when required.
4. Align spoken words to precise timestamps.
5. Create an editable scene and shot timeline with visuals, text, transitions, and sound cues.
6. Render each shot using programmatic animation, generative media, or both.
7. Evaluate content, continuity, audio synchronization, and visual quality.
8. Correct defects with targeted timeline changes or bounded regeneration.
9. Export a final MP4, together with platform-ready title, description, thumbnail, and captions as appropriate.
10. Review and approve publishing actions.
11. Measure post-publication performance and use it to inform future content experiments.

## 6. Closed-loop optimization

Every published video creates an evidence record that can inform future content decisions.

Track:

- Topic and format performance.
- Hook and opening-segment retention.
- Audience retention at specific timeline events.
- Thumbnail and title click-through rate.
- Watch time and audience feedback.
- Cost per completed video and per usable minute.
- Revenue, when authenticated analytics are available.

Treat optimization hypotheses as experiments. Do not infer causal relationships from one viral video or automatically overwrite creative rules based on a small sample.

## 7. Product guardrails

- Maintain original content, substantive editorial value, and documented asset rights.
- Use authorized APIs for analytics and publishing.
- Verify platform eligibility, disclosure, and monetization requirements against official current documentation; the video's forecasts and promotional claims should not be treated as authoritative.
- Separate draft and final rendering, with per-production spending limits and bounded retries.
- Preserve editable timelines and reference assets.
- Avoid publishing without the authorized approval policy.
- Keep provider credentials server-side and protect media access.

## Conclusion

AIVIDIO's advantage should not be access to a single generative model. Its advantage should be the reliable orchestration of market intelligence, storytelling, visual consistency, precise editing, quality assurance, and performance-driven improvement.

The recommended approach is to use AIVIDIO internally to produce original content and collect verified quality, cost, and audience-performance data before scaling the commercial product.
