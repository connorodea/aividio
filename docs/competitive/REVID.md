# Revid.ai — feature inventory

- Fetched: 2026-10-24 (plain HTTP GET with a browser User-Agent; no login, no sign-up, nothing behind auth).
- Base URL for every relative path below: `https://www.revid.ai`.
- Sources (every URL fetched):
  - Site pages: `/`, `/pricing`, `/features`, `/features/video-creation`, `/features/ai-video-editing`, `/features/automate-video-creation`, `/features/social-media-publishing`, `/features/repurpose-viral-videos`, `/features/ai-series-maker`, `/auto-mode`, `/tools`, `/site-map`, `/make` (also reached via `/templates`), `/effects`, `/skills`, `/mcp`, `/docs`, `/affiliates`, `/affiliate`, `/faq`, `/about`, `/search`, `/staff-picks`, `/category`, `/claude-motion-graphics`, `/reviews`, `/university`, `/vs`, `/ai-music-video-maker`, `/popvid-ai-alternative`, `/loremotion-ai-alternative`, `/robots.txt`, `/sitemap.xml`.
  - Free web-tool pages: `/ai-script-generator`, `/tiktok-script-generator`, `/youtube-short-script-generator`, `/caption-generator/instagram-caption-generator`, `/caption-generator/tiktok-caption-generator`, `/caption-generator/youtube-description-generator`, `/caption-generator/youtube-title-generator`, `/video-prompt-generator`, `/video-to-prompt`, `/music-video-shot-planner`, `/tiktok-safe-zone`, `/instagram-reels-safe-zone`, `/youtube-shorts-safe-zone`, `/tiktok-account-search`, `/tiktok-audit`, `/tiktok-hooks`, `/tiktok-video-finder`, `/tiktok-viral-trends-today`, `/tiktok-trending-hashtags`, `/tiktok-worth`, `/most-viewed-tiktok-videos`, `/viral-instagram-videos`, `/viral-rankings`, `/viral-tiktok-songs`, `/viral-tiktok-videos`, `/ugc-statistics`, `/short-form-video-statistics`, `/youtube-shorts-statistics`.
  - LLM / docs files: `/llms.txt`, `/faq-for-llms.md`, `/ai-instructions`, `/ai-instructions.md`, `/llm/what-is-revid-ai.md`, `/llm/revid-ai-features.md`, `/llm/revid-ai-tools-directory.md`, `/llm/revid-ai-pricing-plans.md`, `/llm/revid-ai-credit-costs.md`, `/llm/how-to-create-a-video-with-revid-ai.md`, `/llm/revid-ai-media-types-and-models.md`, `/llm/revid-ai-voices-and-languages.md`, `/llm/revid-ai-captions-guide.md`, `/llm/revid-ai-music-and-audio.md`, `/llm/revid-ai-avatars-and-podcasts.md`, `/llm/revid-ai-video-editor-guide.md`, `/llm/revid-ai-publishing-and-automation.md`, `/llm/revid-ai-api-guide.md`, `/llm/api/endpoints.md`, `/llm/api/script-to-video.md`, `/llm/revid-ai-mcp-server.md`, `/llm/revid-ai-cli.md`, `/llm/revid-ai-for-ai-agents.md`, `/llm/is-revid-ai-legit-and-safe.md`, `/postman/revid-public-v3-render.openapi.json`.
  - Tool pages (title + meta description read for each of the 56 tools that are live on `/tools` but missing from the LLM directory, plus `/tools/sora2-video-generator`): see the "Named tools" tables; every `/tools/*` slug listed there came from `/tools`, `/site-map`, or the LLM directory.
- Not used: blog posts (none announce a feature beyond what the docs cover), competitor `/llm/revid-ai-vs-*.md` pages, language mirrors (`/de`, `/es`, `/fr`, `/hi`, `/it`, `/ja`, `/nl`, `/pl`, `/pt`, `/ru`).

**Summary.** Revid (Paris, ex-Typeframes, renamed April 2024) is a browser app that makes short-form vertical video from a script, prompt, link, song, or reference video. It adds AI visuals, voice, captions, and music, then publishes to TikTok/Instagram/YouTube. It sets itself apart with a searchable library of ~2.77M viral posts for "remix" ideas, plus an agent-first API, MCP server, and CLI on every paid plan.

## Pricing

Note: the live `/pricing` cards and the pricing FAQ on the same page disagree. The cards show **Hobby $39**, **Growth $99 struck through, now $39** ("discount locked in forever"), and **Ultra $199**. The FAQ JSON-LD on the same page, `/ai-instructions`, and `/llm/revid-ai-pricing-plans.md` give Growth $39, Elite $89, and Ultra $199. Elite is not shown as a card; the FAQ calls it an upgrade "subscribers can also move to". Annual prices come from the FAQ text only. The Annual toggle is client-side JS and was not rendered.

| Plan | Monthly | Annual (per month, billed yearly) | Key limits | Source |
|---|---|---|---|---|
| Free (sign-up) | $0 | — | No card needed. Free trial credits (amount not stated). Viral video search allowed (20 searches/day). Free in-browser utilities. No regular creation. | `/pricing` FAQ, `/llm/api/endpoints.md` |
| Hobby | $39 | not shown | Card lists only: create from text or links, 3M+ viral videos to remix, editable short-form videos, "for occasional, hands-on creation". No credit count on the card. Not mentioned in the FAQ or LLM docs. | `/pricing` |
| Growth | $39 (card shows $99 struck through) | $32 | 2,000 credits/mo. Publish to TikTok/IG/YouTube with post stats + one-click remix. Watch 5 channels. Seedance 2.5 and more, up to 4K. 100+ tools. Avatars/face swap/podcasts. 70+ voice languages. 3 Auto-Mode workers. Full API/MCP/CLI. Viral search 500/day. Series Maker. No voice cloning. | `/pricing`, `/ai-instructions`, `/llm/revid-ai-pricing-plans.md` |
| Elite | $89 | $74 | 5,000 credits/mo. Voice creation + cloning. 5 Auto-Mode workers. 20 watched channels. Viral search 2,000/day. | `/pricing` FAQ, `/ai-instructions` |
| Ultra | $199 | $166 | 12,000 credits/mo. 10 Auto-Mode workers. Voice creation/cloning. 50 watched channels. Credit slider: 30k $459, 50k $749, 100k $1,459, 200k $2,799 per month. | `/pricing` |
| Enterprise | not priced | — | Named only as a rate tier for viral search (10,000/day). No `/enterprise` page (404). | `/llm/api/endpoints.md` |

Not stated anywhere on public pages: max video length per plan, resolution limit per plan (4K is listed in Growth), watermark rules per plan (watermark is a user toggle), seat counts (shared team workspaces with shared credits exist, no seat limit given), avatar count limits. API max `targetDuration` is 1,800 s (30 min) on all plans.

**Credit booster packs (one-time, never expire):** 1k $49 · 4k $99 · 10k $199 · 100k $1,900. Plan credits reset each renewal and do not roll over. Packs can also be bought by API (`buy-credit-pack`, auto top-up). Source: `/pricing`, `/llm/revid-ai-pricing-plans.md`.

**Credit costs per action** (`/llm/revid-ai-credit-costs.md`, `/docs`):

| Action | Credits |
|---|---|
| Any API render (base fee) | 10 + generation costs (`/docs`) |
| AI video, per 5 s (billed pro rata per second) | Low 15 · Low image-to-video 40 · Pro 50 · Ultra (Seedance 2.5 / MiniMax H3 720p) 100 · Seedance 2.5 1080p 250 · Seedance 2.0 1080p 250 · Seedance 4K 500 · MiniMax H3 768p 100 · MiniMax H3 2K 250 · Veo 3 100 |
| Motion graphics, per second (15 s minimum) | Low 2 · Pro 3 · Ultra 5 |
| AI image | Low 1 · Pro 4 · Ultra 16 · AI image edit 8 · style transfer 4 |
| Voice | 10 per 500 chars |
| Talking avatar, per 500 chars | Low 80 · Pro 100 · Ultra 200 · remove background +20 |
| Face swap / motion transfer, per started 5 s | Pro 50 · Ultra 100 |
| Music | AI music 20 per generation (editor: 20 per started minute) · library 199 tracks free · lyrics 16 · sound effect 1 each |
| Audio | Voice commentary on silent video 10/min · HQ transcription 10/min |
| Other | Auto-reframe 10 · 4K export 10 · AI upscaling 5/s · character (LoRA) training 200 · preset training 200 |
| Series Maker | 16 per reference image + scene clips at Low/Pro/Ultra rates; run budget `maxCredits` default 2,500 |
| Viral search, publishing, uploads, cost estimate | 0 |

**Affiliate program:** 20% of every payment for life. 30-day hold, then paid monthly through Wise (or bank) once the balance reaches $100. 60-day cookie. Up to 2 personal codes, each 20% off a new customer's first month. Source: `/affiliates`.

## Features

