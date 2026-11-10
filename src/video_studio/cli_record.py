"""`video-studio record` records you with Cap and sends the video to FilmFusion. `record import <file>` does the same
for a recording you already made (a Cap .cap project, or an .mp4).

Cap (CapSoftware/Cap) is AGPL-3.0. It is never imported or copied: this module starts the separately installed `cap`
program as a subprocess with an argument list, reads its JSON output, and leaves the recording on disk. See
docs/RECORD.md."""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

CAP_LINK = "https://cap.so/download"
VIDEO_SUFFIXES = (".mp4", ".mov", ".m4v")
COUNTDOWN_SECONDS = 3
STOP_TIMEOUT_SECONDS = 180


def cap_binary() -> str | None:
    """The Cap program: VS_CAP_BIN if set, else ~/.cap/bin/cap, else `cap` on PATH. None when none of them exists."""
    if override := os.environ.get("VS_CAP_BIN"):
        return override if Path(override).expanduser().is_file() else None
    installed = Path.home() / ".cap" / "bin" / "cap"
    if installed.is_file():
        return str(installed)
    return shutil.which("cap")


def _cap(binary: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([binary, *args], capture_output=True, text=True, check=False)


def _json(proc: subprocess.CompletedProcess):
    """The JSON object or list a Cap command printed on stdout, or None."""
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return None


def _devices(binary: str, kind: str) -> list[dict]:
    data = _json(_cap(binary, "record", kind, "--json"))
    return data if isinstance(data, list) else []


def _default_screen(binary: str) -> str | None:
    screens = _devices(binary, "screens")
    main = next((s for s in screens if s.get("primary")), screens[0] if screens else None)
    return str(main["id"]) if main and main.get("id") is not None else None


def _default_camera(binary: str) -> str | None:
    cameras = _devices(binary, "cameras")
    return str(cameras[0]["deviceId"]) if cameras and cameras[0].get("deviceId") else None


def _default_mic(binary: str) -> str | None:
    mics = _devices(binary, "mics")
    return str(mics[0]["name"]) if mics and mics[0].get("name") else None


def _recordings_dir() -> Path:
    """Where new recordings go: VS_RECORD_DIR, else ~/Movies/Cap (the folder Cap itself uses)."""
    folder = Path(os.environ.get("VS_RECORD_DIR") or Path.home() / "Movies" / "Cap").expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _no_cap(console) -> int:
    console.print(f"Cap is not installed, so this cannot record yet. Install it from {CAP_LINK} and run this again.")
    return 1


def _make_mp4(binary: str, project: Path, console) -> Path | None:
    """Export a .cap project to an .mp4 next to it. None (after one plain sentence) if Cap could not."""
    out = project.with_suffix(".mp4")
    console.print("Making the video file...")
    proc = _cap(binary, "export", str(project), "-o", str(out), "--json")
    if proc.returncode != 0 or not out.is_file():
        console.print(
            "Could not make a video from that recording. Try again with: "
            f"video-studio record import {shlex.quote(str(project))}"
        )
        return None
    return out


def _send(mp4: Path, console) -> int:
    """Upload the MP4 as source footage and say what to do next. Uses the same upload as `caption`."""
    from video_studio import cli

    up = cli.upload_with_progress(cli._client(), mp4, console)
    if up.get("status") != "ready":
        reason = up.get("error") or "the file was not accepted"
        console.print(
            f"FilmFusion did not take that video: {reason}. Check the file, then try: video-studio uploads add"
        )
        return 1
    console.print(f"Your video is ready on FilmFusion (upload {up['id']}).")
    console.print(f"Next, tidy it up: video-studio caption {shlex.quote(str(mp4))} --open")
    return 0


def _record(args: argparse.Namespace) -> int:
    from video_studio import cli

    console = cli._console()
    binary = cap_binary()
    if binary is None:
        return _no_cap(console)
    screen = None if args.no_screen else (args.screen or _default_screen(binary))
    camera = args.camera or _default_camera(binary)
    mic = args.mic or _default_mic(binary)
    if screen is None and camera is None:
        console.print("Nothing to record: no screen or camera was found. Plug one in and try again.")
        return 1

    for n in range(COUNTDOWN_SECONDS, 0, -1):
        console.print(f"Recording starts in {n}...")
        time.sleep(1)

    project = _recordings_dir() / f"recording-{time.strftime('%Y%m%d-%H%M%S')}.cap"
    start = ["record", "start", "--detach", "--path", str(project)]
    if screen is not None:
        start += ["--screen", screen, "--system-audio"]
    if camera is not None:
        start += ["--camera", camera]
    if mic is not None:
        start += ["--mic", mic]
    started = _json(_cap(binary, *start, "--json"))
    if not isinstance(started, dict) or not started.get("recordingId"):
        console.print(
            "Could not start the recording. Check that Cap is open and allowed to use the screen and camera, "
            "then try again."
        )
        return 1
    project = Path(started.get("path") or project)

    console.print(f"Recording. Press Enter to stop. The file is {project}")
    try:
        input()
    except (EOFError, KeyboardInterrupt):
        console.print("")
    stopped = _cap(
        binary, "record", "stop", "--id", str(started["recordingId"]), "--timeout", str(STOP_TIMEOUT_SECONDS), "--json"
    )
    if stopped.returncode != 0:
        console.print(
            "Could not stop the recording cleanly. Stop it in Cap, then send it with: "
            f"video-studio record import {shlex.quote(str(project))}"
        )
        return 1
    console.print("Recording saved.")

    mp4 = _make_mp4(binary, project, console)
    if mp4 is None:
        return 1
    return _send(mp4, console)


def _import(args: argparse.Namespace) -> int:
    from video_studio import cli

    console = cli._console()
    src = Path(args.file).expanduser()
    if not src.exists():
        console.print(f"No file at {src}. Check the name and try again.")
        return 1
    if src.suffix.lower() in VIDEO_SUFFIXES:
        return _send(src, console)
    if src.suffix.lower() == ".cap":
        binary = cap_binary()
        if binary is None:
            return _no_cap(console)
        mp4 = _make_mp4(binary, src, console)
        if mp4 is None:
            return 1
        return _send(mp4, console)
    console.print("That is not a Cap recording (.cap) or an MP4 video. Pick one of those and try again.")
    return 1


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("record", help="Record yourself with Cap and send the video to FilmFusion")
    p.add_argument("--screen", help="screen to record (default: your main screen)")
    p.add_argument("--camera", help="camera to record (default: your first camera)")
    p.add_argument("--mic", help="microphone to record (default: your first microphone)")
    p.add_argument("--no-screen", action="store_true", help="record the camera only, no screen")
    p.set_defaults(func=_record)
    actions = p.add_subparsers(dest="record_cmd", metavar="import")
    imp = actions.add_parser("import", help="Send a Cap recording (.cap) or an MP4 you already made to FilmFusion")
    imp.add_argument("file")
    imp.set_defaults(func=_import)
