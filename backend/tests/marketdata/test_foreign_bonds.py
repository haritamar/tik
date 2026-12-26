"""Which foreign securities are bonds (#38): by a Treasury ISIN, OpenFIGI's answers or the
Treasury's auction records, else the ticker question. The answers have the sources' shapes, with
invented identifiers."""

from __future__ import annotations

import io
import json
import urllib.error
from datetime import date, timedelta
from decimal import Decimal as D
from email.message import Message
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik.db.enums import FetchStatus, KindSource, PriceUnit, SecurityKind
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    MarketdataFetch,
    Portfolio,
    Security,
    Transaction,
)
from tik.importers.base import SecurityRef
from tik.marketdata import foreign_bonds
from tik.marketdata.edit import set_ticker
from tik.marketdata.foreign_bonds import BondLookupError, by_isin, by_symbol, find_bonds
from tik.marketdata.kinds import reclassify_all
from tik.marketdata.refresh import (
    Quotes,
    RefreshReport,
    held_securities,
    refresh,
    refresh_prices,
)
from tik.reconcile.early_reports import early_cuts
from tik.reconcile.fund_questions import ticker_questions
from tik.reconcile.kind_questions import (
    KindClosedError,
    answer_kind,
    kind_questions,
    shared_open,
)

from ..test_claims import Desk, desk  # noqa: F401
from .test_found_tickers import DAYS, TODAY, foreign

K = SecurityKind
CORPORATE = "US00000AAA11"
SHARE = "US0000000019"
TREASURY = "US912810ZZ99"
FLOATER = "ACME FLOAT 01/15/30"
BILL, MATURITY, CUSIP = "B 07/10/25", "2025-07-10", "912797ZZ9"


def listing(sector: str) -> dict[str, Any]:
    return {"figi": "BBG000000000", "name": "ACME", "ticker": "ACME", "exchCode": "US",
            "securityType": "GLOBAL", "marketSector": sector, "securityType2": sector}  # fmt: skip


class OpenFigi:
    """`isins`: the sectors of each ISIN's listings; `symbols`: how many results by sector."""

    def __init__(
        self,
        isins: dict[str, list[str]] | None = None,
        symbols: dict[str, dict[str, int]] | None = None,
    ) -> None:
        self.isins, self.symbols = isins or {}, symbols or {}
        self.asked: list[tuple[str, Any]] = []
        self.error: Exception | None = None

    def __call__(self, path: str, body: Any) -> Any:
        self.asked.append((path, body))
        if self.error:
            raise self.error
        if path == "mapping":
            assert len(body) <= 10 and all(job["idType"] == "ID_ISIN" for job in body)
            return [
                {"data": [listing(s) for s in self.isins[job["idValue"]]]}
                if job["idValue"] in self.isins
                else {"warning": "No identifier found."}
                for job in body
            ]
        assert path == "filter"
        counts = self.symbols.get(body["query"], {})
        if sector := body.get("marketSecDes"):
            counts = {sector: counts.get(sector, 0)}
        found = [listing(s) for s, n in counts.items() for _ in range(n)]
        return {"total": len(found), "data": found[:100]}


class Treasury:
    def __init__(self, *cusips: str, day: str = MATURITY) -> None:
        self.rows = [{"cusip": c, "security_type": "Bill", "maturity_date": day} for c in cusips]
        self.asked: list[str] = []

    def __call__(self, url: str) -> str:
        self.asked.append(parse_qs(urlsplit(url).query)["filter"][0])
        return json.dumps({"data": self.rows, "meta": {"count": len(self.rows)}})


def run(
    session: Session, figi: OpenFigi, get: Any = None, today: date = TODAY
) -> list[tuple[int | None, str]]:
    report = RefreshReport()
    find_bonds(session, today, report, get or Treasury(), figi)
    assert not report.failed
    return [(i, note.code) for i, _, note in report.results]


def kind(session: Session, security: Security) -> tuple[SecurityKind, KindSource | None]:
    session.refresh(security)
    return security.kind, security.kind_source


def statuses(session: Session) -> list[FetchStatus]:
    return list(session.scalars(select(MarketdataFetch.status).where(
        MarketdataFetch.source == foreign_bonds.SOURCE).order_by(MarketdataFetch.id)))  # fmt: skip


