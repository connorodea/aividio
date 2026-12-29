# SHARED DUAL-CHANNEL STUDIO ARCHITECTURE (`Power In Question` + `6ixInsider`, v2.2.0)

> **WORKSPACE & EVIDENCE-BASED QA PROTOCOL:** Adheres to [~/.gemini/GEMINI.md](file:///Users/nate/.gemini/GEMINI.md). Pass large data via files on disk, visually inspect `*_qa_contact_sheet.png`, `*_broll_semantic_contact_sheet.png`, `episode_contact_sheet.jpg`, `<episode>_opening_20s_preview.mp4`, and `mobile_thumbnail_preview_sheet.png` / `packaging_preview_sheet.jpg` before approving masters (never certify from numeric thresholds alone, and never dump full `.mp4`/`.mov`/`.wav` masters, `.fcpxml`, `.srt`/`.vtt`, or `*_words.json` into chat), and never print secret values.

## 1. Dual-Channel Profiles, 11-Component Design System & DaVinci Resolve Studio 21.2 Suite (`studio_core` v2.2.0)

Both channels run on `studio_core` (`v2.2.0`) with rational frame math (`fractions.Fraction`), clause/breath-boundary V1 cut snapping (`.,;—?!` or `>= 120ms` inter-word gaps within `+/- 0.45s`—zero mid-syllable cuts), semantic keyword B-roll scoring, per-key locked composite SHA-256 `DependencyCache` (`sha256_file` LRU memo + warm `SingleOwnerBrowserWorker` pool), crash-safe `--resume` receipt reloading, Apple Silicon `h264_videotoolbox` / `prores_videotoolbox` hardware encoding, per-segment `faster-whisper` forced alignment (`find_spoken_trigger_sec`) + restraint-first semantic `.srt`/`.vtt` captions (`<= 42` chars/line, max 2 balanced lines, `14–19` CPS, `>= 1.1s` hold, zero orphan trailing articles/prepositions, soft `16:9` tracks & `y: 280..1460` safe-zone `9:16` badges), `--max-tts-cost-usd` Fish Audio budget guard, Pre-TTS quote-safe Green-Icon ad suitability shield, `8:00+` pre-midroll open-loop bridge scoring (`>= 90s` first slot, `125s–165s` cadence, `+/- 45s` sponsor exclusion, `MIDROLL_STUDIO_PASTE.txt`, `cpm_readiness_report.json`), curated `/Volumes/G-DRIVE/Studio_Assets/Audio_Stems/` beds (`1.5s` equal-power loops, `-4.0 dB` extra sponsor ducking, restraint-first `-24` to `-28 dBFS` `A5_Subtle_Foley`), and isolated live DaVinci Resolve Studio `21.2+` conform:

- **`Power In Question` (`profiles/power_in_question.json`)**: Charcoal/Cyan/Amber (`#101820` / `#5AC8D8` / `#EAB25B`) + Resolve 21.2 `#101820` shadow anchor & neutral parchment highlights on SEC/court documents so primary text never tints blue/amber; `3.2s` minimum clip hold; Cold Open `3.4s–4.0s` kinetic hook + `4.8s–6.2s` document-reveal & `3.8s–4.5s` pre-midroll escalation multi-beat `AssetWindowAllocator`; hard pre-TTS `>= 72%` real motion video / `<= 25%` still-cap gate; verbatim `"..."` quote protection; competing-argument fairness; preserved Fish Audio voice ID (`e686ae649ee44f219a108aacba206c1a`).
- **`6ixInsider` (`profiles/six_insider.json`)**: Night/Vice Cyan/Magenta (`#0B0E17` / `#00F0FF` / `#FF2A85`) V1 analytical grade + **100% ungraded Color-bypass pass-through on V3 HUD/evidence overlays and `CONFIRMED` screenshot exhibits**; `2.0s` minimum clip hold; hard `>= 72%` real gameplay/capture video gate; HUD-safe `gaming_screenshot_annotation` and magnified `gaming_zoom_loupe` + coordinate grid; mandatory `CONFIRMED` / `RUMOR` / `INFERENCE` epistemic badges.
- **11 Profile-Driven Components (`studio_core/design_system.py`)**: `lower_third_source_badge`, `quotation_card`, `document_highlight`, `timeline_sequence`, `comparison_matrix`, `map_location_callout`, `numerical_chart`, `chapter_end_card`, `gaming_screenshot_annotation`, `gaming_zoom_loupe`, and `sponsor_disclosure_card` (`tabular-nums`, `blur(14px)` glassmorphism, WCAG AAA contrast).
- **DaVinci Resolve Studio 21.2 High-CPM Conform (`studio_core/renderers.py` + `piq_resolve_subagent/`)**:
  - **6 GPU Fusion `.setting` Macros (`assets/fusion/`)**: `gpu_subtle_push_in`, `gpu_subtle_pull_out`, `gpu_impact_punch`, `gpu_document_rostrum_drift`, `gpu_parallax_pan_right`, and `gpu_six_insider_hud_focus` (overscan-safe cubic `BezierSpline` camera alternation).
  - **Structured Media Pool Smart Sub-Bins**: `01_V1_Spine_Broll`, `02_V2_Archival_Soundbites`, `03_V3_Chromium_Overlays`, and `04_Audio_24bit_Stems`.
  - **5-Color Resolve 21.2 & FCPXML 1.10 Markers**: `Blue` (Chapter Hinge), `Yellow` (`YT_MIDROLL_SLOT` Open-Loop Ad Break + `MM:SS` note), `Cyan` (Primary Source Citation / Verbatim Exhibit), `Purple` (Native Sponsor `+/- 45s` exclusion zone), `Green` (Archival Soundbite Anchor).
  - **Color Science, 5-Track Fairlight Bus & Lossless Deliver**: `Rec.709 Gamma 2.4` + `Optical Flow` (`Enhanced Better`) / `Speed Warp` via `apply_channel_resolve_project_and_color_profile` (preserving any open user project untouched), discrete `A1_Narration`, `A2_Archival_Soundbites`, `A3_Music_Bed`, `A4_Room_Ambience`, `A5_Subtle_Foley` track names, and `48kHz 24-bit` `-14.0 LUFS` / `<= -1.5 dBTP` Deliver passthrough (`NormalizeAudio=False`).

## 2. Primary Operator Commands (`~/.gemini/venv/bin/python -m studio_core.cli`)

1. **Probe Host Hardware, VideoToolbox Encoders, Browsers & Resolve IPC**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli probe --out capability_report.json
   ```
2. **Initialize Clean Allowlisted Git Repo + `/Volumes/G-DRIVE/PIQ_Studio_Suite.git` Mirror**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli init-git --repo-root /Users/nate --bare-remote /Volumes/G-DRIVE/PIQ_Studio_Suite.git
   ```
3. **Scaffold Curated 24-Bit Broadcast Stem Library on G-DRIVE**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli init-stem-library --root /Volumes/G-DRIVE/Studio_Assets/Audio_Stems
   ```
4. **Compile `.docx` or `DirectorBlueprint` + Media Folder (Multi-Beat `AssetWindowAllocator` & Pre-TTS `>= 72%` Real-Video Gate)**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli compile-docx --docx "<script.docx>" --media-dir "<media_dir>" --channel power_in_question --out-spec episode_spec.json
   ~/.gemini/venv/bin/python -m studio_core.cli compile-blueprint --blueprint "<director_blueprint.json>" --media-dir "<media_dir>" --channel power_in_question --out-spec episode_spec.json
   ```
5. **Inject Optional Native Sponsor Read (`sponsor_disclosure_card` + `-4.0 dB` Extra Music Ducking + `+/-45s` Mid-Roll Exclusion)**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli inject-sponsor --spec episode_spec.json --sponsor-name "<Brand>" --offer-headline "<Offer>" --cta-url "<URL>" --promo-code "PIQ" --narration "<Spoken Sponsor Read>" --after-chapter 1
   ```
6. **Pre-TTS 4-Thread Midpoint OCR & Scene B-Roll Audit (`verify-broll`)**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli verify-broll --spec episode_spec.json --out-dir ./qa_broll
   ```
7. **Stage 1 Proxy Review + Fish Spend Cap + `8:00+` Mid-Roll Plan + 20s Opening Clip & Contact Sheets (Default Gate)**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli build --spec episode_spec.json --workspace . --external-drive /Volumes/G-DRIVE --max-tts-cost-usd 2.50
   ```
8. **Sign Off Proxy Review & Build `1080p` Master + Live DaVinci Resolve Studio 21.2 Conform (`--resume` Supported)**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli approve --spec episode_spec.json --workspace . --external-drive /Volumes/G-DRIVE
   ~/.gemini/venv/bin/python -m studio_core.cli build --spec episode_spec.json --workspace . --external-drive /Volumes/G-DRIVE --max-tts-cost-usd 2.50 --resolve-live
   ```
9. **Prune Old Beat Intermediates While Protecting Paid Fish Audio `tts_segment` & Alignment Caches**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli clean-cache --workspace . --max-age-days 14
   ```

## 3. Canonical MS Paint Animation Casts (`Cast 1` – `Cast 4`, `bls_engine` / `ff`)

Always use **Cast 1 – Cast 4** ([`bls_engine/cast_registry.py`](file:///Users/nate/bls_engine/cast_registry.py), [`bls_engine/cast_registry.json`](file:///Users/nate/bls_engine/cast_registry.json), `ff casts`) as the official character rosters for MS Paint animation productions (`640x360 -> 1920x1080` `cv2.INTER_NEAREST`, `1px` freehand splines, `6`-viseme whole-expression redraws, `-14.0 LUFS` Aussie bush soundscape):

- **Cast 1 (`cast_1` — Outback Cryptids, [`bls_engine/lineup_seg1.py`](file:///Users/nate/bls_engine/lineup_seg1.py), Dusty Red-Earth Billabong Clearing)**:
  1. **`MACKA`** — Shaggy slate-grey Bush Yowie in cork-string slouch hat & maroon singlet (deep gravelly baritone).
  2. **`SKINK`** — Turquoise-and-sand thorny devil lizard mutant with brow spikes, uneven yellow eyes & ripped orange hi-vis vest (raspy quick voice).
  3. **`WOMBO`** — Stocky barrel-chested brown wombat bloke in navy shearer singlet with nose Band-Aid & blue tin mug (slow drawl).
  4. **`BINNY`** — Lanky white-and-black bin-chicken ibis mutant with curved dark beak, backwards green servo cap & trackie jacket (dry croak).
- **Cast 2 (`cast_2` — Roadhouse Crew, [`bls_engine/lineup_seg2.py`](file:///Users/nate/bls_engine/lineup_seg2.py), Sun-Baked Highway Servo Diner Counter & Pie Warmer)**:
  5. **`STEVO`** — Sunburnt long-haul truckie with thick horseshoe mo, mullet, speed-dealer sunnies on forehead & blue singlet (booming Aussie bloke).
  6. **`SHAZZA`** — No-nonsense roadhouse fry-cook with tall bleached bun, crooked horn-rim glasses, teal apron & steel tongs (dry deadpan fry-cook).
  7. **`GRUB`** — Rotund warty olive-brown cane-toad mechanic in grease-stained red overalls & wrench (low croaky mutter).
  8. **`FERGO`** — Lanky sun-bleached surfie drifter with dreads, white zinc nose stripe, huge cosmic pupils & purple tie-dye tee (spaced-out surfie drawl).
- **Cast 3 (`cast_3` — Shed Inventors, [`bls_engine/lineup_seg3.py`](file:///Users/nate/bls_engine/lineup_seg3.py), Corrugated-Tin Backyard Shed & Glowing Lawnmower Core)**:
  9. **`BRUCEY`** — Grizzled bush welder with bushy beard, brass welding goggles on forehead & leather apron over red flannel (gritty rumble).
  10. **`ZAPPA`** — Frazzled white cockatoo-mutant inventor with spiky yellow sulphur crest, cracked spectacles & lab coat (twitchy nasal voice).
  11. **`CHOOK`** — Burly square-jawed ex-footy brickie with cauliflower ears, flat-top buzzcut & green-gold hoops jersey (flat baritone).
  12. **`TAZZA`** — Compact scruffy black Tasmanian devil critter with white chest slash, jagged underbite fang & red beanie (gravelly rasp).
- **Cast 4 (`cast_4` — Shire Rivals, [`bls_engine/lineup_seg4.py`](file:///Users/nate/bls_engine/lineup_seg4.py), Suburban Cul-De-Sac Fibro Fence, Wheelie Bin & Gumtree)**:
  13. **`NEVILLE`** — Crusty retired bylaw stickler in khaki safari shirt, sun visor, bushy grey brows & clipboard (clipped grumpy voice).
  14. **`DOUGIE`** — Relaxed bearded dad in terry-towelling yellow bucket hat, sky-blue polo & stubbie in hand (warm slow drawl).
  15. **`KAZZA`** — Deadpan bush-mystic neighbour with wild auburn frizz, crystal pendant & patchwork poncho (calm serene monotone).
  16. **`SWOOP`** — Tall bipedal black-and-white magpie ranger in tiny fluorescent council hi-vis vest & amber stare (metallic Aussie drawl).
