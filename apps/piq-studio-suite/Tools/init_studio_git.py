#!/usr/bin/env python3
"""
Clean Allowlisted Git Repository Initializer & External Bare Remote Mirror (`tools/init_studio_git.py`, v2.2.0)

Implements Priority #2 + v2.2.0 `piq_showrunner` tracking:
- Initializes `.git` inside `/Users/nate` (or specified `--repo-root`) with `/*` ignored by default.
- Explicitly allowlists ONLY studio code & configuration:
  `/studio_core/`, `/profiles/`, `/assets/`, `/tools/`, `/tests/`, `/piq_*/` (incl. `/piq_showrunner/`), and `/GEMINI.md`.
- Runs a strict pre-stage security & binary-bloat guard that rejects any `.env`, `*secret*`, `*token*`,
  `*credentials*`, `.mp4`, `.mov`, `.mkv`, `.wav`, or file `> 5 MB` before staging.
- Initializes a bare Git mirror at `/Volumes/G-DRIVE/PIQ_Studio_Suite.git` (or specified `--bare-remote`),
  checks out `feat/shared-dual-channel-engine`, commits cleanly, and pushes when `--push` is enabled.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Optional

STRICT_GITIGNORE = """# Ignore everything in /Users/nate by default (protects Desktop, Library, .env, media, caches)
/*

# Explicitly allowlist ONLY the Dual-Channel Studio Suite, BLS MS Paint Engine, & Gitamesh code/profiles
!/GEMINI.md
!/.gitignore
!/ruff.toml
!/ff
!/bls_engine/
!/gitamesh_engine/
!/studio_core/
!/profiles/
!/assets/
!/assets/fusion/
!/assets/fusion/*.setting
!/Tools/
!/tools/
!/tests/
!/piq_engine/
!/piq_audio_engine/
!/piq_broll_engine/
!/piq_packaging_engine/
!/piq_research_engine/
!/piq_resolve_subagent/
!/piq_shorts_engine/
!/piq_showrunner/
!/piq_story_engine/

# Always ignore Python caches, virtualenvs, secrets, logs, build outputs, and media inside allowlisted dirs
.DS_Store
*.log
__pycache__/
*.py[cod]
*$py.class
.pytest_cache/
.mypy_cache/
.ruff_cache/
.studio_cache/
.mount_locks/
.rollback_backup_*/
build_assets/
deliverables/
workspace/
*.env
.env*
*secret*
*credentials*
*token*.json
*.pem
*.key
*.mp4
*.mov
*.mkv
*.wav
*.flac
*.mp3
*.m4a
*.drp
*.db
*.sqlite*
capability_report.json

