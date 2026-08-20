# clip-machine roadmap

## Done
- [x] Phase 1 — core pipeline: `clipmaker.py` (yt-dlp + Pillow + ffmpeg), verified end-to-end.

## Proposed phases (not started, ordered by dependency)

- [ ] Phase 2 — HTTP API (FastAPI wrapper over `clipmaker.py`). Becomes the one
      backend every other interface calls.
- [ ] Phase 3 — MCP server (thin wrapper over the API) so agentic systems can
      call it as a tool.
- [ ] Phase 4 — ACP support (Agent Client Protocol) for ACP-speaking editors/agents.
- [ ] Phase 5 — Claude Code Skill (SKILL.md) wrapping the CLI/API for repeatable
      use inside Claude Code sessions.
- [ ] Phase 6 — Frontend (web UI to queue/preview/export clips), designed via
      Refero MCP.
- [ ] Phase 7 — SaaS-ification: auth, billing, multi-tenant hosting (Hetzner CO),
      landing page. Turns this from "my tool" into "a product other people pay for."
- [ ] Phase 8 — Content flywheel: auto-generate blog posts, social image cards,
      TikTok/IG/Reels slideshows from the same source clips; auto-post to
      social platforms.
- [ ] Phase 9 — FOSS survey: before building Phase 8 from scratch, research
      existing open-source tools (auto-captioning, slideshow/carousel generators,
      multi-platform auto-posters e.g. Postiz/Mixpost-style) to reuse instead of
      reinventing.

## Open question
Phase 8 (flywheel) and Phase 9 (FOSS survey) are large enough to be their own
sub-projects. Recommend running Phase 9 (research) before committing to a
Phase 8 design.
