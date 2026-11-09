"""Diagnostic evaluation for headless DaVinci Resolve launch prerequisites.

This module evaluates headless launch prerequisites as an explicitly non-executable
diagnostic. It does not spawn processes, acquire locks on Resolve, or mutate any
Resolve configuration.

Because DaVinci Resolve CLI does not accept an argument to bind a specific project
library at launch, and because Resolve does not participate in external worker locks,
headless launch isolation cannot be proven or verified by filesystem inspections
or caller flags alone. This diagnostic always reports isolation and launch as unverified.
"""

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

MACOS_RESOLVE_EXECUTABLE = Path("/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/MacOS/Resolve")

# Standard macOS locations for user and system Resolve data.
SYSTEM_RESOLVE_APP_SUPPORT = Path("/Library/Application Support/Blackmagic Design/DaVinci Resolve")
USER_RESOLVE_APP_SUPPORT = Path.home() / "Library" / "Application Support" / "Blackmagic Design" / "DaVinci Resolve"

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")

# Structural isolation blockers that apply regardless of environment flags.
STRUCTURAL_ISOLATION_BLOCKERS: tuple[str, ...] = (
    (
        "DaVinci Resolve CLI does not support binding a specific project library at launch; "
        "headless mode (-nogui) connects to the ambient user/system library configuration."
    ),
    (
        "DaVinci Resolve process does not participate in cooperative file locks; "
        "worker locks do not prevent concurrent access or project switches by non-cooperating processes."
    ),
    (
        "Caller-supplied flags and local directory permissions cannot establish runtime process isolation "
        "or guarantee protection of ambient user projects."
    ),
)


class ResolveHeadlessError(Exception):
    """Base exception for Resolve headless diagnostic errors."""


class ResolveHeadlessExecutionRefusedError(ResolveHeadlessError):
    """Raised when an attempt is made to execute or launch from this diagnostic module."""


@dataclass(frozen=True)
class ProjectLibraryTarget:
    """Intended target project library for diagnostic inspection.

    Resolve cannot create or select a project library via CLI arguments.
    """

    path: Path
    name: str = "isolated_test_library"

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _IDENTIFIER_RE.match(self.name):
            raise ValueError(f"invalid project library name: {self.name!r}")
        if not isinstance(self.path, Path):
            raise TypeError("project library path must be a Path")
        if not self.path.is_absolute():
            raise ValueError("project library path must be absolute")


@dataclass(frozen=True)
class HeadlessLaunchDiagnostic:
    """Non-executable diagnostic assessment of headless launch readiness.

    Always reports isolation_verified=False and can_safely_launch=False.
    """

    executable_path: str
    executable_exists: bool
    executable_is_file: bool
    executable_is_executable: bool
    project_library_path: str
    project_library_exists: bool
    lock_path: str
    reasons: tuple[str, ...]
    env: dict[str, str]
    fingerprint: str

    # Safety invariants: strictly non-executable and always unverified properties
    @property
    def cli_binds_project_library(self) -> bool:
        return False

    @property
    def process_lock_enforced_by_resolve(self) -> bool:
        return False

    @property
    def isolation_verified(self) -> bool:
        return False

    @property
    def can_safely_launch(self) -> bool:
        return False

    def execute(self) -> None:
        """Explicitly refuse execution to prevent accidental process invocation."""
        raise ResolveHeadlessExecutionRefusedError(
            "HeadlessLaunchDiagnostic is strictly non-executable; headless launch is unverified"
        )


def inspect_project_library_path(target: ProjectLibraryTarget) -> list[str]:
    """Inspect the target project library path for basic file safety defects."""
    issues: list[str] = []
    path = target.path

    if os.path.islink(path):
        issues.append(f"project library path is a symlink: {path}")
        return issues

    try:
        resolved_path = path.resolve()
        if resolved_path in (Path("/").resolve(), Path.home().resolve()):
            issues.append(f"project library path cannot be root or home directory: {path}")

        for unsafe_dir in (USER_RESOLVE_APP_SUPPORT, SYSTEM_RESOLVE_APP_SUPPORT):
            try:
                unsafe_resolved = unsafe_dir.resolve()
                if resolved_path == unsafe_resolved or unsafe_resolved in resolved_path.parents:
                    issues.append(f"project library path resides inside ambient Resolve directory: {unsafe_dir}")
            except OSError:
                continue
    except OSError as exc:
        issues.append(f"cannot resolve project library path: {exc}")

    if not path.exists():
        issues.append(f"project library directory does not exist: {path} (Resolve CLI cannot create project libraries)")
        return issues

    if not path.is_dir():
        issues.append(f"project library path is not a directory: {path}")
        return issues

    try:
        st = path.stat()
        if st.st_uid != os.getuid():
            issues.append(f"project library directory is not owned by current user: uid={st.st_uid}")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            issues.append("project library directory is group-writable or world-writable")
    except OSError as exc:
        issues.append(f"cannot inspect project library stat: {exc}")

    return issues


