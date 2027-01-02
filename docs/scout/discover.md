# Scout · Compare faceless YouTube niches

## Demo without credentials

From the repository root, generate the interactive report once, then open `scout.html` in Chrome.

```bash
uv run --frozen aividio discover --replay docs/scout/demo/scan.json --plan docs/scout/demo/plan.json --html scout.html
```

Switch from Owned channels to Managed, filter for chess and expand the costs.
Changing hours per video from 1.5 to 2 lowers estimated managed profit from $742 to $602.
Expand evidence to inspect the original uploads. Save report exports visible results and
baseline assumptions as offline HTML. Calculator edits are temporary. Use a new filename for CLI exports.

The [demo](demo/scan.json) contains 204 distinct videos across eight searches of the
[US trending archive](https://www.kaggle.com/datasets/rsrishav/youtube-trending-video-dataset)
by Rishav Sharma (CC0), January 1, 2023 through April 15, 2024. Some videos match multiple searches.
To reproduce, use the downloaded US CSV with the command below. The bundled scan omits tags after matching.

```bash
uv run --frozen aividio discover chess iphone cooking minecraft samsung coffee makeup tesla --local \
  --csv US_youtube_trending_data.csv --start 2023-01-01 --end 2024-04-15 --save archive.json --serve
```

## Search with YouTube quota only

Enable YouTube Data API v3 on a Google Cloud project with available quota. Set
`VS_YOUTUBE_DATA_API_KEY` privately in the environment or local .env. Start the server and
open [Scout](http://127.0.0.1:8787). Enter one topic at a time. New searches accumulate in
the current tab. Refresh restores the initial results. No OpenAI key is used in local mode.

```bash
uv run --frozen aividio discover --local --live --plan docs/scout/demo/plan.json
```

Local mode matches whole normalized title phrases and compares one niche per search.
It uses keyword-based production templates, not AI. Inspect incidental matches manually.
Live search provides up to 50 relevance results. For larger archives Scout samples up to 50
title matches evenly by last observation date and ID. The [original report](research/report.md)
and [six pilots](research/cases.md) use separate Wikipedia and commercial inputs.

## Read the two rankings

- Sample metrics include median cumulative views, the largest channel's share of sampled videos,
  median (likes + comments) / views on complete records, and median views per day since upload
  (minimum one day). The latter describes pace. Actual daily gains require two observations of
  the same video and use the earliest and latest chart dates. Unavailable statistics display a dash.
  A single live search cannot establish growth. Channel concentration only describes this sample.
- Monthly production cost is fixed overhead plus episodes times assets and labor. Managed cost
  adds six account hours by default. Revenue assumes a signed $1,500 retainer or, for owned,
  other receipts plus monthly views times creator RPM / 1,000. Owned revenue defaults to zero.
  The demo assumes 200,000 monthly views and $4 RPM for every topic. Neither is measured.
  Profit excludes tax and acquisition. Margin is profit divided by revenue when positive revenue exists.
- Positive profit sorts first, then weighted score, lower cost and name. Demand is log10(1 + median
  views) capped at six and divided by six. Other factors are one minus largest upload share,
  distinct channels with possible disclosures divided by five (capped at one), estimated automation
  (1, 0.6 or 0.25 for light, standard or intensive), and margin floored at zero. Weights in this
  order are 30/15/20/10/25 for owned and 10/10/20/15/45 for managed. Multiply by distinct channels
  divided by five, capped at one. These are screening assumptions. The pilot badge is a separate
  evidence check. A high rank does not establish advertiser demand or a paying customer.

## Optional paid discovery

Enter a topic like gardening. Scout retrieves YouTube evidence and calls OpenAI's Responses API directly
using [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol). GPT proposes subtopics, groups the supporting videos, and suggests a production
workflow, offer, sponsor category and risk for each niche. Python checks references, counts the cited
videos and calculates the commercial score and break-even point.

### Paid setup

With [uv](https://docs.astral.sh/uv/) installed, export `OPENAI_API_KEY` in your shell and set
`VS_YOUTUBE_DATA_API_KEY` in the environment or Aividio's .env. Keep keys out of source control.
Run the following from the project root and open [Scout](http://127.0.0.1:8787).

```bash
uv run --frozen aividio discover --allow-paid
```

With no topic, Scout opens a local server. Starting the empty dashboard makes no research calls. **Each submitted topic can incur one OpenAI
charge and consume YouTube quota.** The flag authorizes new searches for this session. Keep the
single-user server on loopback. Stop with Ctrl+C. No local model download or extra packages are needed.

To create a standalone report and save the analysis for free offline replay, run

```bash
uv run --frozen aividio discover gardening --allow-paid --save scan.json --html report.html
uv run --frozen aividio discover --replay scan.json --html replay.html
```

Use `--limit` to request up to ten niches per topic (default five). Use new filenames. Scout refuses to overwrite existing exports. The standalone HTML supports
filtering and cost scenarios. Replay reuses saved suggestions and observations without either API.
Legacy scans show their saved groups without GPT recommendations and cannot qualify for the pilot list.

## Use a YouTube archive instead of live search

Download the US CSV from [Rishav Sharma's YouTube Trending Video Dataset](https://www.kaggle.com/datasets/rsrishav/youtube-trending-video-dataset)
(CC0). The command below uses GPT. Replace --allow-paid with --local for free matching.

```bash
uv run --frozen aividio discover gaming --allow-paid --csv US_youtube_trending_data.csv \
  --start 2026-12-05 --end 2026-12-31 --html gaming.html
```

Scout uses the last observation per video in the selected dates. Choose a window ending by
April 15, 2024 or starting December 5, 2026. The dataset has a gap and the later chart focuses on
gaming, music and movies. Chart samples favor popular videos. Do not infer growth across periods.

## Evidence and limits

- Live search uses Intel's YouTube Data API adapter for one page of up to 50 videos, batched video
  details and available channel creation dates and statistics. This costs up to 102 units under Intel accounting. You can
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
Provider tests use simulated responses. The [original scout command](README.md) is unchanged.
