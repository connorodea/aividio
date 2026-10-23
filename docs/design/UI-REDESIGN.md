# Dashboard redesign (2026-10-23)

The old dashboard was one narrow column: a form, a table and a stats page. This redesign turns it into a
creator app with a sidebar, a create flow built around the 9:16 frame, a visual library, a job page with a live
stage timeline, stats charts and a settings page. No new dependencies. CSP is unchanged.

## References (Refero)

| Reference | What we took |
|---|---|
| Exactly.ai, create screen (`9dc36fd0…`, flow 5683) | Style cards above one prompt bar and one strong CTA. Example prompts that fill the box on click. |
| Exactly.ai, generating state (`1ba3de50…`) | Progress shown in the place the result will appear, not in a modal. |
| Synthesia, onboarding "first video" (`f94ee145…`) | Start from a prompt with a preview; keep the first step to one decision. |
| TwelveLabs, video library (`2e94f1a1…`, `568d2e41…`) | Thumbnail grid with duration badge on the frame, title below, icon sidebar, top-right usage chip. |
| TwelveLabs, API key settings (`fa79eeed…`) | API key card: masked value, copy, status, then how to use it from code. |
| Sora, feed (`5489e049…`) | Vertical frames edge to edge; let the media carry the page. |
| Luma Genie, render progress (`f5d8fa03…`) | Plain-language wait copy ("check back later") next to a percentage. |
| Fingerprint, overview (`217e2393…`) | KPI row, then one wide chart with a legend, then breakdowns. Left nav with an active marker. |
| Linear / fal / ElevenLabs API key screens | Copy confirmation as a toast; never show the full key by default. |
| Frame.io style | Dark surfaces separated by tone, not shadows; one accent for primary actions. |
| Pika style | Split login: brand/media panel on one side, a dark, plain control panel on the other. |

## Direction

- **The 9:16 frame is the signature.** Template cards, library posters, the job player and the login showcase all
  use the same rounded vertical frame. Template previews draw the caption with the template's real
  `caption_style` from `/api/templates` (font size, colours, stroke, box, vertical position), scaled from 1080 px
  with container units — so what you pick is what renders.
- **Caption yellow is the only accent.** It comes from the vocabulary of short-form captions. It is used for
  the primary action, the current stage, the active nav marker and the "Recommended" badge. Everything else is
  neutral ink on cool grey.
- **One primary action per screen**: Generate video, Download MP4, New video.
- **Plain copy.** Errors say what happened and what to do next. Empty states offer the next action.

## Colour tokens

Defined as CSS variables in `web/app/globals.css` and exposed to Tailwind (`bg-surface`, `text-muted`, …).

| Token | Light | Dark | Use |
|---|---|---|---|
| canvas | `#f3f4f6` | `#0f1117` | Page background |
| surface | `#ffffff` | `#171a22` | Cards, sidebar |
| raised | `#f8f9fb` | `#1e222c` | Hover on surfaces |
| sunken | `#eceef2` | `#12141b` | Inputs, chips, tracks |
| ink | `#12141a` | `#eef0f4` | Text, selected states |
| muted | `#5a6070` | `#a2a8b6` | Secondary text (≥ 4.5:1 on canvas and surface) |
| faint | `#8a90a0` | `#767d8d` | Axis labels, counters only |
| line / line-strong | `#e3e5ea` / `#cfd3db` | `#2a2f3a` / `#3a404d` | Borders |
| accent | `#ffd60a` | `#ffd60a` | Primary action fill; text on it is ink `#12141a` |
| ring | `#12141a` | `#ffd60a` | Focus outline (2 px, offset 2) |
| success / danger / warn / info | `#12795a` / `#c2261d` / `#9a4a07` / `#2457d6` | `#4fd1a1` / `#ff7b72` / `#f5b25c` / `#84a9ff` | Status chips, notices (each with a `-soft` background) |

Theme: system by default; the top-bar toggle cycles System → Light → Dark and Settings has a picker. The choice is
stored in `localStorage["vs-theme"]` and applied by a small inline script before first paint.

## Type

System UI stack only (SF Pro / Segoe UI Variable / Roboto) — nothing is fetched at runtime, so CSP and offline
installs are unaffected. Caption samples use a heavy system face (Arial Black → Impact fallback) to read like
burned-in captions.

| Role | Size / weight | Tracking |
|---|---|---|
| Page title | 32 px (28 mobile) / 600 | −0.02 em |
| Section title | 20–24 px / 600 | −0.01 em |
| Card title | 18 px / 600 | 0 |
| Body | 15 px / 400 | 0 |
| Small / meta | 13–14 px | 0 |
| Numbers | tabular figures | |

## Spacing and shape

- 4 px base; cards pad 20–24 px; page gutter 16 / 24 / 40 px; content max width 1200 px.
- Radii: frames 14 px, cards 16 px, the prompt card 24 px, buttons 8 px, chips full.
- Elevation by tone and 1 px rings, not shadows. Shadows only under video frames.
- Motion: progress bar width, a slow scan line on the rendering frame, toast entry. All off under
  `prefers-reduced-motion`.

## Components

| Component | File |
|---|---|
| App shell (sidebar, top bar, mobile drawer, skip link) | `web/app/components/AppShell.tsx` |
| Template frame (9:16 + real caption style) | `TemplateFrame.tsx` |
| Create form (prompt, examples, template radios, recommendation) | `CreateForm.tsx` |
| Job card / library grid / recent strip | `JobCard.tsx`, `LibraryGrid.tsx` |
| Job page, stage timeline | `JobDetail.tsx`, `StageTimeline.tsx` |
| Export, caption editor, delete from server | `ExportButtons.tsx`, `CaptionEditor.tsx`, `DeleteFromServer.tsx` |
| SVG charts (daily stacked bars, success ring, template bars) | `Charts.tsx` |
| Toasts, theme toggle/picker, API key field | `Toast.tsx`, `ThemeToggle.tsx`, `ThemePicker.tsx`, `ApiKeyField.tsx` |
| Buttons, chips, notices, empty states, skeletons | `ui.tsx` |

## Behaviour notes

- Stage names map to the pipeline's `STAGES`: script → Script, media → Visuals, narration → Voice,
  timeline → Captions, render → Render. ETA = elapsed × (1 − progress) / progress once progress ≥ 4 %.
- Failed and cancelled jobs show a plain summary, the raw error under "Technical details", and
  **Generate again** (same topic and template).
- "Delete from server" is unchanged in behaviour: the button stays disabled until the checkbox is ticked.
- Plan quota: the API does not expose the plan or its limit, so Settings shows 30-day usage and says so rather
  than inventing a number.
- Media links: when the API hands out signed links on a different origin than the dashboard (local dev:
  `:8080` vs `:3200`), `/api/jobs/{id}/files` rewrites them to `/api/media/{token}`, a same-origin
  pass-through with Range support. This keeps `media-src 'self'`. In production both share one origin, so links
  pass through untouched.

## Screenshots

`docs/design/screenshots/<page>-<desktop|mobile>-<light|dark>.png` (1440×900 and 390×844), produced by
`web/scripts/screenshots.mjs`.
Pages: login, login-error, help, create, library, stats, settings, job-ready, job-deleted, and the mobile drawer.
The script also captures `job-failed` and `job-rendering` when such jobs exist; the local database had none at
capture time, so those two states are covered by the e2e suite only.
