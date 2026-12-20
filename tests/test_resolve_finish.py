"""Unit tests for finishing an exported timeline in DaVinci Resolve, using a fake Resolve object.

No Resolve process is started here. The live round trip is in test_resolve_finish_live.py.
"""

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from video_studio import resolve_finish as rf
from video_studio.edit_ops import Edl, Segment
from video_studio.resolve_finish import (
    FinishPlan,
    ResolveCleanupError,
    ResolveFinishError,
    ResolveRenderError,
    ResolveTimeoutError,
    ResolveUnavailableError,
    finish_with_resolve,
    media_paths_from_fcpxml,
    project_name_for,
    run_finish,
)
from video_studio.resolve_worker_lock import ResolveLockError, resolve_worker_lock
from video_studio.studio.timeline_export import ExportSource, to_fcpxml

# --- fakes -----------------------------------------------------------------------------------------


class FakeMediaPool:
    def __init__(self, calls, *, timeline_ok=True):
        self.calls = calls
        self.timeline_ok = timeline_ok

    def ImportMedia(self, infos):  # noqa: N802 - Resolve API name
        self.calls.append("ImportMedia")
        # Resolve 21.2 imports plain file paths; a {"FilePath": ...} dict without StartIndex/EndIndex (the
        # image-sequence form) imports nothing. Measured live 2026-11-09: dict -> 0 items, str -> 1 item.
        return [object() for info in infos if isinstance(info, str)]

    def ImportTimelineFromFile(self, path, options=None):  # noqa: N802
        self.calls.append("ImportTimelineFromFile")
        return object() if self.timeline_ok else None


class FakeProject:
    def __init__(self, name, pm, *, statuses=("Complete",), produce_output=True):
        self.name = name
        self.pm = pm
        self.statuses = list(statuses)
        self.produce_output = produce_output
        self.render_settings = {}
        self.render_started = False

    def _log(self, method):
        self.pm.calls.append(method)

    def GetName(self):  # noqa: N802
        return self.name

    def SetSetting(self, key, value):  # noqa: N802
        self._log("SetSetting")
        self.pm.settings[key] = value
        return True

    def GetMediaPool(self):  # noqa: N802
        return self.pm.media_pool

    def SetCurrentTimeline(self, timeline):  # noqa: N802
        self._log("SetCurrentTimeline")
        return True

    def SetCurrentRenderFormatAndCodec(self, fmt, codec):  # noqa: N802
        self._log("SetCurrentRenderFormatAndCodec")
        self.pm.codec = (fmt, codec)
        return True

    def SetRenderSettings(self, settings):  # noqa: N802
        self._log("SetRenderSettings")
        self.render_settings = dict(settings)
        return True

    def AddRenderJob(self):  # noqa: N802
        self._log("AddRenderJob")
        return "job-1"

    def StartRendering(self, job_ids):  # noqa: N802
        self._log("StartRendering")
        self.render_started = True
        if self.produce_output:
            target = Path(self.render_settings["TargetDir"]) / f"{self.render_settings['CustomName']}.mp4"
            target.write_bytes(b"\x00" * 64)
        return True

    def GetRenderJobStatus(self, job_id):  # noqa: N802
        self._log("GetRenderJobStatus")
        state = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {"JobStatus": state, "Error": "codec unsupported" if state == "Failed" else ""}

    def StopRendering(self):  # noqa: N802
        self._log("StopRendering")


class FakeProjectManager:
    def __init__(self, *, existing=(), statuses=("Complete",), timeline_ok=True, delete_ok=True, produce_output=True):
        self.calls: list[str] = []
        self.settings: dict[str, str] = {}
        self.codec = None
        self.media_pool = FakeMediaPool(self.calls, timeline_ok=timeline_ok)
        self.projects: dict[str, FakeProject] = {}
        self.current: FakeProject | None = None
        self.delete_ok = delete_ok
        self.statuses = statuses
        self.produce_output = produce_output
        for name in existing:
            self.projects[name] = FakeProject(name, self)
        if existing:
            self.current = self.projects[existing[0]]

    def GetCurrentProject(self):  # noqa: N802
        self.calls.append("GetCurrentProject")
        return self.current

    def CreateProject(self, name):  # noqa: N802
        self.calls.append("CreateProject")
        if name in self.projects:
            return None
        project = FakeProject(name, self, statuses=self.statuses, produce_output=self.produce_output)
        self.projects[name] = project
        self.current = project
        return project

    def CloseProject(self, project):  # noqa: N802
        self.calls.append("CloseProject")
        if self.current is project:
            self.current = None
        return True

    def DeleteProject(self, name):  # noqa: N802
        self.calls.append("DeleteProject")
        if not self.delete_ok or name not in self.projects or self.current is self.projects[name]:
            return False
        del self.projects[name]
        return True

    def LoadProject(self, name):  # noqa: N802
        self.calls.append("LoadProject")
        if name not in self.projects:
            return None
        self.current = self.projects[name]
        return self.current

    def GetProjectListInCurrentFolder(self):  # noqa: N802
        self.calls.append("GetProjectListInCurrentFolder")
        return sorted(self.projects)


class FakeResolve:
    def __init__(self, pm):
        self.pm = pm

    def GetProjectManager(self):  # noqa: N802
        return self.pm


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def make_plan(tmp_path: Path, **overrides) -> FinishPlan:
    stage = tmp_path / "stage"
    stage.mkdir(exist_ok=True)
    base = dict(
        project_name=project_name_for("job42", "abcd1234"),
        timeline_path=str(tmp_path / "timeline.fcpxml"),
        media_paths=(str(tmp_path / "clip.mp4"),),
        stage_dir=str(stage),
        out_name="final",
        timeline_name="Edit",
        width=1080,
        height=1920,
        format="mp4",
        codec="H264",
        timeout_s=30.0,
        poll_s=1.0,
    )
    base.update(overrides)
    return FinishPlan(**base)


