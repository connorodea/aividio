import importlib.util
import io
import runpy
import subprocess
import sys
import tarfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "gate_shards.py"
_spec = importlib.util.spec_from_file_location("gate_shards", SCRIPT)
gs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gs)


def test_uploaded_archives_exclude_top_level_imports(tmp_path, monkeypatch):
    # A local Git tree without a commit, an SDK connection or files in the imported directories.
    def git(*args, data=None):
        return subprocess.check_output(["git", *args], cwd=tmp_path, input=data, text=True).strip()

    git("init", "-q")
    blob = git("hash-object", "-w", "--stdin", data="fixture")
    for name in ("apps/old.py", "legacy/nested/old.py", "tests/test_render.py", "tests/fixtures/apps/scene.svg"):
        git("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
    git("update-ref", "refs/tags/fixture-tree", git("write-tree"))
    git("symbolic-ref", "HEAD", "refs/tags/fixture-tree")

    modal = MagicMock()
    modal.App.return_value.local_entrypoint.return_value = lambda function: function
    monkeypatch.setitem(sys.modules, "modal", modal)
    monkeypatch.setitem(sys.modules, "gate_shards", gs)
    main = runpy.run_path(str(SCRIPT.with_name("modal_gate.py")))["main"]
    monkeypatch.setitem(main.__globals__, "ROOT", tmp_path)
    migrations, shard = MagicMock(), MagicMock()
    migrations.spawn.return_value.get.return_value = (0, "")
    uploads = []
    shard.starmap.side_effect = lambda jobs: uploads.extend(tree for _, _, tree, _ in jobs) or []
    monkeypatch.setitem(main.__globals__, "check_migrations", migrations)
    monkeypatch.setitem(main.__globals__, "run_shard", shard)
    monkeypatch.setattr(sys, "path", list(sys.path))
    main(shards=1)
    (migration_tree,) = migrations.spawn.call_args.args
    assert uploads == [migration_tree]
    with tarfile.open(fileobj=io.BytesIO(migration_tree)) as archive:
        assert all(name.split("/", 1)[0] not in {"apps", "legacy"} for name in archive.getnames())
        assert {member.name for member in archive if member.isfile()} == {
            "tests/test_render.py",
            "tests/fixtures/apps/scene.svg",
        }


def test_split_keeps_every_file_once_and_balances_weight():
    files = {f"tests/test_{i}.py": w for i, w in enumerate([90, 50, 40, 30, 20, 10, 5, 5])}
    groups = gs.split_shards(files, 3)
    flat = [f for g in groups for f in g]
    assert sorted(flat) == sorted(files)
    loads = [sum(files[f] for f in g) for g in groups]
    assert max(loads) - min(loads) <= 10


def test_split_is_deterministic_and_drops_empty_groups():
    files = {"tests/test_b.py": 1, "tests/test_a.py": 1}
    assert gs.split_shards(files, 5) == [["tests/test_a.py"], ["tests/test_b.py"]]
    assert gs.split_shards(files, 5) == gs.split_shards(dict(reversed(list(files.items()))), 5)


def test_split_rejects_zero_shards():
    with pytest.raises(ValueError):
        gs.split_shards({"tests/test_a.py": 1}, 0)


JUNIT = """<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest">
<testcase classname="tests.test_api" name="test_ok" time="0.1"/>
<testcase classname="tests.test_api" name="test_bad" time="0.1"><failure message="assert 1 == 2"/></testcase>
<testcase classname="tests.test_jobs.TestRetry" name="test_boom" time="0.1"><error message="fixture"/></testcase>
<testcase classname="tests.test_db" name="test_db" time="0">
  <skipped message="PostgreSQL not reachable; start it"/></testcase>
<testcase classname="tests.test_live" name="test_opt_in" time="0"><skipped message="needs a key"/></testcase>
</testsuite></testsuites>"""


def test_read_junit_counts_and_names_failures():
    res = gs.read_junit(JUNIT)
    assert (res.passed, res.failed, res.errors, res.skipped) == (1, 1, 1, 2)
    assert res.failures == ["tests/test_api.py::test_bad", "tests/test_jobs.py::TestRetry::test_boom (error)"]
    assert res.db_skips == 1
    assert not res.ok


def test_read_junit_flags_a_shard_whose_database_never_came_up():
    xml = (
        '<testsuite><testcase classname="tests.test_db" name="t">'
        '<skipped message="PostgreSQL not reachable"/></testcase></testsuite>'
    )
    res = gs.read_junit(xml)
    assert res.failed == 0 and res.db_skips == 1 and not res.ok
