# Third-party notices

Video Studio includes code adapted from the projects below. Each adapted file names its source in a header
comment. Runtime dependencies and their licenses are listed in [docs/P0_LICENSE_AUDIT.md](docs/P0_LICENSE_AUDIT.md).

## Anthropic Python SDK (dependency, no code included)

- Source: https://github.com/anthropics/anthropic-sdk-python, MIT License. Used by `video_studio.agent`, which is off by
  default. `scripts/license_check.py` covers it and everything it pulls in.

## LangGraph and LangSmith (dependencies, no code included)

- Sources: https://github.com/langchain-ai/langgraph and https://github.com/langchain-ai/langsmith-sdk, MIT License.
  LangGraph runs the production planning roles. LangSmith tracing is disabled for the production graph.

## MCP Python SDK (optional dependency, no code included)

- Source: https://github.com/modelcontextprotocol/python-sdk, MIT License. Installed only by the `mcp` extra for
  `video-studio-mcp`; not in the Docker images. Audited 2026-10-31 at 1.30.0: its dependencies are MIT, BSD-3-Clause,
  Apache-2.0 or PSF-2.0 (`scripts/license_check.py` passes).

## clipsmachine (bundled, first-party)

- Source: https://github.com/connorodea/clipsmachine-cli at commit 85e1ae4, written for this project and owned by
  the same author. Bundled as `src/clipsmachine` and the `clipsmachine` script that `video_studio.clippingpro` runs.

## yt-dlp (optional dependency, no code included)

- Source: https://github.com/yt-dlp/yt-dlp, The Unlicense (public domain). Installed only by the `clips` extra; used
  by `clipsmachine` to fetch a source video from a URL.

## Strawberry GraphQL (dependency, no code included)

- Source: https://github.com/strawberry-graphql/strawberry, MIT License, Copyright (c) 2018 Patrick Arminio.
  Used by `video_studio.gql` for the `/v1/graphql` endpoint (`strawberry-graphql[fastapi]`). Its SDL export is
  `docs/graphql/schema.graphql`. `scripts/license_check.py` covers it and everything it pulls in.

## Voicebox (integrated over HTTP, no code included)

- Source: https://github.com/jamiepine/voicebox (fork https://github.com/connorodea/voicebox) at commit
  `8af7efe62fab8d33e2a5dfbedabaa45f68a5184f`, MIT License, Copyright (c) 2026 Voicebox Contributors.
- Video Studio calls a Voicebox server that each tenant runs themselves, through its REST API
  (`src/video_studio/providers/voicebox.py`). No Voicebox code, models or assets are copied or distributed.
  Details: [docs/VOICEBOX.md](docs/VOICEBOX.md)

## MoneyPrinterTurbo

- Source: https://github.com/harry0703/MoneyPrinterTurbo at commit `6992380c5e82f07f3e1fc46b90927b6f1c655407`
- Adapted into: `src/video_studio/script_text.py` (from `app/utils/utils.py`, `app/models/const.py`),
  `src/video_studio/providers/pixabay.py` (from `app/services/material.py`)
- No assets (music, fonts, images) were taken. Details: [docs/integrations/MONEYPRINTERTURBO.md](docs/integrations/MONEYPRINTERTURBO.md)

```
MIT License

Copyright (c) 2024 Harry

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## shadcn/ui

- Source: https://github.com/shadcn-ui/ui; adapted Card component in `web/app/components/SettingsCard.tsx`.

```
MIT License

Copyright (c) 2023 shadcn

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

