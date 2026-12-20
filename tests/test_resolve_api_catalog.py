import pytest

from video_studio.resolve_api_catalog import compare_references, inventory


def test_inventory_deduplicates_overloads_and_ignores_private_methods(tmp_path):
    reference = tmp_path / "resolve.pyi"
    reference.write_text(
        "class Resolve:\n"
        "    def GetVersion(self): ...\n"
        "    def OpenPage(self, page): ...\n"
        "    def OpenPage(self, page, other): ...\n"
        "    def _private(self): ...\n"
        "class ClipInfo:\n"
        "    name: str\n"
    )
    assert inventory(reference) == {"Resolve": ["GetVersion", "OpenPage"]}


def test_inventory_does_not_execute_reference(tmp_path):
    reference = tmp_path / "resolve.pyi"
    reference.write_text("raise RuntimeError('must not run')\nclass Project:\n    def GetName(self): ...\n")
    assert inventory(reference) == {"Project": ["GetName"]}


def test_comparison_reports_name_differences_without_claiming_support(tmp_path):
    local = tmp_path / "local.pyi"
    upstream = tmp_path / "upstream.pyi"
    local.write_text("class Project:\n    def GetName(self): ...\n    def NewMethod(self): ...\n")
    upstream.write_text("class Project:\n    def GetName(self): ...\n    def OldMethod(self): ...\n")
    report = compare_references(local, upstream)
    assert report == {
        "installed_count": 2,
        "upstream_count": 2,
        "shared": ["Project.GetName"],
        "installed_only": ["Project.NewMethod"],
        "upstream_only": ["Project.OldMethod"],
    }


def test_comparison_rejects_empty_reference(tmp_path):
    local = tmp_path / "local.pyi"
    upstream = tmp_path / "upstream.pyi"
    local.write_text("class Project: pass\n")
    upstream.write_text("class Project:\n    def GetName(self): ...\n")
    with pytest.raises(ValueError, match="both API references"):
        compare_references(local, upstream)
