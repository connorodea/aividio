# SHARED DUAL-CHANNEL STUDIO ARCHITECTURE (`Power In Question` + `6ixInsider`)

> **WORKSPACE & QA PROTOCOL:** Adheres to [~/.gemini/GEMINI.md](file:///Users/nate/.gemini/GEMINI.md). Pass large data via files on disk, inspect low-resolution QA contact sheets (`*_qa_contact_sheet.png`) and mobile packaging preview sheets (`mobile_thumbnail_preview_sheet.png`) before certifying masters, and never print secret values.

## 1. Dual-Channel Profiles (`studio_core`)

Both channels run on the shared `studio_core` engine with versioned profiles (`v2.0.0`), rational frame math (`fractions.Fraction`), composite SHA-256 `DependencyCache`, single-owner browser rendering (`SingleOwnerBrowserWorker`), and backward-compatible `piq_*` adapters:

- **`Power In Question` (`profiles/power_in_question.json`)**: Balanced, attributed political and documentary reporting; Charcoal/Cyan/Amber (`#101820` / `#5AC8D8` / `#EAB25B`); `3.2s` minimum clip hold; readable primary documents (`intentional_still_hold=True` allowed without artificial zoom); verbatim quote protection; competing-argument fairness without forced financial-scandal CPM jargon; preserved Fish Audio voice ID (`e686ae649ee44f219a108aacba206c1a`).
- **`6ixInsider` (`profiles/six_insider.json`)**: GTA/gaming coverage; Night/Vice Cyan/Magenta (`#0B0E17` / `#00F0FF` / `#FF2A85`); `2.0s` minimum clip hold; HUD-safe `gaming_screenshot_annotation` callouts (`minimap` and top-right HUD protected); mandatory `CONFIRMED`, `RUMOR`, and `INFERENCE` epistemic status badges and footage provenance classes (`OFFICIAL_TRAILER`, `OFFICIAL_SCREENSHOT`, `CAPTURED_GAMEPLAY`, `MODDED_OR_RECONSTRUCTED`, `ILLUSTRATIVE_BROLL`).

## 2. Primary CLI Commands (`~/.gemini/venv/bin/python -m studio_core.cli`)

1. **Probe Hardware, Storage Mounts, FFmpeg Encoders & DaVinci Resolve**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli probe --out capability_report.json
   ```
2. **Compile `.docx` + Media Folder to Validated `EpisodeSpec` (Flags Evidence Gaps Before TTS)**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli compile-docx \
     --docx "<script.docx>" \
     --media-dir "<media_dir>" \
     --channel power_in_question \
     --out-spec episode_spec.json
   ```
3. **Fast `960x540` Proxy Preview Build**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli build \
     --spec episode_spec.json \
     --workspace ./workspace \
     --proxy-review
   ```
4. **Full `1080p` Master + `9:16` Short + 5-Track `A1..A5` Stems + FCPXML 1.10 + Live Resolve Conform**:
   ```bash
   ~/.gemini/venv/bin/python -m studio_core.cli build \
     --spec episode_spec.json \
     --workspace ./workspace \
     --external-drive /Volumes/G-DRIVE \
     --resolve-live
   ```
5. **Automated Self-Test & Observable Regression Suite (`13` Test Suites / `15` Scenarios)**:
   ```bash
   ~/.gemini/venv/bin/python -m piq_engine
   ~/.gemini/venv/bin/python -m unittest discover -s tests -v
   ```

## 3. Core Release vs. Optional Post-Release Jobs

- **Core Release**: English `1080p` master (`.mp4`), post-splice aligned `.en.srt` & `.en.vtt`, 5 discrete 24-bit WAV stems (`A1_narration`, `A2_interviews`, `A3_music`, `A4_ambience`, `A5_sfx`), FCPXML 1.10 conform timeline (`*_canonical.fcpxml`), QA receipt + contact sheet, and 3 truthful thumbnail/title hypotheses (`mobile_thumbnail_preview_sheet.png`).
- **Optional Jobs**: Companion `9:16` Short (`--companion-short` / `OutputRequests.companion_short`), foreign localization (`blocked` cleanly unless a real translation provider and native target-language voices are configured — never glossary-swapped or pitch-shifted), and YouTube Data API v3 draft staging (Thumbnail Test & Compare, interactive End Screens, and comment pinning are documented as manual YouTube Studio UI steps in `youtube_operations_status.json`).

## 4. PERMANENT ANTI-REFERENCE & QUALITY BAN LIST (`Power In Question`)

> **LOCKED USER MANDATE:** The legacy render [`/Volumes/G-DRIVE/Releases/Pete_Hegseth_Impeachment_War_Powers/pete_hegseth_impeachment_war_powers_Master_1080p.mp4`](file:///Volumes/G-DRIVE/Releases/Pete_Hegseth_Impeachment_War_Powers/pete_hegseth_impeachment_war_powers_Master_1080p.mp4) (`The $4.2B Secret Wall Street Buried in Plain Sight - SEC Investigation`) is permanently logged as an **Anti-Reference** of what must NEVER be produced again for `Power In Question`.

Specifically prohibited forever:
1. **No Repetitive `rostrum_exhibit` Document Cards:** Never fill an episode with repetitive auto-generated text/document cards (the rejected render had 289 `rostrum_exhibit` clips out of 312 total slots) or cycle archival clips via modulo (`% len(...)`).
2. **No Random Uncontextualized Text or Unmotivated Graphics at ~20s:** Every graphic must be a profile-driven `studio_core` component (`lower_third_source_badge`, `evidence_card`, `quote_callout`, `timeline_step_card`, `comparison_table`, `chapter_title_card`, `epistemic_badge`) tied to a specific `ShotDecision` and `ClaimRecord`.
3. **No Bugged Countdown Timers or Broken Fusion Nodes at `00:00:00:00`:** Never insert unverified Fusion countdown timers or placeholder text nodes that glitch at timeline start.
4. **No Unmotivated Cuts or Arbitrary 5.0s Equal-Length Slicing:** Every cut must align to narration sentence/clause boundaries (`CanonicalTimelinePlanner`) and satisfy the channel's `3.2s` minimum clip hold (`power_in_question`).
5. **No Cross-Project Asset Contamination:** Never pull assets or scripts from `/Volumes/G-DRIVE/Projects/2D Automations` (`bls_engine`).
6. **No Hardcoded Wall Street Scandal Titles on Non-Financial Topics:** Titles and packaging (`TruthfulPackagingEngine`) must reflect the actual episode claims and competing arguments (`forbid_forced_scandal_framing=True`).

