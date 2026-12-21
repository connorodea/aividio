"""Scene fragments cross an untrusted XML and CSS input boundary."""

import pytest
from defusedxml import ElementTree

from video_studio.illustrate.sanitize import ExpansionCost, UnsafeSvgError, kit_expansions, kit_ids, sanitize_fragment

KIT = kit_expansions('<defs><g id="head-happy"/><filter id="ink"/><filter id="glow"/></defs>')


@pytest.mark.parametrize(
    "fragment",
    [
        '<g transform="translate(2 3) scale(1.5)" opacity="0.8"><title>A scene</title></g>',
        '<path d="M0 0 H10" pathLength="10" fill="none" stroke="#123" stroke-width="2"/>',
        '<rect x="1" y="2" width="3" height="4" rx="1" ry="2" fill="rgb(0 0 0 / 50%)"/>',
        '<circle cx="2" cy="3" r="1" fill-opacity="0.8" stroke-opacity="0.5"/>',
        '<ellipse cx="2" cy="3" rx="1" ry="2" stroke-dasharray="1 2" stroke-dashoffset="0.5"/>',
        '<line x1="0" x2="10" y1="1" y2="5" stroke-linecap="round" stroke-linejoin="round"/>',
        '<polyline points="0,0 2,3 4,5" vector-effect="non-scaling-stroke"/>',
        '<polygon points="0,0 2,3 4,0" fill-rule="evenodd" stroke-miterlimit="4"/>',
        '<text font-family="&quot;Patrick Hand&quot;, &quot;Comic Neue&quot;, cursive" '
        'font-size="20" font-style="italic" font-weight="700" text-anchor="middle">'
        'First <tspan dx="2" dy="1" rotate="5" textLength="10" lengthAdjust="spacing">scene</tspan></text>',
        '<g><use href="#local-dot"/><use href="#head-happy"/><circle id="local-dot" r="2"/></g>',
        '<g filter="url(#ink)"/><g style="fill: #fff; stroke: hsl(0 0% 0%); opacity: .4; filter: url(#glow);"/>',
    ],
)
def test_accepts_scene_elements_and_attributes(fragment):
    actual = sanitize_fragment(fragment, kit=KIT)
    assert actual
    assert sanitize_fragment(actual, kit=KIT) == actual


def test_svg_namespace_and_xlink_aliases_are_normalized():
    fragment = (
        '<s:g xmlns:s="http://www.w3.org/2000/svg" xmlns:ref="http://www.w3.org/1999/xlink">'
        '<s:use ref:href="#head-happy"/><use xlink:href="#head-happy"/></s:g>'
    )
    assert sanitize_fragment(fragment, kit=KIT) == (
        '<g><use href="#head-happy"></use><use href="#head-happy"></use></g>'
    )


def test_reserialization_escapes_text_and_preserves_tails():
    fragment = " <text>A &amp; B<![CDATA[ <g>]]><tspan> C</tspan> <!-- layout --> D</text> "
    result = sanitize_fragment(fragment, kit=KIT)
    assert result == " <text>A &amp; B &lt;g&gt;<tspan> C</tspan>  D</text> "
    assert sanitize_fragment("", kit=KIT) == ""