def run(pm, plan):
    clock = FakeClock()
    return run_finish(FakeResolve(pm), plan, clock=clock, sleep=clock.sleep)


# --- project naming --------------------------------------------------------------------------------


def test_project_name_is_prefixed_with_job_and_short_uuid():
    name = project_name_for("job42")
    assert name.startswith("vs-job42-")
    assert len(name.rsplit("-", 1)[1]) == 8
    assert project_name_for("job42") != project_name_for("job42")


@pytest.mark.parametrize("job_id", ["", "../etc", "has space", "x" * 41])
def test_project_name_rejects_unsafe_job_ids(job_id):
    with pytest.raises(ValueError):
        project_name_for(job_id)


def test_run_finish_refuses_a_project_name_it_did_not_generate(tmp_path):
    pm = FakeProjectManager(existing=["my-production-project"])
    with pytest.raises(ValueError):
        run(pm, make_plan(tmp_path, project_name="my-production-project"))
    assert "CreateProject" not in pm.calls


# --- call order and render settings ----------------------------------------------------------------


def test_happy_path_calls_resolve_in_order_and_cleans_up(tmp_path):
    pm = FakeProjectManager()
    plan = make_plan(tmp_path)

    result = run(pm, plan)

    assert pm.calls == [
        "GetCurrentProject",
        "CreateProject",
        "SetSetting",
        "SetSetting",
        "ImportMedia",
        "ImportTimelineFromFile",
        "SetCurrentTimeline",
        "SetCurrentRenderFormatAndCodec",
        "SetRenderSettings",
        "AddRenderJob",
        "StartRendering",
        "GetRenderJobStatus",
        "CloseProject",
        "DeleteProject",
        "GetProjectListInCurrentFolder",
    ]
    assert pm.settings == {"timelineResolutionWidth": "1080", "timelineResolutionHeight": "1920"}
    assert pm.codec == ("mp4", "H264")
    assert plan.project_name not in pm.projects  # deleted at the end
    assert result["output"] == str(Path(plan.stage_dir) / "final.mp4")
    assert result["project_name"] == plan.project_name
    assert result["remaining_project_names"] == []


def test_render_settings_request_vertical_mp4_with_audio_and_all_frames(tmp_path):
    pm = FakeProjectManager()
    plan = make_plan(tmp_path)
    captured = {}
    original = FakeProject.StartRendering

    def spy(self, job_ids):
        captured.update(self.render_settings)
        return original(self, job_ids)

    FakeProject.StartRendering = spy
    try:
        run(pm, plan)
    finally:
        FakeProject.StartRendering = original

    assert captured == {
        "SelectAllFrames": True,
        "TargetDir": plan.stage_dir,
        "CustomName": "final",
        "UseUniqueFilenames": False,
        "ExportVideo": True,
        "ExportAudio": True,
        "FormatWidth": 1080,
        "FormatHeight": 1920,
    }


def test_media_and_timeline_are_imported_from_the_plan(tmp_path):
    seen = {}

    class SpyPool(FakeMediaPool):
        def ImportMedia(self, infos):  # noqa: N802
            assert all(isinstance(info, str) for info in infos), "Resolve needs plain paths, not clip-info dicts"
            seen["media"] = list(infos)
            return super().ImportMedia(infos)

        def ImportTimelineFromFile(self, path, options=None):  # noqa: N802
            seen["timeline"] = (path, options)
            return super().ImportTimelineFromFile(path, options)

    pm = FakeProjectManager()
    pm.media_pool = SpyPool(pm.calls)
    plan = make_plan(tmp_path)
    run(pm, plan)
    assert seen["media"] == list(plan.media_paths)
    assert seen["timeline"][0] == plan.timeline_path
    assert seen["timeline"][1]["timelineName"] == "Edit"


# --- isolation ------------------------------------------------------------------------------------


def test_only_the_throwaway_project_is_deleted_and_the_users_project_is_restored(tmp_path):
    pm = FakeProjectManager(existing=["keep-me"])
    plan = make_plan(tmp_path)

    run(pm, plan)

    assert "keep-me" in pm.projects  # never deleted
    assert pm.current is pm.projects["keep-me"]  # restored after cleanup
    assert pm.calls.count("DeleteProject") == 1
    assert plan.project_name not in pm.projects


def test_a_project_that_is_not_ours_is_never_closed_or_deleted_on_failure(tmp_path):
    pm = FakeProjectManager(existing=["keep-me"], timeline_ok=False)
    plan = make_plan(tmp_path)

    with pytest.raises(ResolveFinishError):
        run(pm, plan)

    assert "keep-me" in pm.projects
    assert plan.project_name not in pm.projects


# --- failure paths -------------------------------------------------------------------------------


def test_timeout_stops_the_render_and_still_deletes_the_project(tmp_path):
    pm = FakeProjectManager(statuses=("Rendering",))
    plan = make_plan(tmp_path, timeout_s=5.0, poll_s=1.0)

    with pytest.raises(ResolveTimeoutError):
        run(pm, plan)

    assert "StopRendering" in pm.calls
    assert "CloseProject" in pm.calls
    assert "DeleteProject" in pm.calls
    assert plan.project_name not in pm.projects


def test_failed_timeline_import_cleans_up_without_rendering(tmp_path):
    pm = FakeProjectManager(timeline_ok=False)
    plan = make_plan(tmp_path)

    with pytest.raises(ResolveFinishError, match="timeline"):
        run(pm, plan)

    assert "StartRendering" not in pm.calls
    assert "DeleteProject" in pm.calls
    assert plan.project_name not in pm.projects


def test_render_failed_state_surfaces_resolve_error_and_cleans_up(tmp_path):
    pm = FakeProjectManager(statuses=("Failed",))
    plan = make_plan(tmp_path)

    with pytest.raises(ResolveRenderError, match="codec unsupported"):
        run(pm, plan)

    assert "DeleteProject" in pm.calls
    assert plan.project_name not in pm.projects


