"""`tik demo build` (#46): the demo's own rows and files, and nobody else's."""

from __future__ import annotations

import time
import urllib.error
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from email.message import Message
from threading import Event, Thread, current_thread
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from tik import access
from tik.api.main import create_app
from tik.cli import main
from tik.config import Settings, get_settings
from tik.db.base import Base
from tik.db.enums import (
    AccountKind,
    CashModel,
    ClaimField,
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
    Feedback,
    FxRate,
    Import,
    Job,
    Portfolio,
    PortfolioTag,
    Price,
    PriceFile,
    Security,
    SecuritySplit,
    Transaction,
)
from tik.db.session import Database, open_database
from tik.demo import build
from tik.demo.build import DemoBusyError, DemoError, DemoLockLostError, StoredBook, build_demo
from tik.demo.catalog import (
    BOND,
    BTC,
    CASH_FUND,
    ETH,
    FUND,
    HOLDINGS,
    INVENTED,
    SP500,
    VT,
    WORLD,
)
from tik.demo.delete import (
    KEPT,
    NotADemoError,
    _delete_raw,
    _Deleting,
    _rows_of,
    delete_portfolio,
    note_raw_file,
)
from tik.demo.generate import generate
from tik.demo.ledger import Book, Demo, Standins
from tik.importers.base import ReportFile
from tik.ingest.raw_store import LocalRawStore, raw_store
from tik.ingest.rebuild import preflight
from tik.ingest.staging import ImportService
from tik.land_parcel import same_building
from tik.marketdata import funder
from tik.marketdata.price_files import (
    FILE_SOURCES,
    backfill_price_files,
    price_file_issues,
    raw_key,
)
from tik.marketdata.refresh import Quotes, fetched_securities, refresh, refresh_funds
from tik.reconcile.health import account_health

from .shared import SharedDemo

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
        home_files=[],
        arrivals=[],
        quiet=[],
        closed=[],
        tags={},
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
    """What the local user can open: their own portfolios, then the demo."""
    own = access.portfolios(session, access.local_user(session))
    demo = access.demo_portfolio(session)
    return [(p.id, p.is_demo) for p in [*(p for p, _ in own), *([demo] if demo else [])]]


def test_every_page_of_the_demo_has_data(
    lay_demo: Callable[[date], SharedDemo], monkeypatch: pytest.MonkeyPatch
) -> None:
    built = lay_demo(TODAY)
    assert built.without_prices == 14  # a new database has no stored prices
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
        for group, count in (("investments", 6), ("retirement", 5)):
            found = get("analytics/summary", end=end, group=group)["lines"]
            accounts = [line for line in found if line["account_id"] is not None]
            assert len(accounts) == count
            assert all(a["nominal"] is not None and a["real"] is not None for a in accounts)
            assert sum(float(a["value"]) > 0 for a in accounts) >= count - 1  # one is closed
            assert get("analytics/value-series", end=end, group=group, freq="month")
            assert get("analytics/costs", end=end, group=group)["rows"]
            allocation = get("analytics/allocation", day=end, group=group)
            assert allocation["holdings"]
            by_fx = {x["key"]: x for x in allocation["by_currency_exposure"]}
            assert by_fx["foreign"]["estimated"]  # funds' bands split, not all "unknown"
        returns = get("analytics/returns", end=end, by="year")
        years = returns["rows"]
        assert all(abs(r["mwr"]["rate"]) < 2 for r in years if r["mwr"])  # plausible, every year
        (total,) = (r["risk"] for r in returns["all_time"] if r["account_id"] is None)
        assert total["nominal"] and total["real"] and total["sharpe"] is not None
        assert len(get("analytics/returns", end=end, by="security")["rows"]) == 16
        # Data Health: the reports agree; one statement is overdue and one transfer is asked about.
        health = get("health/accounts")
        assert [a["status"] for a in health] == ["ok"] * 11
        assert [a["messages"] for a in health] == [[]] * 11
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
        assert len(securities) == 16
        for security in securities:
            if security["kind"] not in ("crypto", "stock", "bond"):
                get(f"securities/{security['id']}/fund")
            get(f"securities/{security['id']}/splits")
            assert get("analytics/value-series", end=end, security_id=security["id"])


def test_a_build_before_the_years_first_row(db: Database, settings: Settings) -> None:
    """Two accounts of one broker would have the same empty file for the new year."""
    assert build_demo(db.sessions, settings, date(2026, 1, 1)).files


def test_a_refresh_leaves_the_invented_securities_alone(
    db: Database, small: None, settings: Settings
) -> None:
    """Nobody can give them a ticker, so a line about them would hide the real ones (#162)."""
    build_demo(db.sessions, settings, TODAY)
    asked: list[str] = []

    def get(url: str) -> str:  # nobody has anything
        asked.append(url)
        if "funder" not in url:
            raise OSError("offline")
        raise urllib.error.HTTPError(url, 404, "Not Found", Message(), None)

    def history(symbol: str, start: date, end: date) -> Quotes:
        asked.append(symbol)
        return Quotes({}, None)

    def search(query: str) -> list[str]:
        asked.append(query)
        return []

    def nothing(symbol: str) -> object:
        asked.append(symbol)
        return None

    with db.sessions() as session:
        numbers = {s.tase_number: s.id for s in session.scalars(select(Security))}
        invented = {numbers[FUND.key], numbers[BOND.key]}
        # A user's fund whose owner answered that it has no Yahoo ticker, as the invented one's
        # row says too: it is still asked about.
        session.get_one(Security, numbers[CASH_FUND.key]).no_ticker = True
        session.commit()
        for run in (
            lambda: refresh(session, TODAY, get, history, nothing, nothing, search=search),
            lambda: refresh_funds(session, TODAY, get),
        ):
            asked.clear()
            report = run()
            assert funder.fund_url(CASH_FUND.key) in asked
            assert not [a for a in asked if FUND.key in a or BOND.key in a or BOND.name in a]
            about = {sid for sid, _, _ in report.results}
            assert numbers[CASH_FUND.key] in about and not about & invented
            (line,) = [x for x in report.lines if x.startswith("no ticker for")]
            assert line.startswith("no ticker for 1 security") and CASH_FUND.key in line


def test_a_foreign_security_with_an_invented_number_is_still_refreshed(
    db: Database, settings: Settings
) -> None:
    """Its number is its broker's own, so it may equal any TASE number."""
    with db.sessions() as session:
        own = own_portfolio(session, settings, "mine", b"x")
        trade = session.scalars(
            select(Transaction).join(Account).where(Account.portfolio_id == own)
        ).first()
        assert trade is not None and trade.security_id is not None
        security = session.get_one(Security, trade.security_id)
        security.tase_number = BOND.key
        session.flush()
        assert fetched_securities(session) == []
        security.currency = "USD"
        session.flush()
        assert fetched_securities(session) == [security]


def test_the_command_builds_and_says_what_was_invented(
    small: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["demo", "build"]) == 0
    out = capsys.readouterr().out
    assert "invented report(s) imported" in out and "tik refresh-market-data" in out


