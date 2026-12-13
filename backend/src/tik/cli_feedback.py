"""`tik feedback`: the side of whoever runs tik. Lists and shows feedback and logged
errors (only what is stored: users and portfolios by id, never a name or an email), changes
their status, groups them, and finds the file a failed upload left in the raw store."""

from __future__ import annotations

import argparse
import json
import re
import secrets
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from tik.config import get_settings
from tik.db.enums import FeedbackStatus
from tik.db.models import ErrorLog, Feedback, User
from tik.feedback import FROM_DEMO

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

Item = Feedback | ErrorLog
_ID = re.compile(r"([FEfe])(\d+)")


class BadId(ValueError):
    pass


def parse_id(text: str) -> tuple[str, int]:
    """`F12` or `E7` (any case) as ("F", 12)."""
    m = _ID.fullmatch(text.strip())
    if m is None or int(m.group(2)) < 1:
        raise BadId(f"{text!r} is not an item id (F<number> for feedback, E<number> for an error)")
    return m.group(1).upper(), int(m.group(2))


def label(item: Item) -> str:
    return f"{'F' if isinstance(item, Feedback) else 'E'}{item.id}"


def find_item(session: Session, text: str) -> Item | None:
    letter, number = parse_id(text)
    model: type[Feedback] | type[ErrorLog] = Feedback if letter == "F" else ErrorLog
    item: Item | None = session.get(model, number)  # type: ignore[assignment]
    return item


def _find_all(session: Session, ids: Sequence[str]) -> list[Item] | None:
    """Every item named, or None (after saying which is missing or malformed)."""
    found: list[Item] = []
    for text in ids:
        try:
            item = find_item(session, text)
        except BadId as e:
            print(e)
            return None
        if item is None:
            print(f"no item {text.upper()}")
            return None
        found.append(item)
    return found


