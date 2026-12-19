"""The error log: failures worth fixing, recorded as masked, deduplicated rows (docs/plan/19).

Every capture goes through `record_error`, which writes in its own session and transaction (after
the request's own rollback) and never raises: a failed capture changes neither the user's answer
nor its status. Nothing here stores an exception's message, its args, a file name, an account
number or any value from a file: a row holds the exception's type and frames (`tik.diagnostics.
scrub`), where the parser was (`LocatedError.location`), a masked excerpt of the file around that
place and the size of a failed check as a band. See
docs/plan/19-feedback-and-error-log.md.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik import __version__, version
from tik.access import demo_ids
from tik.db.enums import ErrorKind, FeedbackStatus
from tik.db.models import ErrorLog
from tik.db.session import Database
from tik.diagnostics import (
    GridLocation,
    JsonLocation,
    Location,
    PdfLocation,
    XmlLocation,
    gap_band,
    mask_text,
    read_grid,
    read_json,
    read_pdf,
    read_xml,
    scrub,
)
from tik.feedback import FROM_DEMO
from tik.importers.base import LocatedError, ParseError, ReportFile
from tik.importers.detect import UnrecognizedFormatError, detect
from tik.importers.vocabulary import known_vocabulary
from tik.importers.workbook import WorkbookError
from tik.ingest.raw_store import RawStore, sha256_hex

log = logging.getLogger(__name__)

RETENTION_DAYS = 180  # closed errors are deleted after this; open ones are kept (decision 9)
STAGES = frozenset(
    {
        "detect", "read", "parse", "reread", "commit", "rebuild", "fetch", "price_file", "request",
        "render", "connector",
    }
)  # fmt: skip
# A capture waits this long for SQLite's write lock (the connection's own limit is longer), so a
# busy database delays the 500 answer by at most this and the capture is given up (old#215).
CAPTURE_BUSY_SECONDS = 0.5
CRASH_PATH_MAX = 400  # a screen crash's component path: the API's limit and what is kept
# The route templates a screen crash may name: the frontend's pages (`PAGES` in
# frontend/src/shell/nav.ts, which a test compares) and its fallback for any other location.
CRASH_ROUTES = frozenset(
    {
        "/",
        "/returns",
        "/allocation",
        "/real-estate",
        "/costs",
        "/transactions",
        "/data",
        "/settings",
        "/not-found",
    }
)
CRASH_OPEN_CAP = 50  # open screen-crash rows per user; past it a new one is dropped (old#257)
# Directories whose module names a parser (the file's name is in the code, never its contents).
_PARSER_DIRS = ("importers/", "marketdata/")
_NOT_A_PARSER = frozenset({"base", "detect", "workbook", "mapping", "vocabulary", "__init__"})
# A broker's own error code ("EAPI:Invalid key", "ibkr:1018", "http:503", "type:KeyError"): short,
# letters, digits and a few separators, never free text.
_CODE = re.compile(r"[A-Za-z][A-Za-z0-9]{0,19}(:[A-Za-z0-9 ._-]{1,60}){1,2}")
_MAX_CODES = 10
_SUFFIX = re.compile(r"\.[a-z0-9]{1,8}")

Target = Engine | Session | Database


def enabled() -> bool:
    """Whether errors are captured at all. The one check every capture goes through: Phase 12
    adds the user's off switch here."""
    return True


def _engine(target: Target) -> Engine:
    if isinstance(target, Database):
        return target.engine
    if isinstance(target, Session):
        bind = target.get_bind()
        assert isinstance(bind, Engine)
        return bind
    return target


def classify_import_failure(exc: BaseException) -> tuple[ErrorKind, str] | None:
    """The kind and stage of a file that tik couldn't detect, read or parse; None for any other
    exception (an expected refusal such as `AlreadyImportedError` is not one)."""
    if isinstance(exc, UnrecognizedFormatError):
        return ErrorKind.IMPORT_READ, "detect"
    if isinstance(exc, WorkbookError):
        return ErrorKind.IMPORT_READ, "read"
    if isinstance(exc, ParseError):
        return ErrorKind.IMPORT_PARSE, "parse"
    return None


