# Feature map: Submagic vs Revid.ai vs Video Studio

- Built 2026-10-24 from `SUBMAGIC.md` (166 features) and `REVID.md` (288 features), deduplicated into the
  rows below. Competitor cells name the plan that includes the feature; "—" means not found on their public pages.
- Video Studio state is checked against `main` at `d29fdfe` (release 0.3.x). "In progress" means work on an open
  branch: `feat/legacy-effects` (transitions, SFX, overlays, LUTs, music from Connor's licensed FilmFusion 2024
  library; `src/video_studio/effects.py`, `docs/EFFECTS.md` on that branch) or `feat/upload-captions` (upload your
  own video, animated caption styles, silence removal, auto-zoom, hook titles; branch created, no commits yet).
- Status: **done** (on main, proven by the cited file or endpoint) · **partial** (some of it on main) ·
  **in progress** (open branch) · **missing**.
- Effort: **S** ≤ 2 days · **M** ≤ 2 weeks · **L** > 2 weeks, for one engineer, including tests and a real MP4.
- Row ids (`F-xx`) are referenced by the backlog tasks in `plan.json` (`VS-07-*` onward).
- Free SEO tools (downloaders, hashtag generators, converters, viral rankings) are summarized in one area at the
  end; they are marketing pages, not product features.

## Totals

| Status | Rows |
|---|---|
| done | 21 |
| partial | 22 |
| in progress | 10 |
| missing | 75 |
| **total** | **128** |

## 1. Input types

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-01 | Topic / prompt to video (AI writes the script) | Link to videos (early access) | Prompt to Video · paid | **done** — `POST /v1/jobs` `{"topic"}`, `pipeline.py`, `providers/openrouter_script.py` | — | OpenRouter (paid, optional; offline template fallback) |
| F-02 | Exact script to video (your words, narrated) | — | Script to Video · paid | **missing** — `JobCreate` accepts only `topic` | S | none |
| F-03 | Upload your own video file | Upload · all | Add Caption to Video · paid | **in progress** — `feat/upload-captions` | M | storage limits per plan |
| F-04 | Import from YouTube / social link | YouTube link · all; Drive (Magic Clips) | YouTube, TikTok, X, LinkedIn, Reddit, Spotify… · paid | **missing** | M | platform ToS: only content the user owns or has rights to; yt-dlp is Unlicense but use is ToS-sensitive → decision |
| F-05 | Article / web page URL to video | Link to videos (early access) | Article to Video · paid | **missing** | M | readability extraction (Apache-2.0 libs); SSRF guard exists (`providers/netguard.py`) |
| F-06 | PDF / document to video | — | PDF to Video · paid | **missing** | S | pypdf (BSD) |
| F-07 | Social post (tweet, Reddit, LinkedIn) to video | — | Tweet/Reddit to Video · paid | **missing** | S | same path as F-05 |
| F-08 | Audio / podcast file to video | — | Audio to Video · paid | **missing** | M | faster-whisper (MIT, already used) |
| F-09 | Music / song to music video, beat or lyric sync | Lyric video page | Music to Video, Lyrics Video · paid | **missing** | L | beat detection (librosa ISC) |
| F-10 | Long video to many shorts (clip discovery) | Magic Clips · $19/mo add-on | YouTube Long to Shorts · paid | **partial** — CLI `video-studio repurpose` (`cli.py`, `longvideo.py`, `clips.py`); no API endpoint, no dashboard | M | faster-whisper; depends on F-03 |
| F-11 | Photos / own media to narrated story | Combine videos · all | Media to Story · paid | **missing** | M | depends on F-03 |
| F-12 | Combine / merge several clips into one | Combine Videos · all | — | **missing** | S | depends on F-03 |
| F-13 | Replace source video, keep edits | Replace Video · 1 credit | — | **missing** | S | depends on F-03 |
| F-14 | Bulk create from a list of topics | — | Bulk upload & schedule | **done** — `POST /v1/batches` (`api.py`), dashboard + TUI Batches screen | — | — |