def test_missing_output_file_is_a_render_error(tmp_path):
    pm = FakeProjectManager(produce_output=False)
    plan = make_plan(tmp_path)

    with pytest.raises(ResolveRenderError, match="no output"):
        run(pm, plan)

    assert "DeleteProject" in pm.calls


def test_cleanup_failure_after_success_is_reported(tmp_path):
    pm = FakeProjectManager(delete_ok=False)
    plan = make_plan(tmp_path)

    with pytest.raises(ResolveCleanupError, match="delete"):
        run(pm, plan)


def test_cleanup_failure_does_not_mask_the_original_error(tmp_path):
    pm = FakeProjectManager(timeline_ok=False, delete_ok=False)
    plan = make_plan(tmp_path)

    with pytest.raises(ResolveFinishError) as info:
        run(pm, plan)

    assert not isinstance(info.value, ResolveCleanupError)
    assert any("delete" in note for note in getattr(info.value, "__notes__", []))


def test_missing_project_manager_is_unavailable(tmp_path):
    class NoManager:
        def GetProjectManager(self):  # noqa: N802
            return None

    plan = make_plan(tmp_path)
    with pytest.raises(ResolveUnavailableError):
        run_finish(NoManager(), plan)


# --- FCPXML media discovery ---------------------------------------------------------------------


def _fcpxml(*srcs: str) -> str:
    # Same shape as studio/timeline_export.py: the file URL lives in <media-rep src=...> under <asset>.
    assets = "".join(
        f'<asset id="r{i + 2}" name="a{i}" hasVideo="1" hasAudio="1" format="r1">'
        f'<media-rep kind="original-media" src="{src}"/></asset>'
        for i, src in enumerate(srcs)
    )
    fmt = '<format id="r1" frameDuration="1/30s" width="1080" height="1920"/>'
    return f'<?xml version="1.0"?>\n<fcpxml version="1.10"><resources>{fmt}{assets}</resources></fcpxml>\n'


