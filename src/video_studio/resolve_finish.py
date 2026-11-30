"""Finish an exported timeline in DaVinci Resolve Studio and render it to MP4.

Flow for one job: parse the FCPXML written by studio/timeline_export.py, start or attach to Resolve headless,
create a throwaway project named ``vs-<job id>-<8 hex>``, import the media and the timeline, render H.264 MP4 at the
preset size, close and delete only that project, and move the output into place.

Design notes:
- This file is stdlib-only and runs in two places. The FilmFusion process calls ``finish_with_resolve``, which spawns
  Resolve's bundled ``ResolvePython`` (Python 3.14) on this file as a driver script. The driver loads the native
  scripting module and calls ``run_finish``. Keeping the native library out of the server process follows
  resolve_bridge.py.
- ``run_finish`` takes an injected Resolve-like object, so the call order, project isolation, timeout and cleanup
  behaviour are unit-tested without Resolve.
- Resolve cannot bind a project library at launch and does not honour cooperative locks (resolve_headless.py), so
  project isolation here means "only ever touch the project this run created". It does not isolate tenants.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

# Constants are duplicated from resolve_bridge.py and resolve_headless.py on purpose: the driver runs under
# ResolvePython, where the video_studio package is not importable.
RESOLVE_APP = Path("/Applications/DaVinci Resolve/DaVinci Resolve.app")
RESOLVE_EXECUTABLE = RESOLVE_APP / "Contents" / "MacOS" / "Resolve"
RESOLVE_PYTHON = RESOLVE_APP / "Contents" / "Applications" / "ResolvePython"
RESOLVE_SCRIPTING_DIR = Path("/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting")
RESOLVE_SCRIPT_LIB = RESOLVE_APP / "Contents" / "Libraries" / "Fusion" / "fusionscript.so"
DEFAULT_LOCK_PATH = Path.home() / ".cache" / "video-studio" / "resolve" / "worker.lock"
DEFAULT_LOCK_TIMEOUT_S = 30.0
_CHILD_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "__CF_USER_TEXT_ENCODING",
)

PROJECT_PREFIX = "vs-"
_JOB_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,40}\Z")
_TOKEN_RE = re.compile(r"[0-9a-f]{8}\Z")
PROJECT_NAME_RE = re.compile(r"vs-[A-Za-z0-9_-]{1,40}-[0-9a-f]{8}\Z")
_FAILED_STATES = frozenset({"Failed", "Cancelled", "Background Render Cancelled", "Remote Render Cancelled"})
_STARTUP_POLL_S = 2.0
_TERMINATE_GRACE_S = 10.0
_SUBPROCESS_GRACE_S = 120.0


@dataclass(frozen=True)
class Preset:
    width: int
    height: int
    format: str
    codec: str
    fps: float | None = None


PRESETS: dict[str, Preset] = {
    # 9:16 vertical short-form, the FilmFusion default.
    "vertical_1080x1920_h264": Preset(width=1080, height=1920, format="mp4", codec="H264"),
    "horizontal_1920x1080_h264": Preset(width=1920, height=1080, format="mp4", codec="H264"),
}
DEFAULT_PRESET = "vertical_1080x1920_h264"


class ResolveFinishError(RuntimeError):
    """Resolve could not finish the timeline."""


class ResolveUnavailableError(ResolveFinishError):
    """DaVinci Resolve Studio is not installed, or it did not start or attach."""


class ResolveTimeoutError(ResolveFinishError):
    """The render did not finish within the timeout."""


class ResolveRenderError(ResolveFinishError):
    """Resolve reported a failed render, or produced no output."""


class ResolveCleanupError(ResolveFinishError):
    """The throwaway project could not be closed or deleted."""


@dataclass(frozen=True)
class FinishPlan:
    project_name: str
    timeline_path: str
    media_paths: tuple[str, ...]
    stage_dir: str
    out_name: str
    timeline_name: str
    width: int
    height: int
    format: str
    codec: str
    timeout_s: float
    poll_s: float
    fps: float | None = None


@dataclass(frozen=True)
class FinishResult:
    output: Path
    project_name: str
    remaining_project_names: tuple[str, ...]


def project_name_for(job_id: str, token: str | None = None) -> str:
    """Return ``vs-<job id>-<8 hex>``. Rejects job ids that could escape the naming scheme."""
    if not isinstance(job_id, str) or not _JOB_ID_RE.match(job_id):
        raise ValueError("job id must be 1-40 letters, digits, '-' or '_'")
    token = uuid.uuid4().hex[:8] if token is None else token
    if not _TOKEN_RE.match(token):
        raise ValueError("project token must be 8 lowercase hex characters")
    return f"{PROJECT_PREFIX}{job_id}-{token}"


@dataclass
class _RenderState:
    in_progress: bool = False


def _clean_resolve_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a minimal environment for ResolvePython and Resolve -nogui without worker secrets."""
    src = os.environ if source is None else source
    env = {key: src[key] for key in _CHILD_ENV_ALLOWLIST if key in src}
    env["RESOLVE_SCRIPT_API"] = str(RESOLVE_SCRIPTING_DIR)
    env["RESOLVE_SCRIPT_LIB"] = str(RESOLVE_SCRIPT_LIB)
    return env


