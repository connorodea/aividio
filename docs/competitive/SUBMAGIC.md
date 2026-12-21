# Submagic — feature inventory

- Fetched: 2026-10-24. Public pages only; no login, no signup.
- Method: raw HTML pulled with `curl` and converted to text; feature names checked against the page text. Page-level marketing claims (accuracy, user counts) are noted only where they act as a stated limit.
- Sources (every URL fetched):
  - Site index: https://www.submagic.co/ , https://www.submagic.co/sitemap.xml , https://www.submagic.co/en/sitemap.xml (585 URLs; locale copies, blog, alternatives/vs pages and per-language subtitle pages were listed but not all read)
  - Core: https://www.submagic.co/pricing , /api , /integrations , /languages-supported , /ai-avatars , /social-media-scheduler , /free-social-media-scheduler , /link-to-videos , /affiliate , /contact-sales , /vsl-agency-owners , /mission , /reviews , /success-stories , /apps , /apps/submagic , /solutions , /solutions/agencies , /use-cases
  - Product pages: /ai-caption , /ai-clip-maker , /ai-video-editor , /ai-podcast-clip-generator , /video-to-text , /auto-subtitle-generator , /add-subtitles-to-video , /youtube-clip-maker , /youtube-shorts-maker , /tiktok-video-editor , /youtube-video-editor , /instagram-reels-maker , /use-cases/lyric-video-generator , /use-cases/srt-generator , /use-cases/subtitles-download , /use-cases/ai-translate-subtitles
  - Feature pages: /features/add-background-music-to-video , /features/add-images-to-video , /features/add-sound-effects-to-video , /features/ai-avatar-video-generator , /features/ai-eye-contact , /features/ai-silence-remover , /features/ai-video-description-generator , /features/ai-video-translator , /features/auto-video-editor , /features/auto-zooms , /features/b-roll , /features/magic-clips , /features/transition-editor , /features/trim-video
  - Free tools: /tools , /free-tools-for-creators , and all 61 `/tools/*` URLs in the sitemap (H1 + meta description of each; listed in the free-tools table below)
  - API docs: https://docs.submagic.co/ (redirects to /introduction), https://docs.submagic.co/llms.txt , https://docs.submagic.co/llms-full.txt (full text of every docs page: introduction, authentication, rate-limits, mcp-server, guides/edit-transcript-before-rendering, and all 22 api-reference pages)
  - Changelog (official Canny board): https://submagic.canny.io/changelog , https://submagic.canny.io/api/changelog/feed.rss , https://submagic.canny.io/changelog/meet-the-submagic-api
  - Help center (official, Crisp): https://care.submagic.co/en/ , its 7 category pages, and all 75 articles linked from them (e.g. /en/article/how-to-use-ai-auto-edit-in-submagic-gaxw7t/ , /en/article/what-are-themes-and-themes-categories-1pv8wvz/ , /en/article/new-52-languages-support-1qo3r75/ , /en/article/how-much-api-credits-are-used-for-videos-exm2t/ , /en/article/what-is-the-size-and-video-length-limit-for-each-video-in-submagic-gl84of/)
  - Sister product: https://www.thumbmagic.co/

**Summary.** Submagic is a browser-based AI editor for short vertical video. Its core is animated burned-in captions with text-based editing. Around that it adds long-to-short clipping (Magic Clips), auto B-roll, zooms, silence/bad-take removal, AI avatars, social publishing with analytics, and a REST API + MCP server. Web app only (no native mobile app, per help center).

## Pricing

Prices are per member. Monthly vs annual from https://www.submagic.co/pricing (USD; a EUR table shows 19€/39€/69€). Annual = "save up to 41%".

| Plan | Monthly | Annual (per mo, billed yearly) | Key limits | Source |
|---|---|---|---|---|
| Free (trial) | $0 | — | 3 short videos to try; download needs a subscription to remove watermark. Free scheduler page: first social post free, publish-now only (no scheduling). | https://care.submagic.co/en/article/does-submagic-have-a-free-trial-7opyg3/ , https://www.submagic.co/free-social-media-scheduler |
| Starter | $19 | $12 (save $84/yr) | 45 credits = 15 videos/member/mo; 2 min max per video; 1080p, 30 fps; no watermark; Standard caption templates; Standard B-roll ("free b-rolls & audio"); text-based trimming; API 10 min/mo; no custom templates/fonts/brand kit; no publishing; 1 user (legacy table) | /pricing |
| Pro ("Professional", Most popular) | $39 (shown against struck $40) | $23 (save $192/yr) | 120 credits = 40 videos/member/mo; 5 min max per video; up to 2K, 30 fps; Premium caption templates; Storyblocks/Premium B-roll & audio; auto zooms; remove silences/bad takes/filler words; clean audio; eye contact; AI Actors; hook title; custom fonts; brand kit; 3 custom templates; publish + analytics, 1 profile per platform; API 10 min/mo; 3 users (legacy table) | /pricing |
| Business ("Business + API") | $69 (shown against struck $120) | $41 (save $336/yr) | 300 credits = up to 100 videos/member/mo; 30 min max per video; up to 4K, 60 fps; B-roll Premium + movie clips; custom vocabulary (dictionary); logos & brand assets; priority support & rendering; API 100 min/mo; 3 publishing profiles per platform ("publish from multiple social accounts"); custom templates listed as 5 (compare table), 10 (plan card) and Unlimited (second table) — page is inconsistent | /pricing |
| Custom | Contact sales | — | Custom videos/mo, minutes/video, members, Magic Clips limits, API limits; unlimited custom templates; dedicated customer success; advanced security and SSO | /pricing , /contact-sales |

