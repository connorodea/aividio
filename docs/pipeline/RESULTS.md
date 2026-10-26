# Director pipeline: before and after (2026-10-26)

The same five topics and templates as [DIAGNOSIS.md](DIAGNOSIS.md), rendered with the director pipeline
([PIPELINE.md](PIPELINE.md)) against the real services: OpenRouter (Claude Sonnet 5 writer and judges, Gemini 3.8
Flash vision, Claude Haiku 5.5 brief, Gemini 3.1 Flash Lite Image for AI shots), PubMed / ClinicalTrials.gov /
openFDA, Pexels, Kokoro, Whisper `base.en`, the FilmFusion effects pack. fal.ai still answers "Exhausted balance",
so every AI shot came from OpenRouter.

All five videos passed every gate. MP4s, stage artifacts and logs are in
`/Volumes/ToshibaODEA/agent-runs/director-pipeline/samples/<n>/` (not in git).

## Scores

Both sets were scored by the same script (`scripts/director_scorecard.py`): the director's script critic and
final-QA frame judge, run fresh on each finished video, **three times each** (the judges vary by about ±0.5 on the
same input; the numbers below are means), plus measurements. "Before" is the one-shot pipeline from DIAGNOSIS.md.

| # | Topic | Script critic | Final QA | Matches narration | Visual | Scenes (avg / max s) | Spoken wpm | Caption drift p90 / max ms | LUFS |
|---|---|---|---|---|---|---|---|---|---|
| 1 | BPC-157 | 5.6 → **6.57** | 5.97 → **6.0** | 5.4 → **5.75** | 5.93 → **6.54** | 8 (11.04 / 15.27) → **21 (3.97 / 8.55)** | 138.1 → **145.7** | 1366 / 1534 → **540 / 1260** | -22.7 → **-17.0** |
| 2 | Semaglutide | 6.17 → **6.67** | 5.8 → **5.7** | 5.55 → **5.23** | 6.12 → **6.16** | 6 (9.14 / 14.55) → **21 (3.85 / 5.9)** | 130.7 → **141.9** | 978 / 1327 → **300 / 1180** | -22.8 → **-16.4** |
| 3 | GHK-Cu | 6.17 → **7.33** | 5.87 → **6.0** | 5.36 → **5.8** | 6.01 → **5.79** | 7 (11.65 / 16.59) → **18 (3.93 / 6.66)** | 142.9 → **140.7** | 775 / 2493 → **1000 / 1420** | -22.7 → **-16.2** |
| 4 | Octopuses | 7.37 → **8.07** | 4.13 → **6.23** | 3.52 → **6.24** | 5.42 → **6.39** | 9 (7.52 / 9.49) → **14 (3.51 / 4.65)** | 164.9 → **148.7** | 472 / 690 → **160 / 840** | -22.7 → **-17.3** |
| 5 | Compound interest | 7.77 → **7.0** | 5.27 → **5.9** | 5.17 → **5.68** | 5.44 → **5.79** | 9 (6.28 / 7.78) → **13 (3.33 / 4.6)** | 178.8 → **158.8** | 403 / 683 → **34 / 980** | -22.7 → **-16.4** |

Reading the table:

- **Pacing and pace are fixed everywhere.** Average scene 3.3-4.0 s (was 6.3-11.6 s); every narration lands in
  140-160 wpm (was 131-179); the longest scene is a split hold or the closing sources card (8.55 s in #1 is the last
  shot plus the 4 s card).
- **Loudness** moved from -22.7 LUFS to -16.2..-17.3 LUFS (narration normalised to -16, music ducked under it).
- **Relevance**: the octopus video went from no octopus in any frame (narration match 3.5) to an octopus in every
  frame (6.2); every topic scores at or above its baseline on "visual" except GHK-Cu (6.0 → 5.8, judge noise range).
