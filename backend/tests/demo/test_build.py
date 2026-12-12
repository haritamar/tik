"""`tik demo build` (#46): the demo's own rows and files, and nobody else's."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik import access
from tik.api.main import create_app
from tik.cli import main
from tik.config import Settings, get_settings
from tik.db.base import Base
from tik.db.enums import (
    AccountKind,
    CashModel,
    CurrencySource,
    ErrorKind,
    FeedbackStatus,
    FxSource,
    ImportStatus,
    Institution,
    PriceSource,
    PriceUnit,
    ReportKind,
    SecurityKind,
    SplitSource,
    TransactionType,
)
from tik.db.migrate import migrate
from tik.db.models import (
    Account,
    Cpi,
    ErrorLog,
    FxRate,
    Import,
    Portfolio,
    Price,
    PriceFile,
    Security,
    SecuritySplit,
    Transaction,
)
from tik.db.session import Database, open_database
from tik.demo import build
from tik.demo.build import DemoError, StoredBook, build_demo
from tik.demo.catalog import BTC, FUND, SP500, VWRA, WORLD
from tik.demo.delete import KEPT, NotADemoError, _rows_of, delete_portfolio
from tik.demo.generate import generate
from tik.demo.ledger import Book, Demo, Standins
from tik.ingest.raw_store import raw_store

TODAY = date(2026, 11, 18)


@pytest.fixture
def settings() -> Settings:
    found = get_settings()
    migrate(found)
    return found


@pytest.fixture
def db(settings: Settings) -> Iterator[Database]:
    found = open_database(settings)
    yield found
    found.close()


def bank_only(today: date, book: Book) -> Demo:
    """The bank's files and the fund's prices: what a test of the swap needs, in a second."""
    demo = generate(today, book)
    return replace(
        demo,
        accounts=[a for a in demo.accounts if a.key == "bank"],
        files=[f for f in demo.files if f.account == "bank"],
        arrivals=[],
        quiet=[],
        closed=[],
    )


@pytest.fixture
def small(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build, "generate", bank_only)


def rows(session: Session, portfolio_id: int) -> dict[str, int]:
    """How many rows of each table are a portfolio's, where there are any."""
    found = {}
    for table in Base.metadata.sorted_tables:
        theirs = _rows_of(table, portfolio_id)
        if theirs is not None and (n := session.scalar(select(func.count()).where(theirs))):
            found[table.name] = n
    return found


def own_portfolio(session: Session, settings: Settings, name: str, data: bytes) -> int:
    """A user's portfolio with an import of `data` and a trade in a security the demo holds."""
    portfolio = Portfolio(name=name)
    security = session.scalar(select(Security).where(Security.tase_number == SP500.key))
    if security is None:
        security = Security(
            tase_number=SP500.key,
            name="a fund",
            currency="ILS",
            currency_source=CurrencySource.REPORT,
            price_unit=PriceUnit.AGOROT,
            kind=SecurityKind.ETF,
        )
    session.add_all([portfolio, security])
    session.flush()
    account = Account(
        portfolio_id=portfolio.id,
        institution=Institution.OTSAR,
        display_name="mine",
        account_kind=AccountKind.BANK_SECURITIES,
        cash_model=CashModel.OUTSIDE,
        base_currency="ILS",
    )
    session.add(account)
    session.flush()
    key = raw_store(settings).put(data, ".xls")
    imp = Import(
        portfolio_id=portfolio.id,
        account_id=account.id,
        institution=Institution.OTSAR,
        report_kind=ReportKind.TRANSACTIONS,
        file_name="mine.xls",
        file_sha256=key[:64],
        raw_path=key,
        imported_at=datetime.now(UTC),
        parser_version="test",
        status=ImportStatus.COMMITTED,
    )
    session.add(imp)
    session.flush()
    session.add(
        Transaction(
            account_id=account.id,
            import_id=imp.id,
            security_id=security.id,
            fingerprint="mine",
            trade_date=TODAY,
            value_date=TODAY,
            type=TransactionType.BUY,
            raw_action="קניה",
            quantity=Decimal(1),
            price=Decimal(200000),
            price_unit=PriceUnit.AGOROT,
            currency="ILS",
            amount_ccy=Decimal(-2000),
            amount_ils=Decimal(-2000),
            raw_json={},
        )
    )
    session.commit()
    return portfolio.id


