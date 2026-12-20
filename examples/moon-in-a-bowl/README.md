# Moon in a Bowl editing template

Start the next episode by copying `next-episode.example.json`. Give it a title, choose the sections you want, and bind each picture or sound slot to a file in your asset library. The template comes from the 14-minute edit of *The Second Look*. It contains 16 sections, 85 shots, 32 painting slots and 12 illustration slots.

## Build a cut

Use Python 3.13 in the Video Studio environment, OpenCV, and FFmpeg with libass. The repository already provides the timeline schema and FCPXML exporter. For a Studio checkout with uv, run this command from the checkout. Set the paths to the kit and to your media drive first.

```sh
uv run --with opencv-python-headless python "$KIT/build.py" "$KIT/next-episode.example.json" \
  --cache "$MEDIA_DRIVE/Moon in a Bowl/plate-cache" \
  --out "$MEDIA_DRIVE/Moon in a Bowl/After the Rain" --render
```

Set `FFMPEG_BINARY` to a local FFmpeg with the `ass` filter if your default build lacks it. Keep `ffprobe` on the executable path. Choose a fresh output directory for each edit and reuse the cache directory across projects.

## What to change

| Edit | Where to change it |
|---|---|
| Episode name, ordered sections, captions and marker cues | The episode JSON |
| Replace a painting, insert or sound mix everywhere it appears | Set `bind` to another library slot or supply a new `assets` entry |
| Retime a section | Set its `frames`. The cuts scale on the 24 fps clock |
| Cut on a particular word or sound | Set `cut_frames` for that shot. The value is a frame inside that section |
| Reuse or reorder a section | Add another entry to `sections` with the same `use` value |
| Reposition a shot | Edit its `camera.from` and `camera.to` triplets in a copy of the template. Each contains zoom, horizontal focus, and vertical focus. Focus runs from 0 to 1 |
| Change the series title, fonts or coordinates | Edit `typography`. Title positions use the 1920 × 1080 canvas |
| Change a film burn, LUT or grain | Rebind the matching library asset. The LUT slot expects a Rec.709-input cube with the intended print strength baked in. The grain slot expects a neutral-gray, high-pass luma plate at 24 fps |
| Change the voice or music | Bind `mix` to the new episode's finished audio and set `use_mix` to true. A mix must cover the full cut |
| Move a library to another drive | Edit `asset_root` in its JSON. Paths in the library resolve from that root. A supplied SHA-256 pins file content |

The opening lasts 18 frames. Dissolves use 14 frames and cosine easing. A burn uses the same dissolve with a screened light plate. Film grain follows the global frame clock across cuts. Each shot's content key includes its source art, camera path, grading assets, transition and grain phase. A title or caption edit reuses the camera plates.

## Outputs

- `edit.fcpxml` opens the individual graded camera shots on an editable cut timeline. Section, cut and user cues appear as markers. The optional sound mix uses a separate audio lane with its source channel count and sample rate.
- `timeline.json` uses Studio's existing v1 timeline format. All video and audio assets live alongside it.
- `composition.json` records shot parameters and file fingerprints. `signals.json` gives each cue an exact output frame.
- `titles.ass` keeps the episode name and caption styling editable. `captions.srt` carries the episode's caption timing. FCPXML carries markers and precomposed camera plates. Import the SRT as a subtitle track for a native edit.
- `preview.mp4` contains the titles, captions, look and selected mix when you specify `--render`.

Copy `library.example.json` to `local-library.json` and fill in the paths and licenses. The private delivery kit includes a bound library for the production Mac. The template and episode files contain editable settings. Keep the license and credit with each replacement asset. The worked example uses “In Memoriam” by Onycs, under CC BY 3.0. See the accompanying music credit.
