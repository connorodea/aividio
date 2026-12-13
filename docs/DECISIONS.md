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
