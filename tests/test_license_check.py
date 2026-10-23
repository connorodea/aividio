import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "license_check.py"
_spec = importlib.util.spec_from_file_location("license_check", SCRIPT)
lc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lc)


@pytest.mark.parametrize(
    "expression,field,classifiers,verdict",
    [
        ("MIT", None, None, "ALLOW"),
        ("Apache-2.0 OR BSD-3-Clause", None, None, "ALLOW"),
        ("LGPL-3.0-only", None, None, "ALLOW"),
        (None, None, ["License :: OSI Approved :: GNU Lesser General Public License v3 (LGPLv3)"], "ALLOW"),
        ("GPL-3.0-or-later", None, None, "DENY"),
        (None, None, ["License :: OSI Approved :: GNU General Public License v3 (GPLv3)"], "DENY"),
        (None, "GNU GENERAL PUBLIC LICENSE\nVersion 3, 29 June 2007", None, "DENY"),
        (None, "GNU Affero General Public License v3 (AGPLv3)", None, "DENY"),
        ("SSPL-1.0", None, None, "DENY"),
        (None, "Business Source License 1.1", None, "DENY"),
        ("PolyForm-Noncommercial-1.0.0", None, None, "DENY"),
        ("CC-BY-NC-4.0", None, None, "DENY"),
        (None, None, None, "WARN"),
        (None, "UNKNOWN", [], "WARN"),
    ],
)
def test_classify(expression, field, classifiers, verdict):
    assert lc.classify(expression, field, classifiers)[1] == verdict


def test_expression_wins_over_field():
    assert lc.classify("MIT", "GPL", None) == ("MIT", "ALLOW")


def test_subprocess_allowlist(monkeypatch):
    monkeypatch.setattr(lc, "ALLOW_SUBPROCESS_ONLY", {"espeak-tool"})
    assert lc.classify("GPL-3.0", name="espeak_tool")[1] == "ALLOW"
    assert lc.classify("GPL-3.0", name="other")[1] == "DENY"


class FakeDist:
    def __init__(self, name, requires):
        self.metadata = {"Name": name}
        self.requires = requires
        self.version = "1.0"


def test_closure_follows_markers_and_extras():
    installed = {
        "app-lib": FakeDist(
            "app_lib",
            [
                "dep-a>=1",
                "dep-win; sys_platform == 'nonexistent'",
                "dep-extra; extra == 'fast'",
                "dep-old; python_version < '3.0'",
            ],
        ),
        "dep-a": FakeDist("Dep.A", ["dep-b"]),
        "dep-b": FakeDist("dep_b", []),
        "dep-extra": FakeDist("dep-extra", []),
        "dep-win": FakeDist("dep-win", []),
        "dep-old": FakeDist("dep-old", []),
    }
    assert set(lc.runtime_closure(["App.Lib"], installed)) == {"app-lib", "dep-a", "dep-b"}
    assert "dep-extra" in lc.runtime_closure(["app_lib[fast]"], installed)


def test_real_project_passes():
    deps = __import__("tomllib").loads((SCRIPT.parents[1] / "pyproject.toml").read_text())["project"]["dependencies"]
    found = lc.runtime_closure(deps)
    assert {"fastapi", "sqlalchemy", "celery", "pillow", "boto3"} <= set(found)