Plan column key: **All paid** = every paid plan (trial credits let free sign-ups try it). **Free** = no plan needed. **Elite+** = Elite or Ultra.

### 1. Input types / creation workflows

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "Short Video Generator" / "Script to Video" (`script-to-video`, alias `voiceover-to-video`) | Turns your exact script into a narrated video with visuals | All paid | Up to 1,800 s via API | `/llm/revid-ai-features.md`, `/llm/revid-ai-api-guide.md` |
| "Prompt to Video" | AI writes the script from a description and builds the whole video | All paid | — | `/tools/prompt-to-video` |
| "Article to Video" | Summarizes a web article/post URL into a narrated video | All paid | — | `/tools/article-to-video` |
| URL import (YouTube, TikTok, X, LinkedIn, Reddit, Spotify, Suno, SoundCloud, articles) | Pulls the content of a pasted link into the script box | All paid | — | `/llm/how-to-create-a-video-with-revid-ai.md` |
| Summarization control ("Summarize" / "Summarize if long" / "Keep as is") | Chooses whether imported text is condensed | All paid | "if long" = above 500 chars | same |
| "YouTube Long to Shorts" (`video-to-clips`) | Cuts a long YouTube video into short captioned clips, auto-reframed | All paid | Auto-reframe 10 credits | `/llm/revid-ai-api-guide.md` |
| "Audio to Video" | Puts matched visuals over a podcast/interview audio; can pick N best highlights or use the whole audio | All paid | — | `/llm/revid-ai-music-and-audio.md` |
| "Music to Video" | Makes a music video from a song link or file, synced to beats or lyrics | All paid | — | `/llm/revid-ai-music-and-audio.md` |
| "AI Lyrics Video Generator" (`lyrics-to-video`) | Generates the song (music + optional lyrics) and its video | All paid | Lyrics 10–5,000 chars; description 10–500 chars | same |
| "AI Song Ad Generator" (`song-ad`) | Makes a singing product ad: original jingle, performer, product B-roll, end card | All paid | — | `/tools/ai-song-ad-generator`, API guide |
| "AI Talking Avatar" (`avatar-to-video`) | Presenter video from a script and an avatar image/video | All paid | Priced per 500 chars | `/llm/revid-ai-avatars-and-podcasts.md` |
| "Video Podcast Generator" | Multi-speaker conversation video, one avatar + voice per `[Name]` tag | All paid | — | same |
| "Static Background" (`static-background-video`) | Narration over a static or gameplay background | All paid | — | `/features/video-creation` |
| "Face Swap" / "Motion Transfer" (`motion-transfer`) | Swaps a face in an existing video from one reference photo; keeps motion; optional voice replace | All paid | Source up to ~2 min, single speaker suggested | same |
| "AI Character Swap" (`character-swap`) | Replaces every person in a clip with your people (one photo each), keeping moves and lip sync | All paid | Models: Wan 3.0 / Seedance 2.5 / MiniMax Recast | `/tools/character-swap`, `/llm/api/endpoints.md` |
| "Add Caption to Video" (`caption-video`) | Adds AI captions to an uploaded video | All paid | 100+ speech languages | `/llm/revid-ai-captions-guide.md` |
| "Ad Generator" (`ad-generator`) | Product ad from a description/URL/product image, optionally avatar-presented | All paid | — | `/tools/ai-ad-generator` |
| "Website Review Video" | Screen recording of a website narrated by a talking avatar | All paid | — | `/tools/create-website-review-video` |
| "Tweet / LinkedIn to Video", "Reddit Post to Video" | Converts a social post into a video | All paid | — | `/features/video-creation` |
| "PDF to Video" | Converts a PDF document into a narrated video | All paid | — | `/tools/pdf-to-video-converter` |
| "Media to Story" | Turns a set of your photos/clips into a narrated story | All paid | — | `/tools/create-story-from-video` |
| "Auto Edit Video" | Edits an uploaded talking video: key lines become motion graphics, camera punch-ins, captions | All paid | — | `/tools/auto-edit-video` |
| Reference video input ("Repurpose", `prefillMedias`) | Uses an existing video as structure/pacing reference for a new original one | All paid | — | `/` (home links), `/ai-instructions` |
| "Record" tab with "Teleprompter" | Record voice (and camera) in-browser with auto-scroll script; recording is transcribed into the script | All paid | — | `/llm/revid-ai-voices-and-languages.md` |
| Agent / chat-style creation | Chat agent builds a video from a request and takes follow-up edit requests | not stated | Mentioned only in a user post quoted on `/pricing` (no feature page) | `/pricing` |

### 2. Script / AI writing

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "Hooks, script generation, and rewrites" | AI writes and rewrites scripts with opening hooks | All paid | — | `/llm/revid-ai-pricing-plans.md` |
| Viral-grounded scripting | Before writing, retrieves transcripts of related TikToks (>10k likes) as style references | All paid | — | `/ai-instructions` |
| Reference analysis | Breaks a reference video down (cast, places, shots, transcript, music) and writes new words/visuals on that structure | All paid | — | `/ai-instructions` |
| "Story style" | Sets the script genre: General, Fun Facts, News, Educational, How To, Listicle, Motivational, Personal, Horror, Life Hack, Fantasy, Business, Philosophy | All paid | 13 styles | `/llm/how-to-create-a-video-with-revid-ai.md` |
| Script markup: line breaks, `[bracket]` visual notes, `<break time>` pauses | Controls scene splits, per-scene visual direction (not spoken), and timed pauses | All paid | — | same |
| "Specify a general mood" | One free-text mood applied to all visuals | All paid | — | `/llm/revid-ai-media-types-and-models.md` |
| AI dialogue generator (podcast) | Writes a multi-speaker conversation from topic, cast, and word count | All paid | — | `/llm/revid-ai-avatars-and-podcasts.md` |
| "Reuse the script" | Remix option that keeps the source's spoken words with new visuals | All paid | User must hold rights | `/ai-instructions` |
| AI news research ("AI News Video Generator") | Pulls the latest information on a topic into a news-style script | All paid | — | `/tools/ai-news-video-generator` |

### 3. Visuals / B-roll / models

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Media type "Stock videos" | Matches licensed stock footage to each scene | All paid | — | `/llm/revid-ai-media-types-and-models.md` |
| "Moving AI images" | AI stills with motion: none / soft / dynamic / depth | All paid | 1–16 credits/image | same |
| "AI video" | Fully generated clip per scene | All paid | 15–500 credits/5 s | same |
| "Motion graphics" | AI-directed animated graphics scenes; director tiers Sonnet 5.5 / Opus 5.5 / Opus 5.5 max effort | All paid | 15 s min per generation | same, `/tools/motion-graphics-generator` |
| Motion graphics categories | 12 looks: Auto, Minimal & type, Product demos, Immersive SaaS, Mixed media, Footage-led, Mascot, Editorial, Diagram, Illustrated, Data story, Maps | All paid | — | `/llm/api/endpoints.md` |
| Your own media ("custom") | Upload media; AI places it, or "use only provided", or map items in order | All paid | — | same |
| Static / gameplay backgrounds | Subway Surfers, Minecraft parkour, Temple Run, etc. behind narration | All paid | — | `/llm/revid-ai-tools-directory.md` |
| Scraped media | Uses images from the source web page, optionally mixed with stock | All paid | — | `/llm/revid-ai-media-types-and-models.md` |
| Video models | Seedance 2.5 / 2.0, MiniMax Hailuo H3, Wan 3.0, Google Veo 3, Low/Pro tiers. Model choice per scene. Sora 2 retired (requests run as Veo 3). | All paid | Up to native 4K | `/ai-instructions`, `/llm/api/endpoints.md` |
| Image models | Low/Pro/Ultra tiers (Flux, Seedream, GPT-Image, Recraft by tier) | All paid | — | `/llm/revid-ai-media-types-and-models.md` |
| "Continuous Mode" | One-shot continuous multi-shot clip generation | not stated | Named only in a founder post on `/pricing` | `/pricing` |
| Style presets | ~57 visual style slugs (e.g. Ghibli, Pixar, Anime, Lego, Minecraft, Claymation, GTA VI, Ukiyo-e, Whiteboard doodle) | All paid | — | `/llm/api/endpoints.md` |
| "Preset training" | Trains a custom visual preset | All paid | 200 credits | `/llm/revid-ai-credit-costs.md` |
| Consistent characters ("AI Characters", LoRA) | Train or describe a character once and reuse it across videos | All paid | 200 credits to train; 5–6 per video | `/llm/revid-ai-media-types-and-models.md` |
| "Style transfer" | Restyles your uploaded images into the chosen preset | All paid | 4 credits/image | same |
| "Turn images into videos" | Animates each uploaded image with AI motion | All paid | — | same |
| Media density / max items | Few / Medium / More clips, or a hard cap | All paid | ~1 clip per 4 s default | same |
| "Add stickers" | Adds stickers to the video | All paid | — | `/llm/how-to-create-a-video-with-revid-ai.md` |
| Standalone media generation (`generate-media`) | Makes single images or clips into the media library without a project | All paid | Waits 40 s, then async | `/llm/revid-ai-mcp-server.md` |
| "AI Image Edit" | Edits/restyles an existing image | All paid | 8 credits | credit costs doc |
| "Add B-Roll" (captioning flow) | Inserts relevant cutaways (split-screen or full-screen) into uploaded footage | All paid | — | `/llm/revid-ai-captions-guide.md` |
| "Place avatar in context" | Puts the avatar into generated scenes | All paid | — | API guide |

