"""Compose prototype scenes with the package's doodle kit."""

import hashlib
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest
from defusedxml import ElementTree
from PIL import Image

from video_studio.illustrate.build import compose_scene, scene_digest
from video_studio.illustrate.sanitize import UnsafeSvgError, kit_ids

FIXTURES = Path(__file__).parent / "fixtures" / "illustrate"
PROTOTYPE_SCENES = Path("/Users/connorodea/faceless-factory/projects/animals-mirror-test/scenes")
NS = {"svg": "http://www.w3.org/2000/svg"}


@pytest.mark.parametrize("filename", ["s004.svgfrag", "s008.svgfrag", "s011.svgfrag"])
def test_prototype_scene_composes_with_packaged_kit(filename):
    fragment = (FIXTURES / filename).read_text(encoding="utf-8")
    root = ElementTree.fromstring(compose_scene(fragment))
    assert root.tag == f"{{{NS['svg']}}}svg"
    assert root.attrib == {"width": "1920", "height": "1080", "viewBox": "0 0 1920 1080"}
    assert root[0].tag == f"{{{NS['svg']}}}defs"
    defs = files("video_studio.illustrate").joinpath("kit", "doodle", "kit_defs.svg").read_text(encoding="utf-8")
    assert {node.get("id") for node in root[0].iter() if node.get("id")} == kit_ids(defs)
    uses = root.findall("./svg:g//svg:use", NS)
    assert uses
    assert all(node.attrib["href"][1:] in kit_ids(defs) for node in uses)


@pytest.mark.skipif(not PROTOTYPE_SCENES.is_dir(), reason="local prototype scenes are unavailable")
def test_all_local_prototype_scenes_compose():
    scenes = sorted(PROTOTYPE_SCENES.glob("*.svgfrag"))
    assert len(scenes) >= 99
    for scene in scenes:
        try:
            compose_scene(scene.read_text(encoding="utf-8"))
        except UnsafeSvgError as exc:
            pytest.fail(f"{scene.name}: {exc}")


def test_kit_fonts_and_brief_are_packaged():
    kit = files("video_studio.illustrate").joinpath("kit", "doodle")
    svg = ElementTree.fromstring(kit.joinpath("kit_defs.svg").read_text(encoding="utf-8"))
    stack = '"Patrick Hand", "Comic Neue", cursive'
    assert svg.find("./g[@id='prop-question']/text").get("font-family") == stack
    brief = kit.joinpath("BRIEF.md").read_text(encoding="utf-8")
    assert stack in brief and "OFL" in brief


def test_portrait_canvas_and_digest_are_deterministic():
    fragment = '<text x="540" y="960">Café</text>'
    svg = compose_scene(fragment, canvas=(1080, 1920))
    root = ElementTree.fromstring(svg)
    assert root.attrib == {"width": "1080", "height": "1920", "viewBox": "0 0 1080 1920"}
    assert svg == compose_scene(fragment, canvas=(1080, 1920))
    assert scene_digest(svg) == hashlib.sha256(svg.encode("utf-8")).hexdigest()
    assert scene_digest(svg) != scene_digest(compose_scene(fragment))
    assert scene_digest(svg) != scene_digest(compose_scene(fragment.replace("Café", "Tea"), canvas=(1080, 1920)))


def test_composition_checks_fragment_against_kit():
    with pytest.raises(UnsafeSvgError, match="unknown ID"):
        compose_scene('<use href="#not-in-doodle"/>')
    with pytest.raises(UnsafeSvgError, match="duplicate or reserved ID"):
        compose_scene('<g id="head-happy"/>')


def test_repeated_kit_references_charge_path_data():
    ref = '<use href="#body-point"/>'
    assert compose_scene(ref * 39)
    with pytest.raises(UnsafeSvgError, match="path data limit"):
        compose_scene(ref * 40)


def test_nested_local_references_to_kit_charge_nodes():
    fragment = '<g id="pair-0"><use href="#body-point"/></g>' + "".join(
        f'<g id="pair-{i}"><use href="#pair-{i - 1}"/><use href="#pair-{i - 1}"/></g>' for i in range(1, 13)
    )
    with pytest.raises(UnsafeSvgError, match="expanded node limit"):
        compose_scene(fragment)


def test_kit_references_charge_their_transitive_depth():
    def scene(depth):
        return "<g>" * depth + '<use href="#head-happy"/>' + "</g>" * depth

    assert compose_scene(scene(122))
    with pytest.raises(UnsafeSvgError, match="expanded depth limit"):
        compose_scene(scene(123))


def test_nested_local_references_charge_kit_filters():
    fragment = '<g id="light"><use href="#prop-bulb"/></g>'
    ref = '<use href="#light"/>'
    assert compose_scene(fragment + ref * 11)
    with pytest.raises(UnsafeSvgError, match="filtered instances limit"):
        compose_scene(fragment + ref * 12)


def test_accepts_uhd_canvas():
    root = ElementTree.fromstring(compose_scene("<g/>", canvas=(3840, 2160)))
    assert root.attrib == {"width": "3840", "height": "2160", "viewBox": "0 0 3840 2160"}


@pytest.mark.parametrize("canvas", [(0, 1080), (1920, -1), (True, 1080), (1920.5, 1080), iter((1920, "1080"))])
def test_rejects_invalid_canvas_dimensions(canvas):
    with pytest.raises(ValueError, match="positive integers"):
        compose_scene("<g/>", canvas=canvas)


@pytest.mark.parametrize("canvas", [(3841, 1080), (1080, 3841), (3840, 2162)])
def test_rejects_oversized_canvas(canvas):
    with pytest.raises(ValueError, match="canvas exceeds"):
        compose_scene("<g/>", canvas=canvas)


def test_rejects_unknown_kit():
    with pytest.raises(ValueError, match="unknown illustration kit"):
        compose_scene("<g/>", kit="../doodle")


@pytest.mark.render
def test_rasterizes_prototype_scene_when_rsvg_is_available(tmp_path):
    rsvg_convert = shutil.which("rsvg-convert")
    if rsvg_convert is None:
        pytest.skip("rsvg-convert is not on PATH")
    fragment = (FIXTURES / "s011.svgfrag").read_text(encoding="utf-8")
    output = tmp_path / "scene.png"
    subprocess.run(
        [rsvg_convert, "--output", str(output)], input=compose_scene(fragment).encode("utf-8"), check=True, timeout=30
    )
    with Image.open(output) as image:
        assert image.size == (1920, 1080)
        assert image.getpixel((10, 10))[:3] == (244, 193, 156)
