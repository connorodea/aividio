from video_studio.resolve_capabilities import capability_report


def test_catalog_does_not_advertise_documented_methods_as_callable(tmp_path):
    reference = tmp_path / "api.pyi"
    reference.write_text(
        "class Resolve:\n"
        "    def GetProductName(self): ...\n"
        "    def GetVersionString(self): ...\n"
        "class Project:\n"
        "    def AddRenderJob(self): ...\n"
    )
    report = capability_report(reference)
    assert report["source"] == "supplied_resolve_python_reference"
    assert report["counts"] == {"documented": 3, "probe_only": 2, "agent_callable": 0}
    assert all(not item["agent_callable"] for item in report["methods"])
    render = next(item for item in report["methods"] if item["method"] == "AddRenderJob")
    assert render["status"] == "not_implemented"


def test_default_reference_is_labeled_as_installed(monkeypatch):
    monkeypatch.setattr("video_studio.resolve_capabilities.inventory", lambda: {"Resolve": ["GetVersionString"]})
    assert capability_report()["source"] == "installed_resolve_python_reference"