### 4. Avatars / voices

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Avatar sources: Custom / Fantasy / Celebrities / Misc | Upload your own image/video or pick a premade avatar type | All paid | — | `/llm/revid-ai-avatars-and-podcasts.md` |
| Avatar quality tiers | Standard / Good (Pro) / Ultra lip-sync quality | All paid | 80/100/200 per 500 chars | same |
| "Remove Avatar Background" | Overlays the presenter on B-roll (picture-in-picture look) | All paid | +20 per 500 chars | same |
| "Character Picker" | Assigns a voice and avatar per speaker | All paid | — | same |
| Voice library | 1,000+ voices (ElevenLabs, Google Gemini, MiniMax, 45 Qwen presets), filters by language/gender/age/use case/accent | All paid | — | `/ai-instructions`, `/llm/revid-ai-voices-and-languages.md` |
| Voice speed | 0.7x–1.2x in 0.05 steps (API accepts 0.5–2) | All paid | — | same |
| Voice stability | Stable / Balanced / Expressive | All paid | — | same |
| "Enhance audio" (`voice.enhanceAudio`) | Cleans up the voice track | All paid | — | API guide |
| "Voice Generation" (voice design) | Creates a new voice from a text description | Elite+ | — | voices doc |
| "Voice Clone" | Clones a voice from audio samples (API: from a public URL) | Elite+ | — | voices doc, MCP doc |
| "Optimize for Chinese" | Language optimization switch for Chinese content | All paid | — | voices doc |
| "Voice Changer" | Replaces the spoken voice in an uploaded video | All paid | — | `/tools/voice-changer` |
| "Singer Lip Sync" (beta) | Lip-syncs the singer in AI music videos | All paid | Needs lyrics sync + AI video | music doc |

### 5. Captions

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Caption presets | 31 named styles in the API (Basic, Revid, Karaoke, Hormozi, Ali, Wrap 1/2, Faceless, Elegant, Glass, Beat, Typewriter, Sing-Along, Behind Subject, Word by Word, Contextual, ...); docs elsewhere say 16 or 30 | All paid | — | `/llm/api/endpoints.md`, captions guide |
| Word-synced captions | On by default, timed word by word to the voice | All paid | — | captions guide |
| Caption position | Top / middle / bottom | All paid | — | same |
| Custom caption styling | Font, color, size, highlight colors | All paid | — | same |
| Auto captioning in 100+ languages | Transcribes uploaded video speech | All paid | — | same |
| "High-quality transcription" | Better transcription for hard audio, many speakers, technical terms | All paid | 10 credits/min | same |
| Caption auto-crop (`captions.autoCrop`) | Reframes landscape to vertical with the speaker kept in frame | All paid | — | same |
| SRT export / burn-in | Export captions as SRT or burn them in; 99% accuracy claimed | not stated | — | `/features/ai-video-editing` |
| Speaker identification | Labels speakers in the transcript | not stated | — | same |

### 6. Editing

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Timeline editor | Frames, Slide, Text, Media, Audio, Captions, Settings panels; preview; timeline with playhead | All paid | — | `/llm/revid-ai-video-editor-guide.md` |
| "Smart Transcript Editor" | Edit the video by editing text: delete a sentence to cut, move text to reorder | All paid | — | `/features/ai-video-editing` |
| Filler word removal | Removes um/uh/like and awkward pauses in one click | not stated | — | same |
| "Regenerate from prompt" | Re-creates one slide's media from a new shot description | All paid | — | editor guide |
| "Generate matching media" (batch) | Shift-select frames and generate visuals for all at once | All paid | — | same |
| Split tool | Divides a frame at the playhead | All paid | — | same |
| Retime text segments | Click a duration to change it | All paid | — | same |
| Slide settings | Background color/gradient, manual duration, delete slide | All paid | — | same |
| Ratio switcher | 9:16 / 16:9 / 1:1 in the editor | All paid | — | same |
| Safe-zone overlay | Shows what platform UI covers | All paid | — | same |
| Undo/redo history | Non-destructive editing | All paid | — | same |
| Drag-and-drop scenes, one-click visual replace, AI auto-adjust, brand colors/fonts applied | Media Editor controls named on the feature page | not stated | — | `/features/ai-video-editing` |
| "Smart Scene Detection" | Splits content into editable logical scenes | not stated | — | same |
| AI edit requests (chat) | Ask the AI to make further edits to a generated video | not stated | From a user post only | `/pricing` |
| Project management | Rename, duplicate, delete, list projects; "Videos" and "Exports" lists | All paid | — | API guide, editor guide |
| "Translate Video" | Translates an existing Revid project into another language | All paid | — | `/tools/translate-video` |
| Quick utilities | Add image/logo, add text, flip, rotate, resize (9:16/4:5/16:9/1:1), loop 2–10x, increase volume up to 4x | All paid | — | `/tools/*` (see Named tools) |
| "AI VFX Editor" | Adds AI visual effects to a video from a prompt | All paid | — | `/tools/ai-vfx-editor` |

### 7. Audio / music

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Music library | 115–199 tracks tagged by mood (counts differ between pages) | All paid | Free to use | credit costs doc, endpoints doc |
| Upload own audio | Use your own music file | All paid | — | music doc |
| AI music generation | Original instrumental from the script or a prompt (Low/Pro) | All paid | 20 credits | same |
| Music volume | low / normal / high or 0–100 | All paid | — | endpoints doc |
| Lyrics generation | Writes song lyrics from a description | All paid | 16 credits | same |
| Beat / lyric sync | Cuts visuals to beats or lyrics | All paid | — | same |
| "Add sound wave" | Waveform overlay that pulses to the music | All paid | — | same |
| "Add Sound Effects" (auto) | AI places sound effects at creation | All paid | 1 credit each | same |
| Predefined + AI sound effects | Whoosh, applause, bell, etc., or a custom SFX from a prompt | All paid | — | same |
| "Add audio to your media" | Generates ambient sound from the visuals | All paid | — | same |
| "Comment Silent Video" | Adds AI voice commentary to silent footage | All paid | 10 credits/min | `/tools/add-comments-to-video` |
| "Audio Enhancer" | Improves audio quality | All paid | — | `/tools/audio-enhancer` |
| Genre music generators | Lofi, Hip Hop, EDM, Phonk, Metal, Rock, Techno, Drill, Jazz, Rap presets | All paid | — | tools directory |

### 8. Effects

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "AI Video Effects" (photo to clip) | One photo becomes a finished themed clip; 16 effects: Tokyo Night Stillness, Giant Viking Plane, Baseball Jumbotron, Neon Strike X, Boss Fight Arena, Golden Hour Close-Up, Football Hero Stadium, Y2K Paparazzi, Horse Race Selfie, Superhuman Awakening, Firelight Portrait, Streetball Showdown, Airport Gatekeeper, Summer Garden Portrait, Dinosaur Stampede Selfie, Medieval Tournament Selfie | All paid ("free to start") | — | `/effects` |
| "Image to Video Effect" | Adds video effects to images | All paid | — | `/tools/image-to-video-effect` |

### 9. Templates / inspiration

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "AI Video & Image Templates" (`/make`) | 130 prompt templates for clips/images (camera moves, product shots, horror, portraits, thumbnails...) | All paid | — | `/make` |
| Video categories | 117+ topic categories of example videos | Free to browse | — | `/category` |
| "Staff picks" | Hand-picked example videos with how they were made | Free to browse | — | `/staff-picks` |
| "Claude Opus 5.5 Motion Graphics" gallery | 64 ranked motion-graphics videos with their prompts to remake | Free to browse | — | `/claude-motion-graphics` |
| Prefilled example remakes | Home-page examples open a tool prefilled with the prompt and settings | Free to open | — | `/` |