def test_the_job_replaces_the_demo(
    db: Database,
    small: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids, warmed = [], []

    def warm(db: Database, settings: Settings) -> None:  # every portfolio, with the new demo
        with db.sessions() as session:
            warmed.append(visible(session)[0][0])

    monkeypatch.setattr("tik.api.warming.warm", warm)
    for _ in range(2):
        assert main(["job", "demo-build"]) == 0
        assert "invented report(s) imported" in capsys.readouterr().out
        with db.sessions() as session:
            ((portfolio_id, is_demo),) = visible(session)
            assert is_demo
            ids.append(portfolio_id)
            assert session.scalars(select(Job)).all() == []  # no row: the app shows nothing of it
    assert ids[0] != ids[1] and warmed == ids


def test_the_command_needs_a_writable_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("tik.cli._writable_database", lambda action: print(action))
    assert main(["demo", "build"]) == main(["job", "demo-build"]) == 1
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
        imports = set(session.scalars(select(Import.raw_path).where(Import.raw_path != "")))
        files = {f"{sha}.csv" for sha in session.scalars(select(PriceFile.sha256))}
        assert set(store.list()) == imports | files  # the old one's are gone, the new one's kept
        assert before - (imports | files)
        # The invented fund's stored prices are the new file's alone.
        for source in FILE_SOURCES:  # the bond's too
            days = session.scalars(select(Price.date).where(Price.source == source))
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


def fund_prices(session: Session) -> list[tuple[PriceSource, date, Decimal]]:
    """What the invented fund's and bond's price files stored."""
    files = select(Price.source, Price.date, Price.close).where(Price.source.in_(FILE_SOURCES))
    return [(s, d, c) for s, d, c in session.execute(files.order_by(Price.source, Price.date))]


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
    with db.sessions() as session:
        prices = fund_prices(session)
    seen: list[list[tuple[int, bool]]] = []

    def stop(session: Session, portfolio_id: int) -> None:
        seen.append(visible(session))  # every row of the new one is there by now
        assert session.scalar(select(func.count()).select_from(Portfolio)) == 2
        raise error

    monkeypatch.setattr(build, "_swap", stop)
    with pytest.raises(type(error)):
        build_demo(db.sessions, settings, TODAY - timedelta(days=1))
    assert seen == [[(old, True)]]  # no one saw the half-built one
    with db.sessions() as session:
        assert list(session.scalars(select(Portfolio.id))) == [old]
        assert visible(session) == [(old, True)]
        assert fund_prices(session) == prices  # the shared ones too
        assert price_file_issues(session, settings) == []  # so `tik rebuild` still works
    assert set(raw_store(settings).list()) == files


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
        # The replaced one is still there, hidden, for the next build to delete.
        assert session.get_one(Portfolio, old).hidden_since is not None
    build_demo(db.sessions, settings, TODAY)
    with db.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Portfolio)) == 1


def test_a_first_build_that_stops_leaves_no_shared_prices(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stop(session: Session, portfolio_id: int) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(build, "_swap", stop)
    with pytest.raises(KeyboardInterrupt):
        build_demo(db.sessions, settings, TODAY)
    with db.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Portfolio)) == 0
        assert fund_prices(session) == [] and price_file_issues(session, settings) == []
    assert raw_store(settings).list() == []