Notes:
- Credits: 3 credits per video (45 = 15). Credits also "generate AI videos and AI images". AI B-roll item = 3 AI credits (API docs). AI avatar clip ≈ 3-4 credits; previews free (feature page). Replace video costs 1 credit (help center).
- Max file size 3,000 MB per upload in app (help center); API: 2 GB / 2 h for projects, 10 GB / 120 min for Magic Clips upload.
- Magic Clips is an add-on subscription: $19/mo for 10 video uploads (help center article "How much does it cost"; not shown on current pricing page). Via API, Magic Clips use Magic Clips credits, 1 per project.
- Payment: card, Link, PayPal. No refunds.
- Plan add-ons (changelog 2025-11-18): buy more monthly videos, more AI credits (AI B-roll/images), more API minutes from Account Settings → Usage.

**API credit packs** (add-on after buying a plan; 1 API credit = up to 1 min of video, rounded up per video):

| Pack | Price/mo | Per min |
|---|---|---|
| 250 min | $57 | $0.23 |
| 500 min | $75 | $0.15 |
| 1,000 min | $150 | $0.15 |
| 2,000 min | $300 | $0.15 |
| 5,000 min | $500 | $0.10 |
| 10,000 min | $1,000 | $0.10 |

## Features

### Input types

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "Upload a video" (file upload) | Upload a local video file to start a project. | All | MP4/MOV, H.264/HEVC preferred, up to 4K input, whole-number fps, SDR Rec.709; 3,000 MB | https://care.submagic.co/en/article/which-formats-for-your-videos-work-the-best-with-submagic-11heqyg/ |
| "Youtube link" import | Paste a YouTube URL instead of uploading. | All | — | https://www.submagic.co/ |
| Google Drive link import | Start Magic Clips from a public Drive link. | Magic Clips | Link must be public | https://care.submagic.co/en/article/how-to-use-magic-clips-step-by-step-guide-15mve5q/ |
| "Link to videos" (URL to video) | Paste a product page, article or listing URL; AI writes a script, picks visuals and builds a short. | Early access (book a demo) | — | https://www.submagic.co/link-to-videos |
| Mobile browser upload | Upload from a phone browser, edit on desktop. | All | No native iOS/Android app | https://care.submagic.co/en/article/does-submagic-have-a-mobile-app-1shnyk6/ |
| "Replace Video" | Swap the source clip in a project and keep all edits. | All | Captions not regenerated; 1 credit | https://care.submagic.co/en/article/how-to-replace-your-video-without-re-doing-the-editing-in-submagic-gr8xni/ |
| "Combine Videos" / "Clip Videos" | Upload several clips, order and trim them, export one merged video. | All | — | https://care.submagic.co/en/article/how-to-combine-multiple-clips-into-one-clip-videos-in-submagic-xvgz61/ |

### Script / AI / repurposing

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "Magic Clips" | Finds key moments in a long video and outputs 20+ captioned vertical shorts. | Add-on subscription | 10-25 min processing; API clip length 15-300 s | https://www.submagic.co/features/magic-clips |
| Virality score | Scores each generated clip (total, shareability, hook strength, story quality, emotional impact, 0-100) with a text "viral analysis". | Magic Clips | — | care Magic Clips guide; https://docs.submagic.co/api-reference/get-project |
| Face tracking / auto-framing ("Auto Reframe") | Keeps the subject centered when cropping clips to vertical. | Magic Clips | API default on | https://www.submagic.co/ai-clip-maker , https://docs.submagic.co/api-reference/magic-clips |
| "Clip Maker" | Pulls and enhances best moments from a video (marketed alongside Magic Clips). | — | — | https://www.submagic.co/youtube-clip-maker |
| "AI Podcast Clip Generator" | Podcast-focused entry to clipping: highlight detection, multi-clip, vertical reframe. | Magic Clips | — | https://www.submagic.co/ai-podcast-clip-generator |
| "AI Auto Edit" | One click: pick a template, AI applies captions, B-roll, transitions, zooms, pacing. | All (listed in nav) | 3 templates: Kelly (minimal), Karl (modern), Ella (bold) | https://www.submagic.co/features/auto-video-editor , changelog 2026-01-12 |
| "AI Hook titles" / "Generate Hook Title" | AI writes an animated opening title; regenerate; set theme, size, Y position, duration. | Pro, Business | 13 hook templates (see list) | /pricing , https://care.submagic.co/en/article/how-to-add-hook-titles-to-your-videos-using-ai-on-submagic-11kzi3m/ |
| "AI Description" / "Auto Description" | Generates a post description and hashtags from the transcript; rewrite buttons; 100+ hooks to pick from. | All | 50+ languages | https://www.submagic.co/features/ai-video-description-generator |
| "Find Ideas" | Search trending outlier videos by keyword/language/country, see why they worked, answer questions to get a script in your voice, save it. | In app (plan not stated) | — | https://submagic.canny.io/changelog (2026-05-27) |
| "Turbo charged AI workflow" | One switch auto-creates hook title, description, hashtags, cover image and music. | — | — | https://www.submagic.co/ai-video-editor |
| Cover image generation | Generates a cover/thumbnail image for clips. | — | — | https://www.submagic.co/ai-video-editor |
| "Presets" / "Save Preset" | Save a project's settings (captions style, hook, music, effects, logo, B-roll) and reuse on new projects. | All | — | https://care.submagic.co/en/article/how-to-add-the-same-theme-audio-logo-b-rolls-to-another-project-how-does-the-preset-feature-work-10noxhr/ |

