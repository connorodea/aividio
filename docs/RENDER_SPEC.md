# Declarative Render Spec (v1)

The declarative render API (`/v1/renders`) lets agents describe a multi-track timeline as versioned JSON (`schema_version: "1"`), validate every field with RFC 6901 JSON pointers, estimate duration/quota/provider cost, preview any frame as PNG, and render deterministically through the existing FFmpeg compositor.

## Endpoints

| Method & Path | Purpose |
|---|---|
| `GET /v1/schemas/render-spec/1` | Published Draft 2020-12 JSON Schema for `RenderSpec` v1 |
| `POST /v1/renders/validate` | Collect all schema, semantic, motion, tenant-asset, and plan errors with JSON pointers |
| `POST /v1/renders/estimate` | Compute duration, frame count, live quota impact, and dynamic provider cost (`null` + reason if unknown) |
| `POST /v1/renders` | Validate and enqueue a `timeline_render` job (`202`, supports `Idempotency-Key`) |
| `GET /v1/renders/{render_id}` | Poll status, output metadata, result, and signed download links (`?wait_s=0..30`) |
| `GET /v1/renders/{render_id}/frame?t=` | Single-frame preview PNG at timestamp `t` (seconds) |

## Spec Structure (`schema_version: "1"`)

- **`output`**: `width` (even, 240–4096), `height` (even, 240–4096), `fps` (12–60), `format` (`mp4` | `mov` | `webm`), `background` (`#RRGGBB[AA]`), `audio_sample_rate` (`44100` | `48000`), `audio_channels` (`1` | `2`).
- **`seed`**: fixed non-negative integer seed for deterministic rendering.
- **`tracks`**: ordered list of tracks (`video`, `image`, `audio`, `caption`, `text`, `motion`) with `z_index` and `muted`.
  - Each clip sets `start_ms` (timeline position), `in_ms` (source trim start, default `0`), and `out_ms` (source trim end; or `duration_ms`).
  - `video` clips reference a tenant `upload_id` or `asset_name` (optional `sha256` pin), `motion` (`timeline.Motion`), `fit`, `volume_db`, `muted`, `opacity`.
  - `image` clips reference a tenant `upload_id` or deterministic `solid_color`, `motion`, `fit`, `opacity`.
  - `audio` clips reference a tenant `upload_id`, deterministic `tone_hz`, or `silence: true`, plus `gain_db`, `fade_in_ms`, `fade_out_ms`.
  - `caption` clips adapt `timeline.Caption` (`text`, optional per-word `words`).
  - `text` clips adapt `timeline.Card` (`role`, `text`, `lines`, `footer`, optional custom `CaptionStyle`).
  - `motion` clips adapt `graphics.creative_spec.CreativeSpec` (`layers`, `background`, `variables`).
- **`transitions`**: list of `{at_ms, name, duration_ms}` adapting `timeline.CutFx` (`Xfade` transitions).

## Determinism

Every declarative render runs through `video_studio.render.render(..., deterministic=True)` with single-threaded deterministic x264 (`threads=1:sliced-threads=0:non-deterministic=0`), `-fflags +bitexact`, `-flags:v +bitexact`, `-flags:a +bitexact`, `-map_metadata -1`, and `-sws_flags accurate_rnd+bitexact`. Re-rendering the same spec with the same inputs produces identical SHA-256 hashes.

## Additive v2 Extensions (`schema_version: "1"` or `"2"`)

All v1 documents continue to validate and render identically. Additive fields unlock Shotstack-class composition on top of the same deterministic FFmpeg compositor:

- **Spatial transforms (`clip.transform`)**: `x`, `y`, `width`, `height`, `scale`, `rotation` (degrees), `anchor` (`top_left`..`bottom_right`, default `center`), `crop` (normalized `top/bottom/left/right` or pixel `x/y/width/height`), and `speed` (`0.25..4.0` video + `atempo` audio). Audio clips also accept top-level `speed`.
- **Overlay transitions (`clip.transition_in`, `clip.transition_out`)**: `fade`, `slide_left`, `slide_right`, `slide_up`, `slide_down`, `wipe_left`, `wipe_right`, `wipe_up`, `wipe_down`, `zoom_in`, `zoom_out` (`duration_ms`: `50..5000`).
- **Per-clip and per-track filters (`filters[]`)**: `grayscale`, `sepia`, `blur` (`radius`), `contrast` (`value`, `brightness`, `saturation`), `boost`, `darken`, `lighten`, `vignette`, and `lut` (`lut_id`, resolved safely from the verified effects pack manifest with SHA-256 check).
- **Vector shapes (`kind: "shape"`, track kind `"shape"` or visual tracks)**: `rect` (optional `corner_radius`), `circle`, `pill`, and `line` (`line_start`, `line_end`, `line_width`) with `fill_color`, `stroke_color`, and `stroke_width`.
- **Luma mattes (`clip.luma_matte` or `kind: "luma"` track)**: mask any visual/shape clip using a tenant `upload_id`, procedural `gradient` (`horizontal` | `vertical` | `radial`), or `shape` (`rect` | `circle` | `pill`) with optional `invert` and `feather_px`.
- **Inline `ProviderRef` materialization (`clip.provider`)**: resolves `image` (`procedural`, `openrouter_image`, `replicate`, `fal`), `video` (`procedural`, `pexels`, `pixabay`, `replicate`, `fal`), `tts` (`espeak`, `kokoro`, `fish_audio`, `deepgram`), and `music` (`procedural`, `effects_pack`, `local`) clips prior to FFmpeg compositing. Every call goes through `providers/budget.py` persisted reservations with tenant-scoped content-hash caching and full provenance recorded in `timeline.json`.
- **Parameterized templates**: see [docs/RENDER_TEMPLATES.md](RENDER_TEMPLATES.md) for `/v1/render-templates` CRUD, typed `{{merge}}` rendering, and JSON/CSV batching.
