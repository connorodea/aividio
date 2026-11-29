# Doodle illustrations (VS-15-002)

The doodle kit bundles SVG heads, bodies, props, a marker wobble filter (`ink`), and a soft blur (`glow`).
The illustrator brief describes the palette, layout, and component IDs. The kit, brief, and three test scenes
come from Connor O'Dea's `faceless-factory` prototype at `381b66a`.

Use `video_studio.illustrate.build.compose_scene(fragment)` to combine a scene fragment with the kit on a
1920 × 1080 canvas. Pass `canvas=(1080, 1920)` for portrait artwork. Custom canvases accept positive integer
dimensions up to 3,840 pixels per side and 8,300,000 pixels total. `scene_digest(svg)` returns the SHA-256 of
the composed SVG's UTF-8 bytes for caching.

The sanitizer parses fragments with `defusedxml` and rejects DTDs, entities, processing instructions, and
anything outside the scene's element and attribute allowlists. Inline styles accept a limited set of drawing
and text properties. `<use>` can resolve only to a bundled component ID or an ID defined in the scene.
Filters are limited to `url(#ink)` and `url(#glow)`. The sanitizer rejects external URLs, duplicate IDs,
cyclic references, fragments over 200,000 UTF-8 bytes, and excessive nesting or reference expansion.
Invalid input raises `UnsafeSvgError` before composition.

Every `<use>` adds the referenced subtree's nodes, depth, and drawing costs, including any further
references. The sanitizer caches these costs for kit IDs. Each applied filter counts once per expanded
element instance, including filters in inline styles and on elements inside kit components.

| Per-scene budget | Max in `s001`–`s099` | Max across all 103 local scenes | Limit |
| --- | ---: | ---: | ---: |
| Expanded nodes | 54 | 54 | 50,000 |
| Expanded depth | 9 | 9 | 128 |
| Path commands and numeric operands combined | 311 | 311 | 1,250 |
| Points pairs | 0 | 0 | 256 |
| Transform functions | 17 | 17 | 70 |
| Filtered element instances | 2 | 3 | 12 |

The drawing limits are roughly four times the measured peaks across all 103 scenes. The prototypes
contain no `points` lists, so that limit allows up to 256 coordinate pairs for polylines and polygons.

## Opt in to doodle media

PR 3 adds the `doodle` provider for pre-written scenes. Set `VS_MEDIA_PROVIDER=doodle` and point
`VS_DOODLE_SCENES_FILE` at a deployment-owned UTF-8 JSON object mapping scene IDs to SVG fragments.

```json
{
  "intro": "<rect width=\"1080\" height=\"1920\" fill=\"#f4c19c\"/><use href=\"#head-happy\" x=\"540\" y=\"800\"/>"
}
```

The default provider is `procedural`. With doodle enabled, use the scene ID as a visual note such as
`[intro]` in an own-script job, or as the shot's exact `query` in a Director plan with pre-written scenes.
Write each fragment for the job's canvas. Python callers can inject a mapping or a callable that takes
the scene ID into `SvgKitMediaProvider`. Later PRs will add scene writing and the illustrated-explainer template.

Install the graphics renderer's Playwright Chromium headless shell. If Playwright is installed outside
`web/node_modules`, set `VS_PLAYWRIGHT_MODULE` to its `@playwright/test/index.mjs`. Still capture uses the
shared headless Chromium runner with a CSP that blocks external resources and data URLs, plus its
network and WebRTC controls. Capture has a 30-second wall-clock deadline, a 128 MiB V8 old-space limit,
and a 32 MiB PNG size cap.

The operator-only `VS_CHROMIUM_EXECUTABLE` override applies to both graphics and SVG capture.
It must name an absolute executable file and is resolved before the SVG capture process starts.
On POSIX hosts, it must have an execute permission bit and pass the process's access check.
When unset, both paths use Playwright's pinned browser. SVG still capture writes only its bounded
PNG file; it does not initialize the animation runtime or advance the frame clock.

