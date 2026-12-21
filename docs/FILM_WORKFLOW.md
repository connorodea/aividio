# No-Voiceover Animated Film Workflow

Video Studio supports a repeatable, approval-gated production pipeline for code-drawn animated films that
tell stories without voiceover narration — using visual staging, short on-screen text, procedural sound
effects, and strict visual consistency.

Every capability is available across the HTTP API, the `video-studio` CLI, and the `video-studio-mcp`
server, and every resource is tenant-scoped.

All workflow state is backed by existing core primitives:
- **Style bibles:** single canonical `video_studio.director.models.StyleBible` stored as the versioned
  `style_bible` creative field on `ChannelProfileVersion` (`video_studio.channels`).
- **Film manifests & timelines:** DB-backed `films` table (tenant-scoped, Job-backed) compiling every
  scene plan into a validated canonical `video_studio.timeline.Timeline`.
- **Rendering:** all film video, reference test frames, 1280x720 thumbnails, and style comparisons render
  through `video_studio.graphics.render.render_scene` (with `video_studio.render._ffmpeg` for audio muxing
  and side-by-side grid composition).
- **Approvals:** both film plan approvals and shot reference-frame gates are recorded as real
  `Commission` / `CommissionRevision` / `CommissionDecision` / `CommissionBrief` rows via
  `video_studio.commissioning.service.CommissioningService`.

---

## 1. Define and Activate a Style Bible

A **style bible** is stored as a versioned `ChannelProfileVersion.config["style_bible"]` validated by the
single `director.models.StyleBible` schema (canvas dimensions, FPS, letterbox bars, look, palette, lighting,
lens/camera framing, protagonist/secondary silhouette rules, narrator word cap, pacing, procedural SFX cues,
title card, HUD counter, and avoid list).

Every edit writes an immutable `ChannelProfileVersion` (`version + 1`), so you can inspect any earlier
version with `--version N` or `?version=N`. Activating a bible with `style-bible use` sets
`ChannelProfile.style_bible_active = True`: both the **film workflow** and the **director pipeline**
automatically load and obey it (preferring the job's `channel_profile_id` version when linked).

```bash
video-studio style-bible create "Night Desk" --style pixel_art --activate
video-studio style-bible edit "Night Desk" --set narrator_max_words=6 --set letterbox_px=48
video-studio style-bible show "Night Desk" --version 1 --json
video-studio style-bible list
video-studio style-bible use "Night Desk"
```

---

## 2. Explore and Compare the 23 Built-In Styles

The built-in catalog ships 23 visual styles — `pixel_art`, `paper_cutout`, `ink_wash`,
`rubber_hose_1930s`, `clay_3d`, `stained_glass`, `woodcut`, `chalkboard`, `comic_panels`,
`shadow_puppets`, `blueprint`, `newspaper_collage`, `watercolour`, `retro_anime`, `neon_line_art`,
`isometric`, `low_poly`, `memphis`, `line_art`, `flat_design`, `felt`, `origami`, and `glassmorphism`.

Every style supplies its five-color palette and structured render hints to `film_scene_spec.build_film_scene_spec`
and renders directly through `video_studio.graphics.render.render_scene`.

Render the same 10-second test sequence side by side across multiple styles before locking your channel look:

```bash
video-studio film styles --json
video-studio film style-test pixel_art paper_cutout ink_wash chalkboard neon_line_art --duration 10 --wait
```

Once you pick a winning look, adapt your style bible around it:

```bash
video-studio style-bible edit "Night Desk" --style ink_wash
```

---

## 3. Generate Ideas, Plan Scenes, and Gate Approvals

All model calls route through the configured OpenRouter/director provider (defaulting to Haiku 5.5 for
text and the configured director vision model for reading screenshots).

1. **Generate 10 original ideas from a channel screenshot** (each 2–3 lines, written for no-voiceover
   storytelling; any idea drawn from real events is flagged `true_story=true` and
   `fact_check_required=true`):

   ```bash
   video-studio film ideas --reference popular-thumbnails.png --topic "discipline and habits" --wait --json
   ```

2. **Plan the scene list (creates a `Commission` in `ready_for_review` / film status `awaiting_approval` and compiles a canonical `timeline.Timeline`)**:

   ```bash
   video-studio film plan "A quiet runner builds a 30-day streak while outrunning doubt." --style ink_wash --wait
   ```

3. **Review, revise, or approve** — rendering is blocked (`409 Conflict`) until a `CommissionDecision(decision="approve")` is recorded:

   ```bash
   video-studio film show <FILM_ID>
   video-studio film revise <FILM_ID> "Make the closing montage faster and add a lantern close-up" --wait
   video-studio film approve <FILM_ID>
   ```

---

## 4. Commissioning-Backed Shot Reference-Frame Gate

Full shot and film renders enforce a **reference-frame approval gate** backed by `Commission` / `CommissionDecision`:

1. Request a render (or an explicit shot preview). If no approved full-resolution reference frame commission
   matches the current scene + style digest, Video Studio renders one full-resolution PNG test frame via
   `graphics.render.render_scene` into the preview job directory (`storage.job_dir`) — or reuses a matching
   rendered preview frame if already present — and pauses in `awaiting_frame_approval`.
2. Inspect the stored frame (`GET /v1/films/shots/{gate_id}/frame`), then approve or reject the commission.
3. Once approved, run the full render. To bypass the gate for fast iteration, pass `--skip-frame-gate`.

```bash
# Preview and approve a reference frame gate (gate_id is its Commission UUID)
video-studio film render <FILM_ID> --wait
video-studio film shot approve <GATE_ID>
video-studio film render <FILM_ID> --wait

# Or bypass the reference-frame gate explicitly
video-studio film render <FILM_ID> --skip-frame-gate --wait
```

---

## 5. Iterate in Plain English, Export, Thumbnails, and Titles

```bash
# Plain-English fix loop (creates next CommissionRevision, updates timeline, re-renders)
video-studio film fix <FILM_ID> "Shorten the intro beat to 2 seconds and brighten the lamp glow" --wait

# Export final mastered MP4 + manifest (reuses latest render job output when up to date)
video-studio film export <FILM_ID> --quality high --wait

# Generate 3 thumbnails at 1280x720 (text capped at <= 3 words) and 5 title options
video-studio film thumbnails <FILM_ID> --wait
video-studio film titles <FILM_ID> --wait
```

---

## 6. Offline, Deterministic Procedural Sound Effects

Film renders synthesize sound effects directly in code (`src/video_studio/film_sfx.py`) using six
deterministic cues — `whoosh`, `pop`, `hit`, `typewriter`, `ui_click`, and `riser`. Because every
waveform is mathematically generated offline with fixed seeds, audio output is bit-deterministic,
requires no external sample packs, and carries `procedural-original` YouTube-safe provenance.
