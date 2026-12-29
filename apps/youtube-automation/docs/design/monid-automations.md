# Monid automations for the YouTube pipeline

**Status:** A1, A2, A3, A4 and A7 are **shipped**. A5 and A6 are still designs.
**First written:** 2026-09-22 (design). **Reconciled against reality:** 2026-09-22.
**Prereq:** `monid` CLI, key active (`monid keys list`). Setup in the README.

> **Read this before trusting the endpoint details below.** The original version
> of this document was written from `monid inspect` output alone. Five of its
> endpoint claims turned out to be wrong the moment real payloads arrived, and
> one of them shipped a silent bug. Every endpoint fact in this revision is
> annotated with whether it was *verified against a live response* or is still
> only *read from the schema*. Schema-only claims are the ones that bit.

## Why Monid at all

The pipeline is strong from `script_gen.py` onward — it turns a chosen topic into
a finished video reliably. Everything **upstream** of that choice was a
heuristic. Monid closes those gaps with priced HTTP endpoints instead of
scrapers we maintain.

| Stage | Before | Now |
|---|---|---|
| Topic selection | autocomplete ordering | + measured Google Trends demand and direction (**A1**) |
| Topic sourcing | the channel's own themes | + competitors' proven outlier titles (**A2**) |
| Hooks and angles | LLM invention | + real viewer objections and requests (**A3**) |
| Channel bible | one reference video, via `yt-dlp` | + narration distributions across N videos (**A4**) |
| Analytics | our own numbers only | + age-matched comparison to the niche (**A7**) |
| SEO titles/tags | LLM invention | unchanged — **A5**, not built |
| Thumbnails | one ImageMagick composite | unchanged — **A6**, not built |

### Precedence rule (still binding)

Monid runs spend real balance. Use it only where we do **not** already have a
tool:

1. `PEXELS_API_KEY` covers B-roll → **keep Pexels.**
2. The YouTube Data API covers our own channel analytics → **keep it.**
3. `ANTHROPIC_API_KEY` / Fireworks cover text → **keep them.** Monid is not a
   cheaper LLM.
4. `ELEVENLABS_API_KEY` covers TTS → **keep it.**

---

## What live data corrected

This section exists because the plan was wrong in ways only real responses could
reveal. Each item cost real debugging, and each is now held by a regression test
naming the verbatim live payload.

| # | The plan said | Reality | Cost of believing the plan |
|---|---|---|---|
| 1 | `cost` is the billed amount | `cost` is **`null`** on some genuinely billed runs (`/v1/trend` returned `cost: null` beside `billedUnits: 1` and a `$0.055` price, and moved the balance) | The spend ledger recorded **$0.000** for the most expensive endpoints |
| 2 | `published_at` is a timestamp | `tikhub` reports `published_time` as **relative prose** — `"12 days ago"`, `"Streamed 3 days ago"`, `"a month ago"` — with no absolute field | views-per-day is uncomputable without a parser for it |
| 3 | both YouTube endpoints share a payload shape | They do **not**. Search: `number_of_views` (int), `video_length` (`"44:51"`). Channel: `view_count` (**string** `"615 views"`), `duration` (`"10:42"`), and **no `channel_id`** | **Every competitor-channel video was silently dropped.** A2's headline feature never worked; its cohort came entirely from search seeds |
| 4 | `sortCommentsBy: "top"` | It is an **enum**: `TOP_COMMENTS` / `NEWEST_FIRST`, defaulting to `NEWEST_FIRST`. `maxComments` defaults to **1** | Wrong sort, and one comment per call |
| 5 | Ahrefs `overview` is `$0.126/call` for up to 100 keywords | It is `$0.126` **per result** | `$12.60` per call at the documented limit |
| 6 | `status: "COMPLETED"` means the call worked | It describes **Monid's run, not the provider's answer**. `openai /v1/image/gpt-image-2` returned `COMPLETED` carrying `providerResponse.httpStatus: 401`, a null output and zero cost | A provider outage was indistinguishable from an empty result — every stage would have reported "no competitors found" during someone else's incident |

Two further lessons that were not about any single endpoint:

- **A silent total-drop must be loud.** Item 3 failed invisibly because
  `normalize_video` returns `None` for unusable records by design, so "30
  records in, 0 out" read exactly like "that channel has no recent videos".
  `competitor_mine.mine()` now raises a visible error for that case. Any new
  source should do the same.
- **Three things must be true, not one.** A usable result needs a clean CLI
  exit, a `COMPLETED` Monid run, *and* a provider that did not reject the
  request. `parse_result` checks all three, and treats a present-but-null
  `output` as the failure it is rather than as an empty result.