```

## d3 (vendored, graphics renderer)

- Source: https://github.com/d3/d3 release v7.9.0, `dist/d3.min.js`, ISC License. Copyright 2010-2023 Mike Bostock.
- Vendored at `src/video_studio/graphics/vendor/d3.min.js` with its licence in `vendor/d3.LICENSE`. Inlined into the
  `bar_chart_d3` scene template by `video_studio.graphics.render`. Licence checked before vendoring (ISC is permissive).

## three.js (vendored, graphics renderer)

- Source: https://github.com/mrdoob/three.js release r158, `build/three.min.js`, MIT License. Copyright 2010-2023
  three.js authors.
- Vendored at `src/video_studio/graphics/vendor/three.min.js` with its licence in `vendor/three.LICENSE`. Inlined into
  the `three_title`, `pixel_magnifier_v1`, and `model3d_shot` scenes by `video_studio.graphics.render` and
  `video_studio.graphics.model3d_shot`. Licence checked before vendoring (MIT).

## Sculta (external GPL-3.0-or-later tool, unmodified subprocess only — no code included)

- Source: https://github.com/wrong-nebula/sculta, GNU General Public License v3.0 or later (`GPL-3.0-or-later`),
  Copyright wrong-nebula.
- Pinned release: `v0.4.6` (`sculta-3d@0.4.6`).
- Checksums (SHA-256):
  - npm WASM package `sculta-3d-0.4.6.tgz` (`https://registry.npmjs.org/sculta-3d/-/sculta-3d-0.4.6.tgz`):
    `b9b839d7802572881ad0e5f0371e60c4f2e6b358c25f07c55e58190100a53420`
    (npm integrity `sha512-RX7CRVzm3YJAaUkHTI7aRFLA+DwK/mBAJDiuO6fm9vUTT/U7Yosb4D7TSc0BLl2ytF/lDrQ+Mni5nTBeM0BETw==`)
  - Linux `x86_64` musl release (`forma-linux-x86_64-musl.tar.gz` at tag `v0.4.6`):
    `28716daf052b2cbb61773b75af420fb7f5ccf04e3617fb230baa583d2966fcd4`
  - Linux `aarch64` musl release (`forma-linux-aarch64-musl.tar.gz` at tag `v0.4.6`):
    `834b47f404d839d8c5e87c5c0948fba8868d5cf6e2d9c7588976b7ae2a8a8e51`
- License boundary: Video Studio NEVER vendors, copies, links, or imports any Sculta source or binary into the
  `video_studio` Python package. `src/video_studio/sculta.py` invokes an unmodified external Sculta binary (or the
  pinned `sculta-3d` CLI via Node, or an operator-run `sculta-server` over HTTP) as a separate sandboxed subprocess
  over CLI/stdin. The child is not network-isolated: only proxy variables are blackholed. Installed in `/opt/sculta` inside the container image outside `/app` and `/opt/venv`.
  Details: [docs/3D.md](docs/3D.md).

## KaTeX (vendored, graphics renderer)

- Source: https://github.com/KaTeX/KaTeX release v0.16.22 (npm `katex@0.16.22`), MIT License. Copyright (c) 2013-2020
  Khan Academy and other contributors.
- Vendored at `src/video_studio/graphics/vendor/katex.min.js`, `katex.min.css` (woff2 sources only) and
  `vendor/katex-fonts/*.woff2`, with its licence in `vendor/katex.LICENSE`. Inlined into the `math_explainer` scene
  template by `video_studio.graphics.render`; fonts are embedded as data URIs. See `docs/P0_LICENSE_AUDIT.md` for the
  open font-terms item.

## Playwright & Chromium Headless Shell (subprocess driver, no code included)

- Source: https://github.com/microsoft/playwright at `@playwright/test@1.64.1`, Apache License 2.0, Copyright Microsoft
  Corporation; Chromium Headless Shell, BSD-3-Clause License, Copyright The Chromium Authors.
- Installed in `/opt/playwright` inside the container image and driven as an isolated Node subprocess by
  `video_studio.graphics.render` (`capture.mjs`); no Playwright or Chromium code is copied or imported into Python.

## Inter (via @fontsource-variable/inter)

- Source: https://github.com/rsms/inter, packaged by https://fontsource.org
- License: [SIL Open Font License 1.1](web/public/licenses/inter-OFL.txt)
- Use: self-hosted web font for the dashboard (`web/`); no runtime request to a font CDN.

## Claude Motion scene transitions

