# clip-machine roadmap

## Done
- [x] Phase 1 — core pipeline: `clipmaker.py` (yt-dlp + Pillow + ffmpeg), verified end-to-end.

## Proposed phases (ordered by dependency)

- [x] Phase 2 — HTTP API (`api.py`, FastAPI, job-queue: POST/poll/download). Verified live.
- [x] Phase 3 — MCP server (`mcp_server.py`, one `create_clip` tool). Registered
      user-scope, connects clean (`claude mcp list`).
- [x] Phase 5 — Claude Code Skill (`~/.claude/skills/clip-machine/`). Registered globally.
- [x] Phase 4 — ACP support (`acp_agent.py`). Handshake verified
      (`scripts/test_acp.py`: initialize/new_session/prompt + error path).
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
