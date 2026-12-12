"""A masked excerpt of a JSON answer (Kraken's API): keys kept when they are vocabulary, values
always masked (numbers to their shape, strings by `mask_text`). Without a location, the top two
levels only, values reduced to their type; with one, the subtree at the path. Never raises."""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any

from tik.diagnostics.location import JsonLocation
from tik.diagnostics.mask import mask_text

_MAX_ITEMS = 20
_SUBTREE_DEPTH = 4
_OVERVIEW_DEPTH = 2


@dataclass
class JsonExcerpt:
    path: list[str] = field(default_factory=list)
    value: Any = None
    failed: str | None = None
    reader: str = "json"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _type(value: object) -> str:
    return (
        "null"
        if value is None
        else "bool"
        if isinstance(value, bool)
        else "number"
        if isinstance(value, int | Decimal)
        else "string"
        if isinstance(value, str)
        else "list"
        if isinstance(value, list)
        else "object"
    )


def _render(value: object, vocab: Collection[str], depth: int, overview: bool) -> Any:
    if isinstance(value, dict):
        if depth <= 0:
            return {"type": "object", "size": len(value)}
        return {
            "object": [
                {"key": mask_text(str(k), vocab), "value": _render(v, vocab, depth - 1, overview)}
                for k, v in list(value.items())[:_MAX_ITEMS]
            ],
            "size": len(value),
        }
    if isinstance(value, list):
        if depth <= 0:
            return {"type": "list", "size": len(value)}
        return {
            "list": [_render(v, vocab, depth - 1, overview) for v in value[:_MAX_ITEMS]],
            "size": len(value),
        }
    if overview:
        return {"type": _type(value)}
    if isinstance(value, bool) or value is None:
        return {"type": _type(value), "value": value}
    return mask_text(format(value, "f") if isinstance(value, Decimal) else str(value), vocab)


def read_json(
    data: bytes, vocabulary: Collection[str], location: JsonLocation | None = None
) -> JsonExcerpt:
    out = JsonExcerpt()
    try:
        node: Any = json.loads(data, parse_float=Decimal)
        if location is None:
            out.value = _render(node, vocabulary, _OVERVIEW_DEPTH, True)
            return out
        for step in location.path:
            node = node[step]
            out.path.append(mask_text(str(step), vocabulary) if isinstance(step, str) else "[]")
        out.value = _render(node, vocabulary, _SUBTREE_DEPTH, False)
    except Exception as e:
        out.failed = type(e).__name__
    return out