def test_media_paths_match_the_real_exporter_output(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    clip = job / "clip.mp4"
    clip.write_bytes(b"x")
    source = ExportSource(
        name="clip.mp4", path=str(clip), duration_ms=5000, width=1080, height=1920, fps=30.0, has_audio=True
    )
    xml = to_fcpxml(Edl(5000, (Segment(0, 5000, 0),), ()), source, (), name="Real")
    assert media_paths_from_fcpxml(xml, job) == [str(clip)]


def test_media_paths_are_read_from_fcpxml_assets_inside_the_job_dir(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    clip = job / "clip one.mp4"
    clip.write_bytes(b"x")
    xml = _fcpxml(clip.as_uri())
    assert media_paths_from_fcpxml(xml, job) == [str(clip)]


def test_media_outside_the_job_dir_is_refused(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    xml = _fcpxml("file:///etc/passwd")
    with pytest.raises(ValueError, match="outside"):
        media_paths_from_fcpxml(xml, job)


def test_fcpxml_without_assets_is_refused(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    with pytest.raises(ValueError, match="asset"):
        media_paths_from_fcpxml(_fcpxml(), job)


# --- entry point ---------------------------------------------------------------------------------


def _job_with_timeline(tmp_path: Path) -> tuple[Path, Path]:
    job = tmp_path / "job-abc"
    job.mkdir()
    clip = job / "clip.mp4"
    clip.write_bytes(b"x")
    timeline = job / "timeline.fcpxml"
    timeline.write_text(_fcpxml(clip.as_uri()), encoding="utf-8")
    return job, timeline


def test_finish_with_resolve_reports_missing_resolve_clearly(tmp_path):
    job, timeline = _job_with_timeline(tmp_path)
    with pytest.raises(ResolveUnavailableError, match="DaVinci Resolve Studio"):
        finish_with_resolve(
            job,
            timeline,
            tmp_path / "out.mp4",
            python=tmp_path / "no-such-ResolvePython",
            executable=tmp_path / "no-such-Resolve",
        )


def test_finish_with_resolve_rejects_unknown_preset_and_non_mp4_output(tmp_path):
    job, timeline = _job_with_timeline(tmp_path)
    with pytest.raises(ValueError, match="preset"):
        finish_with_resolve(job, timeline, tmp_path / "out.mp4", preset="nope")
    with pytest.raises(ValueError, match=r"\.mp4"):
        finish_with_resolve(job, timeline, tmp_path / "out.mov")


def test_timeline_outside_the_job_dir_is_refused(tmp_path):
    job, _ = _job_with_timeline(tmp_path)
    elsewhere = tmp_path / "elsewhere.fcpxml"
    elsewhere.write_text("<fcpxml/>", encoding="utf-8")
    with pytest.raises(ValueError, match="job"):
        finish_with_resolve(job, elsewhere, tmp_path / "out.mp4")


# --- driver: attach or start headless ------------------------------------------------------------


class FakeBridge:
    def __init__(self, ready_after: int):
        self.ready_after = ready_after
        self.attempts = 0
        self.resolve = FakeResolve(FakeProjectManager())

    def scriptapp(self, name):
        self.attempts += 1
        return self.resolve if self.attempts > self.ready_after else None


class FakeProc:
    """A child process. ``stubborn`` means it ignores SIGTERM and only exits after kill()."""

    def __init__(self, stubborn: bool = False):
        self.terminated = False
        self.killed = False
        self.stubborn = stubborn

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        if self.stubborn and not self.killed:
            raise subprocess.TimeoutExpired(cmd="ResolveFake", timeout=timeout)
        return -9 if self.killed else -15


def test_connect_attaches_to_running_resolve_without_starting_it():
    bridge = FakeBridge(ready_after=0)
    launched = []
    resolve, started = rf._connect_or_start(
        bridge,
        executable=Path("/unused"),
        startup_timeout_s=10,
        popen=lambda *a, **k: launched.append(a),
        clock=FakeClock(),
        sleep=lambda s: None,
        exists=lambda p: True,
    )
    assert resolve is bridge.resolve
    assert started is False
    assert launched == []


def test_connect_starts_resolve_headless_when_absent_and_reports_it_started(tmp_path):
    bridge = FakeBridge(ready_after=2)
    launched = []
    proc = FakeProc()

    def popen(args, **kwargs):
        launched.append(args)
        return proc

    clock = FakeClock()
    resolve, started = rf._connect_or_start(
        bridge,
        executable=Path("/app/Resolve"),
        startup_timeout_s=60,
        popen=popen,
        clock=clock,
        sleep=clock.sleep,
        exists=lambda p: True,
    )
    assert started is True
    assert launched == [["/app/Resolve", "-nogui"]]
    assert resolve is bridge.resolve


def test_connect_startup_timeout_terminates_only_our_child(tmp_path):
    bridge = FakeBridge(ready_after=10**9)
    proc = FakeProc()
    clock = FakeClock()
    with pytest.raises(ResolveUnavailableError, match="did not become ready"):
        rf._connect_or_start(
            bridge,
            executable=Path("/app/Resolve"),
            startup_timeout_s=5,
            popen=lambda args, **kwargs: proc,
            clock=clock,
            sleep=clock.sleep,
            exists=lambda p: True,
        )
    assert proc.terminated is True


def test_stubborn_resolve_is_killed_when_it_ignores_terminate(tmp_path):
    bridge = FakeBridge(ready_after=10**9)
    proc = FakeProc(stubborn=True)
    clock = FakeClock()
    with pytest.raises(ResolveUnavailableError):
        rf._connect_or_start(
            bridge,
            executable=Path("/app/Resolve"),
            startup_timeout_s=5,
            popen=lambda args, **kwargs: proc,
            clock=clock,
            sleep=clock.sleep,
            exists=lambda p: True,
        )
    assert proc.terminated is True
    assert proc.killed is True


def test_driver_error_payload_has_stable_shape():
    # The driver writes this JSON and finish_with_resolve maps it back to an exception class; keep it stable.
    payload = rf._error_payload(ResolveTimeoutError("slow"))
    assert json.loads(json.dumps(payload)) == {"ok": False, "error": "timeout", "message": "slow"}


# --- cold-review regression tests (UPS-680) ------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_default_resolve_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("VS_RESOLVE_LOCK_PATH", str(tmp_path / "default-resolve.lock"))


def _sub_job(tmp_path: Path, name: str) -> tuple[Path, Path]:
    sub = tmp_path / name
    sub.mkdir(exist_ok=True)
    return _job_with_timeline(sub)


def _make_fake_binaries(root: Path, shim_code: str, *, exe_sleep_s: float = 0.0) -> tuple[Path, Path]:
    """Create an executable ResolvePython shim and a dummy Resolve binary under ``root``."""
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim_py = bin_dir / "shim.py"
    shim_py.write_text(shim_code, encoding="utf-8")
    fake_python = bin_dir / "ResolvePython"
    fake_python.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" -I "{shim_py}" "$@"\n',
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    fake_exe = bin_dir / "Resolve"
    exe_body = f"#!/bin/sh\nsleep {exe_sleep_s}\n" if exe_sleep_s > 0 else "#!/bin/sh\nexit 0\n"
    fake_exe.write_text(exe_body, encoding="utf-8")
    fake_exe.chmod(0o755)
    return fake_python, fake_exe


def _make_fake_scripting_dir(root: Path, bridge_code: str) -> Path:
    scripting_dir = root / "Scripting"
    modules_dir = scripting_dir / "Modules"
    modules_dir.mkdir(parents=True, exist_ok=True)
    (modules_dir / "DaVinciResolveScript.py").write_text(bridge_code, encoding="utf-8")
    return scripting_dir


_FAKE_BRIDGE_TEMPLATE = """\
from pathlib import Path

STATUSES = {statuses!r}
DELETE_OK = {delete_ok!r}
STARTED_READY_AFTER = {ready_after!r}
QUIT_LOG = {quit_log!r}
_attempts = 0


class _Pool:
    def ImportMedia(self, infos):
        return [object() for _ in infos]

    def ImportTimelineFromFile(self, path, options=None):
        return object()


class _Project:
    def __init__(self, name, pm):
        self.name = name
        self.pm = pm
        self.statuses = list(STATUSES)
        self.settings = {{}}

    def GetName(self):
        return self.name

    def SetSetting(self, k, v):
        return True

    def GetMediaPool(self):
        return _Pool()

    def SetCurrentTimeline(self, tl):
        return True

    def SetCurrentRenderFormatAndCodec(self, fmt, codec):
        return True

    def SetRenderSettings(self, settings):
        self.settings = dict(settings)
        return True

    def AddRenderJob(self):
        return "job-1"

    def StartRendering(self, job_ids):
        target = Path(self.settings["TargetDir"]) / f"{{self.settings['CustomName']}}.mp4"
        target.write_bytes(b"\\x00" * 64)
        return True

    def GetRenderJobStatus(self, job_id):
        st = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {{"JobStatus": st, "Error": "encode failed" if st == "Failed" else ""}}

    def StopRendering(self):
        pass


class _PM:
    def __init__(self):
        self.projects = {{}}
        self.current = None

    def GetCurrentProject(self):
        return self.current

    def CreateProject(self, name):
        proj = _Project(name, self)
        self.projects[name] = proj
        self.current = proj
        return proj

    def CloseProject(self, proj):
        if self.current is proj:
            self.current = None
        return True

    def DeleteProject(self, name):
        if not DELETE_OK or name not in self.projects:
            return False
        del self.projects[name]
        return True

    def LoadProject(self, name):
        return self.projects.get(name)

    def GetProjectListInCurrentFolder(self):
        return sorted(self.projects)


_PM_SINGLETON = _PM()


class _Resolve:
    def GetProjectManager(self):
        return _PM_SINGLETON

    def Quit(self):
        if QUIT_LOG:
            Path(QUIT_LOG).write_text("quit", encoding="utf-8")


def scriptapp(name):
    global _attempts
    _attempts += 1
    if _attempts <= STARTED_READY_AFTER:
        return None
    return _Resolve()
"""


# Finding 1: Cleanup failures after render failure/timeout must survive the driver subprocess boundary.
def test_driver_error_payload_and_subprocess_preserve_cleanup_notes(tmp_path, monkeypatch):
    exc = ResolveTimeoutError("render did not finish within 5 s")
    exc.add_note("could not delete throwaway project vs-job42-abcd1234")
    payload = rf._error_payload(exc)
    assert "vs-job42-abcd1234" in payload["message"]
    assert payload.get("notes") == ["could not delete throwaway project vs-job42-abcd1234"]

    scripting_dir = _make_fake_scripting_dir(
        tmp_path,
        _FAKE_BRIDGE_TEMPLATE.format(
            statuses=("Failed",),
            delete_ok=False,
            ready_after=0,
            quit_log="",
        ),
    )
    monkeypatch.setattr(rf, "RESOLVE_SCRIPTING_DIR", scripting_dir)
    fake_python, fake_exe = _make_fake_binaries(
        tmp_path,
        "import importlib.util, os, runpy, sys\n"
        "spec = importlib.util.spec_from_file_location('DaVinciResolveScript', "
        "os.path.join(os.environ['RESOLVE_SCRIPT_API'], 'Modules', 'DaVinciResolveScript.py'))\n"
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
        "sys.modules['DaVinciResolveScript'] = mod\n"
        "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')\n",
    )
    job, timeline = _job_with_timeline(tmp_path)
    with pytest.raises(ResolveRenderError) as info:
        finish_with_resolve(
            job,
            timeline,
            tmp_path / "out.mp4",
            python=fake_python,
            executable=fake_exe,
        )

    assert "could not delete throwaway project" in str(info.value)
    assert any("could not delete throwaway project" in n for n in getattr(info.value, "__notes__", []))
    stage_dirs = list((job / "resolve").glob("finish-*"))
    assert len(stage_dirs) == 1
    log_text = (stage_dirs[0] / "resolve.log").read_text(encoding="utf-8")
    assert "could not delete throwaway project" in log_text


# Finding 2a: Relative job_dir must produce an absolute TargetDir (stage_dir) for Resolve IPC.
def test_finish_with_resolve_resolves_relative_job_dir_for_target_dir(tmp_path, monkeypatch):
    job, timeline = _job_with_timeline(tmp_path)
    monkeypatch.chdir(tmp_path)
    seen_plan = tmp_path / "seen_plan.json"
    shim = f"""\
import argparse, json
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("driver")
p.add_argument("--plan", required=True)
p.add_argument("--result", required=True)
p.add_argument("--executable", required=True)
p.add_argument("--startup-timeout", required=True)
p.add_argument("--log", required=True)
p.add_argument("--pid-file", default=None)
args = p.parse_args()

plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
Path({str(seen_plan)!r}).write_text(json.dumps(plan), encoding="utf-8")
out = Path(plan["stage_dir"]) / f"{{plan['out_name']}}.{{plan['format']}}"
out.write_bytes(b"\\x00" * 64)
Path(args.result).write_text(
    json.dumps({{"ok": True, "output": str(out), "project_name": plan["project_name"], "remaining_project_names": []}}),
    encoding="utf-8",
)
"""
    fake_python, fake_exe = _make_fake_binaries(tmp_path, shim)
    res = finish_with_resolve(
        Path(job.name),
        Path(job.name) / "timeline.fcpxml",
        tmp_path / "out.mp4",
        python=fake_python,
        executable=fake_exe,
    )
    recorded = json.loads(seen_plan.read_text(encoding="utf-8"))
    assert Path(recorded["stage_dir"]).is_absolute()
    assert res.output.is_file()


# Finding 2b: Invalid job.name or job_dir="." on an unsafe directory must not leak stage directories.
def test_finish_with_resolve_invalid_job_name_does_not_leak_stage_dir(tmp_path, monkeypatch):
    bad = tmp_path / "bad.name"
    bad.mkdir()
    clip = bad / "clip.mp4"
    clip.write_bytes(b"x")
    timeline = bad / "timeline.fcpxml"
    timeline.write_text(_fcpxml(clip.as_uri()), encoding="utf-8")
    fake_python, fake_exe = _make_fake_binaries(tmp_path, "raise SystemExit(0)\n")

    with pytest.raises(ValueError, match="job id"):
        finish_with_resolve(bad, timeline, tmp_path / "out.mp4", python=fake_python, executable=fake_exe)
    assert not (bad / "resolve").exists()

    monkeypatch.chdir(bad)
    with pytest.raises(ValueError, match="job id"):
        finish_with_resolve(
            Path("."), Path("timeline.fcpxml"), tmp_path / "out.mp4", python=fake_python, executable=fake_exe
        )
    assert not (bad / "resolve").exists()


# Finding 3a: _cleanup must still report DeleteProject failure when CloseProject raises.
def test_cleanup_reports_delete_failure_even_when_close_raises(tmp_path):
    class RaisingClosePM(FakeProjectManager):
        def CloseProject(self, project):  # noqa: N802
            self.calls.append("CloseProject")
            raise RuntimeError("IPC glitch")

    pm = RaisingClosePM(delete_ok=False)
    plan = make_plan(tmp_path)
    with pytest.raises(ResolveCleanupError) as info:
        run(pm, plan)

    msg = str(info.value)
    assert "could not close" in msg
    assert "could not delete throwaway project" in msg


# Finding 3b: _cleanup must report CloseProject returning False.
def test_cleanup_reports_false_return_from_close_project(tmp_path):
    class FalseClosePM(FakeProjectManager):
        def CloseProject(self, project):  # noqa: N802
            self.calls.append("CloseProject")
            self.current = None
            return False

    pm = FalseClosePM()
    plan = make_plan(tmp_path)
    with pytest.raises(ResolveCleanupError, match="could not close"):
        run(pm, plan)


# Finding 3c: Non-timeout exception mid-render must stop rendering before closing/deleting project.
def test_non_timeout_exception_mid_render_stops_rendering_before_cleanup(tmp_path):
    pm = FakeProjectManager(statuses=("Rendering",))
    plan = make_plan(tmp_path)

    def broken_status(self, job_id):
        self._log("GetRenderJobStatus")
        raise RuntimeError("IPC socket dropped")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(FakeProject, "GetRenderJobStatus", broken_status)
    try:
        with pytest.raises(RuntimeError, match="IPC socket dropped"):
            run(pm, plan)
    finally:
        monkeypatch.undo()

    assert "StopRendering" in pm.calls
    assert pm.calls.index("StopRendering") < pm.calls.index("CloseProject")
    assert "DeleteProject" in pm.calls


# Finding 4: media_paths_from_fcpxml must reject non-local netloc in file:// and protocol-relative URLs.
def test_media_paths_rejects_remote_host_in_file_url(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    clip = job / "clip.mp4"
    clip.write_bytes(b"x")

    with pytest.raises(ValueError, match="host"):
        media_paths_from_fcpxml(_fcpxml(f"file://evil.example.com{clip}"), job)
    with pytest.raises(ValueError, match="host"):
        media_paths_from_fcpxml(_fcpxml(f"//evil.example.com{clip}"), job)

    assert media_paths_from_fcpxml(_fcpxml(f"file://localhost{clip}"), job) == [str(clip)]


# Finding 5: Server secrets must not leak into ResolvePython or detached Resolve -nogui.
def test_finish_with_resolve_and_connect_strip_server_secrets(tmp_path, monkeypatch):
    secrets = {
        "DATABASE_URL": "postgresql://secret",
        "SIGNING_SECRET": "top-secret-hmac",
        "OPENROUTER_API_KEY": "sk-or-secret",
        "REPLICATE_API_TOKEN": "r8_secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
    }
    for k, v in secrets.items():
        monkeypatch.setenv(k, v)

    env_dump = tmp_path / "driver_env.json"
    shim = f"""\
import argparse, json, os
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("driver")
p.add_argument("--plan", required=True)
p.add_argument("--result", required=True)
p.add_argument("--executable", required=True)
p.add_argument("--startup-timeout", required=True)
p.add_argument("--log", required=True)
p.add_argument("--pid-file", default=None)
args = p.parse_args()

Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
out = Path(plan["stage_dir"]) / f"{{plan['out_name']}}.{{plan['format']}}"
out.write_bytes(b"\\x00" * 64)
Path(args.result).write_text(
    json.dumps({{"ok": True, "output": str(out), "project_name": plan["project_name"], "remaining_project_names": []}}),
    encoding="utf-8",
)
"""
    fake_python, fake_exe = _make_fake_binaries(tmp_path, shim)
    job, timeline = _job_with_timeline(tmp_path)
    finish_with_resolve(job, timeline, tmp_path / "out.mp4", python=fake_python, executable=fake_exe)

    driver_env = json.loads(env_dump.read_text(encoding="utf-8"))
    for k in secrets:
        assert k not in driver_env
    assert driver_env["RESOLVE_SCRIPT_API"] == str(rf.RESOLVE_SCRIPTING_DIR)
    assert driver_env["RESOLVE_SCRIPT_LIB"] == str(rf.RESOLVE_SCRIPT_LIB)

    # Also verify _connect_or_start passes a clean env to Resolve -nogui.
    seen_popen_env = {}
    bridge = FakeBridge(ready_after=1)
    proc = FakeProc()

    def spy_popen(args, **kwargs):
        seen_popen_env.update(kwargs.get("env") or {"__missing_env__": "1"})
        return proc

    clock = FakeClock()
    rf._connect_or_start(
        bridge,
        executable=Path("/app/Resolve"),
        startup_timeout_s=10,
        popen=spy_popen,
        clock=clock,
        sleep=clock.sleep,
        exists=lambda p: True,
    )
    assert "__missing_env__" not in seen_popen_env
    for k in secrets:
        assert k not in seen_popen_env
    assert "RESOLVE_SCRIPT_API" in seen_popen_env


# Finding 6: resolve_worker_lock serializes concurrent host-local runs and rejects busy workers.
def test_finish_with_resolve_serializes_concurrent_runs_and_honours_worker_lock(tmp_path, monkeypatch):
    lock_file = tmp_path / "resolve.lock"
    monkeypatch.setenv("VS_RESOLVE_LOCK_PATH", str(lock_file))
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    shim = f"""\
import argparse, json, os, time
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("driver")
p.add_argument("--plan", required=True)
p.add_argument("--result", required=True)
p.add_argument("--executable", required=True)
p.add_argument("--startup-timeout", required=True)
p.add_argument("--log", required=True)
p.add_argument("--pid-file", default=None)
args = p.parse_args()

plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
t0 = time.monotonic()
time.sleep(0.25)
t1 = time.monotonic()
(Path({str(events_dir)!r}) / f"{{os.getpid()}}.json").write_text(json.dumps([t0, t1]), encoding="utf-8")
out = Path(plan["stage_dir"]) / f"{{plan['out_name']}}.{{plan['format']}}"
out.write_bytes(b"\\x00" * 64)
Path(args.result).write_text(
    json.dumps({{"ok": True, "output": str(out), "project_name": plan["project_name"], "remaining_project_names": []}}),
    encoding="utf-8",
)
"""
    fake_python, fake_exe = _make_fake_binaries(tmp_path, shim)
    job1, tl1 = _sub_job(tmp_path, "w1")
    job2, tl2 = _sub_job(tmp_path, "w2")

    errors: list[BaseException] = []

    def worker(j, tl, out):
        try:
            finish_with_resolve(j, tl, out, python=fake_python, executable=fake_exe)
        except BaseException as exc:
            errors.append(exc)

    t_a = threading.Thread(target=worker, args=(job1, tl1, tmp_path / "out1.mp4"))
    t_b = threading.Thread(target=worker, args=(job2, tl2, tmp_path / "out2.mp4"))
    t_a.start()
    t_b.start()
    t_a.join()
    t_b.join()

    assert errors == []
    spans = sorted(json.loads(p.read_text(encoding="utf-8")) for p in events_dir.glob("*.json"))
    assert len(spans) == 2
    assert spans[0][1] <= spans[1][0], f"driver runs overlapped without lock serialization: {spans}"

    # And when another cooperating worker holds the lock, timeout=0 fails immediately without creating stage.
    job3, tl3 = _sub_job(tmp_path, "w3")
    with resolve_worker_lock(lock_file):
        with pytest.raises(ResolveLockError, match="busy"):
            finish_with_resolve(
                job3,
                tl3,
                tmp_path / "out3.mp4",
                python=fake_python,
                executable=fake_exe,
                lock_path=lock_file,
                lock_timeout_s=0,
            )
    assert not (job3 / "resolve").exists()


# Finding 7a: _driver_main standalone happy path + Quit() called iff started=True.
def test_driver_main_runs_standalone_and_quits_only_when_started(tmp_path, monkeypatch):
    quit_marker = tmp_path / "quit.txt"
    fake_python, fake_exe = _make_fake_binaries(
        tmp_path,
        "import importlib.util, os, runpy, sys\n"
        "spec = importlib.util.spec_from_file_location('DaVinciResolveScript', "
        "os.path.join(os.environ['RESOLVE_SCRIPT_API'], 'Modules', 'DaVinciResolveScript.py'))\n"
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
        "sys.modules['DaVinciResolveScript'] = mod\n"
        "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')\n",
        exe_sleep_s=3.0,
    )

    # Case 1: Resolve already running (ready_after=0) -> Quit() must NOT be called.
    scripting_attached = _make_fake_scripting_dir(
        tmp_path / "s1",
        _FAKE_BRIDGE_TEMPLATE.format(statuses=("Complete",), delete_ok=True, ready_after=0, quit_log=str(quit_marker)),
    )
    monkeypatch.setattr(rf, "RESOLVE_SCRIPTING_DIR", scripting_attached)
    job1, tl1 = _sub_job(tmp_path, "r1")
    res1 = finish_with_resolve(
        job1,
        tl1,
        tmp_path / "out_attached.mp4",
        python=fake_python,
        executable=fake_exe,
    )
    assert res1.output.is_file()
    assert not quit_marker.exists()

    # Case 2: Resolve started headless (ready_after=1) -> Quit() MUST be called.
    scripting_started = _make_fake_scripting_dir(
        tmp_path / "s2",
        _FAKE_BRIDGE_TEMPLATE.format(statuses=("Complete",), delete_ok=True, ready_after=1, quit_log=str(quit_marker)),
    )
    monkeypatch.setattr(rf, "RESOLVE_SCRIPTING_DIR", scripting_started)
    job2, tl2 = _sub_job(tmp_path, "r2")
    res2 = finish_with_resolve(
        job2,
        tl2,
        tmp_path / "out_started.mp4",
        python=fake_python,
        executable=fake_exe,
    )
    assert res2.output.is_file()
    assert quit_marker.read_text(encoding="utf-8") == "quit"


# Finding 7b: subprocess.TimeoutExpired kills spawned detached Resolve -nogui and surfaces project name.
def test_finish_with_resolve_timeout_kills_spawned_resolve_nogui(tmp_path, monkeypatch):
    monkeypatch.setattr(rf, "_SUBPROCESS_GRACE_S", 0.8)
    monkeypatch.setattr(rf, "_TERMINATE_GRACE_S", 1.0)
    spawned_pid_record = tmp_path / "spawned_nogui.pid"
    shim = f"""\
import argparse, subprocess, time
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("driver")
p.add_argument("--plan", required=True)
p.add_argument("--result", required=True)
p.add_argument("--executable", required=True)
p.add_argument("--startup-timeout", required=True)
p.add_argument("--log", required=True)
p.add_argument("--pid-file", default=None)
args = p.parse_args()

proc = subprocess.Popen(
    ["/bin/sh", "-c", "sleep 60"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
Path({str(spawned_pid_record)!r}).write_text(str(proc.pid), encoding="utf-8")
if args.pid_file:
    Path(args.pid_file).write_text(str(proc.pid), encoding="utf-8")
time.sleep(60)
"""
    fake_python, fake_exe = _make_fake_binaries(tmp_path, shim)
    job, timeline = _job_with_timeline(tmp_path)
    spawned_pid = None
    try:
        with pytest.raises(ResolveTimeoutError) as info:
            finish_with_resolve(
                job,
                timeline,
                tmp_path / "out.mp4",
                # Long enough for the shim's cold Python start to spawn and record its child under a loaded gate;
                # the shim then sleeps 60 s, so the timeout still fires and must kill what it spawned.
                timeout_s=10.0,
                startup_timeout_s=10.0,
                python=fake_python,
                executable=fake_exe,
            )
        spawned_pid = int(spawned_pid_record.read_text(encoding="utf-8").strip())
        with pytest.raises(ProcessLookupError):
            os.kill(spawned_pid, 0)
        assert "vs-job-abc-" in str(info.value)
    finally:
        if spawned_pid is None and spawned_pid_record.is_file():
            spawned_pid = int(spawned_pid_record.read_text(encoding="utf-8").strip())
        if spawned_pid is not None:
            for killer in (lambda p: os.killpg(p, signal.SIGKILL), lambda p: os.kill(p, signal.SIGKILL)):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    killer(spawned_pid)


# Finding 7c: Missing or truncated result.json raises ResolveFinishError without leaking host paths.
def test_finish_with_resolve_handles_missing_and_truncated_result_json(tmp_path):
    job, timeline = _job_with_timeline(tmp_path)
    fake_no_result, fake_exe = _make_fake_binaries(tmp_path / "m1", "raise SystemExit(1)\n")
    with pytest.raises(ResolveFinishError) as missing_info:
        finish_with_resolve(
            job,
            timeline,
            tmp_path / "out.mp4",
            python=fake_no_result,
            executable=fake_exe,
        )
    assert str(tmp_path) not in str(missing_info.value)

    shim_truncated = """\
import argparse
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("driver")
p.add_argument("--plan", required=True)
p.add_argument("--result", required=True)
p.add_argument("--executable", required=True)
p.add_argument("--startup-timeout", required=True)
p.add_argument("--log", required=True)
p.add_argument("--pid-file", default=None)
args = p.parse_args()
Path(args.result).write_text('{"ok": false, "err', encoding="utf-8")
"""
    fake_trunc, _ = _make_fake_binaries(tmp_path / "m2", shim_truncated)
    with pytest.raises(ResolveFinishError) as trunc_info:
        finish_with_resolve(
            job,
            timeline,
            tmp_path / "out.mp4",
            python=fake_trunc,
            executable=fake_exe,
        )
    assert not isinstance(trunc_info.value, json.JSONDecodeError)
    assert str(tmp_path) not in str(trunc_info.value)


# Finding 7d: Exception-class round-tripping in finish_with_resolve.
@pytest.mark.parametrize(
    ("kind", "expected_cls"),
    [
        ("timeout", ResolveTimeoutError),
        ("render", ResolveRenderError),
        ("unavailable", ResolveUnavailableError),
        ("cleanup", ResolveCleanupError),
        ("failed", ResolveFinishError),
    ],
)
def test_finish_with_resolve_round_trips_exception_classes(tmp_path, kind, expected_cls):
    shim = f"""\
import argparse, json
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("driver")
p.add_argument("--plan", required=True)
p.add_argument("--result", required=True)
p.add_argument("--executable", required=True)
p.add_argument("--startup-timeout", required=True)
p.add_argument("--log", required=True)
p.add_argument("--pid-file", default=None)
args = p.parse_args()
Path(args.result).write_text(json.dumps({{"ok": False, "error": {kind!r}, "message": "boom"}}), encoding="utf-8")
raise SystemExit(1)
"""
    fake_python, fake_exe = _make_fake_binaries(tmp_path, shim)
    job, timeline = _job_with_timeline(tmp_path)
    with pytest.raises(expected_cls, match="boom") as info:
        finish_with_resolve(
            job,
            timeline,
            tmp_path / "out.mp4",
            python=fake_python,
            executable=fake_exe,
        )
    assert type(info.value) is expected_cls


# Finding 7e: Immediate child exit in _connect_or_start and zero-byte output in _render.
def test_connect_or_start_reports_immediate_child_exit_and_zero_byte_output_fails(tmp_path):
    class ExitedProc(FakeProc):
        def poll(self):
            return 134

    bridge = FakeBridge(ready_after=5)
    with pytest.raises(ResolveUnavailableError, match="status 134"):
        rf._connect_or_start(
            bridge,
            executable=Path("/app/Resolve"),
            startup_timeout_s=10,
            popen=lambda *a, **k: ExitedProc(),
            clock=FakeClock(),
            sleep=lambda s: None,
            exists=lambda p: True,
        )

    class ZeroBytePM(FakeProjectManager):
        def CreateProject(self, name):  # noqa: N802
            proj = super().CreateProject(name)

            def write_empty(job_ids):
                proj._log("StartRendering")
                target = Path(proj.render_settings["TargetDir"]) / f"{proj.render_settings['CustomName']}.mp4"
                target.write_bytes(b"")
                return True

            proj.StartRendering = write_empty
            return proj

    pm = ZeroBytePM()
    plan = make_plan(tmp_path)
    with pytest.raises(ResolveRenderError, match="no output"):
        run(pm, plan)
    assert "DeleteProject" in pm.calls


# Finding 7f: Ambient project names and host filesystem paths never appear in Resolve*Error messages.
def test_errors_do_not_leak_ambient_project_name_or_host_paths(tmp_path):
    class UnrestorablePM(FakeProjectManager):
        def LoadProject(self, name):  # noqa: N802
            self.calls.append("LoadProject")
            return None

    pm = UnrestorablePM(existing=["SecretTenantProject"])
    with pytest.raises(ResolveCleanupError) as restore_false:
        run(pm, make_plan(tmp_path))
    assert "SecretTenantProject" not in str(restore_false.value)

    class RaisingRestorePM(FakeProjectManager):
        def LoadProject(self, name):  # noqa: N802
            self.calls.append("LoadProject")
            raise RuntimeError(f"locked {name}")

    pm2 = RaisingRestorePM(existing=["SecretTenantProject"])
    with pytest.raises(ResolveCleanupError) as restore_raises:
        run(pm2, make_plan(tmp_path))
    assert "SecretTenantProject" not in str(restore_raises.value)

    job, timeline = _job_with_timeline(tmp_path)
    secret_dir = tmp_path / "secret-host-dir"
    with pytest.raises(ResolveUnavailableError) as no_py:
        finish_with_resolve(
            job,
            timeline,
            tmp_path / "out.mp4",
            python=secret_dir / "ResolvePython",
            executable=secret_dir / "Resolve",
        )
    assert "secret-host-dir" not in str(no_py.value)

    with pytest.raises(ResolveUnavailableError) as no_exe_connect:
        rf._connect_or_start(
            FakeBridge(ready_after=5),
            executable=secret_dir / "Resolve",
            startup_timeout_s=5,
            exists=lambda p: False,
        )
    assert "secret-host-dir" not in str(no_exe_connect.value)