def asks(session: Session) -> list[str]:
    [portfolio] = session.scalars(select(Portfolio)).all()
    return [q.name for q in ticker_questions(session, portfolio.id, TODAY)]


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x.invalid", code, "no", Message(), io.BytesIO())


FOUND = (K.BOND, KindSource.CATALOG)
UNKNOWN = (K.ETF, None)


@pytest.mark.postgres  # new columns
def test_a_treasury_isin_is_a_bond_without_a_request(session: Session) -> None:
    s = foreign(session, isin=TREASURY)
    figi = OpenFigi()
    assert asks(session) == ["Foreign fund"]
    assert run(session, figi) == [(s.id, "bond_found")]
    assert kind(session, s) == FOUND and s.cusip is None
    assert figi.asked == [] and statuses(session) == [] and asks(session) == []
    # The kind stays: a migration applies the rule to every security, also one with a bank's number.
    assert s.tase_number and not reclassify_all(session)
    assert run(session, figi) == []


def test_another_issuers_912_is_asked_like_any_isin(session: Session) -> None:
    s = foreign(session, isin="US9129000008")
    run(session, OpenFigi({"US9129000008": ["Equity", "Equity"]}))
    assert kind(session, s) == UNKNOWN


def test_a_corporate_isin_is_a_bond_by_openfigi_and_a_share_is_left(session: Session) -> None:
    s = foreign(session, isin=CORPORATE)
    figi = OpenFigi({CORPORATE: ["Corp", "Corp"], SHARE: ["Equity"]})
    assert run(session, figi) == [(s.id, "bond_found")]
    assert kind(session, s) == FOUND
    [log] = session.scalars(select(MarketdataFetch)).all()
    assert (log.status, log.rows_received) == (FetchStatus.OK, 1) and CORPORATE not in log.key


@pytest.mark.parametrize("sectors", [["Equity"], ["Corp", "Equity"], ["M-Mkt"]])
def test_what_isnt_all_bonds_stays_and_is_never_asked_again(
    session: Session, sectors: list[str]
) -> None:
    s = foreign(session, isin=SHARE)
    figi = OpenFigi({SHARE: sectors})
    assert run(session, figi) == []
    assert kind(session, s) == UNKNOWN and asks(session) == ["Foreign fund"]
    run(session, figi, today=TODAY + timedelta(days=400))
    assert len(figi.asked) == 1


def test_no_answer_is_asked_again_after_a_month(session: Session) -> None:
    s = foreign(session, isin=CORPORATE)
    figi = OpenFigi()
    run(session, figi)
    assert statuses(session) == [FetchStatus.EMPTY] and asks(session) == ["Foreign fund"]
    run(session, figi, today=TODAY + timedelta(days=29))
    assert len(figi.asked) == 1
    figi.isins = {CORPORATE: ["Corp"]}
    run(session, figi, today=TODAY + timedelta(days=30))
    assert len(figi.asked) == 2 and kind(session, s) == FOUND


def test_a_failure_is_logged_and_asked_again_the_next_day(session: Session) -> None:
    s = foreign(session, isin=CORPORATE)
    figi = OpenFigi({CORPORATE: ["Corp"]})
    figi.error = http_error(500)
    run(session, figi)
    run(session, figi)
    assert statuses(session) == [FetchStatus.ERROR] and len(figi.asked) == 1
    figi.error = None
    run(session, figi, today=TODAY + timedelta(days=1))
    assert kind(session, s) == FOUND


@pytest.mark.parametrize(("isin", "symbol"), [(CORPORATE, None), (None, FLOATER)])
def test_over_the_limit_the_rest_waits_and_nothing_is_logged(
    session: Session, isin: str | None, symbol: str | None
) -> None:
    foreign(session, isin=isin, symbol=symbol)
    figi = OpenFigi()
    figi.error = http_error(429)
    run(session, figi)
    assert len(figi.asked) == 1 and statuses(session) == []