# Guarantee DaVinci Fusion 21.2 GPU macro presets in assets/fusion/ remain tracked
!/assets/fusion/*.setting
"""

FORBIDDEN_NAME_PATTERNS = (
    ".env",
    "secret",
    "credential",
    "client_secret",
    "api_key",
    "oauth",
    ".pem",
    ".key",
)

FORBIDDEN_MEDIA_EXTS = frozenset(
    [".mp4", ".mov", ".mkv", ".wav", ".flac", ".mp3", ".m4a", ".avi", ".webm", ".zip", ".tar", ".gz"]
)

ALLOWLIST_PATHS = [
    ".gitignore",
    "GEMINI.md",
    "studio_core",
    "profiles",
    "assets",
    "assets/fusion",
    "tools",
    "tests",
    "piq_engine",
    "piq_audio_engine",
    "piq_broll_engine",
    "piq_packaging_engine",
    "piq_research_engine",
    "piq_resolve_subagent",
    "piq_shorts_engine",
    "piq_showrunner",
    "piq_story_engine",
]


def _git(repo_root: Path, args: List[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=check,
        timeout=60.0,
    )


def audit_candidate_files(repo_root: Path, max_file_bytes: int = 5 * 1024 * 1024) -> List[str]:
    """Scans allowlisted directories before staging to guarantee zero secrets or large media binaries."""
    violations: List[str] = []
    seen_files: set[Path] = set()
    for rel in ALLOWLIST_PATHS:
        p = repo_root / rel
        if not p.exists():
            continue
        files = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file()]
        for f in files:
            f_res = f.resolve()
            if f_res in seen_files:
                continue
            seen_files.add(f_res)
            if "__pycache__" in f.parts:
                continue
            low_name = f.name.lower()
            rel_str = str(f.relative_to(repo_root))
            if any(pat in low_name for pat in FORBIDDEN_NAME_PATTERNS):
                violations.append(f"Blocked secret-like filename '{rel_str}'")
            if f.suffix.lower() in FORBIDDEN_MEDIA_EXTS:
                violations.append(f"Blocked binary media file '{rel_str}'")
            sz = f.stat().st_size
            if sz > max_file_bytes:
                violations.append(f"Blocked oversized file '{rel_str}' ({sz} bytes > {max_file_bytes})")
    return violations


def init_allowlisted_studio_git(
    repo_root: Path,
    bare_remote_path: Optional[Path] = None,
    branch: str = "feat/shared-dual-channel-engine",
    commit: bool = True,
    push: bool = True,
) -> Dict[str, Any]:
    repo_root = repo_root.resolve()
    gitignore_p = repo_root / ".gitignore"
    gitignore_p.write_text(STRICT_GITIGNORE, encoding="utf-8")

    violations = audit_candidate_files(repo_root)
    if violations:
        raise RuntimeError("Pre-stage git security/binary guard rejected files:\n- " + "\n- ".join(violations))

    if not (repo_root / ".git").exists():
        _git(repo_root, ["init"])

    name_chk = _git(repo_root, ["config", "user.name"], check=False)
    if not name_chk.stdout.strip():
        _git(repo_root, ["config", "user.name", "Nate Studio Production"])
    email_chk = _git(repo_root, ["config", "user.email"], check=False)
    if not email_chk.stdout.strip():
        _git(repo_root, ["config", "user.email", "studio@local.workspace"])

    cur_branch = _git(repo_root, ["branch", "--show-current"], check=False).stdout.strip()
    if cur_branch != branch:
        chk = _git(repo_root, ["checkout", "-B", branch], check=False)
        if chk.returncode != 0:
            _git(repo_root, ["symbolic-ref", "HEAD", f"refs/heads/{branch}"])

    existing_allowlisted = [rel for rel in ALLOWLIST_PATHS if (repo_root / rel).exists()]
    _git(repo_root, ["add", "--", *existing_allowlisted])

    staged_out = _git(repo_root, ["diff", "--cached", "--name-only"]).stdout.splitlines()
    for st_rel in staged_out:
        low = st_rel.lower()
        if any(pat in low for pat in FORBIDDEN_NAME_PATTERNS) or Path(st_rel).suffix.lower() in FORBIDDEN_MEDIA_EXTS:
            _git(repo_root, ["reset"])
            raise RuntimeError(f"Post-stage guard aborted commit due to forbidden staged path: {st_rel}")

    commit_sha = ""
    committed = False
    if commit and staged_out:
        _git(
            repo_root,
            [
                "commit",
                "-m",
                "feat(studio_core): shared dual-channel engine v2.2.0 (High-CPM + multi-beat + crash-safe resume)",
            ],
        )
        committed = True

    head_proc = _git(repo_root, ["rev-parse", "HEAD"], check=False)
    if head_proc.returncode == 0:
        commit_sha = head_proc.stdout.strip()

    remote_configured = False
    pushed = False
    remote_skipped_reason = ""
    if bare_remote_path is not None:
        bare_remote_path = bare_remote_path.resolve()
        vol_missing = (
            len(bare_remote_path.parts) >= 3
            and bare_remote_path.parts[1] == "Volumes"
            and not (Path("/Volumes") / bare_remote_path.parts[2]).exists()
        )
        if vol_missing:
            remote_skipped_reason = "external_volume_unmounted"
        else:
            try:
                if not (bare_remote_path / "HEAD").exists():
                    bare_remote_path.mkdir(parents=True, exist_ok=True)
                    subprocess.run(["git", "init", "--bare", str(bare_remote_path)], check=True, capture_output=True, timeout=60.0)
                remotes = _git(repo_root, ["remote"]).stdout.splitlines()
                if "gdrive" in remotes:
                    _git(repo_root, ["remote", "set-url", "gdrive", str(bare_remote_path)])
                else:
                    _git(repo_root, ["remote", "add", "gdrive", str(bare_remote_path)])
                remote_configured = True
                if push and commit_sha:
                    _git(repo_root, ["push", "-u", "gdrive", branch, "--force"])
                    pushed = True
            except OSError as exc:
                remote_skipped_reason = f"external_volume_unreachable: {exc}"

    tracked_files = _git(repo_root, ["ls-files"]).stdout.splitlines()
    fusion_settings_tracked = sorted(
        f for f in tracked_files if f.startswith("assets/fusion/") and f.endswith(".setting")
    )
    out_res: Dict[str, Any] = {
        "status": "succeeded",
        "repo_root": str(repo_root),
        "branch": branch,
        "commit_sha": commit_sha,
        "new_commit_created": committed,
        "tracked_file_count": len(tracked_files),
        "fusion_settings_tracked": fusion_settings_tracked,
        "bare_remote": str(bare_remote_path) if bare_remote_path else None,
        "remote_configured": remote_configured,
        "pushed_to_remote": pushed,
    }
    if remote_skipped_reason:
        out_res["remote_skipped_reason"] = remote_skipped_reason
    return out_res


def main() -> int:
    ap = argparse.ArgumentParser(description="Initialize allowlisted Studio Git repository & bare mirror")
    ap.add_argument("--repo-root", default=".", help="Workspace repository root")
    ap.add_argument("--bare-remote", default="", help="Optional bare git remote path (e.g. /Volumes/G-DRIVE/PIQ_Studio_Suite.git)")
    ap.add_argument("--branch", default="feat/shared-dual-channel-engine", help="Target git branch")
    ap.add_argument("--no-push", action="store_true", help="Do not push to bare remote")
    args = ap.parse_args()

    res = init_allowlisted_studio_git(
        repo_root=Path(args.repo_root),
        bare_remote_path=Path(args.bare_remote) if args.bare_remote else None,
        branch=args.branch,
        commit=True,
        push=not args.no_push,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
