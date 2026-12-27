"""Funder from a computer, for a hosted tik (old#399): the hosted refresh never asks Funder, and
`tik refresh-market-data --funds` asks only Funder, for the database it is pointed at, without
ever migrating one that isn't a local SQLite file. No network; invented values."""

from __future__ import annotations

import copy
import socket
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from tik.api.routes.marketdata import job_out
from tik.cli import main
from tik.config import Settings
from tik.db import migrate as migrate_module
from tik.db.enums import (
    FetchStatus,
    JobKind,
    JobStatus,
    PriceSource,
    PriceUnit,
    SecurityKind,
)
from tik.db.migrate import alembic_config
from tik.db.models import FundExposure, Job, MarketdataFetch, Price
from tik.db.session import Database, open_database
from tik.marketdata.refresh import (
    Quotes,
    RefreshReport,
    fund_outcomes,
    funder_number,
    held_securities,
    refresh,
    refresh_funds,
    refresh_prices,
)

from .test_funder import page
from .test_prices import TODAY, History, holding, security

FUNDER_URL = "https://www.funder.co.il/fund/5100000"
FAKE_PW = "hunter2hunter2"
FAKE_URL = f"postgresql+psycopg://app:{FAKE_PW}@127.0.0.1:1/tik"


def fund(session: Session, number: str = "5100000", **kw: object) -> object:
    sec = security(tase_number=number, name=f"Fund {number}", kind=SecurityKind.MONEY_MARKET, **kw)
    holding(session, sec, date(2025, 3, 8), "101.30")
    return sec


def etf(session: Session) -> object:
    """A security Yahoo prices: in the catalog, so not Funder's."""
    sec = security(name="Etf", kind=SecurityKind.ETF)
    holding(session, sec, date(2025, 3, 8), "37900")
    return sec


