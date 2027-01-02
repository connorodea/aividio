# Faceless niche scout

## Compare owned and managed channels

Start with the [34-niche comparison](research/report.md) and [six business cases](research/cases.md).
The initial research used a curated opportunity set, live Wikimedia records and manual commercial hypotheses.
No LLM, YouTube, paid sources or synthetic Channel Studio metrics contributed to the initial scores.

From the repository root with Python 3.13 and uv, reproduce the report offline after dependency installation.

```bash
folder=docs/scout/research
uv run --frozen aividio scout-business "$folder" > /tmp/scout.md
diff -u "$folder/report.md" /tmp/scout.md
uv run --frozen pytest -q tests/test_scout.py tests/test_scout_business.py tests/intel/test_outliers.py
```

The command reads the specified directory and writes to stdout. Keep each operator's inputs and exports
separate. There is no shared history or key cache. To preserve relative links export beside the inputs.
[model.json](research/model.json) contains all weights, pricing and production assumptions.
[candidates.csv](research/candidates.csv) lists distinct niche names, English Wikipedia titles, buyers,
product categories, episode concepts, risks, production hours and ratings. Copy these files into a separate
directory when testing new assumptions. For additional niches, add rows and fetch a matching snapshot.

### Opt-in collection and discovery

- **Wikimedia** requires no key. The [Analytics API](https://doc.wikimedia.org/generated-data-platform/aqs/analytics-api/)
  supplies all-access user pageviews. One request per article, serial, with a half-second pause.
  Choose the first of a month and allow 24 complete months. Replace the snapshot only after success.
  Cached results can change after upstream revisions. The included [snapshot](research/interest.json) is frozen.
- **AI** uses the original Scout evidence checks, OpenRouter configuration and research budget.
  Only use `--ai "operations tutorials"` with explicit spend approval. It sends the topic and public evidence
  to the configured model and can incur charges. For offline use, pass `--ideas scout.json` with an existing
  ScoutReport. Generate matching article IDs using `--evidence`. Distinct variants tied to exactly one
  known article inherit that parent's assumptions and appear separately. Review relevance and edit
  the CSV before promoting ideas. A citation is no guarantee that the proposed audience exists.
- **YouTube** needs a restricted YouTube Data API v3 key for your own project on standard input.
  Pass one exact niche. This local command consumes the operator's quota, independent of the hosted service.
  Intel's single-page adapter requests up to 25 relevant videos plus batch video and channel metadata
  (up to 102 units under Intel accounting). No OAuth, publishing or scraping. Refresh or delete saved API
  data within 30 days per [YouTube policy](https://developers.google.com/youtube/terms/developer-policies).
  Unknown creation dates are excluded from the entrant group. A young channel can have an older operator.
  Review the linked videos, dates and formats before adjusting any competitive assumptions.

```bash
uv run --frozen aividio scout-business "$folder" --collect 2024-12-01 > "$folder/next.json" &&
  mv "$folder/next.json" "$folder/interest.json"
uv run --frozen aividio scout-business "$folder" --evidence > /tmp/scout-evidence.json
uv run --frozen aividio scout-business "$folder" --youtube "Project planning templates" < /path/to/private-key-file
```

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

This extension reuses Scout, Intel topic normalization, demand aggregation and the YouTube Data API adapter.
Channel Studio's wizard can accept the ten shortlisted names for setup. Its deterministic offline indicators
are excluded here. No new dependencies, copied upstream code or video assets were added.

## Original AI idea command

`video-studio scout "<topic>"` prints ranked faceless-channel niche ideas. Each idea shows the evidence it came from,
or says it is untested.

```
Niche ideas for "study music" (no sources supplied, so every idea is untested):
1. Lo-fi study mix - music with captions
   Why: Fits a study topic with no on-camera host.
   From: nothing yet - untested idea
```

### Run it

```bash
video-studio scout "study music"
video-studio scout "study music" --evidence sources.json --limit 3
```

- Needs `VS_OPENROUTER_API_KEY` in `.env`. The model is `VS_OPENROUTER_MODEL` (default `anthropic/claude-haiku-5.5`).
- `sources.json` is a list of `{"id": "e1", "title": "...", "url": "...", "text": "..."}`. Ids must be unique.

### Rules the code enforces

- An idea can cite only ids from the evidence file. Unknown ids are dropped, never invented.
- A number in an idea's wording must appear in the topic or the evidence text, or the idea is dropped
  (`dropped_unsupported` in the report).
- Ideas with evidence come first, ranked by how many sources back them.
- Nothing fetches data. Slice 1 has no YouTube or keyword source, so no view counts or other figures are ever shown.

### Code

- `src/video_studio/scout/niches.py`: `scout_niches`, `run_scout`, `load_evidence`, `format_report_lines`.
- `src/video_studio/cli.py`: `_scout` and the `scout` subcommand.
- Tests: `tests/test_scout.py` (fake LLM, no network).

### Original command scope

- Use the business command above for public evidence. Keyword volume remains unmeasured.
- The idea command does not reverse-engineer channel formats.
- Upstream: `connorodea/faceless-scout` (commit `d4ae2dc`) contains only a README, so nothing was ported.
  See `docs/P0_LICENSE_AUDIT.md`.
