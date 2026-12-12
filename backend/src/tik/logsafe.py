"""Logging that never carries report contents.

An exception's message names the cell that failed (a name, an account number, an amount), so no
log line may carry one: a traceback is rendered as the exception type and its frames
(file:line:function), chained exceptions as their types only, and an exception passed as a
format argument is replaced by its type. The query string of an access-log line is cut, since it
can carry a sign-in code. Installed for `tik serve` and the CLI (`configure_logging`), local and
hosted alike; the error log (`tik.errorlog`) keeps the masked detail the maintainer needs.
"""

from __future__ import annotations

import copy
import logging
import sys
import traceback
from pathlib import Path
from types import TracebackType

import tik

_ROOT = Path(tik.__file__).resolve().parent
_MAX_FRAMES = 40
_MAX_CHAIN = 8
_MARK = "_tik_logsafe"


def _type_name(exc: BaseException) -> str:
    cls = type(exc)
    return (
        cls.__qualname__ if cls.__module__ == "builtins" else f"{cls.__module__}.{cls.__qualname__}"
    )


def _where(filename: str) -> str:
    try:
        return Path(filename).resolve().relative_to(_ROOT).as_posix()
    except (ValueError, OSError):
        return "/".join(Path(filename).parts[-2:])  # a library: its package and file


def _frames(tb: TracebackType | None) -> list[str]:
    # `walk_tb` never reads source lines or locals.
    out = [
        f"  {_where(frame.f_code.co_filename)}:{lineno} in {frame.f_code.co_name}"
        for frame, lineno in traceback.walk_tb(tb)
    ]
    return out[-_MAX_FRAMES:]


def safe_exception_text(exc: BaseException) -> str:
    """The exception type and frames, then the types of what it was raised from or during."""
    lines = [_type_name(exc), *_frames(exc.__traceback__)]
    seen = {id(exc)}
    link: BaseException | None = exc
    for _ in range(_MAX_CHAIN):
        assert link is not None
        if link.__cause__ is not None:
            nxt, how = link.__cause__, "caused by"
        elif link.__context__ is not None and not link.__suppress_context__:
            nxt, how = link.__context__, "during handling of"
        else:
            break
        if id(nxt) in seen:
            break
        seen.add(id(nxt))
        lines.append(f"{how} {_type_name(nxt)}")
        link = nxt
    if isinstance(exc, BaseExceptionGroup):
        members = ", ".join(_type_name(m) for m in exc.exceptions[:_MAX_CHAIN])
        lines.append(f"group of {members}")
    return "\n".join(lines)


def _scrub_arg(arg: object, depth: int = 0) -> object:
    """An exception (alone or inside a list, tuple, set or dict) as its type name."""
    if isinstance(arg, BaseException):
        return _type_name(arg)
    if depth >= 3:
        return arg
    if isinstance(arg, dict):
        return {k: _scrub_arg(v, depth + 1) for k, v in arg.items()}
    if isinstance(arg, list | tuple | set | frozenset):
        return type(arg)(_scrub_arg(v, depth + 1) for v in arg)
    return arg


def _holds_exception(arg: object, depth: int = 0) -> bool:
    if isinstance(arg, BaseException):
        return True
    if depth >= 3:
        return False
    if isinstance(arg, dict):
        return any(_holds_exception(v, depth + 1) for v in arg.values())
    if isinstance(arg, list | tuple | set | frozenset):
        return any(_holds_exception(v, depth + 1) for v in arg)
    return False


class SafeFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        args = record.args
        if _holds_exception(record.msg) or (args is not None and _holds_exception(args)):
            record = copy.copy(record)
            record.msg = _scrub_arg(record.msg) if not isinstance(record.msg, str) else record.msg
            record.args = _scrub_arg(args) if args is not None else None  # type: ignore[assignment]
        return super().format(record)

    def formatException(self, ei: object) -> str:
        exc = ei[1] if isinstance(ei, tuple) and len(ei) == 3 else None
        if not isinstance(exc, BaseException):
            return "unknown exception"
        return safe_exception_text(exc)


class AccessQueryFilter(logging.Filter):
    """Uvicorn's access line is `client - "METHOD path?query HTTP/x" status`: cut the query."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            path = args[2]
            if "?" in path:
                record.args = (*args[:2], path.split("?", 1)[0] + "?…", *args[3:])
        return True


def _excepthook(kind: type[BaseException], exc: BaseException, tb: TracebackType | None) -> None:
    """An uncaught exception ends the process with its type and frames, never its message
    (Python's own hook prints it, and a hosted job's output goes to Cloud Logging)."""
    if issubclass(kind, KeyboardInterrupt):
        sys.__excepthook__(kind, exc, tb)
        return
    exc.__traceback__ = tb
    print("Traceback (messages left out):\n" + safe_exception_text(exc), file=sys.stderr)


def configure_logging() -> None:
    """Send every log line through `SafeFormatter` (once; calling again changes nothing)."""
    root = logging.getLogger()
    if not any(getattr(h, _MARK, False) for h in root.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(SafeFormatter("%(levelname)s: %(name)s: %(message)s"))
        setattr(handler, _MARK, True)
        root.addHandler(handler)
        if root.level == logging.NOTSET or root.level > logging.WARNING:
            root.setLevel(logging.WARNING)
    sys.excepthook = _excepthook
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.INFO)
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessQueryFilter) for f in access.filters):
        access.addFilter(AccessQueryFilter())
