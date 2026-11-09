from pathlib import Path

import pytest

from video_studio.resolve_headless import (
    HeadlessLaunchDiagnostic,
    ProjectLibraryTarget,
    ResolveHeadlessExecutionRefusedError,
    evaluate_headless_launch,
    inspect_executable_path,
    inspect_lock_path,
    inspect_project_library_path,
)


@pytest.fixture
def mock_isolated_paths(tmp_path):
    """Provide isolated paths for testing diagnostic reporting."""
    lib_dir = tmp_path / "project_library"
    lib_dir.mkdir(mode=0o700)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(mode=0o700)
    fake_exe = bin_dir / "Resolve"
    fake_exe.write_text("#!/bin/sh\nexit 0\n")
    fake_exe.chmod(0o755)

    lock_dir = tmp_path / "lock"
    lock_dir.mkdir(mode=0o700)
    lock_file = lock_dir / "resolve_worker.lock"

    return {
        "lib_dir": lib_dir,
        "fake_exe": fake_exe,
        "lock_file": lock_file,
    }


def test_diagnostic_always_reports_unverified_and_refuses_safe_launch(mock_isolated_paths):
    target = ProjectLibraryTarget(path=mock_isolated_paths["lib_dir"])
    diagnostic = evaluate_headless_launch(
        target,
        mock_isolated_paths["lock_file"],
        executable=mock_isolated_paths["fake_exe"],
    )

    assert isinstance(diagnostic, HeadlessLaunchDiagnostic)
    # Fundamental safety invariants: must NEVER claim safe launch or verified isolation
    assert diagnostic.isolation_verified is False
    assert diagnostic.can_safely_launch is False
    assert diagnostic.cli_binds_project_library is False
    assert diagnostic.process_lock_enforced_by_resolve is False

    # Must contain structural isolation blockers
    reasons_text = " ".join(diagnostic.reasons)
    assert "CLI does not support binding a specific project library" in reasons_text
    assert "process does not participate in cooperative file locks" in reasons_text
    assert "cannot establish runtime process isolation" in reasons_text


def test_diagnostic_execute_explicitly_refuses():
    diagnostic = HeadlessLaunchDiagnostic(
        executable_path="/path/to/Resolve",
        executable_exists=True,
        executable_is_file=True,
        executable_is_executable=True,
        project_library_path="/path/to/lib",
        project_library_exists=True,
        lock_path="/path/to/lock",
        reasons=("unverified",),
        env={},
        fingerprint="dummy",
    )
    with pytest.raises(ResolveHeadlessExecutionRefusedError, match="strictly non-executable"):
        diagnostic.execute()


def test_cannot_construct_misleading_invariants():
    kwargs = {
        "executable_path": "/path/to/Resolve",
        "executable_exists": True,
        "executable_is_file": True,
        "executable_is_executable": True,
        "project_library_path": "/path/to/lib",
        "project_library_exists": True,
        "lock_path": "/path/to/lock",
        "reasons": ("unverified",),
        "env": {},
        "fingerprint": "dummy",
    }
    with pytest.raises(TypeError, match="unexpected keyword argument 'isolation_verified'"):
        HeadlessLaunchDiagnostic(**kwargs, isolation_verified=True)  # type: ignore[call-arg]

    with pytest.raises(TypeError, match="unexpected keyword argument 'can_safely_launch'"):
        HeadlessLaunchDiagnostic(**kwargs, can_safely_launch=True)  # type: ignore[call-arg]

    with pytest.raises(TypeError, match="unexpected keyword argument 'cli_binds_project_library'"):
        HeadlessLaunchDiagnostic(**kwargs, cli_binds_project_library=True)  # type: ignore[call-arg]

    with pytest.raises(TypeError, match="unexpected keyword argument 'process_lock_enforced_by_resolve'"):
        HeadlessLaunchDiagnostic(**kwargs, process_lock_enforced_by_resolve=True)  # type: ignore[call-arg]


def test_cannot_mutate_invariant_properties():
    diagnostic = HeadlessLaunchDiagnostic(
        executable_path="/path/to/Resolve",
        executable_exists=True,
        executable_is_file=True,
        executable_is_executable=True,
        project_library_path="/path/to/lib",
        project_library_exists=True,
        lock_path="/path/to/lock",
        reasons=("unverified",),
        env={},
        fingerprint="dummy",
    )
    with pytest.raises(AttributeError):
        diagnostic.isolation_verified = True  # type: ignore[misc]

    with pytest.raises(AttributeError):
        diagnostic.can_safely_launch = True  # type: ignore[misc]

    with pytest.raises(AttributeError):
        diagnostic.cli_binds_project_library = True  # type: ignore[misc]

    with pytest.raises(AttributeError):
        diagnostic.process_lock_enforced_by_resolve = True  # type: ignore[misc]


