"""SVG sanitising by allow-list. Files that do not parse are rejected, never repaired."""

import re
import xml.etree.ElementTree as ET  # noqa: S405 (used only to build output, never to parse)

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"

ALLOWED_ELEMENTS = frozenset({
    "svg", "g", "defs", "symbol", "use", "path", "rect", "circle", "ellipse", "line",
    "polyline", "polygon", "text", "tspan", "title", "desc", "linearGradient",
    "radialGradient", "stop", "clipPath", "mask",
})  # fmt: skip
TEXT_ELEMENTS = frozenset({"text", "tspan", "title", "desc"})

ALLOWED_ATTRIBUTES = frozenset({
    "id", "class", "x", "y", "cx", "cy", "r", "rx", "ry", "x1", "x2", "y1", "y2", "dx", "dy",
    "width", "height", "d", "points", "fill", "fill-opacity", "fill-rule", "stroke",
    "stroke-width", "stroke-linecap", "stroke-linejoin", "stroke-opacity", "stroke-dasharray",
    "stroke-dashoffset", "stroke-miterlimit", "opacity", "transform", "viewBox",
    "preserveAspectRatio", "offset", "stop-color", "stop-opacity", "gradientUnits",
    "gradientTransform", "fx", "fy", "clip-path", "clip-rule", "mask", "clipPathUnits",
    "maskUnits", "maskContentUnits", "font-family", "font-size", "font-weight", "font-style",
    "text-anchor", "dominant-baseline", "letter-spacing", "version", "role", "aria-label",
    "aria-hidden", "spreadMethod",
})  # fmt: skip

MAX_DEPTH = 64
MAX_ELEMENTS = 5000

_UNSAFE_VALUE = re.compile(r"expression|@import|javascript:|vbscript:|data:|behaviou?r", re.I)
_URL_FUNC = re.compile(r"url\(\s*(['\"]?)([^)]*)\)", re.I)


class SvgRejected(ValueError):
    pass


def _url_refs_ok(value: str) -> bool:
    """Every url(...) must point at a same-document #fragment."""
    for match in _URL_FUNC.finditer(value):
        if not match.group(2).strip().startswith("#"):
            return False
    return "url(" not in _URL_FUNC.sub("", value).lower()


def _value_ok(value: str) -> bool:
    if "\\" in value:  # CSS escapes could spell out url( or javascript: past the checks below
        return False
    return not _UNSAFE_VALUE.search(value) and _url_refs_ok(value)


def _local(tag: object) -> tuple[str, str] | None:
    if not isinstance(tag, str):
        return None
    if tag.startswith("{"):
        ns, _, name = tag[1:].partition("}")
        return ns, name
    return "", tag


def _clean(
    src: ET.Element, dst: ET.Element, depth: int = 0, budget: list[int] | None = None
) -> None:
    if budget is None:
        budget = [MAX_ELEMENTS]
    if depth > MAX_DEPTH:
        raise SvgRejected("SVG is nested too deeply")
    budget[0] -= 1
    if budget[0] < 0:
        raise SvgRejected("SVG has too many elements")
    for name, value in src.attrib.items():
        if name.startswith("{"):
            ns, _, local = name[1:].partition("}")
            if not (ns == XLINK_NS and local == "href"):
                continue
            if value.startswith("#") and is_use_element(src):
                dst.set(f"{{{XLINK_NS}}}href", value)
            continue
        if name == "href":
            if value.startswith("#") and is_use_element(src):
                dst.set("href", value)
            continue
        if name.lower().startswith("on") or name not in ALLOWED_ATTRIBUTES:
            continue
        if not _value_ok(value):
            continue
        dst.set(name, value)
    local = _local(src.tag)
    if local and local[1] in TEXT_ELEMENTS and src.text:
        dst.text = src.text
    for child in src:
        info = _local(child.tag)
        if info is None or info[0] != SVG_NS or info[1] not in ALLOWED_ELEMENTS:
            continue  # drops the element and everything inside it
        _clean(child, ET.SubElement(dst, child.tag), depth + 1, budget)
        if info[1] in TEXT_ELEMENTS and child.tail and child.tail.strip():
            sub = list(dst)[-1]
            sub.tail = child.tail


def is_use_element(el: ET.Element) -> bool:
    info = _local(el.tag)
    return bool(info) and info[1] == "use"


def sanitize_svg(data: bytes) -> bytes:
    try:
        root = SafeET.fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except (ET.ParseError, DefusedXmlException, ValueError, UnicodeError) as exc:
        raise SvgRejected("SVG could not be parsed safely") from exc
    info = _local(root.tag)
    if info != (SVG_NS, "svg"):
        raise SvgRejected("Root element is not an SVG element")
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    out_root = ET.Element(root.tag)
    _clean(root, out_root)
    return ET.tostring(out_root, encoding="utf-8", xml_declaration=True)