Template names (130, from `/make` slugs): action run; aerial pullback; 3D business mascot creator; 3D packaging render minimalist box; animated explainer character loop; animated infographic video data marketing; animated product explainer video feature; automotive photography car detail; body horror transformation video; brand story aesthetic mood video; clone multiplier effect; cosmetic flat lay skincare product; customer testimonial video creator; cyberpunk portrait avatar; dark fantasy horror art; drink product ad slow motion pour; drone aerial reveal video; ecommerce studio product photography; eerie forest drone video; fashion influencer model lookbook; food photography gourmet dish overhead; found footage horror video; freeze frame pop out effect TikTok; gaming avatar Twitch PFP; ghost mannequin apparel photography; glitch art video transition; gothic horror art; haunted mansion video; horror creature design; infinite zoom loop Droste effect; jewelry photography diamond ring macro; jump scare video; lifestyle product photography; luxury product lifestyle photo watch; pixel art avatar; product demo video SaaS tech; professional corporate headshot; professional headshot generator; psychological horror portrait; retro slasher movie poster; social media ad banner hero image; stylized dance animation; tech product reveal drone orbit; TikTok/Instagram reel ad; time warp scan effect; tiny planet perspective shift reveal; vintage cartoon character creator; virtual presenter video explainer; anime character; anime character creator; bullet time; cinematic drone reveal; cinematic film still portrait; cinematic interview B-roll; cinematic mountain vista drone reveal; cinematic parkour; cinematic portrait; cinematic speed ramp; cinematic synthwave cityscape; claymation scene; crash zoom in; custom AI anime character; custom meme (distracted boyfriend style); cyberpunk city; cyberpunk street scene; digital art technique explainer; DIY craft step-by-step images; dolly zoom; dramatic slow motion action scene; aurora borealis time lapse; cinematic opening title background; dance battle intro; pixel art scene; wildlife portrait photography; earth zoom out; educational infographic diagram; epic fantasy dragon art; snowboarding drone video; explainer video animated intro; explosion; extreme sports highlight reel; fantasy enchanted forest art; fitness exercise guide animation; fitness motivation reel; flip stunt; FPV drone; Ghibli landscape; golden hour desert dunes; home improvement visual guide; icy arctic glacier landscape; rainforest POV walkthrough; Instagram product story showcase; Instagram quote story design; mandala art design; live stream animated background; low poly isometric environment; waterfall long exposure; martial arts training video; MMA fight stills; neo noir character intro; northern lights; oil painting portrait; outfit reveal; overhead cooking recipe video; pixel art game; podcast animated visualizer background; pro skateboard photography; product showcase; product showcase dolly zoom; retro b-boy breakdance animation; sci-fi futuristic cityscape; seamless teleport transition; sunset silhouette landscape; steadicam tracking shot; software UI walkthrough animation; space travel; pop art portrait; cinematic crane shot; sustainable living tip short; tech gadget unboxing; TikTok dynamic text intro; TikTok fashion transition; underwater scene; underwater coral reef animation; viral zoom out reveal TikTok; watercolor fantasy landscape; yoga pose flow video; YouTube challenge thumbnail; YouTube explainer video; YouTube gaming reaction thumbnail.

Category names (117+, from `/category`): Staff Pick, Text To Video, Storytelling, Music, Content Creation, Short Video, TikTok Video, Motivation, History, Animation, Education, Song, Hip Hop, Humor, Science, Christianity, Productivity, Psychology, Horror, Inspiration, Self Improvement, AI Video, Family, Short Film, Mystery, Rap, Technology, Spirituality, Ballad, Love Song, Philosophy, Wellness, Poetry, Spoken Word, Fantasy, Preschool, Prayer, Paranormal, Heartbreak, Finance, Folklore, Drama, Christmas, Lifestyle, Cinematic, Discipline, Christian Music, Bible, Personal Finance, Story, Physics, Scripture, Animals, Fitness, Success, Soundtrack, Creepypasta, Nostalgia, Parody, Astronomy, Jesus, Mythology, Brainrot, Communication, Habits, Suspense, Video Maker, Worship, Sci Fi, Musica, Relaxation, Relationship, Dance, Acoustic, Wildlife, Supernatural, Gospel, Focus, Ancient History, Satire, Thriller, Grief, Meme, Social Media Video, Self Care, Country Music, Viral Videos, Pets, Football, Growth, Creepy, Nursery Rhyme, Kindness, Audio To Video, Reflection, Religion, Archaeology, India, Marketing, Dark Fantasy, Children, Historia, Visualizer, Trivia, Lyric Video, Storytime, Learning, Anxiety, Gameplay, Funny, Politics, Lore, Celebration, Neuroscience, Real Estate, Engineering, Anime.

### 10. Output formats / quality

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Aspect ratios | 9:16, 4:5, 16:9, 1:1, auto | All paid | — | API guide |
| Export resolution | 720p / 1080p / 4K (beta) | All paid | 4K +10 credits | editor guide |
| Frame rate | 30 or 60 fps | All paid | — | same |
| Formats | MP4 or GIF | All paid | — | same |
| Compression | Low CRF 18 / Medium CRF 20 / High CRF 28 | All paid | — | same |
| "Upscale videos" | AI upscaling of AI clips on 1080p/4K export | All paid | 5 credits/s | same |
| Multiple outputs (`outputCount`) | Several variants per request | All paid | — | API guide |
| Cover/thumbnail generation | Generates a video cover | All paid | — | how-to guide |
| Watermark toggle | Adds a watermark if chosen | All paid | No per-plan forced watermark stated | how-to guide |
| NSFW/violence filter | Optional sensitivity filter on generation | All paid | — | `/llm/is-revid-ai-legit-and-safe.md` |
| Max duration | Configurable target length | All paid | 1,800 s via API | API guide |
| Project public page | Public / unlisted / private share page per project | All paid | — | API guide |

### 11. Publishing / scheduling

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Direct publish | Posts to TikTok, YouTube (Shorts + long), Instagram (Reels + feed); X; Facebook Pages | All paid (API publish works without a plan) | Facebook restricted while Meta review is pending; X 280 chars, video ≤2:20 unless Premium | `/llm/revid-ai-mcp-server.md`, `/docs` |
| Publish queue / schedule | Schedule at a set time or the channel's next open slot | All paid | ≤365 days ahead | publishing doc |
| Channels | Group social accounts into channels with posting schedules | All paid | — | MCP doc |
| Per-platform metadata | Titles, descriptions, tags, hashtags, covers/thumbnails, TikTok privacy | All paid | — | `/features/social-media-publishing`, endpoints doc |
| Bulk upload & schedule | Upload several videos and schedule each | not stated | — | `/features/social-media-publishing` |
| Peak-time posting | Auto-publish at high-engagement times | not stated | — | same |
| Content calendar | Calendar view of scheduled posts | not stated | — | same |
| Publish status | Per-platform status with post links and errors | All paid | — | MCP doc |
| Webhook destination | Sends the finished video to your URL as a "publish" target | All paid | — | publishing doc |
| Post stats + one-click remix | Views/likes/comments of published posts back in dashboard; remix winners | All paid | — | `/pricing`, `/ai-instructions` |

### 12. Automation

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "Auto-Mode" workers | Always-on worker makes one video a day from a tool + source; optional auto-publish or webhook | All paid | 3 / 5 / 10 workers | publishing doc |
| Auto-Mode product planner | Reads a product URL, builds a brand brief and a rolling 7-day editable calendar (format, objective, angle, idea), then makes one video nightly | All paid | 9 formats; nothing posts without approval | `/auto-mode` |
| "Search & Remix automation" | Worker picks a high-engagement reference on a topic and makes an original video on schedule, never reusing a reference | All paid | — | `/ai-instructions` |
| "AI Series Maker" | Whole episodes with the same characters/places/props; series bible; shot-list plan with cost before generating; Autopilot or Manual | All paid | 15 s–5 min; 7 styles; up to 6 uploaded refs; scenes ≤15 s (Low/Pro) or ≤30 s (Ultra) | `/features/ai-series-maker` |
| "Auto Scheduler" (series) | Makes the next episode once or weekly on Autopilot within a credit budget | All paid | — | same |
| "Turn a winning remix into a series" | One click from a remix to a series | All paid | — | `/features/repurpose-viral-videos` |

### 13. Research / analytics (viral library)

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Viral video search | Semantic search over ~2.77M posts (TikTok, YouTube, Instagram, X, Threads, Reddit, LinkedIn) with transcripts, hooks, engagement, style labels | Free | 20/day free · 500 paid · 2,000 Elite · 10,000 Enterprise; 12 results/call | `/llm/revid-ai-cli.md`, endpoints doc |
| Search filters | Platform, viral-only, language, hashtags, min views/likes/shares/comments, duration, date, perspective, setting, origin, shooting style, mood, content type, brand promotion, sort | Free | — | CLI doc |
| Personal AI-topic feed | Daily feed of viral posts in your topics | Free | — | `/features/repurpose-viral-videos` |
| Remix modes | Repurpose / Part 2 / Restyle / "Make it about your topic" / "Reuse the script" | All paid | — | same, `/ai-instructions` |
| Remix source tracking | Each remix records what inspired it | All paid | — | same |
| "Deep analysis" | AI watches a video and explains its hook, structure, scroll-stop moment, 3 adaptations, replication checklist | Free | 60/day | `/ai-instructions` |
| Channel watcher | Track TikTok/YouTube channels and catch their outlier hits | All paid | 5 / 20 / 50 channels | `/pricing`, `/ai-instructions` |
| Engagement tiers | Viral / high / medium / low labels | Free | — | `/ai-instructions` |