def test_target_validation(tmp_path):
    with pytest.raises(ValueError, match="invalid project library name"):
        ProjectLibraryTarget(path=tmp_path / "lib", name="../bad/name")

    with pytest.raises(TypeError, match="project library path must be a Path"):
        ProjectLibraryTarget(path="/not/a/path")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="project library path must be absolute"):
        ProjectLibraryTarget(path=Path("relative/path"))


def test_inspect_project_library_detects_non_existent(tmp_path):
    target = ProjectLibraryTarget(path=tmp_path / "does_not_exist")
    issues = inspect_project_library_path(target)
    assert any("does not exist" in issue for issue in issues)


def test_inspect_project_library_detects_file_not_dir(tmp_path):
    test_file = tmp_path / "regular_file"
    test_file.write_text("content")
    target = ProjectLibraryTarget(path=test_file)
    issues = inspect_project_library_path(target)
    assert any("not a directory" in issue for issue in issues)


def test_inspect_project_library_detects_symlink(tmp_path, mock_isolated_paths):
    symlink_dir = tmp_path / "symlink_lib"
    symlink_dir.symlink_to(mock_isolated_paths["lib_dir"])
    target = ProjectLibraryTarget(path=symlink_dir)
    issues = inspect_project_library_path(target)
    assert any("is a symlink" in issue for issue in issues)


def test_inspect_project_library_detects_ambient_path():
    ambient = Path.home() / "Library" / "Application Support" / "Blackmagic Design" / "DaVinci Resolve" / "Projects"
    target = ProjectLibraryTarget(path=ambient)
    issues = inspect_project_library_path(target)
    assert any("ambient Resolve directory" in issue for issue in issues)


def test_inspect_project_library_detects_writable_permissions(mock_isolated_paths):
    mock_isolated_paths["lib_dir"].chmod(0o777)
    target = ProjectLibraryTarget(path=mock_isolated_paths["lib_dir"])
    issues = inspect_project_library_path(target)
    assert any("group-writable or world-writable" in issue for issue in issues)


def test_inspect_executable_detects_missing(tmp_path):
    exists, is_file, is_exec, issues = inspect_executable_path(tmp_path / "missing_resolve")
    assert exists is False
    assert is_file is False
    assert is_exec is False
    assert any("not found" in issue for issue in issues)


def test_inspect_executable_detects_non_executable(mock_isolated_paths):
    mock_isolated_paths["fake_exe"].chmod(0o644)
    exists, is_file, is_exec, issues = inspect_executable_path(mock_isolated_paths["fake_exe"])
    assert exists is True
    assert is_file is True
    assert is_exec is False
    assert any("does not have execute permissions" in issue for issue in issues)


def test_inspect_executable_detects_symlink(tmp_path, mock_isolated_paths):
    symlink_exe = tmp_path / "symlink_resolve"
    symlink_exe.symlink_to(mock_isolated_paths["fake_exe"])
    exists, is_file, is_exec, issues = inspect_executable_path(symlink_exe)
    assert exists is False
    assert any("is a symlink" in issue for issue in issues)


def test_inspect_lock_detects_symlink(tmp_path, mock_isolated_paths):
    symlink_lock = tmp_path / "symlink_lock"
    symlink_lock.symlink_to(mock_isolated_paths["lock_file"])
    issues = inspect_lock_path(symlink_lock)
    assert any("is a symlink" in issue for issue in issues)


def test_inspect_lock_detects_missing_parent(tmp_path):
    issues = inspect_lock_path(tmp_path / "no_parent_dir" / "lock_file")
    assert any("parent directory does not exist" in issue for issue in issues)


def test_diagnostic_fingerprint_deterministic_and_changes(mock_isolated_paths):
    target = ProjectLibraryTarget(path=mock_isolated_paths["lib_dir"])
    d1 = evaluate_headless_launch(
        target,
        mock_isolated_paths["lock_file"],
        executable=mock_isolated_paths["fake_exe"],
    )
    d2 = evaluate_headless_launch(
        target,
        mock_isolated_paths["lock_file"],
        executable=mock_isolated_paths["fake_exe"],
    )
    assert d1.fingerprint == d2.fingerprint
    assert len(d1.fingerprint) == 64

    d3 = evaluate_headless_launch(
        target,
        mock_isolated_paths["lock_file"],
        executable=mock_isolated_paths["fake_exe"],
        env_overrides={"TEST_VAR": "custom"},
    )
    assert d1.fingerprint != d3.fingerprint