Studio adapts the smoothstep in `src/lib.ts` and the expanding iris in `src/EffortVideo.tsx` to native FFmpeg expressions. The integration uses the MIT-licensed technique and does not bundle Remotion, fonts, audio or example media. [Pinned Claude Motion source](https://github.com/whaleyxbt/claude-motion/tree/6f80380b91858dad66524a5b34e027dad656d538)

```text
MIT License

Copyright (c) 2026 whaleyxbt

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## VideoLingo

- Source: https://github.com/Huanshere/VideoLingo (fork https://github.com/connorodea/VideoLingo)
- License: Apache License 2.0
- Adapted into:
  - `src/video_studio/subtitle_quality.py` (from `core/_3_1_split_nlp.py`, `core/_3_2_split_meaning.py`, `core/_5_split_sub.py`, `core/prompts.py`)
  - `src/video_studio/translate.py` (from `core/_4_1_summarize.py`, `core/_4_2_translate.py`, `core/translate_lines.py`, `core/_8_1_audio_task.py`, `core/prompts.py`)
  - `src/video_studio/dubbing.py` (from `core/_8_1_audio_task.py`, `core/_8_2_dub_chunks.py`, `core/_9_refer_audio.py`, `core/_10_gen_audio.py`, `core/_11_merge_audio.py`, `core/_12_dub_to_vid.py`)
- Each adapted file names its upstream source files in its module header. Licensed under the Apache License, Version 2.0 (http://www.apache.org/licenses/LICENSE-2.0); distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND.

## Noto Sans CJK, Noto Sans Arabic, and Noto Sans Hebrew (caption fonts)

- Sources:
  - Noto Sans CJK SC Bold (`NotoSansCJKsc-Bold.otf`, installed out of git via `scripts/fetch_fonts.py` from `src/video_studio/assets/fonts/manifest.json`): https://github.com/notofonts/noto-cjk tag `Sans2.004` (commit `523d033d6cb47f4a80c58a35753646f5c3608a78`), SHA-256 `b5f0d1a190a7f9b43c310a8850630af12553df32c4c050543f9059732d9b4c0a`, Copyright 2014-2023 Adobe / Google LLC. License: [SIL Open Font License 1.1](src/video_studio/assets/fonts/OFL-NotoSansCJK.txt).
  - Noto Sans Arabic Medium (`src/video_studio/assets/fonts/NotoSansArabic-Medium.ttf`, bundled): derived from https://github.com/google/fonts (`ofl/notosansarabic`, via VideoLingo static instance), Copyright Google LLC. License: [SIL Open Font License 1.1](src/video_studio/assets/fonts/OFL-NotoSansArabic.txt).
  - Noto Sans Hebrew Medium (`src/video_studio/assets/fonts/NotoSansHebrew-Medium.ttf`, bundled): derived from https://github.com/google/fonts (`ofl/notosanshebrew`, via VideoLingo static instance), Copyright Google LLC. License: [SIL Open Font License 1.1](src/video_studio/assets/fonts/OFL-NotoSansHebrew.txt).
- Use: caption fonts enabling CJK (Chinese, Japanese, Korean) and RTL (Arabic, Persian, Urdu, Hebrew) caption rendering with zero runtime CDN requests (Noto Sans CJK SC Bold is fetched and SHA-256-verified only at Docker build or dev-setup time).

### Replicate API recovery contract (2026-12-12)

The official Replicate [HTTP API reference](https://replicate.com/docs/reference/http) documents prediction creation
and lookup by ID (`GET /v1/predictions/{id}`), while Replicate's idempotency docs apply to webhook consumers rather
than server-side `Idempotency-Key` deduplication on `POST /v1/predictions`. Video Studio does not depend on
`Idempotency-Key` to prevent a second paid call: pre-prediction-ID timeouts, 5xx responses, malformed/missing-ID 2xx
responses, and crashes mark the budget reservation `uncertain` (fail-closed) and refuse to re-POST until reconciled;
known prediction IDs use GET recovery. This audit used public documentation only, with no live paid calls and no
additional upstream source or assets. See `docs/BUDGET_RECOVERY.md`.

## BiRefNet, Meta SAM 2, rembg, and U²-Net (`video_studio.tools.segment`, hosted / optional local)

No model weights are bundled in this repository. Non-commercial weights (such as BRIA RMBG-2.0) are explicitly refused by `video_studio.tools.segment`.

- **BiRefNet** (`bg-remove-image`, `bg-remove-product`, `bg-remove-video`, `text-behind-subject`) — Source: https://github.com/ZhengPeng7/BiRefNet and https://huggingface.co/ZhengPeng7/BiRefNet, **MIT License** (hosted via `fal-ai/birefnet/v2`, `men1scus/birefnet`, or optional local `rembg`).
- **Meta SAM 2** (`video-mask`) — Source: https://github.com/facebookresearch/sam2 and https://huggingface.co/facebook/sam2-hiera-large, **Apache License 2.0** (hosted via `fal-ai/sam2/video`, `meta/sam-2-video`, or optional local `sam2`).
- **rembg** (optional `segment` extra, `uv sync --extra segment`) — Source: https://github.com/danielgatis/rembg, **MIT License**; **U²-Net** (`u2net`/`u2netp`) — Source: https://github.com/xuebinqin/U-2-Net, **Apache License 2.0**.

## Enhancement media-tool models (`video_studio.tools.enhance`, hosted / optional local)

No model weights or upstream source code are bundled in this repository. Non-commercial checkpoints (Depth Anything V2 Base/Large CC-BY-NC-4.0, OpenPose) are explicitly rejected.

- **Real-ESRGAN** (`video-upscale`) — Source: https://github.com/xinntao/Real-ESRGAN, **BSD-3-Clause License**.
- **RIFE / Practical-RIFE** (`frame-interpolate`) — Sources: https://github.com/megvii-research/ECCV2022-RIFE and https://github.com/hzwer/Practical-RIFE, **MIT License**.
- **Depth Anything V2 Small** (`depth-map`, Small checkpoint ONLY) — Source: https://huggingface.co/depth-anything/Depth-Anything-V2-Small-hf, **Apache-2.0 License**. Base/Large checkpoints carry CC-BY-NC-4.0 and are explicitly refused.
- **MiDaS** (`depth-map`) — Source: https://github.com/isl-org/MiDaS, **MIT License**.
- **MediaPipe Pose** (`pose-map`) — Source: https://github.com/google-ai-edge/mediapipe, **Apache-2.0 License**.
- **RNNoise** (`noise-remove`, via `studio.audio_fx` / FFmpeg `arnndn`) — Source: https://github.com/xiph/rnnoise, **BSD-3-Clause License**.
- **DeepFilterNet** (`noise-remove`) — Source: https://github.com/Rikorose/DeepFilterNet, dual-licensed under **MIT OR Apache-2.0**.

## Audio AI tool models (`video_studio.tools.audio_ai`, hosted / optional local)

No third-party model weights are vendored into this repository.

- **Demucs v4** (`htdemucs`, `htdemucs_ft`, `mdx_extra`, used by `stem-split` and `vocal-remove`) — Source: https://github.com/facebookresearch/demucs, **MIT License** (Copyright Meta Platforms, Inc. and affiliates). **Training-data caveat (owner confirmation required):** upstream pretrained `htdemucs` checkpoints were trained on MUSDB18-HQ; operators with strict training-data provenance policies can override `VS_DEMUCS_REPLICATE_MODEL` / `VS_DEMUCS_FAL_MODEL` or local weights with custom-trained checkpoints.
- **OpenVoice v2** (`voice-convert`) — Source: https://github.com/myshell-ai/OpenVoice, **MIT License** (code and v2 checkpoints permit commercial use). Enforces mandatory speaker consent attestation and embedded container AI-disclosure metadata.
- **faster-whisper / Whisper** (`transcribe`, delegated to `video_studio.align.WhisperAligner`) — Sources: https://github.com/SYSTRAN/faster-whisper and https://github.com/openai/whisper, **MIT License**.
- **Hosted commercial audio APIs** — Deepgram Nova-3 STT & Aura-2 TTS, Fish Audio TTS, and optional fal.ai ElevenLabs Sound Effects v2 (`fal-ai/elevenlabs/sound-effects/v2`). **Redistribution caveat (owner confirmation required):** ElevenLabs Sound Effects requires a paid commercial tier and prohibits standalone SFX pack redistribution (permitted only mixed into video productions); default offline SFX uses `video_studio.film_sfx` (procedural-original, zero external assets).

## Generative media tool models (`video_studio.tools.generative`, hosted HTTP / optional local)

No third-party model weights are bundled. Non-commercial and InsightFace-dependent checkpoints (ProPainter S-Lab License 1.0, DiffuEraser, FLUX.1 [dev], BRIA RMBG-2.0, LivePortrait, Hallo, MuseTalk, SadTalker, EchoMimic, Wav2Lip, InSwapper) are explicitly refused. Spend is capped and reconciled solely through `video_studio.providers.budget.CostBudget`.

- **FLUX.1 [pro] Fill** (`fal-ai/flux-pro/v1/fill`, `black-forest-labs/flux-fill-pro`) — Black Forest Labs closed-weight hosted commercial API (`bg-extend`, hosted fallback for `object-remove`).
- **LaMa (Large Mask Inpainting)** (`advimman/lama`, Replicate `allenhooo/lama`, optional local `simple-lama-inpainting`) — **Apache License 2.0** (`object-remove`).
- **Wan 2.1 VACE 14B** (`Wan-Video/Wan2.1`, `fal-ai/wan-vace-14b/inpainting`, `wan-video/wan-2.1-vace`) — **Apache License 2.0** (`object-remove-video`).
- **Wan 2.2 S2V 14B** (`Wan-Video/Wan2.2`, `wan-video/wan-2.2-s2v`) — **Apache License 2.0** (`talking-photo`; Wav2Vec2 conditioning, no InsightFace).
- **VEED Fabric 1.0** (`fal-ai/veed/fabric-1.0`) — Closed hosted commercial API on fal.ai (`talking-photo`).

## librosa (optional dependency, no code included)

- Source: https://github.com/librosa/librosa, **ISC License**. Installed only by the optional `beats` extra (`uv sync --extra beats` / `pip install 'video-studio[beats]'`). Used by `video_studio.tools.beats` (`beat-analyze`) for tempo, beat tracking, onset strength envelopes, and audio section segmentation. `scripts/license_check.py` covers it and its runtime dependencies.

## Lemo-Opuscar (MIT code techniques adapted for `graphics/templates/filmstyles`)

- Source: https://github.com/lemomo-ai/lemo-opuscar at commit `439b98af08b04400f8fd8a8dd19cd773c0c96532`, Copyright (c) 2026 SecondFirst Pty Ltd, trading as LemoLab (**MIT License** for repository code per `LICENSE` rule 4 and `REUSE.toml`).
- Adapted into: `src/video_studio/graphics/templates/filmstyles/` (`__init__.py`, `styles_part1.py`, `styles_part2.py`) — easing/PRNG helpers from `core/lib.js` and procedural Canvas 2D visual techniques from the MIT demo code of `ascii-crt`, `blueprint`, `swiss-motion`, `bauhaus-shapes`, `dark-keynote`, `hologram-hud`, `risograph`, `pop-art`, `silkscreen-poster`, `halftone-dossier`, `text-flash-cuts`, and `art-deco`. Rendered exclusively through `video_studio.graphics.render`.
- **Excluded / NOT included:** no Markdown documentation (`*.md`, `STYLE.md`, `DEMO.md`), no image-generation prompts (CC BY-NC 4.0), no Clawd character assets or third-party marks, no demo films/stills, no voice tracks, no fonts, and no third-party media.

```text
MIT License

Copyright (c) 2026 Lemomo (LemoLab) / SecondFirst Pty Ltd

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## pixelfx (vendored MIT JS, `graphics/templates/pixelfx` scene pack)

- Source: https://github.com/patch-gg/pixelfx at commit `5294518ce7c72e48b6100a744596e0acf57f2826`, **MIT License**. Copyright (c) 2026 Patch, Copyright (c) 2026 Hugo Duprez (Sprite Fusion pixel-art VFX adaptations noted in file headers and `NOTICE.md`).
- Vendored at `src/video_studio/graphics/vendor/pixelfx/` (`LICENSE`, `NOTICE.md`, and the 39 used MIT JS modules: `core/{actor,color,font,fx,index,math,painter,particles,scene,shapes,sim}.js`, `fx/critters/{_lib,bat,bird,butterfly,ghost,slime,wisp}.js`, `fx/fire/{_lib,campfire}.js`, `fx/pickups/{_lib,coin-spin,gem-spin}.js`, `fx/transitions/{_lib,blinds,burn-away,crt-off,diamond-wipe,glitch-wipe,iris,pixel-dissolve,star-iris}.js`, `fx/ui/confetti.js`, `fx/weather/{_lib,aurora,fireflies,rain,shooting-stars,snow}.js`). Used by `src/video_studio/graphics/templates/pixelfx.py` and rendered exclusively through the sandboxed headless-Chromium renderer (`video_studio.graphics.render`).
- **Excluded / NOT included:** `gallery/fonts/` (Patch Pixel proprietary font) is never included or distributed.

```text
MIT License

Copyright (c) 2026 Patch
Copyright (c) 2026 Hugo Duprez

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