### 14. API / developer / integrations

**REST API v3** (`/docs`, `/llm/revid-ai-api-guide.md`, `/llm/api/endpoints.md`; spec v3.11.0; OpenAPI + Postman collection published).

- Auth: API key from the account page, sent as `Authorization: Bearer`, `key`, `x-api-key`, or `x-revid-api-key`. A descriptive `User-Agent` is needed: default `Python-urllib` / `libwww-perl` agents get 403 `error code: 1010` from the edge.
- Errors: 400 validation (names the field), 401 bad key, 402 no active plan, 403 edge block, 500 (failed render credits refunded), 429 `RATE_LIMIT_EXCEEDED` on viral search.
- Rate limits: only the viral-search per-day tiers are published. No general request rate limit is stated.
- Webhooks: `webhookUrl` on render, called with the final status + video URL. Polling `status` is the fallback.
- API pricing: no separate API price. API is included in every paid plan and uses the same credits (+10 credits per render per `/docs`).

Endpoints (each counted as a feature row below only where it adds a capability not in the app tables):

| Endpoint | Purpose |
|---|---|
| `GET/POST /api/public/v3/render` | Live JSON docs / create video (returns `pid`) |
| `POST /calculate-credits` | Cost estimate, no key needed |
| `GET /status` | Render status + `videoUrl` |
| `GET /projects`, `GET /me` | List projects; account, credits, plan, workspace |
| `GET /search-viral-videos` | Viral library search |
| `POST /export-video`, `GET /export-status` | Fresh MP4 export |
| `POST /rename-project`, `/duplicate-project`, `/delete-project` | Project management |
| `GET/POST /project-visibility` | Public / unlisted / private |
| `POST /add-to-queue`, `/publish-now`, `GET /publish-status`, `GET /social-accounts` | Publishing |
| `GET/POST/DELETE /consistent-characters` | Character management |
| `GET /voices`, `/presets`, `/music-tracks` | Reference data, no key needed |
| `POST /voice-clone` | Voice clone from URL |
| `POST /episodes`, `GET /episode-status`, `GET /episode-series`, `POST /cancel-episode` | Series Maker |
| `POST /upload` | One-time PUT link for local files, returns CDN URL |
| `POST /generate-media`, `GET /media-status` | Standalone image/video generation |
| `POST /buy-credit-pack` | Programmatic auto top-up |

Render workflows (14): `script-to-video`, `prompt-to-video`, `article-to-video`, `music-to-video`, `lyrics-to-video`, `song-ad`, `audio-to-video`, `avatar-to-video`, `static-background-video`, `motion-transfer`, `character-swap`, `caption-video`, `video-to-clips`, `ad-generator`.

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Public REST API v3 | Full render, publish, and management by HTTP | All paid (some read/publish endpoints work without a plan) | 402 without a plan on generation | API guide |
| Credit estimator | Prices any payload before rendering | Free, no key | — | same |
| Webhooks | Callback when a render finishes | All paid | — | same |
| File upload API | Signed upload for local media | All paid | 0 credits | same |
| MCP server (`/api/mcp`) | 30 tools for agents over Streamable HTTP; OAuth 2.1 + PKCE with dynamic client registration, or API key | All paid (generation tools); some tools work without a plan | `clone_voice` Elite+ | `/llm/revid-ai-mcp-server.md`, `/mcp` |
| MCP resources | `revid://docs/mcp`, `revid://docs/render` live docs | — | — | same |
| One-click MCP install | Claude connector, Cursor/VS Code buttons, `claude mcp add` | — | — | same |
| `revid-cli` (npm) | CLI with JSON output, dry-run, payload mode with `--set` overrides, wait/download, export, search, voices, presets, guided planning, series | All paid | Node 18+ | `/llm/revid-ai-cli.md` |
| "Guided planning" (`revid guided` / `plan`) | Suggests workflow, model questions, warnings, starter payload | — | — | same |
| Agent Skills | Drop-in skills (API Foundations, Prompt→Video, Script→Video, Article→Short, Shopify Product Promo, Product Description→Ad; 11 on `/skills`, 12 in the plugin) for Claude Code, Codex, Cursor, Gemini, OpenClaw | Free skills | — | `/skills`, MCP doc |
| Claude plugin marketplace | `tmakersas/revid-skills` adds the MCP server + skills | — | — | MCP doc |
| LLM docs (`llms.txt`, `/llm/*.md`, `/ai-instructions`) | Machine-readable docs for agents | Free | — | `/llms.txt` |
| No-code integrations (Zapier, Make, n8n) | **Not found.** No mention on any fetched page | — | — | all sources |

### 15. Collaboration / brand

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Team workspaces | Shared workspaces with members and shared credits | not stated | Seat limits not stated | `/ai-instructions` |
| Brand consistency via characters/presets | Reusable characters, trained presets, mood | All paid | — | media doc |
| Brand colors & fonts applied | Named on the editing page | not stated | — | `/features/ai-video-editing` |
| Account timezone | Schedule times read in account timezone | All paid | — | publishing doc |

### 16. Billing / plans

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Credit system | One credit balance for all models/features | All | — | credit costs doc |
| "Estimated cost" display | Shows cost next to Generate | All | — | same |
| Credit Boost packs | One-time top-ups that never expire | All paid | 1k–100k | `/pricing` |
| Ultra credit slider | Scales Ultra to 30k–200k credits | Ultra | — | same |
| Monthly / annual billing | ~17% lower with annual | All paid | — | same |
| Cancel anytime | Plan runs to period end; you keep video ownership | All paid | — | same |
| Affiliate program | 20% lifetime revenue share | Free to join | Payout ≥$100 | `/affiliates` |

### 17. Languages

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Voice-over languages | 70+ (29 full + 45 more on v3 voice model) | All paid | — | voices doc |
| Caption/transcription languages | 100+ | All paid | — | captions guide |
| Series dialogue language | Follows the brief's language | All paid | — | series page |
| Site localization | UI/pages in de, es, fr, hi, it, ja, nl, pl, pt, ru | Free | — | `/` (hreflang links) |

### 18. Free web tools (no sign-up)

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "AI Script Generator" | Hook-based short-video scripts from an idea | Free | — | `/ai-script-generator` |
| "TikTok Script Generator" | Same for TikTok | Free | Dup of AI Script Generator (keyword variant) | `/tiktok-script-generator` |
| "YouTube Shorts Script Generator" | Same for Shorts | Free | Dup of AI Script Generator | `/youtube-short-script-generator` |
| "Instagram Caption Generator" | Post captions | Free | — | `/caption-generator/instagram-caption-generator` |
| "TikTok Caption Generator" | TikTok captions | Free | Dup of caption generator | `/caption-generator/tiktok-caption-generator` |
| "YouTube Description Generator" | SEO descriptions | Free | — | `/caption-generator/youtube-description-generator` |
| "YouTube Title Generator" | Titles | Free | — | `/caption-generator/youtube-title-generator` |
| "Video Prompt Generator" | Writes 3 prompt variants for Veo 3, Sora 2, Kling, Seedance, Runway | Free | — | `/video-prompt-generator` |
| "Video to Prompt" | Link or file to a timed shot list with one prompt per shot + master prompt | Free | — | `/video-to-prompt` |
| "Music Video Shot Planner" | Beat-timed storyboard from song length + BPM | Free | — | `/music-video-shot-planner` |
| "BPM Finder" | Tempo, key, Camelot code in browser; tap tempo | Free | No upload | `/tools/bpm-finder` |
| "MP3 to MP4" | Audio to MP4 with cover/waveform/bars, 16:9/9:16/1:1, in browser | Free | No watermark | `/tools/mp3-to-mp4` |
| Safe-zone checkers (TikTok, Reels, Shorts) | Preview a video under platform UI; PNG templates | Free | — | `/tiktok-safe-zone`, `/instagram-reels-safe-zone`, `/youtube-shorts-safe-zone` |
| "TikTok Account Audit" | Best times, ideal length, hidden gems from a handle | Free | — | `/tiktok-audit` |
| "TikTok Worth Calculator" | Estimates account income and ad value | Free | — | `/tiktok-worth` |
| "TikTok User Search" | Find accounts without a TikTok login | Free | — | `/tiktok-account-search` |
| "TikTok Video Finder" | Search 2.4M+ TikToks by keyword | Free | — | `/tiktok-video-finder` |
| "TikTok Hooks" | 130+ hooks by category + real viral hooks | Free | — | `/tiktok-hooks` |
| "TikTok Trends Today" / "Trending Hashtags" / "Viral TikTok Songs" | Daily rising hashtags, sounds, videos | Free | — | `/tiktok-viral-trends-today`, `/tiktok-trending-hashtags`, `/viral-tiktok-songs` |
| Viral rankings / link lists | Most viewed TikToks, most liked TikToks, top Shorts, viral TikTok and Instagram link lists | Free | — | `/viral-rankings`, `/most-viewed-tiktok-videos`, `/viral-tiktok-videos`, `/viral-instagram-videos` |
| Statistics pages | Sourced short-form, UGC, Shorts stats + own data | Free | — | `/short-form-video-statistics`, `/ugc-statistics`, `/youtube-shorts-statistics` |
| Case studies | Original research on the library | Free | — | `/case-studies` |
| "Revid University" | Step-by-step rebuilds of real videos (8 tutorials) | Free | — | `/university` |