def _require(value: object, action: str) -> None:
    if not value:
        raise ResolveFinishError(f"DaVinci Resolve refused to {action}")


def _validate_plan(plan: FinishPlan) -> None:
    if not PROJECT_NAME_RE.match(plan.project_name):
        raise ValueError("refusing to use a project name that was not generated by project_name_for")
    if not Path(plan.stage_dir).is_absolute():
        raise ValueError("stage_dir must be an absolute path")
    if plan.width <= 0 or plan.height <= 0:
        raise ValueError("render size must be positive")
    if not (plan.timeout_s > 0 and plan.poll_s > 0):
        raise ValueError("timeout and poll interval must be positive")


def _render(project, plan: FinishPlan, clock, sleep, *, state: _RenderState | None = None) -> str:
    _require(project.SetSetting("timelineResolutionWidth", str(plan.width)), "set the timeline width")
    _require(project.SetSetting("timelineResolutionHeight", str(plan.height)), "set the timeline height")

    if plan.fps is not None:
        _require(project.SetSetting("timelineFrameRate", f"{plan.fps:g}"), "set the master frame rate")
    pool = project.GetMediaPool()
    if pool is None:
        raise ResolveFinishError("the throwaway project has no media pool")
    if plan.media_paths:
        # Plain paths: Resolve 21.2 treats {"FilePath": ...} as an image-sequence clip info and imports nothing.
        items = pool.ImportMedia([str(path) for path in plan.media_paths])
        if not items:
            raise ResolveFinishError("DaVinci Resolve did not import the media")
    timeline = pool.ImportTimelineFromFile(
        plan.timeline_path, {"timelineName": plan.timeline_name, "importSourceClips": True}
    )
    if not timeline:
        raise ResolveFinishError("DaVinci Resolve could not import the timeline")

    _require(project.SetCurrentTimeline(timeline), "make the imported timeline current")
    _require(project.SetCurrentRenderFormatAndCodec(plan.format, plan.codec), "select the MP4 H.264 render format")
    _require(
        project.SetRenderSettings(
            {
                "SelectAllFrames": True,
                "TargetDir": plan.stage_dir,
                "CustomName": plan.out_name,
                "UseUniqueFilenames": False,
                "ExportVideo": True,
                "ExportAudio": True,
                "FormatWidth": plan.width,
                "FormatHeight": plan.height,
                **({"FrameRate": plan.fps, "VideoQuality": 16000, "AudioCodec": "aac"} if plan.fps else {}),
            }
        ),
        "apply the render settings",
    )
    job_id = project.AddRenderJob()
    if not job_id:
        raise ResolveRenderError("DaVinci Resolve refused to queue the render job")
    _require(project.StartRendering([job_id]), "start the render")
    if state is not None:
        state.in_progress = True
    _wait_for_render(project, job_id, plan, clock, sleep, state=state)

    output = Path(plan.stage_dir) / f"{plan.out_name}.{plan.format}"
    if not output.is_file() or output.stat().st_size == 0:
        raise ResolveRenderError("render reported complete but no output file was written")
    return str(output)


def _wait_for_render(
    project, job_id: str, plan: FinishPlan, clock, sleep, *, state: _RenderState | None = None
) -> None:
    deadline = clock() + plan.timeout_s
    while True:
        status = project.GetRenderJobStatus(job_id) or {}
        job_state = status.get("JobStatus")
        if job_state == "Complete":
            if state is not None:
                state.in_progress = False
            return
        if job_state in _FAILED_STATES:
            if state is not None:
                state.in_progress = False
            detail = status.get("Error") or "no detail from Resolve"
            raise ResolveRenderError(f"render {job_state.lower()}: {detail}")
        if clock() >= deadline:
            with contextlib.suppress(Exception):  # best effort; the caller still deletes the project
                project.StopRendering()
                if state is not None:
                    state.in_progress = False
            raise ResolveTimeoutError(
                f"render did not finish within {plan.timeout_s:g} s (last state: {job_state or 'unknown'})"
            )
        sleep(plan.poll_s)