### Visuals / B-roll

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "Magic B-rolls" | Reads the transcript and inserts relevant B-roll automatically; slider sets frequency. | All | API: 0-100%, default 50% | https://www.submagic.co/features/b-roll |
| Manual B-roll + stock library | Search stock clips by keyword and place them on a caption line with set timing. | All | Starter Standard; Pro Premium (Storyblocks); Business Premium + movie clips | /pricing |
| "B-Rolls 2.0" | Rebuilt library of 10M+ short-form clips, "Popular Content" category, new layouts. | All | — | changelog 2026-04-09 |
| "My B-rolls" / own uploads | Upload your own clips/images to a reusable media library. | All | API media types VIDEO, AUDIO, IMAGE | care B-roll article; https://docs.submagic.co/api-reference/user-media |
| "AI B-rolls" | Generate an original B-roll video from a text prompt. | Uses AI credits | 3 AI credits per item; API max 12 s per item, prompt 1-2500 chars | https://care.submagic.co/en/article/what-are-ai-b-rolls-and-ai-images-1mzvo5r/ |
| "AI Images" | Generate an image from a text prompt for insertion. | Uses AI credits | — | same |
| "Images & GIFs" | Add stock images and GIFs to caption lines, set position/size/timing. | All | 4M+ images, 20,000 GIFs | https://www.submagic.co/features/add-images-to-video |
| B-roll "Layout" | Display mode per insert: cover, contain, rounded, square, split 50/50 or 35/65 (bordered or not), picture-in-picture top/bottom right. | All | Images: cover/contain/rounded/square only | https://docs.submagic.co/api-reference/create-project |
| Scene layout (Cover / Contain / "2 Faces") | Frames the main video; 2 Faces fits two speakers; slider for focus. | All | — | https://care.submagic.co/en/article/how-to-change-the-layout-of-my-video-in-submagic-jnivkb/ |
| "Brand Kit" logos & assets | Store logos, colors, backgrounds and overlays per brand; multiple kits. | Pro (brand kit), Business (logos & brand assets) | — | https://care.submagic.co/en/article/how-to-use-brand-kit-in-submagic-16031pe/ |
| Branded "Intros & Outros" | Auto-add a branded opening and ending to every video. | — | — | changelog 2025-12-23 |
| "AI Eye Contact" | Redirects gaze so the speaker looks at the lens. | Pro, Business | — | https://www.submagic.co/features/ai-eye-contact |

### Avatars / voices

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "AI Actors Studio" | Type a script, pick an avatar and voice, generate a lip-synced presenter clip that lands in the editor. | Pro, Business | 120+ avatars; script ≤720 chars; clips <2 min; ~3-4 credits; free preview | https://www.submagic.co/features/ai-avatar-video-generator |
| Avatar filters / poses | Filter by gender; poses standing, sitting, office, casual, outdoor. | Pro, Business | — | same |
| AI voice library | Browse voices by accent, tone, energy; pair any voice with any avatar. | Pro, Business | — | same |
| Multilingual avatars | Native-accent speech in English, Spanish, French, German, Portuguese and more. | Pro, Business | — | same |
| "AI avatar of yourself" (face + voice clone) | Clone your own face and voice into an avatar. | Waitlist ("claim your slot") | "Avatar ready in 5 hours" | https://www.submagic.co/ai-avatars |
| Voice translation | Help center says translation covers captions and voice. Translator page says it keeps original audio (no voice clone). | — | Conflicting sources | https://care.submagic.co/en/article/how-to-translate-videos-in-submagic-17w8klp/ , /features/ai-video-translator |

