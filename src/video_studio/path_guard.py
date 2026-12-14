"""Shared filesystem import and path-boundary guards.

Applies the same symlink, regular-file, allowed-root, and safe-name policy used by
`characters.py` and `audio_polish.py` across all media, checkpoint, sample, portrait,
and library import paths.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class PathGuardError(ValueError):
    """Raised when a path violates regular-file, symlink, root-containment, or safe-name rules."""


def _check_no_null(raw: str | Path, label: str) -> str:
    text = os.fspath(raw)
    if not isinstance(text, str) or "\x00" in text or not text.strip():
        raise PathGuardError(f"{label}: invalid path")
    return text


def require_safe_filename(name: str, *, label: str = "filename") -> str:
    """Validate a single filename (no separators, traversal, or control characters)."""
    if not isinstance(name, str) or "\x00" in name or "/" in name or "\\" in name:
        raise PathGuardError(f"{label}: invalid filename")
    cleaned = name.strip()
    if cleaned in ("", ".", "..") or not SAFE_FILENAME_RE.fullmatch(cleaned):
        raise PathGuardError(f"{label}: unsafe filename {name!r}")
    return cleaned


def require_safe_slug(name: str, *, label: str = "name") -> str:
    """Validate a lowercase slug (e.g., genre or record id) with no path syntax."""
    if not isinstance(name, str) or "\x00" in name or "/" in name or "\\" in name:
        raise PathGuardError(f"{label}: invalid {label}")
    cleaned = name.strip().lower()
    if not SAFE_SLUG_RE.fullmatch(cleaned):
        raise PathGuardError(f"{label}: unsafe {label} {name!r}")
    return cleaned


_OS_SYMLINK_ALIASES: frozenset[Path] = frozenset({Path("/var"), Path("/tmp"), Path("/etc")})  # noqa: S108


def _ensure_no_unrooted_symlink(target: Path, *, label: str) -> None:
    """Reject symlinks on `target` or any ancestor component (ignoring standard OS root aliases like /var, /tmp)."""
    cur = target
    while True:
        if cur not in _OS_SYMLINK_ALIASES and cur.is_symlink():
            raise PathGuardError(f"{label}: symlinks are not allowed")
        if cur.parent == cur:
            break
        cur = cur.parent


def _ensure_no_symlink_below(target: Path, stop_at: Path, *, label: str) -> None:
    """Ensure neither `target` nor any intermediate segment below `stop_at` is a symlink."""
    stop_res = stop_at.resolve()
    stop_raw = Path(stop_at)
    cur = target
    while True:
        if cur.is_symlink():
            raise PathGuardError(f"{label}: symlinks are not allowed")
        if cur == stop_res or cur == stop_raw or cur.parent == cur:
            break
        cur = cur.parent


def require_safe_dir_under(
    base: Path,
    target: Path,
    *,
    allow_same: bool = False,
    label: str = "directory",
) -> Path:
    """Verify `target` is inside `base` with no symlink escapes below `base`."""
    _check_no_null(base, label)
    _check_no_null(target, label)
    base_path = Path(base)
    if base_path.is_symlink():
        raise PathGuardError(f"{label}: base directory must not be a symlink")
    base_res = base_path.resolve()
    target_path = Path(target)
    if not target_path.is_absolute():
        target_path = base_res / target_path
    _ensure_no_symlink_below(target_path, base_path, label=label)
    target_res = target_path.resolve()
    try:
        target_res.relative_to(base_res)
    except ValueError as exc:
        raise PathGuardError(f"{label}: path escapes allowed root") from exc
    if not allow_same and target_res == base_res:
        raise PathGuardError(f"{label}: target must be a child of allowed root")
    return target_res


def require_regular_file(
    path: str | Path,
    *,
    allowed_root: Path | None = None,
    max_bytes: int | None = None,
    allow_empty: bool = False,
    label: str = "file",
) -> Path:
    """Validate that `path` is a regular non-symlink file (optionally bounded under `allowed_root`)."""
    raw = _check_no_null(path, label)
    candidate = Path(raw)

    if allowed_root is not None:
        _check_no_null(allowed_root, label)
        root_path = Path(allowed_root)
        if root_path.is_symlink():
            raise PathGuardError(f"{label}: allowed root must not be a symlink")
        root_res = root_path.resolve()
        if not candidate.is_absolute():
            candidate = root_res / candidate
        _ensure_no_symlink_below(candidate, root_path, label=label)
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root_res)
        except ValueError as exc:
            raise PathGuardError(f"{label}: path escapes allowed root") from exc
    else:
        _ensure_no_unrooted_symlink(candidate, label=label)
        resolved = candidate.resolve()

    try:
        st = os.lstat(candidate)
    except FileNotFoundError as exc:
        raise PathGuardError(f"{label}: file not found") from exc
    except OSError as exc:
        raise PathGuardError(f"{label}: cannot inspect file: {exc}") from exc

    if stat.S_ISLNK(st.st_mode):
        raise PathGuardError(f"{label}: symlinks are not allowed")
    if not stat.S_ISREG(st.st_mode):
        raise PathGuardError(f"{label}: must be a regular file")
    if not allow_empty and st.st_size == 0:
        raise PathGuardError(f"{label}: file is empty")
    if max_bytes is not None and st.st_size > max_bytes:
        raise PathGuardError(f"{label}: file exceeds {max_bytes} byte limit")
    return resolved


def reject_symlink_target(path: str | Path, *, allowed_root: Path | None = None, label: str = "output") -> Path:
    """Validate an output path is not a symlink and (when `allowed_root` is set) stays below it."""
    raw = _check_no_null(path, label)
    candidate = Path(raw)
    if allowed_root is not None:
        root_path = Path(allowed_root)
        if root_path.is_symlink():
            raise PathGuardError(f"{label}: allowed root must not be a symlink")
        root_res = root_path.resolve()
        if not candidate.is_absolute():
            candidate = root_res / candidate
        _ensure_no_symlink_below(candidate, root_path, label=label)
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root_res)
        except ValueError as exc:
            raise PathGuardError(f"{label}: output escapes allowed root") from exc
        return resolved
    _ensure_no_unrooted_symlink(candidate, label=label)
    return candidate