def _cleanup(pm, project, name: str, previous_name: str | None, *, stop_render: bool = False) -> str | None:
    """Close and delete the throwaway project, then restore the user's previous project if it was switched.

    Never deletes anything except ``name`` and never surfaces ``previous_name``.
    Returns a description of any failure, or None.
    """
    if not PROJECT_NAME_RE.match(name):
        return "refusing to delete a project this run did not create"
    errors: list[str] = []
    should_stop = stop_render
    if not should_stop:
        is_rendering = getattr(project, "IsRenderingInProgress", None)
        if callable(is_rendering):
            with contextlib.suppress(Exception):
                should_stop = bool(is_rendering())
    if should_stop:
        try:
            project.StopRendering()
        except Exception as exc:
            errors.append(f"could not stop render on {name}: {exc}")
    try:
        closed = pm.CloseProject(project)
    except Exception as exc:
        errors.append(f"could not close {name}: {exc}")
    else:
        if not closed:
            errors.append(f"could not close {name}")
    try:
        deleted = pm.DeleteProject(name)
    except Exception as exc:
        errors.append(f"could not delete throwaway project {name}: {exc}")
    else:
        if not deleted:
            errors.append(f"could not delete throwaway project {name}")
    if previous_name and previous_name != name:
        try:
            current = pm.GetCurrentProject()
            if current is None or current.GetName() != previous_name:
                if not pm.LoadProject(previous_name):
                    errors.append("could not restore the previous project")
        except Exception:
            errors.append("could not restore the previous project")
    return "; ".join(errors) or None


def run_finish(resolve, plan: FinishPlan, *, clock=time.monotonic, sleep=time.sleep) -> dict:
    """Render ``plan`` in a throwaway project on ``resolve`` and clean it up. Returns the staged output path."""
    _validate_plan(plan)
    pm = resolve.GetProjectManager()
    if pm is None:
        raise ResolveUnavailableError("DaVinci Resolve returned no project manager")
    previous = pm.GetCurrentProject()
    previous_name = previous.GetName() if previous else None
    project = pm.CreateProject(plan.project_name)
    if not project:
        raise ResolveFinishError(f"DaVinci Resolve could not create project {plan.project_name}")

    render_state = _RenderState()
    try:
        output = _render(project, plan, clock, sleep, state=render_state)
    except BaseException as exc:
        cleanup_error = _cleanup(pm, project, plan.project_name, previous_name, stop_render=render_state.in_progress)
        if cleanup_error:
            exc.add_note(cleanup_error)
        raise

    cleanup_error = _cleanup(pm, project, plan.project_name, previous_name)
    if cleanup_error:
        raise ResolveCleanupError(cleanup_error)
    listing = pm.GetProjectListInCurrentFolder() or []
    remaining = tuple(name for name in listing if name == plan.project_name)
    return {"output": output, "project_name": plan.project_name, "remaining_project_names": list(remaining)}


def media_paths_from_fcpxml(xml_text: str, job_dir: Path) -> list[str]:
    """Return the local media paths referenced by FCPXML ``<asset src=...>`` entries.

    Every path must resolve inside ``job_dir``; anything else is refused so Resolve can only import job media.
    """
    root = ET.fromstring(xml_text)  # noqa: S314 - input is our own exporter's output, read from the job dir
    job_root = Path(job_dir).resolve()
    paths: list[str] = []
    # The exporter puts the file URL in <asset><media-rep src=...>; <asset src=...> is accepted too.
    for node in root.iter():
        if node.tag not in ("asset", "media-rep"):
            continue
        src = node.get("src")
        if not src:
            continue
        parts = urlsplit(src)
        if parts.scheme not in ("", "file"):
            raise ValueError(f"media reference is not a local file: {src}")
        if parts.netloc not in ("", "localhost") or (parts.scheme == "" and parts.netloc):
            raise ValueError(f"media reference has a remote host: {src}")
        if parts.query or parts.fragment:
            raise ValueError(f"media reference must not contain URL query or fragment: {src}")
        path = Path(unquote(parts.path))
        if not path.is_absolute():
            raise ValueError(f"media reference must be absolute: {src}")
        if job_root not in path.resolve().parents:
            raise ValueError(f"media is outside the job directory: {path}")
        paths.append(str(path))
    if not paths:
        raise ValueError("FCPXML has no asset media to import")
    return paths