The provider stores PNGs by `scene_digest` within the job's media work directory, with provenance
`{"source": "doodle-kit", "license": "generated"}`. A missing or unsafe fragment fails permanently.
Capture timeouts are retryable. Bundling an OFL font file remains a follow-up.

## Character lock

PR 4 adds one optional `doodle_sheet` to the episode's cast. Calling the cast stage with
`template="doodle"` creates the narrator sheet from `default_sheet()`. It allows all kit heads and
bodies, all kit palette shirt colors, a blue accent (`#7fa7e0`), and near-black strokes
(`#1d1d1d`) with widths from 6 through 8. Sheet colors for shirts and accents come from the
illustrator brief, and each allowed component ID must exist in the bundled kit.

The configured pre-written manifest path now creates one default sheet per provider construction,
preflights every scene before director execution, and reuses that same sheet on every fetch (including cache hits).
This is a structural lock, not a generated episode cast or a rendered same-character vision score.
Unsafe or inconsistent scenes fail with a non-retryable error before the director starts.

Pass the cast's sheet to `SvgKitMediaProvider(fragments, sheet=episode_cast.doodle_sheet)` to enforce
the lock before rasterization or cache lookup. A mismatch raises a non-retryable provider error
with the scene ID and first violation. `check_fragment(fragment, sheet)` returns all structural
violations for a sanitized scene. `lock_episode(fragments, sheet)` returns a report keyed by scene ID
and records unsafe SVGs as scene failures alongside structural mismatches.

- Every expanded kit head and body reference is checked, including references reached through
  local aliases or reused groups. The check uses the scene's stroke color and width declarations,
  including inheritance and inline style precedence, with the kit's nominal outline as the default.
  Widths on kit references are measured in local units. The kit owns the face details.
- The brief's close-up uses an untransformed head at the local origin and a preceding closed sibling
  path. The checker selects the last such path in the preceding run of paths whose absolute
  moveto starts within 160 units horizontally of the origin and up to 320 units below it.
  Open paths can supply trim. The checker compares the shirt fill and stroke to the sheet.
  It applies uniform translate/rotate/scale group transforms to the width where it can compute a
  uniform scale. For unsupported transforms and non-scaling strokes it uses the declared width.
  The brief's 3-unit stroke at scale 2.6 measures 7.8 units.
- A fragment circle with an opaque white fill and a declared radius of 60 through 80 is flagged
  as a possible hand-drawn head. This heuristic can also flag an unrelated white circle in that
  range. Other freely drawn art falls outside the lock. If the sheet has a `props` list, only those
  kit props may be referenced. An empty list disallows all kit props.

The lock operates on SVG structure and a limited set of paint values. The sheet's accent and
glasses fields are reference metadata. Layout, full CSS and rendered appearance are outside the
structural checks. All three committed scenes pass. Of the 103 local prototype scenes, `s059` and
`s092` use lavender and sage shirts respectively, so a custom salmon-only sheet flags them.

`SameCharacterScorer` is the hook for comparing scene frames against a reference image.
`OfflineSameCharacterScorer` returns `None` to record that vision scoring was skipped. Reference
images in beat prompts and paid vision scoring are later work. VS-15-007 will use reference frames
to calibrate the same-character threshold and apply it in the scorecard.

## Resume identity

New director jobs using a configured doodle manifest bind a SHA-256 digest of its exact scene
strings, bundled kit definitions and structural character sheet to the request checkpoint.
JSON key ordering does not affect identity. The provider snapshots the mapping on construction.
A changed manifest, character sheet, or removal of the doodle provider fails before any stage
or provider call on resume. Pre-existing checkpoints without a doodle binding cannot be resumed
with doodle enabled; create a new job. Callable scene sources remain supported for direct media
fetches, but are not eligible for director checkpoints until they provide a stable manifest.
Non-doodle checkpoint identities are unchanged.
