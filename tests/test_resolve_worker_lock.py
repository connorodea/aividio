import subprocess
import sys

import pytest

from video_studio.resolve_worker_lock import ResolveLockError, resolve_worker_lock


@pytest.mark.parametrize("timeout", [float("nan"), float("inf"), -1, True, "0"])
def test_lock_rejects_invalid_timeout_before_open(tmp_path, timeout):
    path = tmp_path / "resolve.lock"
    with pytest.raises(ValueError, match="finite nonnegative"), resolve_worker_lock(path, timeout=timeout):
        pass
    assert not path.exists()


def test_lock_refuses_concurrent_worker_and_releases_afterward(tmp_path):
    path = tmp_path / "resolve.lock"
    with resolve_worker_lock(path):
        with pytest.raises(ResolveLockError, match="busy"), resolve_worker_lock(path, timeout=0):
            pass
    with resolve_worker_lock(path, timeout=0):
        pass


def test_lock_releases_after_exception(tmp_path):
    path = tmp_path / "resolve.lock"
    with pytest.raises(ValueError), resolve_worker_lock(path):
        raise ValueError("failure")
    with resolve_worker_lock(path, timeout=0):
        pass


def test_lock_refuses_symlink(tmp_path):
    target = tmp_path / "target"
    target.write_text("keep")
    link = tmp_path / "resolve.lock"
    link.symlink_to(target)
    with pytest.raises(ResolveLockError, match="cannot open"), resolve_worker_lock(link):
        pass
    assert target.read_text() == "keep"


def test_lock_refuses_another_process(tmp_path):
    path = tmp_path / "resolve.lock"
    script = (
        "import sys; from pathlib import Path; "
        "from video_studio.resolve_worker_lock import resolve_worker_lock; "
        "lock=resolve_worker_lock(Path(sys.argv[1]), timeout=0); lock.__enter__()"
    )
    with resolve_worker_lock(path):
        result = subprocess.run([sys.executable, "-c", script, str(path)], capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "Resolve worker is busy" in result.stderr
