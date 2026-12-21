# kokoro-tts-sidecar

Standalone text-to-speech sidecar for video_studio. It runs as its own
process so the main application never imports kokoro-onnx and the GPL-3
dependency chain underneath it (phonemizer). Protocol: one JSON object on
stdin, one JSON line on stdout, exit code 0 on success and 1 on failure.

## License

This sidecar is GPL-3.0-or-later because kokoro-onnx imports phonemizer
(GPL-3). video_studio stays independent by executing this program as a
separate process over pipes; never import this package from the main
codebase.

## Requirements

- Python 3.11-3.13 and [uv](https://docs.astral.sh/uv/)
- espeak-ng, required by phonemizer: `apt-get install espeak-ng`
  (macOS: `brew install espeak-ng`)

## One-time model download

Both files come from the `model-files-v1.0` release of
[thewh1teagle/kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx):

```bash
mkdir -p models
curl -L -o models/kokoro-v1.0.onnx \
  https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx
curl -L -o models/voices-v1.0.bin \
  https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin
```

## Run

```bash
uv sync
uv run synth.py <<JSON
{"text": "Hello from video_studio.", "out": "$PWD/hello.wav", "voice": "af_heart",
 "speed": 1.0, "lang": "en-us", "model": "$PWD/models/kokoro-v1.0.onnx",
 "voices": "$PWD/models/voices-v1.0.bin", "sample_rate": 24000}
JSON
```

The parent service invokes it the same way, e.g.
`["uv", "run", "--project", "/srv/video_studio/services/kokoro_tts", "synth.py"]`
with the request JSON written to stdin, then parses the single stdout line.

## Request fields

| field       | type  | required | notes                                          |
| ----------- | ----- | -------- | ---------------------------------------------- |
| text        | str   | yes      | 1-2000 characters                              |
| out         | str   | yes      | absolute WAV path; parent directory must exist |
| model       | str   | yes      | absolute path to kokoro-v1.0.onnx              |
| voices      | str   | yes      | absolute path to voices-v1.0.bin               |
| voice       | str   | no       | default `af_heart`                             |
| speed       | float | no       | 0.25-4.0, default 1.0                           |
| lang        | str   | no       | e.g. `en-us` (default), `en-gb`                |
| sample_rate | int   | no       | target rate in Hz, default 24000 (native)      |

## Output

stdout carries exactly one JSON line:

- success: `{"ok": true, "frames": <int>, "sample_rate": <int>}` and exit 0
- failure: `{"ok": false, "error": "<message>", "retryable": <bool>}` and exit 1

`frames` is the number of 16-bit samples in the file. Audio is mono 16-bit
PCM WAV, linearly resampled to `sample_rate`, clipped to [-1, 1] and written
atomically (temp file in the destination directory, then rename). Engine
output is rerouted to stderr, so stdout can be parsed directly.
