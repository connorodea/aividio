"""`video_studio.studio.jobs` must import cleanly after migrating from preexec_fn/cpu_limits to proc.run_bounded.

The app imports this module, so a stale import name here breaks every API test.
"""

import importlib


def test_studio_jobs_module_imports_after_cpu_limits_rename():
    module = importlib.import_module("video_studio.studio.jobs")
    from video_studio import proc, render

    assert module.run_bounded is proc.run_bounded
    assert render.cpu_limits is not None
    assert not hasattr(module, "_limits")
