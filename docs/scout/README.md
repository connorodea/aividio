# Faceless niche scout (UPS-692, slice 1)

`video-studio scout "<topic>"` prints ranked faceless-channel niche ideas. Each idea shows the evidence it came from,
or says it is untested.

```
Niche ideas for "study music" (no sources supplied, so every idea is untested):
1. Lo-fi study mix - music with captions
   Why: Fits a study topic with no on-camera host.
   From: nothing yet - untested idea
```

## Run it

```bash
video-studio scout "study music"
video-studio scout "study music" --evidence sources.json --limit 3
```

- Needs `VS_OPENROUTER_API_KEY` in `.env`. The model is `VS_OPENROUTER_MODEL` (default `anthropic/claude-haiku-5.5`).
- `sources.json` is a list of `{"id": "e1", "title": "...", "url": "...", "text": "..."}`. Ids must be unique.

## Rules the code enforces

- An idea can cite only ids from the evidence file. Unknown ids are dropped, never invented.
- A number in an idea's wording must appear in the topic or the evidence text, or the idea is dropped
  (`dropped_unsupported` in the report).
- Ideas with evidence come first, ranked by how many sources back them.
- Nothing fetches data. Slice 1 has no YouTube or keyword source, so no view counts or other figures are ever shown.

## Code

- `src/video_studio/scout/niches.py`: `scout_niches`, `run_scout`, `load_evidence`, `format_report_lines`.
- `src/video_studio/cli.py`: `_scout` and the `scout` subcommand.
- Tests: `tests/test_scout.py` (fake LLM, no network).

## Not in slice 1

- Automatic evidence gathering (YouTube channel stats, keyword volume). Needs a licensed data source first.
- Reverse-engineering a channel's format from its videos.
- Upstream: `connorodea/faceless-scout` (commit `d4ae2dc`) contains only a README, so nothing was ported.
  See `docs/P0_LICENSE_AUDIT.md`.

## Archived [34-niche study](research/report.md) from PR #402

### Reading the rankings

**Audience.** Intel's demand_score averages the final 12 complete months. Growth divides this by the
previous 12-month mean and subtracts one. A zero baseline gives unknown. The local nearest-neighbor model
finds the most similar other traffic series by positive cosine similarity after log(1 + views) and centering.
It can surface common trends across unrelated categories. Treat it as a comparison aid only.
A single article can be a poor proxy for an entire niche. No conversion to video views or search volume is assumed.

**Commercial.** Each qualitative factor is a judgment from 1 (weak) through 3 (plausible) to 5 (strong).
Ads reflect proximity to a purchase, sponsor reflects potential vendor categories, affiliate reflects
a natural product demonstration, fit reflects whether a specific buyer could attribute leads to the videos.
Automation favors repeatable recording with low manual effort. Life favors enduring lessons over changing
interfaces or rules. Saturation estimates how many obvious substitutes an audience could find. Generic
tutorials rate higher than specific operational workflows. None are observed prices or competitive counts.

Scale each rating as (rating − 1) / 4. Headroom equals one minus scaled saturation. Economy equals
max(0, 1 − cost / ceiling), using the owned cost budget or the managed fee. A score is 100 times the weighted
mean. Weights must be nonnegative with positive total. Receipts never influence owned rank. The default weights are

|Input|Owned|Managed|
|---|---:|---:|
|Ads|15|0|
|Sponsor|20|0|
|Affiliate|20|0|
|Customer fit|0|40|
|Automation|10|15|
|Life|10|10|
|Competitive headroom|15|5|
|Economy|10|30|

Cost equals overhead plus videos times asset cost plus hourly rate times total hours. Managed hours include
account management. Profit equals receipts less cost. Margin divides profit by nonzero receipts. Stress
recomputes costs and ranks after raising labor. Flat reranks with saturation set to 3 throughout.
Confidence stays low for all commercial outcomes until verified revenue, production logs, channel samples
and buyer evidence exist. Article counts alone cannot lift that confidence.

