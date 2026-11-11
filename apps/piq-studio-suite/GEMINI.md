# SHARED DUAL-CHANNEL STUDIO ARCHITECTURE (`Power In Question` + `6ixInsider`, v2.2.0)

> **WORKSPACE & QA PROTOCOL:** Adheres to [~/.gemini/GEMINI.md](file:///Users/nate/.gemini/GEMINI.md). Pass large data via files on disk, inspect `*_qa_contact_sheet.png`, `*_broll_semantic_contact_sheet.png`, `<episode>_opening_20s_preview.mp4`, and `mobile_thumbnail_preview_sheet.png` before approving masters, and never print secret values.

## 1. Dual-Channel Profiles & 11-Component Design System (`studio_core` v2.2.0)

Both channels run on `studio_core` (`v2.2.0`) with rational frame math (`fractions.Fraction`), per-key locked composite SHA-256 `DependencyCache`, crash-safe `--resume` receipt reloading, Apple Silicon `h264_videotoolbox` / `prores_videotoolbox` hardware encoding, per-segment `faster-whisper` word-level forced alignment (`find_spoken_trigger_sec`), `--max-tts-cost-usd` Fish Audio budget guard, Pre-TTS quote-safe Green-Icon ad suitability shield, `8:00+` mid-roll ad-break planning (`MIDROLL_STUDIO_PASTE.txt`), curated `/Volumes/G-DRIVE/Studio_Assets/Audio_Stems/` beds (`-4.0 dB` extra sponsor ducking), and isolated live DaVinci Resolve Studio `21.2+` conform:

- **`Power In Question` (`profiles/power_in_question.json`)**: Charcoal/Cyan/Amber (`#101820` / `#5AC8D8` / `#EAB25B`); `3.2s` minimum clip hold; Cold Open `3.4s–4.2s` hook slicing + `4.5s–6.5s` body multi-beat `AssetWindowAllocator`; hard pre-TTS `>= 72%` real motion video / `<= 25%` still-cap gate; verbatim `"..."` quote protection; competing-argument fairness; preserved Fish Audio voice ID (`e686ae649ee44f219a108aacba206c1a`).
- **`6ixInsider` (`profiles/six_insider.json`)**: Night/Vice Cyan/Magenta (`#0B0E17` / `#00F0FF` / `#FF2A85`); `2.0s` minimum clip hold; hard `>= 72%` real gameplay/capture video gate; HUD-safe `gaming_screenshot_annotation` and magnified `gaming_zoom_loupe` + coordinate grid; mandatory `CONFIRMED` / `RUMOR` / `INFERENCE` epistemic badges.
- **11 Profile-Driven Components (`studio_core/design_system.py`)**: `lower_third_source_badge`, `quotation_card`, `document_highlight`, `timeline_sequence`, `comparison_matrix`, `map_location_callout`, `numerical_chart`, `chapter_end_card`, `gaming_screenshot_annotation`, `gaming_zoom_loupe`, and `sponsor_disclosure_card`.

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