@pytest.mark.parametrize(
    ("fragment", "reason"),
    [
        ("<script/>", "element"),
        ("<image/>", "element"),
        ("<foreignObject/>", "element"),
        ("<style/>", "element"),
        ("<svg/>", "element"),
        ("<defs/>", "element"),
        ("<animate/>", "element"),
        ("<PATH/>", "element"),
        ('<g xmlns="urn:example"/>', "namespace"),
        ('<g xmlns:unused="https://example.invalid"/>', "namespace"),
        ("<xlink:g/>", "element"),
        ('<g xlink:title="title"/>', "attribute"),
        ('<g onload="alert(1)"/>', "attribute"),
        ('<g OnClick="alert(1)"/>', "attribute"),
        ('<g class="paint"/>', "attribute"),
        ('<g xml:base="/other"/>', "attribute"),
        ('<g font-made-up="anything"/>', "attribute"),
        ('<g style="position: absolute"/>', "style declaration"),
        ('<g style="--paint: #333; fill: #222"/>', "style declaration"),
        ('<g style="fill"/>', "style declaration"),
        ('<g style="fill: " />', "style declaration"),
        (r'<g style="f\69ll: #111"/>', "style declaration"),
        (r'<g style="fill: \75rl(#ink)"/>', "CSS syntax"),
        ('<g fill="u/**/rl(#ink)"/>', "CSS syntax"),
        ('<g style="fill: var(--paint)"/>', "CSS function"),
        ('<g style="fill: src(placeholder)"/>', "CSS function"),
        ('<g fill="URL( #ink )"/>', "CSS url"),
        ('<g stroke="url(#glow)"/>', "CSS url"),
        ('<g style="fill: url(#ink)"/>', "CSS url"),
        ('<g style="filter: url(#missing)"/>', "filters"),
        ('<g filter="url(#ink) url(#glow)"/>', "filters"),
        ('<g filter="blur(1px)"/>', "filters"),
        ('<g filter="url(https://example.invalid/filter.svg#ink)"/>', "filters"),
        ('<g font-family="data:font/ttf;base64,test"/>', "URL scheme"),
        ('<g transform="https://example.invalid"/>', "URL scheme"),
        ("<text>&#x68;ttp://example.invalid</text>", "URL scheme"),
        ("<text><![CDATA[https://example.invalid]]></text>", "URL scheme"),
        ("<text><tspan>hello</tspan>JaVa&#x09;ScRiPt&#58;example</text>", "URL scheme"),
        ("<!-- https://example.invalid --><g/>", "URL scheme"),
        ('<?xml-stylesheet href="sheet.css"?><g/>', "processing instructions"),
        ('<use href="https://example.invalid/external.svg#head-happy"/>', "local ID"),
        ('<use xlink:href="//example.invalid/external.svg#head-happy"/>', "local ID"),
        ('<use href="data:image/svg+xml,test"/>', "local ID"),
        ('<use href="java&#x73;cript:example"/>', "local ID"),
        ('<use href="relative.svg#head-happy"/>', "local ID"),
        ('<use href="#head%2Dhappy"/>', "local ID"),
        ('<use href="#"/>', "local ID"),
        ('<use href=" #head-happy"/>', "local ID"),
        ('<g href="#head-happy"/>', "local ID"),
        ('<use href="#head-happy" xlink:href="#head-happy"/>', "more than one href"),
        ('<use href="#unknown"/>', "unknown ID"),
        ('<!-- <g id="fake"/> --><use href="#fake"/>', "unknown ID"),
        ('<g id="with spaces"/>', "invalid ID"),
        ('<g id="same"/><path id="same"/>', "duplicate or reserved ID"),
        ('<g id="ink"/>', "duplicate or reserved ID"),
        ('<g id="self"><use href="#self"/></g>', "cyclic use"),
        ('<use id="first" href="#second"/><use id="second" href="#first"/>', "cyclic use"),
        ("<g><circle></g>", "malformed XML"),
        ("<text>&undeclared;</text>", "malformed XML"),
        ("</svg><g/><svg>", "malformed XML"),
        ("<text>\ud800</text>", "invalid UTF-8"),
    ],
)
def test_rejects_unsafe_fragments(fragment, reason):
    with pytest.raises(UnsafeSvgError, match=reason):
        sanitize_fragment(fragment, kit=KIT)


@pytest.mark.parametrize(
    "fragment",
    [
        "<!DOCTYPE svg><text>one</text>",
        '<!ENTITY sample "one"><text>&sample;</text>',
        '<!DOCTYPE svg [<!ENTITY external SYSTEM "file:///example.invalid">]><text>&external;</text>',
        '<!DOCTYPE svg [<!ENTITY a "x"><!ENTITY b "&a;&a;"><!ENTITY c "&b;&b;">]><text>&c;</text>',
    ],
    ids=["doctype", "entity", "xxe", "nested-entity-expansion"],
)
def test_rejects_dtd_and_entities_in_scene_and_kit(fragment):
    with pytest.raises(UnsafeSvgError, match="DOCTYPE and ENTITY"):
        sanitize_fragment(fragment, kit=KIT)
    with pytest.raises(UnsafeSvgError, match="DOCTYPE and ENTITY"):
        kit_ids(fragment)


