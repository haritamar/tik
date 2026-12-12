"""A masked excerpt of an XML report (IBKR Flex): tag and attribute names kept when they are
vocabulary, attribute values and text always masked. Without a location, only the root and a
count of its descendants by tag; with one, the path to the failing element and the element with
its parent and the siblings around it. Never raises."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from dataclasses import asdict, dataclass, field
from typing import Any
from xml.etree import ElementTree as ET

from defusedxml import ElementTree as DET

from tik.diagnostics.location import XmlLocation
from tik.diagnostics.mask import mask_text

_AROUND = 2
_MAX_ATTRS = 60
_MAX_TAGS = 100


@dataclass
class XmlNode:
    tag: str
    attributes: dict[str, str] = field(default_factory=dict)
    text: str = ""
    children: int = 0
    index: int | None = None
    failing: bool = False


@dataclass
class XmlExcerpt:
    root: str = ""
    tags: dict[str, int] = field(default_factory=dict)
    path: list[str] = field(default_factory=list)
    parent: XmlNode | None = None
    nodes: list[XmlNode] = field(default_factory=list)
    failed: str | None = None
    reader: str = "xml"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _name(name: str, vocab: Collection[str]) -> str:
    return mask_text(name.rsplit("}", 1)[-1], vocab)


def _node(el: ET.Element, vocab: Collection[str], index: int | None = None) -> XmlNode:
    attrs: dict[str, str] = {}
    for key, value in list(el.attrib.items())[:_MAX_ATTRS]:
        masked = _name(key, vocab)
        while masked in attrs:  # two masked names can coincide
            masked += "·"
        attrs[masked] = mask_text(value, vocab)
    return XmlNode(
        _name(el.tag, vocab), attrs, mask_text((el.text or "").strip(), vocab), len(el), index
    )


def read_xml(
    data: bytes, vocabulary: Collection[str], location: XmlLocation | None = None
) -> XmlExcerpt:
    out = XmlExcerpt()
    try:
        root = DET.fromstring(data, forbid_dtd=True)
        out.root = _name(root.tag, vocabulary)
        counts = Counter(_name(el.tag, vocabulary) for el in root.iter())
        out.tags = dict(counts.most_common(_MAX_TAGS))
        if location is None:
            return out
        chain = [root]
        for i in location.path:
            chain.append(chain[-1][i])
        out.path = [_name(el.tag, vocabulary) for el in chain]
        if len(chain) == 1:
            out.nodes = [_node(root, vocabulary)]
            out.nodes[0].failing = True
            return out
        parent, target = chain[-2], location.path[-1]
        out.parent = _node(parent, vocabulary)
        for i in range(max(0, target - _AROUND), min(len(parent), target + _AROUND + 1)):
            node = _node(parent[i], vocabulary, i)
            node.failing = i == target
            out.nodes.append(node)
    except Exception as e:
        out.failed = type(e).__name__
    return out
