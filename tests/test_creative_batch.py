import hashlib
import json
import shutil
from pathlib import Path

import pytest

from video_studio.cli import main
from video_studio.graphics import creative_batch as batch
from video_studio.graphics import render
from video_studio.graphics.creative_files import load_design_file

EXAMPLE = Path(__file__).parents[1] / "examples" / "creative-batch"
DESIGN = EXAMPLE / "departures.design.json"


@pytest.mark.parametrize("extension", ["csv", "json"])
def test_public_cli_renders_rows_from_saved_elements(extension, tmp_path, capsys, monkeypatch):
    seen = []

    def capture(scene, out):
        data = json.loads(scene.html.split('id="creative-data" type="application/json">')[1].split("</script>")[0])
        labels = {layer["id"]: layer.get("text") for layer in data["layers"]}
        assert labels["board-name"] == "Departures"
        seen.append((labels["destination"], labels["time"], labels["platform"]))
        out.write_bytes(labels["destination"].encode())

    monkeypatch.setattr(batch, "render_scene", capture)
    destination = tmp_path / "videos"
    dataset = EXAMPLE / f"departures.{extension}"
    assert main(["creative", "batch", str(DESIGN), str(dataset), str(destination)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert seen == [("Westport", "08:12", "04"), ("Northbank", "10:46", "07"), ("Eastvale", "12:35", "12")]
    assert receipt == json.loads((destination / "manifest.json").read_bytes())
    assert receipt["design"] == load_design_file(DESIGN).reference.model_dump()
    assert receipt["data_sha256"] == hashlib.sha256(dataset.read_bytes()).hexdigest()
    for index, entry in enumerate(receipt["files"], 1):
        assert entry["row"] == index
        assert entry["file"] == f"row-{index:03d}.mp4"
        assert hashlib.sha256((destination / entry["file"]).read_bytes()).hexdigest() == entry["sha256"]
    assert main(["creative", "batch", str(DESIGN), str(dataset), str(destination)]) == 1
    assert len(seen) == 3


@pytest.mark.parametrize(
    ("ext", "content"),
    [
        ("csv", "x,x\n1,2\n"),
        ("csv", "x,y\n1\n"),
        ("csv", 'x\n"unfinished'),
        ("json", '[{"x":"one","x":"two"}]'),
        ("json", "[]"),
        ("json", "[1]"),
        ("json", '{"x":1}'),
        ("json", '[{"x": NaN}]'),
        ("json", '[{"x":1},{"y":"missing"}]'),
        ("json", '[{"x":null}]'),
    ],
)
def test_invalid_input_fails_before_render(tmp_path, monkeypatch, ext, content):
    entry = tmp_path / f"rows.{ext}"
    entry.write_text(content)
    monkeypatch.setattr(batch, "render_scene", lambda *a: pytest.fail("unexpected render"))
    assert main(["creative", "batch", str(DESIGN), str(entry), str(tmp_path / "out"), "--bind", "station=x"]) == 1
    assert not (tmp_path / "out").exists()


def test_quoted_rows_and_json_scalars():
    assert batch._rows(b'\xef\xbb\xbfx,y\r\n"North, Bay","next\nstop"\r\n', ".csv") == [
        {"x": "North, Bay", "y": "next\nstop"}
    ]
    assert [v.value for v in batch._values({"x": 123, "b": False}, {"station": "x", "platform": "b"}).overrides] == [
        "123",
        "false",
    ]


@pytest.mark.parametrize("number", ["12.50", "9007199254740993.25", "-0", "1.250e-4", "1E+309"])
def test_numeric_text_slot_preserves_input_digits_in_both_formats(number):
    for extension, payload in ((".csv", f"count\n{number}"), (".json", f'[{{"count":{number}}}]')):
        (row,) = batch._rows(payload.encode(), extension)
        (override,) = batch._values(row, {"station": "count"}).overrides
        assert override.value == number


def test_failed_capture_never_exposes_partial_batch(tmp_path, monkeypatch):
    destination = tmp_path / "result"

    def capture(scene, out):
        out.write_bytes(b"frame")
        if out.name == "row-002.mp4":
            raise OSError("encoder stopped")

    monkeypatch.setattr(batch, "render_scene", capture)
    assert main(["creative", "batch", str(DESIGN), str(EXAMPLE / "departures.csv"), str(destination)]) == 1
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("tail", ["..", "../existing", "../broken-link"])
def test_destination_alias_fails_before_capture_or_directory_creation(tmp_path, monkeypatch, tail):
    (tmp_path / "existing").mkdir()
    (tmp_path / "broken-link").symlink_to("missing")
    unseen = tmp_path / "unused"
    monkeypatch.setattr(batch, "render_scene", lambda *a: pytest.fail("unexpected render"))
    assert main(["creative", "batch", str(DESIGN), str(EXAMPLE / "departures.csv"), str(unseen / tail)]) == 1
    assert not unseen.exists()
    assert (tmp_path / "broken-link").is_symlink()


def test_reusable_element_digest_and_local_path(tmp_path):
    root = tmp_path / "template"
    shutil.copytree(EXAMPLE, root)
    design = root / DESIGN.name
    element = root / "elements" / "station-header.json"
    original = element.read_bytes()
    element.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="digest mismatch"):
        load_design_file(design)
    outside = tmp_path / "outside.json"
    outside.write_bytes(original)
    element.unlink()
    element.symlink_to(outside)
    with pytest.raises(ValueError, match="within the design directory"):
        load_design_file(design)


def test_large_cell_reports_row_without_echoing_the_input(tmp_path, capsys):
    data = tmp_path / "oversized.json"
    data.write_text(json.dumps([{"name": "SENSITIVE_TEXT" * 250}]))
    assert main(["creative", "batch", str(DESIGN), str(data), str(tmp_path / "out"), "--bind", "station=name"]) == 1
    err = capsys.readouterr().err
    assert "row 1" in err and "SENSITIVE_TEXT" not in err


def test_later_row_compilation_failure_prevents_all_capture(tmp_path, capsys, monkeypatch):
    fixture = load_design_file(DESIGN).model_dump(mode="json")
    layer = next(layer for layer in fixture["composition"]["layers"] if layer.get("variable") == "station")
    fixture["composition"]["layers"] = [{**layer, "id": f"label-{i}"} for i in range(12)]
    fixture["variables"] = [slot for slot in fixture["variables"] if slot["name"] == "station"]
    design = tmp_path / "design.json"
    design.write_text(json.dumps(fixture))
    data = tmp_path / "rows.json"
    repeated_text = "🚆" * 1000
    data.write_text(json.dumps([{"station": "Westport"}, {"station": repeated_text}]))
    captured = []

    def capture(scene, out):
        captured.append(out.name)
        out.write_bytes(b"fake frame")

    monkeypatch.setattr(batch, "render_scene", capture)
    output = tmp_path / "new-directory" / "result"
    assert main(["creative", "batch", str(design), str(data), str(output)]) == 1
    assert captured == []
    assert not output.parent.exists()
    assert "row 2: bound composition exceeds encoded size budget" in capsys.readouterr().err


@pytest.mark.parametrize("alias_kind", ["file", "directory", "chain"])
def test_still_overwrite_rejects_a_reusable_element_output_link(tmp_path, capsys, monkeypatch, alias_kind):
    root = tmp_path / "template"
    shutil.copytree(EXAMPLE, root)
    design = root / DESIGN.name
    element = root / "elements" / "station-header.json"
    original = element.read_bytes()
    alias = root / "shared.png"
    if alias_kind == "directory":
        alias.symlink_to("elements", target_is_directory=True)
        element_reference = "shared.png/station-header.json"
    else:
        alias.symlink_to("elements/station-header.json")
        element_reference = alias.name
        if alias_kind == "chain":
            element_reference = "header.json"
            (root / element_reference).symlink_to(alias.name)
    fixture = json.loads(design.read_bytes())
    fixture["composition"]["layers"][0]["use"] = element_reference
    design.write_text(json.dumps(fixture))
    load_design_file(design)
    captured = []

    def capture(scene, out, **kwargs):
        captured.append(out.name)
        out.write_bytes(b"fake frame")
        return render.RenderResult(out, 1, 720, 1280, 24)

    monkeypatch.setattr(render, "render_scene", capture)
    assert main(["creative", "still", str(design), str(alias), "--frame", "0", "--overwrite"]) == 1
    assert "requires a regular output file" in capsys.readouterr().err
    assert captured == []
    assert alias.is_symlink()
    assert element.read_bytes() == original