- **`main()` is `pragma: no cover`, so run it.** `benchmarks --record` silently
  wrote nothing when we had no videos of our own; an early return preceded the
  write. No unit test could have caught it. Every stage here was verified by a
  real invocation, not just a green suite.

---

## A1 — Topic demand validation · SHIPPED

`topic_demand.py`, and `niche_research.py --validate` / `--use-competitors`.

**Endpoint** (verified live): `api.kadec0.xyz /v1/trend` — `$0.055/call`, stable,
~10s p50 / ~16s p95.

```
monid run -p api.kadec0.xyz -e /v1/trend \
  --query '{"keyword":"shadow work","geo":"US","timeframe":"past_12_months"}' -w 45
```

Response is `{count, items:[{granularity, points, stale, series:[{date, dateTo,
value, partial}]}]}`.

**The thing the plan missed:** Google Trends closes its final bucket at "now",
so the newest point covers a part-period and always reads low — a live
`shadow work` series ended `50, 50, 43(partial)`. Averaging it in makes every
topic on earth look like it is declining. Partial buckets are dropped.

**Also corrected after the first live run:** the shortlist was initially pinned
*above* the unmeasured tail, which held `"the persona series"` (demand 23.6,
slope −1.0) in 2nd place above better unmeasured angles. The blend is additive
on the heuristic score, so the list is re-sorted as a whole — measuring a topic
can demote it. That is the point of measuring.

**Cost:** `$0.055/topic`. Default shortlist 5 = `$0.28/run`. Cached 3 days.

---

## A2 — Competitor outlier mining · SHIPPED

`competitor_mine.py`, plus `monid_client.py` (the single CLI gateway).

**Endpoints** (verified live, `$0.0015/call` each):

```
monid run -p tikhub -e /api/v1/youtube/web_v2/get_channel_videos \
  --query '{"channel_id":"UCxxxx","country_code":"US","language_code":"en","need_format":true}'

monid run -p tikhub -e /api/v1/youtube/web/search_video \
  --query '{"search_query":"carl jung shadow","order_by":"this_month","country_code":"us","language_code":"en"}'
```

**Always pass `language_code: "en"`** — `get_channel_videos` defaults it to
`zh-CN`.

**Ranking is views-per-day, age-matched.** Getting the *outlier flag* right took
three formulations, and the two dead ends are recorded in the module because
they are easy to walk back into:

1. **Multiple of the median cannot work.** A real cohort is bimodal: these
   channels publish many videos pulling 2–3 views/day and a handful pulling
   20,000, so the median sits in the dead population and every hit reads as a
   four-digit multiple (**7,716x**, measured). As a threshold it flagged 32 of 92.
2. **A percentile threshold is unreachable in a small band.** At n=4 the best
   video scores 87.5, so a 90th-percentile rule never fires.
3. **Rank within the band works.** The top `ceil(n × (1−p/100))`, and only
   videos above their band median so a flat band flags nothing. Well-defined at
   every band size. Live: 12 of 92 flagged.

Config key is `outlier_percentile` (was `outlier_threshold`). Age bands are
defined once in `competitor_mine` and shared by `benchmarks`.

**Cost:** 2 channels + 2 seeds = **`$0.006`/run**. Nightly is fine.

---

## A3 — Comment mining · SHIPPED

`audience_signals.py`, and `script_gen.py --audience-signals`.

**Endpoint** (verified live): `apify /streamers/youtube-comments-scraper` —
`$0.00225` **per result**, stable, ~15s p50 / **~32s p95**.

```
monid run -p apify -e /streamers/youtube-comments-scraper \
  -i '{"startUrls":[{"url":"https://www.youtube.com/watch?v=XXXX"}],
       "maxComments":100,"sortCommentsBy":"TOP_COMMENTS"}' -w 120
```

`sortCommentsBy` is an enum and `maxComments` defaults to 1 — pass both. Billing
is per comment *returned*, so `maxComments` is a ceiling, not a guarantee
(asking 20 on a 12-comment video billed 12).

**Comment sections are adversarial, and the filter is the feature.** On the
first live scrape the two **highest-voted** comments were both affiliate spam
written in the third person, and three were byte-identical duplicates from
different accounts. Filter first, rank second. Three false-signal classes, all
the same underlying mistake — an unanchored keyword:

- third-person shilling (`"what he wrote in his book"`) walked past a
  first-person-only promo filter;
