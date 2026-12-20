# Spike rigs (VS-14-002)

Three original characters, each a layered SVG plus a `rig.json` that follows `$defs/rig_manifest` in
`docs/animation-studio/pipeline/contracts.schema.json`.

| Id | Silhouette | Rights record |
| --- | --- | --- |
| `bobbin` | Round: large ball head on a small body | `rig-spike-vs-14-002-bobbin` |
| `stilt` | Tall and thin: long neck, long legs | `rig-spike-vs-14-002-stilt` |
| `tuff` | Wide and top-heavy: broad shoulders, short legs | `rig-spike-vs-14-002-tuff` |

## Rights

Basis: `original`. Each SVG was written as code for this task from basic shapes (circles, rounded rectangles,
stroked lines). No image, trace, font glyph, or existing character was used as a source, and no artist's
style was asked for or named. The record id above is this table row; a tenant rights store does not exist yet.

`human_checked` is `false` in every manifest. A person must look at the pose sheets and confirm that no
character is too close to an existing one before that flag changes.

## How a rig is built

- One SVG element per part, with the part's id. A child part sits inside its parent's element, so it turns
  with the parent. Pivots are in view-box units with the character at rest.
- Arms are behind the torso and hang about 20 to 40 degrees out from straight down. The shared poses in
  `video_studio/anim/sheet.py` depend on that rest angle.
- `_l` and `_r` are the left and right of the picture, not of the character.
- An element with the id `ground_shadow` stays on the ground when the character is lifted.
- No `url(#...)`, `href`, `<style>` or `<script>`: one page holds several copies of a rig.

## Rebuild the pose sheets

```bash
uv run python -m video_studio.anim.sheet --out <folder> --update-manifests
```

This renders `<id>_pose_sheet.png` and `<id>_idle.mp4` for each rig, stores the sheet beside the rig and
writes the new sha256 values into `rig.json`. Run it after every change to an SVG; a test fails otherwise.