### Captions

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "AI Auto Captions" | Transcribes speech and burns in animated word-synced captions. | All | Claimed 98-99% accuracy; per-video accuracy % shown | https://www.submagic.co/ai-caption |
| Caption templates / "Themes" | Preset caption styles (font, animation, colors, emojis, layout). | Starter Standard; Pro/Business Premium | "35+" / "28" / 42 names via API | https://care.submagic.co/en/article/what-are-themes-and-themes-categories-1pv8wvz/ |
| Theme categories | Filter themes: All, Premium, New, Speakers, Emoji, Trend, Custom. | Premium = Pro/Business | — | same |
| "Custom Templates" (custom theme) | Edit a theme (shadow, stroke, words per line, font, colors, position) and save it. | Pro (3), Business (5/10/unlimited per page) | — | https://care.submagic.co/en/article/how-to-create-custom-template-in-submagic-v6g09s/ |
| "Custom Fonts" | Upload your own font into a theme. | Pro, Business | .ttf/.otf only | https://care.submagic.co/en/article/how-to-upload-your-own-fonts-in-submagic-1wqj3tk/ |
| Custom caption animations | Choose animation styles for captions; customize word and emoji animations. | — | — | changelog 2026-01-27 |
| Word highlighting | Color specific words (3 theme highlight colors or pick a color). | All (theme-dependent) | Not all themes support it | https://care.submagic.co/en/article/how-to-apply-highlighting-colors-to-your-words-16ttppq/ |
| "Emphasis captions" | Animated emphasis on key words/phrases. | — | — | https://care.submagic.co/en/article/how-to-do-emphasis-captions-1p5w99b/ |
| Emojis (auto + manual) | Themes add animated emojis; add/search emoji per line; remove all emojis in one click. | All | Only some themes enable emojis by default | https://care.submagic.co/en/article/how-to-add-emojis-in-submagic-rczgrp/ |
| Caption position | Move all captions (Position Y) or one line. API also exposes X position. | All | App: vertical only (help center); API X 0-100 | https://care.submagic.co/en/article/how-to-move-the-position-of-captions-1j14ohm/ |
| Caption size | Size slider for all, or Small/Medium/Large per line. | All | — | https://care.submagic.co/en/article/how-to-change-the-size-of-captions-ir6l4c/ |
| Font colors | Change caption text colors. | All | — | care "how to change the font colors" |
| Line tools | Break line, merge lines, add/remove words, add sound to a word. | All | — | care highlighting article |
| "Multirow Editing" | Select many caption lines; bulk resize, reposition, hide/show, delete, reset. | All | — | changelog 2026-04-16 |
| Hide / remove all captions | One button removes or hides all captions (API: `disableCaptions`). | All | — | care articles; API create-project |
| "Custom words dictionary" / "Smart dictionary" / "Custom vocabulary" | Teach the transcriber brand names and jargon. | Business (pricing); API all | API: 100 items/request, 50 chars each, keeps last 1,000 | /pricing , API create-project |
| "AI Translate captions" / "AI subtitle translator" | Translate captions into another language in one click; auto-detects source language. | All (per pricing cards) | "100+" languages | https://www.submagic.co/features/ai-video-translator |
| Caption language switch | Change transcription language or set a default caption language. | All | — | care articles |
| Keyboard shortcut menu | Click a word to open a command tab of editing shortcuts. | All | — | https://care.submagic.co/en/article/how-to-use-shortcuts-in-submagic-1l02r9v/ |
| Safe-zone placement | Captions placed so platform UI does not cover them. | All | — | https://www.submagic.co/ai-caption |

### Editing

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Text-based editing / "Text-based trimming" | Delete words in the transcript to cut the video. | All | — | https://www.submagic.co/features/trim-video |
| Timeline editing mode / "Precision Timeline Trimmer" | Switch to a timeline to trim segments precisely. | All | — | same |
| "Smart Trim" / "AI Remove silences" ("Auto-Cut") | Removes dead air at Natural / Fast / Extra Fast pace. | Pro, Business | API pace: natural ≥0.6 s, fast 0.2-0.6 s, extra-fast 0.1-0.2 s | https://www.submagic.co/features/ai-silence-remover |
| "AI Remove bad takes" | Detects and drops bad takes. | Pro, Business | ~1-2 min processing | /pricing ; API update-project |
| "AI Filler words" | Removes filler words. | Pro, Business | — | /pricing |
| "Magic Zoom" / "Auto-Zoom" | Adds zooms at key transcript moments; adjust or add manually. | Pro, Business | 4 styles on one page (smooth, crash, expo, linear), "6" on another; named effects incl. Zoom Fast, Crash Zoom Out 2, Fast Snap, Steady Hold | https://www.submagic.co/features/auto-zooms |
| "Transitions" / "Magic Transitions" | AI adds transitions between B-rolls; revert all in one click. | All | 12 styles (6 zoom + 6 B-roll) | https://www.submagic.co/features/transition-editor |
| Aspect ratio switch | Re-crop to 9:16, 4:5, 1:1, 16:9 or original; reposition in frame. | All | — | https://care.submagic.co/en/article/how-to-change-video-aspect-ratios-in-submagic-ogvtvb/ |
| Edit transcript before render | Create without auto-render, fix words, then export (API `autoRender:false`). | API | — | https://docs.submagic.co/guides/edit-transcript-before-rendering |

