# Storyboard / Production Timeline (`schema_version: "1"`)

The Storyboard / Production Timeline system is a pre-production planning layer built **on top of** Video Studio's canonical `Timeline` (`video_studio.timeline`) and `RenderSpec v1` (`video_studio.render_spec`). It adds no second renderer or parallel timeline engine.

AI agents and human producers use a storyboard to map every scene's exact timing, speaker-attributed narration/dialogue, visual asset & camera movement, typed on-screen overlays, word-timed caption style, music bed ducking & absolute-timed SFX cues, and transitions — validate all constraints with RFC 6901 JSON pointers — obtain explicit human approval — and deterministically compile into `RenderSpec v1` for FFmpeg rendering.

## 7-Column Scene Table Specification

Storyboards import from and export to both **Markdown** (`?format=md`) and **CSV** (`?format=csv`) tables using this exact 7-column layout:

| Column | Purpose | Syntax & Examples |
|---|---|---|
| `Scene ID` | Unique sequential scene key (`SC-01`..`SC-64`) | `SC-01`, `SC-02`, `SC-03` |
| `Timecode` | Contiguous `start-end` range covering `0:00` through `target_duration_ms` | `0:00-0:05`, `0:05-0:12.5`, `0:12.5-0:20` |
| `Exact narration / dialogue` | Speaker-attributed voiceover (`VO`) or dialogue (`DLG`) lines | `Maya (VO): Meet Solis Mini.; Devon (DLG): Seventy-two hours on one charge.` |
| `Visual asset & movement` | Asset ref (`upload:<uuid>`, `media:<uuid>`, `asset:<name>`, `prompt:<text>`, `color:#RRGGBB`), layout (`full-frame`, `split-screen`, `pip`), optional `crop:`, and camera motion | `prompt:Matte solar lantern on cedar desk; full-frame; push-in 1.00x->1.12x` |
| `On-screen text & badges` | Typed overlays (`banner`, `callout`, `stat`, `accent_tag`, `cta`, `lower_third`) with `@position`, optional `(start-end)`, and `captions:<style>` | `[banner@top] SOLIS MINI LAUNCH; [stat@center] 72H RUNTIME; captions:bounce` |
| `Audio & SFX` | Music bed (`music:<id>=<file>, <BPM> BPM, duck <pct>%`) and absolute-timed SFX cues (`sfx:<name>@<timecode> (<gain>dB)`) | `music:bed_pulse=solis-pulse.wav, 118 BPM, duck 25%; sfx:shutter_click@0:02.5 (-4dB)` |
| `Transition` | Outgoing transition into the next scene (`hard cut`, `whip-pan`, `quick zoom-out`, `cross-fade`, `fade to black`, or any canonical `Xfade` name) | `whip pan (300ms)`, `cross fade (350ms)`, `fade to black (400ms)`, `hard cut` |

## Original Example — Fictional Product Launch (*Solis Mini* Pocket Solar Lantern)

> Fictional product and fictional speakers only (no real people or news footage).