- **Scripts**: the critic scores rose for the four topics where the one-shot script was weak (+0.5 to +1.2). The
  compound-interest script scored lower (7.8 → 7.0): the one-shot script had concrete, correct math ("$200 a
  month at 8 % for 30 years ≈ $300,000, of which $72,000 is yours"); the director's first run planned a false
  comparison that the fact-check corrected, which then broke the hook (fixed: the critic now re-judges corrected
  scripts), and the final run's critic notes are about vagueness. Concrete numbers in general topics are a known
  gap; see "Open issues".
- **Final QA** (frame judge, the strictest single number) improved for #4 and #5, is level for #1-#3. The frame
  judge compresses scores into about 4-7; it is the safety net, not the quality bar (PIPELINE.md, "final QA").
- **Caption drift** in this table is a coarse cross-check (each caption's first word matched to the same word heard
  within 2.5 s); it misses codes like "GHK-Cu" that Whisper splits. The pipeline's own Whisper alignment measures
  every caption against the nearest spoken word: **15-79 ms** for all five videos (`12_timing.json`,
  `max_drift_ms`). The one-shot pipeline timed captions by character count with no alignment.

## Frames

| | |
|---|---|
| **1 BPC-157** (cinematic) ![](img/compare-1.jpg) | **2 Semaglutide** (bold) ![](img/compare-2.jpg) |
| **3 GHK-Cu** (minimal) ![](img/compare-3.jpg) | **4 Octopuses** (cinematic) ![](img/compare-4.jpg) |
| **5 Compound interest** (bold) ![](img/compare-5.jpg) | |

## The five videos

| # | Title | Length | Scenes | Captions | ffprobe |
|---|---|---|---|---|---|
| 1 | BPC-157: Rats Proven, Humans Not | 83.4 s | 21 | 47 + sources | h264 1080x1920, aac, 83.400 s |
| 2 | Semaglutide and Weight Loss: The Trial Numbers | 80.9 s | 21 | 46 + sources | h264 1080x1920, aac, 80.879 s |
| 3 | GHK-Copper: Lab Promise vs Human Proof | 70.7 s | 18 | 33 + sources | h264 1080x1920, aac, 70.683 s |
| 4 | Why Octopuses Think With Their Whole Body | 49.2 s | 14 | 33 | h264 1080x1920, aac, 49.208 s |
| 5 | The Myth of Small Money | 43.2 s | 13 | 32 | h264 1080x1920, aac, 43.233 s |

Captions are burned in and written to `captions.srt`; the three health videos carry PR #70's disclaimer banner,
closing sources card (10-13 sources) and `description.txt`.

## Cost per video per stage

USD from OpenRouter's reported cost (plus fal, unused here); ×N = attempts; · score = the gate's judge score.

| Stage | BPC-157 | Semaglutide | GHK-Cu | Octopuses | Compound interest |
|---|---|---|---|---|---|
| brief | $0.000 ×1 | $0.000 ×1 | $0.000 ×1 | $0.000 ×1 | $0.000 ×1 |
| research | $0.002 ×1 | $0.002 ×2 | $0.002 ×1 | $0.000 ×1 | $0.001 ×1 |
| angle | $0.022 ×1 · 8.0 | $0.024 ×1 · 8.0 | $0.027 ×1 · 9.0 | $0.023 ×1 · 8.0 | $0.022 ×1 · 8.0 |
| outline | $0.082 ×3 · 8.0 | $0.026 ×1 · 7.0 | $0.018 ×1 · 7.0 | $0.021 ×1 · 8.0 | $0.014 ×1 · 8.0 |
| script | $0.072 ×2 | $0.057 ×1 | $0.088 ×3 | $0.036 ×1 | $0.058 ×1 |
| critic | $0.024 ×1 · 8.3 | $0.025 ×1 · 7.8 | $0.020 ×1 · 8.0 | $0.015 ×1 · 8.5 | $0.027 ×1 · 8.7 |
| verify | $0.049 ×1 | $0.001 ×1 | $0.002 ×1 | $0.019 ×1 | $0.040 ×1 |
| shots | $0.110 ×1 · 7.0 | $0.234 ×3 · 7.0 | $0.149 ×2 · 8.0 | $0.085 ×1 · 7.0 | $0.326 ×4 · 7.0 |
| assets | $0.266 ×1 | $0.266 ×1 | $0.100 ×1 | $0.200 ×1 | $0.200 ×1 |
| vision | $0.201 ×1 · 6.4 | $0.086 ×1 · 6.5 | $0.310 ×1 · 6.6 | $0.201 ×1 · 6.6 | $0.101 ×1 · 6.7 |
| voice | $0.000 ×2 | $0.000 ×1 | $0.000 ×1 | $0.000 ×2 | $0.000 ×1 |
| timing | $0.000 ×1 | $0.000 ×1 | $0.000 ×1 | $0.000 ×1 | $0.000 ×1 |
| assembly | $0.000 ×3 | $0.000 ×4 | $0.000 ×1 | $0.000 ×3 | $0.000 ×1 |
| final_qa | $0.021 ×2 · 5.5 | $0.024 ×3 · 5.6 | $0.011 ×1 · 6.3 | $0.028 ×3 · 6.0 | $0.012 ×1 · 6.0 |
| publish | $0.000 ×1 | $0.000 ×1 | $0.000 ×1 | $0.000 ×1 | $0.000 ×1 |
| **total** | **$0.85** | **$0.75** | **$0.73** | **$0.63** | **$0.80** |

- The cap held on every job (largest $0.85 of $1.00). No gate ran in saver mode: each job crossed the 70 % mark
  only after its judged stages.
- The big items are AI images (assets: $0.03-0.04 each through OpenRouter; fal FLUX would be about $0.006 each
  once funded), the shot list (long output; up to 4 attempts) and vision QA ($0.004-0.008 per call).
- Research is cheap: its agents run on the default GLM model and evidence is cached for 7 days.
- The one-shot pipeline cost $0.04 or less per video in OpenRouter calls ($0.023-0.036 for the three health topics).

## How the samples were run, honestly

Each sample was started fresh; several needed a fix to the pipeline part-way and were then **resumed** from the
failed stage (the resume path the worker uses), which is why some stages show extra attempts:

| # | Resumed after | Stages rerun |
|---|---|---|
| 1 BPC-157 | the closing sources card was flagged as a frozen picture | assembly, final QA |
| 2 Semaglutide | research query rejected (IUPAC name as a synonym); transcript check failed on misheard drug names | research onward; assembly, final QA |
| 3 GHK-Cu | — (one run) | — |
| 4 Octopuses | stills with a static camera read as frozen; final-QA bar recalibrated | assembly, final QA |
| 5 Compound interest | the shot-list judge rejected three plans (clichés); retried as a user would | shots onward |

Earlier attempts that failed (kept under `samples/<n>-attempt*`) found the defects fixed in this branch, each with a
test: pronunciation of codes and units, fact-check rewrites losing a hook or an animal label, retries starting from
scratch instead of revising, Pexels search returning jellyfish for "octopus" and throttling at 200 searches an hour,
over-long lines, repeated clips, the shot judge reading overlays as text in images, the final-QA bar sitting inside
the judge's noise. The full list is in `git log` on this branch.

## Open issues

1. **fal.ai is unfunded.** AI shots use OpenRouter images at ~6x fal's price. Topping up fal would cut the assets
   stage from ~$0.20-0.27 to ~$0.05 per video. (Todoist: "Top up fal.ai balance".)
2. **Pexels free tier: ~200 searches per rolling hour**; the samples used 10-86 searches each, so roughly 2-10
   director videos an hour before throttling (jobs retry later). Pexels raises the limit on request. (Todoist: "Request Pexels unlimited API access".)
3. **Judge variance.** Single judge calls move ±0.5 on the same input, so a borderline script or shot list can pass
   or fail by chance (the first compound-interest run's critic passed a script at 7.5 that three later calls scored 4.5-5.5).
   Averaging two judge calls at the critic and shot-list gates would cost about $0.04 more per video.
4. **Concrete numbers in general topics.** The general fact-check corrects false numbers but nothing asks the
   writer for them; the compound-interest script ended vaguer than the one-shot version.
5. **Stock coverage.** Abstract finance and medical topics lean on AI images (8 per video at most); stock-only
   topics need AI images or a second stock source to avoid repeated clips.
