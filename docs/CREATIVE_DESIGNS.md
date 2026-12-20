# Versioned creative designs

`graphics.creative_design` binds a reusable authoring design to the existing
`CreativeSpec` → `SceneSpec` compiler and capture renderer. It does not add another
renderer, asset store, database or public job API.

## Immutable references

A `CreativeDesign` has `schema_version: "1"`, a stable `design_id`, a positive
`revision`, a `CreativeSpec` composition and a tuple of typed variable declarations.
All nested authoring models are frozen. Layer IDs remain stable and unique.

`design.reference` contains the design ID, revision and SHA-256 of its normalized
JSON (`model_dump(mode="json")`, sorted keys, compact separators). Whitespace and
JSON key order do not change the reference. Changed authoring content, options, ID
or revision do. `bind_design` and `compile_design` require this exact reference;
they never follow a mutable “latest” alias. A persistence adapter must store the
authoring snapshot and reference together and authorize the selected tenant/version.
That database/ownership work remains separate.

## Typed variables

| Kind | Binding | Bounds |
|---|---|---|
| `text` | Existing named text slots in `TextLayer.variable` | Exact declared names; per-slot maximum up to 2,048 characters |
| `color` | Named text/rectangle layer colors and/or the background | Hex RGB/RGBA only; no CSS expressions |
| `image` | Named image layers | Declared choices of asset ID + SHA-256; at most eight choices per variable |
| `geometry` | One named layer's size, base translation, optional image fit | Typed pixel/fraction lengths, finite bounds, final CreativeSpec revalidation |
| `font` | Named text layers | Declared choices from the bundled-font catalog; no uploaded font path or URL |

Variable names are unique. Targets cannot overlap within one property kind.
Multiple text layers can share an existing named text slot. An override has
`kind`, `name` and a typed `value`. Unknown names, wrong kinds, duplicate overrides,
unapproved image/font choices and conflicting image digests are refused.
Omitted overrides use the design's validated defaults.

`DesignValues.canvas` can select an even canvas within the existing width/height
bounds. A geometry length is `{ "value": 0.5, "unit": "fraction" }` or
`{ "value": 40, "unit": "px" }`. Fractions use the bound canvas axis. Width/height
round to pixels and must remain positive and within existing layer limits.
`x` and `y` are base offsets **added** to every existing keyframe. Animation frame
numbers, interpolation/easing and pixel motion deltas remain unchanged. This makes
layout responsive without introducing a second motion clock or CSS evaluator.
`fit` is available only for image geometry and preserves `contain`/`cover`/`fill`.

## Admission and compilation

Use `parse_design(raw_json)` and `parse_values(raw_json)` at an untrusted serialized
boundary. They reject duplicate keys at any nesting level, nonfinite constants,
non-object roots, encoded-size excess and unknown fields. Parsing JSON into a dict
before calling these functions would lose duplicate-key evidence. These parsing
functions must be used by a future public adapter before queue admission; no new
queue route is claimed by this module.

Example using an already authorized stored snapshot:

```python
from video_studio.graphics.creative_design import (
    bind_design,
    compile_design,
    parse_design,
    parse_values,
)

design = parse_design(stored_snapshot_bytes)
reference = design.reference  # Normally read the caller-pinned stored reference.
values = parse_values(b"""{"overrides":[
  {"kind":"text","name":"headline","value":"A new explanation"},
  {"kind":"color","name":"accent","value":"#3977DD"}
]}""")
scene = compile_design(design, reference, values, still_frame=12, resolved_images=authorized_active_image_bytes)
```

The adapter must authorize image bytes before passing them to the compiler.
The existing image compiler checks exact active asset IDs, source bytes/hashes,
safe raster decoding and embedded budgets. Unselected image options need not be
loaded. A design permits at most 32 distinct declared image IDs; the existing
eight-active-image composition limit remains enforced after binding.

## Motion over source footage

