#!/usr/bin/env python3
"""Reproducible, credential-free offline release smoke check.

Uses a temporary data directory, disables all configured pages, and installs a
Python socket guard in each child CLI process. Never calls Meta, LLM, Pexels,
or public URLs, and never edits a real application database or configuration.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
LAYOUTS = ("photo-headline", "split", "framed")
GUARD_SOURCE = """
import socket

def _deny_network(*args, **kwargs):
    raise RuntimeError("offline_release_check: outbound sockets disabled")

socket.socket.connect = _deny_network
socket.socket.connect_ex = _deny_network
socket.create_connection = _deny_network
socket.getaddrinfo = _deny_network
"""


def _assert(condition: bool, description: str) -> None:
    if not condition:
        raise AssertionError(description)


def _cli(label: str, arguments: list[str], environment: dict[str, str],
         checks: list[dict[str, object]]) -> dict:
    command = [sys.executable, "-m", "faceless_ig", *arguments]
    completed = subprocess.run(
        command, cwd=ROOT, env=environment, capture_output=True,
        text=True, timeout=60, check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"{label} exited {completed.returncode}: "
            f"{completed.stderr[-1200:]} {completed.stdout[-1200:]}"
        )
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"{label} did not return JSON") from exc
    checks.append({"name": label, "exit_code": completed.returncode})
    return result


def _environment(workdir: Path) -> dict[str, str]:
    guard = workdir / "offline_guard"
    guard.mkdir()
    (guard / "sitecustomize.py").write_text(GUARD_SOURCE, encoding="utf-8")

    env = os.environ.copy()
    for key in tuple(env):
        if (key in {"OPENAI_API_KEY", "PEXELS_API_KEY", "PUBLIC_DOMAIN",
                    "FGI_CONFIG", "LLM_BASE_URL", "GH_TOKEN", "GITHUB_TOKEN"}
                or key.startswith(("IG_", "META_", "OPENAI_", "PEXELS_"))):
            env.pop(key)
    env["PYTHONPATH"] = str(guard) + os.pathsep + str(ROOT)
    env["PYTHONNOUSERSITE"] = "1"
    env["TMPDIR"] = str(workdir)
    return env


def _verify_guard(env: dict[str, str]) -> None:
    attempt = subprocess.run(
        [sys.executable, "-c",
         "import socket; socket.create_connection(('127.0.0.1', 1))"],
        cwd=ROOT, env=env, text=True, capture_output=True, timeout=10,
        check=False,
    )
    _assert(attempt.returncode != 0 and
            "offline_release_check: outbound sockets disabled" in attempt.stderr,
            "Python network guard did not block a socket connection")


def _config(workdir: Path) -> Path:
    raw = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    raw["data_dir"] = str(workdir / "data")
    raw["public_base_url"] = ""
    raw["publishing_enabled"] = False
    raw["images"] = {"provider": "editorial_graphic"}
    raw["offers"] = []
    raw["funnel_tracking"] = {"enabled": False}
    raw["insights"]["enabled"] = False
    for page in raw["pages"]:
        page["enabled"] = False
        page["auto_publish"] = False
        page["instagram"]["account_id"] = ""
    config_path = workdir / "config.json"
    config_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    return config_path


def _verify_rendered_images(directory: Path) -> dict[str, int]:
    images = sorted(directory.glob("*.jpg"))
    _assert(len(images) == 9, f"expected nine layout previews, got {len(images)}")
    layouts: Counter[str] = Counter()
    for image_path in images:
        matches = [template for template in LAYOUTS
                   if image_path.stem.endswith("-" + template)]
        _assert(len(matches) == 1, f"unrecognized image template: {image_path.name}")
        layouts[matches[0]] += 1
        with Image.open(image_path) as image:
            image.verify()
        with Image.open(image_path) as image:
            _assert(image.format == "JPEG" and image.size == (1080, 1350)
                    and image.mode == "RGB",
                    f"invalid rendered image: {image_path.name}")
    _assert(all(layouts[template] == 3 for template in LAYOUTS),
            f"expected three previews per layout, got {dict(layouts)}")
    return dict(layouts)


def check() -> dict[str, object]:
    checks: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix="faceless-ig-offline-release-") as temp:
        workdir = Path(temp).resolve()
        env = _environment(workdir)
        _verify_guard(env)
        config_path = _config(workdir)
        config_args = ["--config", str(config_path)]
        demo_dir = workdir / "demo"

        demo = _cli("demo-all-templates",
                    ["demo", "--all-templates", "--output", str(demo_dir)],
                    env, checks)
        _assert(demo.get("demo_only") is True and demo.get("published") is False,
                "demo unexpectedly claimed live activity")
        layouts = _verify_rendered_images(demo_dir)

        doctor = _cli("doctor-offline", config_args + ["doctor"], env, checks)
        _assert(doctor.get("ready_for_live") is False and
                doctor.get("live_checks_requested") is False,
                "uncommissioned configuration was reported live-ready")
        _assert(not (workdir / "data" / "state.sqlite3").exists(),
                "read-only doctor created a database")

        worker = _cli("disabled-worker-tick",
                      config_args + ["run", "--once"], env, checks)
        _assert(worker.get("errors") == 0 and
                worker.get("generated") == [] and worker.get("published") == [] and
                worker.get("generation_attempts") == 0,
                "disabled offline worker unexpectedly performed work")

        status = _cli("worker-status", config_args + ["status"], env, checks)
        _assert(status.get("worker_alive") is True,
                "completed worker tick did not persist its heartbeat")

        archive = workdir / "backup.zip"
        backup = _cli("validated-backup",
                      config_args + ["backup", "--output", str(archive)],
                      env, checks)
        _assert(backup.get("restore_validation") is True and archive.is_file(),
                "backup was not self-validated")

        inspected = _cli("inspect-backup", ["inspect-backup", str(archive)],
                         env, checks)
        _assert(inspected.get("valid") is True, "backup inspection failed")

        restored = _cli("restore-backup",
                        ["restore-backup", str(archive), "--destination",
                         str(workdir / "restored")], env, checks)
        _assert(restored.get("restored") is True and
                restored.get("globally_paused") is True,
                "restored data was not safely paused")

        report = _cli("empty-account-report", config_args + ["report"],
                      env, checks)
        _assert(report.get("post_states") == [] and
                report.get("insights_coverage", {}).get("by_page") == [],
                "offline empty-account report fabricated observations")

    return {
        "status": "passed",
        "scope": "credential-free offline release integration",
        "python": sys.version.split()[0],
        "cli_checks_passed": len(checks),
        "cli_checks": checks,
        "rendered_jpegs": 9,
        "rendered_layout_counts": layouts,
        "jpeg_dimensions": [1080, 1350],
        "jpeg_mode": "RGB",
        "network_guard_verified": True,
        "external_api_calls": False,
        "publications": 0,
        "deployment": False,
        "limitations": "Disabled-page smoke check; not a live Meta/LLM/Pexels or public-host test.",
    }


if __name__ == "__main__":
    try:
        print(json.dumps(check(), indent=2, sort_keys=True))
    except Exception as exc:
        print(json.dumps({
            "status": "failed", "error_type": type(exc).__name__,
            "error": str(exc),
        }), file=sys.stderr)
        raise SystemExit(1)
