# Dashboard UX audit (VS-11-006, 2026-10-27)

Scope: every dashboard page at 390 px and 1440 px, light and dark, on a local stack (uvicorn API + Celery
worker + `next start` standalone, scratch DB, espeak + procedural media). Seed data: 2 ready videos, 1 deleted
(purged) video, 1 failed job (a medical script the API refuses), plus an empty tenant for empty states.

Screenshots: `/Volumes/ToshibaODEA/agent-runs/voicebox/ui-shots/before/<page>-<desktop|mobile>-<light|dark>.png`
(54 files). Pages: login, login-error, help, create, library, stats, settings, job-ready, job-failed, job-deleted,
drawer, empty-create, empty-library, empty-stats. "After" shots use the same names under `ui-shots/after/`.

The October redesign (#63, `docs/design/UI-REDESIGN.md`) already gave the app a good base: tokens, a sidebar,
9:16 frames, empty states, toasts, a skip link and visible focus. The audit found no horizontal scroll at 390 px
and no unlabeled controls (automated check of every page: `scrollWidth - clientWidth = 0`; every input, select,
button and link has an accessible name). The findings below are what is still wrong.

## Findings, highest impact first

| # | Area | Finding | Evidence | Fix |
|---|---|---|---|---|
| 1 | Create flow | **Own script is not possible in the dashboard.** The API accepts `script` (with scene / `[note]` / `<break>` markup, #81) but the form only takes a topic. | `create-desktop-light.png` | "Topic" / "My script" switch in step 1, with markup help and a 20–5000 character counter. |
| 2 | Create flow | **No visible path.** Topic, look, voice and the Generate button are four unrelated blocks; with 7 templates the button is ~1500 px down on desktop and ~4000 px on a phone. The summary next to it names only the template. | `create-desktop-light.png`, `create-mobile-light.png` | Numbered steps 1 Content → 2 Look (captions & effects) → 3 Voice → 4 Render, compact template cards, a render summary (look, voice, speed, length) next to the button. |
| 3 | Job errors | **Failed jobs hide the real reason and give wrong advice.** A refused medical script shows "Something went wrong during the script step. This is often temporary. Generate it again" — retrying the same input fails again. The API's actionable text is behind "Technical details". | `job-failed-desktop-dark.png` | Show the API's own message when it is a sentence for people; only call errors "temporary" when they are (timeouts, worker loss); offer the action that fixes it. |
| 4 | Job errors | **"Generate again" drops the job's script, voice and speed**, so a retry silently makes a different video. | `JobDetail.tsx` `retry()` | Retry sends the original `options` (`script`, `voice`, `speed`). |
| 5 | Progress | Script jobs show "Research" as a done step though research is skipped for scripts. | `job-failed-desktop-dark.png` | Script jobs list the stages that run. |
| 6 | Result page | The download → delete loop is split: the purge card is the last block on a long page (5 screens down on a phone), so the retention rule depends on the user scrolling. `metadata.json` and `cover.jpg` (#83) cannot be downloaded from the page. | `job-ready-mobile-light.png` | After "Download MP4", a prompt right under the button asks to confirm and delete; all bundle files listed. |
| 7 | Voice | Voice "Preview" is disabled for the default voice with no reason given; the Voicebox group only shows after visiting Settings, with no state in the create flow when it is connected but empty. | `create-desktop-light.png` | Preview hint; Voicebox state line under the picker. |
| 8 | Touch targets | Speed slider is 16 px tall; "Use the template's pace" is a 20 px text link (WCAG 2.5.8 asks 24 px). | automated size check | 44 px slider hit area; button-sized reset. |
| 9 | Copy | "Speed template pace" reads as one phrase. | `create-desktop-light.png` | "Speed · Template pace". |

## Not changed (checked, fine)

- Navigation: sidebar on desktop, drawer on phones with Escape and scrim; active marker; skip link. OK.
- Empty states: library, stats and recent jobs each name the next action. OK.
- Settings / integrations: Voicebox card, API key card, theme picker. OK; anchors `#integrations` work.
- Contrast: tokens in `globals.css` meet AA (muted ≥ 4.5:1 on canvas and surface; accent text is ink).

## Result (after)

All nine findings are fixed on `feat/ui-ux-pass`. On phones the Generate action is a fixed bottom bar (safe-area
aware), so it stays in reach while scrolling the steps; on desktop it sits in a sticky render rail with a live
9:16 caption preview of the chosen look. On the job page, phones show progress or the error above the placeholder
frame. After shots: `ui-shots/after/` with the same file names as `before/`. The job pages pick the newest job in
each state, so a before/after pair can show different videos in the same state.

Tests: `web/e2e/create-flow.spec.ts` (own script → look → speed → render → play → download → delete; a refused
script; a too-short script). Full suite on the local stack: 27 passed, 2 skipped (real Voicebox tunnel; Kokoro
voice list on an espeak server).