@pytest.mark.postgres
def test_one_build_at_a_time(
    db: Database,
    settings: Settings,
    small: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A person is told (exit 1); for the scheduled job it is nothing to do, not a failure."""
    with build._only_build(db.sessions, settings):
        with pytest.raises(DemoBusyError):
            build_demo(db.sessions, settings, TODAY)
        with db.sessions() as session:
            assert session.scalar(select(func.count()).select_from(Portfolio)) == 0
        for command, code in ((["demo", "build"], 1), (["job", "demo-build"], 0)):
            assert main(command) == code
            assert "another build" in capsys.readouterr().out
        monkeypatch.setattr("tik.cli._rebuild_running", lambda db: True)
        for command, code in ((["demo", "build"], 1), (["job", "demo-build"], 0)):
            assert main(command) == code
            assert "rebuilding" in capsys.readouterr().out
    build_demo(db.sessions, settings, TODAY)


@pytest.mark.parametrize("killed", [False, True], ids=["stopped", "killed"])
def test_a_build_stopped_during_an_import_leaves_no_raw_file(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch, killed: bool
) -> None:
    """Between storing a file and committing its import. A killed process deletes nothing itself:
    the next build does, and its own files are others (another day's)."""
    store, stage, stored = raw_store(settings), ImportService.stage, set[str]()

    def stopped(self: ImportService, file: ReportFile) -> Import:
        imp = stage(self, file)
        if imp.report_kind is ReportKind.HOLDINGS:  # after other files went in
            stored.update(store.list())
            assert imp.raw_path in stored
            raise KeyboardInterrupt
        return imp

    with monkeypatch.context() as m:
        m.setattr(ImportService, "stage", stopped)
        if killed:
            m.setattr(build, "delete_portfolio", lambda *args, **kwargs: None)
        with pytest.raises(KeyboardInterrupt):
            build_demo(db.sessions, settings, TODAY - timedelta(days=40))
    assert len(stored) > 1
    if killed:
        assert set(store.list()) == stored
        build_demo(db.sessions, settings, TODAY)
        with db.sessions() as session:
            imports = set(session.scalars(select(Import.raw_path).where(Import.raw_path != "")))
            assert None not in imports
            assert not set(session.scalars(select(Import.status))) - {ImportStatus.COMMITTED}
            files = {f"{sha}.csv" for sha in session.scalars(select(PriceFile.sha256))}
        assert set(store.list()) == imports | files
    else:
        assert store.list() == []


def end_lock_connection(db: Database) -> None:
    """Close the connection that holds the build's lock, as a host closes an idle one."""
    with db.sessions() as session:
        ended = session.scalars(
            text(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_locks WHERE locktype = 'advisory'"
                " AND objid = :key AND database ="
                " (SELECT oid FROM pg_database WHERE datname = current_database())"
            ),
            {"key": build.LOCK_KEY},
        ).all()
        assert ended == [True]


@pytest.mark.postgres_only
@pytest.mark.parametrize("step", ["_answer", "_import_price_files"])
def test_a_build_that_lost_its_lock_stops_before_the_swap(
    db: Database,
    settings: Settings,
    small: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step: str,
) -> None:
    old = build_demo(db.sessions, settings, TODAY).portfolio_id
    files = set(raw_store(settings).list())
    with db.sessions() as session:
        prices = fund_prices(session)
    real = getattr(build, step)

    def losing(*args: Any) -> None:
        real(*args)
        end_lock_connection(db)

    monkeypatch.setattr(build, step, losing)
    with pytest.raises(DemoLockLostError, match="closed the connection"):
        build_demo(db.sessions, settings, TODAY - timedelta(days=1))
    assert main(["demo", "build"]) == 1
    assert "Run the command again" in capsys.readouterr().out
    with db.sessions() as session:
        assert list(session.scalars(select(Portfolio.id))) == [old]
        assert visible(session) == [(old, True)]
        assert fund_prices(session) == prices
    assert set(raw_store(settings).list()) == files


def test_a_swap_without_the_new_demo_keeps_the_old_one(
    db: Database, settings: Settings, small: None
) -> None:
    """The lock was lost after the last check, and another build deleted the new portfolio."""
    old = build_demo(db.sessions, settings, TODAY).portfolio_id
    with db.sessions() as session:
        with pytest.raises(DemoLockLostError):
            build._swap(session, old + 1000)
        session.rollback()
        assert visible(session) == [(old, True)]


@pytest.mark.postgres_only
def test_a_build_whose_connections_are_all_closed_says_so(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As when the database restarts."""
    old = build_demo(db.sessions, settings, TODAY).portfolio_id
    files = set(raw_store(settings).list())
    real = build._check

    def losing(session: Session, ids: dict[str, int]) -> None:
        end_lock_connection(db)
        pid = session.scalar(text("SELECT pg_backend_pid()"))
        with db.sessions() as other:
            assert other.scalar(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid})
        real(session, ids)

    monkeypatch.setattr(build, "_check", losing)
    with pytest.raises(DemoLockLostError):
        build_demo(db.sessions, settings, TODAY - timedelta(days=1))
    with db.sessions() as session:
        assert list(session.scalars(select(Portfolio.id))) == [old]
        assert visible(session) == [(old, True)]
    assert set(raw_store(settings).list()) == files


@pytest.mark.postgres_only
def test_a_build_that_lost_its_lock_stops_at_the_next_file(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage, staged = ImportService.stage, list[str]()

    def losing(self: ImportService, file: ReportFile) -> Import:
        staged.append(file.name)
        end_lock_connection(db)
        return stage(self, file)

    monkeypatch.setattr(ImportService, "stage", losing)
    with pytest.raises(DemoLockLostError):
        build_demo(db.sessions, settings, TODAY)
    assert len(staged) == 1 and raw_store(settings).list() == []


@pytest.mark.postgres_only
def test_a_lock_lost_after_the_swap_is_no_error(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = build_demo(db.sessions, settings, TODAY).portfolio_id
    swap = build._swap

    def losing(session: Session, portfolio_id: int) -> list[int]:
        replaced = swap(session, portfolio_id)
        end_lock_connection(db)
        return replaced

    with monkeypatch.context() as m:
        m.setattr(build, "_swap", losing)
        new = build_demo(db.sessions, settings, TODAY).portfolio_id
    assert new != old
    with db.sessions() as session:
        assert list(session.scalars(select(Portfolio.id))) == [new]
        assert visible(session) == [(new, True)]
    build_demo(db.sessions, settings, TODAY)  # the lock is free again


def test_a_build_whose_portfolio_another_one_deleted_says_so(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock was lost and a second build, starting, took this one's portfolio for a leftover."""

    def deleted(session: Session, ids: dict[str, int]) -> None:
        with db.sessions() as other:
            build._delete_leftovers(other, settings)
        raise DemoError("whatever fails next")

    monkeypatch.setattr(build, "_check", deleted)
    with pytest.raises(DemoLockLostError):
        build_demo(db.sessions, settings, TODAY)
    assert raw_store(settings).list() == []


@pytest.mark.postgres_only
@pytest.mark.parametrize("error", [None, KeyboardInterrupt()], ids=["fails", "ctrl-c"])
@pytest.mark.parametrize("wanted", [False, True], ids=["unwanted", "wanted"])
def test_a_file_stored_after_another_build_deleted_the_portfolio_goes_too(
    db: Database,
    settings: Settings,
    small: None,
    monkeypatch: pytest.MonkeyPatch,
    wanted: bool,
    error: BaseException | None,
) -> None:
    """The other build deletes the portfolio, with the note of the file, after that note is
    committed and before the file is stored: nothing in the database names the file then. It
    stays only when someone else's import names it."""
    store, stage, late = raw_store(settings), ImportService.stage, list[str]()
    put = LocalRawStore.put

    def storing(self: LocalRawStore, data: bytes, suffix: str) -> str:
        key = put(self, data, suffix)
        late.append(key)
        if error is not None:
            raise error
        return key

    def deleted(self: ImportService, file: ReportFile) -> Import:
        if not file.name.endswith(".xls"):
            return stage(self, file)
        with db.sessions() as other:
            noted = select(Import.raw_path).where(Import.status == ImportStatus.DISCARDED)
            [key] = other.scalars(noted)
            assert key not in store.list()  # noted and not stored yet
            build._delete_leftovers(other, settings)
            assert store.list() == []
            if wanted:
                own_portfolio(other, settings, "mine", file.data)
        with monkeypatch.context() as m:
            m.setattr(LocalRawStore, "put", storing)
            return stage(self, file)

    monkeypatch.setattr(ImportService, "stage", deleted)
    with pytest.raises(DemoLockLostError if error is None else KeyboardInterrupt):
        build_demo(db.sessions, settings, TODAY)
    assert len(late) == 1
    assert store.list() == (late if wanted else [])


@pytest.mark.postgres_only
def test_two_builds_deleting_one_portfolio_leave_no_raw_file(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other build is at its last step, deleting the rows, as this one starts to delete: this
    one waits for it, then deletes the file it stored since."""
    store, stage = raw_store(settings), ImportService.stage
    deletion = build.delete_portfolio
    threads: list[Thread] = []

    def stopped(self: ImportService, file: ReportFile) -> Import:
        stage(self, file)
        raise DemoError("broken")

    def both(
        session: Session, settings: Settings, portfolio_id: int, *stored: Any, **only: Any
    ) -> None:
        other = db.sessions()
        locked = select(Portfolio.id).where(Portfolio.id == portfolio_id).with_for_update()
        assert other.scalar(locked) == portfolio_id
        waiting = text(  # in this test's database only
            "SELECT count(*) FROM pg_locks JOIN pg_stat_activity USING (pid)"
            " WHERE NOT granted AND datname = current_database()"
        )

        def finish() -> None:
            with other, db.sessions() as watch:
                for _ in range(500):
                    if watch.scalar(waiting):
                        break
                    time.sleep(0.01)
                other.execute(delete(Import).where(Import.portfolio_id == portfolio_id))
                other.execute(delete(Portfolio).where(Portfolio.id == portfolio_id))
                other.commit()

        threads.append(Thread(target=finish))
        threads[0].start()
        deletion(session, settings, portfolio_id, *stored, **only)

    monkeypatch.setattr(ImportService, "stage", stopped)
    monkeypatch.setattr(build, "delete_portfolio", both)
    with pytest.raises(DemoError, match="broken"):
        build_demo(db.sessions, settings, TODAY)
    threads[0].join()
    assert store.list() == []
    with db.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Portfolio)) == 0


@pytest.mark.postgres_only
@pytest.mark.parametrize("wanted", [False, True], ids=["unwanted", "wanted"])
@pytest.mark.parametrize("last", ["delete_demo", "build"])
def test_deleting_the_demo_while_a_build_fails_leaves_no_raw_file(
    db: Database,
    settings: Settings,
    small: None,
    monkeypatch: pytest.MonkeyPatch,
    last: str,
    wanted: bool,
) -> None:
    """The build lost its lock and made the same files as the demo in place, so each deletion keeps
    them for the other's portfolio. `last` stops when its own are still named and its first look at
    them is over, until the other has had its look (and is done, or waits for a lock of `last`)."""
    old = build_demo(db.sessions, settings, TODAY).portfolio_id
    store = raw_store(settings)
    with db.sessions() as session:
        price_files = {raw_key(sha) for sha in session.scalars(select(PriceFile.sha256))}
    assert len(price_files) == 2  # the fund's and the bond's
    made = store.list()
    [bills] = [name for name in made if name.endswith(".json")]  # it names the demo's own account
    kept = []
    if wanted:
        data = next(f.data for f in bank_only(TODAY, Standins()).files if f.name.endswith(".xls"))
        with db.sessions() as session:
            mine = own_portfolio(session, settings, "mine", data)
            kept = list(session.scalars(select(Import.raw_path).where(Import.portfolio_id == mine)))
    paused, go_on = Event(), Event()
    deleted: list[int] = []
    seen: list[list[str]] = []
    other = Thread(target=lambda: deleted.append(build.delete_demo(db.sessions, settings)))
    waiting = text(  # in this test's database only
        "SELECT count(*) FROM pg_locks JOIN pg_stat_activity USING (pid)"
        " WHERE NOT granted AND datname = current_database()"
    )

    def pausing(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        mine = (current_thread() is other) == (last == "delete_demo")
        if paused.is_set() or not mine or not statement.startswith("DELETE FROM portfolios"):
            return
        paused.set()
        if last == "delete_demo":
            assert go_on.wait(30)  # until the build has failed
        else:
            other.start()  # it deletes the demo, then waits to delete the build's portfolio
            with db.sessions() as watch:
                for _ in range(3000):
                    if watch.scalar(waiting):
                        break
                    time.sleep(0.01)
                assert watch.get(Portfolio, old) is None
        seen.append(store.list())

    def failing(session: Session, ids: dict[str, int]) -> None:
        end_lock_connection(db)
        if last == "delete_demo":
            other.start()
            assert paused.wait(30)
        raise DemoError("broken")

    monkeypatch.setattr(build, "_check", failing)
    event.listen(db.engine, "before_cursor_execute", pausing)
    try:
        with pytest.raises(DemoError, match="broken"):
            build_demo(db.sessions, settings, TODAY)
    finally:
        go_on.set()
        if other.ident is not None:
            other.join()
        event.remove(db.engine, "before_cursor_execute", pausing)
    [both_looked] = seen
    assert len(deleted) == 1
    # These aren't made yet when the build fails, so only the demo named them.
    assert set(made) - set(both_looked) == price_files | {bills}
    assert store.list() == kept
    with db.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Portfolio)) == len(kept)


@pytest.mark.postgres_only
def test_no_note_can_be_added_while_the_portfolio_is_deleted(
    db: Database, settings: Settings, small: None
) -> None:
    """Another build's note, added between the deletion of the notes and the portfolio's, would
    stop the deletion with an error."""
    built = build_demo(db.sessions, settings, TODAY)
    refused: list[bool] = []

    def noting(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        if not statement.startswith("DELETE FROM portfolios"):
            return
        # The lock that inserting a row of the portfolio takes.
        note = select(Portfolio.id).where(Portfolio.id == built.portfolio_id)
        with db.sessions() as other:
            try:
                other.scalar(note.with_for_update(read=True, key_share=True, nowait=True))
                refused.append(False)
            except OperationalError:
                refused.append(True)

    with db.sessions() as session:
        event.listen(db.engine, "before_cursor_execute", noting)
        try:
            delete_portfolio(session, settings, built.portfolio_id)
        finally:
            event.remove(db.engine, "before_cursor_execute", noting)
    assert refused == [True]


@pytest.mark.parametrize("failing", ["get", "delete"])
def test_a_deletion_that_stops_is_finished_by_the_next_build(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """The bucket fails half way through the old demo's files: what is left harms no rebuild,
    and goes with the next build."""
    build_demo(db.sessions, settings, TODAY - timedelta(days=40))
    real, calls = getattr(LocalRawStore, failing), []

    def flaky(self: LocalRawStore, key: str) -> Any:
        calls.append(key)
        if len(calls) > 3:
            raise OSError("the bucket doesn't answer")
        return real(self, key)

    with monkeypatch.context() as m:
        # Only while deleting: the build itself reads raw files too.
        delete = build.delete_portfolio

        def deleting(*args: Any, **kwargs: Any) -> None:
            with m.context() as inner:
                inner.setattr(LocalRawStore, failing, flaky)
                delete(*args, **kwargs)

        m.setattr(build, "delete_portfolio", deleting)
        with pytest.raises(OSError, match="doesn't answer"):
            build_demo(db.sessions, settings, TODAY)
    with db.sessions() as session:
        assert [demo for _, demo in visible(session)] == [True]
        preflight(session, settings)  # raises when `tik rebuild` would refuse
    build_demo(db.sessions, settings, TODAY)
    with db.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Portfolio)) == 1
        imports = set(session.scalars(select(Import.raw_path).where(Import.raw_path != "")))
        files = {f"{sha}.csv" for sha in session.scalars(select(PriceFile.sha256))}
        assert set(raw_store(settings).list()) == imports | files


def test_a_migrate_after_a_stopped_deletion_claims_none_of_its_files(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fund's prices stay stored, so its file looks like one committed before the ledger."""
    built = build_demo(db.sessions, settings, TODAY)

    def broken(self: LocalRawStore, key: str) -> None:
        raise OSError("the bucket doesn't answer")

    with db.sessions() as session:
        with monkeypatch.context() as m, pytest.raises(OSError, match="doesn't answer"):
            m.setattr(LocalRawStore, "delete", broken)
            delete_portfolio(session, settings, built.portfolio_id)
        session.rollback()
        assert any(key.endswith(".csv") for key in raw_store(settings).list())
        assert backfill_price_files(session, settings) == 0
        delete_portfolio(session, settings, built.portfolio_id)
        assert raw_store(settings).list() == []
        assert session.scalar(select(func.count()).select_from(Portfolio)) == 0


def test_a_file_imported_elsewhere_while_it_is_deleted_is_put_back(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = LocalRawStore.delete
    with db.sessions() as session:
        demo = own_portfolio(session, settings, "Demo", b"same bytes")
        session.get_one(Portfolio, demo).is_demo = True
        session.commit()

        def delete(self: LocalRawStore, key: str) -> None:
            with db.sessions() as other:
                own_portfolio(other, settings, "mine", b"same bytes")
            real(self, key)

        monkeypatch.setattr(LocalRawStore, "delete", delete)
        delete_portfolio(session, settings, demo)
        key = session.scalars(select(Import.raw_path)).one()
        assert raw_store(settings).get(key) == b"same bytes"


def test_a_file_put_back_for_a_portfolio_that_is_gone_since_goes_too(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What needed the file went between the look that found it and the file being put back. The
    portfolio whose files these are is gone, so nothing looks again later."""
    remove, put = LocalRawStore.delete, LocalRawStore.put
    key = raw_store(settings).put(b"same bytes", ".xls")
    with db.sessions() as session:
        noted: list[int] = []

        def deleting(self: LocalRawStore, key: str) -> None:
            remove(self, key)
            if not noted:
                with db.sessions() as other:
                    portfolio = Portfolio(name="failing", hidden_since=datetime.now(UTC))
                    other.add(portfolio)
                    other.flush()
                    noted.append(portfolio.id)
                    other.add(note_raw_file(portfolio.id, key))
                    other.commit()

        def putting(self: LocalRawStore, data: bytes, suffix: str) -> str:
            with db.sessions() as other:
                other.execute(delete(Import).where(Import.portfolio_id == noted[0]))
                other.execute(delete(Portfolio).where(Portfolio.id == noted[0]))
                other.commit()
            return put(self, data, suffix)

        monkeypatch.setattr(LocalRawStore, "delete", deleting)
        monkeypatch.setattr(LocalRawStore, "put", putting)
        delete_portfolio(session, settings, 12345, [key])
        assert noted and raw_store(settings).list() == []


def test_an_error_about_one_file_of_a_portfolio_that_is_gone_keeps_no_other(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = raw_store(settings)
    keys = [store.put(data, ".xls") for data in (b"first", b"second", b"third")]
    get = LocalRawStore.get

    def flaky(self: LocalRawStore, key: str) -> bytes:
        if key == keys[0]:
            raise OSError("the bucket doesn't answer")
        return get(self, key)

    monkeypatch.setattr(LocalRawStore, "get", flaky)
    with db.sessions() as session, pytest.raises(OSError, match="doesn't answer"):
        delete_portfolio(session, settings, 12345, keys)
    assert store.list() == [keys[0]]


def test_the_last_look_spares_a_new_portfolio_with_the_same_id(
    db: Database, settings: Settings
) -> None:
    """SQLite gives the id of a deleted portfolio to the next one."""
    with db.sessions() as session:
        mine = own_portfolio(session, settings, "mine", b"same bytes")
        key = session.scalars(select(Import.raw_path)).one()
        assert key is not None
        _delete_raw(session, raw_store(settings), None, key)
        assert raw_store(settings).has(key)
        since = datetime.now(UTC)
        _delete_raw(session, raw_store(settings), _Deleting(mine, since), key)
        assert raw_store(settings).has(key)  # the id alone doesn't make it the one being deleted
        session.get_one(Portfolio, mine).hidden_since = since
        session.commit()
        _delete_raw(session, raw_store(settings), _Deleting(mine, since), key)
        assert not raw_store(settings).has(key)


def copied_over(db: Database, portfolio_id: int, keys: list[str], **fields: Any) -> None:
    """What `tik copy-db` does while a build that lost its lock is still deleting the portfolio:
    it finishes that one, then commits the source's portfolio with the same id and its files."""
    with db.sessions() as session:
        session.execute(delete(Import).where(Import.portfolio_id == portfolio_id))
        session.execute(delete(Portfolio).where(Portfolio.id == portfolio_id))
        session.add(Portfolio(id=portfolio_id, name="copied", **fields))
        session.flush()
        for key in keys:
            session.add(
                Import(
                    portfolio_id=portfolio_id,
                    file_name="copied.xls",
                    file_sha256=key[:64],
                    raw_path=key,
                    imported_at=datetime.now(UTC),
                    status=ImportStatus.COMMITTED,
                )
            )
        session.commit()


COPIED: dict[str, dict[str, Any]] = {
    "own": {},
    "demo": {"is_demo": True},
    "hidden": {"hidden_since": datetime(2026, 12, 1, tzinfo=UTC)},
}


@pytest.mark.postgres
@pytest.mark.parametrize("files", [True, False], ids=["files", "empty"])
@pytest.mark.parametrize("kind", COPIED)
def test_a_portfolio_copied_with_the_id_of_the_one_being_deleted_stays(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch, kind: str, files: bool
) -> None:
    """It is copied between the first look at the first file and that file's deletion, so the first
    is put back, and the second, looked at only after the copy, is never deleted. Feedback about
    the copied one keeps its link."""
    store, remove = raw_store(settings), LocalRawStore.delete
    keys = sorted(store.put(data, ".xls") for data in (b"first", b"second"))
    removed: list[str] = []

    with db.sessions() as session:
        portfolio = Portfolio(name="Demo", hidden_since=datetime.now(UTC))
        session.add(portfolio)
        session.flush()
        portfolio_id = portfolio.id
        session.add_all([note_raw_file(portfolio_id, key) for key in keys])
        session.commit()

        def deleting(self: LocalRawStore, key: str) -> None:
            if not removed:
                copied_over(db, portfolio_id, keys if files else [], **COPIED[kind])
                with db.sessions() as other:
                    user_id, now = access.local_user(other).id, datetime.now(UTC)
                    about = {"user_id": user_id, "portfolio_id": portfolio_id}
                    other.add(Feedback(created_at=now, note="about the copied one", **about))
                    other.commit()
            removed.append(key)
            remove(self, key)

        monkeypatch.setattr(LocalRawStore, "delete", deleting)
        delete_portfolio(session, settings, portfolio_id, only_hidden=True)
    assert removed == (keys[:1] if files else keys)
    assert sorted(store.list()) == (keys if files else [])
    with db.sessions() as session:
        assert session.scalars(select(Portfolio.name)).all() == ["copied"]
        assert sorted(session.scalars(select(Import.raw_path))) == (keys if files else [])
        assert session.scalars(select(Feedback.portfolio_id)).all() == [portfolio_id]


@pytest.mark.postgres
@pytest.mark.parametrize("kind", ["own", "demo"])
def test_a_replaced_demo_whose_id_was_copied_since_the_swap_is_left_alone(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The build stalls between putting its demo in place and deleting the old one."""
    old = build_demo(db.sessions, settings, TODAY - timedelta(days=40)).portfolio_id
    swap, store = build._swap, raw_store(settings)
    keys: list[str] = []

    def stalled(session: Session, portfolio_id: int) -> list[int]:
        found = swap(session, portfolio_id)
        with db.sessions() as other:
            for invented in sorted(access.demo_ids(other)):
                delete_portfolio(other, settings, invented)
        keys.append(store.put(b"copied", ".xls"))
        copied_over(db, old, keys, **COPIED[kind])
        return found

    monkeypatch.setattr(build, "_swap", stalled)
    build_demo(db.sessions, settings, TODAY)
    assert store.list() == keys
    with db.sessions() as session:
        assert session.scalars(select(Portfolio.name)).all() == ["copied"]
        assert session.scalars(select(Import.raw_path)).all() == keys


@pytest.mark.postgres
@pytest.mark.parametrize("kind", COPIED)
def test_a_failing_build_whose_id_was_copied_leaves_that_portfolio_alone(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The build's files go, but for the one that the copied portfolio names too, and the build
    says that it lost its lock. A copied hidden one is what a build left, so it goes as well."""
    store = raw_store(settings)
    keys: list[str] = []

    def failing(session: Session, ids: dict[str, int]) -> None:
        stored = {key: store.get(key) for key in store.list()}
        assert len(stored) > 1
        session.rollback()
        with db.sessions() as other:
            [building] = access.demo_ids(other)
            delete_portfolio(other, settings, building)
        assert store.list() == []
        for key, data in stored.items():  # as if stored after that
            assert store.put(data, key[64:]) == key
        keys.append(min(stored))
        copied_over(db, building, keys, **COPIED[kind])
        raise DemoError("broken")

    monkeypatch.setattr(build, "_check", failing)
    with pytest.raises(DemoLockLostError):
        build_demo(db.sessions, settings, TODAY)
    kept = [] if kind == "hidden" else keys
    assert store.list() == kept
    with db.sessions() as session:
        names = session.scalars(select(Portfolio.name)).all()
        assert names == ([] if kind == "hidden" else ["copied"])
        assert session.scalars(select(Import.raw_path)).all() == kept


def contents(session: Session, portfolio_id: int) -> dict[str, list[Any]]:
    """Every row of a portfolio, by table."""
    found = {}
    for table in Base.metadata.sorted_tables:
        theirs = _rows_of(table, portfolio_id)
        if theirs is not None:
            query = select(table).where(theirs).order_by(*table.primary_key)
            found[table.name] = [tuple(row) for row in session.execute(query)]
    return found


@pytest.mark.postgres
@pytest.mark.parametrize("kind", ["own", "demo"])
@pytest.mark.parametrize("step", ["second file", "_answer", "_tag", "_import_price_files"])
def test_a_stalled_build_writes_nothing_into_a_portfolio_copied_over_its_id(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch, kind: str, step: str
) -> None:
    """It lost its lock and stalls as the step starts, and then goes on."""

    def tagged(today: date, book: Book) -> Demo:
        return replace(bank_only(today, book), tags={"Broad": [SP500]})

    monkeypatch.setattr(build, "generate", tagged)
    store = raw_store(settings)
    copies: list[tuple[int, str, dict[str, list[Any]]]] = []

    def copy(session: Session) -> None:
        session.commit()  # it holds no row meanwhile (SQLite: nor the file)
        with db.sessions() as other:
            [building] = access.demo_ids(other)
            delete_portfolio(other, settings, building)
        key = store.put(b"copied", ".xls")
        copied_over(db, building, [key], **COPIED[kind])
        with db.sessions() as other:
            copies.append((building, key, contents(other, building)))

    if step == "second file":
        stage, staged = ImportService.stage, list[str]()

        def staging(self: ImportService, file: ReportFile) -> Import:
            staged.append(file.name)
            if len(staged) == 2:
                copy(self.session)
            return stage(self, file)

        monkeypatch.setattr(ImportService, "stage", staging)
    else:
        real = getattr(build, step)

        def stalled(session: Session, *args: Any) -> None:
            copy(session)
            real(session, *args)

        monkeypatch.setattr(build, step, stalled)
    with pytest.raises(DemoLockLostError):
        build_demo(db.sessions, settings, TODAY)
    [(copied, key, before)] = copies
    with db.sessions() as session:
        assert session.scalars(select(Portfolio.id)).all() == [copied]
        assert contents(session, copied) == before
        assert fund_prices(session) == []
    assert store.list() == [key]


@pytest.mark.postgres
@pytest.mark.parametrize("kind", COPIED)
def test_a_portfolio_copied_over_the_id_just_before_the_swap_never_becomes_the_demo(
    db: Database, settings: Settings, small: None, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Also a hidden one, which the swap alone would take for the build's own."""
    old = build_demo(db.sessions, settings, TODAY).portfolio_id

    def copied(session: Session, _settings: Settings, _demo: Demo, portfolio_id: int) -> None:
        session.commit()
        with db.sessions() as other:
            if kind == "demo":  # at most one, so the old one went first, as `tik copy-db` does it
                delete_portfolio(other, settings, old)
            delete_portfolio(other, settings, portfolio_id)
        copied_over(db, portfolio_id, [], **COPIED[kind])

    monkeypatch.setattr(build, "_import_price_files", copied)
    with pytest.raises(DemoLockLostError):
        build_demo(db.sessions, settings, TODAY)
    with db.sessions() as session:
        names = set(session.scalars(select(Portfolio.name)))
        # What is hidden is a build's leftover, so it goes.
        assert names == {"own": {"Demo", "copied"}, "demo": {"copied"}, "hidden": {"Demo"}}[kind]
        assert [d for _, d in visible(session)].count(True) == 1
        assert kind == "demo" or (old, True) in visible(session)


@pytest.mark.postgres
@pytest.mark.parametrize("kind", COPIED)
def test_a_build_commits_only_while_its_own_portfolio_is_there(db: Database, kind: str) -> None:
    """Another hidden portfolio with its id isn't the one it made either."""
    since = datetime.now(UTC)
    with db.sessions() as session:
        portfolio = Portfolio(name="Demo", hidden_since=since)
        session.add(portfolio)
        session.commit()
        building = portfolio.id
        with build._only_into(session, building, since):
            session.add(note_raw_file(building, "a" * 64))
            session.commit()
            copied_over(db, building, [], **COPIED[kind])
            session.add(note_raw_file(building, "b" * 64))
            with pytest.raises(DemoLockLostError):
                session.commit()
            session.rollback()
        assert session.scalar(select(func.count()).select_from(Import)) == 0
        session.add(note_raw_file(building, "c" * 64))
        session.commit()  # the check ends with the build


@pytest.mark.postgres
def test_a_stalled_build_commits_no_row_while_its_portfolio_is_deleted(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It wakes between the deletion of the rows and that of the portfolio, which a row of it
    would make fail."""
    since, remove = datetime.now(UTC), LocalRawStore.delete
    key = raw_store(settings).put(b"a report", ".xls")
    refused: list[str] = []
    with db.sessions() as session:
        portfolio = Portfolio(name="Demo", hidden_since=since)
        session.add(portfolio)
        session.flush()
        building = portfolio.id
        session.add(note_raw_file(building, key))
        session.commit()

        def deleting(self: LocalRawStore, key: str) -> None:
            session.add(
                PortfolioTag(
                    portfolio_id=building, name="Broad", name_key="broad", created_at=since
                )
            )
            try:
                session.commit()
            except DemoLockLostError:
                refused.append(key)
            session.rollback()
            remove(self, key)

        monkeypatch.setattr(LocalRawStore, "delete", deleting)
        with build._only_into(session, building, since):
            assert build.delete_demo(db.sessions, settings) == 1
    assert refused == [key]
    assert raw_store(settings).list() == []
    with db.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Portfolio)) == 0
        assert session.scalar(select(func.count()).select_from(PortfolioTag)) == 0


@pytest.mark.postgres
def test_feedback_and_errors_sent_while_the_demo_is_deleted_stay_without_their_link(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The requests found the demo visible, and commit while its files are being deleted."""
    remove = LocalRawStore.delete
    key = raw_store(settings).put(b"a report", ".xls")
    now = datetime.now(UTC)
    with db.sessions() as session:
        user_id = access.local_user(session).id
        portfolio = Portfolio(name="Demo", is_demo=True)
        session.add(portfolio)
        session.flush()
        demo = portfolio.id
        session.add(note_raw_file(demo, key))
        session.commit()
    linked: list[tuple[int | None, int | None]] = []

    def deleting(self: LocalRawStore, key: str) -> None:
        with db.sessions() as other:
            feedback = Feedback(created_at=now, user_id=user_id, portfolio_id=demo, note="late")
            error = ErrorLog(
                first_seen_at=now,
                last_seen_at=now,
                fingerprint="late",
                kind=ErrorKind.CLIENT_CRASH,
                portfolio_id=demo,
            )
            other.add_all([feedback, error])
            other.commit()
            linked.append((feedback.portfolio_id, error.portfolio_id))
        remove(self, key)

    monkeypatch.setattr(LocalRawStore, "delete", deleting)
    assert build.delete_demo(db.sessions, settings) == 1
    assert linked == [(demo, demo)]
    assert raw_store(settings).list() == []
    with db.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Portfolio)) == 0
        sent = session.execute(select(Feedback.note, Feedback.portfolio_id)).all()
        logged = session.execute(select(ErrorLog.fingerprint, ErrorLog.portfolio_id)).all()
        assert sent == [("late", None)] and logged == [("late", None)]


@pytest.mark.postgres_only
def test_a_build_does_not_wait_for_a_deletion_of_its_portfolio(db: Database) -> None:
    """The deletion waits for rows the build wrote, so waiting for it would be a deadlock."""
    since = datetime.now(UTC)
    with db.sessions() as session, db.sessions() as other:
        portfolio = Portfolio(name="Demo", hidden_since=since)
        session.add(portfolio)
        session.commit()
        with build._only_into(session, portfolio.id, since) as check_ours:
            other.get_one(Portfolio, portfolio.id, with_for_update=True)
            session.execute(text("SET LOCAL lock_timeout = '5s'"))
            with pytest.raises(DemoLockLostError):
                check_ours()
            session.rollback()
            other.rollback()
            check_ours()
            other.execute(text("SET LOCAL lock_timeout = '100ms'"))
            with pytest.raises(OperationalError):  # kept out until the transaction ends
                other.get_one(Portfolio, portfolio.id, with_for_update=True)


@pytest.mark.postgres
@pytest.mark.parametrize("deleting", ["build", "delete_demo"])
@pytest.mark.parametrize("kind", ["own", "demo"])
def test_a_portfolio_copied_over_an_id_still_to_be_deleted_is_left_alone(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch, kind: str, deleting: str
) -> None:
    """Two to delete, and the deletion stalls over the first."""
    real = build.delete_portfolio
    key = raw_store(settings).put(b"copied", ".xls")
    with db.sessions() as session:
        now = datetime.now(UTC)
        first = Portfolio(name="left", hidden_since=now)
        session.add(first)
        session.flush()
        # `delete_demo` finds the demo, a build what another one left.
        fields: dict[str, Any] = (
            {"is_demo": True} if deleting == "delete_demo" else {"hidden_since": now}
        )
        last = Portfolio(name="last", **fields)
        session.add(last)
        session.commit()
        last_id = last.id
    calls: list[int] = []

    def stalled(session: Session, settings: Settings, portfolio_id: int, **only: Any) -> None:
        real(session, settings, portfolio_id, **only)
        if not calls:
            copied_over(db, last_id, [key], **COPIED[kind])
        calls.append(portfolio_id)

    monkeypatch.setattr(build, "delete_portfolio", stalled)
    if deleting == "delete_demo":
        assert build.delete_demo(db.sessions, settings) == 2
    else:
        with db.sessions() as session:
            build._delete_leftovers(session, settings)
    assert calls == [first.id, last_id]
    assert raw_store(settings).list() == [key]
    with db.sessions() as session:
        assert session.scalars(select(Portfolio.name)).all() == ["copied"]
        assert session.scalars(select(Import.raw_path)).all() == [key]


@pytest.mark.postgres
def test_the_swap_never_makes_a_users_own_portfolio_the_demo(db: Database) -> None:
    with db.sessions() as session:
        demo, mine = Portfolio(name="Demo", is_demo=True), Portfolio(name="mine")
        session.add_all([demo, mine])
        session.commit()
        before = [(mine.id, False), (demo.id, True)]
        with pytest.raises(DemoLockLostError):
            build._swap(session, mine.id)
        session.rollback()
        assert visible(session) == before


# One build goes through several days. Only one of a build's splits is newer than some account's
# last report: such an account's units aren't tripled yet, so its return is off by that split.
SPLITS = [(date(2022, 2, 16), date(2024, 10, 16), TODAY - timedelta(days=5)), (TODAY,)]


@pytest.mark.parametrize("days", SPLITS, ids=["earlier", "today"])
def test_a_build_goes_through_splits(
    lay_demo: Callable[[date], SharedDemo], days: tuple[date, ...]
) -> None:
    """Every fund the demo holds is split 1:3 on each of the days, with prices stored as Yahoo gives
    them (adjusted): the reports book the bonus units, and no return jumps."""
    lay_demo(TODAY)
    settings = get_settings()
    db = open_database(settings)
    with db.sessions() as session:
        session.execute(delete(Transaction))  # nothing of the first demo can help
        for holding in HOLDINGS:
            if holding in (*INVENTED, BTC, ETH):  # a bond isn't split, and has its own file
                continue
            security = build._security(session, holding)
            assert security is not None
            for n in range(0, 5 * 366, 7):
                at = TODAY - timedelta(days=n)
                price = holding.standin(at) / 3 ** len(days)
                stored_price(session, security, at, f"{price:.6f}")
            session.add_all(
                SecuritySplit(security_id=security.id, date=day, ratio=Decimal(3),
                              source=SplitSource.YFINANCE)
                for day in days
            )  # fmt: skip
        session.commit()
    built = build_demo(db.sessions, settings, TODAY)  # checks itself that every account agrees
    with db.sessions() as session:
        bonus = session.scalars(
            select(Transaction).where(
                Transaction.price == Decimal(0), Transaction.quantity.is_not(None)
            )
        ).all()
        assert {t.value_date for t in bonus} == set(days)
        for account in session.scalars(select(Account)):
            assert not account_health(session, account).messages
    db.close()
    with TestClient(create_app()) as client:
        years = client.get(
            "/api/analytics/returns",
            params={"end": TODAY.isoformat(), "by": "year"},
            headers={"X-Tik-Portfolio": str(built.portfolio_id)},
        ).json()["rows"]
    assert years and all(abs(r["twr"]["rate"]) < 0.8 for r in years if r["twr"])


def test_a_reverse_split_is_refused(db: Database, settings: Settings) -> None:
    with db.sessions() as session:
        world = Security(tase_number=WORLD.key, name="w", currency="ILS",
                         price_unit=PriceUnit.AGOROT, kind=SecurityKind.ETF)  # fmt: skip
        session.add(world)
        session.flush()
        stored_price(session, world, date(2020, 1, 1), "50000")
        session.add(SecuritySplit(security_id=world.id, date=date(2021, 1, 1),
                                  ratio=Decimal("0.1"), source=SplitSource.YFINANCE))  # fmt: skip
        session.commit()
        StoredBook(session, date(2022, 1, 1)).splits(WORLD)  # before the demo's time: no matter
        with pytest.raises(DemoError, match="reverse split"):
            StoredBook(session, date(2020, 6, 1)).splits(WORLD)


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


@pytest.mark.postgres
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
        foreign = Security(isin=VT.key, symbol="VT", name="v", currency="USD",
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
        book = StoredBook(session, date(2022, 1, 1))
        assert book.price(WORLD, first) == 100000  # as traded, before the split
        assert book.price(WORLD, date(2025, 7, 1)) == 51000
        assert book.splits(WORLD) == [(split, 2)] and book.splits(VT) == []
        assert book.price(VT, first) == Decimal("150.25")
        assert book.price(BTC, first) == 90000
        assert book.invented == set()
        # The days before the first one lead up to it.
        day = first - timedelta(days=1)
        for holding in (WORLD, VT, BTC):
            assert abs(book.price(holding, day) / book.price(holding, first) - 1) < Decimal("0.1")
        assert book.price(FUND, first) == FUND.standin(first)
        assert book.invented == {WORLD, VT, BTC, FUND}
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


def test_the_demo_leaves_what_real_reports_said(
    db: Database, settings: Settings, small: None
) -> None:
    """Beside a real holder: no claim is recorded, an admin's answer stays undoable, and the
    demo's trades and prices say nothing about a ticker real ones name."""
    from tik.db.models import HoldingsSnapshot, SecurityClaim
    from tik.ingest.claims import record
    from tik.marketdata.found_tickers import report_prices
    from tik.marketdata.report_tickers import report_ticker

    def ibkr(account_id: int, import_id: int, name: str, exchange: str) -> Transaction:
        return Transaction(
            account_id=account_id, import_id=import_id, security_id=fund.id, fingerprint=name,
            trade_date=TODAY, value_date=TODAY, type=TransactionType.BUY, raw_action="BUY",
            quantity=Decimal(1), price=Decimal(100), price_unit=PriceUnit.MAJOR, currency="USD",
            amount_ccy=Decimal(-100), raw_json={"symbol": "VT", "listingExchange": exchange},
        )  # fmt: skip

    with db.sessions() as session:
        mine = own_portfolio(session, settings, "mine", b"mine")
        demo = own_portfolio(session, settings, "Demo", b"demo")
        session.get_one(Portfolio, demo).is_demo = True
        fund = Security(isin=VT.key, symbol="VT", name="a fund", currency="USD",
                        price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
        session.add(fund)
        session.flush()
        imports = {i.portfolio_id: i for i in session.scalars(select(Import))}
        ours, theirs = imports[mine], imports[demo]
        assert ours.account_id is not None and theirs.account_id is not None
        session.add(ibkr(theirs.account_id, theirs.id, "demo", "LSEETF"))
        session.add(
            HoldingsSnapshot(account_id=theirs.account_id, import_id=theirs.id, as_of=TODAY,
                             security_id=fund.id, quantity=Decimal(1), price=Decimal(100),
                             price_unit=PriceUnit.MAJOR)
        )  # fmt: skip
        session.flush()
        assert report_ticker(session, fund) == "VT.L"  # nobody else names one
        assert report_prices(session, fund) == []
        session.add(ibkr(ours.account_id, ours.id, "mine", "ARCA"))
        session.flush()
        assert report_ticker(session, fund) == "VT"
        record(session, fund.id, ClaimField.SYMBOL, "X", theirs.id)
        assert session.scalars(select(SecurityClaim)).all() == []
        record(session, fund.id, ClaimField.SYMBOL, "X", ours.id)
        assert len(session.scalars(select(SecurityClaim)).all()) == 1


@pytest.mark.parametrize("is_demo", [True, False])
def test_an_admins_answer_can_be_undone_after_the_demo_relied_on_it(
    db: Database, settings: Settings, is_demo: bool
) -> None:
    from tik.db.enums import ClaimStatus
    from tik.db.models import SecurityClaim
    from tik.importers.base import SecurityRef
    from tik.ingest.claims import can_undo

    with db.sessions() as session:
        portfolio = own_portfolio(session, settings, "any", b"any")
        session.get_one(Portfolio, portfolio).is_demo = is_demo
        fund = Security(isin=VT.key, symbol="VT", name="a fund", currency="USD",
                        price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
        session.add(fund)
        session.flush()
        claim = SecurityClaim(
            security_id=fund.id, field=ClaimField.ISIN, value=VT.key, status=ClaimStatus.ACCEPTED,
            created_at=datetime.now(UTC), answered_at=datetime.now(UTC), final=False,
        )  # fmt: skip
        session.add(claim)
        session.commit()
        assert can_undo(session, claim)
        ref = SecurityRef(key="VT", name="a fund", isin=VT.key, symbol="VT", currency="USD",
                          price_unit=PriceUnit.MAJOR)  # fmt: skip
        service = ImportService(session, settings, portfolio, TODAY)
        assert service._security_id(ref) == fund.id
        assert can_undo(session, claim) is is_demo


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


def test_the_demos_mortgage_asks_for_one_notice(
    db: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(build, "generate", lambda today, book: replace(
        bank_only(today, book), home_files=generate(today, book).home_files))  # fmt: skip
    built = build_demo(db.sessions, settings, TODAY)
    monkeypatch.setattr("tik.api.routes.properties.local_today", lambda: TODAY)
    with TestClient(create_app()) as client:
        headers = {"X-Tik-Portfolio": str(built.portfolio_id)}
        home, flat = client.get("/api/properties", headers=headers).json()
        _, figures = client.get("/api/analytics/properties", headers=headers).json()["properties"]
    mortgage = home["mortgage"]
    assert mortgage["missing_notices"] == [f"{TODAY.year}-02-01"]
    last = next(y for y in mortgage["years"] if y["year"] == TODAY.year - 1)
    assert [m["basis"] for m in last["months"]].count("worked_out") == 1
    assert float(last["difference"]) == 0
    assert home["estimate"]["mortgage_known_from"] is None  # from the purchase on
    # Its price was paid in four payments, one of them the mortgage's loan, the last with the keys.
    assert [(p["amount"], p["paid_by"]) for p in home["payments"]] == [
        ("370000", "owner"), ("900000", "mortgage"), ("280000", "owner"), ("300000", "owner"),
    ]  # fmt: skip
    assert float(home["to_pay"]) == 0
    assert float(home["estimate"]["owed_to_seller"]) == 0
    assert home["estimate"]["loan_gap"] is None
    # The rented one has only its yearly statements, and a line of cash on cash.
    assert flat["mortgage"]["missing_notices"] == []
    assert figures["cash_on_cash"]["end"] == f"{TODAY.year - 1}-12-31"
    assert figures["cash_on_cash"]["rate"] is not None
    # A tenth of a year's rent, paid the January after it; some of the first was given back.
    taxes = [(p["end"][:4], float(p["income_tax"])) for p in figures["periods"] if p["income_tax"]]
    assert sorted(taxes) == [("2023", 1440 - 180), ("2024", 3990), ("2025", 4480), ("2026", 4600)]
    assert float(figures["income_tax"]) == 14330
    # It was last checked against sales of similar homes.
    sold = flat["values"][-1]
    assert sold["kind"] == flat["estimate"]["checked_kind"] == "comparable_sales"
    assert len(sold["sales"]) == 4 and float(sold["low"]) < float(sold["amount"])
    # One of them in its own building.
    assert [same_building(s["land_parcel"], flat["land_parcel"]) for s in sold["sales"]] == [
        True, False, False, False]  # fmt: skip