### Audio

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "Background Music" | Add music from a library (filter by mood/genre) or upload your own; volume slider; fade. | All | API: volume 1-100, start offset, fade on by default | https://www.submagic.co/features/add-background-music-to-video |
| "Trendy Music" | In-editor tab of trending tracks (IDs usable in the API). | All | — | API create-project |
| "Sound Effects" | Attach SFX to caption lines or B-roll; custom audio upload; volume. | All | 10 preset SFX | https://www.submagic.co/features/add-sound-effects-to-video |
| "AI Clean audio" | Removes background noise and echo. | Pro, Business | — | https://care.submagic.co/en/article/how-to-add-ai-clean-audio-to-your-videos-in-submagic-yot8xl/ |

### Effects / templates

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| AI edit templates | Style packs for Auto Edit (Kelly, Karl, Ella). | All | 3 | care AI Auto Edit article |
| Hook title templates | Styles for the opening hook. | Pro, Business | 13 | https://docs.submagic.co/api-reference/hook-title-templates |

Caption template names returned by `GET /v1/templates` (42): Matt, Jess, Jack, Nick, Laura, Kelly 2, Caleb, Kendrick, Lewis, Doug, Carlos, Luke, Leila, Mark, Sara (default), Daniel, Dan 2, Hormozi 4, Dan, Devin, Tayo, Ella, Tracy, Hormozi 1, Hormozi 2, Hormozi 3, Hormozi 5, Jason, William, Leon, Ali, Beast, Maya, Karl, Iman, Umi, David, Noah, Gstaad, Malta, Nema, seth. Help center also names "Joseph".

Hook title templates (13): tiktok (default), laura, steph, kevin, kelly, mark, logan, enrico, mike, devin, hormozi, masi, ali.

### Output formats / quality

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Export resolution | Render final video. | Starter 1080p; Pro 1080p/2K; Business 1080p/4K | 720p-4K range on feature pages | /pricing |
| Export frame rate | — | 30 fps (Starter/Pro); 60 fps Business | API fps 1-60, width/height 100-4000 | /pricing , API export-project |
| No watermark | Paid exports carry no watermark. | All paid | Free trial watermarked | /pricing |
| "Export only subtitles" | Render captions alone on green or blue screen for compositing. | All | — | https://care.submagic.co/en/article/how-to-export-only-subtitles-in-submagic-yb02cn/ |
| Subtitle file download | Download captions as SRT (VTT and TXT also named). | All | — | https://www.submagic.co/auto-subtitle-generator |
| Transcript / "Video to Text" | Get the transcript, copy to clipboard or export SRT. | All | — | https://www.submagic.co/video-to-text |

### Publishing / scheduling

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "Publish to social media" | Post from the editor to TikTok, Instagram (Reels/Stories), YouTube (Shorts), X, Facebook, LinkedIn. | Pro, Business (Free: 1 post) | Scheduler page still marks LinkedIn/Facebook/X "coming soon"; changelog 2026-06-08 says all 6 live | https://www.submagic.co/social-media-scheduler , changelog |
| Scheduling | Pick date/time per post. | Pro, Business | Not on free post | https://www.submagic.co/free-social-media-scheduler |
| AI post details per platform | AI pre-fills platform-specific captions, descriptions, first comments. | Pro, Business | — | /social-media-scheduler |
| Live post preview | Platform-specific mockup before publishing. | Pro, Business | — | same |
| Multiple accounts ("publishing profiles") | Connect several accounts per platform. | Pro 1, Business 3 per platform | — | /pricing |
| Platform-specific schedulers | TikTok, Instagram post, Reels, Stories, YouTube Shorts, LinkedIn, Facebook, X/Twitter scheduler pages. | — | — | /tiktok-post-scheduler etc. (sitemap) |

### Analytics

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "Publish & analytics for social" | One dashboard for views, engagement and follower growth across connected accounts. | Pro, Business | — | /pricing , changelog 2026-06-08 |
| Per-profile stats | Same metrics per brand profile with prior-period comparison and daily series. | API / app | — | https://docs.submagic.co/api-reference/profile-stats |

### API / integrations

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "Video Editing API" | REST API for captions, B-roll, zooms, music, silence removal, Magic Clips, publishing. | All (minutes per plan) | 10/10/100 min per mo + packs | https://www.submagic.co/api |
| Webhooks | POST to your URL when processing/export finishes. | API | HTTPS | API docs |
| "MCP Server" | Drive Submagic from Claude, Claude Code, Cursor, Windsurf via `https://api.submagic.co/mcp`. | API key | Same credits and limits as REST | https://docs.submagic.co/mcp-server |
| "Zapier" | No-code triggers for captions, clipping, publishing. | API | — | https://www.submagic.co/integrations |
| "Make" | No-code scenarios. | API | — | same |
| "n8n" | Technical-team workflows. | API | — | same |
| "Google Drive" | Drop a video in a folder, get the edited video back in Drive. | API | — | same |
| "Gumloop" | Sync brand assets/kits into Submagic. | API | — | same |

