# legacy/

Archived code kept for reference. Nothing here is built, tested, linted or deployed.

## filmfusion-v0/ (removed from the tree)

The FilmFusion v0 prototype was removed from `main` so its vulnerable lockfiles
(`pnpm-lock.yaml`, `package.json`, `backend/requirements.txt`) no longer raise Dependabot alerts.
Nothing imported from it.

Recover it from git history. The last commit that contains the tree is `7eb39a6`:

```sh
git show 7eb39a6:legacy/filmfusion-v0/README.md
git archive 7eb39a6 legacy/filmfusion-v0 | tar -x -C /tmp
```

The tree is a snapshot of `connorodea/FilmFusion` `main` at commit `7492eabdf983f93394285756a3a1cee202d58e0a`
(last change 2025-08-22), imported on 2026-11-10 (`730ce61`) so that all FilmFusion work lives in one repository.
It was a v0.app-generated Next.js front end and a small FastAPI back end with Stripe and e-mail stubs.

The live product is the code in `src/` and `web/`; do not import from git history either. Copy a piece out and
bring it up to the current standards (tests, tenant isolation, license audit) if it is needed. Do not restore the
old lockfiles to the tree.

## aividio/

History of `connorodea/aividio` (`main`), imported 2026-11-26 with `git filter-repo`. The earlier AIVIDIO platform
(FastAPI + Next.js) that `src/` and `web/` replaced. Reference only: do not import from it.

## ai-faceless-yt/

History of `connorodea/ai-faceless-yt` (`main`), imported 2026-11-26. The first faceless-YouTube CLI prototype.
Reference only.

See [docs/MONOREPO.md](../docs/MONOREPO.md) for the full monorepo layout.