### 19. Named tools / generators (from `/tools`, `/site-map`, and `/llm/revid-ai-tools-directory.md`)

All are presets of the same engine (preset style, media type, voice, background). Plan: All paid (trial credits). Source for each: `/tools/<slug>`. 212 slugs are live. **DUP** marks a tool that is the same feature as another row under a different keyword; DUP rows are not counted as distinct features. Rows already covered in sections 1–18 are marked **(see §n)** and also not counted again.

#### 19a. Creation and storytelling

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "2D Animation Maker" | 2D animated video from text | All paid | — | `/tools/2d-animation-maker` |
| "AI Animal Video Generator" | Animal-themed videos | All paid | — | `/tools/ai-animal-video-generator` |
| "AI Cat Video Generator" | Cat videos | All paid | DUP of Animal | `/tools/ai-cat-video-generator` |
| "AI Dog Video Generator" | Dog videos | All paid | DUP of Animal | `/tools/ai-dog-video-generator` |
| "AI Animation Generator from Image" | Animates still images | All paid | — | `/tools/ai-animation-generator-from-image` |
| "AI Image Animator" | Animates still images | All paid | DUP of Animation from Image | `/tools/ai-image-animator` |
| "AI Animation Video Generator" | Animation from text | All paid | DUP of 2D Animation | `/tools/ai-animation-video-generator` |
| "AI Cartoon Video Generator" | Cartoon-style videos | All paid | — | `/tools/ai-cartoon-video-generator` |
| "AI Movie Maker" | Cinematic multi-scene film from a script | All paid | — | `/tools/ai-movie-maker` |
| "Cinematic Videos" | Cinematic clips from text | All paid | DUP of AI Movie Maker | `/tools/ai-cinematic-video` |
| "AI Movie Trailer Maker" | Trailer-style videos | All paid | — | `/tools/ai-movie-trailer-maker` |
| "AI Scene Generator" | One moment as a multi-angle movie scene | All paid | — | `/tools/ai-scene-generator` |
| "AI Short Drama Generator" | Vertical drama episodes with consistent cast | All paid | — | `/tools/ai-short-drama-generator` |
| "AI Superhero Generator" | Custom superhero stories | All paid | — | `/tools/ai-superhero-generator` |
| "AI Valentine Video Generator" | Personal Valentine messages | All paid | — | `/tools/ai-valentine-video-generator` |
| "AI Video Generator" | General text/prompt to video | All paid | DUP of Prompt to Video | `/tools/ai-video-generator` |
| "Text to Video" | Text to video | All paid | DUP of Script to Video | `/tools/text-to-video-ai` |
| "Voiceover to Video AI" | Faceless video from voiceover script | All paid | DUP of Script to Video | `/tools/script-to-video-ai` |
| "ChatGPT Video Generator" | Video from a ChatGPT-written prompt | All paid | DUP of Prompt to Video | `/tools/chatgpt-video-generator` |
| "Prompt to Video" | (see §1) | All paid | — | `/tools/prompt-to-video` |
| "AI Video Selfie Maker" | Selfie-POV videos | All paid | — | `/tools/ai-video-selfie-maker` |
| "POV Video Generator" | POV-format videos | All paid | DUP of Video Selfie Maker (same tagline) | `/tools/pov-video-generator` |
| "Anime Video Generator" | Anime-style videos | All paid | — | `/tools/ai-anime-video-generator` |
| "ASMR Generator" | Macro ASMR clips with foley | All paid | — | `/tools/asmr-video-generator` |
| "Faceless AI Video Generator" | Faceless channel videos | All paid | — | `/tools/faceless-video` |
| "Fruit Drama Generator" | 3D fruit soap operas | All paid | — | `/tools/fruit-drama-generator` |
| "Kids Drawing Animation" | Animates a child's drawing | All paid | — | `/tools/animate-kids-drawing` |
| "Motion Graphics Video" | (see §3) | All paid | — | `/tools/motion-graphics-generator` |
| "Sora 2 AI Video Generator Online" | Retired; page now serves Prompt to Video | — | DUP (retired) | `/tools/sora2-video-generator` |
| "Sora-Style AI Video Generator" | Hyper-real cinematic shorts | All paid | DUP of AI Movie Maker | `/tools/sora-style-ai-video-generator` |
| "Street Interview Video Generator" | Fake street-interview clips with AI people | All paid | — | `/tools/street-interview-video-generator` |
| "Veo3 AI Video Generator" | Clips via Google Veo 3 | All paid | — | `/tools/veo3-video-generator` |
| "Zack D-Style Video Generator" | Fast stylized-3D explainers | All paid | — | `/tools/zack-d-style-video-generator` |
| "AI Influencer Generator" | Surreal AI influencer (Jean Philanthrope trend) animated with Character Swap | All paid | — | `/tools/ai-influencer-generator` |
| "AI Horror Story Generator" | Horror videos with jump scares | All paid | — | `/tools/ai-horror-story-generator` |
| "AI True Crime Video Generator" | Researched true-crime mini-docs | All paid | — | `/tools/ai-true-crime-video-generator` |
| "AI Comedy Skit Generator" | Multi-character comedy skits | All paid | — | `/tools/ai-comedy-skit-generator` |
| "AI Multiverse Video Generator" | "What if" alternate-reality edits | All paid | — | `/tools/ai-multiverse-video-generator` |
| "AI Motivational Video Generator" | Motivational quote videos | All paid | — | `/tools/ai-motivational-video-generator` |
| "AI Listicle Generator" / "AI Ranking Video Maker" | Top-10 ranking videos | All paid | — | `/tools/ai-listicle-generator` |
| "AI Country Story Video Generator" | Country-music-style story videos | All paid | — | `/tools/ai-country-story-video-generator` |
| "AI Laufey Style Video Generator" | Dreamy vintage "romanticize your life" edits | All paid | — | `/tools/ai-laufey-style-video-generator` |
| "AI Wednesday Addams Style Video Generator" | Gothic deadpan narrated videos | All paid | — | `/tools/ai-wednesday-addams-style-video-generator` |
| "AI Tech Leak Video Generator" | Spy-shot style fake tech rumor videos | All paid | — | `/tools/ai-tech-leak-video-generator` |
| "AI Aurora Borealis Video Generator" | Northern-lights scenery videos | All paid | — | `/tools/ai-aurora-borealis-video-generator` |
| "AI Fireworks Show Generator" | Virtual fireworks videos | All paid | — | `/tools/ai-fireworks-show-generator` |

#### 19b. Editing utilities

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "Add Caption to Video" | (see §1) | All paid | — | `/tools/caption-generator` |
| "AI Subtitle Generator" | Adds subtitles | All paid | DUP of Add Caption | `/tools/subtitle-generator` |
| "TikTok Subtitle Generator" | Subtitles for TikTok | All paid | DUP of Add Caption | `/tools/tiktok-subtitle-generator` |
| "Add Image to Video" | Overlay a logo/image | All paid | — | `/tools/add-image-to-video` |
| "Add Text to Video" | Overlay custom text | All paid | — | `/tools/add-text-to-video` |
| "AI Sports Highlights Generator" | Sports highlight videos | All paid | — | `/tools/ai-sports-highlights-generator` |
| "AI VFX Editor" | (see §6) | All paid | — | `/tools/ai-vfx-editor` |
| "Audio Enhancer" | (see §7) | All paid | — | `/tools/audio-enhancer` |
| "Comment Silent Video" | (see §7) | All paid | — | `/tools/add-comments-to-video` |
| "Flip Video" | Mirror horizontally/vertically | All paid | — | `/tools/flip-video` |
| "Image Sequence to Video Converter" | Image sequence to video with transitions | All paid | — | `/tools/image-sequence-to-video` |
| "Photo to Video Converter" | Photos to video with transitions | All paid | DUP of Image Sequence | `/tools/photo-to-video-converter` |
| "Image to Video Effect" | (see §8) | All paid | — | `/tools/image-to-video-effect` |
| "Increase Video Volume" | Boost audio up to 4x | All paid | — | `/tools/increase-video-volume` |
| "Loop Video" | Repeat 2–10 times | All paid | — | `/tools/loop-video` |
| "Motion Transfer" | Transfers dance/body motion from a video onto a person in one photo | All paid | — | `/tools/motion-transfer` |
| "Video Face Swap" | (see §1 Face Swap) | All paid | DUP of Face Swap | `/tools/video-face-swap` |
| "Resize Video" | 9:16 / 4:5 / 16:9 / 1:1 | All paid | — | `/tools/resize-video` |
| "Rotate Video" | 90/180/270° | All paid | — | `/tools/rotate-video` |
| "Translate Video" | (see §6) | All paid | — | `/tools/translate-video` |
| "Voice Changer" | (see §4) | All paid | — | `/tools/voice-changer` |
| "Auto Edit Video" | (see §1) | All paid | — | `/tools/auto-edit-video` |
| "AI Character Swap" | (see §1) | All paid | — | `/tools/character-swap` |
| "Glow Up Transition Video Generator" | Before/after transformation videos | All paid | — | `/tools/glow-up-transition-video-generator` |

