# Scout · Find faceless channel niches from YouTube

Scout discovers recurring phrases in **YouTube video titles and creator tags**, checks title relevance
with local MiniLM, and flags sponsorship and affiliate wording in the descriptions. The dashboard
shows the underlying videos, channels, publication dates, view counts and observation dates.
Use the pilot shortlist to prioritize further research. Earnings and channel profitability remain unknown.

## Search existing data without a YouTube key

From the repository root, download the US file from [Rishav Sharma's YouTube Trending Video Dataset](https://www.kaggle.com/datasets/rsrishav/youtube-trending-video-dataset)
(CC0, observations from the YouTube Data API). The US CSV was about 397 MiB at version 1374.
The download endpoint below serves the latest version. Keep your copy to reproduce a specific run.
If Kaggle supplies a ZIP, extract the CSV first.

```bash
curl -fL 'https://www.kaggle.com/api/v1/datasets/download/rsrishav/youtube-trending-video-dataset/US_youtube_trending_data.csv' -o US_youtube_trending_data.csv
uv run --frozen --extra scout aividio discover --csv US_youtube_trending_data.csv \
  --start 2026-12-05 --end 2026-12-31 --serve gaming
```

Open [Scout](http://127.0.0.1:8787). Try gaming or chess in the later window, or cooking and tech
in the earlier one. Use broad English terms. The server reads the chart once and searches in memory.
It has no accounts or shared history. Keep it on loopback. Stop with Ctrl+C.

The chart has no records between April 15, 2024 and December 5, 2026. YouTube retired its old
Trending page in 2025. The later mostPopular data chiefly covers gaming, movies and music.
Scout rejects windows spanning that gap. View counting also changed. Do not infer growth between periods.
It keeps the last observation per video within the requested window. Dates shown are from the source,
not the time you downloaded the file. A chart is selected for popularity and misses the long tail.

## Live YouTube search

Set the existing Aividio setting VS_YOUTUBE_DATA_API_KEY for this local operator or pipe a restricted
YouTube Data API v3 key on standard input. The dashboard and CLI use the same provider.

```bash
uv run --frozen --extra scout aividio discover --live --serve --youtube-stdin < /path/to/key
uv run --frozen --extra scout aividio discover --live gardening --html gardening.html
```

The second command assumes the setting is configured. Each topic uses one relevance search page of up to
50 videos, one batch of video details and one batch of channel creation dates, up to 102 units under
Intel accounting. No further searches run per candidate. This local command uses your own project quota.
Without a key, live search stops. No substitute platform is queried. Refresh or delete API observations and
exports within 30 days per [YouTube policy](https://developers.google.com/youtube/terms/developer-policies).
Keep scans and credentials private. Publication, customer contact and paid LLM calls are outside this tool.

## Reproduce the initial YouTube analysis

```bash
uv run --frozen --extra scout aividio discover --csv US_youtube_trending_data.csv \
  --start 2026-12-05 --end 2026-12-31 minecraft roblox fortnite gaming chess review \
  --limit 8 --save december.json --html december.html > ranking.json
uv run --frozen --extra scout aividio discover --replay december.json > replay.json
diff ranking.json replay.json

uv run --frozen --extra scout aividio discover --csv US_youtube_trending_data.csv \
  --start 2023-04-16 --end 2024-04-15 science tech review cooking tutorial food diy cars makeup camera building iphone \
  --save historical.json --html historical.html > historical-ranking.json
```

The CSV used on January 2, 2027 had SHA-256
`a9ef2ea2ca672dea210909937c8a2765dff3368ce0235f8e669cc36884855bc2`.
The December window had 3,864 distinct chart videos. Of these, 278 appeared in 40 returned niches.
None cleared the pilot filters. The earlier window had 11,560 videos. Of those, 233 appeared across
45 niches. Movie review cleared the filters with two channels mentioning sponsors, including
[Jeremy Jahns](https://www.youtube.com/watch?v=dVCBw9NLg0I) and
[EmpLemon](https://www.youtube.com/watch?v=PYmi559SpWI). The descriptions thanked NordVPN and Opera
respectively. That does not establish payout amounts, present demand or faceless production feasibility.

## Method and limits

- The first CSV or live run fetches the pinned, digest-checked, Apache 2.0
  [MiniLM model](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/tree/1110a243fdf4706b3f48f1d95db1a4f5529b4d41)
  into ~/.cache/aividio/scout. Inference runs locally. Replay uses the saved candidate groups and cached
  model without network access. Standalone HTML lets you inspect results and adjust scenarios offline.
- For CSV input, match a normalized phrase in titles or tags. For live input, use YouTube relevance.
  Count title pairs and two-to-four-word tags across distinct channels. Consider the top 200 phrases
  appearing on two or more channels. Rank by cosine similarity to the seed times log(1 + channels).
  Keep similarity at least 0.32, removing groups above 75% Jaccard overlap. Return up to --limit groups
  per seed (default five), falling back to the seed if there is no repeated topic.
- Keep videos containing the phrase in the title or reaching 0.32 title similarity. Deduplicate video IDs.
  A clip may belong to multiple niches. Sampled channels indicate competing activity. Median views are
  cumulative and formats and ages vary. Upload counts cover two 365-day bands relative to the last
  observation. Short windows can leave the prior band empty. These are not growth estimates. Entrant
  medians use videos from channels created within 365 days. The CSV lacks channel creation dates.
- The commercial hypothesis uses distinct channels with phrases like “sponsored by”, “for sponsoring
  this” or “affiliate links”. Boilerplate and negations can match. Disclosures can also be missed.
  Validate each source manually. Zero such channels means score zero. Otherwise award up to
  disclosure_weight points linearly for five disclosing channels plus the remaining points times
  max(0, 1 − cost / budget). Views never enter the score. Passing ideas sort first, then score and name.
- The pilot filter requires at least two disclosing channels, three matched videos across two channels,
  one upload in the final 365 days, the configured median view floor and a cost within budget.
  MiniLM suggests the closest production format. Hours, offers and sponsor categories are hypotheses.
  Views do not reveal RPM, revenue or whether a channel is faceless.

Use --plan plan.json to override monthly assumptions in USD.

```json
{"episodes":8,"hourly":35,"fixed":80,"assets":6,"receipts":0,"budget":1000,"min_views":1000,"disclosure_weight":60}
```

Production cost equals fixed overhead plus episodes times assets and labor per episode. The dashboard
tests 50% extra labor, potential profit, margin and required sales using your inputs. The default zero
receipts scenario assumes no monetization. Acquisition costs and taxes are excluded. Changes in the
calculator are temporary. Export saves the filtered baseline rankings.

Run `uv run --frozen --extra scout pytest -q tests/test_scout*.py tests/intel`.
Tests use synthetic responses. The archive analysis above used actual observations.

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