def inspect_executable_path(executable: Path) -> tuple[bool, bool, bool, list[str]]:
    """Inspect the Resolve binary path."""
    issues: list[str] = []
    if os.path.islink(executable):
        issues.append(f"executable path is a symlink: {executable}")
        return False, False, False, issues

    exists = executable.exists()
    is_file = executable.is_file()
    is_exec = os.access(executable, os.X_OK) if is_file else False

    if not exists:
        issues.append(f"Resolve executable not found: {executable}")
    elif not is_file:
        issues.append(f"Resolve executable is not a regular file: {executable}")
    elif not is_exec:
        issues.append(f"Resolve executable does not have execute permissions: {executable}")

    return exists, is_file, is_exec, issues


def inspect_lock_path(lock_path: Path) -> list[str]:
    """Inspect the lock file location."""
    issues: list[str] = []
    if os.path.islink(lock_path):
        issues.append(f"lock path is a symlink: {lock_path}")
        return issues

    parent = lock_path.parent
    if os.path.islink(parent):
        issues.append(f"lock parent directory is a symlink: {parent}")
        return issues

    if not parent.exists() or not parent.is_dir():
        issues.append(f"lock parent directory does not exist: {parent}")
        return issues

    try:
        st = parent.stat()
        if st.st_uid != os.getuid():
            issues.append(f"lock parent directory is not owned by current user: uid={st.st_uid}")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            issues.append("lock parent directory is group- or world-writable")
    except OSError as exc:
        issues.append(f"cannot inspect lock directory stat: {exc}")

    return issues


def evaluate_headless_launch(
    target: ProjectLibraryTarget,
    lock_path: Path,
    *,
    executable: Path = MACOS_RESOLVE_EXECUTABLE,
    env_overrides: Mapping[str, str] | None = None,
) -> HeadlessLaunchDiagnostic:
    """Evaluate headless launch prerequisites as an unverified diagnostic.

    Never claims safe launch and always reports isolation_verified=False.
    """
    if not isinstance(target, ProjectLibraryTarget):
        raise TypeError("target must be a ProjectLibraryTarget")
    if not isinstance(lock_path, Path) or not lock_path.is_absolute():
        raise ValueError("lock_path must be an absolute Path")
    if not isinstance(executable, Path) or not executable.is_absolute():
        raise ValueError("executable must be an absolute Path")

    reasons: list[str] = list(STRUCTURAL_ISOLATION_BLOCKERS)

    exe_exists, exe_is_file, exe_is_exec, exe_issues = inspect_executable_path(executable)
    reasons.extend(exe_issues)

    library_issues = inspect_project_library_path(target)
    reasons.extend(library_issues)

    lock_issues = inspect_lock_path(lock_path)
    reasons.extend(lock_issues)

    clean_env = {
        "RESOLVE_SCRIPT_API": "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting",
        "RESOLVE_SCRIPT_LIB": (
            "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"
        ),
    }
    if env_overrides:
        clean_env.update(env_overrides)

    canonical_payload = {
        "can_safely_launch": False,
        "cli_binds_project_library": False,
        "env": clean_env,
        "executable_path": str(executable),
        "isolation_verified": False,
        "kind": "resolve.headless_diagnostic.v1",
        "lock_path": str(lock_path),
        "process_lock_enforced_by_resolve": False,
        "project_library_path": str(target.path),
        "reasons": sorted(reasons),
    }
    canonical_json = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

    return HeadlessLaunchDiagnostic(
        executable_path=str(executable),
        executable_exists=exe_exists,
        executable_is_file=exe_is_file,
        executable_is_executable=exe_is_exec,
        project_library_path=str(target.path),
        project_library_exists=target.path.exists() and target.path.is_dir(),
        lock_path=str(lock_path),
        reasons=tuple(reasons),
        env=clean_env,
        fingerprint=fingerprint,
    )
