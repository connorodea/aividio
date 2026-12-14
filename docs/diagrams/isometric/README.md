# Isometric diagrams

Isometric "development flow" diagrams (3D blocks, server towers, database cylinders, devices, monospace labels on the arrows).

| File | Shows |
| --- | --- |
| `aividio-production-flow` | Who starts a video, the API, the Agentic Director, providers, render workers, storage, approval, publish |
| `aividio-purchase-flow` | Pricing page -> Polar checkout -> webhook -> tenant -> magic link -> guided first run |
| `aividio-agentic-director-loop` | Brief -> Director plans -> scenes + motion-graphics code -> render -> vision critic -> redo -> approval |

Regenerate (pure Python, no dependencies):

```bash
python3 scripts/diagrams/isodiagram.py docs/diagrams/isometric
for f in docs/diagrams/isometric/*.svg; do rsvg-convert -w 1800 -b white "$f" -o "${f%.svg}.png"; done
```

Add a diagram: write a function in `scripts/diagrams/isodiagram.py` that calls `place(...)` for each icon and `edge(...)` for each arrow.
Arrows clip to each icon's measured box, so labels and arrows do not overlap.
