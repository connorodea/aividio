# Decisions

| Date | Decision | Why |
|---|---|---|
| 2026-10-21 | Private repo `connorodea/video-studio`; GitHub Actions disabled; `scripts/gate.sh` is the merge bar | `connorodea/FilmFusion` is an unrelated public repo; Actions cost |
| 2026-10-21 | GPL components (FFmpeg, eSpeak NG, Kokoro/phonemizer) run only as separate processes | Keep `video_studio` under its own license |
| 2026-10-21 | Tracking in `tracker/status.json`; Linear sync on hold | Only Linear team (UPS) feeds the Juricratic sheet |
| 2026-10-22 | Billing: Stripe **test mode** in a **new dedicated Video Studio Stripe account**, driven by the Stripe CLI | Keep AIWholesail's Stripe data separate; CLI-first |
| 2026-10-22 | Publishing: **YouTube Shorts and regular YouTube videos** first, via the official Data API v3 | Shorts = vertical <=180 s; landscape exports = regular videos |
| 2026-10-22 | YouTube OAuth client lives in existing GCP project `ai-youtube-441617` | New project blocked by the 25-project quota |
| 2026-10-22 | YouTube tokens stay on the user's machine (`~/.config/video-studio/youtube_token.json`, 0600); publishing runs from the CLI | No Google tokens stored server-side |
| 2026-10-22 | Plan prices (Stripe test mode): **Pro $29/month, Business $99/month** (`scripts/stripe_setup.sh --pro-cents 2900 --business-cents 9900`) | Connor chose the recommended entry/team spread; changeable by creating new prices under the same lookup keys |
| 2026-12-12 | Keep `feat/motion-manim` parked (unmerged); reopen only under `VS-15-005` after `VS-14-006` as a `graphics/templates` scene pack | Owner native-animation gate forbids adding a second subprocess renderer before VS-14-006; programmatic math scenes already belong on the sandboxed headless-Chromium `graphics/render.py` path (`math_explainer`) |
| 2026-12-13 | Long-form 16:9 plan policy (`VS-15-003`): `free` is 9:16 shorts only (`max_video_seconds=60`, `monthly_render_seconds=300`, `max_concurrent_jobs=1`); `pro` allows 16:9 long-form up to `max_video_seconds=600` (10 min, `monthly_render_seconds=6000`, `max_concurrent_jobs=3`); `business` allows 16:9 long-form up to `max_video_seconds=1800` (30 min, covering 13:24–15:37 reference episodes; `monthly_render_seconds=60000`, `max_concurrent_jobs=10`); operator env overrides (`VS_MAX_VIDEO_SECONDS_<PLAN>`) take precedence via `plan_for(tenant, settings)` | Keep plan entitlements and duration caps centralized in `quotas.PLANS` + `Settings` overrides rather than hard-coded in long-form templates or job code; preserve 9:16 shorts behavior unchanged on `free` and short templates |