def clean_codes(codes: object) -> list[str]:
    """Only error codes of the allowed shape, a few of them: anything else is dropped."""
    if not isinstance(codes, (list, tuple)):
        return []
    return [c for c in codes if isinstance(c, str) and _CODE.fullmatch(c)][:_MAX_CODES]


def _chain(exc: BaseException | None) -> list[BaseException]:
    out: list[BaseException] = []
    while exc is not None and exc not in out and len(out) < 8:
        out.append(exc)
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return out


def _frames(trace: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Every frame of the scrubbed tree, outermost exception first."""
    out: list[dict[str, Any]] = []
    node = trace
    while node is not None:
        out.extend(node.get("frames", []))
        node = node.get("cause") or node.get("context")
    return out


def _code(exc: BaseException, trace: dict[str, Any] | None) -> str:
    """The exception's class name, and the parser module the failure came from (from the frames,
    never from a message)."""
    name = type(exc).__name__
    for frame in reversed(_frames(trace)):
        file = str(frame.get("file", ""))
        if file.startswith(_PARSER_DIRS):
            module = Path(file).stem
            if module not in _NOT_A_PARSER:
                return f"{name}:{module}"[:100]
    return name[:100]


def _sniff(data: bytes, suffix: str) -> str:
    head = data[:512].lstrip(b"\xef\xbb\xbf \t\r\n")
    if data.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith(b"<"):
        return "xml"
    if suffix == ".json" or head[:1] in (b"{", b"["):
        return "json"
    return "grid"


def _excerpt(file: ReportFile, location: object) -> dict[str, Any]:
    """The masked excerpt of a file around where it failed, from the reader for its type."""
    vocabulary = known_vocabulary()
    kind = _sniff(file.data, file.suffix)
    out: dict[str, Any]
    if kind == "pdf":
        out = read_pdf(
            file.data, vocabulary, location if isinstance(location, PdfLocation) else None
        ).to_dict()
    elif kind == "xml":
        out = read_xml(
            file.data, vocabulary, location if isinstance(location, XmlLocation) else None
        ).to_dict()
    elif kind == "json":
        out = read_json(
            file.data, vocabulary, location if isinstance(location, JsonLocation) else None
        ).to_dict()
    else:
        suffix = file.suffix if file.suffix in (".xls", ".xlsx", ".xlsm", ".zip") else ".csv"
        out = read_grid(
            file.data, "file" + suffix, vocabulary,
            location if isinstance(location, GridLocation) else None,
        ).to_dict()  # fmt: skip
    return {"format": kind, "excerpt": out}


def _detected(file: ReportFile) -> str | None:
    try:
        return type(detect(file)).__name__
    except Exception:  # no parser: the shapes alone are logged
        return None


def _suffix(name: str) -> str:
    suffix = Path(name).suffix.lower()
    return suffix if _SUFFIX.fullmatch(suffix) else ""


def keep_file(store: RawStore, file: ReportFile) -> str:
    """Keep a file that failed to read in the raw store (decision 1) and return its hash, the
    error's `file_sha256`. Nothing treats a stored file without an import as history."""
    if file.data:
        store.put(file.data, _suffix(file.name))
    return sha256_hex(file.data)


def release_file(
    session: Session, store: RawStore, row: ErrorLog, *, forget: bool, sha: str | None = None
) -> bool:
    """Let go of an error's kept file: delete it unless another error still points at it (the
    same file sent by two users is one object). `forget` also clears the row's reference (the
    user declined); without it the hash stays, so `tik feedback file` can say what happened.
    `sha` names the file when the row no longer does. Returns whether an object was deleted.
    The caller commits."""
    sha = sha or row.file_sha256
    if not sha:
        return False
    if forget:
        row.file_sha256 = None
        session.flush()
    # Not atomic with another request recording the same file: if one lands between this check
    # and the delete, its file goes too. That errs toward deleting (the safe side for privacy; the
    # error row then reports the file as gone).
    shared = session.scalar(
        select(func.count(ErrorLog.id)).where(
            ErrorLog.file_sha256 == sha,
            ErrorLog.id != row.id,
            ErrorLog.status == FeedbackStatus.OPEN,
        )
    )
    if shared:
        return False
    gone = False
    for key in store.list():
        if key.startswith(sha):
            store.delete(key)
            gone = True
    return gone


