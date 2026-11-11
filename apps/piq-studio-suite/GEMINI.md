# SHARED DUAL-CHANNEL STUDIO ARCHITECTURE (`Power In Question` + `6ixInsider`, v2.1.0)

> **WORKSPACE & QA PROTOCOL:** Adheres to [~/.gemini/GEMINI.md](file:///Users/nate/.gemini/GEMINI.md). Pass large data via files on disk, inspect `*_qa_contact_sheet.png`, `*_broll_semantic_contact_sheet.png`, `<episode>_opening_20s_preview.mp4`, and `mobile_thumbnail_preview_sheet.png` before approving masters, and never print secret values.

## 1. Dual-Channel Profiles (`studio_core`)

Both channels run on `studio_core` (`v2.1.0`) with rational frame math (`fractions.Fraction`), composite SHA-256 `DependencyCache`, Apple Silicon `h264_videotoolbox` / `prores_videotoolbox` hardware encoding, `faster-whisper` word-level forced alignment, curated `/Volumes/G-DRIVE/Studio_Assets/Audio_Stems/` beds, and live DaVinci Resolve Studio `21.2+` conform:

- **`Power In Question` (`profiles/power_in_question.json`)**: Charcoal/Cyan/Amber (`#101820` / `#5AC8D8` / `#EAB25B`); `3.2s` minimum clip hold; hard pre-TTS `>= 72%` real motion video / `<= 25%` still-cap gate; verbatim quote protection; competing-argument fairness without forced financial-scandal CPM jargon; preserved Fish Audio voice ID (`e686ae649ee44f219a108aacba206c1a`).
- **`6ixInsider` (`profiles/six_insider.json`)**: Night/Vice Cyan/Magenta (`#0B0E17` / `#00F0FF` / `#FF2A85`); `2.0s` minimum clip hold; hard `>= 72%` real gameplay/capture video gate; HUD-safe `gaming_screenshot_annotation` and magnified `gaming_zoom_loupe` + coordinate grid; mandatory `CONFIRMED` / `RUMOR` / `INFERENCE` epistemic badges.

## 2. Primary Operator Commands (`~/.gemini/venv/bin/python -m studio_core.cli`)

1. **Initialize Clean Allowlisted Git Repo + `/Volumes/G-DRIVE/PIQ_Studio_Suite.git` Mirror**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli init-git --repo-root /Users/nate --gdrive-remote /Volumes/G-DRIVE/PIQ_Studio_Suite.git
   ```
2. **Scaffold Curated 24-Bit Broadcast Stem Library on G-DRIVE**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli init-stem-library --root /Volumes/G-DRIVE/Studio_Assets/Audio_Stems
   ```
3. **Compile `.docx` + Media Folder (Hard `>= 72%` Real-Video Gate Pre-TTS)**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli compile-docx --docx "<script.docx>" --media-dir "<media_dir>" --channel power_in_question --out-spec episode_spec.json
   ```
4. **Stage 1 Proxy Review + 20s Opening Clip + Semantic B-Roll & QA Contact Sheets (Default Gate)**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli build --spec episode_spec.json --workspace . --external-drive /Volumes/G-DRIVE
   ```
5. **Sign Off Proxy Review & Build `1080p` Master + Live DaVinci Resolve Studio 21.2 Conform**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli approve --spec episode_spec.json --workspace . --external-drive /Volumes/G-DRIVE
   ~/.gemini/venv/bin/python -m studio_core.cli build --spec episode_spec.json --workspace . --external-drive /Volumes/G-DRIVE --resolve-live
   ```
6. **Prune Old Beat Intermediates While Protecting Paid Fish Audio `tts_segment` WAVs**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli clean-cache --workspace . --max-age-days 14
   ```