Bind a design with `composition, text = bind_design(...)`. Pass the resulting
composition and text to the motion worker. To draw it over source footage, set
the design background to an alpha-bearing color such as `#00000000` and pass
a picture-only `Timeline` with the same canvas, frame rate and duration.

```python
render_creative_motion(
    db, tenant_id, data_dir, output_mp4, composition, cues,
    variables=text, resolved_images=authorized_images,
    footage_timeline=picture, object_store=object_store,
)
```

Each visual asset uses a tenant upload UUID and the original file’s SHA-256 digest.
Use `kind="image"` for uploaded stills and `kind="video"` for footage. The worker
replaces its path with a private copy of the verified upload. Use zero source
offset and `motion="none"` to play footage from the first frame. Every clip
must cover its requested frames, including its share of an outgoing transition.
Set a cut's `at_ms` to the start of the incoming clip. The renderer centers the
transition on that boundary and fits its duration to the two adjacent clips.

An image clip can use the canonical still motions, including `zoom_in`, `pan_left`
and `pan_right`. Supply its hold with `duration_ms`. For an image overlay, set the
design layer's `asset_id` to the upload UUID and `asset_sha256` to its original
digest. Omit `resolved_images` to have the worker fetch the active image uploads
from tenant storage. Trusted callers can still supply a complete authorized byte
mapping for logical design asset IDs.

The generated alpha track sits above footage and below captions and cards.
Supply audio as pinned `AudioCue` entries with start and end frames and gain
in decibels. This worker supports local and S3 uploads. The picture timeline
accepts built-in cut effects and bundled caption styles. External pack assets
and uploaded caption fonts require a separate staging path. The worker checks
the rendered frame and audio sample clocks before it replaces the output file.

## Pinned font

The catalog contains legacy `sans-serif` and `dejavu-sans-bold-v1`. The latter
embeds the existing licensed `assets/fonts/DejaVuSans-Bold.ttf`:

- Bytes: 705,684.
- SHA-256: `e6476c1b80502924294eed40894c5b18e06c181444ca953e5334262df9c27724`.
- License: existing `assets/fonts/DejaVu-LICENSE.txt`, including Bitstream/DejaVu notices.

Missing, changed or oversized bundled font bytes fail closed. No font download,
arbitrary browser font name, untrusted font parsing or new dependency is added.
The creative frame seek awaits FontFace loading before capture. Legacy
`sans-serif` keeps its existing runtime behavior; it is not a promise of identical
font rendering across operating systems.

Font-bearing scenes share a 990,000-byte JSON budget with embedded raster images.
Other scenes retain the prior 768-KiB budget. The existing one-million-character
SceneSpec HTML ceiling is unchanged. Large font-plus-image combinations are
refused rather than silently dropping images/fonts or increasing the HTML limit.

## Version and migration rules

Existing `CreativeSpec` version-1 clients remain valid. `font_id` is additive and
defaults to the prior `sans-serif` behavior. Existing templates, text variables,
image pinning and frame selection retain their entry points. A creative spec is
not silently converted into a stored design.

A design schema version and its normalized hash rules must remain stable.
Changing normalization or defaults in a way that changes a stored design's hash
requires an explicit new schema version/migration. Preserve the old snapshot and
reference; never rewrite an immutable revision in place. A schema-version-1
parser rejects unknown schema versions today. This module has no persisted
design records or database migration to execute.

## Verification

Motion exports require FFmpeg and ffprobe. Before replacing the destination, the
renderer decodes the staged H.264 or ProRes movie and checks its frame count,
dimensions, pixel format, duration and presentation timestamps. A failed check
preserves the previous output. Still exports validate the image structure and
decode its pixels before replacement.

`tests/test_creative_design.py` covers immutable branded variants, reference
refusal, responsive geometry and fit, typed bounds, duplicate keys/targets,
injection-as-inert-text, image pinning, font failure and shared embedded budget.
Its real-render test checks expected pixels at selected frames for two variants
of one design, including the pinned font path. Run it together with the existing
creative/chart/motion-audio tests and required repository gates on a working
pinned browser runtime. A skipped render is not acceptance evidence.
