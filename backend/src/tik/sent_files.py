"""Original files that a person's assistant sends (docs/plan/21-connector-for-ai-assistants.md, "An
original file"). A tool gives an address that takes one file, once, for a few minutes, for one
portfolio (`connector_files`, by the address's SHA-256). A report sent there is queued like one a
person adds on Data, and its import says where it stands; a price file or a list of homes sold,
which make no import, wait on their own row until a manager saves or discards them.

The addresses given and the files that wait are limited together, apart from the batches of rows,
so that neither keeps the other out. Nothing here approves anything."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, delete, exists, func, or_, select, update
from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.enums import ImportStatus, SentKind, SentStatus
from tik.db.models import ConnectorFile, Import
from tik.ingest.raw_store import RawStore, sha256_hex
from tik.marketdata.maya import RAW_SUFFIX

LASTS = timedelta(minutes=10)  # an address, from when it is given
MOST = 50  # that wait in a portfolio, with the addresses given
STALE_AFTER = timedelta(days=30)  # as a batch: the person has no file to add again
FORGET_AFTER = timedelta(days=1)  # an address nobody used
MOST_BYTES = 50 * 1024 * 1024  # as an upload
# In the raw store: a price file's as a person's, by which it is committed, and one of its own for
# a list of sales, which is deleted again, so that no other kind of file has the same key.
SUFFIXES = {SentKind.PRICES: RAW_SUFFIX, SentKind.SALES: ".sales"}

# A failed file counts too: it is on Data until someone dismisses it.
ON_DATA = (ImportStatus.QUEUED, ImportStatus.PROCESSING, ImportStatus.STAGED, ImportStatus.FAILED)


def most_bytes(settings: Settings) -> int:
    """The largest file an address takes: Data's limit, or what one request may hold on a server
    (Data sends a larger one through the bucket, which an assistant's tools may not reach)."""
    return min(MOST_BYTES, settings.direct_upload_max_bytes or MOST_BYTES)


def file_id(sent: ConnectorFile) -> str:
    return f"file-{sent.id}"


def _digest(secret: str) -> str:
    return sha256_hex(secret.encode("utf-8", "replace"))


def _takes_a_place(now: datetime) -> ColumnElement[bool]:
    return or_(
        and_(ConnectorFile.status == SentStatus.ADDRESS, ConnectorFile.until > now),
        and_(ConnectorFile.status == SentStatus.WAITING, ConnectorFile.kind != SentKind.REPORT),
        and_(
            ConnectorFile.status == SentStatus.WAITING,
            exists().where(Import.id == ConnectorFile.import_id, Import.status.in_(ON_DATA)),
        ),
    )


def is_full(session: Session, portfolio_id: int, now: datetime) -> bool:
    count = session.scalar(
        select(func.count())
        .select_from(ConnectorFile)
        .where(ConnectorFile.portfolio_id == portfolio_id, _takes_a_place(now))
    )
    return (count or 0) >= MOST


def give_address(
    session: Session, *, portfolio_id: int, user_id: int, connection_id: int,
    assistant: str | None, file_name: str, now: datetime,
) -> tuple[ConnectorFile, str]:  # fmt: skip
    """A place for one file, and the secret its address ends with. The caller holds the portfolio,
    has looked whether it is full, and commits."""
    session.execute(
        delete(ConnectorFile).where(
            ConnectorFile.portfolio_id == portfolio_id,
            ConnectorFile.status == SentStatus.ADDRESS,
            ConnectorFile.until < now - FORGET_AFTER,
        )
    )
    secret = secrets.token_urlsafe(32)
    sent = ConnectorFile(
        key_hash=_digest(secret), portfolio_id=portfolio_id, user_id=user_id,
        connection_id=connection_id, assistant=assistant, file_name=file_name, created_at=now,
        until=now + LASTS,
    )  # fmt: skip
    session.add(sent)
    session.flush()
    return sent, secret


def at_address(session: Session, secret: str, now: datetime) -> ConnectorFile | None:
    """The place an address is for, while a file may still be sent there."""
    return session.scalar(
        select(ConnectorFile).where(
            ConnectorFile.key_hash == _digest(secret),
            ConnectorFile.used_at.is_(None),
            ConnectorFile.until > now,
        )
    )


def use(session: Session, sent: ConnectorFile, now: datetime) -> bool:
    """Use the address up, before its file is read: of two requests at once one gets it. It keeps
    its place while the file is on its way."""
    taken = session.execute(
        update(ConnectorFile)
        .where(
            ConnectorFile.id == sent.id,
            ConnectorFile.used_at.is_(None),
            ConnectorFile.until > now,
        )
        .values(used_at=now, until=now + LASTS)
        .execution_options(synchronize_session="fetch")
    )
    return bool(taken.rowcount == 1)  # type: ignore[attr-defined]


def refuse(sent: ConnectorFile, now: datetime) -> None:
    sent.status, sent.settled_at = SentStatus.REFUSED, now


def give_back(sent: ConnectorFile, now: datetime) -> None:
    """End a used address now, by its time: tik never looked at its file, so it isn't one that tik
    refused, and `list_prepared` doesn't list it."""
    sent.until = now


def waits_here(session: Session, portfolio_id: int) -> list[ConnectorFile]:
    """The portfolio's price files and lists of sales that wait, newest first."""
    return list(
        session.scalars(
            select(ConnectorFile)
            .where(
                ConnectorFile.portfolio_id == portfolio_id,
                ConnectorFile.status == SentStatus.WAITING,
                ConnectorFile.kind != SentKind.REPORT,
            )
            .order_by(ConnectorFile.id.desc())
        )
    )


def settle(
    session: Session, store: RawStore, found: list[ConnectorFile], status: SentStatus, now: datetime
) -> None:
    """These were saved or discarded, or waited too long: committed here, as only then may a list of
    sales go, which tik doesn't keep. A price file's copy stays, as one that a person adds does."""
    for sent in found:
        sent.status, sent.settled_at = status, now
    session.commit()
    for key in {s.raw_path for s in found if s.kind is SentKind.SALES and s.raw_path}:
        wanted = select(ConnectorFile.id).where(
            ConnectorFile.raw_path == key, ConnectorFile.status == SentStatus.WAITING
        )
        if session.scalar(wanted.limit(1)) is None:
            store.delete(key)


def prices_saved(
    session: Session, store: RawStore, portfolio_id: int, raw_path: str, now: datetime
) -> None:
    """The portfolio saved this price file, wherever it was opened from."""
    same = [s for s in waits_here(session, portfolio_id) if s.raw_path == raw_path]
    settle(session, store, same, SentStatus.SAVED, now)


def end_stale(session: Session, store: RawStore, portfolio_id: int, now: datetime) -> None:
    old = [
        s
        for s in waits_here(session, portfolio_id)
        if (s.used_at or s.created_at) < now - STALE_AFTER
    ]
    if old:
        settle(session, store, old, SentStatus.ENDED, now)