def test_isins_go_ten_in_a_request(session: Session) -> None:
    first = foreign(session, isin=CORPORATE)
    account = session.scalars(select(Account)).first()
    assert account is not None
    for n in range(11):
        copy = Security(name=f"Paper {n}", isin=f"US00000BBB{n:02}", currency="USD",
                        price_unit=first.price_unit, kind=K.ETF)  # fmt: skip
        session.add(copy)
        session.flush()
        row = first_row(session, first)
        row.security_id = copy.id
        session.add(row)
    session.flush()
    figi = OpenFigi({CORPORATE: ["Corp"], "US00000BBB10": ["Govt"]})
    run(session, figi)
    assert [len(body) for _, body in figi.asked] == [10, 2]
    bonds = session.scalars(select(Security.isin).where(Security.kind == K.BOND)).all()
    assert sorted(b or "" for b in bonds) == [CORPORATE, "US00000BBB10"]


def first_row(session: Session, security: Security) -> Any:
    """A holdings row like the security's first one, to give to another security."""
    [like, *_] = session.scalars(
        select(HoldingsSnapshot).where(HoldingsSnapshot.security_id == security.id)
    )
    return HoldingsSnapshot(account_id=like.account_id, import_id=like.import_id, as_of=like.as_of,
                            quantity=like.quantity, price=like.price,
                            price_unit=like.price_unit)  # fmt: skip


def test_a_bill_the_auctions_have_is_a_bond_with_its_cusip(session: Session) -> None:
    s = foreign(session, isin=None, symbol=BILL, report_price=D("0.985"))
    treasury = Treasury(CUSIP, CUSIP)  # sold in two auctions
    assert run(session, OpenFigi(), treasury) == [(s.id, "bond_found")]
    assert kind(session, s) == FOUND and s.cusip == CUSIP and asks(session) == []
    assert treasury.asked == [f"security_type:eq:Bill,maturity_date:eq:{MATURITY}"]


@pytest.mark.parametrize("cusips", [(), (CUSIP, "912797YY1")])
def test_a_bill_without_one_match_is_asked(session: Session, cusips: tuple[str, ...]) -> None:
    s = foreign(session, isin=None, symbol=BILL, report_price=D("0.985"))
    figi = OpenFigi({}, {BILL: {"Govt": 1}})
    run(session, figi, Treasury(*cusips))
    assert kind(session, s) == UNKNOWN and s.cusip is None and asks(session) == ["Foreign fund"]
    assert figi.asked == [] and statuses(session) == [FetchStatus.EMPTY]


@pytest.mark.parametrize(
    ("symbol", "currency", "price"),
    [
        (BILL, "USD", D("1")),  # not below its face value
        (BILL, "USD", D("98.5")),  # by the unit, not by the face value
        (BILL, "USD", None),
        (BILL, "EUR", D("0.985")),
        ("B 13/40/25", "USD", D("0.985")),
        ("B 05/01/25", "USD", D("0.985")),  # every report is from after it matured
        ("B", "USD", D("0.985")),
        ("ACME", "USD", D("0.985")),
        (None, "USD", D("0.985")),
    ],
)
def test_what_doesnt_look_like_a_bond_asks_nobody(
    session: Session, symbol: str | None, currency: str, price: D | None
) -> None:
    s = foreign(session, isin=None, symbol=symbol, currency=currency, report_price=price)
    figi, treasury = OpenFigi(), Treasury(CUSIP)
    run(session, figi, treasury)
    assert kind(session, s) == UNKNOWN and figi.asked == [] and treasury.asked == []


@pytest.mark.parametrize(
    ("counts", "is_bond", "requests"),
    [
        ({"Corp": 3}, True, 1),
        ({"Corp": 2, "Govt": 1}, True, 1),
        ({"Corp": 2, "Equity": 1}, False, 1),
        ({"Corp": 120, "Govt": 30}, True, 3),
        ({"Corp": 120, "Equity": 1}, False, 3),  # the share isn't in the first hundred
        ({}, False, 1),
    ],
)
def test_a_symbol_like_a_bonds_needs_every_result_to_be_one(
    session: Session, counts: dict[str, int], is_bond: bool, requests: int
) -> None:
    s = foreign(session, isin=None, symbol=FLOATER)
    figi = OpenFigi({}, {FLOATER: counts})
    run(session, figi)
    assert (kind(session, s)[0] is K.BOND) is is_bond
    assert (asks(session) == []) is is_bond
    assert len(figi.asked) == requests


