"""Validate untrusted SVG fragments before inserting them into a scene."""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET  # noqa: S405 - XML is parsed only with defusedxml
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from graphlib import CycleError, TopologicalSorter
from types import MappingProxyType

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException

SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_NS = "http://www.w3.org/1999/xlink"
_XLINK_HREF = f"{{{_XLINK_NS}}}href"
_ELEMENTS = frozenset("g path rect circle ellipse line polyline polygon text tspan use title".split())
_GEOMETRY = frozenset(
    "x y x1 y1 x2 y2 cx cy r rx ry width height d points pathLength dx dy rotate textLength lengthAdjust".split()
)
_PRESENTATION = frozenset(
    "fill fill-opacity fill-rule stroke stroke-width stroke-opacity stroke-linecap stroke-linejoin "
    "stroke-miterlimit stroke-dasharray stroke-dashoffset transform transform-origin opacity "
    "font-family font-size font-size-adjust font-stretch font-style font-variant font-weight font-kerning "
    "font-feature-settings font-variation-settings font-optical-sizing text-anchor dominant-baseline "
    "alignment-baseline letter-spacing word-spacing vector-effect filter".split()
)
_CSS_FUNCTIONS = frozenset(
    "rgb rgba hsl hsla hwb lab lch oklab oklch color color-mix "
    "matrix translate translatex translatey scale scalex scaley rotate skew skewx skewy "
    "calc min max clamp".split()
)
_FILTERS = frozenset(("url(#ink)", "url(#glow)"))
_FORBIDDEN_XML = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_FORBIDDEN_SCHEME = re.compile(r"(?<![\w+.-])(?:javascript|data|https?)\s*:", re.IGNORECASE)
_CSS_URL = re.compile(r"url\s*\(", re.IGNORECASE)
_CSS_FUNCTION = re.compile(r"(?<![a-z0-9_-])([a-z_-][a-z0-9_-]*)\s*\(", re.IGNORECASE | re.ASCII)
_CSS_UNSAFE_SYNTAX = re.compile(r"[\\;{}@:]|/\*")
_ID = re.compile(r"[\w.:-]+")
_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_SVG_NUMBER = re.compile(_NUMBER)
_PATH_TOKEN = re.compile(rf"(?P<command>[AaCcHhLlMmQqSsTtVvZz])|{_NUMBER}")
_PATH_SEPARATOR = re.compile(r"[ \t\r\n,]*")
# A small fragment can still expand into a much larger tree through nested <use> references.
_MAX_EXPANDED_NODES = 50_000
_MAX_DEPTH = 128
_MAX_PATH_TOKENS = 1_250
_MAX_POINT_PAIRS = 256
_MAX_TRANSFORMS = 70
_MAX_FILTERS = 12


class UnsafeSvgError(ValueError):
    """The input is malformed or exceeds the scene allowlist or resource limits."""


@dataclass(frozen=True, slots=True)
class ExpansionCost:
    """Resource counts for one instance of an expanded SVG subtree."""

    nodes: int
    depth: int
    path_tokens: int
    point_pairs: int
    transforms: int
    filters: int


def _reject_urls(value: str) -> None:
    # URL parsers ignore ASCII tabs and newlines in schemes.
    if _FORBIDDEN_SCHEME.search(value.replace("\t", "").replace("\n", "").replace("\r", "")):
        raise UnsafeSvgError("URL scheme is not allowed")
    if _CSS_URL.search(value):
        raise UnsafeSvgError("CSS url() is only allowed for kit filters")


def _parse_xml(xml: str, *, fragment: bool) -> ET.Element:
    if _FORBIDDEN_XML.search(xml):
        raise UnsafeSvgError("DOCTYPE and ENTITY declarations are forbidden")
    try:
        events = ("start-ns", "comment", "pi") if fragment else ()
        parser = SafeET.iterparse(
            io.StringIO(xml), events=events, forbid_dtd=True, forbid_entities=True, forbid_external=True
        )
        for event, item in parser:
            if event == "start-ns" and item[1] not in {"", SVG_NS, _XLINK_NS}:
                raise UnsafeSvgError("namespace is not allowed")
            if event == "comment":
                _reject_urls(item.text or "")
            if event == "pi":
                raise UnsafeSvgError("processing instructions are forbidden")
    except DefusedXmlException as exc:
        raise UnsafeSvgError("DOCTYPE and ENTITY declarations are forbidden") from exc
    except (ET.ParseError, UnicodeError) as exc:
        raise UnsafeSvgError("malformed XML") from exc
    return parser.root