- a bare `disagree` matched `"the fallout if I disagreed"` — a personal story
  filed as a complaint about the video;
- a bare `part 2` matched `"gearing up for part 2 of my life"`.

Mined text is **untrusted input that reaches an LLM prompt**: sanitised (control
and bidi characters stripped, length capped) and rendered inside a fenced block
declaring the lines data, never instructions.

**Yield is honestly low** — a live run kept 37 of 50 comments and classified 3.
Most comments are chatter. Classification is keyword-based, not a second LLM
call: free, deterministic, testable.

**Cost:** 2 videos × 25 = **`$0.1125`** measured. Weekly.

---

## A4 — Multi-video channel bible · SHIPPED

`cohort_spec.py`, and `script_gen.py --cohort-spec`.

**Endpoint** (verified live): `apify /starvibe/youtube-video-transcript` —
`$0.0075` **per result**.

```
monid run -p apify -e /starvibe/youtube-video-transcript \
  -i '{"channel_url":"https://www.youtube.com/channel/UCxxxx","max_videos":20,
       "language":"en","include_transcript_text":false}' -w 240
```

Richer than expected: returns **absolute** `published_at`, `duration_seconds`,
`view_count` (int), `like_count`, `subscriber_count`, and a timestamped
`transcript` array. `max_videos` range is 1–200.

**Reports distributions, not point estimates.** Measured across 12 videos of one
real channel:

| Parameter | Median | p25–p75 | Verdict |
|---|---|---|---|
| narration wpm | 133.8 | 132.8–135.9 | **strict** |
| duration | 2694s | 2662–2714s | **strict** |
| narration words | 6010 | 5879–6150 | **strict** |
| title length | 67 chars | 58–80 | loose |

A **three**-video sample of the same channel read duration as *loose*, because
it happened to include a 10-minute Q&A. Sample size is the point.

Only **strict** parameters are passed to `script_gen` as targets. Stating a
median for a loose parameter invents a constraint the niche does not have.

**Scope, stated in the code and in the emitted spec's own `scope` field:**
narration only. Palette and scene rhythm need decoded frames, which need the
video, which still means `format_spec` and `yt-dlp`. This **reduces** that
dependency; it does not remove it.

**Open item:** the measurement disagrees with our own config.
`channels/jung-wisdom/config.yml` targets **138 wpm over 35 minutes**; the niche
runs **~134 wpm over ~45 minutes**. Deliberately left unchanged — a channel
decision, not a refactor.

**Cost:** `$0.0075/video`. 12 videos = **`$0.09`** measured. Once per channel.

---

## A5 — Keyword-backed titles and tags · NOT BUILT

**Endpoint** (schema only — never called): `ahrefs /keywords-explorer/overview`.

```
monid run -p ahrefs -e /keywords-explorer/overview \
  --query '{"country":"us","keywords":"shadow work,carl jung shadow"}' -w 30
```

`country` and `keywords` both required. Returns volume, difficulty, traffic
potential, intent, CPC.

**Read the pricing carefully: `$0.126` PER RESULT, not per call.** "Up to 100
keywords" is **`$12.60`** at the limit. Send 3–5 candidates per video.

**Plan:** the LLM proposes 5 title candidates, Ahrefs scores them, pick on
`volume / difficulty`, filter on informational `intent`.

**Honest verdict, unchanged:** this is the weakest item per dollar on the list.
YouTube search and Google search rank differently, and Ahrefs measures Google.
Treat it as an experiment with a kill criterion, not a feature.

**Cost:** 5 candidates = **`$0.63`/video** — `$18.90/month` at 30 videos, more
than every shipped automation combined.

---

## A6 — Thumbnail variants · NOT BUILT

**Endpoint** (schema only — never called): `openai /v1/image/gpt-image-2`.

```
monid run -p openai -e /v1/image/gpt-image-2 \
  -i '{"prompt":"...","size":"1536x1024","quality":"medium"}' -w 60
```

`prompt`, `size` and `quality` all required. Pricing is **tiered and billed from
the response usage receipt**: a 1024×1024 image is about `$0.006` at `low`,
`$0.053` at `medium`, `$0.211` at `high`. Only a successful generation is
billed.

**Plan:** generate 3 variants at `low` for selection, regenerate the winner at
`high`. `thumbnail_gen.py` keeps its ImageMagick text overlay — the model makes
the *background*, our code puts the words on, so per-channel typography stays
locked.

**Guardrail interaction, and it matters.** The locked-palette rule exists so
videos within a channel look like one show. A generated background can violate
it. Pass the channel palette hex values into the prompt, **and** keep the text
overlay in our own code where the palette is enforced structurally rather than
requested politely.