def visible(session: Session) -> list[tuple[int, bool]]:
    user = access.local_user(session)
    return [(p.id, p.is_demo) for p, _ in access.portfolios(session, user)]


def test_every_page_of_the_demo_has_data(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = build_demo(db.sessions, settings, TODAY)
    assert built.without_prices == 11  # a new database has no stored prices
    monkeypatch.setattr("tik.api.routes.datahealth.local_today", lambda: TODAY)
    with TestClient(create_app()) as client:
        headers = {"X-Tik-Portfolio": str(built.portfolio_id)}

        def get(path: str, **params: Any) -> Any:
            answer = client.get(f"/api/{path}", params=params, headers=headers)
            assert answer.status_code == 200, (path, answer.text)
            return answer.json()

        assert [p["name"] for p in client.get("/api/portfolios").json()] == ["Demo"]
        end = TODAY.isoformat()
        # Home and Returns: every account is valued, in both groups.
        lines = get("analytics/summary", end=end)["lines"]
        assert {"investments", "retirement"} <= {line["group"] for line in lines}
        for group, count in (("investments", 5), ("retirement", 4)):
            found = get("analytics/summary", end=end, group=group)["lines"]
            accounts = [line for line in found if line["account_id"] is not None]
            assert len(accounts) == count
            assert all(a["nominal"] is not None and a["real"] is not None for a in accounts)
            assert sum(float(a["value"]) > 0 for a in accounts) >= count - 1  # one is closed
            assert get("analytics/value-series", end=end, group=group, freq="month")
            assert get("analytics/costs", end=end, group=group)["rows"]
            assert get("analytics/allocation", day=end, group=group)["holdings"]
        years = get("analytics/returns", end=end, by="year")["rows"]
        assert all(abs(r["mwr"]["rate"]) < 2 for r in years if r["mwr"])  # plausible, every year
        assert len(get("analytics/returns", end=end, by="security")["rows"]) == 12
        # Data Health: the reports agree; one statement is overdue and one transfer is asked about.
        health = get("health/accounts")
        assert [a["status"] for a in health] == ["ok"] * 9
        assert [a["messages"] for a in health] == [[]] * 9
        transfers = get("health/transfers")
        assert len(transfers["unmatched"]) == 1 and len(transfers["answered"]) == 2
        assert transfers["pairs"] == transfers["arrivals"] == transfers["cash_pairs"] == []
        assert len(get("health/quiet/confirmed")) == 1 and get("health/quiet") == []
        assert [c["answer"] for c in get("health/closed")] == ["closed"]
        assert get("health/open-counts")["questions"] >= 1
        # Data, and each security's details.
        assert get("transactions")["total"] > 600
        assert len(get("imports")) >= 45
        securities = get("securities")
        assert len(securities) == 12
        for security in securities:
            if security["kind"] != "crypto":
                get(f"securities/{security['id']}/fund")
            get(f"securities/{security['id']}/splits")
            assert get("analytics/value-series", end=end, security_id=security["id"])


def test_the_command_builds_and_says_what_was_invented(
    small: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["demo", "build"]) == 0
    out = capsys.readouterr().out
    assert "invented report(s) imported" in out and "tik refresh-market-data" in out


def test_the_command_needs_a_writable_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("tik.cli._writable_database", lambda action: print(action))
    assert main(["demo", "build"]) == 1
    assert "build the demo" in capsys.readouterr().out


def test_two_builds_on_a_day_are_the_same(db: Database, settings: Settings, small: None) -> None:
    def content(session: Session) -> list[Any]:
        return [
            tuple(r)
            for r in session.execute(
                select(
                    Transaction.value_date,
                    Transaction.security_id,
                    Transaction.type,
                    Transaction.quantity,
                    Transaction.amount_ccy,
                ).order_by(Transaction.id)
            )
        ]

    build_demo(db.sessions, settings, TODAY)
    with db.sessions() as session:
        first = content(session)
    build_demo(db.sessions, settings, TODAY)
    with db.sessions() as session:
        assert first and content(session) == first


def test_a_rebuild_leaves_nothing_of_the_old_demo(
    db: Database, settings: Settings, small: None
) -> None:
    old = build_demo(db.sessions, settings, TODAY - timedelta(days=40)).portfolio_id
    store = raw_store(settings)
    before = set(store.list())
    new = build_demo(db.sessions, settings, TODAY).portfolio_id
    with db.sessions() as session:
        assert visible(session) == [(new, True)]
        assert rows(session, old) == {}
        assert {"accounts", "imports", "transactions", "price_files"} <= rows(session, new).keys()
        imports = set(session.scalars(select(Import.raw_path)))
        files = {f"{sha}.csv" for sha in session.scalars(select(PriceFile.sha256))}
        assert set(store.list()) == imports | files  # the old one's are gone, the new one's kept
        assert before - (imports | files)
        # The invented fund's stored prices are the new file's alone.
        days = session.scalars(select(Price.date).where(Price.source == PriceSource.MAYA_FILE))
        assert min(days) >= date(2021, 12, 1)


def test_a_users_portfolios_stay_as_they_are(db: Database, settings: Settings, small: None) -> None:
    """Also one named "Demo", one with the same file the demo imports, and its raw copy."""
    shared = next(
        f.data for f in bank_only(TODAY, Standins()).files if f.name.startswith("otsar-tr")
    )
    with db.sessions() as session:
        ids = [
            own_portfolio(session, settings, "Demo", shared),
            own_portfolio(session, settings, "Dana", b"another file"),
        ]
        before = [rows(session, i) for i in ids]
        keys = set(session.scalars(select(Import.raw_path)))
    first = build_demo(db.sessions, settings, TODAY).portfolio_id
    second = build_demo(db.sessions, settings, TODAY - timedelta(days=1)).portfolio_id
    assert first != second
    with db.sessions() as session:
        assert visible(session) == [(ids[0], False), (ids[1], False), (second, True)]
        assert [rows(session, i) for i in ids] == before
        assert keys <= set(raw_store(settings).list())
        user = access.local_user(session)
        mine = access.find_portfolio(session, user, "Demo")
        assert mine is not None and mine.id == ids[0]


def test_the_demos_name_is_free(db: Database, settings: Settings, small: None) -> None:
    build_demo(db.sessions, settings, TODAY)
    with db.sessions() as session:
        user = access.local_user(session)
        assert not access.name_taken(session, user, build.NAME)
        assert access.find_portfolio(session, user, build.NAME) is None


def stopping(monkeypatch: pytest.MonkeyPatch, name: str, error: BaseException) -> None:
    def stop(*args: object) -> None:
        raise error

    monkeypatch.setattr(build, name, stop)


@pytest.mark.parametrize("error", [DemoError("broken"), KeyboardInterrupt()], ids=["bug", "ctrl-c"])
def test_a_build_that_stops_leaves_the_old_demo(
    db: Database,
    settings: Settings,
    small: None,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
) -> None:
    old = build_demo(db.sessions, settings, TODAY).portfolio_id
    files = set(raw_store(settings).list())
    seen: list[list[tuple[int, bool]]] = []

    def stop(session: Session, ids: dict[str, int]) -> None:
        seen.append(visible(session))  # every row of the new one is there by now
        assert session.scalar(select(func.count()).select_from(Portfolio)) == 2
        raise error

    monkeypatch.setattr(build, "_check", stop)
    with pytest.raises(type(error)):
        build_demo(db.sessions, settings, TODAY - timedelta(days=1))
    assert seen == [[(old, True)]]  # no one saw the half-built one
    with db.sessions() as session:
        assert list(session.scalars(select(Portfolio.id))) == [old]
        assert visible(session) == [(old, True)]
        kept = set(session.scalars(select(Import.raw_path)))
    assert kept <= set(raw_store(settings).list()) <= files


def test_a_hidden_portfolio_opens_for_nobody(db: Database) -> None:
    with db.sessions() as session:
        hidden = Portfolio(name="building", hidden_since=datetime.now(UTC))
        session.add(hidden)
        session.commit()
        hidden_id = hidden.id
        assert access.role_in(session, access.local_user(session), hidden_id) is None
    with TestClient(create_app()) as client:
        assert client.get("/api/portfolios").json() == []
        answer = client.get("/api/accounts", headers={"X-Tik-Portfolio": str(hidden_id)})
        assert answer.status_code in (403, 404)


def test_an_interrupt_after_the_swap_keeps_the_new_demo(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = build_demo(db.sessions, settings, TODAY).portfolio_id
    swap = build._swap

    def interrupted(session: Session, portfolio_id: int) -> list[int]:
        swap(session, portfolio_id)
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(build, "_swap", interrupted)
        with pytest.raises(KeyboardInterrupt):
            build_demo(db.sessions, settings, TODAY)
    with db.sessions() as session:
        [(new, is_demo)] = visible(session)
        assert new != old and is_demo
        # The replaced one is still there, hidden, until a build finds it old enough.
        left = session.get_one(Portfolio, old)
        assert left.hidden_since is not None
        left.hidden_since -= timedelta(hours=2)
        session.commit()
    build_demo(db.sessions, settings, TODAY)
    with db.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Portfolio)) == 1


