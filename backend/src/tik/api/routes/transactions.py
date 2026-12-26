"""The portfolio's committed transactions, newest first, with the totals of every row that
matches."""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.orm import QueryableAttribute, Session

from tik.analytics.flows import (
    CASH_MOVES,
    INSIDE_EXTERNAL,
    OUTSIDE_EXTERNAL,
    TRANSFERS,
    ZERO,
    AnalyticsError,
    cancelled_pairs,
    is_external,
    transaction_cost,
    transaction_flow,
)
from tik.analytics.market import Market, MarketError
from tik.analytics.property_value import counted, paid_by_mortgage
from tik.api.deps import PortfolioDep, SessionDep, SettingsDep
from tik.api.errors import ApiError, not_found
from tik.api.routes.dataversion import version_of
from tik.api.schemas import (
    GroupCrossingOut,
    Id,
    TransactionOut,
    TransactionPage,
    TransactionTotals,
)
from tik.db.enums import (
    AccountKind,
    CashModel,
    PaidBy,
    PropertyItem,
    PropertyValueKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    Import,
    Portfolio,
    PropertyValue,
    Security,
    Transaction,
    portfolio_accounts,
)
from tik.importers.manual import CORRECTION_ACTION, HISTORY_ACTION
from tik.marketdata.names import shown_as
from tik.reconcile.track_estimate import DERIVED_PARSERS
from tik.reconcile.typed_rows import is_typed
from tik.reconcile.unreported import ESTIMATE, TRACK_ESTIMATE
from tik.text import DOUBLE_QUOTE_MARKS, SINGLE_QUOTE_MARKS, SPACE_MARKS, normalize_text, plain_name

router = APIRouter(tags=["transactions"])

MAX_PAGE_SIZE = 500
MAX_PAGE = 1_000_000
MAX_SEARCH = 200
ILS = "ILS"
_COMPUTED = ("external", "manual", "corrected", "direction", "flow_ils", "amount_in_ils",
             "paired", "crosses_groups", "file_name", "estimate", "typed",
             "cost_kind", "paid_by", "counts_on")  # fmt: skip
ESTIMATE_KINDS = {ESTIMATE: "unreported", TRACK_ESTIMATE: "track"}


def _crosses(t: Transaction, account: Account) -> bool:
    """Whether the row moves money across the portfolio's boundary. A payment of a property's
    price that its mortgage paid is the loan's money, not the owner's (#397): what the owner put
    in is the loan's later payments. (Until a statement of the loan is in, the figures count it as
    the owner's, as if there were no loan; the row itself says who paid it.)"""
    if t.property_item is PropertyItem.PURCHASE_PAYMENT and paid_by_mortgage(t):
        return False
    return is_external(t, account.cash_model)


def direction(t: Transaction, account: Account) -> Literal["in", "out"] | None:
    """Into or out of the portfolio, from the row alone (no market data): a transfer by its
    side, any other external row by the sign of its flow (a rate never changes it)."""
    if not _crosses(t, account):
        return None
    if t.type in TRANSFERS:
        return "in" if t.type is TransactionType.SECURITY_TRANSFER_IN else "out"
    outside = account.cash_model is CashModel.OUTSIDE or t.outside_cash
    flow = t.amount_ccy if outside else -(t.amount_ccy + t.commission)
    if not flow:
        return None
    return "in" if flow < 0 else "out"


def _flow(t: Transaction, account: Account, market: Market, cancel: bool = False) -> Decimal | None:
    """The row's net flow in shekels (portfolio's point of view), or None when it can't be
    valued."""
    try:
        return transaction_flow(t, account.cash_model, market, ILS, cancel)
    except (MarketError, AnalyticsError):
        return None


def _in_ils(t: Transaction, market: Market) -> Decimal | None:
    if t.amount_ils is not None:
        return t.amount_ils
    try:
        return market.convert(t.amount_ccy, t.currency, t.value_date, ILS)
    except MarketError:
        return None