LOGGED = "_tik_logged"  # set on an exception already recorded, so the 500 handler skips it


def mark_logged(exc: BaseException) -> None:
    setattr(exc, LOGGED, True)


def was_logged(exc: BaseException) -> bool:
    return bool(getattr(exc, LOGGED, False))


def _masked_place(location: Location | None) -> dict[str, Any] | None:
    """Where a parser was, with every name in it masked: a zip member, a sheet or a JSON key can
    carry a person's name or an account number. Positions (rows, pages, indexes) are kept."""
    if location is None:
        return None
    place = location.to_dict()
    vocabulary = known_vocabulary()
    for key in ("member", "sheet"):
        if isinstance(place.get(key), str):
            place[key] = mask_text(place[key], vocabulary)
    if isinstance(place.get("path"), list) and isinstance(location, JsonLocation):
        place["path"] = [
            mask_text(p, vocabulary) if isinstance(p, str) else p for p in place["path"]
        ]
    return place


def _fingerprint(parts: list[Any]) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def purge_closed(session: Session, now: datetime | None = None) -> int:
    """Delete errors closed more than `RETENTION_DAYS` ago; open ones stay. Returns the count."""
    cutoff = (now or datetime.now(UTC)) - timedelta(days=RETENTION_DAYS)
    done = session.execute(
        delete(ErrorLog).where(ErrorLog.status != FeedbackStatus.OPEN, ErrorLog.closed_at < cutoff)
    )
    return int(done.rowcount or 0)  # type: ignore[attr-defined]


def _id_of(engine: Engine, fingerprint: str) -> int | None:
    with Session(engine) as session:
        return session.scalar(select(ErrorLog.id).where(ErrorLog.fingerprint == fingerprint))


def _write(
    engine: Engine, fields: dict[str, Any], fingerprint: str, now: datetime, cap: int | None
) -> None:
    if engine.dialect.name != "sqlite":
        with Session(engine) as session:
            _write_rows(session, fields, fingerprint, now, cap)
        return
    # One connection for the whole capture (a Session returns its connection to the pool at each
    # commit or rollback, and the next one could be another): the short timeout is set on it, the
    # retry and the commit stay on it, and its own timeout comes back whatever happens.
    with engine.connect() as conn:
        previous = int(conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one())
        conn.exec_driver_sql(f"PRAGMA busy_timeout = {int(CAPTURE_BUSY_SECONDS * 1000)}")
        conn.commit()  # no transaction of its own: the session below begins and ends its own
        try:
            with Session(bind=conn) as session:
                _write_rows(session, fields, fingerprint, now, cap)
        finally:
            conn.rollback()
            conn.exec_driver_sql(f"PRAGMA busy_timeout = {previous}")
            conn.commit()


def _open_rows(session: Session, kind: ErrorKind, user_id: int | None) -> int:
    return (
        session.scalar(
            select(func.count(ErrorLog.id)).where(
                ErrorLog.kind == kind,
                ErrorLog.user_id == user_id,
                ErrorLog.status == FeedbackStatus.OPEN,
            )
        )
        or 0
    )