#### API endpoints and capabilities

- Base: `https://api.submagic.co`. Auth: header `x-api-key: sk-<64 hex>` (MCP uses `Authorization: Bearer`). Key made in Account → API tab; shown once.
- Rate limits (docs): languages/templates 1000/h; project retrieval 500/h; create/upload 500/h; export 50/h. The per-endpoint table on the same page says lower: GET project 100/h, POST projects 30/h, POST upload 30/h. Headers `X-RateLimit-Limit/Remaining/Reset`; 429 with `retryAfter`. Higher limits by request to support.
- API pricing: 1 credit = up to 1 min of video, rounded up; plan minutes plus credit packs (table above). AI B-roll = 3 AI credits/item. Magic Clips = 1 Magic Clips credit/project.

| Method + path | Purpose |
|---|---|
| GET /health | API health status |
| GET /v1/languages | Supported transcription languages |
| GET /v1/templates | Caption template names |
| GET /v1/hook-title/templates | Hook title template names |
| GET /v1/user-media | List media library (filter VIDEO/AUDIO/IMAGE, cursor paging) |
| POST /v1/user-media | Add media to library from URL |
| POST /v1/user-media/upload | Upload media file to library |
| POST /v1/projects | Create project from video URL (template or custom theme or preset or AI edit template, caption X/Y, hook title, dictionary, items: user-media or AI B-roll, magicZooms, magicBrolls %, removeSilencePace, removeBadTakes, cleanAudio, disableCaptions, autoRender, music, webhook) |
| POST /v1/projects/upload | Same, multipart file upload (2 GB, 2 h, MP4/MOV) |
| POST /v1/projects/magic-clips | Magic Clips from YouTube URL (min/max clip length, face tracking, template) |
| POST /v1/projects/magic-clips/upload | Magic Clips from file (10 GB, 120 min) |
| GET /v1/projects/{id} | Status, transcript words, download/preview URLs, AI description, virality scores |
| PUT /v1/projects/{id} | Edit words, silence pace, bad takes, captions on/off, position, hook, music, B-roll items |
| POST /v1/projects/{id}/export | Render with fps/width/height, webhook |
| POST /v1/projects/{id}/publish | Publish now or schedule (ISO time) to YouTube, TikTok, Instagram reel/story, X, Facebook, LinkedIn with per-platform fields (e.g. TikTok privacy, duet/stitch, branded-content, AI-generated flag; YouTube tags, pinned comment) |
| GET /v1/projects/published | List published posts with status and analytics (filter platform/profile/date; sort by date/views/engagement) |
| GET /v1/projects/published/{id} | One publication with per-platform posts and totals |
| GET /v1/publishing/stats | Aggregate views/engagement/followers with prior-period comparison and time series |
| GET /v1/publishing/stats/profiles/{profileId} | Same, per profile |
| GET /v1/presets | List saved presets |
| GET /v1/presets/{id} | Get a preset |
| PUT /v1/presets/{id} | Update a preset |

### Collaboration / brand

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Team workspace | Invite members to share projects, subscription and templates; review/edit together. | Per member pricing | Legacy table: Starter 1 user, Pro 3, Business unlimited | https://care.submagic.co/en/article/how-to-add-another-person-to-your-account-in-submagic-jdw51j/ |
| "Brand Kit" | Reusable fonts, colors, caption styles, logos per brand/client. | Pro, Business | Multiple kits | care Brand Kit article |
| "Advanced Security and SSO" | Enterprise security and single sign-on. | Custom | — | /pricing |
| Dedicated customer success | Named success contact. | Custom | — | /pricing |
| "Priority support & rendering" | Faster support and render queue. | Business | — | /pricing |

### Billing / plans

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Monthly / annual billing | Toggle; annual up to 41% off. | All | — | /pricing |
| Self-serve plan add-ons | Buy extra videos, AI credits, API minutes in Account → Usage. | Paid | — | changelog 2025-11-18 |
| Magic Clips add-on | Separate subscription for clipping. | Add-on | $19/mo, 10 uploads (help center) | care pricing article |
| "Affiliates" program | 30% recurring lifetime commission on referrals. | Public | — | https://www.submagic.co/affiliate |

### Languages

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Multilingual transcription | Captions in many languages. | All | Claims vary: 123 (home, captions page), "100+" (API docs), "48+" (most feature pages, help center). /languages-supported lists 49 by name; help center adds 52 "nano" languages (incl. US/AU/UK English variants). | /languages-supported , https://care.submagic.co/en/article/new-52-languages-support-1qo3r75/ |

