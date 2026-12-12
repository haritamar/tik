"""An exception reduced to what is safe to keep: type names and where the frames are.

Never a message, args, notes, source lines or local values: messages name the cell that failed.
"""

from __future__ import annotations

from pathlib import Path
from types import TracebackType
from typing import Any

import tik

_ROOT = Path(tik.__file__).resolve().parent
_MAX_DEPTH = 8
_MAX_FRAMES = 40
_MAX_MEMBERS = 10
_MAX_NODES = 200


def _type_name(exc: BaseException) -> str:
    cls = type(exc)
    return (
        cls.__qualname__ if cls.__module__ == "builtins" else f"{cls.__module__}.{cls.__qualname__}"
    )


def _frames(tb: TracebackType | None) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    while tb is not None:
        code = tb.tb_frame.f_code
        try:
            file = Path(code.co_filename).resolve().relative_to(_ROOT).as_posix()
        except (ValueError, OSError):
            file = "<external>"
        frames.append({"file": file, "function": code.co_name, "line": tb.tb_lineno})
        tb = tb.tb_next
    return frames[-_MAX_FRAMES:]


class _Walk:
    """One `scrub` call: the budget of exceptions shown, and where each has been seen."""

    def __init__(self) -> None:
        self.budget = _MAX_NODES
        self.active: set[int] = set()
        self.done: set[int] = set()


def scrub(exc: BaseException) -> dict[str, Any]:
    return _scrub(exc, _Walk(), 0)


def _scrub(exc: BaseException, walk: _Walk, depth: int) -> dict[str, Any]:
    name = _type_name(exc)
    if id(exc) in walk.active:
        return {"type": name, "cycle": True}
    if id(exc) in walk.done:
        return {"type": name, "repeat": True}  # shown elsewhere in this tree
    if depth >= _MAX_DEPTH or walk.budget <= 0:
        return {"type": name, "truncated": True}
    walk.budget -= 1
    walk.active.add(id(exc))
    out: dict[str, Any] = {"type": name, "frames": _frames(exc.__traceback__)}
    if exc.__cause__ is not None:
        out["cause"] = _scrub(exc.__cause__, walk, depth + 1)
    elif exc.__context__ is not None and not exc.__suppress_context__:
        out["context"] = _scrub(exc.__context__, walk, depth + 1)
    if isinstance(exc, BaseExceptionGroup):
        out["members"] = [_scrub(m, walk, depth + 1) for m in exc.exceptions[:_MAX_MEMBERS]]
    walk.active.discard(id(exc))
    walk.done.add(id(exc))
    return out