def transaction_out(
    t: Transaction,
    account: Account,
    market: Market,
    file_name: str | None,
    paired: bool = False,
    crosses: GroupCrossingOut | None = None,
    bought: date | None = None,
) -> TransactionOut:
    """`bought`: the day a property was bought, on which what was paid for it before counts, also
    in shekels (`counted`)."""
    way = direction(t, account)
    as_counted = counted(t, bought)
    flow = _flow(as_counted, account, market) if way else None
    stored = {
        name: getattr(t, name) for name in TransactionOut.model_fields if name not in _COMPUTED
    }
    return TransactionOut.model_validate(
        {
            **stored,
            "external": _crosses(t, account),
            "manual": t.raw_action.startswith((HISTORY_ACTION, CORRECTION_ACTION)),
            "corrected": t.raw_action.startswith(CORRECTION_ACTION),
            "direction": way,
            "flow_ils": abs(flow) if flow is not None else None,
            "amount_in_ils": _in_ils(as_counted, market),
            "paired": paired,
            "crosses_groups": crosses,
            "file_name": file_name,
            "estimate": ESTIMATE_KINDS.get((t.raw_json or {}).get("estimate", "")),
            "typed": is_typed(t),
            "cost_kind": (t.raw_json or {}).get("kind") if is_typed(t) else None,
            "paid_by": (
                (PaidBy.MORTGAGE if paid_by_mortgage(t) else PaidBy.OWNER)
                if t.property_item is PropertyItem.PURCHASE_PAYMENT
                else None
            ),
            "counts_on": None if as_counted is t else as_counted.value_date,
        }
    )


def _bought(session: Session, accounts: dict[int, Account]) -> dict[int, date]:
    """The day each property among the accounts was bought."""
    homes = [a.id for a in accounts.values() if a.account_kind is AccountKind.PROPERTY]
    if not homes:
        return {}
    found = select(PropertyValue.account_id, PropertyValue.date).where(
        PropertyValue.account_id.in_(homes), PropertyValue.kind == PropertyValueKind.PURCHASE
    )
    return dict(session.execute(found).all())


def totals(
    rows: Sequence[Transaction], accounts: dict[int, Account], market: Market
) -> TransactionTotals:
    """Money in, money out and costs over `rows`, in shekels. A row that can't be valued is
    left out of every sum and counted, so the sums never mix in a guess; a row valued at an
    approximate rate or price is counted too, so the page can say so."""
    cancelled = cancelled_pairs(rows)
    into = out_of = costs = ZERO
    unvalued = approximate = 0
    for t in rows:
        account = accounts[t.account_id]
        market.approximate.clear()  # what this row's values were estimated from
        try:
            cost = market.convert(transaction_cost(t), t.currency, t.value_date, ILS)
        except MarketError:
            unvalued += 1
            continue
        flow: Decimal | None = ZERO
        if _crosses(t, account):
            flow = _flow(t, account, market, t.transfer_ref in cancelled)
        if flow is None:
            unvalued += 1
            continue
        costs += cost
        if market.approximate:
            approximate += 1
        if flow < 0:
            into -= flow
        else:
            out_of += flow
    return TransactionTotals(
        into=into, out_of=out_of, costs=costs, unvalued=unvalued, approximate=approximate
    )


TOTALS_CACHE_SIZE = 64
_totals_cache: OrderedDict[tuple[Any, ...], tuple[int, TransactionTotals]] = OrderedDict()
_totals_lock = threading.Lock()


def _cached_totals(key: tuple[Any, ...]) -> tuple[int, TransactionTotals] | None:
    with _totals_lock:
        hit = _totals_cache.get(key)
        if hit is not None:
            _totals_cache.move_to_end(key)
        return hit


def _remember_totals(key: tuple[Any, ...], value: tuple[int, TransactionTotals]) -> None:
    with _totals_lock:
        _totals_cache[key] = value
        _totals_cache.move_to_end(key)
        while len(_totals_cache) > TOTALS_CACHE_SIZE:
            _totals_cache.popitem(last=False)


def _external(accounts: dict[int, Account]) -> ColumnElement[bool]:
    """Rows that cross their account's boundary (`is_external`, in SQL)."""
    by_model: dict[CashModel, list[int]] = {CashModel.INSIDE: [], CashModel.OUTSIDE: []}
    for a in accounts.values():
        by_model[a.cash_model].append(a.id)
    types = {CashModel.INSIDE: INSIDE_EXTERNAL, CashModel.OUTSIDE: OUTSIDE_EXTERNAL}
    clauses: list[ColumnElement[bool]] = [
        and_(Transaction.account_id.in_(ids), Transaction.type.in_(types[model] | TRANSFERS))
        for model, ids in by_model.items()
        if ids
    ]
    clauses.append(
        Transaction.outside_cash.is_(True)
    )  # a property's, straight to or from the owner
    if outside := by_model[CashModel.OUTSIDE]:  # an exchange's fee, paid from checking
        clauses.append(
            and_(
                Transaction.account_id.in_(outside),
                Transaction.type == TransactionType.INTERNAL_TRANSFER,
                Transaction.amount_ccy != ZERO,
            )
        )
    # A payment of the price the mortgage paid (`_crosses`).
    by_loan = and_(  # never NULL, so that its negation keeps every other row
        Transaction.property_item.is_not(None),
        Transaction.property_item == PropertyItem.PURCHASE_PAYMENT,
        func.coalesce(Transaction.raw_json["paid_by"].as_string(), "") == PaidBy.MORTGAGE.value,
    )
    return and_(or_(*clauses), ~by_loan)


