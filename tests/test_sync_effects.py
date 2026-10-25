"""scripts/sync_effects.sh with fake ssh/rsync on PATH: --dry-run only prints, a real run copies then checks."""

import json
import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sync_effects.sh"
FAKE = """#!/usr/bin/env bash
echo "$(basename "$0") $*" >> "$CALLS"
if [[ "$(basename "$0")" == ssh && "$*" == *sha256sum* ]]; then shasum -a 256 "$PACK/effects-manifest.json"; fi
"""


def _run(tmp_path: Path, *args: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    pack = tmp_path / "pack"
    (pack / "luts").mkdir(parents=True)
    (pack / "luts" / "a.cube").write_text("LUT_3D_SIZE 2\n")
    manifest = {"assets": [{"path": "luts/a.cube"}], "total_bytes": 14}
    (pack / "effects-manifest.json").write_text(json.dumps(manifest))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("ssh", "rsync"):
        (bin_dir / name).write_text(FAKE)
        (bin_dir / name).chmod(0o755)
    calls = tmp_path / "calls.log"
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CALLS": str(calls), "PACK": str(pack)}
    env["VS_SYNC_HOST"] = "fakehost"
    proc = subprocess.run(["bash", str(SCRIPT), *args, str(pack)], env=env, capture_output=True, text=True)
    return proc, calls.read_text().splitlines() if calls.exists() else []


def test_dry_run_touches_nothing_remote(tmp_path):
    proc, calls = _run(tmp_path, "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert calls == []
    assert "ssh fakehost mkdir\\ -p\\ /opt/video-studio/effects" in proc.stdout  # printf %q, copy-pastable
    assert proc.stdout.count("rsync ") == 2 and "fakehost:/opt/video-studio/effects/" in proc.stdout


def test_real_run_copies_assets_then_manifest_and_checks_it(tmp_path):
    proc, calls = _run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert [c.split()[0] for c in calls] == ["ssh", "rsync", "rsync", "ssh"]
    assert "--exclude effects-manifest.json" in calls[1] and calls[2].endswith("effects-manifest.json")
    assert "synced to fakehost:/opt/video-studio/effects" in proc.stdout