Languages listed on /languages-supported (49): English, French, Arabic, Bashkir, Basque, Belarusian, Bulgarian, Cantonese, Catalan, Croatian, Czech, Danish, Dutch, Esperanto, Estonian, Finnish, Galician, German, Greek, Hindi, Hungarian, Interlingua, Italian, Indonesian, Japanese, Korean, Latvian, Lithuanian, Malay, Mandarin, Marathi, Mongolian, Norwegian, Persian, Polish, Portuguese, Romanian, Russian, Slovakian, Slovenian, Spanish, Swedish, Tamil, Thai, Turkish, Uyghur, Ukrainian, Vietnamese, Welsh. (Hebrew appears in the footer list.) Site UI itself is localized into 19 locales (ar, bg, cs, da, de, el, es, fr, hi, hu, it, ja, nl, pl, pt, pt-br, ro, sk + en).

### Other / free tools

Free, no-signup web tools hosted on submagic.co (61 `/tools/*` URLs in sitemap; all returned HTTP 200). Video tools run in the browser with no upload. Names below are their page names; descriptions are mine.

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| AI Video Idea Generator | 10 video ideas for a niche | Free | — | /tools/ai-video-idea-generator |
| TikTok Caption Generator | 5 TikTok captions from a topic | Free | — | /tools/tiktok-caption-generator |
| TikTok Hashtag Generator | 25 hashtags from a topic | Free | — | /tools/tiktok-hashtag-generator |
| Video Hook Generator | 5 opening hooks | Free | — | /tools/video-hook-generator |
| Video Script Generator | Script with hook, body, outro | Free | — | /tools/video-script-generator |
| YouTube Title Generator | Title ideas | Free | — | /tools/youtube-title-generator |
| Instagram Caption Generator | Instagram captions | Free | — | /tools/instagram-caption-generator |
| Instagram Hashtag Generator | 25 hashtags | Free | — | /tools/instagram-hashtag-generator |
| Instagram Username Generator | 10 handle ideas | Free | — | /tools/instagram-username-generator |
| TikTok Username Generator | Handle ideas | Free | — | /tools/tiktok-username-generator |
| YouTube Username Generator | 10 channel names/handles | Free | — | /tools/youtube-username-generator |
| YouTube Hashtag Generator | 15 hashtags | Free | — | /tools/youtube-hashtag-generator |
| YouTube Description Generator | Description from a topic | Free | — | /tools/youtube-description-generator |
| YouTube Tag Generator | 15 SEO tags | Free | — | /tools/youtube-tag-generator |
| YouTube Tag Extractor | Pull public tags/stats from a video URL | Free | — | /tools/youtube-tag-extractor |
| Instagram Bio Generator | 5 bios within 150 chars | Free | — | /tools/instagram-bio-generator |
| TikTok Bio Generator | 5 bios | Free | — | /tools/tiktok-bio-generator |
| LinkedIn Caption Generator | 5 hook-first captions with char count | Free | — | /tools/linkedin-caption-generator |
| Podcast Title Generator | 5 episode titles | Free | — | /tools/podcast-title-generator |
| Call-to-Action Generator | 10 CTAs | Free | — | /tools/call-to-action-generator |
| Coaching Video Script Generator | 3 coaching scripts | Free | — | /tools/coaching-video-script-generator |
| Real Estate Video Script Generator | 3 property tour scripts | Free | — | /tools/real-estate-video-script-generator |
| Testimonial Video Script Generator | 3 testimonial scripts (30-90 s) | Free | — | /tools/testimonial-video-script-generator |
| Fitness Content Ideas Generator | 10 fitness ideas | Free | — | /tools/fitness-content-ideas-generator |
| YouTube Transcript Generator | Transcript of a YouTube video | Free | — | /tools/youtube-transcript-generator |
| TikTok Transcript Generator | Transcript of a TikTok | Free | — | /tools/tiktok-transcript-generator |
| TikTok Video Downloader | Download without watermark | Free | — | /tools/tiktok-video-downloader |
| Instagram Reels Downloader | Download Reels | Free | — | /tools/instagram-reels-downloader |
| Instagram Reels Thumbnail Downloader | Download Reel thumbnails | Free | — | /tools/instagram-reels-thumbnail-downloader |
| YouTube Thumbnail Downloader | Download thumbnails | Free | — | /tools/youtube-thumbnail-downloader |
| YouTube to MP3 | Audio from YouTube | Free | — | /tools/youtube-to-mp3-converter |
| YouTube Video Downloader | Listed on /tools index; no URL in sitemap | Free | — | /tools |
| LinkedIn Video Downloader | Download LinkedIn videos | Free | — | /tools/linkedin-video-downloader |
| Pinterest Video Downloader | Download Pinterest videos | Free | — | /tools/pinterest-video-downloader |
| Reddit Video Downloader | Download Reddit videos | Free | — | /tools/reddit-video-downloader |
| Facebook Video Downloader | Download Facebook videos | Free | — | /tools/facebook-video-downloader |
| Twitter Video Downloader | Download X/Twitter videos | Free | — | /tools/twitter-video-downloader |
| SRT to TXT Converter | Strip SRT to text | Free | Browser-only | /tools/srt-to-txt-converter |
| SRT to VTT Converter | SRT → WebVTT | Free | Browser-only | /tools/srt-to-vtt-converter |
| VTT to SRT Converter | WebVTT → SRT | Free | Browser-only | /tools/vtt-to-srt-converter |
| TXT to SRT Converter | Text → timed SRT (estimated timing) | Free | Browser-only | /tools/txt-to-srt-converter |
| Video Converter | To MP4/WebM/MOV/MKV with quality/fps | Free | Browser-only | /tools/video-converter |
| MOV to MP4 | Convert | Free | Browser-only | /tools/mov-to-mp4 |
| MKV to MP4 | Convert | Free | Browser-only | /tools/mkv-to-mp4 |
| WebM to MP4 | Convert | Free | Browser-only | /tools/webm-to-mp4 |
| GIF to MP4 | Convert | Free | Browser-only | /tools/gif-to-mp4 |
| Video to GIF | Convert clip to GIF | Free | Browser-only | /tools/video-to-gif |
| Video to MP3 | Extract audio (also WAV/AAC/FLAC/OGG) | Free | Browser-only | /tools/video-to-mp3 |
| Compress Video | Hit a target MB size | Free | Browser-only | /tools/compress-video |
| Trim Video | Keep one segment (lossless on keyframe) | Free | Browser-only | /tools/trim-video |
| Crop Video | Crop to 1:1, 9:16, 4:5 or custom | Free | Browser-only | /tools/crop-video |
| Resize Video | Scale to 1080p/720p/480p | Free | Browser-only | /tools/resize-video |
| Rotate Video | Rotate 90/180/270, flip, mirror | Free | Browser-only | /tools/rotate-video |
| Reverse Video | Play backwards (silent WebM) | Free | Browser-only | /tools/reverse-video |
| Change Video Speed | 0.5x-4x (silent WebM) | Free | Browser-only | /tools/change-video-speed |
| Loop Video | Repeat clip (WebM) | Free | Browser-only | /tools/loop-video |
| Merge Videos | Join clips in order | Free | Browser-only | /tools/merge-videos |
| Side-by-Side Video | Two videos in one frame | Free | Browser-only | /tools/side-by-side-video |
| Add Music to Video | Replace or mix an audio track | Free | Browser-only | /tools/add-music-to-video |
| Photo to Video | Still image held 3/5/10 s | Free | Browser-only | /tools/photo-to-video |
| Extract Frame | Save a frame as PNG/JPEG | Free | Browser-only | /tools/extract-frame-from-video |
| "ThumbMagic" (sister product, "Create Thumbnails" in footer) | AI YouTube/Shorts thumbnail maker: Text Generator, Thumbnail Editor, Video to Thumbnail, Expression Changer; AI picks best frame. | Separate pricing | — | https://www.thumbmagic.co/ , care ThumbMagic article |

