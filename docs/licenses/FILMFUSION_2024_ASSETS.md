# FilmFusion 2024 effects library: rights attestation

| Field | Value |
|---|---|
| Owner | Connor O'Dea |
| Attestation | Connor attests that he holds commercial licenses for every asset in this library, covering use in rendered videos that customers publish commercially. |
| Date decided | 2026-10-24 |
| Manifest license id | `attested-by-owner-2026-10-24` |
| Source (read-only) | `/Volumes/ToshibaODEA/FilmFusion-legacy-2024/drive` (his 2024 FilmFusion / VIDMATION / VIDEO_AUTOMATION working drive) |
| Pack (not in git) | Built by `scripts/effects_pack.py`; local `/Volumes/ToshibaODEA/agent-runs/legacy-effects/pack`, server `/opt/video-studio/effects` |
| Provenance | `src/video_studio/assets/effects-manifest.json` (committed copy of the pack manifest) |

This is the owner's attestation, recorded as given. It is not a license audit: the original purchase
receipts and license texts are not in this repository. If a rights-holder objects to an asset, follow the
takedown process in `docs/MEDIA_RIGHTS.md` and remove the asset from the pack (rebuild + `scripts/sync_effects.sh`).

## What is used

| Kind | Count | From | How it is used |
|---|---|---|---|
| transition | 21 | `FILM_FUSION/{TRANSITIONS,TRAN+SFX}`, `VIDMATION/overlays/Transitions`, `PYTHON/VIDEO-AUTOMATION/transitions`, `FILM_FUSION/OVERLAYS/Film Burn Transition 2.mp4` | Blended over the picture at scene cuts (film burns and flashes: screen; film-gate mattes: multiply) |
| overlay | 12 | `FILM_FUSION/OVERLAYS`, `VIDMATION/overlays/Film Matte`, `VIDEO_AUTOMATION/grain:scratch_overlay` | Grain, dust, damaged film, VHS noise and film frames looped over the whole video |
| sfx | 2 | `FILM_FUSION/SFX`, audio of `FILM_FUSION/TRAN+SFX/resized_60fps_transition+sfx.mp4` | Transition sounds and intro hits, mixed under the narration |
| music | 1 | `FILM_FUSION/BG_MUSIC/dark_meditations.mp3` (1 h) | Ducked background bed; each job starts at a different point in the track |
| lut | 57 | every `*.cube` under `FILM_FUSION/MOTION TEMPLATES/LUTS` (Cinematic Tones, Pastel Color Grades, Vintage LUTs) | Colour grade (ffmpeg `lut3d`) |
| font | 114 | `FILM_FUSION/FONTS`, `PYTHON/VIDEO-AUTOMATION/FONTS` (duplicates) | Caption font (a curated subset per template) |

Not used: stock and processed footage, `_OUTPUT`, `ZOOM.IN-FOOTAGE`, and the DaVinci/Motion template formats
(`.moef`, Motion titles). Three files are skipped as re-encodes of other files (listed under `skipped` in the
manifest). Every other duplicate is removed by sha256 and listed under the kept entry's `also_at`.

## Rules

- Asset files never go into git (size and rights). Only the manifest is committed.
- `docs/design/effects/*.jpg` are frames taken from our own test renders that use these assets (derived
  render frames, covered by this attestation). They are not asset files; asset files themselves never go in git.
- Each manifest entry records: id, kind, original relative path, source sha256, pack-file sha256, duration,
  size and license.
- Every rendered job records the effect assets it used (id, pack path, sha256, license) in its timeline,
  so any output can be traced back to the original library file.