def store_funder_price(session: Session, security_id: int, day: date) -> None:
    session.add(Price(security_id=security_id, date=day, source=PriceSource.FUNDER,
                      close=D("101.25"), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    session.flush()


def no_funder(url: str) -> str:
    raise AssertionError(f"asked {url}")


def test_one_place_decides_what_funder_prices(session: Session) -> None:
    default = fund(session, "5100000")  # a number the catalog doesn't know
    explicit = fund(session, "5100001", ticker="FUNDER")
    on_yahoo = etf(session)  # the catalog's
    letters = fund(session, "ABC", ticker="FUNDER")  # no digits: Funder can't be asked
    own = fund(session, "5100002", ticker="X.TA")
    assert funder_number(session, default) == "5100000"  # type: ignore[arg-type]
    assert funder_number(session, explicit) == "5100001"  # type: ignore[arg-type]
    assert funder_number(session, on_yahoo) is None  # type: ignore[arg-type]
    assert funder_number(session, letters) is None  # type: ignore[arg-type]
    assert funder_number(session, own) is None  # type: ignore[arg-type]
    chosen = [s.tase_number for s in held_securities(session) if funder_number(session, s)]
    assert chosen == ["5100000", "5100001"]


def test_hosted_refresh_never_asks_funder_and_does_not_fail(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TIK_TASK_JOB", "tik-task")
    known = fund(session, "5100000")  # default, Funder priced it before
    store_funder_price(session, known.id, date(2025, 3, 6))  # type: ignore[attr-defined]
    chosen = fund(session, "5100001", ticker="FUNDER")  # set by the user, nothing stored yet
    unknown = fund(session, "5100002")  # default, never priced, never asked: not "no ticker"
    refused = fund(session, "5100003")  # default, and the fetch log says Funder hasn't it
    session.add(MarketdataFetch(source="funder", key="FUNDER:5100003", range_from=None,
                                range_to=None, rows_received=0, status=FetchStatus.ERROR,
                                error="NotOnFunder: Funder has no fund 5100003",
                                fetched_at=datetime.now(UTC)))  # fmt: skip
    forbidden = fund(session, "5100004")  # default; the log shows another failure, not that
    session.add(MarketdataFetch(source="funder", key="FUNDER:5100004", range_from=None,
                                range_to=None, rows_received=0, status=FetchStatus.ERROR,
                                error="HTTPError: HTTP Error 403: Forbidden",
                                fetched_at=datetime.now(UTC)))  # fmt: skip
    yahoo = History({date(2025, 3, 10): D("37950")})
    on_yahoo = security(tase_number="9000001", name="Share", ticker="X.TA")
    holding(session, on_yahoo, date(2025, 3, 8), "37900")
    report = RefreshReport()
    refresh_prices(session, yahoo, TODAY, report, no_funder)
    assert not report.failed
    by_security = {sid: (level, note) for sid, level, note in report.results if sid is not None}
    level, note = by_security[known.id]  # type: ignore[attr-defined]
    assert (level, note.code, note.params) == ("info", "prices_separate", {"date": "2025-03-06"})
    assert str(note) == "its prices are updated separately; the newest is from 06/03/2025"
    level, note = by_security[chosen.id]  # type: ignore[attr-defined]
    assert (level, note.code) == ("info", "prices_separate_none")
    for security_ in (unknown, forbidden):
        level, note = by_security[security_.id]  # type: ignore[attr-defined]
        assert (level, note.code) == ("info", "prices_separate_none")
    level, note = by_security[refused.id]  # type: ignore[attr-defined]
    assert (level, note.code) == ("warning", "no_ticker")
    assert [c for c, *_ in yahoo.calls] == ["X.TA"]  # everything else as before
    asked = session.scalars(select(MarketdataFetch).where(MarketdataFetch.source == "funder"))
    assert len(asked.all()) == 2  # only the two seeded rows
    assert session.scalars(select(FundExposure)).all() == []


def test_a_server_that_runs_its_own_refresh_asks_funder(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TIK_MODE", "server")
    monkeypatch.setenv("TIK_TASK_RUNNER", "in_process")
    fund(session, "5100000")
    asked: list[str] = []

    def get(url: str, *_a: object, **_k: object) -> bytes:
        asked.append(url)
        raise OSError("no network in tests")

    refresh_prices(session, History({}), TODAY, RefreshReport(), get)  # type: ignore[arg-type]
    assert asked and all("5100000" in url for url in asked)


def test_the_date_is_the_newest_shared_price_never_a_portfolios_own(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TIK_TASK_JOB", "tik-task")
    sec = fund(session)  # its holdings report (a portfolio's own row) is dated 08/03/2025
    report = RefreshReport()
    refresh_prices(session, History({}), TODAY, report, no_funder)
    (found,) = [n for _, _, n in report.results]
    assert found.code == "prices_separate_none"  # the report's price isn't a shared one
    for source, day in ((PriceSource.FUNDER, 3), (PriceSource.MAYA_FILE, 7),
                        (PriceSource.MANUAL, 5), (PriceSource.TRANSACTION, 12),
                        (PriceSource.HOLDINGS_REPORT, 13), (PriceSource.YFINANCE, 14)):  # fmt: skip
        session.add(
            Price(
                security_id=sec.id,
                date=date(2025, 3, day),
                source=source,  # type: ignore[attr-defined]
                close=D(1),
                currency="ILS",
                unit=PriceUnit.AGOROT,
            )
        )
    session.flush()
    report = RefreshReport()
    refresh_prices(session, History({}), TODAY, report, no_funder)
    (found,) = [n for _, _, n in report.results]
    assert (found.code, found.params) == ("prices_separate", {"date": "2025-03-07"})


def test_a_stored_refresh_shows_the_newest_price_stored_since(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The local command writes prices without a refresh: the last one's result says their day
    (old#411), in the lines and the results, and changes nothing in the stored job."""
    monkeypatch.setenv("TIK_TASK_JOB", "tik-task")
    known, first, same, other = (fund(session, f"510000{i}").id for i in range(4))  # type: ignore[attr-defined]
    for sid in (known, same):
        store_funder_price(session, sid, date(2025, 3, 6))
    report = RefreshReport()
    refresh_prices(session, History({}), TODAY, report, no_funder)
    stored = {
        "general": [],
        "securities": [[i, text] for i, text in report.securities],
        "results": [
            {"security_id": i, "level": level, "code": n.code, "params": n.params, "text": str(n)}
            for i, level, n in report.results
        ],
    }
    job = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.SUCCEEDED,
              created_at=datetime.now(UTC), result_json=copy.deepcopy(stored))  # fmt: skip
    session.add(job)
    for sid in (known, first, other):
        store_funder_price(session, sid, date(2025, 3, 9))
    session.add(Price(security_id=known, date=date(2025, 3, 10), source=PriceSource.TRANSACTION,
                      close=D(1), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    session.flush()
    out = job_out(session, job, {known, first, same}, 1)
    new, old = {"date": "2025-03-09"}, {"date": "2025-03-06"}  # never a portfolio's own price
    assert {r.security_id: (r.code, r.params) for r in out.results} == {
        known: ("prices_separate", new),
        first: ("prices_separate", new),  # had none at the refresh
        same: ("prices_separate", old),
    }
    assert len(out.lines) == 3  # each said once, not with its old day too
    assert sum("09/03/2025" in line for line in out.lines) == 2
    assert job.result_json == stored
    # A price that is gone isn't claimed.
    session.execute(delete(Price).where(Price.security_id == same))
    (gone,) = job_out(session, job, {same}, 1).results
    assert (gone.code, gone.params) == ("prices_separate_none", {})


def test_the_whole_hosted_refresh_makes_no_funder_request(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TIK_TASK_JOB", "tik-task")
    sec = fund(session, ticker="FUNDER")
    store_funder_price(session, sec.id, date(2025, 3, 6))  # type: ignore[attr-defined]
    urls: list[str] = []

    def get(url: str) -> str:
        urls.append(url)
        if "funder" in url:
            raise AssertionError("Funder was asked")
        return ""

    report = refresh(session, TODAY, get, History({}), lambda *_: None)  # type: ignore[arg-type]
    assert not any("funder" in u for u in urls)
    assert any(n.code == "prices_separate" for _, _, n in report.results)
    # (the fake CPI answer fails; the fund's own result doesn't)
    assert not any(level == "failure" for sid, level, _ in report.results if sid is not None)


def test_locally_funder_is_asked_as_before(session: Session) -> None:
    sec = fund(session, ticker="FUNDER")
    urls: list[str] = []

    def get(url: str) -> str:
        urls.append(url)
        return page([{"c": "2025-03-06", "p": 101.25}])

    report = RefreshReport()
    refresh_prices(session, History({}), TODAY, report, get)
    assert urls == [FUNDER_URL] and not report.failed
    assert session.scalars(select(FundExposure)).all() != []
    assert sec is not None


def test_funds_only_asks_funder_for_held_funds_and_reports_only_them(session: Session) -> None:
    fund(session, "5100000")
    fund(session, "5100001", ticker="FUNDER")
    etf(session)
    unset = security(tase_number=None, symbol="ZZ", name="Unset", currency="USD")
    holding(session, unset, date(2025, 3, 8), None)  # no ticker: not this command's business
    urls: list[str] = []

    def get(url: str) -> str:
        urls.append(url)
        return page([{"c": "2025-03-06", "p": 101.25}, {"c": "2025-03-10", "p": 101.28}])

    report = refresh_funds(session, TODAY, get)
    assert urls == [FUNDER_URL, "https://www.funder.co.il/fund/5100001"]
    assert not report.failed
    assert report.lines == [
        "Fund 5100000 (5100000): 2 new price(s) from FUNDER:5100000",
        "Fund 5100001 (5100001): 2 new price(s) from FUNDER:5100001",
    ]
    assert {r.source for r in session.scalars(select(Price))} == {PriceSource.FUNDER}
    assert {f.source for f in session.scalars(select(MarketdataFetch))} == {"funder"}
    assert len(session.scalars(select(FundExposure)).all()) == 2


def test_funds_only_still_checks_and_fails_like_the_refresh(session: Session) -> None:
    fund(session)
    report = refresh_funds(session, TODAY, lambda url: "<html>redesigned</html>")
    assert report.failed and "no price history" in report.lines[0]
    assert session.scalars(select(Price)).all() == []
    fetch = session.scalars(select(MarketdataFetch)).one()
    assert fetch.status is FetchStatus.ERROR


def test_funds_only_with_a_default_funder_lacks(session: Session) -> None:
    """The default Funder turns out not to have is "no ticker" when it is asked."""
    from email.message import Message
    from urllib.error import HTTPError

    fund(session)

    def not_a_fund(url: str) -> str:
        raise HTTPError(url, 302, "Found", Message(), None)

    report = refresh_funds(session, TODAY, not_a_fund)
    assert [n.code for _, _, n in report.results] == ["no_ticker"]
    assert not report.failed


# --- the command -------------------------------------------------------------------------------


def add_fund(settings: Settings) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        fund(s)
        s.commit()
    db.close()


def jobs(settings: Settings) -> list[Job]:
    db = open_database(settings)
    with db.sessions() as s:
        found = list(s.scalars(select(Job)))
    db.close()
    return found


@pytest.fixture
def funder_page(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    urls: list[str] = []

    def get(url: str) -> str:
        urls.append(url)
        return page([{"c": "2025-03-06", "p": 101.25}])

    def never(*_a: object) -> object:
        raise AssertionError("not --funds' business")

    monkeypatch.setattr("tik.marketdata.refresh.http_get", get)
    monkeypatch.setattr("tik.marketdata.refresh.yfinance_history", never)
    return urls


@pytest.mark.sqlite_only  # a Postgres database isn't a local one: its output is the short one below
def test_cli_funds_on_a_local_database(
    settings: Settings, funder_page: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    add_fund(settings)
    assert main(["refresh-market-data", "--funds"]) == 0
    out = capsys.readouterr().out
    assert out == "Fund 5100000 (5100000): 1 new price(s) from FUNDER:5100000\n"
    assert funder_page == [FUNDER_URL]  # no CPI, no rates
    assert jobs(settings) == []  # not a job: the app's last refresh stays the hosted one


def test_cli_funds_with_nothing_to_do_and_a_failure(
    settings: Settings, funder_page: list[str], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    assert main(["refresh-market-data", "--funds"]) == 0
    assert capsys.readouterr().out == "no fund prices to refresh\n"
    add_fund(settings)
    monkeypatch.setattr("tik.marketdata.refresh.http_get", lambda url: "<html>x</html>")
    assert main(["refresh-market-data", "--funds"]) == 1


def test_cli_funds_refuses_when_hosted(
    settings: Settings, funder_page: list[str], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    add_fund(settings)
    monkeypatch.setenv("TIK_TASK_JOB", "tik-task")
    assert main(["refresh-market-data", "--funds"]) == 1
    assert "run this on your computer" in capsys.readouterr().out
    assert funder_page == []


def add_rebuild(settings: Settings, **fields: object) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        s.add(Job(kind=JobKind.REBUILD, **fields))
        s.commit()
    db.close()


def test_cli_funds_refuses_during_a_rebuild_but_not_after_a_dead_one(
    settings: Settings, funder_page: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    add_fund(settings)
    now = datetime.now(UTC)
    add_rebuild(settings, status=JobStatus.RUNNING, created_at=now, started_at=now)
    assert main(["refresh-market-data", "--funds"]) == 1
    assert "a rebuild is running" in capsys.readouterr().out
    assert funder_page == []
    db = open_database(settings)  # the rebuild died: its clock ran out
    with db.sessions() as s:
        job = s.scalars(select(Job)).one()
        job.started_at = now - timedelta(hours=5)
        job.created_at = now - timedelta(hours=5)
        s.commit()
    db.close()
    assert main(["refresh-market-data", "--funds"]) == 0
    add_rebuild(settings, status=JobStatus.PENDING, created_at=now)  # waiting to start
    assert main(["refresh-market-data", "--funds"]) == 1
    add_rebuild(settings, status=JobStatus.SUCCEEDED, created_at=now)
    assert funder_page == [FUNDER_URL]


class Migrations:
    """`migrate` and a connection to a "hosted" database that is a migrated local one."""

    def __init__(self, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
        self.settings, self.calls = settings, 0
        monkeypatch.setenv("TIK_DB_URL", FAKE_URL)  # not SQLite: the hosted kind of address
        monkeypatch.setattr("tik.cli.migrate", self.migrate)
        monkeypatch.setattr(migrate_module, "migrate", self.migrate)
        monkeypatch.setattr("tik.db.session.open_database", self.open)

    def migrate(self, *_a: object, **_k: object) -> None:
        self.calls += 1
        raise AssertionError("a database that isn't a local SQLite file is never migrated")

    def open(self, _settings: Settings) -> Database:
        return open_database(self.settings)

    def revision(self, revision: str | None) -> None:
        db = open_database(self.settings)
        with db.engine.begin() as conn:
            conn.execute(text("DELETE FROM alembic_version"))
            if revision is not None:
                conn.execute(text("INSERT INTO alembic_version VALUES (:r)"), {"r": revision})
        db.close()


def test_a_non_sqlite_database_is_never_migrated_and_its_job_list_stays_empty(
    settings: Settings, funder_page: list[str], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    add_fund(settings)
    hosted = Migrations(settings, monkeypatch)
    assert main(["refresh-market-data", "--funds"]) == 0
    assert hosted.calls == 0 and funder_page == [FUNDER_URL]
    assert FAKE_PW not in capsys.readouterr().out
    assert jobs(settings) == []


def test_a_schema_behind_or_ahead_is_refused_in_plain_words(
    settings: Settings, funder_page: list[str], capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    add_fund(settings)
    hosted = Migrations(settings, monkeypatch)
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(alembic_config(settings.db_url))
    head = script.get_current_head()
    assert head is not None
    older = script.get_revision(head).down_revision
    assert isinstance(older, str)
    hosted.revision(older)
    assert main(["refresh-market-data", "--funds"]) == 1
    assert "behind this version of tik: wait for the deploy" in capsys.readouterr().out
    hosted.revision(None)  # an empty database
    assert main(["refresh-market-data", "--funds"]) == 1
    assert "wait for the deploy" in capsys.readouterr().out
    hosted.revision("ffffffffffff")  # a revision this checkout doesn't know
    assert main(["refresh-market-data", "--funds"]) == 1
    assert "newer version of tik than this checkout: update the checkout" in (
        capsys.readouterr().out
    )
    assert funder_page == [] and hosted.calls == 0


def test_a_failed_connection_prints_one_fixed_sentence_without_the_address(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    funder_page: list[str],
) -> None:  # fmt: skip
    monkeypatch.setenv("TIK_DB_URL", FAKE_URL)  # nothing listens on port 1
    assert main(["refresh-market-data", "--funds"]) == 1
    seen = capsys.readouterr()
    assert seen.out.strip() == (
        "couldn't use the database: check its address, the network, the certificates and the "
        "password"
    )
    assert FAKE_PW not in seen.out + seen.err and "127.0.0.1" not in seen.out + seen.err

    def unknown(*args: object, **kwargs: object) -> None:
        raise socket.gaierror(8, "no such name")

    monkeypatch.setattr(socket, "getaddrinfo", unknown)
    monkeypatch.setenv("TIK_DB_URL", f"postgresql+psycopg://app:{FAKE_PW}@[bad")  # no such host
    assert main(["refresh-market-data", "--funds"]) == 1
    seen = capsys.readouterr()
    assert "couldn't use the database" in seen.out and FAKE_PW not in seen.out + seen.err
    assert funder_page == []


def test_a_connection_lost_between_two_funds_keeps_the_first_and_says_to_run_again(
    settings: Settings, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    from tik.marketdata import refresh as refresh_module

    db = open_database(settings)
    with db.sessions() as s:
        fund(s, "5100000")
        fund(s, "5100001")
        s.commit()
    db.close()
    Migrations(settings, monkeypatch)
    monkeypatch.setattr("tik.marketdata.refresh.http_get",
                        lambda url: page([{"c": "2025-03-06", "p": 101.25}]))  # fmt: skip
    real_commit, calls = refresh_module._commit, []

    def commit(session: Session, report: RefreshReport) -> None:
        calls.append(1)
        if len(calls) == 2:  # the second fund's commit: the connection is gone
            raise OperationalError("select 1", {}, Exception(f"password {FAKE_PW}"))
        real_commit(session, report)

    monkeypatch.setattr(refresh_module, "_commit", commit)
    assert main(["refresh-market-data", "--funds"]) == 1
    seen = capsys.readouterr()
    assert "some funds may already be updated; it is safe to run this again" in seen.out
    assert FAKE_PW not in seen.out + seen.err
    db = open_database(settings)
    with db.sessions() as s:
        stored = s.scalars(select(Price)).all()
        assert [p.security_id for p in stored] == [1]  # the first fund kept
    db.close()


def test_another_databases_output_has_no_portfolio_lines_or_report_figures(
    settings: Settings, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        fund(s, "5100000")  # fine
        fund(s, "5100001")  # Funder's page for it is a redesign: fails
        wrong = fund(s, "5100002")  # prices far from this portfolio's report: refused
        s.commit()
        assert wrong is not None
    db.close()

    def get(url: str) -> str:
        if url.endswith("5100001"):
            return "<html>redesigned</html>"
        return page([{"c": "2025-03-06", "p": 250.0 if url.endswith("5100002") else 101.25}])

    monkeypatch.setattr("tik.marketdata.refresh.http_get", get)
    local = main(["refresh-market-data", "--funds"])
    local_out = capsys.readouterr().out
    assert local == 1
    if settings.db_url.startswith("sqlite"):  # a local run keeps its lines
        assert "wrong ticker?" in local_out
    else:  # the suite on Postgres: already not a local database
        assert "wrong ticker?" not in local_out and "%" not in local_out
    # The same on a database that isn't a local SQLite file: outcomes only.
    db = open_database(settings)
    with db.sessions() as s:
        for row in s.scalars(select(Price)):
            s.delete(row)
        s.commit()
    db.close()
    Migrations(settings, monkeypatch)
    assert main(["refresh-market-data", "--funds"]) == 1
    out = capsys.readouterr().out
    assert out.splitlines() == [
        "fund 5100000: new price(s)",
        out.splitlines()[1],
        "fund 5100002: failed: its prices don't match the reports",
        "3 fund(s): 1 updated, 0 with nothing new, 2 failed",
    ]
    assert out.splitlines()[1].startswith("fund 5100001: failed: ")
    assert "%" not in out and "holdings report" not in out and "wrong ticker" not in out


def test_a_collision_with_another_run_is_said_and_not_counted_as_updated(
    settings: Settings, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    db = open_database(settings)
    with db.sessions() as s:
        for number in ("5100000", "5100001", "5100002"):
            fund(s, number)
        s.commit()
        ids = {sec.tase_number: sec.id for sec in held_securities(s)}
    db.close()
    Migrations(settings, monkeypatch)

    def get(url: str) -> str:
        if url.endswith("5100001"):  # the other run stores this fund's price meanwhile
            other = open_database(settings)
            with other.sessions() as s:
                store_funder_price(s, ids["5100001"], date(2025, 3, 6))
                s.commit()
            other.close()
        return page([{"c": "2025-03-06", "p": 101.25}])

    monkeypatch.setattr("tik.marketdata.refresh.http_get", get)
    assert main(["refresh-market-data", "--funds"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "fund 5100000: new price(s)",
        "fund 5100001: nothing stored",
        "fund 5100002: new price(s)",
        "some values were already stored by another refresh; kept those",
        "3 fund(s): 2 updated, 1 with nothing new, 0 failed",
    ]
    db = open_database(settings)
    with db.sessions() as s:  # one price each, and the collided attempt logged as failed
        assert sorted(p.security_id for p in s.scalars(select(Price))) == sorted(ids.values())
        assert {f.key: f.status for f in s.scalars(select(MarketdataFetch))} == {
            "FUNDER:5100000": FetchStatus.OK,
            "FUNDER:5100001": FetchStatus.ERROR,
            "FUNDER:5100002": FetchStatus.OK,
        }
    db.close()


@pytest.mark.parametrize("ticker", [None, "FUNDER"])
def test_the_summary_agrees_with_the_exit_code_for_a_fund_funder_lacks(
    ticker: str | None, settings: Settings, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """A default Funder doesn't have isn't a failure; one the user set to Funder is."""
    from email.message import Message
    from urllib.error import HTTPError

    db = open_database(settings)
    with db.sessions() as s:
        fund(s, "5100000")
        fund(s, "5100001", ticker=ticker)
        s.commit()
    db.close()
    Migrations(settings, monkeypatch)

    def get(url: str) -> str:
        if url.endswith("5100001"):
            raise HTTPError(url, 302, "Found", Message(), None)
        return page([{"c": "2025-03-06", "p": 101.25}])

    monkeypatch.setattr("tik.marketdata.refresh.http_get", get)
    code = main(["refresh-market-data", "--funds"])
    lines = capsys.readouterr().out.splitlines()
    if ticker is None:
        assert code == 0
        assert lines[1:] == [
            "fund 5100001: Funder doesn't have it",
            "2 fund(s): 1 updated, 0 with nothing new, 0 failed, 1 not on Funder",
        ]
    else:
        assert code == 1
        assert lines[1].startswith("fund 5100001: failed: ")
        assert lines[2:] == ["2 fund(s): 1 updated, 0 with nothing new, 1 failed"]


def test_the_plain_refresh_command_still_asks_everything(
    settings: Settings, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import select as sa_select

    from tik.db.enums import TransactionType
    from tik.db.models import Account, Import, Transaction

    db = open_database(settings)
    with db.sessions() as s:
        sec = fund(s)
        s.add(security_for_yahoo := security(tase_number="9000001", name="Share", ticker="X.TA"))
        holding(s, security_for_yahoo, date(2025, 3, 8), "37900")
        account = s.scalars(sa_select(Account)).first()
        imp = s.scalars(sa_select(Import)).first()
        assert account is not None and imp is not None
        s.add(
            Transaction(
                account_id=account.id,
                import_id=imp.id,
                security_id=sec.id,  # type: ignore[attr-defined]
                fingerprint="f",
                value_date=date(2025, 3, 3),
                type=TransactionType.CASH_DEPOSIT,
                raw_action="x",
                currency="USD",
                amount_ccy=D(100),
                raw_json={},
            )
        )  # a dollar row: rates are asked
        s.commit()
    db.close()
    urls: list[str] = []
    symbols: list[str] = []

    def get(url: str) -> str:
        urls.append(url)
        if "funder" in url:
            return page([{"c": "2025-03-06", "p": 101.25}])
        return ""

    def yahoo(symbol: str, start: date, end: date) -> Quotes:
        symbols.append(symbol)
        return Quotes({date(2025, 3, 10): D("37950")}, "ILA")

    monkeypatch.setattr("tik.marketdata.refresh.http_get", get)
    monkeypatch.setattr("tik.marketdata.refresh.yfinance_history", yahoo)
    code = main(["refresh-market-data"])
    assert any("cbs.gov.il" in u for u in urls)  # CPI
    assert any("boi.gov.il" in u for u in urls)  # rates
    assert FUNDER_URL in urls and "X.TA" in symbols  # Funder and Yahoo
    assert code == 1  # the empty fake CPI and rates answers fail the run, as they always did
    assert "new price(s) from FUNDER:5100000" in capsys.readouterr().out


def test_the_outcomes_count_only_a_fetch_from_the_last_stored_close(session: Session) -> None:
    """How long the whole range is comes from the holders' rows; what is new since doesn't."""
    fund(session)
    days = [{"c": "2025-03-06", "p": 101.25}]
    first = refresh_funds(session, TODAY, lambda _url: page(days))
    assert fund_outcomes(session, first)[0].startswith("fund 5100000: new price(s)")
    days += [{"c": "2025-03-09", "p": 101.26}, {"c": "2025-03-10", "p": 101.27}]
    then = refresh_funds(session, TODAY, lambda _url: page(days))
    assert fund_outcomes(session, then)[0].startswith("fund 5100000: 2 new price(s)")