**Cost:** 3 low + 1 high ≈ **`$0.23`/video**.

---

## What we are deliberately NOT doing

| Tempting | Why not |
|---|---|
| Generated B-roll (`gemini /v1/video/omni-flash-i2v`, `kling`) | `$0.04`–`$0.31` per 3–10s clip. A 25-min video needs ~60 clips = **`$2.40`–`$18` per video**. Pexels is integrated and free. Revisit only for specific abstract concepts stock genuinely lacks. |
| Monid as an LLM gateway | We hold Anthropic, Fireworks and OpenRouter keys. Never spend Monid balance on what our own keys cover. |
| Monid for our own channel analytics | The YouTube Data API is wired and free. A7 uses Monid for the *cohort*, not for us. |
| `elevenlabs /v1/speech-to-text` via Monid | `voice_gen.py` already supports ElevenLabs with our own key. |
| LLM-based comment classification | Keyword rules are free, deterministic and testable. Recall is lower; that is the trade we chose. |

---

## A7 — Rival-relative performance tracking · SHIPPED

`benchmarks.py`. Reuses A2's endpoint and its age bands.

Appends one row per run to `channels/<slug>/state/benchmarks.jsonl`. Every
comparison is **age-matched** — views accumulate, so a 90-day-old video of ours
out-totals a 3-day-old rival regardless of how it is doing.

**Records the cohort baseline even when we have published nothing.** A channel
with no videos still benefits from knowing the number it has to beat. Measured
on a real 60-video cohort:

| Video age | Median views/day | p75 | n |
|---|---|---|---|
| 0–3d | 50 | 164 | 7 |
| 3–7d | 6 | 11 | 8 |
| 7–30d | 2 | 4 | 45 |

Needs `channel.youtube_channel_id` in the channel config to compare our side;
unset means baseline-only, reported on stderr rather than failing.

**Cost:** `$0.0015/channel`. **`$0.006`/run** measured. Weekly.

---

## Cost model, measured rather than estimated

| Item | Per run | Cadence | Monthly, 1 channel |
|---|---|---|---|
| A2 competitor mining | `$0.006` | nightly | `$0.18` |
| A1 topic validation (top 5) | `$0.28` | nightly | `$8.40` |
| A3 comment mining | `$0.11` | weekly | `$0.47` |
| A4 cohort spec | `$0.09` | once per channel | `$0.09` |
| A7 benchmarks | `$0.006` | weekly | `$0.03` |
| **Shipped total** | | | **≈ `$9.20`** |
| A6 thumbnails (not built) | `$0.23` | per video | `$6.90` at 30/mo |
| A5 Ahrefs titles (not built) | `$0.63` | per video | `$18.90` at 30/mo |

**Building and verifying all five shipped automations cost `$0.44` in total.**
A1 is 92% of the ongoing bill; if the budget bites, cut `--validate-top` before
cutting anything else.

---

## Cross-cutting engineering rules

These were proposed in the original plan and all five survived contact with
reality, so they are now binding rather than suggested.

1. **One wrapper module.** `monid_client.py` holds every `subprocess` call to
   the CLI, JSON parsing, cost accounting and caching. No other module shells
   out to `monid`.
2. **Every Monid call is optional.** `MONID_DISABLED=1`, a missing binary, a
   missing key, a non-zero exit or a non-`COMPLETED` status all raise
   `MonidError`, and callers degrade. A paid API must never break a render.
3. **Always pass an explicit wait.** Never a bare `--wait`. The comments
   endpoint alone has a 32s p95; the subprocess timeout sits 30s above the
   server wait so a slow endpoint surfaces as a status error, not an opaque
   local hang.
4. **Log the real cost**, reconstructing from `price × billedUnits` when `cost`
   is null — see correction 1. Ledger:
   `channels/<slug>/state/monid_spend.jsonl`.
5. **Cache by content, not by clock.** `sha256` of the call parameters, TTL per
   endpoint — 6h for competitor listings, 3d for trend series, 7d for comments,
   30d for channel back-catalogues. This is the single biggest cost lever here.
6. **`NO_COLOR=1` and `-j` on every call.** ANSI codes corrupt parsed output.

And two added by experience:

7. **A source that returns records but yields none usable is an error, not an
   empty result.** See correction 3.
8. **Verify by running the CLI, not only the suite.** Every `main()` in this
   repo is `pragma: no cover`; two real bugs lived exactly there.