COLLAPSE_ROUNDS = 6  # runs of up to 64 spaces


def _quotes_normalized(column: QueryableAttribute[Any]) -> ColumnElement[Any]:
    """The column spelled as `normalize_text` spells it, in SQL: a stored name (a security's,
    from any source) may keep gershayim or typographic quotes, and non-breaking or repeated
    spaces."""
    out: ColumnElement[Any] = func.replace(column, "''", '"')
    for mark in SPACE_MARKS:
        out = func.replace(out, mark, " ")
    for _ in range(COLLAPSE_ROUNDS):  # each round halves a run of spaces
        out = func.replace(out, "  ", " ")
    for mark in DOUBLE_QUOTE_MARKS:
        out = func.replace(out, mark, '"')
    for mark in SINGLE_QUOTE_MARKS:
        out = func.replace(out, mark, "'")
    return out


def _search(session: Session, text: str, accounts: dict[int, Account]) -> ColumnElement[bool]:
    """The row's action, description or notes, its security's name (the report's, or the one the
    UI shows), symbol or number, or its account's name contains `text`, ignoring case and how
    quote marks are spelled."""
    needle = normalize_text(text).lower()
    fields = [Transaction.raw_action, Transaction.raw_description, Transaction.notes,
              Security.name, Security.symbol, Security.tase_number]  # fmt: skip
    traded = select(Transaction.security_id).where(Transaction.account_id.in_(list(accounts)))
    securities = session.scalars(select(Security).where(Security.id.in_(traded))).all()
    named = [a.id for a in accounts.values() if needle in normalize_text(a.display_name).lower()]
    return or_(
        *(func.lower(_quotes_normalized(f)).contains(needle, autoescape=True) for f in fields),
        Transaction.account_id.in_(named),
        Transaction.security_id.in_(shown_as(securities, plain_name(text).lower())),
    )


def _pairs(session: Session, page: list[Transaction], account_ids: list[int]) -> set[str]:
    """The refs of the page's transfers whose other side is in tik and still matches."""
    refs = {t.transfer_ref for t in page if t.type in TRANSFERS | CASH_MOVES and t.transfer_ref}
    if not refs:
        return set()
    sides = session.scalars(
        select(Transaction).where(
            Transaction.transfer_ref.in_(refs), Transaction.account_id.in_(account_ids)
        )
    ).all()
    return cancelled_pairs(sides)


def _crossings(
    session: Session, page: list[Transaction], pairs: set[str], accounts: dict[int, Account]
) -> dict[int, GroupCrossingOut]:
    """For each paired row of the page whose two sides are in different portfolio groups: from
    which group the money or units went to which (each group counts its side as a flow)."""
    refs = {t.transfer_ref for t in page if t.transfer_ref in pairs}
    if not refs:
        return {}
    sides: dict[str, list[Transaction]] = {}
    for t in session.scalars(
        select(Transaction).where(
            Transaction.transfer_ref.in_(refs), Transaction.account_id.in_(list(accounts))
        )
    ):
        assert t.transfer_ref is not None
        sides.setdefault(t.transfer_ref, []).append(t)
    found: dict[int, GroupCrossingOut] = {}
    for t in page:
        for other in sides.get(t.transfer_ref or "", []):
            if other.id == t.id:
                continue
            mine, theirs = accounts[t.account_id].group, accounts[other.account_id].group
            if mine is not theirs:
                went_out = t.type in (
                    TransactionType.SECURITY_TRANSFER_OUT,
                    TransactionType.CASH_WITHDRAWAL,
                )
                found[t.id] = GroupCrossingOut(
                    from_group=mine if went_out else theirs, to_group=theirs if went_out else mine
                )
    return found


@router.get("/transactions", operation_id="listTransactions")
def list_transactions(
    session: SessionDep,
    settings: SettingsDep,
    portfolio: PortfolioDep,
    account_id: Id | None = None,
    security_id: Id | None = None,
    types: Annotated[list[TransactionType] | None, Query(alias="type")] = None,
    property_items: Annotated[
        list[PropertyItem] | None,
        Query(alias="property_item", description="a property's rows of these kinds"),
    ] = None,
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
    q: Annotated[
        str | None,
        Query(
            max_length=MAX_SEARCH,
            description="text in the action, description, notes, security or account name",
        ),
    ] = None,
    external: Annotated[
        bool | None,
        Query(description="true: only money into or out of the portfolio; false: only internal"),
    ] = None,
    order: Literal["desc", "asc"] = "desc",
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 100,
) -> TransactionPage:
    return transactions_page(
        session, settings.db_url, portfolio, account_id, security_id, types, property_items,
        date_from, date_to, q, external, order, page, page_size,
    )  # fmt: skip


