# Record yourself with Cap (`video-studio record`)

`video-studio record` records your screen and camera with Cap, then makes an MP4 and sends it to FilmFusion as
source footage. One command, no settings:

```bash
video-studio record                 # 3-second countdown, then record your main screen, camera and microphone
# ... press Enter to stop ...        # the recording is saved, turned into an MP4 and uploaded
# Next, tidy it up: video-studio caption <file>.mp4 --open
```

- `--no-screen` records the camera only. `--screen`, `--camera` and `--mic` pick other devices (the ids and names come
  from `cap record screens|cameras|mics --json`).
- `video-studio record import <file>` sends a recording you already made. A `.cap` project is exported to an MP4 first;
  an `.mp4` (or `.mov`, `.m4v`) is uploaded as it is. Recordings made with `caprec` work the same way.
- Recordings are saved to `~/Movies/Cap` (set `VS_RECORD_DIR` to change it). The MP4 sits next to the `.cap` file.
- If Cap is not installed, the command says so and gives the download link (https://cap.so/download).

Cap is found in this order: `VS_CAP_BIN`, then `~/.cap/bin/cap`, then `cap` on your PATH. Install Cap from
https://cap.so/download; nothing else needs setting up.

## License boundary

Cap is AGPL-3.0, with its MIT-licensed `cap-camera*` and `scap-*` crates the exception. FilmFusion does not copy,
vendor, link or import any Cap code. The integration is one subprocess call per step: the `cap` program that you
install separately is started with an argument list, and its JSON output is read. The recording is a file on your
disk, handed to our uploads endpoint like any other video. Nothing here changes Cap's license, and Cap's code is
not part of this repository or its distribution. The audit row is in `docs/P0_LICENSE_AUDIT.md`.
