#!/usr/bin/env python3
"""Regenerate the [Unreleased] section of CHANGELOG.md from commits on origin/main since the latest release tag.

Usage:
  python scripts/update_changelog.py             # rewrite [Unreleased] (run after each merge)
  python scripts/update_changelog.py --check     # exit 1 if [Unreleased] is out of date; writes nothing

Options: --ref (default origin/main), --file (default CHANGELOG.md), --repo (default: this checkout).

Only the [Unreleased] section is rewritten. Released sections and the link references at the bottom are left
byte-for-byte as they are. Running it twice gives the same bytes.

Grouping (Keep a Changelog): feat -> Added; fix -> Fixed; docs -> Docs; refactor and perf -> Changed;
chore is kept as Changed only for the gate, deploy and billing scopes. A subject containing "security" or "SEC-"
goes to Security. Subjects without a Conventional Commits prefix go to Changed. Dropped as noise: test, ci,
style and build types, any commit scoped to tests or ci, and every other chore (release, tracker, repo, tooling,
plan). Merge commits are skipped.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADING = "## [Unreleased]"
EMPTY = "_No unreleased changes yet._"
GROUPS = ("Added", "Changed", "Fixed", "Security", "Docs")
NOISE_TYPES = frozenset({"test", "ci", "style", "build", "merge"})
NOISE_SCOPES = frozenset({"test", "tests", "ci"})
CHORE_SCOPES = frozenset({"gate", "deploy", "billing"})
KIND_TO_GROUP = {"feat": "Added", "fix": "Fixed", "docs": "Docs", "refactor": "Changed", "perf": "Changed"}
CONVENTIONAL = re.compile(r"^(?P<type>[a-z]+)(?:\((?P<scope>[^)]*)\))?!?: (?P<desc>.+)$")
SECURITY = re.compile(r"security|SEC-", re.IGNORECASE)
# Where the [Unreleased] section ends: the next "## " heading, or the block of link references at the bottom.
SECTION_END = re.compile(r"^(?:## |\[[^\]]+\]:\s)", re.MULTILINE)
HEADING_LINE = re.compile(r"^## \[Unreleased\][^\n]*\n", re.MULTILINE)


class GitError(RuntimeError):
    pass


def classify(subject: str) -> tuple[str, str] | None:
    """Return (group, changelog entry) for a commit subject, or None when the commit is noise."""
    match = CONVENTIONAL.match(subject)
    if not match:
        return ("Security" if SECURITY.search(subject) else "Changed"), subject
    kind, scope, desc = match["type"], match["scope"], match["desc"]
    if kind in NOISE_TYPES or scope in NOISE_SCOPES or (kind == "chore" and scope not in CHORE_SCOPES):
        return None
    entry = f"{scope}: {desc}" if scope else desc
    if SECURITY.search(subject):
        return "Security", entry
    return KIND_TO_GROUP.get(kind, "Changed"), entry


def build_body(subjects: list[str]) -> str:
    """The text under '## [Unreleased]'. Subjects are in git-log order (newest first) and stay that way."""
    groups: dict[str, list[str]] = {name: [] for name in GROUPS}
    for subject in subjects:
        hit = classify(subject)
        if hit is not None:
            groups[hit[0]].append(hit[1])
    parts = [
        f"### {name}\n\n" + "\n".join(f"- {entry}" for entry in groups[name]) + "\n" for name in GROUPS if groups[name]
    ]
    return "\n".join(parts) if parts else EMPTY + "\n"


def unreleased_body(text: str) -> str:
    """The current text of the [Unreleased] section, without its heading."""
    match = HEADING_LINE.search(text)
    if match is None:
        return ""
    end = SECTION_END.search(text, match.end())
    return text[match.end() : end.start() if end else len(text)].strip()


def replace_unreleased(text: str, body: str) -> str:
    """Return text with its [Unreleased] section replaced by body; every other byte is kept."""
    block = f"{HEADING}\n\n{body.rstrip()}\n\n"
    match = HEADING_LINE.search(text)
    if match is not None:
        end = SECTION_END.search(text, match.end())
        stop = end.start() if end else len(text)
        return text[: match.start()] + block + text[stop:]
    first_release = re.search(r"^## ", text, re.MULTILINE)
    if first_release is not None:
        return text[: first_release.start()] + block + text[first_release.start() :]
    return text.rstrip("\n") + "\n\n" + block


def _git(repo: Path, *args: str) -> str:
    try:
        done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise GitError("git is not installed") from exc
    except subprocess.CalledProcessError as exc:
        raise GitError((exc.stderr or "").strip() or f"git {args[0]} failed") from exc
    return done.stdout


def unreleased_subjects(repo: Path, ref: str) -> tuple[list[str], str | None]:
    """Commit subjects on ref since the highest version tag reachable from it, and that tag."""
    try:
        _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    except GitError as exc:
        raise GitError(f"ref {ref!r} not found: fetch it first (git fetch origin)") from exc
    tags = _git(repo, "tag", "--merged", ref, "--list", "v[0-9]*", "--sort=-version:refname").split()
    latest = tags[0] if tags else None
    span = f"{latest}..{ref}" if latest else ref
    subjects = _git(repo, "log", "--no-merges", "--format=%s", span).splitlines()
    return [s for s in subjects if s.strip()], latest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Regenerate the [Unreleased] section of CHANGELOG.md.")
    parser.add_argument("--repo", type=Path, default=ROOT, help="git checkout to read (default: this repo)")
    parser.add_argument("--ref", default="origin/main", help="branch whose commits are unreleased")
    parser.add_argument("--file", type=Path, help="changelog to update (default: CHANGELOG.md in the repo)")
    parser.add_argument("--check", action="store_true", help="exit 1 if [Unreleased] is out of date; write nothing")
    args = parser.parse_args(argv)

    repo = args.repo.resolve()
    path = args.file or repo / "CHANGELOG.md"
    try:
        subjects, latest = unreleased_subjects(repo, args.ref)
    except GitError as exc:
        print(f"update_changelog: {exc}", file=sys.stderr)
        return 2

    current = path.read_text(encoding="utf-8") if path.exists() else ""
    updated = replace_unreleased(current or "# Changelog\n", build_body(subjects))
    since = f"since {latest}" if latest else "(no release tags yet)"
    if args.check:
        if updated != current:
            print(f"{path.name} [Unreleased] is out of date ({len(subjects)} commits {since}).", file=sys.stderr)
            print("Run: python scripts/update_changelog.py", file=sys.stderr)
            return 1
        print(f"{path.name} [Unreleased] is up to date.")
        return 0
    if updated != current:
        path.write_text(updated, encoding="utf-8")
        print(f"updated [Unreleased] from {len(subjects)} commits {since}")
    else:
        print("[Unreleased] already up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