def test_a_build_leaves_another_one_at_work_alone(
    db: Database, settings: Settings, small: None
) -> None:
    with db.sessions() as session:
        session.add(Portfolio(name="Demo", hidden_since=datetime.now(UTC)))
        session.commit()
    build_demo(db.sessions, settings, TODAY)
    with db.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Portfolio)) == 2


def test_only_a_demo_can_be_deleted(db: Database, settings: Settings) -> None:
    with db.sessions() as session:
        mine = own_portfolio(session, settings, "Demo", b"mine")
        before = rows(session, mine)
        with pytest.raises(NotADemoError):
            delete_portfolio(session, settings, mine)
        assert rows(session, mine) == before
        delete_portfolio(session, settings, 12345)  # gone already: nothing to do


def test_deleting_covers_every_table_that_points_at_a_portfolio() -> None:
    """A new table tied to portfolios, accounts or imports is deleted from without being listed."""
    scoped = {t.name for t in Base.metadata.sorted_tables if _rows_of(t, 1) is not None}
    for table in Base.metadata.sorted_tables:
        parents = {key.column.table.name for key in table.foreign_keys}
        assert (table.name in scoped) == bool(parents & scoped) or table.name == "portfolios"
    assert scoped > KEPT and "securities" not in scoped and "prices" not in scoped


