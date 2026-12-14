"""Which security each name in an import's file was matched to (`import_securities`, #213).

The saved rows say it: an import's names are paired with the rows it has just written, or, for an
import from before the table, with those it still has. So both give the same, and where an import
that is filled has a record that disagrees with the rows, the rows win.

Nothing reads the records yet (#241 and #242 do). See
docs/plan/13-storage-backup-and-hosting-readiness.md, "Reports and shared securities".
"""

from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import PriceUnit, SecurityKind
from tik.db.models import HoldingsSnapshot, Import, ImportSecurity, Transaction
from tik.importers.base import ParseResult, SecurityRef
from tik.ingest import claims
from tik.ingest.fingerprint import RowIdentity, fingerprints


class Name(NamedTuple):
    """How a file names a security: all it says of it but the name it shows, and whether the
    currency is stated or assumed (one file's buys state it and its dividends don't)."""

    key: str
    isin: str | None
    symbol: str | None
    currency: str | None
    price_unit: PriceUnit
    kind: SecurityKind | None


def name_of(named: SecurityRef | ImportSecurity) -> Name:
    return Name(
        named.key, named.isin, named.symbol, named.currency, named.price_unit, named.kind
    )  # fmt: skip


def _stored(session: Session, import_id: int) -> dict[Name, ImportSecurity]:
    found = session.scalars(select(ImportSecurity).where(ImportSecurity.import_id == import_id))
    return {name_of(row): row for row in found}


def _matched(session: Session, imp: Import, result: ParseResult) -> dict[Name, int]:
    """The security that the import's saved rows of each name are on. A name without a row of the
    import (a later report replaced them) isn't there. One with rows on several securities has the
    one with the most, the oldest of equals."""
    assert imp.account_id is not None
    on: defaultdict[Name, Counter[int]] = defaultdict(Counter)
    traded = {
        (fingerprint, unit): security_id
        for fingerprint, unit, security_id in session.execute(
            select(Transaction.fingerprint, Transaction.price_unit, Transaction.security_id)
            .where(Transaction.import_id == imp.id)
        )
    }  # fmt: skip
    own = fingerprints(imp.account_id, [RowIdentity.of(t) for t in result.transactions])
    for fingerprint, t in zip(own, result.transactions, strict=True):
        security_id = traded.get((fingerprint, t.price_unit))
        if t.security is not None and security_id is not None:
            on[name_of(t.security)][security_id] += 1

    # A holding is known by its figures, and equal ones by their order: that of the file.
    Figures = tuple[Decimal | PriceUnit | None, ...]
    held: defaultdict[Figures, list[int]] = defaultdict(list)
    for h in session.scalars(
        select(HoldingsSnapshot)
        .where(HoldingsSnapshot.import_id == imp.id)
        .order_by(HoldingsSnapshot.id)
    ):
        held[h.quantity, h.price, h.price_unit, h.value_ils, h.value_ccy, h.cost_basis_ils].append(
            h.security_id
        )
    said: defaultdict[Figures, list[Name]] = defaultdict(list)
    for p in result.holdings:
        unit = p.security.price_unit
        said[p.quantity, p.price, unit, p.value_ils, p.value_ccy, p.cost_basis_ils].append(
            name_of(p.security)
        )
    for figures, names in said.items():
        ids = held.get(figures, [])
        if len(ids) == len(names):
            for name, security_id in zip(names, ids, strict=True):
                on[name][security_id] += 1
    return {name: min(ids, key=lambda i: (-ids[i], i)) for name, ids in on.items()}


def _add(session: Session, imp: Import, name: Name, security_id: int) -> None:
    session.add(ImportSecurity(import_id=imp.id, security_id=security_id, **name._asdict()))


def record(session: Session, imp: Import, result: ParseResult) -> None:
    """Once an import's rows are written: the security of each name in its file. A name whose
    rows a rebuild doesn't write (a later report replaces them) keeps what was recorded; one that
    the file doesn't have any more, after a parser fix, goes."""
    session.flush()
    matched = _matched(session, imp, result)
    stored = _stored(session, imp.id)
    refs = [*(t.security for t in result.transactions), *(h.security for h in result.holdings)]
    read = {name_of(ref) for ref in refs if ref is not None}
    for name, row in stored.items():
        if name not in read:
            session.delete(row)
    for name, security_id in matched.items():
        if name in stored:
            stored[name].security_id = security_id
        else:
            _add(session, imp, name, security_id)
    session.flush()


def incomplete(session: Session, portfolio_id: int) -> list[Import]:
    """The portfolio's imports whose rows are on other securities than their records say, or
    that have no records: imports from before the table, and what a release without it wrote. Also
    one that lost only some names' rows to a later report, which looks the same. Not one whose rows
    moved between securities it names already: only its file would tell."""
    recorded: defaultdict[int, set[int]] = defaultdict(set)
    for import_id, security_id in session.execute(
        select(ImportSecurity.import_id, ImportSecurity.security_id)
        .join(Import, Import.id == ImportSecurity.import_id)
        .where(Import.portfolio_id == portfolio_id)
    ):
        recorded[import_id].add(security_id)
    rows = claims.rows_on(session, portfolio_id=portfolio_id)
    ids = [i for i, on in rows.items() if {s for s, _ in on} != recorded[i]]
    # (What tik derives itself has no file, so it names nothing.)
    files = select(Import).where(Import.id.in_(ids), Import.raw_path != "").order_by(Import.id)
    return list(session.scalars(files))


def fill(session: Session, imp: Import, result: ParseResult) -> None:
    """Work out an import's records from the rows it still has. With some recorded already, a name
    that isn't recorded is added only when its security isn't either (a release without the table
    merged two): otherwise the file may read differently since, and what it was matched to then is
    under its old name."""
    matched = _matched(session, imp, result)
    stored = _stored(session, imp.id)
    for name, row in stored.items():
        row.security_id = matched.get(name, row.security_id)
    known = {row.security_id for row in stored.values()}
    for name, security_id in matched.items():
        if name not in stored and security_id not in known:
            _add(session, imp, name, security_id)
    session.flush()
