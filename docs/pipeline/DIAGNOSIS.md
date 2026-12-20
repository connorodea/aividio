# Why the videos are weak: diagnosis of the one-shot pipeline (2026-10-25)

Connor (2026-10-25): "the videos still suck. Create a more defined pipeline process for creating the videos."

## Method

Five topics rendered with the production configuration of release 0.4.0 + PR #70 (research guardrails):
OpenRouter `z-ai/glm-5.3` script in one shot, research auto (medical topics), fal.ai visuals with fallback, Kokoro
`af_heart`, estimated caption timing, FilmFusion effects pack. Plan length cap 90 s.

fal.ai answered every request with **HTTP 403 "Exhausted balance"**, so every visual came from the fallback, exactly
as in production today (docs/STATUS-2026-10-23.md, open item 6). With the Pexels key unset, the fallback is
procedural gradients (first run: 47 of 47 scenes procedural); the runs below set the Pexels key, which is the
production fallback.

Each MP4 was then measured (`video_studio.director.measure`: EBU R128 loudness, `blackdetect`, `freezedetect`),
transcribed with Whisper `base.en` (caption sync, pronunciation), and watched as 12 evenly spaced frames.

| # | Topic | Template | Length | Scenes | Avg / max scene | Written wpm | Caption drift (max) | LUFS |
|---|---|---|---|---|---|---|---|---|
| 1 | BPC-157: what the research actually shows | cinematic | 88.4 s | 8 | 11.0 / 15.3 s | 120 | 1.5 s | -22.7 |
| 2 | Semaglutide and weight loss: what the trials found | bold | 54.9 s | 6 | 9.1 / 14.5 s | 131 | 1.7 s | -22.8 |
| 3 | GHK-Cu copper peptide and skin aging | minimal | 81.5 s | 7 | 11.6 / 16.6 s | 130 | 3.0 s | -22.7 |
| 4 | Why octopuses are so intelligent | cinematic | 67.7 s | 9 | 7.5 / 9.5 s | 165 | 0.7 s | -22.7 |
| 5 | How compound interest quietly builds wealth | bold | 56.5 s | 9 | 6.3 / 7.8 s | 179 | 0.7 s | -22.7 |

"Written wpm" counts script words over speech time. Medical scripts read slower on paper because codes and numbers
expand when spoken ("BPC-157" is six spoken words). Caption drift = caption start minus the recognised word start.

## Frames (before)

| 1 BPC-157 | 2 Semaglutide | 3 GHK-Cu |
|---|---|---|
| ![](img/before-1.jpg) | ![](img/before-2.jpg) | ![](img/before-3.jpg) |

| 4 Octopuses | 5 Compound interest |
|---|---|
| ![](img/before-4.jpg) | ![](img/before-5.jpg) |

## Defects by stage

### Hook (first 3 s)
- No hook was designed. The first line is whatever the model wrote first: "BPC-157 is a peptide isolated from human
  gastric juice, and it's been getting a lot of attention" (#1, 5.5 s before anything interesting), "Copper peptides
  are everywhere in skincare, so here is what the research actually shows" (#3).
- No on-screen hook text in any video. The first frame is a stock shot with a 4-word caption fragment.
- #5 opens on "the closest thing to magic in the financial world": a cliché, not a reason to keep watching.

### Script
- One model call, no critique, no second draft. Structure is a list of facts, not hook, setup, payoff.
- Lines are long and written, not spoken: #1 line 4 is 37 words; #3 line 2 joins two unrelated facts with "and".
- Unspeakable text goes to the voice: "200 ng/ml" is spoken as "200 N G slash M L", "GHK-Cu" as "GHK coo".
- Guardrail framing reads badly: #3 "In animals and cells, GHK-Cu is a copper chelate of a naturally occurring human
  tripeptide" (a definition prefixed with an evidence label).
- General topics have no fact check at all: #4 repeats the "nine brains" myth (one brain, plus nerve clusters in the
  arms) and contains a grammar error ("even short out lights").
- Endings are weak: #4 "you're looking at a mind watching you back" is fine; #2 stops on side-effect numbers; the
  medical videos end on a static 4 s sources card with no closing line.