def test_byte_limit_counts_utf8_and_accepts_exact_boundary():
    fragment = "<text>é</text>"
    utf8_size = len(fragment.encode("utf-8"))
    assert sanitize_fragment(fragment, kit=KIT, max_bytes=utf8_size) == fragment
    with pytest.raises(UnsafeSvgError, match="byte limit"):
        sanitize_fragment(fragment, kit=KIT, max_bytes=utf8_size - 1)
    with pytest.raises(UnsafeSvgError, match="byte limit"):
        sanitize_fragment(f"<text>{'x' * 200_000}</text>", kit=KIT)


def test_rejects_excessively_nested_xml_before_serialization():
    with pytest.raises(UnsafeSvgError, match="too complex"):
        sanitize_fragment("<g>" * 150 + "</g>" * 150, kit=KIT)


def test_rejects_large_use_expansion():
    fragment = '<circle id="n0" r="1"/>' + "".join(
        f'<g id="n{i}"><use href="#n{i - 1}"/><use href="#n{i - 1}"/></g>' for i in range(1, 20)
    )
    with pytest.raises(UnsafeSvgError, match="too complex"):
        sanitize_fragment(fragment, kit=KIT)


def test_path_data_budget_counts_implicit_coordinates():
    data = "M0 0H" + "1 " * 1246
    assert sanitize_fragment(f'<path d="{data}"/>', kit=KIT)
    with pytest.raises(UnsafeSvgError, match="path data limit"):
        sanitize_fragment(f'<path d="{data}1"/>', kit=KIT)


def test_points_budget_counts_coordinate_pairs():
    points = ".5,-1e-2 " * 256
    assert sanitize_fragment(f'<polyline points="{points}"/>', kit=KIT)
    with pytest.raises(UnsafeSvgError, match="points limit"):
        sanitize_fragment(f'<polyline points="{points}0,0"/>', kit=KIT)


def test_transform_budget_combines_attributes_and_styles():
    transforms = "translate(1)scale(2)" * 17
    fragment = f'<g transform="{transforms}"/><g style="transform: {transforms}rotate(0)scale(2)"/>'
    assert sanitize_fragment(fragment, kit=KIT)
    with pytest.raises(UnsafeSvgError, match="transform functions limit"):
        sanitize_fragment(fragment + '<g transform="rotate(0)"/>', kit=KIT)


def test_filter_budget_counts_attribute_and_style_instances():
    fragment = '<g filter="url(#ink)"/><path style="filter: url(#glow)"/>' * 6
    assert sanitize_fragment(fragment, kit=KIT)
    with pytest.raises(UnsafeSvgError, match="filtered instances limit"):
        sanitize_fragment(fragment + '<g filter="url(#ink)"/>', kit=KIT)


def test_kit_expansions_cache_transitive_costs():
    defs = (
        '<defs xmlns="http://www.w3.org/2000/svg" xmlns:link="http://www.w3.org/1999/xlink">'
        '<g id="base" style="filter: url(#ink); transform: rotate(0)">'
        '<path d="M0e-2.5A2 3 0 0110-2 2 3 0 01.5.4z"/><polyline points="1,2 3,4"/></g>'
        '<g id="nested"><use link:href="#base"/></g>'
        '<g id="pair"><use href="#nested"/><use href="#nested"/></g></defs>'
    )
    costs = kit_expansions(defs)
    assert costs is kit_expansions(defs)
    assert costs["pair"] == ExpansionCost(nodes=13, depth=6, path_tokens=38, point_pairs=4, transforms=2, filters=2)


def test_kit_ids_reads_only_actual_id_attributes():
    defs = '<defs><!-- <g id="fake"/> --><filter id="ink"/><g id="head-happy"/><path/></defs>'
    assert kit_ids(defs) == frozenset({"ink", "head-happy"})
    assert kit_ids(f'<svg xmlns="http://www.w3.org/2000/svg">{defs}</svg>') == kit_ids(defs)
    with pytest.raises(UnsafeSvgError, match="malformed XML"):
        kit_ids("<defs>")


def test_use_retains_its_local_reference():
    result = sanitize_fragment('<use href="#dot"/><circle id="dot" r="5"/>', kit=KIT)
    root = ElementTree.fromstring(f"<svg>{result}</svg>")
    assert root[0].get("href") == f"#{root[1].get('id')}"