def _write_rows(
    session: Session, fields: dict[str, Any], fingerprint: str, now: datetime, cap: int | None
) -> None:
    """Count a known fingerprint, or add it. With `cap`, a new fingerprint is dropped once its
    user has that many open rows of its kind (a known one is still counted)."""
    if fields["portfolio_id"] in demo_ids(session):
        # The link to the portfolio goes with the demo's next build, so the row says it itself.
        fields = fields | {"context": {**(fields["context"] or {}), FROM_DEMO: True}}
    for attempt in (1, 2):
        # Counting is one UPDATE (never read-modify-write), and it reopens a closed row:
        # the problem came back.
        counted = session.execute(
            update(ErrorLog)
            .where(ErrorLog.fingerprint == fingerprint)
            .values(
                count=ErrorLog.count + 1,
                last_seen_at=now,
                app_version=fields["app_version"],
                status=FeedbackStatus.OPEN,
                pr=None,
                reason=None,
                closed_at=None,
            )
        )
        if counted.rowcount:  # type: ignore[attr-defined]
            break
        if cap is not None and _open_rows(session, fields["kind"], fields["user_id"]) >= cap:
            log.debug("dropped a new %s past the cap of %d open rows", fields["kind"], cap)
            session.rollback()
            return
        session.add(
            ErrorLog(
                first_seen_at=now, last_seen_at=now, count=1, fingerprint=fingerprint, **fields
            )
        )
        try:
            session.flush()
        except IntegrityError:  # another request recorded it first: count it instead
            session.rollback()
            if attempt == 2:
                raise
            continue
        break
    purge_closed(session, now)
    session.commit()


def record_error(
    target: Target,
    *,
    kind: ErrorKind,
    stage: str,
    exc: BaseException | None = None,
    code: str | None = None,
    route: str | None = None,
    user_id: int | None = None,
    portfolio_id: int | None = None,
    file: ReportFile | None = None,
    store: RawStore | None = None,
    institution: str | None = None,
    report_kind: str | None = None,
    codes: object = None,
    path: str | None = None,
    cap: int | None = None,
) -> int | None:
    """Record one failure; never raises, never stores a message or a value. Returns the row's id
    (None when nothing was written).

    `file` (with `store`, which keeps it) is the file that failed: its masked excerpt goes into
    `context`, around the failing place when the exception has one. `codes` are a broker's error
    codes (Kraken's, never its message text). `route` is the route template, never the path.
    `path` is a screen crash's component path (the names of its error boundaries, outside in),
    kept in `context` and part of the fingerprint. `cap` bounds the open rows of this kind one
    user can create: past it a new fingerprint is dropped quietly, a known one still counted."""
    try:
        if not enabled():
            return None
        assert stage in STAGES
        trace = scrub(exc) if exc is not None else None
        parse_error = next((e for e in _chain(exc) if isinstance(e, LocatedError)), None)
        location = parse_error.location if parse_error is not None else None
        context: dict[str, Any] = {}
        file_sha256: str | None = None
        if file is not None:
            file_sha256 = keep_file(store, file) if store is not None else sha256_hex(file.data)
            context.update(_excerpt(file, location))
            parser = _detected(file)
            if parser is not None:
                context["parser"] = parser
        if parse_error is not None and parse_error.gap is not None:
            context["gap"] = gap_band(parse_error.gap.amount, parse_error.gap.currency)
        if institution:
            context["institution"] = institution
        if report_kind:
            context["report_kind"] = report_kind
        kept = clean_codes(codes)
        if kept:
            context["codes"] = kept
        if path:
            context["path"] = path[:CRASH_PATH_MAX]
        raw_place = location.to_dict() if location is not None else None  # hashed only
        place = _masked_place(location)
        code = code or (_code(exc, trace) if exc is not None else None)
        fingerprint = _fingerprint(
            [
                kind.value,
                code,
                stage,
                raw_place,
                _frames(trace),
                user_id,
                portfolio_id,
                file_sha256,
                kept or None,
                *([route, path] if path else []),
            ]
        )
        fields: dict[str, Any] = {
            "kind": kind,
            "code": code,
            "stage": stage,
            "location": place,
            "context": context or None,
            "trace": [trace] if trace is not None else None,
            "route": route[:200] if route else None,
            "app_version": version.commit() or __version__,
            "user_id": user_id,
            "portfolio_id": portfolio_id,
            "file_sha256": file_sha256,
        }
        _write(_engine(target), fields, fingerprint, datetime.now(UTC), cap)
        return _id_of(_engine(target), fingerprint)
    except Exception as failure:  # the user's answer never depends on this
        log.warning("couldn't record an error (%s)", type(failure).__name__)
        return None
