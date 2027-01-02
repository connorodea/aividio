# Scout · Discover faceless YouTube niches with GPT

Enter a topic like gardening. Scout retrieves YouTube evidence and calls OpenAI's Responses API directly
using `gpt-5-mini`. GPT proposes subtopics, groups the supporting videos, and suggests a production
workflow, offer, sponsor category and risk for each niche. Python checks references, counts the cited
videos and calculates the commercial score and break-even point.

## Quick start

With [uv](https://docs.astral.sh/uv/) installed, export `OPENAI_API_KEY` in your shell and set
`VS_YOUTUBE_DATA_API_KEY` in the environment or Aividio's .env. Keep keys out of source control.
Run the following from the project root and open [Scout](http://127.0.0.1:8787).

```bash
uv run --frozen aividio discover --serve --allow-paid
```

Starting the empty dashboard makes no research calls. **Each submitted topic can incur one OpenAI
charge and consume YouTube quota.** The flag authorizes new searches for this session. Keep the
single-user server on loopback. Stop with Ctrl+C. No local model download or extra packages are needed.

To create a standalone report and save the analysis for free offline replay, run

```bash
uv run --frozen aividio discover gardening --allow-paid --save scan.json --html report.html
uv run --frozen aividio discover --replay scan.json --html replay.html
```

Use `--limit` to request up to ten niches per topic (default five). The standalone HTML supports
filtering and cost scenarios. Replay reuses saved suggestions and observations without either API.
Legacy scans show their saved groups without GPT recommendations and cannot qualify for the pilot list.

## Use a YouTube archive instead of live search

Download the US CSV from [Rishav Sharma's YouTube Trending Video Dataset](https://www.kaggle.com/datasets/rsrishav/youtube-trending-video-dataset)
(CC0). This option still uses GPT and needs only the OpenAI key.

```bash
uv run --frozen aividio discover gaming --allow-paid --csv US_youtube_trending_data.csv \
  --start 2026-12-05 --end 2026-12-31 --html gaming.html
```

Scout uses the last observation per video in the selected dates. Choose a window ending by
April 15, 2024 or starting December 5, 2026. The dataset has a gap and the later chart focuses on
gaming, music and movies. Chart samples favor popular videos. Do not infer growth across periods.

## Evidence and limits

- Live search uses Intel's YouTube Data API adapter for one page of up to 50 videos, batched video
  details and channel creation dates. This costs up to 102 units under Intel accounting. You can
  pipe the YouTube key using `--youtube-stdin`. Refresh or delete live exports within 30 days per
  [YouTube policy](https://developers.google.com/youtube/terms/developer-policies).
- Each GPT request includes the topic, up to 50 shortened titles, selected tags, numbered video and
  channel references and possible disclosure flags. Larger CSV matches are sampled evenly by observation
  date and video ID. Full descriptions, channel names, API credentials and views are excluded from
  the prompt. Scout sets `store: false`, caps output at 5,000 tokens and never retries automatically.
- Scout rejects groups with missing or unknown references. Check relevance manually. GPT may overlook
  videos or suggest impractical formats. A disclosure phrase could be boilerplate or a denial.
  Sponsor relationships, faceless production, RPM and profitability are unverified.
- The pilot filter requires at least three videos, two channels with possible sponsorship or affiliate
  disclosures, a median of 1,000 views, one upload within 365 days of the snapshot and costs within
  budget. The default score gives up to 60 points for five disclosing channels and 40 times the unused
  fraction of the budget. With no disclosures the score is zero. Views never contribute score points.
- Monthly cost uses eight videos at $35/hour, $6 per video and $80 overhead. GPT classifies effort
  as light, standard or intensive, mapped to 1.5, 2 or 4 hours per video. Receipts default to zero.
  These are editable assumptions. Pass `--plan plan.json` with any overrides, for example
  `{"episodes": 4, "budget": 800, "min_views": 5000}`.

Test without network access using `uv run --frozen pytest -q tests/test_scout*.py tests/intel`.
The tests simulate both providers. The separate original `scout` command below is unchanged.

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
