"""What a report says about a security others hold too (old#335).

Securities are shared, so a report of one portfolio may change a security's ISIN, symbol, currency
or kind (or merge two securities) by itself only when no other portfolio holds the securities
involved. Otherwise it is kept as a claim, which an admin accepts or not, and the import is saved
with what is stored. So is a currency that differs from one no report with rows left states (#109).
See docs/plan/13-storage-backup-and-hosting-readiness.md, "Reports and shared securities".

A claim is open while it is pending, an import that says it still has rows of the security, and
accepting it would still change something: all three are read when asked, so replacing the import
or learning the fact another way ends the question with nothing to clean up.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import ColumnElement, Exists, and_, exists, func, or_, select, update
from sqlalchemy.orm import Session, aliased

from tik.access import demo_ids
from tik.db.enums import (
    ClaimField,
    ClaimStatus,
    CurrencySource,
    KindSource,
    PriceUnit,
    SecurityKind,
)
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Import,
    Price,
    Security,
    SecurityClaim,
    SecurityClaimSource,
    Transaction,
)
from tik.ingest.merge_securities import can_merge, merge_security, real_symbol, same_prices
from tik.marketdata.kinds import DERIVED_KINDS
from tik.notes import Note


class ClaimClosedError(RuntimeError):
    """The claim isn't open any more (answered, or nothing says it now)."""


class ClaimChangedError(RuntimeError):
    """Accepting would now do something else than what the admin was shown."""


class CannotUndoError(RuntimeError):
    """A merge, a fact that changed again since, or one that a report has since relied on."""