@pytest.mark.parametrize(
    ("symbol", "like"),
    [
        ("ACME 4.25 01/15/30", True),
        ("ACME 4 1/4 1/15/2030", True),
        ("ACME INC 0 01/15/30", True),
        ("ACME 01/15/30", False),
        ("4.25 01/15/30", False),
        ("ACME C 100 01/15/30 X", False),
        ("ACME 4.25", False),
    ],
)
def test_what_a_bonds_symbol_looks_like(symbol: str, like: bool) -> None:
    assert (foreign_bonds.LIKE_A_BOND.fullmatch(symbol) is not None) is like


def test_an_answer_that_cant_be_read_decides_nothing(session: Session) -> None:
    for answer in ([], [{"data": [{"name": "X"}]}], None, [None]):
        with pytest.raises(BondLookupError):
            by_isin(lambda path, body, a=answer: a, [CORPORATE])
    for answer in ({}, {"total": "x", "data": []}, None, {"total": 1, "data": [{}]}):
        with pytest.raises(BondLookupError):
            by_symbol(lambda path, body, a=answer: a, FLOATER)
    s = foreign(session, isin=None, symbol=BILL, report_price=D("0.985"))
    run(session, OpenFigi(), lambda url: "<html>")
    assert statuses(session) == [FetchStatus.ERROR]
    run(session, OpenFigi(), Treasury("not one"), TODAY + timedelta(days=1))
    assert statuses(session) == [FetchStatus.ERROR] * 2 and kind(session, s) == UNKNOWN
    s.symbol = FLOATER
    session.commit()
    run(session, OpenFigi({}, {FLOATER: {"Corp": 1}}), today=TODAY)
    assert kind(session, s) == FOUND  # another symbol is another question


def test_a_failing_symbol_search_is_logged(session: Session) -> None:
    foreign(session, isin=None, symbol=FLOATER)
    figi = OpenFigi()
    figi.error = TimeoutError("slow")
    run(session, figi)
    assert statuses(session) == [FetchStatus.ERROR]


def test_what_is_known_isnt_looked_up(session: Session) -> None:
    s = foreign(session, isin=CORPORATE)
    figi = OpenFigi({CORPORATE: ["Corp"]})
    for change in (
        {"kind": K.STOCK},
        {"kind": K.BOND, "kind_source": KindSource.REPORT},
        {"kind_source": KindSource.MANUAL},
        {"currency": "ILS"},
        {"currency": None},
        {"found_ticker": "VOO"},
        {"ticker": "VOO"},
    ):
        with session.begin_nested() as undo:
            for name, value in change.items():
                setattr(s, name, value)
            session.flush()
            assert not foreign_bonds._undecided(session, s), change
            undo.rollback()
    [portfolio] = session.scalars(select(Portfolio)).all()
    portfolio.is_demo = True
    session.commit()
    run(session, figi)
    assert figi.asked == []


def test_an_answer_given_during_the_request_stays(session: Session) -> None:
    s = foreign(session, isin=CORPORATE)
    figi = OpenFigi({CORPORATE: ["Corp"]})

    def slow(path: str, body: Any) -> Any:
        session.execute(
            Security.__table__.update()  # type: ignore[attr-defined]
            .where(Security.id == s.id)
            .values(kind=K.STOCK, kind_source=KindSource.MANUAL)
        )
        return figi(path, body)

    report = RefreshReport()
    find_bonds(session, TODAY, report, Treasury(), slow)
    assert kind(session, s) == (K.STOCK, KindSource.MANUAL) and report.results == []