#### 19c. Music and audio visuals

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "AI Music Video Generator" | (see §1 Music to Video) | All paid | — | `/tools/ai-music-video-generator` |
| "AI Lyrics Video Generator" | (see §1) | All paid | — | `/tools/ai-lyrics-video-generator` |
| "AI Rap Video Generator" | Original beat + lyrics rap video | All paid | — | `/tools/ai-rap-video-generator` |
| "AI Drill / EDM / Hip Hop / Jazz / Lofi / Metal / Phonk / Rock / Techno Video Generator" (9 pages) | Genre-tuned music+video presets | All paid | One feature, 9 genre keyword pages (8 counted as DUP) | `/tools/ai-drill-video-generator`, `/tools/ai-edm-video-generator`, `/tools/ai-hip-hop-video-generator`, `/tools/ai-jazz-video-generator`, `/tools/ai-lofi-video-generator`, `/tools/ai-metal-video-generator`, `/tools/ai-phonk-video-generator`, `/tools/ai-rock-video-generator`, `/tools/ai-techno-video-generator` |
| "AI Music Visualizer" | Visuals + waveform for music | All paid | — | `/tools/ai-music-visualizer` |
| "Youtube Music Visualizer" | Same | All paid | DUP of Music Visualizer | `/tools/youtube-music-visualizer` |
| "Audio Waveform Generator" | Waveform video | All paid | DUP of Music Visualizer | `/tools/audio-waveform-generator` |
| "Instrumental Music Visualizer" | Beat-synced visuals for instrumentals | All paid | — | `/tools/instrumental-music-to-video` |
| "Animated Lyrics Video Generator" | Lyric video with synced text | All paid | — | `/tools/animated-lyrics-video-generator` |
| "Music Videos for Kids" | Family-friendly music videos | All paid | — | `/tools/music-videos-for-kids` |
| "SoundCloud to Video" / "Spotify to Video" / "Suno to Video" | Music video from a platform link | All paid | DUP of Music to Video (3 pages) | `/tools/soundcloud-to-video`, `/tools/spotify-to-video`, `/tools/suno-to-video` |
| "AI Rap Battle Generator" | Rhyming diss-track battle videos | All paid | — | `/tools/ai-rap-battle-generator` |
| "AI Lyric Explainer Video Generator" | Explains song lyric meanings with visuals | All paid | — | `/tools/ai-lyric-explainer-video-generator` |

#### 19d. Fandom / franchise styles

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| Franchise story generators | Short fan stories in a franchise look. Pages: Attack on Titan, DragonBall, Dungeons & Dragons, Fortnite, Game of Thrones, Harry Potter, Manga, Marvel, One Piece, Pokémon, Rick and Morty, Star Wars, Stranger Things, Warhammer 40k, Disney Pixar, Ghibli, Minecraft, Naruto, Roblox | All paid | One feature, 19 keyword pages (18 DUP) | `/tools/create-attack-on-titan-video`, `/tools/create-dragonball-video`, `/tools/create-dungeons-and-dragons-video`, `/tools/create-fortnite-video`, `/tools/create-game-of-thrones-video`, `/tools/create-harry-potter-video`, `/tools/create-manga-video`, `/tools/create-marvel-video`, `/tools/create-one-piece-video`, `/tools/create-pokemon-video`, `/tools/create-rick-and-morty-video`, `/tools/create-star-wars-video`, `/tools/create-stranger-things-video`, `/tools/create-warhammer-40k-video`, `/tools/pixar-ai`, `/tools/ghibli-ai`, `/tools/create-minecraft-video`, `/tools/naruto-ai-generator`, `/tools/roblox-animation-maker` |
| Trend/fandom edit generators | Fan edits for a show, game, or star. Pages: Amazing Digital Circus, Animatronic OC (FNAF), Alien Stage, Genshin Wish Simulator, Marvel Rivals battle, PUBG x Transformers, Free Fire, Squid Game edit, TV Show fan edit, Summer I Turned Pretty edit, Love Island recap, Taylor Swift theory, Fan edit (ships), Cast reveal, Mellstroy greeting | All paid | One feature, 15 keyword pages (14 DUP) | `/tools/ai-amazing-digital-circus-video-generator`, `/tools/ai-animatronic-character-maker`, `/tools/alien-stage-ai-video-generator`, `/tools/ai-genshin-wish-simulator`, `/tools/ai-marvel-rivals-battle-generator`, `/tools/ai-pubg-transformers-battle-generator`, `/tools/ai-free-fire-video-generator`, `/tools/ai-squid-game-edit-generator`, `/tools/ai-tv-show-fan-edit-generator`, `/tools/create-viral-summer-i-turned-pretty-edit`, `/tools/ai-love-island-recap-generator`, `/tools/ai-taylor-swift-theory-video-generator`, `/tools/ai-fan-edit-video-generator`, `/tools/ai-cast-reveal-generator`, `/tools/ai-mellstroy-greeting-generator` |
| "Create Short from your Stream" | Turns gaming streams into shorts | All paid | — | `/tools/game-stream-to-short` |

#### 19e. Social media formats

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "AI News Video Generator" | (see §2) | All paid | — | `/tools/ai-news-video-generator` |
| "AI TikTok Video Generator" / "AI Reel Generator" / "AI YouTube Shorts Generator" / "Short Video Maker" / "Social Media Video Maker" | Platform-keyword versions of the short video generator | All paid | DUP of Script/Prompt to Video (5 pages) | `/tools/ai-tiktok-video-generator`, `/tools/ai-reel-generator`, `/tools/ai-youtube-shorts-generator`, `/tools/short-video-maker`, `/tools/social-media-video-maker` |
| "AI Roast Generator" | Roast-style product review videos | All paid | — | `/tools/ai-roast-generator` |
| "Social Media Roast" | Narrated roast of a profile/post from its real posts and numbers | All paid | — | `/tools/social-media-roast` |
| "YouTube Channel Roast" | Same for a YouTube channel | All paid | DUP of Social Media Roast | `/tools/youtube-channel-roast` |
| "Create Video Quiz" | Interactive 1–4 question quiz videos | All paid | — | `/tools/create-video-quiz` |
| "Gaming Video Maker" | Gaming videos from prompts | All paid | — | `/tools/gaming-video-maker` |
| "LinkedIn Post to Video" / "Tweet to Video" / "Reddit Post to Video" | (see §1) | All paid | — | `/tools/linkedin-post-to-video`, `/tools/twitter-video-tool`, `/tools/reddit-post-to-video` |
| "Long Video to Short Video AI" / "YouTube Clip Maker" / "YouTube to TikTok" / "YouTube to Instagram" | (see §1 YouTube Long to Shorts) | All paid | DUP (4 pages) | `/tools/long-video-to-short-video-ai`, `/tools/youtube-clip-maker`, `/tools/youtube-to-tiktok`, `/tools/youtube-to-instagram` |
| "YouTube Video Summarizer" | Summary video of a YouTube video | All paid | — | `/tools/youtube-video-summarizer` |
| "Media to Story" | (see §1) | All paid | — | `/tools/create-story-from-video` |
| "Repurpose Instagram Reels" / "Repurpose YouTube Shorts" | (see §13 Remix) | All paid | DUP (2 pages) | `/tools/repurpose-instagram-reels`, `/tools/repurpose-youtube-shorts` |
| "AI GRWM Video Generator" | Get-ready-with-me makeup/skincare videos | All paid | — | `/tools/ai-grwm-video-generator` |
| "Hoco GRWM Video Generator" | Homecoming GRWM | All paid | DUP of GRWM | `/tools/ai-hoco-grwm-video-generator` |
| "Homecoming Court Campaign Generator" | Campaign videos for hoco court | All paid | — | `/tools/ai-homecoming-court-campaign-generator` |
| "Kiss Cam TikTok" | Kiss-cam trend clips | All paid | — | `/tools/create-viral-kiss-cam-tiktok-video` |
| "AI Reaction Video Generator" | Reaction videos to trends | All paid | — | `/tools/ai-reaction-video-generator` |
| "Reaction Video Generator" | Adds a talking-avatar reaction to any video | All paid | DUP of AI Reaction Video Generator | `/tools/reaction-video-generator` |
| "AI Sports Commentary Generator" | Match analysis/prediction videos | All paid | — | `/tools/ai-sports-commentary-generator` |
| "UFC Fight Breakdown Generator" | Fight analysis videos | All paid | DUP of Sports Commentary | `/tools/ai-ufc-fight-breakdown-generator` |
| "Game Day Hype Video Generator" | Team hype edits | All paid | — | `/tools/ai-game-day-hype-video-generator` |
| "Wrestling Promo Generator" | Wrestling promos / dream matches | All paid | DUP of Game Day Hype (sports edit) | `/tools/ai-wrestling-promo-generator` |
| "AI Cinematic Car Edit Generator" | Car edits | All paid | — | `/tools/ai-cinematic-car-edit-generator` |
| "AI Skate Edit Generator" | Skate trick edits | All paid | — | `/tools/ai-skate-video-generator` |

