# FilmFusion effects

Video Studio can give each video a hand-made look from Connor's 2024 FilmFusion library: film-burn and film-gate
transitions with their sounds, grain/dust/VHS/film-frame textures, colour-grade LUTs, caption fonts, SFX hits and a
ducked music bed. Rights: owner-attested (`docs/licenses/FILMFUSION_2024_ASSETS.md`).

## Pieces

| Piece | Where | Notes |
|---|---|---|
| Library (read-only source) | `/Volumes/ToshibaODEA/FilmFusion-legacy-2024/drive` | Never modified |
| Pack builder | `scripts/effects_pack.py` | Dedupe (sha256), normalise to 1080x1920 30 fps / 48 kHz, stable ids, manifest |
| Pack | `/Volumes/ToshibaODEA/agent-runs/legacy-effects/pack` (local), `/opt/video-studio/effects` (server) | ~150 MB, not in git |
| Manifest copy | `src/video_studio/assets/effects-manifest.json` | Committed; provenance for every asset |
| Runtime | `src/video_studio/effects.py` | Load pack, plan per job, build the ffmpeg graph |
| Templates | `src/video_studio/templates.py` (`EffectsSpec`) | Candidate pack ids per effect type |
| Server sync | `scripts/sync_effects.sh` | Assets first, manifest last, no deletes |

## Turning it on

```bash
uv run python scripts/effects_pack.py        # build or update the pack (cached; first build ~10 min)
export VS_EFFECTS_DIR=/Volumes/ToshibaODEA/agent-runs/legacy-effects/pack
```

`VS_EFFECTS_DIR` empty (the default) = effects off: offline mode and the tests render plain videos.
With Docker, set `VS_EFFECTS_HOST_DIR` to the pack and add the override:
`docker compose -f compose.yaml -f compose.effects.yaml up -d` (mounts it read-only at `/effects`).

## How a job gets its look

1. The template's `EffectsSpec` lists candidate ids (e.g. four vintage LUTs, three fonts, eleven transitions).
2. At the timeline stage, `plan_effects` picks one of each with an RNG seeded by the job id, puts a transition
   on every scene cut (centred on the cut, never overlapping), pairs each with its own sound or a template
   SFX, and picks a start point in the music track. Same job = same look on retries; different jobs differ.
3. The plan is stored in `timeline.json` (`effects`), with each asset's pack path, sha256 and license.
4. The renderer grades the base video (`lut3d`, optional strength), blends one transition track per blend
   mode (screen over black, multiply over white), loops each texture with its blend mode and opacity, then
   draws the captions on top in the chosen font. Audio: narration + SFX + music ducked by the narration
   (`sidechaincompress`), with a limiter just under 0 dBFS. ffmpeg timeout and thread caps are unchanged.

Blend modes come from the pack: a clip with a dark median frame adds light (screen), a bright one takes light
away (multiply: film-gate mattes), a mid-grey texture uses overlay; RGBA stills composite with alpha.

## Failure behaviour

| Situation | Result |
|---|---|
| `VS_EFFECTS_DIR` unset | No effects, no warning |
| Pack directory or manifest missing/unreadable | Plain render, warning |
| A pack file missing at planning time | That candidate is skipped, warning |
| A pack file missing at render time (timeline already planned) | That effect is left out, warning |
| Caption font cannot be loaded | Bundled DejaVu font, warning |

## Templates

| Template | Look |
|---|---|
| `vintage-film` | Warm vintage LUT, 16mm grain + dust + 8mm frame, film-burn and film-gate transitions with a projector click, cream captions, music bed |
| `vhs` | VHS noise + chromatic bleed, glitch transitions with a whoosh, magenta grade, chunky pink captions |
| `cinematic` | Teal/orange cinematic LUT, fine grain, film flashes with a whoosh, bold clean captions, ducked score |
| `calm` (light) | Pastel grade at 60 %, fine grain, quiet music bed, rounded font |
| `minimal` (light) | Cinematic grade at 50 %, fine grain |

`bold` and `karaoke` are unchanged.

## Updating the library

Add files under the library's existing folders, rebuild, commit the refreshed manifest copy, then sync.
Ids come from file names, so existing ids stay stable. Re-encodes of another file must be listed in
`REENCODES` in `scripts/effects_pack.py` (sha256 cannot detect them).