def test_the_refresh_looks_before_it_searches_a_ticker(session: Session) -> None:
    s = foreign(session, isin=CORPORATE)
    figi = OpenFigi({CORPORATE: ["Corp"]})
    searched: list[str] = []

    def history(symbol: str, start: date, end: date) -> Quotes:
        return Quotes({d: D(1) for d in DAYS}, "USD")

    report = refresh(session, TODAY, lambda url: '{"month": [], "paging": {"last_page": 1}}',
                     history, ter=lambda symbol: None, mix=lambda symbol: None,
                     search=lambda q: searched.append(q) or [], post=figi)  # fmt: skip
    assert kind(session, s) == FOUND and searched == []
    # There is no ticker to set for a foreign bond, so the refresh doesn't ask for one.
    assert [n.code for i, _, n in report.results if i == s.id] == ["bond_found"]
    set_ticker(session, s, "ACME")  # the kind outlives a ticker set and cleared
    set_ticker(session, s, None)
    assert kind(session, s) == FOUND


def test_a_foreign_fund_still_hears_that_it_has_no_ticker(session: Session) -> None:
    s = foreign(session, isin=None)
    report = RefreshReport()
    refresh_prices(session, lambda *a: Quotes({}), TODAY, report)
    assert [(i, n.code) for i, _, n in report.results] == [(s.id, "no_ticker")]


def test_symbols_over_a_refreshs_share_wait_for_the_next(session: Session) -> None:
    """The filter takes five requests a minute and a symbol up to three."""
    first = foreign(session, isin=None, symbol=FLOATER)
    for n in range(3):
        copy = Security(name=f"Paper {n}", symbol=f"ACME {n}.5 01/15/30", currency="USD",
                        price_unit=first.price_unit, kind=K.ETF)  # fmt: skip
        session.add(copy)
        session.flush()
        row = first_row(session, first)
        row.security_id = copy.id
        session.add(row)
    session.flush()
    figi = OpenFigi()
    run(session, figi)
    assert len(figi.asked) == 3
    run(session, figi, today=TODAY + timedelta(days=1))
    assert len(figi.asked) == 4  # the one left, and none asked twice


def test_a_security_joined_with_another_during_the_request_is_let_go(session: Session) -> None:
    s = foreign(session, isin=CORPORATE)
    security_id = s.id

    def merged(path: str, body: Any) -> Any:
        for model in (Transaction, HoldingsSnapshot):
            session.execute(delete(model).where(model.security_id == security_id),
                            execution_options={"synchronize_session": False})  # fmt: skip
        session.execute(delete(Security).where(Security.id == security_id),
                        execution_options={"synchronize_session": False})  # fmt: skip
        return [{"data": [listing("Corp")]}]

    report = RefreshReport()
    find_bonds(session, TODAY, report, Treasury(), merged)
    assert report.results == [] and session.scalars(select(Security.id)).all() == []


def test_an_error_for_one_isin_is_a_failure_of_that_one(session: Session) -> None:
    s = foreign(session, isin=CORPORATE)
    report = RefreshReport()
    find_bonds(session, TODAY, report, Treasury(), lambda path, body: [{"error": "try later"}])
    assert statuses(session) == [FetchStatus.ERROR]
    run(session, OpenFigi({CORPORATE: ["Corp"]}), today=TODAY + timedelta(days=1))
    assert kind(session, s) == FOUND


def test_a_refused_auction_request_is_logged(session: Session) -> None:
    foreign(session, isin=None, symbol=BILL, report_price=D("0.985"))

    def refused(url: str) -> str:
        raise http_error(503)

    run(session, OpenFigi(), refused)
    assert statuses(session) == [FetchStatus.ERROR]


def early_bond(desk: Desk) -> Security:  # noqa: F811
    """Held only in a statement from before the account's transactions."""

    def ref(name: str, symbol: str) -> SecurityRef:
        return SecurityRef(key=f"6000000{len(name)}", name=name, symbol=symbol, currency="USD",
                           price_unit=PriceUnit.MAJOR)  # fmt: skip

    desk.load(desk.first, ref("Old note", FLOATER), day=date(2024, 6, 30))
    desk.load(desk.first, ref("Fund", "ZZZZ"), day=date(2025, 3, 31), trades=True)
    desk.load(desk.first, ref("Fund", "ZZZZ"), day=date(2025, 3, 31))
    [bond] = desk.session.scalars(select(Security).where(Security.symbol == FLOATER))
    assert early_cuts(desk.session, desk.first.id)
    assert bond.id not in {s.id for s in held_securities(desk.session)}
    return bond