#### 19f. Marketing and business

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "Ad Generator" / "UGC Ad Generator" / "AI Song Ad Generator" | (see §1) | All paid | UGC ad counted separately: creator-style avatar ads | `/tools/ai-ad-generator`, `/tools/ugc-ad-generator`, `/tools/ai-song-ad-generator` |
| "UGC Ad Generator" | Authentic creator-style ads with natural avatars | All paid | — | `/tools/ugc-ad-generator` |
| "Article to Video" / "Blog to Video Converter" | (see §1) | All paid | Blog = DUP | `/tools/article-to-video`, `/tools/blog-to-video` |
| "Create Business Animation Videos" | Flat business animations | All paid | — | `/tools/business-animations` |
| "Create Product Videos from websites" | Product video from a product page URL | All paid | — | `/tools/create-product-video` |
| "Create Product Videos for Shopify" / "Create Video for Amazon Products" | Store-specific product video | All paid | DUP of Product Videos from websites (2 pages) | `/tools/create-video-for-shopify-website`, `/tools/create-video-for-amazon-product` |
| "PDF to Video" | (see §1) | All paid | — | `/tools/pdf-to-video-converter` |
| "Product Hunt Launch AI Video Generator" | Launch/demo videos | All paid | — | `/tools/create-product-hunt-videos` |
| "Real Estate Marketing Video" | Property tour videos | All paid | — | `/tools/real-estate-marketing-video` |
| "Screenshot to Video Ad" | Ad from screenshots | All paid | — | `/tools/screenshot-to-video-ad` |
| "Website Review Video" | (see §1) | All paid | — | `/tools/create-website-review-video` |
| "Black Friday Deal Video Generator" | Sale ad videos | All paid | — | `/tools/black-friday-deal-video-generator` |
| "TikTok Shop Sale Video Generator" | TikTok Shop sale ads | All paid | DUP of Black Friday (sale ad) | `/tools/ai-tiktok-shop-sale-video-generator` |

#### 19g. Brainrot / backgrounds

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "Text to Brainrot" / "PDF to Brainrot" | Brainrot narration over trending backgrounds | All paid | PDF = DUP | `/tools/text-to-brainrot`, `/tools/pdf-to-brainrot` |
| "Italian Brainrot Generator" | Chaotic Italian brainrot memes | All paid | — | `/tools/italian-brainrot-generator` |
| "AI Satisfying Video Generator" | Soothing satisfying clips | All paid | — | `/tools/ai-satisfying-video-generator` |
| Gameplay background generators | Minecraft Parkour, Subway Surfers, Temple Run, Space background, Static background | All paid | One feature, 5 pages (4 DUP); also §3 | `/tools/minecraft-parkour-video`, `/tools/subway-surfers-video-generator`, `/tools/temple-run-video-generator`, `/tools/space-background-video-maker`, `/tools/static-background-video` |
| "AI Reddit Story Video Generator" | Reddit stories over gameplay | All paid | — | `/tools/ai-reddit-story-video-generator` |

#### 19h. Avatars and characters

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "AI Celebrity Video Generator" | Celebrity-style talking videos | All paid | — | `/tools/ai-celebrity-video-generator` |
| "AI Debate Generator" | Multi-speaker debate videos | All paid | — | `/tools/ai-debate-generator` |
| "AI Deepfake Video Maker" | Deepfake-style avatar videos | All paid | DUP of Talking Avatar / Face Swap | `/tools/deepfake-video-maker` |
| "AI Santa Video Generator" | Santa message videos | All paid | — | `/tools/santa-video-generator` |
| "AI Talking Avatar" / "Video Podcast Generator" | (see §1) | All paid | — | `/tools/talking-avatar`, `/tools/video-podcast-generator` |
| "Talking Baby AI Generator" | Makes a baby photo talk | All paid | — | `/tools/talking-baby-ai-generator` |

#### 19i. Education, lifestyle, audio

| Feature | What it does | Plan(s) | Limits | Source |
|---|---|---|---|---|
| "AI Video Presentation Maker" | Presentation-style videos | All paid | — | `/tools/ai-video-presentation-maker` |
| "Educational Video Maker" | Educational animated videos | All paid | DUP of 2D Animation Maker (same tagline) | `/tools/educational-video-maker` |
| "Explainer Video Maker" | Explainer videos | All paid | — | `/tools/explainer-video-maker` |
| "Food Nutrition Video Generator" | Food as a character explaining its benefits | All paid | — | `/tools/food-nutrition-video-generator` |
| "AI Birthday Video Message Generator" | Personal birthday messages with avatars | All paid | — | `/tools/birthday-video-message-generator` |
| "Create Video From Memories" | Memory montage from photos/clips | All paid | — | `/tools/create-video-from-memories` |
| "Travel Video Maker" | Travel-style video from your media | All paid | DUP of Memories (own-media montage) | `/tools/travel-video-maker` |
| "Wedding Video Maker" | Wedding highlight video | All paid | DUP of Memories | `/tools/wedding-video-maker` |
| "Engagement Announcement Video Generator" | Engagement montage from photos | All paid | DUP of Memories | `/tools/ai-engagement-announcement-video-generator` |
| "Pet Story Video Generator" | Pet story from photos | All paid | DUP of Memories | `/tools/ai-pet-story-video-generator` |
| Seasonal generators: Friendsgiving, Pumpkin Patch, Halloween Costume Idea | Holiday-themed videos | All paid | One feature, 3 pages (2 DUP) | `/tools/friendsgiving-video-generator`, `/tools/ai-pumpkin-patch-video-generator`, `/tools/ai-halloween-costume-idea-generator` |
| "Audio to Video" | (see §1) | All paid | — | `/tools/audio-to-video` |
| "Podcast AI Clip Generator" | Clips from a podcast recording | All paid | — | `/tools/podcast-clip-generator` |
| "Voiceover Video Maker" | Voiceover videos | All paid | DUP of Script to Video | `/tools/voiceover-video-maker` |

## Pages that failed to load

| URL | Result |
|---|---|
| `https://www.revid.ai/enterprise` | HTTP 404 |
| `https://www.revid.ai/api` | HTTP 404 (API docs live at `/docs`) |
| `https://www.revid.ai/integrations` | HTTP 404 |
| `https://www.revid.ai/changelog` | HTTP 404 (no public changelog found) |
| `https://www.revid.ai/llms-full.txt` | HTTP 404 |
| `https://www.revid.ai/templates` | Redirects to `/make` (loaded fine; not a failure) |
| `https://www.revid.ai/tools/sora2-video-generator` | Loads, but now serves the Prompt to Video page (tool retired) |
| `https://docs.revid.ai` | Not fetched: no link to it on any page. Docs are at `/docs`, `/llm/*`, and Postman |

Client-side gaps (pages loaded, but some data needs JS): the annual prices on `/pricing` cards (taken from the same page's FAQ), and the full live list of 11 skills on `/skills` (6 shown in HTML).

## Count

Counting rule: one row = one feature in sections 1–18 and 19. Rows marked DUP or "(see §n)" are not counted. A grouped row (for example 9 genre pages) counts once.

- Sections 1–18: **198** distinct features (§1 25, §2 9, §3 22, §4 13, §5 9, §6 18, §7 13, §8 2, §9 5, §10 12, §11 10, §12 6, §13 8, §14 10 (the Zapier/Make/n8n "not found" row is not counted), §15 4, §16 7, §17 4, §18 20 (3 "Dup" rows not counted)).
- Section 19 named tools, new distinct features only: **90** (19a 32, 19b 11, 19c 8, 19d 3, 19e 13, 19f 7, 19g 5, 19h 4, 19i 7). 58 more tool rows are marked DUP or "(see §n)". Grouped rows fold another ~45 keyword pages into single features.
- **Total distinct features: 288.**
- Also listed (names, not counted as separate features): 212 live tool slugs (many are keyword duplicates), 130 templates, 117+ categories, 16 photo effects, ~57 style presets, 31 caption presets, 12 motion-graphics categories, 30 MCP tools, 33 API endpoints, 14 render workflows, 70+ voice languages, 1,000+ voices, 100+ caption languages.