def test_a_logged_error_outlives_the_demo(db: Database, settings: Settings) -> None:
    store = raw_store(settings)
    with db.sessions() as session:
        portfolio_id = own_portfolio(session, settings, "Demo", b"kept by an error")
        session.get_one(Portfolio, portfolio_id).is_demo = True
        key = session.scalars(select(Import.raw_path)).one()
        now = datetime.now(UTC)
        session.add(
            ErrorLog(
                portfolio_id=portfolio_id,
                file_sha256=key[:64],
                status=FeedbackStatus.OPEN,
                kind=next(iter(ErrorKind)),
                fingerprint="x",
                first_seen_at=now,
                last_seen_at=now,
            )
        )
        session.commit()
        delete_portfolio(session, settings, portfolio_id)
        assert session.scalars(select(ErrorLog)).one().portfolio_id is None
        assert store.has(key)


def test_one_demo_at_most(db: Database) -> None:
    with db.sessions() as session:
        session.add_all(
            [Portfolio(name="a"), Portfolio(name="b"), Portfolio(name="c", is_demo=True)]
        )
        session.commit()
        session.add(Portfolio(name="d", is_demo=True))
        with pytest.raises(IntegrityError):
            session.commit()


def stored_price(session: Session, security: Security, day: date, close: str) -> None:
    session.add(
        Price(
            security_id=security.id,
            date=day,
            source=PriceSource.YFINANCE,
            close=Decimal(close),
            currency=security.currency or "ILS",
            unit=security.price_unit,
        )
    )