### Pacing
- One visual per sentence: average scene 6-12 s, worst 16.6 s (#3). Short-form norm is a cut every 2-4 s.
- Plain-text narration runs 165-179 wpm (#4, #5): above the 140-160 wpm range for clear explainer speech. The
  template's `tts_words_per_minute` only sets Kokoro speed as wpm/165; nothing measures the result.
- #1 and #3 run 82-88 s: the script prompt asks for 45-60 s, nothing checks it before the voice is paid for.

### Visual relevance
- **#4 "octopuses" shows no octopus in any of the 12 sampled frames**: a jellyfish, a palm tree, a woman doing a
  jigsaw, almonds poured into a jar, coral, a diver.
- #5: a blank white sky for 7 s ("snowball rolling downhill"), a snowboarder for "time is the secret ingredient", a
  purple "FINANCE" clip-art frame.
- #2: the same masked man and doctor for three sentences (15 s) about trial results; a close-up of skin for "type 2
  diabetes".
- #3: a red blood test tube for 12 s while the narration talks about skin and wrinkles.
- Medical videos are a wall of interchangeable lab coats and microscopes (#1: 8 of 12 frames).
- Root causes: search terms are written for the whole video and rotated across scenes (scene i uses term
  i mod n, so the visual is not chosen for its sentence); Pexels result i is used for scene i (not the best match);
  no one looks at the result.

### Image quality
- Stock footage itself is sharp; problems are fit, not resolution. Dark clips under the cinematic grade (#1, the gym
  clip at frames 6-7) become near-black. AI images were never produced (fal balance exhausted, see above), and when
  they were, nothing checked them for artifacts or text.

### Voice
- Kokoro `af_heart` for every template. Pronunciation errors on drug names, codes and units (above).
- Speed is never measured: 120-179 written wpm across five videos with the same intent.
- No loudness normalisation: every video is -22.7 LUFS, in range but 8-9 LU quieter than other shorts in a feed
  (platforms play at about -14).

### Caption sync
- Captions are timed by splitting each sentence's audio by character count. On long sentences with numbers and codes
  they drift: median +150 ms, p90 +2.0 s, worst 3.0 s (#3). Whisper alignment exists but is off by default.
- 4-word chunks split mid-phrase and end on articles: "BPC-157 is not an", "Two thirds of their", "you're looking at a".
- Minimal template (#3): thin white captions without a box over white and light-grey footage are unreadable (frames
  1, 7, 11).

### Music and effects
- One music track in the pack ("Dark Meditations") for every template that has music, whatever the topic's tone.
- Bold, the default template, has no music, no grade and no transitions: #2 and #5 are voice over stock, nothing else.
- Effects are chosen by template, not by the video: film burns on a peptide explainer, the same LUT family on every
  cinematic video.

### Ending
- Medical videos end on a 4 s full-screen sources list (good for trust, flat as an ending); general videos end on a
  caption fragment over a random clip. No closing beat, no loop back to the hook.
- #3 and #5 have frozen stretches at the end (2.0 s and 1.4 s): the last clip is shorter than its scene.

## What the new pipeline has to do (and where it does it)

| Defect | Stage that prevents it | Gate |
|---|---|---|
| No hook | angle + 3 hooks | judge scores each hook; best must reach 7/10 |
| Flat structure, wrong length | outline | beats sum to the brief's length ±10 %; first beat ≤ 3.5 s; judge 7/10 |
| Written, long lines; unspeakable text | script + critic | ≤ 22 words per line; no slashes or unit abbreviations in spoken text; critic 7.5/10 |
| Myths in general topics | verifier | fact sheet verifier (medical) or knowledge fact-check (general); no false line ships |
| Scenes 6-17 s | shot list + timing | every shot 1.2-5 s; cuts land on word starts |
| Irrelevant visuals | shot list + vision QA | one query per shot from its line; vision model scores relevance per candidate, regenerates below 6/10 |
| Unmeasured pace | voice | measured wpm must land in 140-160, else re-synthesise at a corrected speed |
| Quiet audio | voice + final QA | narration normalised to -16 LUFS; final mix checked in -26..-14 |
| Caption drift, mid-phrase breaks | timing | Whisper word timing when installed; phrase-aware chunks that never end on a function word |
| Black / frozen picture, unreadable frames | final QA | blackdetect, freezedetect, sampled frames scored by a vision model |
