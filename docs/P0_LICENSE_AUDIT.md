# License audit (VS-01-001 / VS-01-002)

Checked 2026-10-21 from primary sources: GitHub license API (`gh api repos/<r>/license`),
Hugging Face model API (`cardData.license`), PyPI metadata, and `ffmpeg -version` inside our image.
This is an engineering review, not legal advice. Items marked **Counsel** need a lawyer before a
commercial launch.

> Correction: an earlier draft of this file said Whisper weights were CC-BY-NC-4.0. That was wrong.
> openai/whisper (code and weights) is MIT, and Systran/faster-whisper-small is MIT.

## Policy

1. Copyleft (GPL) components run **only as separate programs** (subprocess or separate container),
   never imported into `video_studio`. Our code stays under our own license.
2. Every media asset carries provenance (source, license, URL, author) in the timeline.
3. Non-commercial or source-available-with-restrictions code is reference-only: no copying.

## Upstream code (pinned for reference)

| Project | License | Pinned commit | Use |
|---|---|---|---|
| harry0703/MoneyPrinterTurbo | MIT (re-checked 2026-10-26) | `6992380c5e82` | Two files adapted (see below); MIT notice in `THIRD_PARTY_NOTICES.md`. Their bundled songs and fonts are **not** used. |
| jongan69/ClipCaptionAI | MIT | `43d24a2c5fe0` | Reference only. |
| SYSTRAN/faster-whisper | MIT | `9e472ae9de8b` | Candidate for word-level caption timing (VS-03-004). |
| openai/whisper | MIT (code + weights) | `86098128c0b4` | Weights usable commercially. |
| thewh1teagle/kokoro-onnx | MIT | `3596b2676428` | TTS candidate; **pulls GPL-3 phonemizer** (see below). |
| hexgrad/kokoro | Apache-2.0 | `dfb907a02bba` | Reference. |
| rhasspy/piper | MIT, **archived** | `73c04d81d559` | Not used (unmaintained). |
| OHF-Voice/piper1-gpl | GPL-3.0 | `619f513580c0` | Not used in-process; would need process isolation. |
| jamiepine/voicebox (fork connorodea/voicebox) | MIT (GitHub license API, both repos, 2026-10-27) | `8af7efe62fab` | Bring-your-own TTS over its REST API only (docs/VOICEBOX.md). **No code vendored**; each tenant runs their own server. |
| remotion-dev/remotion | Remotion License (company license required above a size) | `1ca84d5657ac` | **Not adopted.** |
| IgorShadurin/app.yumcut.com | PolyForm Noncommercial 1.0.0 | `7423bb9f09b6` | **Do not reuse.** UX reference only. |
| connorodea/faceless-scout (Connor's own repo; no LICENSE file) | none declared | `d4ae2dc` | UPS-692. Repo holds only a README, so no code was ported. Scout (`src/video_studio/scout/`) is written from the README's purpose. |
| CapSoftware/Cap (`cap` CLI, used by `video-studio record`) | AGPL-3.0 (the MIT-licensed `cap-camera*`/`scap-*` crates are not used) | — (not vendored) | **External program only:** the user's own `cap` install runs as a subprocess with an argument list (`src/video_studio/cli_record.py`). No Cap source is copied, vendored, linked or imported. See `docs/RECORD.md`. |
| connorodea/YoutubeAutomation (`format_spec.py`, `niche_research.py`, `topic_demand.py`, `cohort_spec.py`, `benchmarks.py`) | own code, no third-party | `dc5941f` | VS-09-011. Ported into `src/video_studio/intel/` as pure, typed, tenant-scoped library modules; own code, no third-party, and no new runtime dependencies added. See `docs/INTEL.md`. |

#| KaTeX 0.16.22 (VS-15-005, math-explainer template) | MIT (`katex.LICENSE`, checked 2026-12-12 from the npm package `package.json` and `LICENSE`) | `katex@0.16.22` npm tarball | Vendored `vendor/katex.min.js` and `vendor/katex.min.css` (verbatim dist files, except the CSS keeps only the `woff2` `src` of each `@font-face`) and `vendor/katex-fonts/*.woff2` (20 files, 296 KB). Inlined into the `math_explainer` scene template by `graphics/render.py`, fonts as `data:` URIs. Fonts are **not** reviewed separately: see Open items. |

## Adapted code

| Our file | Upstream file (MoneyPrinterTurbo `6992380c5e82`) | License | Obligation |
|---|---|---|---|
| `src/video_studio/script_text.py` | `app/utils/utils.py::split_string_by_punctuations`, `app/models/const.py::PUNCTUATIONS` | MIT | Keep the header and the notice in `THIRD_PARTY_NOTICES.md` |
| `src/video_studio/providers/pixabay.py` | `app/services/material.py::search_videos_pixabay` | MIT | Same |

Not taken from MoneyPrinterTurbo: `resource/songs/*.mp3` (no license; README says they come from YouTube videos),
`resource/fonts/MicrosoftYaHei*`, `STHeiti*` (proprietary), `BeVietnamPro*`, `Charm*`, `UTM Kabel KT` (no license
file shipped). Feature map: `docs/integrations/MONEYPRINTERTURBO.md`.

## Model weights

| Model | License | HF revision |
|---|---|---|
| hexgrad/Kokoro-82M | Apache-2.0 | `f3ff3571791e` |
| onnx-community/Kokoro-82M-v1.0-ONNX | Apache-2.0 | `1939ad2a8e41` |
| Systran/faster-whisper-small | MIT | `536b0662742c` |
| Systran/faster-whisper-base (multilingual; speech recognition for uploads and voiceovers) | MIT | `ebe41f70d5b6` |
| Commercial voice cloning/design/changer models (`openvoice-v2` MIT, `qwen3-tts-*` Apache-2.0, `chatterbox-tts` MIT, `kokoro-design` Apache-2.0, `voicebox-*` MIT) | MIT / Apache-2.0 | See `docs/licenses/VOICE_CLONING_MODELS.md` (VS-10-006; non-commercial XTTS/CC-BY-NC blocked server-side) |

## Runtime binaries and libraries in use

| Component | License | How we use it | Obligation |
|---|---|---|---|
| FFmpeg 7.1.5 (Debian, `--enable-gpl --enable-libx264`) | GPL-2.0+ build | Separate process | If the image is **distributed** to customers (self-hosted sales), provide FFmpeg/x264 source or a written offer. **Counsel** for the distribution model. |
| eSpeak NG 1.52 | GPL-3.0 | Separate process | Same as FFmpeg. Output audio is not covered by the GPL. |
| phonemizer 3.4 (dep of kokoro-onnx) | GPL-3.0 | Only inside `services/kokoro_tts` (own uv project, separate process); a test asserts the main process never imports it | Sidecar is GPL-3.0-or-later; distribute its source with it. |
| espeakng-loader | MIT | — | — |
| DejaVu Sans Bold (bundled font) | Bitstream Vera license + public-domain changes | Embedded in renders | License file shipped at `src/video_studio/assets/fonts/DejaVu-LICENSE.txt`. |
| cryptography | Apache-2.0 OR BSD-3-Clause (PyPI metadata) | Imported: seals tenant secrets (Voicebox token) | Keep the license files in distributions. |
| Python deps (FastAPI, SQLAlchemy, psycopg, Celery, Pillow, httpx, Alembic) | MIT / BSD / LGPL-3 (psycopg) / HPND (Pillow) | Imported | psycopg is LGPL-3: dynamic use is fine; do not modify-and-ship without source. |

## Media sources

| Source | License | Notes |
|---|---|---|
| Procedural backgrounds | Original generated work | Default offline mode. |
| Pexels | Pexels License (free commercial use, no attribution required) | We still store author + URL. Pexels forbids reselling unmodified clips and implying endorsement. |
| Pixabay (`VS_MEDIA_PROVIDER=pixabay`, opt-in) | Pixabay Content License (free commercial use, no attribution required) | We store author + page URL. The license forbids selling unaltered copies and implying endorsement; footage of identifiable people, brands or artworks can carry third-party rights. |
| Replicate: FLUX.1 [schnell] images (`black-forest-labs/flux-schnell`, default) | Apache-2.0 weights; outputs owned by the requester under Replicate's terms | AI images (`VS_MEDIA_PROVIDER=replicate`). Provenance `replicate:<model>`. Audited 2026-10-26; no new Python dependency (plain httpx). |
| Replicate: Wan 2.2 image-to-video (`wan-video/wan-2.2-i2v-fast`, default) | Apache-2.0 weights; outputs owned by the requester under Replicate's terms | First-scene clips animated from a FLUX still. Changing `VS_REPLICATE_*_MODEL` needs a new row here: check the model's license page first. |
| fal.ai: FLUX.1 [schnell] images, LTX-Video clips | Apache-2.0 / OpenRAIL-M | Optional backup to Replicate. |
| FilmFusion 2024 effects library | Owner attestation (`attested-by-owner-2026-10-24`) | Connor attests commercial licenses; recorded in `docs/licenses/FILMFUSION_2024_ASSETS.md`, per-asset provenance in `src/video_studio/assets/effects-manifest.json`. Purchase records are not in the repo. |
| AI music generation (`VS-10-007`, `/v1/music/*`) | Original procedural synth (commercial royalty-free) + paid commercial APIs (Stability AI Stable Audio 2.5 via fal.ai/Replicate, ElevenLabs Commercial Music API); non-commercial MusicGen CC-BY-NC weights hard-blocked | Full model allowlist, blocklist, and policy recorded in `docs/licenses/AI_MUSIC_MODELS.md` and enforced by `src/video_studio/music_gen.py`. Paid calls reserve/settle through `providers/budget.py` (`agent_ledger`) with operator-configured prices. |

## Beat detection candidate: librosa (UPS-680, checked 2026-11-10, BLOCKED)

Checked from PyPI metadata (`librosa` 1.0.0, `soundfile` 0.14.0, `soxr` 1.1.0, `numba` 0.68.1, `llvmlite` 0.50.0)
and the GitHub license API (`dofuuz/python-soxr`, `libsndfile/libsndfile`). Not added to `pyproject.toml` or `uv.lock`.

| Package (via librosa) | License | Status |
|---|---|---|
| librosa 1.0.0 | ISC | Permissive |
| audioread 3.1.0 | MIT | Permissive |
| numba 0.68.1 | BSD-2-Clause | Permissive |
| llvmlite 0.50.0 | BSD-2-Clause (upstream; PyPI field empty, not re-verified) | Permissive |
| soundfile 0.14.0 | BSD-3-Clause for the Python code, but the wheels bundle libsndfile | **Blocked:** libsndfile is LGPL-2.1 |
| soxr 1.1.0 (hard dep of librosa) | LGPL-2.1 | **Blocked:** not permissive |
| scipy (via librosa / scikit-learn) | BSD-3 for scipy; macOS wheels bundle libgfortran (GPL-3.0 with GCC runtime exception) and libquadmath (LGPL-2.1) | **Blocked:** bundled copyleft runtime libraries |
| scikit-learn, joblib, pooch, decorator (BSD-2), lazy_loader, msgpack (Apache-2.0), platformdirs (MIT) | BSD / MIT / Apache-2.0 (upstream, not individually re-checked) | Permissive |

Decision needed before adoption (**Counsel** or a product call): accept LGPL runtime libraries as dynamically linked
(same stance as psycopg, see above), or implement beat detection without librosa (numpy onset-strength plus
autocorrelation tempo, which needs no new dependency). Until then, the beat snapping in `src/video_studio/beats.py`
is not built.

## Open items

- **Counsel:** distribution model for self-hosted customers (GPL source-offer duties for FFmpeg/x264/eSpeak NG).
- **Counsel / check:** the KaTeX fonts in `vendor/katex-fonts/` are covered only by the KaTeX project's MIT statement
  in its package; the typefaces derive from the AMS and Computer Modern families. Confirm the font terms before a
  commercial launch (VS-15-005).
- Automated gate: fail the build if a new dependency has a GPL/AGPL/non-commercial license and is
  imported in-process (planned: `scripts/license_check.py`).
