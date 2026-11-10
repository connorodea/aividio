# Contributing

The workflow is trunk-based: short-lived branches, one squash-merged PR each, a local gate as the merge bar.
GitHub Actions is off on purpose (cost); every check runs on a developer machine.

## Setup (once per clone)

```bash
scripts/setup-dev.sh     # hooks, git defaults, Python + web dependencies
```

## Rules

| Rule | Enforced by |
|---|---|
| The primary checkout stays on `main` and is never committed to | `pre-commit`, `post-checkout` warning |
| Branch work happens in a worktree under `/Volumes/ToshibaODEA/worktrees/FilmFusion/` | `wt` config |
| No direct pushes to `main`, no force pushes, no deleting `main` | `pre-push` + GitHub ruleset |
| Conventional Commits: `type(scope): summary` | `commit-msg` |
| No secrets in commits | `pre-commit` (gitleaks; false positives go in `.gitleaksignore`) |
| Python is `ruff check` + `ruff format` clean | `pre-commit`, `scripts/gate.sh` |
| A PR merges only after the gate passes on its exact head commit | `local-gate` status, required by the ruleset |
| Merges are squash-only, so `main` has one commit per PR and stays linear | GitHub settings + ruleset |
| Merged branches are deleted automatically | GitHub settings |

## Making a change

```bash
wt switch -c feat/short-name            # new branch from main, in its own worktree
scripts/setup-dev.sh                    # in the new worktree: links .env, installs dependencies
# ...edit, commit small steps...
git push                                # first push sets the upstream
gh pr create --fill                     # the PR template asks for what, why, risk, evidence
scripts/gate.sh --post-status           # add --web for web/ changes, --docker for render changes
gh pr merge --squash                    # allowed once local-gate is green on the head commit
wt remove feat/short-name
```

A new commit on the branch needs a new gate run: the status belongs to one commit.

The merger runs `python scripts/update_changelog.py` after each merge. It rewrites only the `[Unreleased]` section of
`CHANGELOG.md` from the commits on `origin/main` since the latest tag; `--check` exits 1 when that section is stale.
Released sections are never rewritten: add a release's `## [X.Y.Z] - date` heading and its entries from
`git log <previous tag>..<tag>` when you cut the release.
Keep mechanical changes (reformats, renames) in their own PR so the squash commit can go in `.git-blame-ignore-revs`.

## Releasing

From a clean, up-to-date `main` (a worktree on `main` works): bump `pyproject.toml` and
`src/video_studio/__init__.py` in a PR, merge it, then `scripts/release.sh X.Y.Z [--server-only]`.
The script gates, deploys with health-check rollback, and tags `vX.Y.Z`.
