# Upload → captioned short: render evidence (2026-10-24)

Frames are from real renders through the local API (`video-studio caption <file> --style …`). The MP4s are in
`/Volumes/ToshibaODEA/agent-runs/upload-captions/samples` (not in git).

## Test assets (public domain; not committed)

| File | Source | License |
|---|---|---|
| `scott_kelly.webm` (53.8 s, 1280×720) | https://commons.wikimedia.org/wiki/File:Astronaut_Scott_Kelly_Speaks_Out_Against_Bullying.webm | Public domain (NASA, US federal government work) |
| `iss_resilience.webm` (91.6 s, 1280×720) | https://commons.wikimedia.org/wiki/File:A_Message_of_Resilience_from_the_International_Space_Station.webm | Public domain (NASA) |
| `e2e_scott_kelly_16s.mp4` | seconds 6–22 of `scott_kelly.webm` (Playwright upload test) | Public domain (NASA) |

## Results (ffprobe)

| Sample | Style | Source | Output | Removed | Captions |
|---|---|---|---|---|---|
| Scott Kelly | `pop` | 53.8 s | 37.37 s, 1080×1920 h264/yuv420p + aac | 16.5 s (6.1 s intro, 6.5 s outro, 10 pauses) | 48 cues |
| ISS crew | `sweep` | 91.6 s | 55.03 s, 1080×1920 h264/yuv420p + aac | 36.6 s (26.4 s music/title outro, 9.3 s pauses) | 48 cues |
| Scott Kelly | `emoji` + custom hook | 53.8 s | 37.37 s, 1080×1920 h264/yuv420p + aac | 16.5 s | 48 cues |

## Frames

| Hook (0.8 s) | Mid | Late |
|---|---|---|
| ![](pop-hook.jpg) | ![](pop-zoom.jpg) | ![](pop-late.jpg) |
| ![](sweep-hook.jpg) | ![](sweep-mid.jpg) | ![](sweep-late.jpg) |
| ![](emoji-hook.jpg) | ![](emoji-mid.jpg) (warning icon on "stop") | ![](emoji-late.jpg) |

Checked by eye: the hook card sits above the head (it was over the head in the first pass, so it was moved up),
the 9:16 crop keeps the speaker centred, key words are accent-coloured, the karaoke fill stops mid-word, and the
emoji icon bounces above the line.