def kit_ids(kit_svg: str) -> frozenset[str]:
    """Return the IDs declared in a bundled SVG or its standalone defs element."""
    return frozenset(kit_expansions(kit_svg))


@lru_cache(maxsize=8)
def kit_expansions(kit_svg: str) -> Mapping[str, ExpansionCost]:
    """Precompute the transitive cost of each ID in a trusted bundled kit."""
    root = _parse_xml(kit_svg, fragment=False)
    ids = {node.attrib["id"]: node for node in root.iter() if "id" in node.attrib}
    costs = _expanded_costs(root, ids, {}, check_structure=False)
    return MappingProxyType({name: costs[node] for name, node in ids.items()})


def _validate_presentation(name: str, value: str) -> None:
    if name == "filter":
        if value.strip() not in _FILTERS:
            raise UnsafeSvgError("only the ink and glow filters are allowed")
        return
    _reject_urls(value)
    if _CSS_UNSAFE_SYNTAX.search(value):
        raise UnsafeSvgError("CSS syntax is not allowed")
    if any(match[1].lower() not in _CSS_FUNCTIONS for match in _CSS_FUNCTION.finditer(value)):
        raise UnsafeSvgError("CSS function is not allowed")


def _style_declarations(style: str) -> Iterator[tuple[str, str]]:
    for declaration in style.split(";"):
        if not declaration.strip():
            continue
        name, separator, value = declaration.partition(":")
        name = name.strip().lower()
        if not separator or not value.strip() or name not in _PRESENTATION:
            raise UnsafeSvgError("style declaration is not allowed")
        yield name, value


def _validate_node(node: ET.Element) -> None:
    node.tag = node.tag.removeprefix(f"{{{SVG_NS}}}")
    if node.tag not in _ELEMENTS:
        raise UnsafeSvgError("element is not allowed")
    for name, value in node.attrib.items():
        if name in ("href", _XLINK_HREF):
            if node.tag != "use" or not value.startswith("#") or not _ID.fullmatch(value[1:]):
                raise UnsafeSvgError("href must be a local ID reference on use")
            _reject_urls(value)
        elif name == "id":
            if not _ID.fullmatch(value):
                raise UnsafeSvgError("invalid ID")
            _reject_urls(value)
        elif name == "style":
            for property_name, property_value in _style_declarations(value):
                _validate_presentation(property_name, property_value)
        elif name in _PRESENTATION or name in _GEOMETRY:
            _validate_presentation(name, value)
        else:
            raise UnsafeSvgError("attribute is not allowed")
    if _XLINK_HREF in node.attrib:
        if "href" in node.attrib:
            raise UnsafeSvgError("use has more than one href attribute")
        node.attrib["href"] = node.attrib.pop(_XLINK_HREF)


def _path_token_count(data: str) -> int:
    count = offset = arc_operand = 0
    in_arc = False
    while token := _PATH_TOKEN.search(data, offset):
        count += 1
        offset = token.end()
        if command := token["command"]:
            in_arc = command in "Aa"
            arc_operand = 0
        elif in_arc:
            arc_operand = (arc_operand + 1) % 7
            # Arc flags are single digits and may be adjacent to each other and to x.
            while arc_operand in (3, 4):
                flag = _PATH_SEPARATOR.match(data, offset).end()
                if data[flag : flag + 1] not in ("0", "1"):
                    break
                count += 1
                offset = flag + 1
                arc_operand += 1
    return count