```markdown
# Solis Mini Pocket Lantern Launch

<!-- storyboard: canvas=1080x1920 fps=30 target_duration_ms=15000 -->

| Scene ID | Timecode | Exact narration / dialogue | Visual asset & movement | On-screen text & badges | Audio & SFX | Transition |
| --- | --- | --- | --- | --- | --- | --- |
| SC-01 | 0:00-0:04 | Maya (VO): Tired of dead headlamps ten miles from the trailhead? | prompt:Minimal matte olive solar lantern glowing on a cedar camp table at dusk; full-frame; push-in 1.00x->1.12x | [banner@top (0:00-0:03.5)] SOLIS MINI LAUNCH; [accent_tag@top_left] NEW GEAR; captions:bounce | music:bed_pulse=solis-pulse-118bpm.wav, 118 BPM, duck 25%; sfx:pop@0:00.4 (-5dB) | whip pan (300ms) |
| SC-02 | 0:04-0:09 | Devon (DLG): Solis Mini weighs ninety grams and runs seventy-two hours on one charge. | prompt:Macro cutaway of solar panel cells beside pocket scale; split-screen; zoom-in 1.00x->1.08x | [stat@center] 72 HOURS / 90 GRAMS; [callout@lower_third] IP67 Waterproof Shell; captions:bounce | music:bed_pulse=solis-pulse-118bpm.wav, 118 BPM, duck 25%; sfx:shutter_click@0:05.2 (-4dB), whoosh@0:08.6 (-6dB) | quick zoom out (350ms) |
| SC-03 | 0:09-0:12.5 | Maya (VO): Clip it to your pack by day, light the whole tent by night. | prompt:Lantern clipped to alpine daypack in golden sunlight; pip; pan-right 1.00x->1.00x | [lower_third@lower_third] USB-C + Monocrystalline Solar; captions:bounce | music:bed_pulse=solis-pulse-118bpm.wav, 118 BPM, duck 25%; sfx:whoosh@0:12.1 (-6dB) | cross fade (350ms) |
| SC-04 | 0:12.5-0:15 | — | prompt:Solis Mini product silhouette with warm amber rim light on dark slate; full-frame; pull-out 1.10x->1.00x | [cta@bottom] PRE-ORDER AT SOLIS.EXAMPLE; captions:bounce | music:bed_pulse=solis-pulse-118bpm.wav, 118 BPM, duck 25%; sfx:impact@0:13.2 (-3dB) | fade to black (400ms) |
```

## Validation Rules (RFC 6901 JSON Pointers)

`POST /v1/storyboards/validate` and `POST /v1/storyboards/{id}/validate` return every issue with an RFC 6901 JSON pointer (`pointer`, `code`, `message`):

1. **Contiguous, non-overlapping scenes**: `SC-01` starts at `0`, every subsequent scene starts at the prior scene's `end_ms`, and the final scene's `end_ms` equals `target_duration_ms`.
2. **In-scene bounds**: Every SFX `at_ms` must satisfy `scene.start_ms <= at_ms < scene.end_ms`; every overlay `start_ms`/`end_ms` must fall inside `[scene.start_ms, scene.end_ms]`.
3. **Tenant asset existence & rights provenance**: Referenced `upload_id`s, `media_id`s, and `asset_name`s must belong to the authenticated tenant (cross-tenant references return `404`), pass media kind/digest checks, and carry rights attestation (`rights_attestation`, sidecar license, or `provenance.rights_attested=true`).
4. **Speaker consistency**: When `speakers[]` is declared, every `dialogue[].speaker` must match a declared speaker, and per-speaker voice assignments cannot conflict across scenes.
5. **Real-person likeness/voice consent**: Any speaker with `real_person: true`, dialogue line with `real_person_voice: true` (or `voicebox:` voice), or visual with `real_person_likeness: true` requires a valid `ConsentAttestation` (`video_studio.dubbing.ConsentAttestation`) with `attested: true`, `speaker_name`, `rights_holder`, and `statement` (>= 10 chars).
6. **Safe-zone text fit**: Overlay positions stay inside the vertical safe band (`10%..80%` from `caption_styles.SAFE_TOP..SAFE_BOTTOM`) and horizontal margins (`5%..95%`), and text length is bounded per overlay type and canvas width.
7. **Helpful nearest-option diagnostics**: Unsupported transitions, overlay types, overlay positions, caption styles, or SFX names produce validation errors naming the nearest supported option.

## Deterministic Compilation (`Storyboard -> RenderSpec v1`)

