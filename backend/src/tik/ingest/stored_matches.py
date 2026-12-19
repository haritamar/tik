"""Which security each name in an import's file was matched to (`import_securities`, #213).

The saved rows say it: an import's names are paired with the rows it has just written, or, for an
import from before the table, with those it still has. So both give the same, and where an import
that is filled has a record that disagrees with the rows, the rows win (unless they are on a
security with another number than the name gives).

A rebuild puts each row where its import's record says (#241), and a new report follows the
portfolio's latest one that uses the same name (#242). See
docs/plan/13-storage-backup-and-hosting-readiness.md, "Reports and shared securities".
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import PriceUnit, SecurityKind
from tik.db.models import HoldingsSnapshot, Import, ImportSecurity, Security, Transaction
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


@dataclass(frozen=True)
class Listing:
    """What tells one listing from another in a report that doesn't give a TASE number: two names
    that differ in nothing here are one security, whatever else they say."""

    isin: str | None
    symbol: str
    currency: str | None
    price_unit: PriceUnit

    def same_but_symbol(self, other: Listing) -> bool:
        """The same ISIN in the same currency: maybe under another symbol."""
        return self.isin is not None and (self.isin, self.currency, self.price_unit) == (
            other.isin, other.currency, other.price_unit)  # fmt: skip

    def same_symbol_alone(self, other: Listing) -> bool:
        """The same symbol without an ISIN, in no other currency."""
        return (self.isin, other.isin, self.symbol) == (None, None, other.symbol) and len(
            {self.currency, other.currency} - {None}
        ) <= 1


def listing_of(named: SecurityRef | ImportSecurity | Name) -> Listing:
    return Listing(named.isin, named.symbol or named.key, named.currency, named.price_unit)


def latest(session: Session, portfolio_id: int) -> dict[Listing, int]:
    """The security that each name without a TASE number is on in the portfolio's latest report that
    has it: the one added last."""
    row = ImportSecurity
    found: dict[Listing, int] = {}
    for key, isin, symbol, currency, unit, security_id in session.execute(
        select(row.key, row.isin, row.symbol, row.currency, row.price_unit, row.security_id)
        .join(Import, Import.id == row.import_id)
        .where(Import.portfolio_id == portfolio_id)
        .order_by(row.import_id.desc(), row.id)
    ):
        if not key.isdigit():
            found.setdefault(Listing(isin, symbol or key, currency, unit), security_id)
    return found


def _on(session: Session, portfolio_id: int, security_id: int) -> list[ImportSecurity]:
    """The portfolio's names without a TASE number that are on the security."""
    rows = session.scalars(
        select(ImportSecurity)
        .join(Import, Import.id == ImportSecurity.import_id)
        .where(Import.portfolio_id == portfolio_id, ImportSecurity.security_id == security_id)
        .order_by(ImportSecurity.import_id.desc())
    )
    return [row for row in rows if not row.key.isdigit()]


def of_listing(session: Session, portfolio_id: int, security_id: int, name: Listing) -> list[int]:
    """The portfolio's imports that have the name, under any symbol, on the security."""
    rows = _on(session, portfolio_id, security_id)
    return list(dict.fromkeys(r.import_id for r in rows if listing_of(r).same_but_symbol(name)))


def move(session: Session, portfolio_id: int, old: int, new: int, names: set[Listing]) -> None:
    """The portfolio's rows of these names went from one security to another."""
    for row in _on(session, portfolio_id, old):
        if listing_of(row) in names:
            row.security_id = new
    session.flush()


def _stored(session: Session, import_id: int) -> dict[Name, ImportSecurity]:
    found = session.scalars(select(ImportSecurity).where(ImportSecurity.import_id == import_id))
    return {name_of(row): row for row in found}


def recorded(session: Session, import_id: int) -> dict[Name, int]:
    return {name: row.security_id for name, row in _stored(session, import_id).items()}


def _most(ids: Counter[int]) -> int:
    """The security with the most rows of a name, the oldest of equals."""
    return min(ids, key=lambda i: (-ids[i], i))


def rows_of(
    session: Session, imp: Import, result: ParseResult
) -> list[tuple[Transaction, SecurityRef]]:
    """The import's saved transactions of a security, each with how its file names that."""
    assert imp.account_id is not None
    stored = {
        (t.fingerprint, t.price_unit): t
        for t in session.scalars(select(Transaction).where(Transaction.import_id == imp.id))
    }
    own = fingerprints(imp.account_id, [RowIdentity.of(t) for t in result.transactions])
    return [
        (row, t.security)
        for fingerprint, t in zip(own, result.transactions, strict=True)
        if t.security is not None and (row := stored.get((fingerprint, t.price_unit))) is not None
    ]


