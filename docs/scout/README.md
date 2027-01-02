# Scout · Discover faceless video channels

## Run the local agent

Requires [uv](https://docs.astral.sh/uv/getting-started/installation/) and Python 3.13. From the Aividio directory run

```bash
uv run --frozen --extra scout aividio discover --live --serve
```

Open [Scout](http://127.0.0.1:8787), enter a broad English topic such as gardening or programming,
and select **Research topic**. Scout builds its own shortlist from current product listings, checks the
video evidence and proposes a production method and an offer to test. Select any result to inspect the
source links. Change the production inputs and enter a net payout to see how many sales would cover costs.
Save results exports the filtered ranking and baseline plan. The scenario calculator is temporary.

No API key is needed. The first live run downloads the 23 MB quantized
[all-MiniLM-L6-v2 model](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/tree/1110a243fdf4706b3f48f1d95db1a4f5529b4d41)
(Apache 2.0). The agent checks both SHA-256 digests before loading ONNX files from
`~/.cache/aividio/scout`. Only public model files persist there. Searches send the subject to Apple
and candidate phrases to the video provider. Inference runs locally. This single-user server has no
accounts or shared history. Keep it on loopback and store private scans separately per operator.
No publishing, customer contact, paid model service or purchase is involved.

## Repeat a scan

```bash
uv run --frozen --extra scout aividio discover --live gardening programming \
  --save inputs.json --html results.html > ranking.json
uv run --frozen --extra scout aividio discover --replay inputs.json > repeated.json
diff ranking.json repeated.json
```

With no topic the batch command tries six broad categories. The web app starts empty unless given topics.
Use --limit 1 through 10 for the number of candidate searches per topic. A fresh query can change the
results. Replay requires the cached model, makes no requests and re-evaluates saved observations.
The standalone HTML works without a server for filtering, evidence review and scenario testing.
Run the live app for new discovery. If a subject has no qualifying titles, try a broader phrase.

### Optional YouTube check

```bash
uv run --frozen --extra scout aividio discover --live gardening --limit 2 \
  --youtube-stdin --html youtube.html < /path/to/private-key-file
```

Use a restricted YouTube Data API v3 key for your own project. This mode consumes your quota, accepts one
seed and never exposes the key in the web app. It reuses Intel's provider for one search page (25 videos),
batched video details and channel creation dates per candidate. Intel counts up to 102 units each.
New entrant medians use sampled videos whose channels were created in the preceding 365 days. Missing dates
remain unknown. Refresh or delete YouTube data and derived exports within 30 days per
[provider policy](https://developers.google.com/youtube/terms/developer-policies).

## How to interpret a result

1. The [Apple search API](https://developer.apple.com/library/archive/documentation/AudioVideo/Conceptual/iTuneSearchAPI/)
   returns up to 200 US ebook results per topic. Scout removes free listings and common fiction categories.
   It mines adjacent words in titles and ranks phrases by title counts, semantic relevance to the seed and
   cumulative similarity above 0.58 to product titles. Near duplicates above 0.89 cosine similarity are dropped.
   Generic terms can still slip through. This intentionally favors topics with educational products.
2. [Sepia Search](https://sepiasearch.org/) supplies up to 50 PeerTube matches per quoted phrase by default.
   A title must contain the topic or reach 0.40 cosine similarity. Repeated titles from the same channel count
   once. Results can span languages. The two annual upload counts and median lifetime views describe only
   these results. They cannot establish growth, saturation, or demand on another platform.
3. The nearest production description supplies a format, a proposed workflow, potential sponsors, an offer
   and an estimated time per episode. Similarities under 0.24 fall back to a narrated explainer. Verify
   original asset rights, demonstration accuracy, review time and actual affiliate terms.
4. A pilot requires two credited authors, at least three video matches on two channels, a recent upload,
   the minimum median views and a cost within budget. This is an exploratory screen with low commercial
   confidence. Ten views is a deliberately low evidence floor. Raise it to match the intended platform.
5. Rank passing ideas first, then by commercial score, then name. Commercial score equals author_weight
   times min(distinct author credits / 5, 1) plus the remaining weight out of 100 times max(0, 1 − cost / budget).
   Audience popularity never contributes score points. A paid listing signals supply. A price or author count
   cannot establish sales, a sponsorship deal or profit.

Use --plan plan.json to override these monthly assumptions in USD.

```json
{"episodes":8,"hourly":35,"fixed":80,"assets":6,"receipts":0,"budget":1000,"min_views":10,"author_weight":60}
```

Cost includes fixed overhead, per-episode assets and estimated hours at the hourly rate. The labor stress test
adds 50% to labor. Profit subtracts cost from the receipts input. Margin divides profit by positive receipts.
Zero receipts represents an unmonetized channel. No RPM or conversion rate is inferred. Verify with a timed
pilot, real payouts and retention before scaling.

Run tests with `uv run --frozen --extra scout pytest -q tests/test_scout*.py tests/intel`.
Network responses in tests are synthetic fixtures.

---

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
