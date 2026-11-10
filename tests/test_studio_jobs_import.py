"""`video_studio.studio.jobs` must import: SEC-10 renamed render._limits to cpu_limits.

The app imports this module, so a stale name here breaks every API test.
"""

import importlib


def test_studio_jobs_module_imports_after_cpu_limits_rename():
    module = importlib.import_module("video_studio.studio.jobs")
    from video_studio import render

    assert module.cpu_limits is render.cpu_limits
    assert not hasattr(module, "_limits")