## 2. Script / AI

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-15 | AI script writing with hooks | Find Ideas → script | Hooks + script generation · paid | **done** — `providers/openrouter_script.py` | — | OpenRouter |
| F-16 | Script styles / genres (listicle, story, news…) | — | Story style, 13 genres · paid | **missing** | S | prompt work only |
| F-17 | Script editor before render (review, rewrite, regenerate) | Edit transcript before render (API) | Rewrites · paid | **missing** — script is generated inside the job | M | job split into draft → render |
| F-18 | Script markup: scene breaks, visual notes, pauses | — | `[bracket]` notes, `<break>` · paid | **missing** | S | depends on F-02 |
| F-19 | AI hook title (animated opening text) | Hook title · Pro+ (13 styles) | — | **in progress** — `feat/upload-captions` | S | — |
| F-20 | AI post description, title, hashtags | AI Description · all | Per-platform metadata · paid | **partial** — `video-studio publish` uses the script title and topic as YouTube title/description (`cli.py`, `youtube.build_metadata`); no AI-written description or hashtags | S | LLM |
| F-21 | Trend / viral idea research | Find Ideas (in app) | Viral library 2.77M posts, deep analysis, channel watcher · free/paid | **missing** | L | needs a licensed data source; scraping platforms is ToS-restricted → decision |
| F-22 | Remix a reference video (structure, not content) | — | Repurpose / Part 2 / Restyle · paid | **missing** | L | rights rules in `docs/MEDIA_RIGHTS.md`; depends on F-03 |
| F-23 | Multi-speaker dialogue / podcast script | — | AI dialogue generator · paid | **missing** | M | multi-voice TTS (F-41) |
| F-24 | AI news research script | — | AI News Video · paid | **missing** | M | search API (paid) |
| F-25 | Video translation (captions + voice) | AI translate captions · all | Translate Video · paid | **missing** | M | multilingual TTS + ASR (F-44, F-82) |
| F-26 | One-switch auto workflow (hook, description, cover, music) | Turbo AI workflow · — | Auto-Mode · paid | **partial** — topic→MP4 is one call; no cover/hook/description bundle | S | F-19, F-20, F-62 |
| F-27 | Saved presets (reuse a whole project's settings) | Presets · all | Presets API · paid | **partial** — 4 built-in templates (`templates.py`), `template: "auto"`; no user-saved presets | M | — |

## 3. Visuals / B-roll

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-28 | Stock video B-roll matched to each scene | Magic B-rolls · all; Storyblocks Pro+ | Stock videos · paid | **done** — `providers/pexels.py` (Pexels license, provenance in timeline) | — | Pexels key (free) |
| F-29 | Procedural / generated backgrounds (no network) | — | Static background · paid | **done** — `providers/offline.py` | — | — |
| F-30 | AI images per scene, with motion | AI Images · AI credits | Moving AI images · 1-16 cr | **done** — `providers/fal.py` FLUX schnell + zoompan in `render.py` | — | fal.ai (paid, per-job cost cap) |
| F-31 | AI video clips per scene | AI B-rolls · 3 AI credits | AI video, many models · 15-500 cr/5 s | **done** — `providers/fal.py` LTX-Video, `fal_video_scenes` | — | fal.ai (paid) |
| F-32 | Model choice per job (image/video model tiers) | — | Low/Pro/Ultra, Seedance, Veo… · paid | **partial** — server-wide `VS_FAL_*_MODEL`, not per job | S | fal.ai |
| F-33 | B-roll inserted into uploaded footage (cutaways, split, PiP) | Magic B-rolls + 8 layouts · all | Add B-Roll · paid | **missing** | M | depends on F-03 |
| F-34 | Own media library (upload images/clips/logos for reuse) | My B-rolls · all | Your own media · paid | **missing** | M | object storage exists (`objectstore.py`); media-rights checks |
| F-35 | Images, GIFs, stickers overlays | Images & GIFs · all | Add stickers · paid | **in progress** — overlays from the FilmFusion pack on `feat/legacy-effects`; no user-placed images | M | licensed overlay assets |
| F-36 | Visual style presets (anime, claymation, etc.) | — | ~57 style presets · paid | **missing** | S | prompt presets for FLUX; fal.ai |
| F-37 | Consistent characters across videos | — | AI Characters (LoRA) · 200 cr | **missing** | L | LoRA training (fal.ai paid) |
| F-38 | Motion graphics / animated text scenes | — | Motion graphics · paid | **missing** | L | Remotion needs a commercial license review (`plan.json` foss_candidates); or own FFmpeg/Pillow renderer |
| F-39 | Gameplay / satisfying backgrounds (Minecraft parkour etc.) | — | Static backgrounds · paid | **missing** | S | only self-recorded or licensed footage; game footage rights → decision |
| F-40 | Media density control (clips per minute) | B-roll % slider · all | Few/Medium/More · paid | **missing** | S | — |

## 4. Avatars / voices

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-41 | AI voice narration | — (avatars only) | 1,000+ voices · paid | **done** — Kokoro (`providers/kokoro_proc.py`, process-isolated) and eSpeak NG | — | Kokoro Apache-2.0 weights |
| F-42 | Voice picker (choose voice per job) | Voice library · Pro+ | Voice library + filters · paid | **missing** — one server-wide `VS_KOKORO_VOICE` | S | Kokoro ships ~50 voices |
| F-43 | Voice speed / style control | — | Speed 0.7-1.2x, stability · paid | **missing** | S | — |
| F-44 | Non-English narration | Multilingual avatars | 70+ voice languages · paid | **missing** — `kokoro_proc.py` uses `lang="en-us"` | M | Kokoro covers ~8 languages; more needs another model (license check) |
| F-45 | Voice cloning | Avatar of yourself (waitlist) | Voice Clone · Elite+ | **missing** | L | consent + likeness policy; model licenses (many are non-commercial) → decision |
| F-46 | Voice design from a text description | — | Voice Generation · Elite+ | **missing** | L | model license → decision |
| F-47 | Voice changer on uploaded video | — | Voice Changer · paid | **missing** | L | consent rules; depends on F-45 |
| F-48 | Talking AI avatar presenter | AI Actors Studio, 120+ avatars · Pro+ | Talking Avatar · 80-200 cr | **missing** | L | paid API (e.g. fal.ai lip-sync) or model; likeness rights → decision |
| F-49 | Custom avatar of yourself | Waitlist | Custom avatar upload · paid | **missing** | L | consent + likeness → decision; depends on F-48 |
| F-50 | Face swap / character swap | — | Face Swap, Character Swap · paid | **missing** | L | deepfake risk; likely do not build → decision |
| F-51 | AI eye contact correction | AI Eye Contact · Pro+ | — | **missing** | L | model license; depends on F-03 |

## 5. Captions

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-52 | Burned-in captions synced to narration | AI Auto Captions · all | Word-synced captions · paid | **done** — `captions.py`, `render.py` Pillow overlays; `captions.srt` | — | — |
| F-53 | Word-level timing from ASR | Yes | Yes | **done** — `align.py` faster-whisper (`VS_CAPTION_TIMING=whisper`) | — | faster-whisper MIT |
| F-54 | Caption style templates | 28-42 themes · Standard/Premium | 31 presets · paid | **partial** — 4 templates (`bold`, `minimal`, `karaoke`, `calm`); more on `feat/legacy-effects` | M | fonts must be OFL/redistributable |
| F-55 | Animated captions (per-word pop, bounce, highlight active word) | Custom animations · all | Karaoke, Word by Word · paid | **in progress** — `feat/upload-captions` | M | — |
| F-56 | Edit caption text and timing, re-render | Line tools, multirow · all | Retime text · paid | **done** — `POST /v1/jobs/{id}/edits`, `CaptionEditor.tsx`, TUI caption editor | — | — |
| F-57 | Caption style: font size, colors, stroke, box, position | Size, colors, position · all | Font, color, size · paid | **done** — `CaptionStyle` in `edits.py` / `timeline.py` | — | — |
| F-58 | Custom font upload | Custom Fonts · Pro+ | Brand fonts | **missing** | S | font license is the user's responsibility; validate TTF/OTF |
| F-59 | Word highlight colors / emphasis words | Highlighting, emphasis · all | Highlight colors · paid | **missing** | S | depends on F-55 |
| F-60 | Auto emojis in captions | Emojis · all | — | **missing** | S | Noto Emoji (OFL) or Twemoji (CC-BY 4.0, attribution) |
| F-61 | Custom vocabulary (brand names) for ASR | Dictionary · Business | HQ transcription · 10 cr/min | **missing** | S | faster-whisper `initial_prompt`/hotwords |
| F-62 | Caption language / multilingual ASR | 48-123 languages · all | 100+ · paid | **missing** — `VS_WHISPER_MODEL=base.en` | S | multilingual Whisper weights (MIT) |
| F-63 | Translate captions | AI Translate · all | Translate Video · paid | **missing** | M | LLM (OpenRouter) |
| F-64 | Safe-zone placement / preview | Yes · all | Safe-zone overlay · paid | **partial** — `y_ratio` default 0.72 keeps captions above UI; no overlay preview | S | — |
| F-65 | Export captions only (green screen) / SRT / VTT | Export only subtitles, SRT/VTT/TXT · all | SRT export · — | **partial** — `captions.srt` per job (`GET /files`); no VTT, no green-screen render | S | — |
| F-66 | Speaker identification | — | Speaker labels · — | **missing** | M | pyannote (MIT code, gated weights) → license check |

## 6. Editing

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-67 | Silence removal | Remove silences · Pro+ | Filler removal · — | **in progress** — `feat/upload-captions` | M | depends on F-03 |
| F-68 | Filler word / bad take removal | Filler words, bad takes · Pro+ | Filler removal · — | **missing** | M | depends on F-03, F-53 |
| F-69 | Text-based editing (delete words to cut) | Text-based trimming · all | Smart Transcript Editor · paid | **missing** | L | depends on F-03 |
| F-70 | Auto zoom / punch-in | Magic Zoom · Pro+ | Camera punch-ins · paid | **in progress** — `feat/upload-captions`; image zoompan already in `render.py` | M | — |
| F-71 | Auto-reframe / face tracking to vertical | Auto Reframe · Magic Clips | Auto-reframe · 10 cr | **partial** — `longvideo.cut_vertical` center crop, no face tracking | M | face detection (MediaPipe Apache-2.0) |
| F-72 | Scene editor: reorder, replace, regenerate one scene's media | — | Regenerate from prompt, drag-drop · paid | **missing** — timeline is fixed after render except captions | L | timeline already has per-scene assets (`timeline.py`) |
| F-73 | Timeline editor in the browser (trim, split, durations) | Timeline mode · all | Timeline editor · paid | **missing** | L | depends on F-72 |
| F-74 | Aspect ratio export (9:16, 1:1, 16:9) | 9:16, 4:5, 1:1, 16:9 · all | 9:16, 4:5, 16:9, 1:1 · paid | **partial** — `POST /v1/jobs/{id}/exports` presets vertical/square/landscape; no 4:5 | S | — |
| F-75 | Undo / version history | — | Undo/redo · paid | **partial** — each edit/export is a child job (`source_job_id`); no undo UI | S | — |
| F-76 | Chat edits ("make the intro shorter") | — | AI edit requests (user report) | **missing** | L | LLM + F-72 |
| F-77 | Quick utilities (rotate, flip, loop, speed, trim) | Free tools | Quick utilities · paid | **missing** | S | FFmpeg |

## 7. Audio

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-78 | Background music with volume / ducking | Music library + upload · all | 115-199 tracks · paid | **in progress** — music beds + ducking from the FilmFusion pack on `feat/legacy-effects` | S | Connor's licensed 2024 library (rights attestation on that branch) |
| F-79 | Upload your own music | Yes · all | Yes · paid | **missing** | S | user attests rights; depends on F-34 |
| F-80 | Sound effects (auto + manual) | 10 SFX · all | Auto SFX · 1 cr | **in progress** — transition whooshes/clicks on `feat/legacy-effects`; no manual placement | S | — |
| F-81 | AI music generation | — | AI music · 20 cr | **missing** | L | most open music models are non-commercial (e.g. MusicGen CC-BY-NC weights) → decision |
| F-82 | Noise removal / clean audio | AI Clean audio · Pro+ | Audio Enhancer · paid | **missing** | M | RNNoise (BSD) or DeepFilterNet (MIT/Apache); depends on F-03 |
| F-83 | Audio waveform overlay | — | Add sound wave · paid | **missing** | S | FFmpeg `showwaves` |
| F-84 | Loudness normalization | — | — | **partial** — narration padded/trimmed in `render.py`; no LUFS target | S | FFmpeg `loudnorm` |

## 8. Effects

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-85 | Transitions between scenes | 12 transitions · all | — | **in progress** — `feat/legacy-effects` (film burn, glitch, flashes) | — | licensed pack |
| F-86 | Color grades / LUTs, grain, film looks | — | — | **in progress** — `feat/legacy-effects` (`vintage-film`, `vhs`, `cinematic`) | — | licensed pack |
| F-87 | Photo to themed AI effect clip | — | AI Video Effects (16) · paid | **missing** | M | fal.ai image-to-video (paid) |
| F-88 | Branded intro / outro | Intros & Outros | End card (song ad) | **missing** | S | depends on F-90 |

## 9. Templates

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-89 | Template catalog with previews | Themes · all | 130 templates, 117 categories · paid | **partial** — `GET /v1/templates`, `TemplateFrame.tsx`, TUI Templates; 4 built-ins (+3 on `feat/legacy-effects`) | M | — |
| F-90 | A/B-tested template recommendation | — | — | **done** — `POST /v1/experiments`, `GET /v1/recommendations`, `template: "auto"` (Video Studio only) | — | — |
| F-91 | Example gallery / staff picks to remix | — | Staff picks, categories · free | **missing** | S | sample renders we own |
| F-92 | Custom templates (save your own style) | Custom Templates · Pro 3 / Business 5+ | Preset training · 200 cr | **missing** | M | same storage as F-27 |

## 10. Output formats / quality

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-93 | 1080p MP4, H.264/AAC, verified | 1080p · all | 1080p · paid | **done** — `render.py` + ffprobe verification (`verify.json`) | — | — |
| F-94 | 2K / 4K export | 2K Pro, 4K Business | 4K · +10 cr | **missing** | M | CPU time on CAX21; per-plan limit |
| F-95 | 60 fps export | Business | 30/60 · paid | **missing** | S | — |
| F-96 | No watermark | Paid plans | Toggle | **done** — no watermark on any plan | — | — |
| F-97 | Optional brand watermark / logo | Brand kit logos · Business | Watermark toggle | **missing** | S | depends on F-34 |
| F-98 | Cover / thumbnail image | Cover image | Cover generation · paid | **partial** — `contact_sheet.png` from CLI storyboard; no cover file per job | S | — |
| F-99 | GIF export / compression levels | Free tools | MP4/GIF, CRF levels · paid | **missing** | S | FFmpeg |
| F-100 | Several variants per request | — | `outputCount` · paid | **partial** — `POST /v1/experiments` makes 2-4 template variants | S | — |
| F-101 | Long videos (up to 30 min) | 2/5/30 min per plan | 30 min · API | **partial** — plan caps 60/180/600 s (`quotas.py`) | M | render time; queue sizing |
| F-102 | Delete media after download (privacy) | — | — | **done** — `POST /v1/jobs/{id}/purge` (Video Studio only) | — | — |

## 11. Publishing / scheduling

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-103 | Publish to YouTube (Shorts + regular) | Pro+ | Paid | **done** — `video-studio publish` (`youtube.py`, official Data API v3, local token) | — | Google OAuth client (Connor) |
| F-104 | Publish to TikTok | Pro+ | Paid | **missing** | M | TikTok Content Posting API app review |
| F-105 | Publish to Instagram Reels / Facebook | Pro+ | Paid (FB restricted) | **missing** | M | Meta Graph API app review |
| F-106 | Publish to X and LinkedIn | Pro+ | X · paid | **missing** | M | X API is paid; LinkedIn partner approval |
| F-107 | Schedule posts / queue / calendar | Pro+ | Queue, calendar, peak time · paid | **missing** | M | depends on F-103-F-106; server-side token storage → decision (DECISIONS.md keeps tokens local today) |
| F-108 | Multiple accounts per platform | Pro 1 / Business 3 | Channels · paid | **missing** | S | depends on F-107 |
| F-109 | Publish from the dashboard (not only CLI) | Yes | Yes | **missing** | M | server-side OAuth → decision |
| F-110 | Webhook on job finished | API webhook | `webhookUrl` | **missing** | S | signed payloads; SSRF guard reuse |

## 12. API / integrations

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-111 | Public REST API with keys, rate limits, idempotency | API · plan minutes | API v3 · all paid | **done** — `docs/API.md`, `api.py`, `ratelimit.py`, `Idempotency-Key` | — | — |
| F-112 | Cost / quota estimate before render | — | `calculate-credits` (no key) | **partial** — quota check on create (`usage.py`), projected cost for batches; no estimate endpoint | S | — |
| F-113 | CLI | — | `revid-cli` (npm) | **done** — `video-studio` CLI + Textual app (`cli.py`, `menu/`, `docs/CLI.md`) | — | — |
| F-114 | MCP server for AI agents | MCP server | MCP, 30 tools, OAuth | **missing** | M | MCP Python SDK (MIT) |
| F-115 | Zapier / Make / n8n | All three · API | Not found | **missing** | M | Zapier/Make app review; n8n community node is free |
| F-116 | Google Drive folder automation | Drive integration | — | **missing** | M | Google OAuth |
| F-117 | Agent skills / LLM docs (`llms.txt`) | `llms.txt` | Skills, `llms.txt` | **missing** | S | — |
| F-118 | Native desktop app | — (web only) | — | **partial** — `macapp/` built, signing blocked on Apple Developer ID (STATUS-2026-10-23) | S | Apple cert (Connor) |

## 13. Collaboration / brand

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-119 | Team workspace with member logins and roles | Per-member seats | Team workspaces | **partial** — tenants with API keys (`db.py`); no users, invites or roles; dashboard login is an API key | L | server-side sessions (open item in STATUS) |
| F-120 | Brand kit (logo, colors, fonts, intro/outro) | Brand Kit · Pro+ | Brand colors/fonts | **missing** | M | F-34, F-58, F-88 |
| F-121 | SSO / enterprise security | Custom plan | — | **missing** | L | OIDC library (Apache-2.0) |
| F-122 | Self-hosted / on-prem deployment | — | — | **done** — `compose.yaml`, `docs/OPERATIONS.md` (Video Studio only) | — | — |

## 14. Analytics

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-123 | Production analytics (jobs, success, turnaround) | — | — | **done** — `GET /v1/analytics`, `/stats` page, TUI Analytics | — | — |
| F-124 | Social post analytics pulled from platforms | Publish & analytics · Pro+ | Post stats · paid | **partial** — A/B observations are entered by hand (`POST /v1/experiments/{id}/observations`); no platform pull | M | YouTube Analytics API; F-103-F-106 |
| F-125 | Virality / clip score | Virality score · Magic Clips | Deep analysis | **partial** — `clips.py` scores candidate clips (hook strength, sentence ends); CLI only, not in the API | S | — |

## 15. Billing / plans

| ID | Feature | Submagic | Revid | Video Studio | Effort | Dependencies |
|---|---|---|---|---|---|---|
| F-126 | Subscriptions, checkout, customer portal | Monthly/annual | Monthly/annual | **partial** — Stripe test mode (`billing.py`, `/v1/billing/*`), Pro $29 / Business $99; paused by Connor; no annual price | S | Stripe live mode → decision |
| F-127 | Top-up packs / add-ons | Videos, AI credits, API minutes | Credit packs 1k-100k | **missing** | S | Stripe; pricing → decision |
| F-128 | Affiliate program | 30% lifetime | 20% lifetime | **missing** | M | Stripe or a referral tool; payout terms → decision |

## 16. Languages

Covered by F-25, F-44, F-62, F-63. Submagic claims 48-123 caption languages; Revid 70+ voice and 100+ caption
languages. Video Studio is English-only today (`base.en` ASR, `en-us` Kokoro).

## 17. Free SEO tools (not counted in totals)

Submagic hosts 61 free tools (downloaders, format converters, hashtag/caption/bio generators); Revid about 20
(script/caption generators, safe-zone checkers, TikTok trend pages, BPM finder). They drive search traffic, not
product value. Low-risk ones Video Studio could ship as public pages: script generator, hook generator,
safe-zone checker, SRT↔VTT converter (all S). **Do not** ship platform video downloaders: they conflict with
`docs/MEDIA_RIGHTS.md` and platform terms.

## Video Studio advantages neither competitor lists

- Self-hosted, own data, no vendor lock-in (F-122); offline default mode with no API keys (F-29).
- A/B experiments with a significance test and automatic template recommendation (F-90).
- Delete-after-download with an audit trail (F-102); per-asset provenance and sha256 in every timeline.
- Full terminal app and CLI (F-113); render verification with ffprobe on every job (F-93).