def _load_scripting_module():
    scripting_root = Path(os.environ.get("RESOLVE_SCRIPT_API") or RESOLVE_SCRIPTING_DIR)
    module_dir = scripting_root / "Modules"
    if not (module_dir / "DaVinciResolveScript.py").is_file():
        raise ResolveUnavailableError("DaVinci Resolve Studio scripting module is not installed")
    os.environ.setdefault("RESOLVE_SCRIPT_API", str(scripting_root))
    os.environ.setdefault("RESOLVE_SCRIPT_LIB", str(RESOLVE_SCRIPT_LIB))
    sys.path.insert(0, str(module_dir))
    import DaVinciResolveScript as bridge  # noqa: N813 - Resolve's module name

    return bridge


def _ready(resolve) -> bool:
    try:
        return resolve is not None and resolve.GetProjectManager() is not None
    except Exception:
        return False


def _pid_is_alive(pid: int) -> bool:
    with contextlib.suppress(ChildProcessError, OSError):
        waited_pid, _ = os.waitpid(pid, os.WNOHANG)
        if waited_pid == pid:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _signal_spawned_pid(pid: int, sig: int) -> None:
    if pid <= 1 or pid == os.getpid():
        return
    with contextlib.suppress(OSError):
        pgid = os.getpgid(pid)
        if pgid == pid and pgid != os.getpgrp():
            os.killpg(pgid, sig)
            return
    with contextlib.suppress(OSError):
        os.kill(pid, sig)


def _terminate_pid_file(
    pid_path: Path | None,
    *,
    grace_s: float = _TERMINATE_GRACE_S,
    wait_before_term_s: float = 0.0,
) -> None:
    if pid_path is None or not pid_path.is_file():
        return
    try:
        raw = pid_path.read_text(encoding="utf-8").strip()
        pid = int(raw)
    except (OSError, ValueError):
        with contextlib.suppress(OSError):
            pid_path.unlink(missing_ok=True)
        return

    try:
        if pid <= 1 or pid == os.getpid():
            return
        if wait_before_term_s > 0:
            wait_deadline = time.monotonic() + wait_before_term_s
            while time.monotonic() < wait_deadline:
                if not _pid_is_alive(pid):
                    return
                time.sleep(0.05)
        if not _pid_is_alive(pid):
            return
        _signal_spawned_pid(pid, signal.SIGTERM)
        term_deadline = time.monotonic() + max(grace_s, 0.0)
        while time.monotonic() < term_deadline:
            if not _pid_is_alive(pid):
                return
            time.sleep(0.05)
        if _pid_is_alive(pid):
            _signal_spawned_pid(pid, signal.SIGKILL)
    finally:
        with contextlib.suppress(OSError):
            pid_path.unlink(missing_ok=True)