def test_trades_take_the_stored_prices_where_there_are_some(db: Database) -> None:
    first, split = date(2025, 3, 3), date(2025, 6, 2)
    with db.sessions() as session:
        world = Security(tase_number=WORLD.key, name="w", currency="ILS",
                         price_unit=PriceUnit.AGOROT, kind=SecurityKind.ETF)  # fmt: skip
        foreign = Security(isin=VWRA.key, symbol="VWRA", name="v", currency="USD",
                           price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
        coin = Security(symbol="BTC", name="BTC", currency="USD",
                        price_unit=PriceUnit.CRYPTO, kind=SecurityKind.CRYPTO)  # fmt: skip
        session.add_all([world, foreign, coin])
        session.flush()
        stored_price(session, world, first, "50000")  # adjusted for the split: 1:2 after it
        stored_price(session, world, date(2025, 7, 1), "51000")
        stored_price(session, foreign, first, "150.25")
        stored_price(session, coin, first, "90000")
        session.add(
            SecuritySplit(
                security_id=world.id, date=split, ratio=Decimal(2), source=SplitSource.YFINANCE
            )
        )
        session.add(FxRate(currency="USD", date=first, source=FxSource.BOI,
                           rate_to_ils=Decimal("3.5")))  # fmt: skip
        session.commit()
        book = StoredBook(session)
        assert book.price(WORLD, first) == 100000  # as traded, before the split
        assert book.price(WORLD, date(2025, 7, 1)) == 51000
        assert book.split(WORLD, first, TODAY) == 2 and book.split(VWRA, first, TODAY) == 1
        assert book.price(VWRA, first) == Decimal("150.25")
        assert book.price(BTC, first) == 90000
        assert book.invented == set()
        # The days before the first one lead up to it.
        day = first - timedelta(days=1)
        for holding in (WORLD, VWRA, BTC):
            assert abs(book.price(holding, day) / book.price(holding, first) - 1) < Decimal("0.1")
        assert book.price(FUND, first) == FUND.standin(first)
        assert book.invented == {WORLD, VWRA, BTC, FUND}
        assert book.rate("USD", first) == Decimal("3.5")
        assert abs(book.rate("USD", day) - Decimal("3.5")) < Decimal("0.1")


def test_a_demo_values_itself_without_any_market_data(db: Database, settings: Settings) -> None:
    """Rates and the index stand in for the demo only, and only before the first stored ones."""
    from tik.analytics.market import Market, MarketError
    from tik.marketdata.cpi import CpiError

    with db.sessions() as session:
        demo, mine = Portfolio(name="Demo", is_demo=True), Portfolio(name="mine")
        session.add_all([demo, mine])
        session.commit()
        start, end = date(2023, 1, 1), date(2025, 1, 1)
        theirs, ours = Market(session, demo.id), Market(session, mine.id)
        assert theirs.rate("USD", start) > 3 and theirs.inflation(start, end) > 0
        assert theirs.approximate
        with pytest.raises(MarketError):
            ours.rate("USD", start)
        with pytest.raises((CpiError, MarketError)):
            ours.inflation(start, end)
        session.add(Cpi(period="2024-06", value=Decimal("105.0"), base_period="2022"))
        session.commit()
        values = Market(session, demo.id).cpi
        assert values.points["2024-06"].value == Decimal("105.0")  # the stored one, untouched
        assert abs(values.points["2024-05"].value - 105) < 2
        assert "2024-07" not in values.points  # nothing stands in after the stored months


def test_the_demo_decides_nothing_for_others(db: Database, settings: Settings, small: None) -> None:
    from tik.db.models import SecurityClaim
    from tik.ingest.claims import holders, others_hold
    from tik.marketdata.refresh import holding_portfolios

    built = build_demo(db.sessions, settings, TODAY)
    with db.sessions() as session:
        security = session.scalars(select(Security).where(Security.tase_number == SP500.key)).one()
        assert holders(session) == {}
        assert not others_hold(session, security.id, built.portfolio_id + 1)
        assert session.scalars(select(SecurityClaim)).all() == []
        assert holding_portfolios(session, security) == []
        assert access.demo_ids(session) == {built.portfolio_id}


def test_files_that_do_not_fit_stop_the_build(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each of the build's own checks: nothing is worked around, and nothing stays."""

    def broken(change: Callable[[Demo], Demo]) -> None:
        with monkeypatch.context() as m:
            m.setattr(build, "generate", lambda today, book: change(bank_only(today, book)))
            with pytest.raises(DemoError):
                build_demo(db.sessions, settings, TODAY)
        with db.sessions() as session:
            assert session.scalar(select(func.count()).select_from(Portfolio)) == 0

    full = generate(TODAY, Standins())
    spark = next(a for a in full.accounts if a.key == "study")
    broken(lambda d: replace(d, files=[f for f in d.files if "2024" not in f.name]))  # a hole
    broken(lambda d: replace(d, files=[  # holdings from before the last purchases
        next(f for f in bank_only(TODAY - timedelta(days=60), Standins()).files
             if "holdings" in f.name) if "holdings" in f.name else f for f in d.files
    ]))  # fmt: skip
    broken(lambda d: replace(d, quiet=["bank"]))  # no empty days to confirm
    broken(lambda d: replace(d, arrivals=[replace(full.arrivals[0], receiver="bank")]))
    broken(lambda d: replace(d, accounts=[*d.accounts, spark], files=[
        *d.files, *(replace(f, as_of=None) for f in full.files if "spark-holdings" in f.name)
    ]))  # fmt: skip