Non-feature pages also present (not counted): merch store (/merch, /product/*), 70+ competitor "alternative(s)/vs/apps" SEO pages, ~22 industry /solutions pages, ~22 /use-cases pages, ~44 per-language subtitle pages, case studies, creator pages. Note: /apps/submagic still says "AI Avatars: No" and "AI Lip Sync: No", which conflicts with AI Actors Studio.

## Pages that failed to load

| URL | Result |
|---|---|
| https://help.submagic.co/ | No response (curl code 000; host does not resolve). Real help center is care.submagic.co. |
| https://www.submagic.co/changelog | 404 (changelog lives at submagic.canny.io) |
| https://www.submagic.co/enterprise | 404 |
| https://www.submagic.co/templates | 404 |
| https://www.submagic.co/features | 404 |
| https://www.submagic.co/thumbmagic | 404 |
| https://www.submagic.co/tools/video-toolkit | 200 but empty shell (no H1, no tool content) |
| https://submagic.canny.io/changelog (older entries) | Only the 10 newest entries (2025-11-18 → 2026-06-08) load; "Load More" is client-side and `?page=N` / RSS return the same 10. Older entries (e.g. /changelog/52-new-languages-added) not read. |

## Count

Total distinct features listed: **166** (counted by script over the table rows). That is 104 product/API features in the area tables plus 62 rows in "Other / free tools": 60 free tools that have pages, 1 tool listed with no page (YouTube Video Downloader) and ThumbMagic. The empty /tools/video-toolkit page is not counted. The 22 API endpoints, 42 caption template names, 13 hook template names and the language list are listed on their own and are not counted as features.

Per area: input 7 · script/AI 12 · visuals/B-roll 12 · avatars/voices 6 · captions 20 · editing 9 · audio 4 · effects/templates 2 · output 6 · publishing 6 · analytics 2 · API/integrations 8 · collaboration/brand 5 · billing 4 · languages 1 · other/free tools 62.