def lock_securities(session: Session, *ids: int) -> None:
    """Hold the securities until the transaction ends and read them again. On Postgres an import
    that is adding rows of one finishes first (a row's foreign key holds its security), so who
    holds them is known for certain afterwards. SQLite has one writer at a time: a no-op UPDATE
    takes its lock (as `lock_portfolio`)."""
    session.flush()
    if session.get_bind().dialect.name == "sqlite":
        session.execute(update(Security).where(Security.id.in_(ids)).values(id=Security.id))
    session.scalars(
        select(Security)
        .where(Security.id.in_(ids))
        .order_by(Security.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    for found in list(session):  # an admin may have answered while this waited
        if isinstance(found, SecurityClaim):
            session.expire(found)


def holders(session: Session) -> dict[int, set[int]]:
    """The portfolios with rows of each security (a rebuild takes it before it deletes them). The
    demo isn't one: invented rows never decide what a real report may change."""
    found: dict[int, set[int]] = {}
    demos = demo_ids(session)
    for model in (Transaction, HoldingsSnapshot):
        for security_id, portfolio_id in session.execute(
            select(model.security_id, Account.portfolio_id)
            .join(Account, Account.id == model.account_id)
            .distinct()
        ):
            if security_id is not None and portfolio_id not in demos:
                found.setdefault(security_id, set()).add(portfolio_id)
    return found


def others_hold(session: Session, security_id: int, portfolio_id: int) -> bool:
    """Whether another portfolio has rows of the security (the demo doesn't count)."""
    others = select(Account.id).where(
        Account.portfolio_id.not_in({portfolio_id, *demo_ids(session)})
    )
    return any(
        session.scalar(
            select(model.id)
            .where(model.security_id == security_id, model.account_id.in_(others))
            .limit(1)
        )
        is not None
        for model in (Transaction, HoldingsSnapshot)
    )


def stored_value(security: Security, field: ClaimField) -> str | None:
    """What is stored; None when nothing is, also for a symbol that only its ISIN stands in for."""
    if field is ClaimField.ISIN:
        return security.isin
    if field is ClaimField.KIND:
        return security.kind.value
    return real_symbol(security) if field is ClaimField.SYMBOL else security.currency


def merges_with(session: Session, security: Security, claim: SecurityClaim) -> Security | None:
    """The security that already has the claimed ISIN: accepting makes the two one."""
    if claim.field is not ClaimField.ISIN:
        return None
    return session.scalar(
        select(Security).where(Security.isin == claim.value, Security.id != security.id)
    )


def find(session: Session, security_id: int, field: ClaimField, value: str) -> SecurityClaim | None:
    return session.scalar(
        select(SecurityClaim).where(
            SecurityClaim.security_id == security_id,
            SecurityClaim.field == field,
            SecurityClaim.value == value,
        )
    )


def about(session: Session, security_id: int, said: dict[ClaimField, str]) -> list[SecurityClaim]:
    """The claims, open or answered, that the security has one of these values."""
    if not said:
        return []
    values = (and_(SecurityClaim.field == f, SecurityClaim.value == v) for f, v in said.items())
    return list(
        session.scalars(
            select(SecurityClaim).where(SecurityClaim.security_id == security_id, or_(*values))
        )
    )


def replaced_currency(
    session: Session, security: Security, price_unit: PriceUnit, currency: str | None
) -> bool:
    """Whether an admin's answer replaced this currency and unit: a report that names the security
    by its ISIN still means this one, not another listing."""
    if currency is None or currency == security.currency:
        return False
    claim = find(session, security.id, ClaimField.CURRENCY, currency)
    if claim is None or claim.price_unit is not price_unit:
        return False
    # Accepted once and replaced since, or stored before any answer (`accept` settles it).
    return claim.status is ClaimStatus.ACCEPTED or (
        claim.status is ClaimStatus.KEPT and claim.answered_at is None
    )


def joined_by_currency(
    session: Session, security: Security, price_unit: PriceUnit, currency: str | None
) -> SecurityClaim | None:
    """The accepted currency without which a report that names this security by its ISIN would
    mean another listing (also when a later answer replaced it)."""
    if currency is None:
        return None
    claim = find(session, security.id, ClaimField.CURRENCY, currency)
    if claim is None or claim.status is not ClaimStatus.ACCEPTED:
        return None
    before = Security(currency=claim.replaced_value, price_unit=claim.replaced_unit or price_unit)
    return None if same_prices(before, price_unit, currency) else claim


def relied_on(
    session: Session, security: Security, isin: str, price_unit: PriceUnit, currency: str | None
) -> list[SecurityClaim]:
    """The accepted claims without which a report that names this security by its ISIN alone
    wouldn't find it."""
    by_isin = find(session, security.id, ClaimField.ISIN, isin)
    if by_isin is not None and by_isin.status is not ClaimStatus.ACCEPTED:
        by_isin = None
    by_currency = joined_by_currency(session, security, price_unit, currency)
    return [c for c in (by_isin, by_currency) if c is not None]


def record(
    session: Session,
    security_id: int,
    field: ClaimField,
    value: str,
    import_id: int,
    price_unit: PriceUnit | None = None,
) -> None:
    """An import's report says this (`price_unit`: a currency's): asked about unless it was
    answered before. The demo's invented reports say nothing an admin should be asked about."""
    if session.get_one(Import, import_id).portfolio_id in demo_ids(session):
        return
    claim = find(session, security_id, field, value)
    if claim is None:
        claim = SecurityClaim(
            security_id=security_id,
            field=field,
            value=value,
            status=ClaimStatus.PENDING,
            created_at=datetime.now(UTC),
            final=False,
        )
        session.add(claim)
        session.flush()
    if claim.status is ClaimStatus.PENDING and field is ClaimField.CURRENCY:
        claim.price_unit = price_unit
    if not says(session, claim, import_id):
        session.add(SecurityClaimSource(claim_id=claim.id, import_id=import_id))
        session.flush()


def says(session: Session, claim: SecurityClaim, import_id: int) -> bool:
    return session.get(SecurityClaimSource, (claim.id, import_id)) is not None


def _has_sources(session: Session, claim: SecurityClaim) -> bool:
    said = select(SecurityClaimSource.import_id).where(SecurityClaimSource.claim_id == claim.id)
    return session.scalar(said.limit(1)) is not None


def imports_on(session: Session, security_id: int, portfolio_id: int) -> list[Import]:
    """The portfolio's imports that have rows of the security, the newest first."""
    rows = (
        exists().where(model.import_id == Import.id, model.security_id == security_id)
        for model in (Transaction, HoldingsSnapshot)
    )
    return list(
        session.scalars(
            select(Import)
            .where(Import.portfolio_id == portfolio_id, or_(*rows))
            .order_by(Import.id.desc())
        )
    )


def asked_about(session: Session, security_id: int, currency: str) -> bool:
    """Whether an admin accepted a currency for the security, or was asked about this one."""
    return (
        session.scalar(
            select(SecurityClaim.id)
            .where(
                SecurityClaim.security_id == security_id,
                SecurityClaim.field == ClaimField.CURRENCY,
                or_(SecurityClaim.status == ClaimStatus.ACCEPTED, SecurityClaim.value == currency),
            )
            .limit(1)
        )
        is not None
    )


# A security that an import has rows of, with a transaction's currency (None: a holding).
RowOn = tuple[int, str | None]


def rows_on(
    session: Session, import_id: int | None = None, *, portfolio_id: int | None = None
) -> dict[int, set[RowOn]]:
    """What each import (or one, or a portfolio's) has rows of."""
    found: dict[int, set[RowOn]] = {}
    trades = select(Transaction.import_id, Transaction.security_id, Transaction.currency)
    holdings = select(HoldingsSnapshot.import_id, HoldingsSnapshot.security_id)
    if import_id is not None:
        trades = trades.where(Transaction.import_id == import_id)
        holdings = holdings.where(HoldingsSnapshot.import_id == import_id)
    if portfolio_id is not None:
        theirs = select(Import.id).where(Import.portfolio_id == portfolio_id)
        trades = trades.where(Transaction.import_id.in_(theirs))
        holdings = holdings.where(HoldingsSnapshot.import_id.in_(theirs))
    for imp, security_id, currency in session.execute(trades.distinct()):
        if security_id is not None:
            found.setdefault(imp, set()).add((security_id, currency))
    for imp, security_id in session.execute(holdings.distinct()):
        found.setdefault(imp, set()).add((security_id, None))
    return found


def forget_import(
    session: Session, import_id: int, *, but: Collection[tuple[int, ClaimField, str]] = ()
) -> None:
    """Before an import is committed (again): what it says now is recorded as it commits. `but`:
    what a rebuild knows that it still says (the security, the field and the value)."""
    said = session.execute(
        select(SecurityClaimSource, SecurityClaim)
        .join(SecurityClaim, SecurityClaim.id == SecurityClaimSource.claim_id)
        .where(SecurityClaimSource.import_id == import_id)
    ).all()
    for source, claim in said:
        if (claim.security_id, claim.field, claim.value) not in but:
            session.delete(source)
    session.flush()


def _asks(session: Session, claim: SecurityClaim) -> bool:
    """Whether accepting the claim would change something."""
    security = session.get_one(Security, claim.security_id)
    stored = stored_value(security, claim.field)
    if claim.field is ClaimField.CURRENCY:
        return stored != claim.value and security.price_unit is not PriceUnit.CRYPTO
    if claim.field is ClaimField.KIND:  # only a default kind yields to a report's
        return stored != claim.value and security.kind in DERIVED_KINDS
    if stored is not None:  # an ISIN and a symbol are only ever filled in
        return False
    if claim.field is ClaimField.SYMBOL and claim.value == security.isin:  # known since
        return False
    other = merges_with(session, security, claim)
    return other is None or can_merge(other, security)


def _has_rows() -> ColumnElement[bool]:
    """That the import which says the claim still has rows of its security. Correlated by name:
    the claim is two queries up, where SQLAlchemy would read any claim instead of this one."""
    return or_(
        *(
            exists()
            .where(
                model.import_id == SecurityClaimSource.import_id,
                model.security_id == SecurityClaim.security_id,
            )
            .correlate(SecurityClaim, SecurityClaimSource)
            for model in (Transaction, HoldingsSnapshot)
        )
    )


def _another_currency() -> Exists:
    """That the import which says the claim states another currency than its security has
    (correlated by name, as `_has_rows`)."""
    claim, source = aliased(SecurityClaim), aliased(SecurityClaimSource)
    return (
        select(claim.id)
        .join(source, source.claim_id == claim.id)
        .join(Security, Security.id == claim.security_id)
        .where(
            source.import_id == SecurityClaimSource.import_id,
            claim.security_id == SecurityClaim.security_id,
            claim.field == ClaimField.CURRENCY,
            Security.currency.is_distinct_from(claim.value),
        )
        .correlate(SecurityClaim, SecurityClaimSource)
        .exists()
    )


def _said(portfolio_id: int | None = None, account_id: int | None = None) -> Exists:
    """That an import (of the portfolio, of the account) which still has rows of the claim's
    security says it. A kind doesn't count while the same import states another currency than is
    stored: a broker's own number for a foreign bond may be some fund's TASE number, and then
    the row isn't about this security (accepting the currency settles both, `settles_kind`)."""
    source = SecurityClaimSource
    live = (
        select(source.claim_id)
        .join(Import, Import.id == source.import_id)
        .where(
            source.claim_id == SecurityClaim.id,
            _has_rows(),
            or_(SecurityClaim.field != ClaimField.KIND, ~_another_currency()),
        )
    )
    if portfolio_id is not None:
        live = live.where(Import.portfolio_id == portfolio_id)
    if account_id is not None:
        live = live.where(Import.account_id == account_id)
    return live.exists()


def open_claims(
    session: Session, portfolio_id: int | None = None, account_id: int | None = None
) -> list[SecurityClaim]:
    """The claims waiting for an admin: all, or those one portfolio's (one account's) own reports
    make. Nobody but an admin is shown another portfolio's."""
    found = session.scalars(
        select(SecurityClaim)
        .where(SecurityClaim.status == ClaimStatus.PENDING, _said(portfolio_id, account_id))
        .order_by(SecurityClaim.id)
    )
    return [c for c in found if _asks(session, c)]


def overruled_currencies(session: Session, portfolio_id: int) -> dict[int, list[str]]:
    """Per security, the currencies the portfolio's own reports state where an admin decided on
    another: kept what was stored, or accepted another report's. Like an open claim it is read
    when asked, so it ends once the stored currency is the one the report states."""
    found = session.scalars(
        select(SecurityClaim)
        .where(
            SecurityClaim.field == ClaimField.CURRENCY,
            SecurityClaim.status != ClaimStatus.PENDING,
            _said(portfolio_id),
        )
        .order_by(SecurityClaim.id)
    )
    out: dict[int, list[str]] = {}
    for claim in found:
        stored = session.get_one(Security, claim.security_id).currency
        if stored is not None and _asks(session, claim):
            out.setdefault(claim.security_id, []).append(claim.value)
    return out


def currencies_in_doubt(session: Session, portfolio_id: int) -> set[int]:
    """Securities whose stored currency one of the portfolio's own reports disputes."""
    return {
        c.security_id
        for c in open_claims(session, portfolio_id)
        if c.field is ClaimField.CURRENCY
        and session.get_one(Security, c.security_id).currency is not None
    }


def settles_kind(session: Session, claim: SecurityClaim) -> SecurityClaim | None:
    """The kind that a report stating this waiting currency says too, and nobody answered:
    accepting the currency means the report is about this security, so it accepts the kind."""
    if claim.field is not ClaimField.CURRENCY or claim.status is not ClaimStatus.PENDING:
        return None
    stating = select(SecurityClaimSource.import_id).where(SecurityClaimSource.claim_id == claim.id)
    said = exists().where(
        and_(
            SecurityClaimSource.claim_id == SecurityClaim.id,
            SecurityClaimSource.import_id.in_(stating),
            _has_rows(),
        )
    )
    found = session.scalars(
        select(SecurityClaim)
        .where(
            SecurityClaim.security_id == claim.security_id,
            SecurityClaim.field == ClaimField.KIND,
            SecurityClaim.status == ClaimStatus.PENDING,
            said,
        )
        .order_by(SecurityClaim.id)
    )
    return next((c for c in found if _asks(session, c)), None)


def settled_with(session: Session, claim: SecurityClaim) -> list[SecurityClaim]:
    """The kind accepted together with a currency, which undoing the currency takes back. None
    while the currency isn't accepted (a merge may link the kind to the survivor's own claim)."""
    if claim.status is not ClaimStatus.ACCEPTED:
        return []
    found = session.scalars(
        select(SecurityClaim).where(
            SecurityClaim.security_id == claim.security_id,
            SecurityClaim.settled_by == claim.id,
        )
    )
    return [c for c in found if can_undo(session, c)]


FIELD_NAMES = {
    "isin": "ISIN",
    "symbol": "symbol",
    "currency": "currency",
    "tase_number": "TASE number",
    "kind": "kind",
}


def checked_note(name: str, security_id: int | None, field: ClaimField, value: str) -> Note:
    """For whoever imported the report: says what is checked, never that (or which) others hold
    the security."""
    return Note(
        "security_checked",
        f"{name}: the report gives its {FIELD_NAMES[field.value]} as {value}, which isn't what tik "
        "has; the administrator is asked, and until then tik uses what it has",
        security_id=security_id,
        security_name=name,
        field=field.value,
        value=value,
    )


def merged_kind(security: Security, other: Security | None) -> SecurityKind | None:
    """The kind that merging `other` into `security` gives what is known as `other` today: the
    one that stays, when the two differ (None: they don't, or nothing merges)."""
    return security.kind if other is not None and other.kind != security.kind else None


@dataclass(frozen=True)
class Moves:
    """What merging moves, in every portfolio."""

    transactions: int
    holdings: int
    prices: int


def moves(session: Session, duplicate: Security) -> Moves:
    def count(model: type[Transaction] | type[HoldingsSnapshot] | type[Price]) -> int:
        return (
            session.scalar(
                select(func.count()).select_from(model).where(model.security_id == duplicate.id)
            )
            or 0
        )

    return Moves(count(Transaction), count(HoldingsSnapshot), count(Price))


def _answerable(
    session: Session, claim_id: int, stored: str | None, other_id: int | None
) -> tuple[SecurityClaim, Security, Security | None]:
    """The open claim with its securities held, when it is still what the admin was shown: the
    same stored value, and the same security to merge with."""
    claim = session.get(SecurityClaim, claim_id)
    if claim is None:
        raise ClaimClosedError
    lock_securities(session, *(i for i in (claim.security_id, other_id) if i is not None))
    session.expire_all()  # what was read before the lock may have changed since
    claim = session.get(SecurityClaim, claim_id)
    if claim is None or claim.id not in {c.id for c in open_claims(session)}:
        raise ClaimClosedError
    security = session.get_one(Security, claim.security_id)
    other = merges_with(session, security, claim)
    if stored_value(security, claim.field) != stored or (other.id if other else None) != other_id:
        raise ClaimChangedError
    return claim, security, other


def _accept_kind(security: Security, claim: SecurityClaim, settled_by: int | None = None) -> None:
    claim.replaced_value, claim.settled_by = security.kind.value, settled_by
    answered = security.kind_source is KindSource.MANUAL
    claim.replaced_source = CurrencySource.MANUAL if answered else None
    security.kind, security.kind_source = SecurityKind(claim.value), KindSource.REPORT
    claim.status, claim.answered_at = ClaimStatus.ACCEPTED, datetime.now(UTC)


def _take_kind_back(security: Security, claim: SecurityClaim) -> None:
    if claim.replaced_value is not None:
        security.kind = SecurityKind(claim.replaced_value)
        answered = claim.replaced_source is CurrencySource.MANUAL
        security.kind_source = KindSource.MANUAL if answered else None
    claim.replaced_value = claim.replaced_source = claim.settled_by = None
    claim.status, claim.answered_at = ClaimStatus.PENDING, None


def accept(
    session: Session,
    claim_id: int,
    stored: str | None,
    other_id: int | None,
    kind: str | None = None,
    merges_as: str | None = None,
) -> None:
    """Change the shared fact for every holder (MergeConflictError: an account holds both
    securities on the same day). `kind`: what the admin was told that a currency settles too;
    `merges_as`: the kind they were told that two securities of different kinds have as one."""
    claim, security, other = _answerable(session, claim_id, stored, other_id)
    also = settles_kind(session, claim)
    if (also.value if also else None) != kind or merged_kind(security, other) != merges_as:
        raise ClaimChangedError
    if claim.field is ClaimField.KIND:
        _accept_kind(security, claim)
    elif claim.field is ClaimField.SYMBOL:
        claim.replaced_value = security.symbol  # none, or the ISIN in its place
        security.symbol = claim.value
    elif claim.field is ClaimField.ISIN:
        if other is not None:
            merge_security(session, other, security)
            claim.final = True
        security.isin = claim.value
    else:
        claim.replaced_value, claim.replaced_source = security.currency, security.currency_source
        claim.replaced_unit = security.price_unit
        claim.newest_security = session.scalar(select(func.max(Security.id)))
        if security.currency is not None:
            # The reports that stated the old one will again: decided already.
            old = find(session, security.id, ClaimField.CURRENCY, security.currency)
            if old is None:
                old = SecurityClaim(
                    security_id=security.id,
                    field=ClaimField.CURRENCY,
                    value=security.currency,
                    status=ClaimStatus.PENDING,
                    created_at=datetime.now(UTC),
                    final=False,
                )
                session.add(old)
            old.price_unit = security.price_unit
            if old.status is not ClaimStatus.ACCEPTED:  # (an earlier answer can return)
                old.status, old.answered_at = ClaimStatus.KEPT, None  # tik's, not one to list
        security.currency, security.currency_source = claim.value, CurrencySource.REPORT
        security.price_unit = claim.price_unit or security.price_unit
        if also is not None:
            _accept_kind(security, also, settled_by=claim.id)
    claim.status, claim.answered_at = ClaimStatus.ACCEPTED, datetime.now(UTC)
    session.flush()


def keep(session: Session, claim_id: int, stored: str | None, other_id: int | None) -> None:
    """Leave what is stored; a report that says the same doesn't ask again."""
    claim, _, _ = _answerable(session, claim_id, stored, other_id)
    claim.status, claim.answered_at = ClaimStatus.KEPT, datetime.now(UTC)
    session.flush()


def can_undo(session: Session, claim: SecurityClaim) -> bool:
    """Whether the answer can be changed back: "keep" always, an accepted fact while it is still
    what is stored and no report has found the security by it, a merge never."""
    if claim.answered_at is None or claim.status is ClaimStatus.PENDING:
        return False
    if claim.status is ClaimStatus.KEPT:
        return True
    security = session.get_one(Security, claim.security_id)
    return not claim.final and stored_value(security, claim.field) == claim.value


def answered(session: Session) -> list[SecurityClaim]:
    """The admin's answers that can be changed back, the newest first."""
    found = session.scalars(
        select(SecurityClaim)
        .where(
            SecurityClaim.status != ClaimStatus.PENDING,
            SecurityClaim.answered_at.is_not(None),
        )
        .order_by(SecurityClaim.answered_at.desc(), SecurityClaim.id.desc())
    )
    return [c for c in found if can_undo(session, c)]


def undo(session: Session, claim_id: int) -> None:
    """Take an answer back: the stored fact returns to what it was, and the question with it."""
    claim = session.get(SecurityClaim, claim_id)
    if claim is None:
        raise ClaimClosedError
    lock_securities(session, claim.security_id)
    session.expire_all()
    claim = session.get(SecurityClaim, claim_id)
    if claim is None:
        raise ClaimClosedError
    if not can_undo(session, claim):
        raise CannotUndoError
    if claim.status is ClaimStatus.ACCEPTED:
        security = session.get_one(Security, claim.security_id)
        if claim.field is ClaimField.KIND:
            _take_kind_back(security, claim)
        elif claim.field is ClaimField.ISIN:
            security.isin = None
        elif claim.field is ClaimField.SYMBOL:
            security.symbol = claim.replaced_value
        else:
            security.currency = claim.replaced_value
            security.currency_source = claim.replaced_source
            security.price_unit = claim.replaced_unit or security.price_unit
            if claim.replaced_value is not None:  # stored again: nobody is asked about it
                old = find(session, security.id, ClaimField.CURRENCY, claim.replaced_value)
                if old is not None and old.status is not ClaimStatus.ACCEPTED:
                    if _has_sources(session, old):  # (the imports that state it still do)
                        old.status, old.answered_at = ClaimStatus.PENDING, None
                    else:
                        session.delete(old)
            for kind in settled_with(session, claim):
                _take_kind_back(security, kind)
        claim.replaced_value = claim.replaced_source = claim.replaced_unit = None
    claim.status, claim.answered_at = ClaimStatus.PENDING, None
    session.flush()
