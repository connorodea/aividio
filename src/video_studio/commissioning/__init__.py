"""Commissioning (UPS-691, Spectanda VCA-WP001 ported into FilmFusion).

Pre-production loop: channel evidence -> ranked concept revisions -> human approval (revision and content_hash
bound) -> production brief -> producer handoff. Approval never authorizes publication; that stays with
`video_studio.publications`. Slice 1 ships synthetic fixture evidence and a dry-run producer only.
"""
