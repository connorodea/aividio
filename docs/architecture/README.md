# AIVIDIO architecture

- `aividio-architecture.html` — interactive system map (open in a browser). Status marks: built, partial, not built.
  Live copy: https://claude.ai/artifact/1H2vVZWB2jfFrn7KzApeBa (private).
- `2026-11-06-sketch.jpg` — Connor's hand sketch the map is drawn from.
- Text version with the gap list: `connorodea/aividio-orchestrator` `docs/architecture/2026-11-06-target-architecture.md`.

Key decisions shown on the map (2026-11-06):
- DaVinci Resolve Studio, driven by its scripting API, is the main edit and render engine; our API augments it.
- Every child agent calls the one API gateway (auth, tenants, rate limits, quotas).
- Hermes is the parent orchestrator; gitamesh coordinates code work between parent agents.