def _connect_or_start(
    bridge,
    *,
    executable: Path,
    startup_timeout_s: float,
    popen=subprocess.Popen,
    clock=time.monotonic,
    sleep=time.sleep,
    exists=Path.is_file,
    log_path: Path | None = None,
    pid_path: Path | None = None,
):
    """Attach to a running Resolve, or start ``Resolve -nogui`` and wait for scripting to answer.

    Returns ``(resolve, started)``. ``started`` is True only when this call launched Resolve, so the driver knows to
    quit it. Never changes Resolve preferences.
    """
    resolve = bridge.scriptapp("Resolve")
    if _ready(resolve):
        return resolve, False
    if not exists(executable):
        raise ResolveUnavailableError("DaVinci Resolve Studio executable was not found")

    log = open(log_path, "ab") if log_path else subprocess.DEVNULL  # noqa: SIM115 - closed below on failure
    try:
        proc = popen(
            [str(executable), "-nogui"],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=_clean_resolve_env(),
        )
    finally:
        if log_path and log is not subprocess.DEVNULL:
            log.close()

    if pid_path is not None:
        child_pid = getattr(proc, "pid", None)
        if isinstance(child_pid, int) and child_pid > 1:
            with contextlib.suppress(OSError):
                pid_path.write_text(f"{child_pid}\n", encoding="utf-8")

    deadline = clock() + startup_timeout_s
    while True:
        code = proc.poll()
        if code is not None:
            if pid_path is not None:
                with contextlib.suppress(OSError):
                    pid_path.unlink(missing_ok=True)
            raise ResolveUnavailableError(f"DaVinci Resolve exited during startup with status {code}")
        resolve = bridge.scriptapp("Resolve")
        if _ready(resolve):
            return resolve, True
        if clock() >= deadline:
            # Only our own child. Give it a grace period, then escalate; never sweep other processes.
            proc.terminate()
            try:
                proc.wait(timeout=_TERMINATE_GRACE_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            if pid_path is not None:
                with contextlib.suppress(OSError):
                    pid_path.unlink(missing_ok=True)
            raise ResolveUnavailableError(
                f"DaVinci Resolve did not become ready for scripting within {startup_timeout_s:g} s"
            )
        sleep(_STARTUP_POLL_S)


def _private_resolve(bridge, database: str):
    resolve = bridge.scriptapp("Resolve")
    if not _ready(resolve):
        raise ResolveUnavailableError("the private Resolve session is still starting")
    manager = resolve.GetProjectManager()
    current = manager.GetCurrentDatabase() or {}
    libraries = manager.GetDatabaseList() or []
    if (
        current.get("DbName") != database
        or str(current.get("DbType")).lower() != "disk"
        or [library.get("DbName") for library in libraries] != [database]
    ):
        raise ResolveFinishError("could not verify the private Resolve project library")
    return resolve


def _run_private_driver(command, env, executable, stage, result, startup_timeout, render_timeout, log):
    """Own a headless process and probe it with fresh ResolvePython clients until its private library is ready."""
    running = subprocess.check_output(["/bin/ps", "-axo", "comm="], text=True).splitlines()
    if any(line.strip() == str(executable) for line in running):
        raise ResolveUnavailableError("another Resolve session is already open")
    database = "Studio" + uuid.uuid4().hex
    # Use a short, local, private runtime path even for jobs on a slow volume or under a long directory name.
    with tempfile.TemporaryDirectory(prefix="vsr-", dir="/private/tmp") as directory:
        runtime = Path(directory)
        library = runtime / "library"
        (library / "Resolve Projects/Users/guest/Projects").mkdir(parents=True)
        client = list(command)
        driver = runtime / "client.py"
        shutil.copyfile(client[1], driver)
        client[1] = str(driver)
        local_plan = runtime / "plan.json"
        plan_arg = client.index("--plan") + 1
        shutil.copyfile(client[plan_arg], local_plan)
        client[plan_arg] = str(local_plan)
        child = dict(env)
        for key, name in (
            ("BMD_RESOLVE_CONFIG_DIR", "settings"),
            ("BMD_RESOLVE_SUPPORT_DIR", "support"),
            ("BMD_RESOLVE_LOGS_DIR", "logs"),
            ("TMPDIR", "temp"),
        ):
            target = runtime / name
            target.mkdir()
            child[key] = str(target) + ("/" if key == "TMPDIR" else "")
        # A fresh Resolve install uses the account home as its first media volume. Its gallery
        # dialog blocks project creation under -nogui if that location is read-only.
        factory = executable.parent.parent / "Resources/default-config.dat"
        config = factory.read_text(encoding="utf-8")
        media_root = "Site.1.FS.1.Root = HOMEDIR"
        if config.count(media_root) != 1:
            raise ResolveUnavailableError("the factory Resolve media-storage configuration is unsupported")
        if any(ord(c) < 32 for c in str(stage)):
            raise ResolveUnavailableError("the job path cannot be used as a Resolve media volume")
        config = config.replace(media_root, f"Site.1.FS.1.Root = {runtime}")
        config = config.replace("Site.1.FS.2.Root = /Volumes", f"Site.1.FS.2.Root = {stage.parent.parent}")
        (runtime / "settings/config.dat").write_text(config, encoding="utf-8")
        child.update(PYTHONUTF8="1", HOME=str(runtime), CFFIXED_USER_HOME=str(runtime))
        (runtime / "settings/dblist.conf").write_text(f"{database}:{library}:*:::DISK\n", encoding="utf-8")
        home, job, workspace, scratch = map(
            lambda p: json.dumps(str(p)),
            (
                Path.home().resolve(),
                stage.parent.parent,
                stage,
                runtime,
            ),
        )
        profile = f"""(version 1)
(allow default)
(deny file-read* (subpath {home}) (subpath "/Volumes"))
(allow file-read* (subpath {job}))
(deny file-write*)
(allow file-write* (subpath {workspace}) (subpath {scratch}) (literal "/dev/null"))
(deny network-inbound network-outbound (local ip "*:*") (remote ip "*:*"))
(allow network-inbound (local ip "localhost:*"))
(allow network-outbound (remote ip "localhost:*"))"""
        deadline = time.monotonic() + startup_timeout
        for _ in range(2):
            restart = False
            native = subprocess.Popen(
                ["/usr/bin/sandbox-exec", "-p", profile, str(executable), "-nogui"],
                cwd=runtime,
                env=child,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

            def invoke(process, probe: bool, timeout: float) -> dict:
                # A launcher may exit before its scripting client. Wait for that client's atomic result.
                # Each attempt owns its result so a tardy probe cannot overwrite the render outcome.
                dest = runtime / (f"probe-{uuid.uuid4().hex}.json" if probe else "finished.json")
                args = list(client)
                args[args.index("--result") + 1] = str(dest)
                args.extend(["--database", database])
                if probe:
                    args.append("--probe")
                until = time.monotonic() + timeout
                reply = subprocess.run(
                    ["/usr/bin/sandbox-exec", "-p", profile, *args],
                    env=child,
                    cwd=runtime,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=timeout,
                    check=False,
                )
                log.write(reply.stdout[-4096:] + reply.stderr[-4096:])
                while not dest.is_file() and process.poll() is None and time.monotonic() < until:
                    time.sleep(0.2)
                if not dest.is_file():
                    if probe:
                        return {"error": "unavailable"}
                    raise ResolveFinishError("private Resolve driver returned without a completed render receipt")
                return json.loads(dest.read_text(encoding="utf-8"))

            try:
                while native.poll() is None and time.monotonic() < deadline:
                    time.sleep(_STARTUP_POLL_S)
                    try:
                        ready = invoke(native, True, max(1, min(30, deadline - time.monotonic())))
                    except subprocess.TimeoutExpired:
                        continue
                    if ready.get("error") == "unavailable":
                        continue
                    if not ready.get("ok"):
                        raise ResolveFinishError(ready.get("message", "private Resolve identity check failed"))
                    if (
                        f"Site.1.FS.1.Root = {runtime}"
                        not in (runtime / "settings/config.dat").read_text().splitlines()
                    ):
                        # First launch can regenerate the factory profile with a home-based gallery.
                        # Stop before creating any project, then fix that generated scratch profile.
                        restart = True
                        break
                    data = invoke(native, False, render_timeout + _SUBPROCESS_GRACE_S)
                    result.write_text(json.dumps(data), encoding="utf-8")
                    return
                if not restart:
                    raise ResolveUnavailableError("private Resolve did not become ready before the startup deadline")
            finally:
                if native.poll() is None:
                    native.terminate()
                    try:
                        native.wait(timeout=_TERMINATE_GRACE_S)
                    except subprocess.TimeoutExpired:
                        native.kill()
                        native.wait()
                debug = runtime / "logs/ResolveDebug.txt"
                if debug.is_file():
                    with debug.open("rb") as stream:
                        stream.seek(max(0, debug.stat().st_size - 8192))
                        log.write(stream.read())
            settings_file = runtime / "settings/config.dat"
            corrected, changed = re.subn(
                r"(?m)^Site\.1\.FS\.1\.Root = [^\r\n]+",
                f"Site.1.FS.1.Root = {runtime}",
                settings_file.read_text(encoding="utf-8"),
            )
            if changed != 1:
                raise ResolveUnavailableError("could not configure an isolated Resolve media volume")
            settings_file.write_text(corrected, encoding="utf-8")
        raise ResolveUnavailableError("Resolve did not retain its private media volume")


def _error_payload(exc: BaseException) -> dict:
    kinds = (
        (ResolveTimeoutError, "timeout"),
        (ResolveRenderError, "render"),
        (ResolveUnavailableError, "unavailable"),
        (ResolveCleanupError, "cleanup"),
    )
    kind = next((name for cls, name in kinds if isinstance(exc, cls)), "failed")
    notes = [str(note) for note in getattr(exc, "__notes__", ()) if note]
    message = f"{exc} (cleanup: {'; '.join(notes)})" if notes else str(exc)
    payload: dict[str, object] = {"ok": False, "error": kind, "message": message}
    if notes:
        payload["notes"] = notes
    return payload


def _driver_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="resolve_finish driver")
    parser.add_argument("--plan", required=True)
    parser.add_argument("--result", required=True)
    parser.add_argument("--executable", required=True)
    parser.add_argument("--startup-timeout", type=float, required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("--pid-file", default=None)
    parser.add_argument("--database")
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args(argv)

    pid_path = Path(args.pid_file) if args.pid_file else None
    payload: dict
    try:
        raw = json.loads(Path(args.plan).read_text(encoding="utf-8"))
        raw["media_paths"] = tuple(raw["media_paths"])
        plan = FinishPlan(**raw)
        bridge = _load_scripting_module()
        if args.database:
            resolve = _private_resolve(bridge, args.database)
            outcome = {"ready": True} if args.probe else run_finish(resolve, plan)
        else:
            resolve, started = _connect_or_start(
                bridge,
                executable=Path(args.executable),
                startup_timeout_s=args.startup_timeout,
                log_path=Path(args.log),
                pid_path=pid_path,
            )
            try:
                outcome = run_finish(resolve, plan)
            finally:
                if started:
                    with contextlib.suppress(Exception):
                        resolve.Quit()
                    _terminate_pid_file(pid_path, grace_s=_TERMINATE_GRACE_S, wait_before_term_s=1.0)
        payload = {"ok": True, **outcome}
    except ResolveFinishError as exc:
        payload = _error_payload(exc)
    except Exception as exc:  # report, never crash silently
        notes = [str(note) for note in getattr(exc, "__notes__", ()) if note]
        msg = f"{type(exc).__name__}: {exc}"
        if notes:
            msg = f"{msg} (cleanup: {'; '.join(notes)})"
        payload = {"ok": False, "error": "failed", "message": msg}
        if notes:
            payload["notes"] = notes

    if not payload.get("ok"):
        with contextlib.suppress(OSError), open(args.log, "a", encoding="utf-8") as log_file:
            log_file.write(f"resolve_finish driver error [{payload.get('error')}]: {payload.get('message')}\n")
            for note in payload.get("notes") or ():
                log_file.write(f"resolve_finish cleanup note: {note}\n")

    result_file = Path(args.result)
    tmp_result = result_file.with_suffix(".json.tmp")
    tmp_result.write_text(json.dumps(payload), encoding="utf-8")
    tmp_result.replace(result_file)
    return 0 if payload["ok"] else 1


def _resolve_lock_file(lock_path: Path | None) -> Path:
    if lock_path is not None:
        return Path(lock_path)
    env_lock = os.environ.get("VS_RESOLVE_LOCK_PATH")
    target = Path(env_lock) if env_lock else DEFAULT_LOCK_PATH
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return target


def finish_with_resolve(
    job_dir: Path | str,
    timeline_file: Path | str,
    out_path: Path | str,
    preset: str | Preset = DEFAULT_PRESET,
    *,
    timeout_s: float = 900.0,
    startup_timeout_s: float = 180.0,
    python: Path = RESOLVE_PYTHON,
    executable: Path = RESOLVE_EXECUTABLE,
    lock_path: Path | None = None,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    private: bool = False,
) -> FinishResult:
    """Finish the FCPXML ``timeline_file`` in Resolve Studio and write an MP4 to ``out_path``."""
    from video_studio.resolve_worker_lock import resolve_worker_lock

    if isinstance(preset, Preset):
        # The caller gives the size of the ffmpeg video, so Resolve renders the same frame size.
        if preset.width <= 0 or preset.height <= 0 or preset.width % 2 or preset.height % 2:
            raise ValueError(f"preset size must be positive and even: {preset.width}x{preset.height}")
        settings = preset
    else:
        if preset not in PRESETS:
            raise ValueError(f"unknown preset {preset!r}; choose one of {sorted(PRESETS)}")
        settings = PRESETS[preset]
    out = Path(out_path)
    if out.suffix.lower() != ".mp4":
        raise ValueError("out_path must end in .mp4")
    if not out.parent.is_dir():
        raise ValueError(f"output directory does not exist: {out.parent}")

    job_raw = Path(job_dir)
    if not job_raw.is_dir():
        raise ValueError(f"job directory does not exist: {job_raw}")
    job = job_raw.resolve()
    timeline_raw = Path(timeline_file)
    if not timeline_raw.is_file():
        raise ValueError(f"timeline file does not exist: {timeline_raw}")
    timeline = timeline_raw.resolve()
    if job not in timeline.parents:
        raise ValueError("timeline must be inside the job directory")

    token = uuid.uuid4().hex[:8]
    project_name = project_name_for(job.name, token)
    media = media_paths_from_fcpxml(timeline.read_text(encoding="utf-8"), job)

    if not python.is_file():
        raise ResolveUnavailableError("DaVinci Resolve Studio Python interpreter was not found")
    if not executable.is_file():
        raise ResolveUnavailableError("DaVinci Resolve Studio executable was not found")

    actual_lock = _resolve_lock_file(lock_path)
    with resolve_worker_lock(actual_lock, timeout=lock_timeout_s):
        stage = job / "resolve" / f"finish-{token}"
        stage.mkdir(parents=True, exist_ok=False)
        plan = FinishPlan(
            project_name=project_name,
            timeline_path=str(timeline),
            media_paths=tuple(media),
            stage_dir=str(stage),
            out_name=f"render-{token}",
            timeline_name=f"vs-{token}",
            width=settings.width,
            height=settings.height,
            format=settings.format,
            codec=settings.codec,
            timeout_s=float(timeout_s),
            poll_s=2.0,
            fps=settings.fps,
        )
        plan_path = stage / "plan.json"
        result_path = stage / "result.json"
        log_path = stage / "resolve.log"
        pid_path = stage / "resolve.pid"
        plan_path.write_text(json.dumps(asdict(plan)), encoding="utf-8")

        env = _clean_resolve_env()
        command = [
            str(python),
            str(Path(__file__).resolve()),
            "--plan",
            str(plan_path),
            "--result",
            str(result_path),
            "--executable",
            str(executable),
            "--startup-timeout",
            str(float(startup_timeout_s)),
            "--log",
            str(log_path),
            "--pid-file",
            str(pid_path),
        ]
        try:
            with open(log_path, "ab") as log:
                if private:
                    _run_private_driver(command, env, executable, stage, result_path, startup_timeout_s, timeout_s, log)
                else:
                    subprocess.run(
                        command,
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        env=env,
                        timeout=startup_timeout_s + timeout_s + _SUBPROCESS_GRACE_S,
                        check=False,
                    )
        except subprocess.TimeoutExpired as exc:
            _terminate_pid_file(pid_path, grace_s=_TERMINATE_GRACE_S)
            timeout_note = f"throwaway project {project_name} may remain after driver timeout"
            with contextlib.suppress(OSError), open(log_path, "a", encoding="utf-8") as log_file:
                log_file.write(f"resolve_finish driver timeout: {timeout_note}\n")
            err = ResolveTimeoutError(
                f"the Resolve driver did not exit in time ({timeout_note}); see resolve.log in the job"
            )
            err.add_note(timeout_note)
            raise err from exc
        finally:
            if pid_path.is_file():
                _terminate_pid_file(pid_path, grace_s=_TERMINATE_GRACE_S)

        if not result_path.is_file():
            raise ResolveFinishError("the Resolve driver produced no result; see resolve.log in the job")
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ResolveFinishError("the Resolve driver wrote an invalid result; see resolve.log in the job") from exc
        if not isinstance(result, dict):
            raise ResolveFinishError("the Resolve driver wrote an invalid result; see resolve.log in the job")
        if not result.get("ok"):
            message = result.get("message", "unknown error")
            kind = result.get("error")
            error_cls = {
                "timeout": ResolveTimeoutError,
                "render": ResolveRenderError,
                "unavailable": ResolveUnavailableError,
                "cleanup": ResolveCleanupError,
            }.get(kind, ResolveFinishError)
            err = error_cls(message)
            for note in result.get("notes") or ():
                if isinstance(note, str) and note:
                    err.add_note(note)
            raise err

        raw_output = result.get("output")
        if not isinstance(raw_output, str) or not raw_output:
            raise ResolveRenderError("render reported complete but no output file was written")
        staged = Path(raw_output)
        if stage not in staged.resolve().parents or not staged.is_file() or staged.stat().st_size == 0:
            raise ResolveRenderError("render reported complete but no output file was written")
        shutil.move(str(staged), str(out))
        shutil.rmtree(stage, ignore_errors=True)
        return FinishResult(
            output=out,
            project_name=plan.project_name,
            remaining_project_names=tuple(result.get("remaining_project_names", [])),
        )


if __name__ == "__main__":
    sys.exit(_driver_main(sys.argv[1:]))
