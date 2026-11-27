# legacy/

Archived code kept for reference. Nothing here is built, tested, linted or deployed.

## filmfusion-v0/

Snapshot of `connorodea/FilmFusion` `main` at commit `7492eabdf983f93394285756a3a1cee202d58e0a`
(last change 2025-08-22). It is the first FilmFusion prototype: a v0.app-generated Next.js
front end (`app/`, `components/`, `i18n/`, `messages/`) and a small FastAPI back end
(`backend/`) with Stripe and e-mail stubs.

It was imported on 2026-11-10 so that all FilmFusion work lives in one repository. The live
product is the code in `src/` and `web/`; do not import from this folder. Copy a piece out and
bring it up to the current standards (tests, tenant isolation, license audit) if it is needed.

## aividio/

History of `connorodea/aividio` (`main`), imported 2026-11-26 with `git filter-repo`. The earlier AIVIDIO platform
(FastAPI + Next.js) that `src/` and `web/` replaced. Reference only: do not import from it.

## ai-faceless-yt/

History of `connorodea/ai-faceless-yt` (`main`), imported 2026-11-26. The first faceless-YouTube CLI prototype.
Reference only.

See [docs/MONOREPO.md](../docs/MONOREPO.md) for the full monorepo layout.
