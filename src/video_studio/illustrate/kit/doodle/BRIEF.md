# Illustrator brief — stick-figure explainer scenes (SVG)

You draw ONE 1920x1080 illustration per scene as an **SVG fragment** (no `<svg>` wrapper, no `<defs>`).
The wrapper and a shared component library are added for you by `video_studio.illustrate.build.compose_scene`.

## Look (match this exactly)
- Flat, hand-drawn doodle style. Thick near-black outlines `#1d1d1d`, stroke-width 6–8, `stroke-linecap="round"`, `stroke-linejoin="round"`.
- Flat pastel fills only, no gradients/shadows/photos. Palette:
  mustard `#d49a5a`, warm grey `#a3a3a3`, sage `#9fbf9a`, salmon `#e0857a`, dusty rose `#c98d92`,
  lavender `#b9a6dc`, mint `#a8dcc4`, peach `#f4c19c`, off-white `#f4f1ea`.
  Accents: blue `#7fa7e0`, pink `#f08a9b`, yellow `#ffd95a`, green `#8fc79a`, red `#e0525e`.
- Background = full rect of ONE palette colour + a floor band: `<rect y="880" width="1920" height="200" fill="#8f8f8f"/>` and line `<path d="M0 880 H1920" stroke="#1d1d1d" stroke-width="6"/>`.
  (Off-white backgrounds use floor `#d9d6cf`.) Vary the background colour from scene to scene.
- Big, simple, readable. 1–4 main elements per frame, lots of negative space. Almost no text; if text is needed use ≤4 words, font-family `"Patrick Hand", "Comic Neue", cursive`, size ≥56.
- Bundling an OFL (SIL Open Font License) font file is a follow-up. Use the local font stack for now.
- Wrap all line art (not the background) in `<g filter="url(#ink)"> ... </g>` for the wobbly marker look.

## Component library (use with `<use href="#id" x=".." y=".."/>`; add `transform="scale(s)"` via a wrapping `<g transform="translate(x y) scale(s)">` to resize)
**Heads** — centre at the point you place them, radius 70:
`head-neutral, head-happy, head-curious, head-worried, head-surprised, head-thinking, head-smug, head-sad`
**Bodies** — neck at (0,0), feet at y=+290. A standing figure on the floor: body at (x, 590), head at (x, 528).
`body-stand, body-point (right arm up-right), body-present (right arm out flat), body-shrug, body-think (hand to chin), body-walk, body-kneel, body-wave, body-armscrossed`
**Props** — centred at (0,0), ~120 px (scale them up 1.5–2.5x when they are the focus):
`prop-question, prop-check, prop-cross, prop-heart, prop-bulb, prop-brain, prop-clock, prop-magnifier, prop-paper, prop-gear, prop-thought (thought bubble ~240 wide), prop-arrow (points right, ~160 long), prop-eye, prop-mirror (140x220), prop-dot (red dot)`

**Close-up recipe** (use for ~1 in 4 scenes): big head + shoulders, e.g.
`<g transform="translate(960 440) scale(2.6)"><path d="M-125 270 Q-120 75 0 55 Q120 75 125 270 Z" fill="#e0857a" stroke="#1d1d1d" stroke-width="3"/><use href="#head-curious"/></g>` (a coloured shirt below a giant head; keep the shirt fill a palette colour).
A scientist = a figure with a white lab-coat shape or glasses (draw two circles + bridge on the head).

## Animals
Draw animals yourself with simple paths: a few thick outlined shapes, flat fill, one dot eye, recognisable silhouette
(chimp/ape, elephant with trunk, dolphin, magpie/crow, small fish, dog, cat, ant, etc.). Keep them big and simple —
clarity beats detail. Animals and stick figures should share the same line weight.

## Mapping narration to images
- Literal when the line names a concrete thing (a chimp touching a red dot on its forehead in a mirror).
- Metaphorical for abstract lines: brain + gears = thinking; check/cross = yes/no; clock = time; magnifier = researchers looking closer; thought bubble with an icon inside = what someone is thinking; arrow = change/cause.
- Rhetorical questions → close-up of the character with a matching expression and a `prop-question`.
- Researchers/studies → figure with glasses/lab coat + `prop-paper` or clipboard; you may write a year (e.g. "1970") as the one bit of text.

## Hard rules
- Output must be valid XML (escape `&` as `&amp;`), only SVG elements, coordinates inside 0–1920 × 0–1080.
- No `<svg>`, `<defs>`, `<script>`, `<image>`, external URLs, or `<foreignObject>`.
- Keep references local to this fragment or the component library. Use only `url(#ink)` or `url(#glow)` as filters.
- Check the fragment with `compose_scene`. Once a render is available, check for overlap, cropping, and readability.
