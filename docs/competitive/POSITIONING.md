# Positioning vs Submagic and Revid.ai

Sources: `SUBMAGIC.md`, `REVID.md` (fetched 2026-10-24), `FEATURE_MAP.md`, `src/video_studio/quotas.py`.
The pricing below is a proposal. Nothing changes until Connor approves it (task VS-10-002 in `plan.json`).

## Where each product is strong

| | Submagic | Revid.ai | Video Studio |
|---|---|---|---|
| Core job | Caption and polish **your own** talking-head video | Generate a video **from a prompt, link or song** with AI visuals | Generate a video from a topic, fully automatic, self-hostable |
| Best at | Animated captions, silence/zoom/B-roll auto-edit, long-to-shorts | Model choice (Seedance, Veo…), viral-video library, Auto-Mode, avatars | Privacy, own data, API/CLI, A/B testing, no lock-in |
| Weak at | No script-to-video; avatars and link-to-video still early | Dense credit maths; per-action costs; no Zapier/Make | Only topic input today; English only; 4 caption templates; YouTube-only publishing |

## Where we win

1. **Self-hosted.** Runs on the customer's own server with `docker compose`. Media never leaves it. Neither
   competitor offers this (F-122).
2. **Privacy by default.** Delete-after-download (`POST /v1/jobs/{id}/purge`), per-asset provenance with sha256,
   no training on customer media (F-102).
3. **No per-minute caps when self-hosted.** The only limit is the customer's hardware. Hosted plans keep fair
   render-second quotas (`quotas.py`), but they are larger than competitors' video counts at the same price.
4. **Offline mode.** Works with no API keys at all (template scripts, procedural visuals, local TTS). Paid AI
   providers are optional add-ons with a per-job cost cap (F-29, `fal_max_usd_per_job`).
5. **API-first.** Every feature is in the public API, CLI and terminal app. Revid charges +10 credits per API
   render; Submagic meters API minutes separately (10 min/mo on $19-39 plans).
6. **Data-driven templates.** A/B experiments with a significance test pick the tenant's best template
   automatically (F-90). Neither competitor has this.

## Price comparison (USD per month, monthly billing)

| Tier | Submagic | Revid.ai | Video Studio today (Stripe test mode) | **Proposal** |
|---|---|---|---|---|
| Free | 3 trial videos, watermarked | Trial credits, no regular creation | free plan: 300 render-s/mo, 60 s max | **Free:** 5 min/mo, 60 s max, no watermark, offline providers |
| Entry | Starter $19: 15 videos, 2 min max, 1080p | Hobby $39 | — | **Creator $15:** 30 min/mo, 3 min max, 1080p, Kokoro voices |
| Main | Pro $39: 40 videos, 5 min max, 2K | Growth $39: 2,000 credits | Pro $29: 6,000 render-s (100 min), 3 min max | **Pro $29:** 100 min/mo, 3 min max, AI images, all caption styles, publishing |
| Team | Business $69: 100 videos, 30 min, 4K | Elite $89 / Ultra $199 | Business $99: 60,000 render-s, 10 min max | **Business $99:** 1,000 min/mo, 10 min max, team seats, brand kit, priority queue |
| Self-hosted | — | — | free (source access) | **Self-hosted commercial license $299/yr per server**, unlimited minutes |
| Annual | up to -41% | about -17% | none | **-20%** |
| Add-ons | extra videos, AI credits, API minutes | credit packs $49-$1,900 | none | **Top-up packs** of render minutes and AI-visual credits |

Why these numbers: Creator at $15 undercuts Submagic Starter ($19) and Revid Hobby ($39). Pro stays at $29,
already chosen by Connor (DECISIONS.md 2026-10-22), and gives about 2.5× Submagic Pro's video count for $10 less.
AI video clips (fal.ai) stay metered by credits because they cost real money per scene.

## Top 10 features to ship first (phase P6 in `plan.json`)

| # | Task | Feature | Why first |
|---|---|---|---|
| 1 | VS-07-001 | Script-to-video with markup | Revid's first-listed workflow (`script-to-video`); S effort; unlocks dialogue and drafts |
| 2 | VS-07-002 | Voice picker and speed | Kokoro already ships ~50 voices; one voice for all users looks generic |
| 3 | VS-07-003 | Long video to shorts in API + dashboard | Submagic sells it as a $19 add-on; we already have the CLI pipeline |
| 4 | VS-07-004 | Face-tracking reframe | Clips from landscape video are unusable without it |
| 5 | VS-07-005 | Caption style pack (12+, highlights, emojis, fonts) | Captions are Submagic's core; we have 4 styles vs their 28-42 |
| 6 | VS-07-006 | Multilingual captions + translation | Both competitors claim 48-100+ languages; we are English-only |
| 7 | VS-07-007 | Draft step: edit script before render | Creators want control before spending render time |
| 8 | VS-07-008 | Hook title, description, hashtags, cover | Low effort; makes every video post-ready |
| 9 | VS-07-009 | Webhooks, MCP server, llms.txt | Matches both competitors' agent story; strengthens the API-first lead |
| 10 | VS-07-010 | TikTok + Instagram publishing and scheduling | Both competitors publish to 5-6 platforms; we publish only to YouTube |

Items 3, 5 and 8 build on `feat/upload-captions` (upload, animated captions, hook titles). Item 10 needs Connor's decision on server-side token storage first.