def _matched(session: Session, imp: Import, result: ParseResult) -> dict[Name, Counter[int]]:
    """The securities that the import's saved rows of each name are on, with how many. A name
    without a row of the import (a later report replaced them) isn't there."""
    on: defaultdict[Name, Counter[int]] = defaultdict(Counter)
    for t, ref in rows_of(session, imp, result):
        if t.security_id is not None:
            on[name_of(ref)][t.security_id] += 1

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
    return dict(on)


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
    for name, ids in matched.items():
        if name in stored:
            stored[name].security_id = _most(ids)
        else:
            _add(session, imp, name, _most(ids))
    session.flush()


# In summary_json: the securities of an import's rows that none of its names was matched to when its
# file was last read for that (it reads differently now).
UNMATCHED = "unmatched_securities"


def incomplete(session: Session, portfolio_id: int) -> list[Import]:
    """The portfolio's imports with rows on securities that their records don't have: imports from
    before the table, and what a release without it wrote or merged. Not one whose rows moved
    between securities it names already, which only its file would tell, nor one whose file was read
    for this and doesn't say."""
    known: defaultdict[int, set[int]] = defaultdict(set)
    for import_id, security_id in session.execute(
        select(ImportSecurity.import_id, ImportSecurity.security_id)
        .join(Import, Import.id == ImportSecurity.import_id)
        .where(Import.portfolio_id == portfolio_id)
    ):
        known[import_id].add(security_id)
    rows = claims.rows_on(session, portfolio_id=portfolio_id)
    lacking = {i: {s for s, _ in on} - known[i] for i, on in rows.items()}
    return [
        imp
        for imp in _files(session, [i for i, ids in lacking.items() if ids])
        if not lacking[imp.id] <= set((imp.summary_json or {}).get(UNMATCHED, ()))
    ]


def with_rows(session: Session, portfolio_id: int) -> list[Import]:
    """The portfolio's imports that have rows of a security."""
    return _files(session, list(claims.rows_on(session, portfolio_id=portfolio_id)))


def _files(session: Session, ids: list[int]) -> list[Import]:
    # (What tik derives itself has no file, so it names nothing.)
    files = select(Import).where(Import.id.in_(ids), Import.raw_path != "").order_by(Import.id)
    return list(session.scalars(files))


def _is_another(security: Security, name: Name) -> bool:
    """Whether the security has another number than the name gives: then an older reading of the
    file put the rows there (a release without the table rebuilt, after a rollback)."""
    if name.key.isdigit():
        return security.tase_number != name.key
    return None not in (security.isin, name.isin) and security.isin != name.isin


def fill(
    session: Session, imp: Import, result: ParseResult, as_saved: Callable[[Name, int], bool]
) -> None:
    """Work out an import's records from the rows it still has. A record stands while one of its
    name's rows is on its security, or when they are on one with another number. With
    some recorded already, a name that isn't recorded is added only when its security isn't either
    (a release without the table merged two): otherwise the file may read differently since, and
    what it was matched to then is under its old name. `as_saved`: whether a name may be matched to
    a security by a row alone; the rules decide about one that the file can't have had when it was
    saved."""
    matched = _matched(session, imp, result)
    stored = _stored(session, imp.id)
    for name, row in stored.items():
        ids = matched.get(name)
        if ids and row.security_id not in ids:
            security = session.get_one(Security, _most(ids))
            if not _is_another(security, name):
                row.security_id = security.id
    known = {row.security_id for row in stored.values()}
    for name, ids in matched.items():
        if name not in stored and _most(ids) not in known and as_saved(name, _most(ids)):
            _add(session, imp, name, _most(ids))
    session.flush()
    known = {row.security_id for row in _stored(session, imp.id).values()}
    lacking = sorted({s for s, _ in claims.rows_on(session, imp.id).get(imp.id, ())} - known)
    summary = {k: v for k, v in (imp.summary_json or {}).items() if k != UNMATCHED}
    if lacking:
        summary[UNMATCHED] = lacking
    if summary != (imp.summary_json or {}):
        imp.summary_json = summary
        session.flush()