def _expanded_costs(
    root: ET.Element,
    local_ids: dict[str, ET.Element],
    kit: Mapping[str, ExpansionCost],
    *,
    check_structure: bool,
) -> dict[ET.Element, ExpansionCost]:
    dependencies: dict[ET.Element, list[ET.Element]] = {}
    kit_references: dict[ET.Element, ExpansionCost] = {}
    for node in root.iter():
        children = list(node)
        href = node.get("href", node.get(_XLINK_HREF))
        if node.tag in ("use", f"{{{SVG_NS}}}use") and href is not None:
            target = href[1:]
            if target in local_ids:
                children.append(local_ids[target])
            elif target in kit:
                kit_references[node] = kit[target]
            else:
                raise UnsafeSvgError("href refers to an unknown ID")
        dependencies[node] = children

    costs: dict[ET.Element, ExpansionCost] = {}
    try:
        for node in TopologicalSorter(dependencies).static_order():
            children = [costs[child] for child in dependencies[node]]
            if node in kit_references:
                children.append(kit_references[node])
            nodes = 1 + sum(child.nodes for child in children)
            depth = 1 + max((child.depth for child in children), default=0)
            if check_structure and nodes > _MAX_EXPANDED_NODES:
                raise UnsafeSvgError("SVG scene is too complex: expanded node limit")
            if check_structure and depth > _MAX_DEPTH:
                raise UnsafeSvgError("SVG scene is too complex: expanded depth limit")

            transforms = len(_CSS_FUNCTION.findall(node.get("transform", "")))
            filtered = node.get("filter", "").strip() in _FILTERS
            for name, value in _style_declarations(node.get("style", "")):
                if name == "transform":
                    transforms += len(_CSS_FUNCTION.findall(value))
                elif name == "filter" and value.strip() in _FILTERS:
                    filtered = True

            costs[node] = ExpansionCost(
                nodes=nodes,
                depth=depth,
                path_tokens=_path_token_count(node.get("d", "")) + sum(child.path_tokens for child in children),
                point_pairs=(len(_SVG_NUMBER.findall(node.get("points", ""))) + 1) // 2
                + sum(child.point_pairs for child in children),
                transforms=transforms + sum(child.transforms for child in children),
                filters=int(filtered) + sum(child.filters for child in children),
            )
    except CycleError as exc:
        raise UnsafeSvgError("cyclic use reference") from exc
    return costs


def parse_fragment(fragment: str, *, kit: Mapping[str, ExpansionCost], max_bytes: int = 200_000) -> ET.Element:
    """Return a validated, normalized SVG tree or raise UnsafeSvgError."""
    if len(fragment) > max_bytes:
        raise UnsafeSvgError("SVG fragment exceeds byte limit")
    try:
        if len(fragment.encode("utf-8")) > max_bytes:
            raise UnsafeSvgError("SVG fragment exceeds byte limit")
    except UnicodeEncodeError as exc:
        raise UnsafeSvgError("invalid UTF-8 text") from exc

    root = _parse_xml(f'<svg xmlns:xlink="{_XLINK_NS}">{fragment}</svg>', fragment=True)
    local_ids: dict[str, ET.Element] = {}
    for node in root.iter():
        _reject_urls(node.text or "")
        _reject_urls(node.tail or "")
        if node is root:
            continue
        _validate_node(node)
        if (node_id := node.get("id")) is not None:
            if node_id in kit or node_id in local_ids:
                raise UnsafeSvgError("duplicate or reserved ID")
            local_ids[node_id] = node

    cost = _expanded_costs(root, local_ids, kit, check_structure=True)[root]
    for count, limit, label in (
        (cost.path_tokens, _MAX_PATH_TOKENS, "path data"),
        (cost.point_pairs, _MAX_POINT_PAIRS, "points"),
        (cost.transforms, _MAX_TRANSFORMS, "transform functions"),
        (cost.filters, _MAX_FILTERS, "filtered instances"),
    ):
        if count > limit:
            raise UnsafeSvgError(f"SVG scene exceeds {label} limit")
    return root


def sanitize_fragment(fragment: str, *, kit: Mapping[str, ExpansionCost], max_bytes: int = 200_000) -> str:
    """Return safe, re-serialized SVG markup or raise UnsafeSvgError."""
    root = parse_fragment(fragment, kit=kit, max_bytes=max_bytes)
    svg = ET.tostring(root, encoding="unicode", short_empty_elements=False)
    return svg.removeprefix("<svg>").removesuffix("</svg>")
