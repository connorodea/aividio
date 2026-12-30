# Contributing

Use short-lived task branches in the canonical Aividio checkout and the local gate as the merge bar.
The repository is `connorodea/aividio`. On Connor's Mac it lives at `~/Developer/aividio` as a real local directory.
Do not recreate standalone FilmFusion, Video Studio, or YouTube automation checkouts. Retired working copies and
preserved history belong in the G-Drive archive. One integration owner coordinates writes to the canonical checkout.
GitHub Actions is off on purpose (cost); every check runs on a developer machine.

## Setup (once per clone)

```bash
scripts/setup-dev.sh     # hooks, git defaults, Python + web dependencies
```

## Rules

| Rule | Enforced by |
|---|---|
| Never commit on `main`; use an isolated task branch in the one checkout | `pre-commit` |
| Inspect and preserve dirty work before switching branches | owner coordination and Git |
| No direct pushes to `main`, no force pushes, no deleting `main` | `pre-push` + GitHub ruleset |
| Conventional Commits: `type(scope): summary` | `commit-msg` |
| No secrets in commits | `pre-commit` (gitleaks; false positives go in `.gitleaksignore`) |
| Python is `ruff check` + `ruff format` clean | `pre-commit`, `scripts/gate.sh` |
| A PR merges only after the gate passes on its exact head commit | `local-gate` status, required by the ruleset |
| Normal feature PRs squash; a source-history migration preserves its import history when repository rules allow | GitHub settings + ruleset |
| Preserve migration branches and imported source history; never delete branches automatically | owner policy |

## Making a change

```bash
git status --short
git fetch origin --prune
git switch -c feat/short-name origin/main  # only after existing work is safely delivered
scripts/setup-dev.sh                      # locked uv + pnpm dependencies, native tools, private local config
# ...edit, commit small steps...
git push                                # first push sets the upstream
gh pr create --fill                     # the PR template asks for what, why, risk, evidence
scripts/gate.sh --post-status           # add --web for web/ changes, --docker for render changes
gh pr merge --squash                    # allowed once local-gate is green on the head commit
```

Do not reset, stash, overwrite, or archive another owner's in-progress work to switch branches.
Do not remove branches or checkouts as an automatic final step.

A new commit on the branch needs a new gate run: the status belongs to one commit.

The merger runs `python scripts/update_changelog.py` after each merge. It rewrites only the `[Unreleased]` section of
`CHANGELOG.md` from the commits on `origin/main` since the latest tag; `--check` exits 1 when that section is stale.
Released sections are never rewritten: add a release's `## [X.Y.Z] - date` heading and its entries from
`git log <previous tag>..<tag>` when you cut the release.
Keep mechanical changes (reformats, renames) in their own PR so the squash commit can go in `.git-blame-ignore-revs`.

## Releasing

From clean, synchronized `main`, first integrate the reviewed version change. Use `scripts/release.sh plan X.Y.Z`
for a read-only manifest, then `AIVIDIO_RELEASE_DIR=<external-release-archive> scripts/release.sh publish X.Y.Z
--notes-file <release-notes>` to run the gate, build verified artifacts, tag the source, and create a draft release.
Add `--mac` when a signed Mac installer is required. Release creation does not deploy a server. Review the draft's
artifacts before publishing it; server updates and rollback are separate operations. See [Release controls](docs/RELEASES.md).