def test_one_only_in_early_statements_is_looked_up(desk: Desk) -> None:  # noqa: F811
    bond = early_bond(desk)
    run(desk.session, OpenFigi({}, {FLOATER: {"Corp": 2}}))
    assert kind(desk.session, bond) == FOUND


def test_one_only_in_early_statements_is_asked_and_its_answer_listed(desk: Desk) -> None:  # noqa: F811
    bond = early_bond(desk)
    first = desk.first.id
    assert bond.id in {q.security_id for q in ticker_questions(desk.session, first, TODAY)}
    answer_kind(desk.session, first, True, True, bond.id, K.BOND)
    assert bond.id not in {q.security_id for q in ticker_questions(desk.session, first, TODAY)}
    [listed] = kind_questions(desk.session, first, True)
    assert (listed.security_id, listed.answer, listed.here) == (bond.id, K.BOND, True)


def test_an_admin_can_correct_a_bond_that_was_found(session: Session) -> None:
    """#494: listed as settled, for an admin only, whatever their role; the answer stays."""
    s = foreign(session, isin=None, symbol=FLOATER)
    figi = OpenFigi({}, {FLOATER: {"Corp": 2}})
    run(session, figi)
    assert kind(session, s) == FOUND
    [pid] = session.scalars(select(Portfolio.id)).all()
    assert kind_questions(session, pid, False) == []
    [q] = kind_questions(session, pid, True)
    assert (q.security_id, q.answer, q.found, q.shared) == (s.id, K.BOND, True, False)
    assert q.note.code == "what_kind_foreign"
    assert shared_open(session) == [] and asks(session) == []
    for admin, replaces in ((False, K.BOND), (True, None)):
        with pytest.raises(KindClosedError):
            answer_kind(session, pid, admin, True, s.id, K.ETF, replaces)
    answer_kind(session, pid, True, False, s.id, K.ETF, K.BOND)
    session.commit()
    corrected = (K.ETF, KindSource.MANUAL)
    assert not reclassify_all(session)
    assert run(session, figi, today=TODAY + timedelta(days=40)) == []
    assert kind(session, s) == corrected
    [q] = kind_questions(session, pid, False)  # an answer now, which a manager may change too
    assert (q.answer, q.found) == (K.ETF, False)
    assert asks(session) == [s.name]  # a fund with no ticker, as any


def test_a_found_bond_can_be_confirmed(session: Session) -> None:
    s = foreign(session, isin=TREASURY)
    run(session, OpenFigi())
    [pid] = session.scalars(select(Portfolio.id)).all()
    answer_kind(session, pid, True, True, s.id, K.BOND, K.BOND)
    assert kind(session, s) == (K.BOND, KindSource.MANUAL)
    assert [q.found for q in kind_questions(session, pid, True)] == [False]


def test_a_found_bond_that_only_another_portfolio_holds_is_not_listed(session: Session) -> None:
    foreign(session, isin=TREASURY)
    run(session, OpenFigi())
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    assert kind_questions(session, other.id, True) == []


def test_a_found_bond_that_several_hold_is_listed_for_an_admin_anywhere(desk: Desk) -> None:  # noqa: F811
    ref = SecurityRef(key="60000001", name="Note", symbol=FLOATER, currency="USD",
                      price_unit=PriceUnit.MAJOR)  # fmt: skip
    for portfolio in (desk.first, desk.second):
        desk.load(portfolio, ref)
    run(desk.session, OpenFigi({}, {FLOATER: {"Corp": 2}}))
    third = Portfolio(name="Third")
    desk.session.add(third)
    desk.session.flush()
    [q] = kind_questions(desk.session, third.id, True)
    assert (q.found, q.shared, q.here, q.answer) == (True, True, False, K.BOND)
    assert q.note.params == {"security_name": "Note"}  # no id: its details don't open here
    assert kind_questions(desk.session, desk.first.id, False) == []
    answer_kind(desk.session, third.id, True, False, q.security_id, K.STOCK, K.BOND)
    [q] = kind_questions(desk.session, third.id, True)
    assert (q.found, q.answer) == (False, K.STOCK)
