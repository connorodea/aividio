# Aividio Agent Contract

There is one product and one canonical repository: `connorodea/aividio`.
On Connor's Mac, use the real directory `/Users/connorodea/Developer/aividio`.
Retired FilmFusion, Video Studio, YouTube automation, and AI video automation working copies belong in the
G-Drive `archive/aividio-consolidation-20261220/` archive, with preserved source and history.
Do not recreate their standalone folders or repositories. Use a task branch in the canonical checkout.
Use `uv` and `uv.lock` for Python, `pnpm` and `web/pnpm-lock.yaml` for the dashboard, and `Brewfile` for native tools.
The `video_studio` and `clipsmachine` modules and old console aliases are compatibility implementation names,
not separate products. Historical code in `legacy/` is not a second installed application.

Read plan.json first. Select highest-priority unblocked task. Audit upstream licenses before reusing code. Implement complete functionality with unit/integration tests, error handling, tenant isolation, and documentation. For video changes produce an actual playable MP4 and verify audio, captions, duration and 9:16 resolution. Never mark Done without evidence. Track features and development in the Todoist project "AIVIDIO - AI Video Automation" (one task per plan.json task; its id goes in `todoist_id`); human follow-ups go there too. No GitHub Actions, secrets, proprietary Revid.ai code or unlicensed assets.