- **Visual tracks**: Primary `visuals` track (`video`/`image` clips with `motion`, `crop`, and layout `TransformSpec`), plus `visuals_secondary` for `split_left_right` and `picture_in_picture`.
- **Overlay tracks**: `overlays` (`text` track using `TextClipSpec` + safe-zone `TransformSpec`) and optional `overlays_motion` (`motion` track compiling to `CreativeSpec` when `overlay.style.use_motion=true`).
- **Caption track**: `captions` track with word-timed `CaptionWord` entries generated from scene dialogue + `caption_preset` mapped to `caption_styles.STYLES` (e.g. `bounce` for bouncing word captions).
- **Audio tracks**:
  - `narration`: per-line narration clips (`espeak`, `tone`, or `silent`).
  - `music_bed`: scene-sliced music bed with deterministic gain attenuation (`20 * log10(duck_to_pct / 100)`) on scenes with dialogue and full `gain_db` on dialogue-free scenes.
  - `sfx`: absolute-timed `AudioClipSpec` cues placed at exact `at_ms` timestamps (`upload_id` or frequency-tagged procedural impulse matching `film_sfx.SFX_DEFAULT_PITCH_HZ`).
- **Transitions**: Mapped deterministically to canonical `timeline.Xfade` / `CutFx` names (`whip_pan -> slideleft`, `cross_fade -> fade`, `quick_zoom_out -> zoomin`, `fade_to_black -> fadeblack`, `fade_to_white -> fadewhite`, `hard_cut -> none`).

## Approval Gate & Agent Planning

- `POST /v1/storyboards/draft` (and agent tool `draft_storyboard`) drafts a storyboard from a brief or script using deterministic offline parsing (`video_studio.script_text`) — zero paid model calls.
- Newly created, drafted, imported, or edited storyboards start in `awaiting_approval` status.
- `POST /v1/storyboards/{id}/compile` and `POST /v1/storyboards/{id}/render` reject unapproved storyboards with `409 Conflict`.
- `POST /v1/storyboards/{id}/approve` binds approval to the current `content_hash`. Any `PATCH` that modifies content increments `revision` and clears prior approval.
- Conversational agent tools `compile_storyboard` and `render_storyboard` are marked `always_ask=True` so agents never self-approve or silently trigger renders.

## Surfaces (REST, CLI, MCP, GraphQL)

### REST API (`/v1/storyboards`)
- `GET /v1/schemas/storyboard/1`
- `POST /v1/storyboards/validate`
- `POST /v1/storyboards/draft`
- `POST /v1/storyboards/import`
- `POST /v1/storyboards`, `GET /v1/storyboards`, `GET/PATCH/DELETE /v1/storyboards/{id}`
- `POST /v1/storyboards/{id}/validate`
- `POST /v1/storyboards/{id}/approve`
- `POST /v1/storyboards/{id}/compile`
- `POST /v1/storyboards/{id}/render` (202 `RenderJobOut`, supports `Idempotency-Key`)
- `GET /v1/storyboards/{id}/export?format=md|csv|json`

### CLI (`video-studio storyboard`)
```bash
video-studio storyboard draft --title "Solis Mini Launch" --brief "Pocket solar lantern for dark trails. 72 hours on one charge." --json
video-studio storyboard import ./solis-mini.md --json
video-studio storyboard show <storyboard_id> --json
video-studio storyboard validate <storyboard_id> --json
video-studio storyboard approve <storyboard_id> --hash <sha256> --yes --json
video-studio storyboard compile <storyboard_id> -o render-spec.json --json
video-studio storyboard render <storyboard_id> --yes --json
video-studio storyboard export <storyboard_id> -f md -o solis-mini.md --json
```

### MCP & GraphQL
- MCP tools: `get_storyboard_schema`, `create_storyboard`, `draft_storyboard`, `import_storyboard`, `list_storyboards`, `get_storyboard`, `update_storyboard`, `delete_storyboard`, `validate_storyboard`, `approve_storyboard`, `compile_storyboard`, `render_storyboard`, `export_storyboard`.
- GraphQL (`/v1/graphql`): queries `storyboard(id)`, `storyboards(limit)`; mutations `draftStoryboard`, `approveStoryboard`, `compileStoryboard`, `deleteStoryboard`.
