"""`GET /api/securities` builds every security's details in a fixed number of queries (old#550), and
answers what the per-security code it replaced did."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from tik.api.main import create_app
from tik.api.routes.securities import _latest_prices
from tik.db.enums import (
    ClaimField,
    ClaimStatus,
    ImportStatus,
    PriceSource,
    PriceUnit,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Import,
    Portfolio,
    Price,
    Security,
    SecurityClaim,
    SecurityClaimSource,
    Transaction,
)
from tik.db.session import Database
from tik.ingest.claims import open_claims
from tik.marketdata.catalog import catalog
from tik.marketdata.names import display_names
from tik.marketdata.other_listings import other_listings
from tik.marketdata.prices import ticker_for
from tik.marketdata.refresh import first_needed_days
from tik.marketdata.report_tickers import _FEE, IBKR_EXCHANGES, NAME_COLUMN, _yahoo, from_name
from tik.reconcile.early_reports import early_cuts, not_early

from ..analytics.helpers import Book

pytestmark = pytest.mark.postgres  # a main page


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


def database(client: TestClient) -> Database:
    client.get("/api/portfolios")  # opens (and migrates) the database
    db: Database = client.app.state.database  # type: ignore[attr-defined]
    return db


def _trade(b: Book, account: Account, sec: Security, day: date, raw: dict[str, object],
           currency: str = "ILS") -> None:  # fmt: skip
    of_trades = Import.report_kind == ReportKind.TRANSACTIONS
    imp = b.session.scalar(select(Import.id).where(Import.account_id == account.id, of_trades))
    assert imp is not None
    b.session.add(Transaction(
        account_id=account.id, import_id=imp, security_id=sec.id,
        fingerprint=f"{sec.id}-{day}-{len(raw)}-{account.id}", value_date=day,
        type=TransactionType.BUY, raw_action="x", quantity=D(1), currency=currency,
        amount_ccy=D(-10), commission=D(0), raw_json=raw,
    ))  # fmt: skip


def _price(session: Session, sec: Security, day: date, source: PriceSource) -> None:
    session.add(Price(security_id=sec.id, date=day, source=source, close=D("12.5"),
                      currency="ILS", unit=PriceUnit.MAJOR))  # fmt: skip


def build(session: Session, groups: int) -> Book:
    """A portfolio with about 8 securities per group, of every kind the list treats apart: a
    catalog ETF, a Funder fund, a coin, a foreign fund named by its code, one named by an FX fee
    row (alone that day, and not), one an IBKR trade names, one with a ticker set, one only a
    holdings report has (and one only an early report has), other-listing prices before and
    after the portfolio's first day, a pending claim and a kept one, and another portfolio's
    earlier holding."""
    b = Book(session)
    second = b.add_account("Second")
    b._imports = {
        second.id: session.scalar(select(Import.id).where(Import.account_id == second.id))
    }
    holdings = Import(portfolio_id=b.portfolio.id, account_id=second.id, file_name="h",
                      file_sha256="h" * 64, raw_path="x", imported_at=datetime.now(UTC),
                      status=ImportStatus.COMMITTED, report_kind=ReportKind.HOLDINGS,
                      period_from=date(2023, 6, 30), period_to=date(2023, 6, 30))  # fmt: skip
    session.add(holdings)
    other = Portfolio(name=f"Other{groups}")
    session.add(other)
    session.flush()
    mine = b.portfolio
    b.portfolio = other
    theirs = b.add_account("Theirs")
    b.portfolio = mine
    numbers = iter(range(9_000_000 + groups * 1000, 9_001_000 + groups * 1000))
    cat_number = list(catalog())[groups]  # one per portfolio: securities are shared
    for g in range(groups):
        day = date(2024, 2, 1) + timedelta(days=g)
        listed = b.security(cat_number if g == 0 else str(next(numbers)), {day: D("10.5")})
        b.add(b.account, listed, day, TransactionType.BUY, "1", "-10")
        _price(session, listed, day + timedelta(days=3), PriceSource.FUNDER)
        _price(session, listed, day + timedelta(days=3), PriceSource.YFINANCE)
        for back in (400, 1, -5, -9):  # before the portfolio's start, and after
            _price(session, listed, day - timedelta(days=back), PriceSource.OTHER_LISTING)
        fund = b.security(str(next(numbers)), {})
        b.add(second, fund, day, TransactionType.BUY, "1", "-10")
        b.add(theirs, fund, date(2019, 1, 1), TransactionType.BUY, "1", "-10")
        _price(session, fund, date(2019, 3, 1), PriceSource.OTHER_LISTING)
        _price(session, fund, day + timedelta(days=1), PriceSource.OTHER_LISTING)
        coin = Security(symbol=f"C{groups}-{g}", name=f"Coin {groups}-{g}", currency="USD",
                        price_unit=PriceUnit.CRYPTO, kind=SecurityKind.CRYPTO)  # fmt: skip
        coded = Security(name=f"A{groups}{g:02d} LN", currency="USD", price_unit=PriceUnit.MAJOR,
                         kind=SecurityKind.ETF)  # fmt: skip
        fee_alone = Security(name=f"LONG FUND {groups}-{g}", currency="USD",
                             price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
        fee_shared = Security(name=f"SHARED FUND {groups}-{g}", currency="USD",
                              price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
        ibkr = Security(symbol=f"IB{groups}-{g}", name=f"Ibkr {groups}-{g}", currency="USD",
                        price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
        set_ = Security(name=f"Set {groups}-{g}", currency="USD", price_unit=PriceUnit.MAJOR,
                        kind=SecurityKind.STOCK, ticker=f"S{groups}-{g}")  # fmt: skip
        reported = Security(tase_number=str(next(numbers)), name=f"Reported {groups}-{g}",
                            currency="ILS", price_unit=PriceUnit.MAJOR,
                            kind=SecurityKind.STOCK)  # fmt: skip
        early = Security(name=f"Early {groups}-{g}", currency="EUR", price_unit=PriceUnit.MAJOR,
                         kind=SecurityKind.STOCK)  # fmt: skip
        cash = Security(name=f"Cash {groups}-{g}", currency="ILS", price_unit=PriceUnit.MAJOR,
                        kind=SecurityKind.CASH)  # fmt: skip
        session.add_all([coin, coded, fee_alone, fee_shared, ibkr, set_, reported, early, cash])
        session.flush()
        fee = f"commission.1.{NAME_COLUMN}"
        _trade(b, b.account, coin, day, {})
        _trade(b, b.account, coded, day, {}, "USD")
        _trade(b, second, fee_alone, day, {fee: f"ע.מטחLF{g:02d} GY"}, "EUR")
        _trade(b, second, fee_shared, day, {fee: f"ע.מטחSF{g:02d} LN"}, "USD")
        _trade(
            b, second, ibkr, day, {"symbol": f"IB{groups}X{g}", "listingExchange": "LSEETF"}, "USD"
        )
        _trade(b, b.account, set_, day, {}, "USD")
        _trade(b, b.account, cash, day, {})
        session.add(
            HoldingsSnapshot(
                account_id=b.account.id,
                import_id=holdings.id,
                as_of=day,
                security_id=reported.id,
                quantity=D(1),
            )
        )
        session.add(HoldingsSnapshot(account_id=second.id, import_id=holdings.id,
                                     as_of=date(2023, 6, 30), security_id=early.id,
                                     quantity=D(1)))  # fmt: skip
        _price(session, reported, day, PriceSource.OTHER_LISTING)
        _price(session, early, date(2023, 9, 1), PriceSource.OTHER_LISTING)  # only cut reports
        if g == 0:  # the account's latest report: its anchor, so the 2023 ones are early
            session.add(HoldingsSnapshot(account_id=second.id, import_id=holdings.id,
                                         as_of=date(2025, 6, 30), security_id=fund.id,
                                         quantity=D(1)))  # fmt: skip
        claim = SecurityClaim(security_id=coded.id, field=ClaimField.CURRENCY, value="GBP",
                              status=ClaimStatus.PENDING, created_at=datetime.now(UTC))  # fmt: skip
        session.add(claim)
        session.flush()
        imp = session.scalar(select(Import.id).where(Import.account_id == b.account.id))
        assert imp is not None
        session.add(SecurityClaimSource(claim_id=claim.id, import_id=imp))
        kept = SecurityClaim(security_id=coded.id, field=ClaimField.CURRENCY, value="CHF",
                             status=ClaimStatus.KEPT, created_at=datetime.now(UTC),
                             answered_at=datetime.now(UTC))  # fmt: skip
        session.add(kept)
        session.flush()
        session.add(SecurityClaimSource(claim_id=kept.id, import_id=imp))
    session.commit()
    return b


# The code the list ran per security before old#550, kept as the reference the new one must match.


def _old_report_ticker(session: Session, security: Security) -> str | None:
    if security.price_unit is PriceUnit.CRYPTO or security.currency == "ILS":
        return None
    if (ticker := from_name(security.name)) is not None:
        return ticker
    found: Counter[str] = Counter()
    for t in session.scalars(select(Transaction).where(Transaction.security_id == security.id)):
        raw = t.raw_json or {}
        suffix = IBKR_EXCHANGES.get(str(raw.get("listingExchange")))
        if raw.get("symbol") and suffix is not None:
            found[f"{raw['symbol']}{suffix}"] += 1
            continue
        fees = [str(v) for k, v in raw.items()
                if k.startswith("commission") and k.endswith(f".{NAME_COLUMN}")]  # fmt: skip
        alone = session.scalar(select(func.count()).where(
            Transaction.account_id == t.account_id, Transaction.value_date == t.value_date,
            Transaction.currency == t.currency,
            Transaction.type.in_((TransactionType.BUY, TransactionType.SELL)))) == 1  # fmt: skip
        match = _FEE.match(fees[0].strip()) if len(fees) == 1 and alone else None
        if match and (ticker := _yahoo(*match.groups())) is not None:
            found[ticker] += 1
    return next(iter(found)) if len(found) == 1 else None


def _old_first_needed_day(session: Session, security: Security, portfolio_id: int) -> date | None:
    in_scope = select(Account.id).where(Account.portfolio_id == portfolio_id)
    counted = not_early(early_cuts(session, portfolio_id))
    days = [
        session.scalar(select(func.min(Transaction.value_date)).where(
            Transaction.security_id == security.id, Transaction.account_id.in_(in_scope))),
        session.scalar(select(func.min(HoldingsSnapshot.as_of)).where(
            HoldingsSnapshot.security_id == security.id, counted,
            HoldingsSnapshot.account_id.in_(in_scope))),
    ]  # fmt: skip
    accounts = {
        *session.scalars(select(Transaction.account_id).distinct().where(
            Transaction.security_id == security.id, Transaction.account_id.in_(in_scope))),
        *session.scalars(select(HoldingsSnapshot.account_id).distinct().where(
            HoldingsSnapshot.security_id == security.id, counted,
            HoldingsSnapshot.account_id.in_(in_scope))),
    }  # fmt: skip
    start = session.scalar(select(func.min(Import.period_from)).where(
        Import.account_id.in_(accounts), Import.report_kind == ReportKind.TRANSACTIONS,
        Import.status == ImportStatus.COMMITTED))  # fmt: skip
    if start is not None:
        days.append(start - timedelta(days=1))
    return min((d for d in days if d is not None), default=None)


def _old_list(session: Session, portfolio_id: int, ids: list[int]) -> list[dict[str, object]]:
    latest = _latest_prices(session, set(ids))
    checked = open_claims(session, portfolio_id)
    disputed = {c.security_id for c in checked}  # `build` gives these a kept currency too
    out = []
    for security in session.scalars(select(Security).where(Security.id.in_(ids))
                                    .order_by(Security.id)):  # fmt: skip
        if security.kind is SecurityKind.CASH:
            continue
        current = ticker_for(security)
        if current is None:
            ticker = _old_report_ticker(session, security)
            origin = "reports" if ticker else None
        elif security.ticker:
            ticker, origin = current, "set"
        else:
            ticker = current
            origin = (
                "catalog" if catalog().get(security.tase_number or "") == current else "default"
            )
        needed = _old_first_needed_day(session, security, portfolio_id)
        span: tuple[date | None, date | None] = (None, None)
        if needed is not None:
            span = session.execute(select(func.min(Price.date), func.max(Price.date)).where(
                Price.security_id == security.id, Price.source == PriceSource.OTHER_LISTING,
                Price.date >= needed)).one()  # fmt: skip
        listing = other_listings().get(ticker or "")
        last = latest.get(security.id)
        out.append({
            "id": security.id, "name": security.name,
            "display_names": asdict(display_names(security)), "tase_number": security.tase_number,
            "isin": security.isin, "symbol": security.symbol, "kind": security.kind.value,
            "currency": security.currency,
            "currency_source": None if security.currency is None or security.currency_source is None
            else security.currency_source.value,
            "price_unit": security.price_unit.value, "ticker": ticker, "ticker_origin": origin,
            "no_ticker": security.no_ticker,
            "unit_changed": False,  # no refresh ran
            "last_price_date": last.day.isoformat() if last else None,
            "last_price_sources": [s.value for s in last.sources] if last else [],
            "last_price": str(last.price.close) if last else None,
            "last_price_unit": last.price.unit.value if last else None,
            "last_price_currency": last.price.currency if last else None,
            "abroad_prices": None if span[0] is None or span[1] is None else {
                "first": span[0].isoformat(), "last": span[1].isoformat(),
                "place": listing.place if listing else None},
            "checked": [{"field": c.field.value, "value": c.value} for c in checked
                        if c.security_id == security.id],
            "overruled_currencies": ["CHF"] if security.id in disputed else [],
        })  # fmt: skip
    return out


def _listed(client: TestClient, db: Database, portfolio: int) -> tuple[list[object], int]:
    statements: list[str] = []

    def count(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        statements.append(statement)

    event.listen(db.engine, "before_cursor_execute", count)
    try:
        resp = client.get("/api/securities", headers={"X-Tik-Portfolio": str(portfolio)})
    finally:
        event.remove(db.engine, "before_cursor_execute", count)
    assert resp.status_code == 200, resp.text
    listed: list[object] = resp.json()
    return listed, len(statements)


def test_the_list_answers_as_before_in_a_fixed_number_of_queries(client: TestClient) -> None:
    db = database(client)
    with db.sessions() as session:
        small = build(session, 2).portfolio.id
        large = build(session, 12).portfolio.id  # 120 securities
        assert early_cuts(session, large)  # the "early" securities' reports are cut
    few, few_queries = _listed(client, db, small)
    many, many_queries = _listed(client, db, large)
    assert len(few) == 20 and len(many) == 120
    assert many_queries == few_queries, (few_queries, many_queries)
    assert many_queries <= 25, many_queries
    with db.sessions() as session:
        for portfolio, listed in ((small, few), (large, many)):
            ids = [s["id"] for s in listed]  # type: ignore[index]
            ids += list(session.scalars(select(Security.id).where(
                Security.kind == SecurityKind.CASH)))  # fmt: skip
            assert listed == _old_list(session, portfolio, ids)
    # The data reaches every branch: each origin, an FX fee alone and not, the abroad span from
    # the portfolio's own first day, and the claims.
    rows: list[dict[str, object]] = many  # type: ignore[assignment]
    origins = Counter(r["ticker_origin"] for r in rows)
    assert set(origins) == {"set", "catalog", "default", "reports", None}, origins
    tickers = {r["name"]: r["ticker"] for r in rows}
    assert tickers["LONG FUND 12-3"] == "LF03.DE" and tickers["SHARED FUND 12-3"] is None
    assert tickers["Ibkr 12-3"] == "IB12X3.L" and tickers["A1203 LN"] == "A1203.L"
    spans = [r["abroad_prices"] for r in rows if r["abroad_prices"]]
    assert len(spans) == 36, len(spans)  # the listed ETF, the fund and the reported one, per group
    assert sum(1 for r in rows if r["checked"]) == 12
    # An early report needs no price: its security shows none of the prices from its day on.
    assert all(r["abroad_prices"] is None for r in rows if str(r["name"]).startswith("Early"))


def test_a_security_is_named_as_the_lists_name_it(client: TestClient) -> None:
    """An ETF in both languages, a share in Hebrew, and a security outside every list by its
    report's name; the report's name is always there too."""
    with database(client).sessions() as session:
        b = Book(session)
        for number, name in (("1146356", "KSM 125"), ("230011", "BEZEQ"), ("9000001", "OTHER")):
            sec = b.security(number, {date(2025, 1, 10): D("10")})
            sec.name = name
            b.add(b.account, sec, date(2025, 1, 10), TransactionType.BUY, "1", "-10")
        session.commit()
        portfolio = b.portfolio.id
    listed = client.get("/api/securities", headers={"X-Tik-Portfolio": str(portfolio)}).json()
    names = {s["name"]: s["display_names"] for s in listed}
    assert names["KSM 125"]["he"].endswith('ת"א 125') and names["KSM 125"]["en"].endswith("IL")
    assert names["BEZEQ"] == {"he": "בזק", "en": "BEZEQ"}
    assert names["OTHER"] == {"he": "OTHER", "en": "OTHER"}


def test_first_needed_days_leaves_out_a_security_with_no_day(client: TestClient) -> None:
    """No securities, or one only another portfolio holds: nothing (`first_needed_day`'s None)."""
    db = database(client)
    with db.sessions() as session:
        b = Book(session)
        sec = b.security("7777777", {})
        b.add(b.account, sec, date(2024, 5, 1), TransactionType.BUY, "1", "-10")
        nobody = Portfolio(name="Nobody")
        session.add(nobody)
        session.commit()
        assert first_needed_days(session, [], b.portfolio.id) == {}
        assert first_needed_days(session, [sec.id], nobody.id) == {}
        assert first_needed_days(session, [sec.id], b.portfolio.id) == {sec.id: date(2023, 12, 31)}