def transactions_page(
    session: Session,
    db_url: str,
    portfolio: Portfolio,
    account_id: int | None,
    security_id: int | None,
    types: list[TransactionType] | None,
    property_items: list[PropertyItem] | None,
    date_from: date | None,
    date_to: date | None,
    q: str | None,
    external: bool | None,
    order: Literal["desc", "asc"],
    page: int,
    page_size: int,
) -> TransactionPage:
    """What the route answers, for the connector's `list_transactions` too."""
    # Read first, before anything the totals are built from (the accounts too), so a write
    # during the request can only make a cached entry look older than it is.
    version = version_of(db_url, session)
    accounts = {a.id: a for a in session.scalars(portfolio_accounts(portfolio.id))}
    if account_id is not None:
        chosen = session.get(Account, account_id)
        if chosen is None or chosen.portfolio_id != portfolio.id:
            raise not_found("account", account_id)
    if date_from and date_to and date_from > date_to:
        raise ApiError(422, "bad_range", "from is after to")
    listed = [i for i in accounts if account_id is None or i == account_id]
    where: list[ColumnElement[bool]] = [Transaction.account_id.in_(listed)]
    if security_id is not None:
        where.append(Transaction.security_id == security_id)
    if types:  # a property's rows are told apart by what they are: its rent is no dividend
        where.append(Transaction.type.in_(types))
        where.append(Transaction.property_item.is_(None))
    if property_items:
        where.append(Transaction.property_item.in_(property_items))
    if date_from:
        where.append(Transaction.value_date >= date_from)
    if date_to:
        where.append(Transaction.value_date <= date_to)
    if external is not None:
        crosses = _external(accounts)
        where.append(crosses if external else ~crosses)
    if q and q.strip():
        where.append(_search(session, q, accounts))
    newest = order == "desc"
    # The totals (and the count) depend on the filters and the data, never on the order or the
    # page. The data version (read above) moves on every committed write to the database (rows,
    # accounts, prices, rates), from any process: SQLite's file change counter counts each
    # commit. A backend without such a token ("static") is never cached.
    key = (
        db_url, portfolio.id, version, account_id, security_id,
        tuple(sorted(t.value for t in types)) if types else None,
        tuple(sorted(i.value for i in property_items)) if property_items else None,
        date_from, date_to,
        q.strip() if q and q.strip() else None, external,
    )  # fmt: skip
    cached = _cached_totals(key) if version != "static" else None
    statement = (
        select(Transaction)
        .outerjoin(Security, Security.id == Transaction.security_id)
        .where(*where)
        .order_by(
            Transaction.value_date.desc() if newest else Transaction.value_date.asc(),
            Transaction.id.desc() if newest else Transaction.id.asc(),
        )
    )
    market = Market(session, portfolio.id)
    bought = _bought(session, accounts)
    if cached is not None:  # only the page's rows are read
        count, summed = cached
        shown = list(
            session.scalars(statement.limit(page_size).offset((page - 1) * page_size)).all()
        )
    else:
        rows = session.scalars(statement).all()
        count = len(rows)
        summed = totals([counted(t, bought.get(t.account_id)) for t in rows], accounts, market)
        if version != "static":
            _remember_totals(key, (count, summed))
        shown = list(rows[(page - 1) * page_size : page * page_size])
    imported = select(Import.id, Import.file_name).where(
        Import.id.in_({t.import_id for t in shown}),
        # A row tik derived comes from no file: its import's name is internal.
        or_(Import.parser_version.is_(None), Import.parser_version.not_in(DERIVED_PARSERS)),
    )
    files: dict[int, str] = dict(session.execute(imported).all())
    pairs = _pairs(session, shown, list(accounts))
    crossings = _crossings(session, shown, pairs, accounts)
    items = [
        transaction_out(
            t,
            accounts[t.account_id],
            market,
            files.get(t.import_id),
            t.transfer_ref in pairs,
            crossings.get(t.id),
            bought.get(t.account_id),
        )
        for t in shown
    ]
    return TransactionPage(
        items=items,
        total=count,
        page=page,
        page_size=page_size,
        totals=summed,
    )