def _day(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%d")


def _ref(prefix: str, value: int | None) -> str:
    return f"{prefix}{value}" if value is not None else f"{prefix}-"


def _from_demo(item: Item) -> bool:
    """Whether it was sent from the demo (tik/demo), whose data is invented."""
    noted = item.params if isinstance(item, Feedback) else item.context
    return FROM_DEMO in (noted or {})


def _line(item: Item) -> str:
    status = item.status.value
    group = " demo" if _from_demo(item) else ""
    group += f" group={item.link_group}" if item.link_group else ""
    if isinstance(item, Feedback):
        role = (item.element or {}).get("role") or "-"
        return (
            f"F{item.id}  {status:<8} {_day(item.created_at)}  feedback/{role}  "
            f"route={item.route or '-'}  {_ref('user=', item.user_id)} "
            f"{_ref('portfolio=', item.portfolio_id)}{group}"
        )
    return (
        f"E{item.id}  {status:<8} {_day(item.last_seen_at)}  error/{item.kind.value}  "
        f"route={item.route or '-'}  x{item.count}  code={item.code or '-'}  "
        f"{_ref('user=', item.user_id)} {_ref('portfolio=', item.portfolio_id)}{group}"
    )


def _fields(item: Item) -> list[tuple[str, Any]]:
    if isinstance(item, Feedback):
        return [
            ("id", f"F{item.id}"),
            ("status", item.status.value),
            ("created_at", item.created_at.isoformat()),
            ("user", item.user_id),
            ("portfolio", item.portfolio_id),
            ("note", item.note),
            ("element", item.element),
            ("route", item.route),
            ("params", item.params),
            ("language", item.language.value if item.language else None),
            ("theme", item.theme),
            ("viewport", f"{item.viewport_w}x{item.viewport_h}" if item.viewport_w else None),
            ("pointer", item.pointer),
            ("app_version", item.app_version),
            ("server_version", item.server_version),
            ("pr", item.pr),
            ("reason", item.reason),
            ("closed_at", item.closed_at.isoformat() if item.closed_at else None),
            ("link_group", item.link_group),
        ]
    return [
        ("id", f"E{item.id}"),
        ("status", item.status.value),
        ("first_seen_at", item.first_seen_at.isoformat()),
        ("last_seen_at", item.last_seen_at.isoformat()),
        ("count", item.count),
        ("fingerprint", item.fingerprint),
        ("kind", item.kind.value),
        ("code", item.code),
        ("stage", item.stage),
        ("location", item.location),
        ("context", item.context),
        ("trace", item.trace),
        ("route", item.route),
        ("app_version", item.app_version),
        ("user", item.user_id),
        ("portfolio", item.portfolio_id),
        ("file_sha256", item.file_sha256),
        ("pr", item.pr),
        ("reason", item.reason),
        ("closed_at", item.closed_at.isoformat() if item.closed_at else None),
        ("link_group", item.link_group),
    ]


def _open(write: bool, action: str = "change feedback") -> Any:
    """The database as it is, never migrated here: None (after saying why) when it doesn't
    exist, its schema isn't at head, or a write is wanted and another machine holds the lock."""
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    from tik.db.migrate import alembic_config
    from tik.db.session import open_database, sqlite_path

    settings = get_settings()
    path = sqlite_path(settings.db_url)
    if path is not None and not path.is_file():
        print("no database found here; check the data directory (TIK_DATA_DIR)")
        return None
    db = open_database(settings)
    with db.engine.connect() as conn:
        current = MigrationContext.configure(conn).get_current_revision()
    head = ScriptDirectory.from_config(alembic_config(settings.db_url)).get_current_head()
    if current != head:
        db.close()
        print("the database schema is not up to date; run tik migrate first")
        return None
    if write and db.read_only:
        db.close()
        print(f"the data directory is locked by another machine; can't {action}")
        return None
    return db


# Direction marks (LRM, RLM, ALM) only steer how mixed Hebrew and English text reads; unlike the
# embeddings, overrides and isolates they can't reorder what follows the note, so they are kept.
_DIRECTION_MARKS = "\u200e\u200f\u061c"


def _safe(text: str) -> str:
    """The text with control characters (terminal escapes) shown as escapes, tab and direction
    marks kept, and each newline followed by an indent, so a note's line can't pass for a field."""
    return "".join(
        "\n    "
        if c == "\n"
        else c
        if c == "\t" or c in _DIRECTION_MARKS or c.isprintable()
        else c.encode("unicode_escape").decode("ascii")
        for c in text
    )


def cmd_list(args: argparse.Namespace) -> int:
    db = _open(False)
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            items: list[Item] = []
            if args.kind in (None, "feedback"):
                items += session.scalars(select(Feedback).order_by(Feedback.id))
            if args.kind in (None, "error"):
                items += session.scalars(select(ErrorLog).order_by(ErrorLog.id))
            if not args.all:
                wanted = FeedbackStatus(args.status) if args.status else FeedbackStatus.OPEN
                items = [i for i in items if i.status == wanted]
            elif args.status:
                items = [i for i in items if i.status.value == args.status]
            if not items:
                print("nothing to show")
            for item in items:
                print(_line(item))
    finally:
        db.close()
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    db = _open(False)
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            found = _find_all(session, args.ids)
            if found is None:
                return 1
            for n, item in enumerate(found):
                if n:
                    print()
                for name, value in _fields(item):
                    if value is None:
                        continue
                    text = (
                        value
                        if isinstance(value, str | int)
                        else json.dumps(value, ensure_ascii=False, sort_keys=True)
                    )
                    print(f"{name}: {_safe(str(text))}")
    finally:
        db.close()
    return 0


def _change(
    args: argparse.Namespace, describe: str, apply: Any, *, needs: str = "change feedback"
) -> int:
    from tik.cli import _agree

    db = _open(True, needs)
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            found = _find_all(session, args.ids)
            if found is None:
                return 1
            names = ", ".join(label(i) for i in found)
            print(f"{describe}: {names}")
            if not args.yes and not _agree("go ahead? [y/N] "):
                print("nothing changed")
                return 1
            for item in found:
                apply(item)
            session.commit()
            _release_kept_files(session, found, args)
            print(f"changed {len(found)} item(s)")
    finally:
        db.close()
    return 0


def _release_kept_files(session: Any, items: Sequence[Item], args: argparse.Namespace) -> None:
    """Hosted, a file tik couldn't read is deleted when its error is settled (it would go at
    30 days anyway). Locally it stays for good. Only for `done` and `wontfix`."""
    if args.feedback_command not in ("done", "wontfix"):
        return
    settings = get_settings()
    if not settings.raw_bucket:
        return
    from tik.errorlog import release_file
    from tik.ingest.raw_store import unreadable_store

    store = unreadable_store(settings)
    gone = 0
    for item in items:
        if not isinstance(item, ErrorLog):
            continue
        try:
            gone += release_file(session, store, item, forget=False)
        except Exception as e:  # the item is already settled; the bucket rule still deletes it
            print(f"couldn't delete the kept file of {label(item)} ({type(e).__name__})")
    if gone:
        print(f"deleted {gone} kept file(s)")


def _close(item: Item, status: FeedbackStatus, *, pr: int | None, reason: str | None) -> None:
    item.status = status
    item.pr = pr
    item.reason = reason
    item.closed_at = datetime.now(UTC)


def cmd_done(args: argparse.Namespace) -> int:
    if args.pr < 1:
        print("--pr must be a pull request number")
        return 2
    return _change(
        args,
        f"mark as done by PR #{args.pr}",
        lambda i: _close(i, FeedbackStatus.DONE, pr=args.pr, reason=None),
    )


def cmd_wontfix(args: argparse.Namespace) -> int:
    reason = args.reason.strip()
    if not reason:
        print("--reason must say why (the user sees it)")
        return 2
    return _change(
        args,
        "mark as won't fix",
        lambda i: _close(i, FeedbackStatus.WONT_FIX, pr=None, reason=reason),
    )


def _reopen(item: Item) -> None:
    item.status = FeedbackStatus.OPEN
    item.pr = None
    item.reason = None
    item.closed_at = None


def cmd_reopen(args: argparse.Namespace) -> int:
    return _change(args, "reopen", _reopen)


def cmd_link(args: argparse.Namespace) -> int:
    from tik.cli import _agree

    db = _open(True, "link feedback")
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            if args.unlink:
                found = _find_all(session, args.ids)
                if found is None:
                    return 1
                print(f"take out of their group: {', '.join(label(i) for i in found)}")
                if not args.yes and not _agree("go ahead? [y/N] "):
                    print("nothing changed")
                    return 1
                for item in found:
                    item.link_group = None
                session.commit()
                return 0
            found = _find_all(session, args.ids)
            if found is None:
                return 1
            found = list({label(i): i for i in found}.values())  # F1 F1 is one item
            if len(found) < 2:
                print("name at least two different items to link")
                return 2
            groups = sorted({i.link_group for i in found if i.link_group})
            group = groups[0] if groups else f"g{secrets.token_hex(4)}"
            # Every member of a group being merged moves with it.
            members: list[Item] = list(found)
            for other in groups:
                members += session.scalars(select(Feedback).where(Feedback.link_group == other))
                members += session.scalars(select(ErrorLog).where(ErrorLog.link_group == other))
            print(f"link {', '.join(label(i) for i in found)} in group {group}")
            if not args.yes and not _agree("go ahead? [y/N] "):
                print("nothing changed")
                return 1
            for item in members:
                item.link_group = group
            session.commit()
    finally:
        db.close()
    return 0


def cmd_file(args: argparse.Namespace) -> int:
    from tik.ingest.raw_store import raw_store, unreadable_store

    db = _open(False)
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            try:
                letter, _ = parse_id(args.id)
            except BadId as e:
                print(e)
                return 1
            if letter != "E":
                print("only an error can have a kept file (E<number>)")
                return 1
            item = find_item(session, args.id)
            if item is None:
                print(f"no item {args.id.upper()}")
                return 1
            assert isinstance(item, ErrorLog)
            others = session.scalar(select(User.id).where(User.is_local.is_(False)).limit(1))
            if others is not None:
                print(
                    "other users exist: looking at a user's file needs their recorded consent, "
                    "which comes in Phase 12; refusing"
                )
                return 1
            settings = get_settings()
            hosted = bool(settings.raw_bucket)
            if not item.file_sha256:
                print(
                    f"{label(item)} has no file"
                    + (" (the user declined to keep it, or it wasn't kept)" if hosted else "")
                )
                return 1
            store = unreadable_store(settings) if hosted else raw_store(settings)
            keys = [k for k in store.list() if k.startswith(item.file_sha256)]
            if not keys:
                print(
                    f"{label(item)} has no kept file"
                    + (" (it expired after 30 days, or its error was settled)" if hosted else "")
                )
                return 1
            print(store.where(keys[0]))
    finally:
        db.close()
    return 0


def register(sub: Any) -> None:
    """Add `tik feedback ...` to the main parser's subcommands."""
    top = sub.add_parser("feedback", help="list and settle feedback and logged errors")
    actions = top.add_subparsers(dest="feedback_command", required=True)

    p = actions.add_parser("list", help="one line per item (open ones unless told otherwise)")
    p.add_argument("--all", action="store_true", help="every status")
    p.add_argument("--status", choices=[s.value for s in FeedbackStatus])
    p.add_argument("--kind", choices=["feedback", "error"])
    p.set_defaults(func=cmd_list)

    p = actions.add_parser("show", help="every stored field of an item (F12, E7)")
    p.add_argument("ids", nargs="+", metavar="ID")
    p.set_defaults(func=cmd_show)

    p = actions.add_parser("done", help="mark items fixed by a pull request")
    p.add_argument("ids", nargs="+", metavar="ID")
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("-y", "--yes", action="store_true", help="don't ask first")
    p.set_defaults(func=cmd_done)

    p = actions.add_parser("wontfix", help="mark items won't fix, with the reply the user sees")
    p.add_argument("ids", nargs="+", metavar="ID")
    p.add_argument("--reason", required=True)
    p.add_argument("-y", "--yes", action="store_true", help="don't ask first")
    p.set_defaults(func=cmd_wontfix)

    p = actions.add_parser("reopen", help="open closed items again")
    p.add_argument("ids", nargs="+", metavar="ID")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask first")
    p.set_defaults(func=cmd_reopen)

    p = actions.add_parser("link", help="put items (feedback and errors) in one group")
    p.add_argument("ids", nargs="+", metavar="ID")
    p.add_argument("--unlink", action="store_true", help="take the items out of their group")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask first")
    p.set_defaults(func=cmd_link)

    p = actions.add_parser("file", help="the raw store path of an error's kept file")
    p.add_argument("id", metavar="ID")
    p.set_defaults(func=cmd_file)
