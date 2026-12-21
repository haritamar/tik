"""Interactive Brokers: the Flex report parser, its import (rows and the snapshot at its end) and
`tik fetch ibkr` against a fake Flex Web Service. Synthetic reports only, no network."""

from __future__ import annotations

import http.client
import io
import re
import urllib.error
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tik.cli import main
from tik.config import Settings, get_settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    Institution,
    JobKind,
    JobStatus,
    MappingCondition,
    PriceSource,
    PriceUnit,
    SecurityKind,
)
from tik.db.enums import TransactionType as TT
from tik.db.migrate import migrate
from tik.db.models import (
    Account,
    ActionMapping,
    CashSnapshot,
    FundMetadata,
    HoldingsSnapshot,
    Job,
    Portfolio,
    Price,
    Security,
    StagedTransaction,
    Transaction,
)
from tik.db.seed import SEED_MAPPINGS
from tik.db.session import open_database
from tik.errorlog import clean_codes
from tik.importers.base import ParseError, ParseResult, ReportFile, SecurityRef
from tik.importers.detect import detect, parse_file
from tik.importers.ibkr import IbkrFlex
from tik.importers.mapping import MappingRule
from tik.ingest import ibkr_api
from tik.ingest.assign import Decision, decide
from tik.ingest.cli_import import Options, run
from tik.ingest.ibkr_api import IbkrApiError, fetch_statement, file_name, http_get, read_keys
from tik.ingest.staging import ImportError_, ImportService
from tik.marketdata.report_tickers import report_ticker
from tik.reconcile.health import account_health

from .synthetic import make_synthetic as ms

RULES = [
    MappingRule(m.institution, m.raw_action, m.normalized_type, m.condition, m.description_regex)
    for m in SEED_MAPPINGS
]
TODAY = date(2025, 7, 15)


def flex(**kwargs: Any) -> ReportFile:
    return ReportFile("flex.xml", ms.ibkr_flex_xml(**kwargs))


def parse(file: ReportFile) -> ParseResult:
    return parse_file(file, RULES)


def edit(rows: list[dict[str, str]], index: int, **changes: str) -> list[dict[str, str]]:
    out = [dict(r) for r in rows]
    out[index].update(changes)
    return out


# --- parsing ----------------------------------------------------------------------------------


def test_a_description_escaped_twice_is_read_as_its_character() -> None:
    data = ms.ibkr_flex_xml().replace(b"TEST WORLD", b"TEST R&amp;amp;D")
    result = parse(ReportFile("flex.xml", data))
    names = {i.security.name for i in (*result.transactions, *result.holdings) if i.security}
    assert names == {"TEST R&D UCITS ETF"}


def test_rows_snapshot_and_cash() -> None:
    result = parse(flex())
    by_id = {t.external_id: t for t in result.transactions}
    deposit = by_id["ibkr-9000000"]
    assert (deposit.type, deposit.currency, deposit.amount_ccy) == (TT.CASH_DEPOSIT, "ILS", 10000)
    assert deposit.amount_ils == 10000 and deposit.settle_date == date(2025, 5, 30)
    # The conversion: two legs, linked; the dollar commission on the dollar leg.
    ils, usd = by_id["ibkr-9000001-ILS"], by_id["ibkr-9000001-USD"]
    assert ils.group_ref == usd.group_ref == "ibkr-9000001"
    assert (ils.type, ils.amount_ccy, ils.commission, ils.amount_ils) == (
        TT.FX_CONVERSION, D(-9000), 0, D(-9000)
    )  # fmt: skip
    assert (usd.type, usd.amount_ccy, usd.commission, usd.amount_ils) == (
        TT.FX_CONVERSION, D(2498), D(2), None
    )  # fmt: skip
    assert ils.security is None and usd.quantity is None
    buy = by_id["ibkr-9000002"]
    assert (buy.type, buy.quantity, buy.price, buy.amount_ccy, buy.commission) == (
        TT.BUY, D(20), D("110.25"), D("-2206.74"), D("1.7")
    )  # fmt: skip
    assert (buy.trade_date, buy.settle_date) == (date(2025, 6, 5), date(2025, 6, 6))
    assert buy.security is not None
    assert (buy.security.key, buy.security.isin, buy.security.symbol) == (
        ms.IBKR_ISIN, ms.IBKR_ISIN, "TSTX"
    )  # fmt: skip
    assert (buy.security.kind, buy.security.price_unit, buy.security.currency) == (
        SecurityKind.ETF, PriceUnit.MAJOR, "USD"
    )  # fmt: skip
    assert buy.raw["listingExchange"] == "LSEETF"
    (holding,) = result.holdings
    assert (holding.quantity, holding.price, holding.value_ccy) == (D(20), D("111.5"), D(2230))
    assert {c.currency: c.amount for c in result.cash} == {"ILS": D(1000), "USD": D("291.26")}
    assert not result.warnings


def test_detect_only_flex_reports() -> None:
    body = ms.ibkr_flex_xml()
    with_header = b'\xef\xbb\xbf<?xml version="1.0" encoding="UTF-8"?>\n' + body
    assert isinstance(detect(ReportFile("a.xml", with_header)), IbkrFlex)
    assert parse(ReportFile("a.xml", with_header)).external_account_no == ms.IBKR_ACCOUNT
    assert IbkrFlex().detect(ReportFile("b.xml", b"<?xml version='1.0'?><Other />")) == 0


def test_summary_rows_are_skipped() -> None:
    order = {**ms.IBKR_TRADES[1], "levelOfDetail": "ORDER", "transactionID": ""}
    summary = {**ms.IBKR_CASH[0], "levelOfDetail": "SUMMARY", "transactionID": ""}
    lot = {**ms.IBKR_POSITIONS[0], "levelOfDetail": "LOT"}
    result = parse(
        flex(
            trades=[*ms.IBKR_TRADES, order],
            cash=[*ms.IBKR_CASH, summary],
            positions=[*ms.IBKR_POSITIONS, lot],
        )
    )
    assert len(result.transactions) == 4 and len(result.holdings) == 1
    assert result.warnings == ["2 summary row(s) skipped (their details are read)"]


def test_a_sale_and_a_withdrawal() -> None:
    sale = {**ms.IBKR_TRADES[1], "buySell": "SELL", "quantity": "-5", "tradeMoney": "-551.25",
            "proceeds": "551.25", "netCash": "549.55", "transactionID": "9000003",
            "tradeDate": "20250610", "reportDate": "20250610"}  # fmt: skip
    out = {**ms.IBKR_CASH[0], "amount": "-500", "transactionID": "9000004",
           "reportDate": "20250611", "settleDate": "20250611", "currency": "USD"}  # fmt: skip
    report = edit(ms.IBKR_CASH_REPORT, 2, endingCash="340.81")  # 291.26 + 549.55 - 500
    result = parse(
        flex(
            trades=[*ms.IBKR_TRADES, sale],
            cash=[*ms.IBKR_CASH, out],
            positions=edit(ms.IBKR_POSITIONS, 0, position="15", positionValue="1672.5"),
            cash_report=report,
        )
    )
    types = {t.external_id: (t.type, t.quantity, t.amount_ccy) for t in result.transactions}
    assert types["ibkr-9000003"] == (TT.SELL, D(-5), D("549.55"))
    assert types["ibkr-9000004"] == (TT.CASH_WITHDRAWAL, None, D(-500))


def _interest(kind: str, amount: str, month: str, tid: str) -> dict[str, str]:
    word = "DEBIT" if kind == "Paid" else "CREDIT"
    return {**ms.IBKR_CASH[0], "type": f"Broker Interest {kind}", "currency": "USD",
            "amount": amount, "description": f"USD {word} INT FOR {month}-2025",
            "transactionID": tid, "dateTime": "20250605", "reportDate": "20250605",
            "settleDate": "20250605"}  # fmt: skip


def test_interest_is_known_by_its_type_whatever_the_month() -> None:
    rows = [
        _interest("Paid", "-1.50", "MAY", "9000010"),
        _interest("Paid", "-0.25", "JUN", "9000011"),
        _interest("Received", "2.00", "MAY", "9000012"),
        _interest("Received", "3.00", "JUN", "9000013"),
        _interest("Paid", "0.10", "MAY", "9000014"),  # corrections: asked, never guessed
        _interest("Received", "-0.20", "MAY", "9000015"),
    ]
    result = parse(
        flex(
            cash=[*ms.IBKR_CASH, *rows],
            cash_report=edit(ms.IBKR_CASH_REPORT, 2, endingCash="294.41"),  # 291.26 + 3.15
        )
    )
    got = {t.external_id: t for t in result.transactions}
    assert [got[f"ibkr-90000{n}"].type for n in range(10, 16)] == [
        TT.FEE_OTHER, TT.FEE_OTHER, TT.INTEREST, TT.INTEREST, TT.UNKNOWN, TT.UNKNOWN
    ]  # fmt: skip
    assert got["ibkr-9000010"].amount_ccy == D("-1.50")


def _two_statements() -> bytes:
    body = ms.ibkr_flex_xml().decode()
    start, end = body.index("<FlexStatement "), body.index("</FlexStatements>")
    return (body[:end] + body[start:end] + body[end:]).encode()


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (_two_statements(), "2 accounts in one report"),
        (ms.ibkr_flex_xml().replace(b'type="AF"', b'type="TF"'), "not an Activity Flex Query"),
        (b"<FlexQueryResponse type='AF'><unclosed>", "not a readable Flex report"),
        (ms.ibkr_flex_xml(extra="<CorporateActions />\n"), "add these sections .*: Transfers"),
        (
            ms.ibkr_flex_xml(
                extra='<Transfers><Transfer transactionID="1" /></Transfers><CorporateActions />'
            ),
            "Transfers rows aren't supported yet",
        ),
        (ms.ibkr_flex_xml(period=("2025-06-01", "2025-06-30")), "date format to yyyyMMdd"),
        (ms.ibkr_flex_xml(period=("20250231", "20250630")), "bad fromDate"),
        (
            ms.ibkr_flex_xml(cash_report=edit(ms.IBKR_CASH_REPORT, 2, endingCash="300")),
            "USD: the rows don't add up to the cash report",
        ),
        (ms.ibkr_flex_xml(cash_report=ms.IBKR_CASH_REPORT[:2]), "no cash report for USD"),
        (
            ms.ibkr_flex_xml(trades=edit(ms.IBKR_TRADES, 1, assetCategory="OPT")),
            "OPT trades aren't supported yet",
        ),
        (
            ms.ibkr_flex_xml(trades=edit(ms.IBKR_TRADES, 1, buySell="SELL")),
            "doesn't match its quantity's sign",
        ),
        (
            ms.ibkr_flex_xml(trades=edit(ms.IBKR_TRADES, 1, ibCommissionCurrency="EUR")),
            "commission in another currency",
        ),
        (ms.ibkr_flex_xml(trades=edit(ms.IBKR_TRADES, 1, taxes="-1")), "transaction taxes"),
        (ms.ibkr_flex_xml(trades=edit(ms.IBKR_TRADES, 1, netCash="-2205")), "net cash isn't"),
        (
            ms.ibkr_flex_xml(trades=edit(ms.IBKR_TRADES, 1, tradePrice="120")),
            "quantity x price doesn't match",
        ),
        (ms.ibkr_flex_xml(trades=edit(ms.IBKR_TRADES, 1, isin="")), "has no ISIN"),
        (ms.ibkr_flex_xml(trades=edit(ms.IBKR_TRADES, 1, quantity="x")), "bad quantity"),
        (ms.ibkr_flex_xml(trades=edit(ms.IBKR_TRADES, 1, transactionID="")), "without a trans"),
        (
            ms.ibkr_flex_xml(trades=edit(ms.IBKR_TRADES, 0, symbol="USDILS")),
            "isn't BASE.QUOTE",
        ),
        (
            ms.ibkr_flex_xml(trades=edit(ms.IBKR_TRADES, 0, ibCommissionCurrency="EUR")),
            "commission in a third currency",
        ),
        (
            ms.ibkr_flex_xml(trades=edit(ms.IBKR_TRADES, 0, proceeds="-9500")),
            "quantity x rate doesn't match",
        ),
        (
            ms.ibkr_flex_xml(positions=edit(ms.IBKR_POSITIONS, 0, side="Short")),
            "only long stock and ETF positions",
        ),
        (
            ms.ibkr_flex_xml(positions=edit(ms.IBKR_POSITIONS, 0, reportDate="20250629")),
            "isn't dated the report's end",
        ),
        (
            ms.ibkr_flex_xml(cash=edit(ms.IBKR_CASH, 0, reportDate="20250701")),
            "dated outside the report's period",
        ),
        (
            ms.ibkr_flex_xml(cash=edit(ms.IBKR_CASH, 0, reportDate="20250601")),
            "dated before the account opened",
        ),
        (
            ms.ibkr_flex_xml().replace(b'dateOpened="20250602"', b'dateOpened="2025"'),
            "bad dateOpened",
        ),
    ],
)
def test_fails_loudly(data: bytes, message: str) -> None:
    with pytest.raises(ParseError, match=message):
        IbkrFlex().parse(ReportFile("flex.xml", data))


# --- import -----------------------------------------------------------------------------------


@pytest.fixture
def settings() -> Settings:
    s = get_settings()
    migrate(s)
    return s


@pytest.fixture
def session(settings: Settings) -> Iterator[Session]:
    db = open_database(settings)
    with db.sessions() as s:
        yield s
    db.close()


@pytest.fixture
def svc(session: Session, settings: Settings) -> ImportService:
    portfolio = Portfolio(name="Test Portfolio")
    session.add(portfolio)
    session.flush()
    return ImportService(session, settings, portfolio.id, today=TODAY)


def commit(svc: ImportService, file: ReportFile) -> Account:
    imp = svc.stage(file)
    preview = svc.preview(imp.id)
    plan = decide(svc, imp.id, preview)
    if plan.decision is Decision.CREATE:
        svc.create_account(imp.id, "Interactive Brokers")
    svc.commit(imp.id)
    account = svc.session.get(Account, imp.account_id)
    assert account is not None
    return account


def _with_interest(*rows: tuple[str, str, str]) -> ReportFile:
    """The report with "Broker Interest Paid" rows: (amount, month, transaction id)."""
    ending = D("291.26") + sum(D(amount) for amount, _, _ in rows)
    return flex(
        cash=[*ms.IBKR_CASH, *(_interest("Paid", *row) for row in rows)],
        cash_report=edit(ms.IBKR_CASH_REPORT, 2, endingCash=str(ending)),
    )


def _staged_types(svc: ImportService, import_id: int) -> dict[str | None, TT]:
    rows = svc.session.scalars(
        select(StagedTransaction).where(StagedTransaction.import_id == import_id)
    )
    return {r.external_id: r.type for r in rows if r.raw_action == PAID}


PAID = "Broker Interest Paid"
MAY = "USD DEBIT INT FOR MAY-2025"


def test_answering_a_correction_keeps_the_original_rows_type(svc: ImportService) -> None:
    """The original and its correction share a description; a seed knows only the original."""
    original, correction = ("-1.50", "MAY", "9000010"), ("0.10", "MAY", "9000011")
    imp = svc.stage(_with_interest(original, correction))
    assert svc.preview(imp.id).unknown_actions == [(PAID, MAY)]
    for answer in (TT.INTEREST, TT.TAX_REFUND):  # changing the answer changes the same row
        svc.update(imp.id, mappings=[(PAID, MAY, answer)])
        assert _staged_types(svc, imp.id) == {"ibkr-9000010": TT.FEE_OTHER, "ibkr-9000011": answer}
    own = svc.session.scalars(
        select(ActionMapping).where(ActionMapping.portfolio_id == svc.portfolio_id)
    ).all()
    assert [(m.condition, m.priority) for m in own] == [(MappingCondition.AMOUNT_POSITIVE, 10)]


def test_a_correction_answered_alone_keeps_later_reports_originals(svc: ImportService) -> None:
    """The file answered has only the correction; the next one has the original too."""
    imp = svc.stage(_with_interest(("0.10", "MAY", "9000011")))
    svc.update(imp.id, mappings=[(PAID, MAY, TT.INTEREST)])
    later = svc.stage(_with_interest(("-1.50", "MAY", "9000010"), ("0.10", "MAY", "9000011")))
    assert _staged_types(svc, later.id) == {
        "ibkr-9000010": TT.FEE_OTHER,
        "ibkr-9000011": TT.INTEREST,
    }


def test_an_earlier_answer_for_the_description_beats_one_for_the_sign() -> None:
    """Both are the portfolio's, each with one thing the other lacks: never by row order."""
    by_text = MappingRule(Institution.IBKR, PAID, TT.INTEREST, description_regex=f"^{MAY}$",
                          priority=10)  # fmt: skip
    by_sign = MappingRule(Institution.IBKR, PAID, TT.TAX_REFUND, MappingCondition.AMOUNT_POSITIVE,
                          priority=10)  # fmt: skip
    for rules in ([by_text, by_sign], [by_sign, by_text]):
        result = parse_file(_with_interest(("0.10", "MAY", "9000011")), [*RULES, *rules])
        assert [t.type for t in result.transactions if t.raw_action == PAID] == [TT.INTEREST]


def test_retyping_rows_a_seed_knows_keeps_to_their_sign(svc: ImportService) -> None:
    imp = svc.stage(_with_interest(("-1.50", "MAY", "9000010")))
    svc.update(imp.id, mappings=[(PAID, None, TT.TAX)])
    assert _staged_types(svc, imp.id) == {"ibkr-9000010": TT.TAX}
    later = svc.stage(_with_interest(("0.10", "MAY", "9000011")))
    assert _staged_types(svc, later.id) == {"ibkr-9000011": TT.UNKNOWN}  # still asked


def test_an_answer_for_a_zero_row_ranks_below_the_seeds(svc: ImportService) -> None:
    imp = svc.stage(_with_interest(("0", "MAY", "9000012")))
    assert svc.preview(imp.id).unknown_actions == [(PAID, MAY)]
    svc.update(imp.id, mappings=[(PAID, MAY, TT.INTEREST)])
    assert _staged_types(svc, imp.id) == {"ibkr-9000012": TT.INTEREST}
    later = svc.stage(_with_interest(("-1.50", "MAY", "9000010"), ("0", "MAY", "9000012")))
    assert _staged_types(svc, later.id) == {
        "ibkr-9000010": TT.FEE_OTHER,
        "ibkr-9000012": TT.INTEREST,
    }


def later_report() -> ReportFile:
    """Through 10/07, with a dollar deposit in July: overlaps the first report's June."""
    deposit = {**ms.IBKR_CASH[0], "currency": "USD", "amount": "100", "transactionID": "9000005",
               "dateTime": "20250708", "reportDate": "20250708",
               "settleDate": "20250708"}  # fmt: skip
    return ReportFile(
        "later.xml",
        ms.ibkr_flex_xml(
            cash=[*ms.IBKR_CASH, deposit],
            positions=edit(ms.IBKR_POSITIONS, 0, reportDate="20250710", markPrice="112"),
            cash_report=edit(ms.IBKR_CASH_REPORT, 2, endingCash="391.26"),
            period=("20250601", "20250710"),
        ),
    )


def test_import_writes_rows_and_the_snapshot_at_its_end(svc: ImportService) -> None:
    session = svc.session
    imp = svc.stage(flex())
    preview = svc.preview(imp.id)
    assert decide(svc, imp.id, preview).decision is Decision.CREATE  # a new account number
    account = svc.create_account(imp.id, "Interactive Brokers")
    assert (account.account_kind, account.cash_model, account.base_currency) == (
        AccountKind.BROKERAGE, CashModel.INSIDE, "USD"
    )  # fmt: skip
    assert account.external_account_no == ms.IBKR_ACCOUNT
    assert account.opened_at == date(2025, 6, 2)  # the report's dateOpened
    preview = svc.preview(imp.id)
    assert preview.diff is not None and len(preview.diff.added) == 4
    assert (preview.holdings_new, preview.holdings_replaced) == (1, 0)
    svc.commit(imp.id)
    assert session.scalar(select(func.count()).select_from(Transaction)) == 4
    (snapshot,) = session.scalars(select(HoldingsSnapshot))
    assert (snapshot.as_of, snapshot.quantity, snapshot.price) == (
        date(2025, 6, 30),
        20,
        D("111.5"),
    )
    cash = {c.currency: c.amount for c in session.scalars(select(CashSnapshot))}
    assert cash == {"ILS": 1000, "USD": D("291.26")}
    security = session.scalars(select(Security)).one()
    assert (security.isin, security.symbol, security.tase_number) == (ms.IBKR_ISIN, "TSTX", None)
    assert report_ticker(session, security) == "TSTX.L"
    health = account_health(session, account)
    assert health.status == "ok", [m.text for m in health.messages]
    assert health.coverage.start == date(2025, 6, 2)  # opened inside the report's period

    # A later report overlapping June: the June rows match by id, the July deposit is new, and
    # the snapshot at its own end joins the first.
    later = svc.stage(later_report())
    assert svc.preview(later.id).account_id == account.id  # by its account number
    preview = svc.preview(later.id)
    assert preview.diff is not None
    assert (len(preview.diff.added), len(preview.diff.unchanged)) == (1, 4)
    svc.commit(later.id)
    assert session.scalar(select(func.count()).select_from(HoldingsSnapshot)) == 2
    assert session.scalar(select(func.count()).select_from(Security)) == 1
    assert account_health(session, account).status == "ok"


def test_same_flex_report_in_two_portfolios(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    """The same account in two portfolios: each imports the report, then a later one, into its
    own account, and neither touches the other's rows."""

    def rows(account: Account) -> list[tuple[str | None, D]]:
        found = session.scalars(select(Transaction).where(Transaction.account_id == account.id))
        return sorted((t.external_id, t.amount_ccy) for t in found)  # type: ignore[type-var]

    mine = commit(svc, flex())
    first = rows(mine)
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    other_svc = ImportService(session, settings, other.id, today=TODAY)
    theirs = commit(other_svc, flex())
    assert theirs.id != mine.id and theirs.portfolio_id == other.id
    assert theirs.external_account_no == mine.external_account_no
    assert first and rows(theirs) == rows(mine) == first
    later = other_svc.stage(later_report())
    assert later.account_id == theirs.id  # by its number, within the portfolio
    other_svc.commit(later.id)
    assert len(rows(theirs)) == len(first) + 1 and rows(mine) == first


def test_a_security_another_broker_holds_is_shared_by_isin(svc: ImportService) -> None:
    held = Security(tase_number="1234567", isin=ms.IBKR_ISIN, name="Same fund elsewhere",
                    currency="USD", price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
    svc.session.add(held)
    svc.session.flush()
    commit(svc, flex())
    assert svc.session.scalars(select(Security)).one().id == held.id
    assert held.symbol == "TSTX"  # filled in from the Flex report


def test_a_tase_report_after_ibkr_finds_the_security_by_isin(svc: ImportService) -> None:
    """IBKR stored it first, by ISIN: a TASE report naming its number and the same ISIN (an
    Otsar holdings report) finds it, and fills the number in, instead of breaking the ISIN's
    uniqueness."""
    commit(svc, flex())
    tase = SecurityRef(key="1234567", currency="USD", price_unit=PriceUnit.MAJOR,
                       isin=ms.IBKR_ISIN)  # fmt: skip
    security = svc.session.scalars(select(Security)).one()
    assert svc._security_id(tase) == security.id
    assert security.tase_number == "1234567"
    assert svc._security_id(tase) == security.id  # now by its number
    # Re-reading the report still matches its rows: they compare under the file's key.
    again = svc.stage(later_report())
    diff = svc.preview(again.id).diff
    assert diff is not None and (len(diff.unchanged), len(diff.changed)) == (4, 0)


@pytest.mark.parametrize("ibkr_first", [True, False])
def test_a_tase_number_and_its_isin_merge_when_a_report_links_them(
    svc: ImportService, ibkr_first: bool
) -> None:
    """A TASE security first stored from a transactions report (no ISIN), and IBKR's by ISIN:
    two securities until a holdings report names the number with the ISIN; then IBKR's merges
    into the TASE one (rows, prices, metadata), which takes the ISIN: one line per security."""
    session = svc.session
    number_only = SecurityRef(key="1234567", currency="USD", price_unit=PriceUnit.MAJOR)
    both = SecurityRef(key="1234567", currency="USD", price_unit=PriceUnit.MAJOR,
                       isin=ms.IBKR_ISIN)  # fmt: skip
    if ibkr_first:
        account = commit(svc, flex())
    tase_id = svc._security_id(number_only)
    if not ibkr_first:
        account = commit(svc, flex())
    ibkr = session.scalar(select(Security).where(Security.isin == ms.IBKR_ISIN))
    assert ibkr is not None and ibkr.id != tase_id
    ibkr_id = ibkr.id
    ibkr.ticker = "TSTX.L"
    tase = session.get(Security, tase_id)
    assert tase is not None
    tase.priced_ticker = ibkr.priced_ticker = "TSTX.L"  # closes of two tickers never mix
    day, other_day = date(2025, 6, 30), date(2025, 6, 27)
    session.add_all([
        Price(security_id=tase_id, date=day, source=PriceSource.YFINANCE, close=D(1),
              currency="USD", unit=PriceUnit.MAJOR),
        Price(security_id=ibkr_id, date=day, source=PriceSource.YFINANCE, close=D(2),
              currency="USD", unit=PriceUnit.MAJOR),
        Price(security_id=ibkr_id, date=other_day, source=PriceSource.YFINANCE, close=D(3),
              currency="USD", unit=PriceUnit.MAJOR),
        FundMetadata(security_id=ibkr_id, ter_pct=D("0.2")),
    ])  # fmt: skip
    session.flush()

    assert svc._security_id(both) == tase_id
    session.flush()
    (merged,) = session.scalars(select(Security)).all()
    assert (merged.id, merged.tase_number, merged.isin) == (tase_id, "1234567", ms.IBKR_ISIN)
    assert (merged.symbol, merged.ticker) == ("TSTX", "TSTX.L")
    rows = session.scalars(select(Transaction).where(Transaction.security_id.is_not(None)))
    assert {t.security_id for t in rows} == {tase_id}
    assert session.scalars(select(HoldingsSnapshot)).one().security_id == tase_id
    prices = {p.date: p.close for p in session.scalars(select(Price))}
    assert prices == {day: 1, other_day: 3}  # the TASE one's price wins on a shared day
    assert session.get(FundMetadata, tase_id) is not None
    assert account_health(session, account).status == "ok"
    # The IBKR report read again still matches its rows, now under the merged security.
    again = svc.stage(later_report())
    diff = svc.preview(again.id).diff
    assert diff is not None and (len(diff.unchanged), len(diff.changed)) == (4, 0)


def test_another_listing_never_takes_the_isin_in_either_order(svc: ImportService) -> None:
    """IBKR first (dollars), then a TASE report naming its number with the same ISIN in
    shekels: a security of its own, without the ISIN IBKR's holds."""
    commit(svc, flex())
    tase = SecurityRef(key="7654321", currency="ILS", price_unit=PriceUnit.AGOROT,
                       isin=ms.IBKR_ISIN)  # fmt: skip
    tase_id = svc._security_id(tase)
    ibkr = svc.session.scalar(select(Security).where(Security.isin == ms.IBKR_ISIN))
    assert ibkr is not None and ibkr.id != tase_id and ibkr.tase_number is None
    created = svc.session.get(Security, tase_id)
    assert created is not None and (created.tase_number, created.isin) == ("7654321", None)


def test_ibkr_listing_of_a_tase_isin_is_its_own_security(svc: ImportService) -> None:
    """The TASE listing stored first with its ISIN (shekels, agorot), then IBKR's dollar
    listing: its own security, without the ISIN, found again on the next report."""
    tase = SecurityRef(key="7654321", currency="ILS", price_unit=PriceUnit.AGOROT,
                       isin=ms.IBKR_ISIN)  # fmt: skip
    tase_id = svc._security_id(tase)
    account = commit(svc, flex())
    ibkr = svc.session.scalar(select(Security).where(Security.id != tase_id))
    assert ibkr is not None
    assert (ibkr.isin, ibkr.symbol, ibkr.price_unit) == (None, "TSTX", PriceUnit.MAJOR)
    assert svc.session.get(Security, tase_id).isin == ms.IBKR_ISIN  # type: ignore[union-attr]
    rows = svc.session.scalars(select(Transaction).where(Transaction.security_id.is_not(None)))
    assert {t.security_id for t in rows} == {ibkr.id}
    again = svc.stage(later_report())
    diff = svc.preview(again.id).diff
    assert diff is not None and (len(diff.unchanged), len(diff.changed)) == (4, 0)
    svc.commit(again.id)
    assert len(svc.session.scalars(select(Security)).all()) == 2
    assert account_health(svc.session, account).status == "ok"


@pytest.mark.parametrize("coin_first", [True, False])
def test_symbols_shared_by_a_coin_a_manual_row_and_ibkrs_other_listing(
    svc: ImportService, coin_first: bool
) -> None:
    """IBKR's other listing (no ISIN) called like a coin: the coin stays a coin in either
    order; a manual row in shekels joins neither (a stored coin matches only a coin, and the
    dollar listing has another currency), one in dollars joins the listing."""
    trades = edit(ms.IBKR_TRADES, 1, symbol="TEVA")
    positions = edit(ms.IBKR_POSITIONS, 0, symbol="TEVA")
    coin = SecurityRef(key="TEVA", currency="USD", price_unit=PriceUnit.CRYPTO,
                       kind=SecurityKind.CRYPTO)  # fmt: skip
    svc._security_id(SecurityRef(key="7654321", currency="ILS", price_unit=PriceUnit.AGOROT,
                                 isin=ms.IBKR_ISIN))  # fmt: skip
    coin_id = svc._security_id(coin) if coin_first else None
    commit(svc, flex(trades=trades, positions=positions))
    listing = svc.session.scalar(
        select(Security).where(Security.symbol == "TEVA", Security.price_unit == PriceUnit.MAJOR)
    )
    assert listing is not None and listing.isin is None
    if coin_id is None:
        coin_id = svc._security_id(coin)
    assert coin_id != listing.id and svc._security_id(coin) == coin_id
    shekels = SecurityRef(key="TEVA", currency="ILS", price_unit=PriceUnit.MAJOR)
    assert svc._security_id(shekels) not in (coin_id, listing.id)  # a coin only a coin
    dollars = SecurityRef(key="TEVA", currency="USD", price_unit=PriceUnit.MAJOR)
    assert svc._security_id(dollars) == listing.id


def test_a_coin_matches_only_a_coin_by_symbol(svc: ImportService) -> None:
    """Both ways: a stored coin never matches a non-crypto ref of its symbol, and a stored
    non-crypto security never matches a coin's ref."""
    coin_ref = SecurityRef(key="ZCN", currency="USD", price_unit=PriceUnit.CRYPTO,
                           kind=SecurityKind.CRYPTO)  # fmt: skip
    stock_ref = SecurityRef(key="ZCN", currency="USD", price_unit=PriceUnit.MAJOR)
    coin_id = svc._security_id(coin_ref)
    assert svc._find_security(stock_ref) is None
    stock_id = svc._security_id(stock_ref)
    assert stock_id != coin_id
    assert svc._security_id(coin_ref) == coin_id and svc._security_id(stock_ref) == stock_id
    other = SecurityRef(key="ZCM", currency="USD", price_unit=PriceUnit.MAJOR)
    other_id = svc._security_id(other)
    assert svc._find_security(SecurityRef("ZCM", "USD", PriceUnit.CRYPTO,
                                          kind=SecurityKind.CRYPTO)) is None  # fmt: skip
    assert svc._security_id(other) == other_id


def test_a_free_isin_is_filled_in(svc: ImportService) -> None:
    number_only = SecurityRef(key="1234567", currency="ILS", price_unit=PriceUnit.AGOROT)
    tase_id = svc._security_id(number_only)
    both = SecurityRef(key="1234567", currency="ILS", price_unit=PriceUnit.AGOROT,
                       isin="IL0001234567")  # fmt: skip
    assert svc._security_id(both) == tase_id
    assert svc.session.get(Security, tase_id).isin == "IL0001234567"  # type: ignore[union-attr]


def test_a_merge_keeps_the_survivors_metadata_and_moves_job_lines(svc: ImportService) -> None:
    session = svc.session
    commit(svc, flex())
    ibkr = session.scalars(select(Security)).one()
    tase_id = svc._security_id(
        SecurityRef(key="1234567", currency="USD", price_unit=PriceUnit.MAJOR)
    )
    session.add_all([
        FundMetadata(security_id=ibkr.id, ter_pct=D("0.2")),
        FundMetadata(security_id=tase_id, ter_pct=D("0.3")),
        Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.SUCCEEDED,
            created_at=datetime(2025, 7, 1, tzinfo=UTC),
            result_json={"general": [], "securities": [[ibkr.id, "fetched"], [999, "x"]]}),
        Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.SUCCEEDED,
            created_at=datetime(2025, 7, 2, tzinfo=UTC),
            result_json={"general": [], "securities": [[999, "other"]]}),
    ])  # fmt: skip
    session.flush()
    ibkr_id = ibkr.id
    both = SecurityRef(key="1234567", currency="USD", price_unit=PriceUnit.MAJOR,
                       isin=ms.IBKR_ISIN)  # fmt: skip
    assert svc._security_id(both) == tase_id
    session.flush()
    assert session.get(FundMetadata, tase_id).ter_pct == D("0.3")  # type: ignore[union-attr]
    assert session.get(FundMetadata, ibkr_id) is None
    job, untouched = session.scalars(select(Job).order_by(Job.id)).all()
    assert job.result_json["securities"] == [[tase_id, "fetched"], [999, "x"]]  # type: ignore[index]
    assert untouched.result_json["securities"] == [[999, "other"]]  # type: ignore[index]


def test_two_listings_of_one_isin_stay_apart(svc: ImportService) -> None:
    """A share listed in shekels at TASE and in dollars abroad: two prices, two securities;
    the ISIN stays with IBKR's."""
    commit(svc, flex())
    tase = SecurityRef(key="7654321", currency="ILS", price_unit=PriceUnit.AGOROT)
    tase_id = svc._security_id(tase)
    both = SecurityRef(key="7654321", currency="ILS", price_unit=PriceUnit.AGOROT,
                       isin=ms.IBKR_ISIN)  # fmt: skip
    assert svc._security_id(both) == tase_id
    assert len(svc.session.scalars(select(Security)).all()) == 2
    assert svc.session.get(Security, tase_id).isin is None  # type: ignore[union-attr]


def test_one_account_holding_both_on_one_day_stops(svc: ImportService) -> None:
    account = commit(svc, flex())
    tase_id = svc._security_id(
        SecurityRef(key="1234567", currency="USD", price_unit=PriceUnit.MAJOR)
    )
    ibkr_snapshot = svc.session.scalars(select(HoldingsSnapshot)).one()
    svc.session.add(HoldingsSnapshot(account_id=account.id, import_id=ibkr_snapshot.import_id,
                                      as_of=date(2025, 6, 30), security_id=tase_id,
                                      quantity=D(1), price_unit=PriceUnit.MAJOR))  # fmt: skip
    svc.session.flush()
    both = SecurityRef(key="1234567", currency="USD", price_unit=PriceUnit.MAJOR,
                       isin=ms.IBKR_ISIN)  # fmt: skip
    with pytest.raises(ImportError_, match="an account holds both on the same day"):
        svc._security_id(both)


def test_other_lookups_by_symbol(svc: ImportService, capsys: pytest.CaptureFixture[str]) -> None:
    """Health's ledger check and `tik ticker`/`tik price` keep a coin and a fund called BTC
    apart."""
    from tik.cli import _find_security
    from tik.reconcile.health import _crypto_security

    trades = edit(ms.IBKR_TRADES, 1, symbol="BTC")
    commit(svc, flex(trades=trades, positions=edit(ms.IBKR_POSITIONS, 0, symbol="BTC")))
    assert _crypto_security(svc.session, "BTC") is None  # the fund isn't the coin
    fund = svc.session.scalars(select(Security)).one()
    assert _find_security(svc.session, "BTC") is fund  # the only one so far
    coin_id = svc._security_id(
        SecurityRef(
            key="BTC", currency="USD", price_unit=PriceUnit.CRYPTO, kind=SecurityKind.CRYPTO
        )
    )
    assert _crypto_security(svc.session, "BTC") == coin_id
    assert _find_security(svc.session, "BTC") is None
    assert "several securities are called 'BTC'" in capsys.readouterr().out
    assert _find_security(svc.session, ms.IBKR_ISIN) is fund


def test_a_ticker_never_takes_a_coins_place(svc: ImportService) -> None:
    """A fund trading as "BTC" (with an ISIN) and Kraken's coin (a symbol alone) stay apart."""
    trades = edit(ms.IBKR_TRADES, 1, symbol="BTC")
    positions = edit(ms.IBKR_POSITIONS, 0, symbol="BTC")
    commit(svc, flex(trades=trades, positions=positions))
    coin = SecurityRef(key="BTC", currency="USD", price_unit=PriceUnit.CRYPTO,
                       kind=SecurityKind.CRYPTO)  # fmt: skip
    coin_id = svc._security_id(coin)
    fund = svc.session.scalar(select(Security).where(Security.isin == ms.IBKR_ISIN))
    assert fund is not None and coin_id != fund.id
    assert svc._security_id(coin) == coin_id  # found again, by its symbol


def test_report_ticker_needs_a_known_exchange(svc: ImportService) -> None:
    trades = edit(ms.IBKR_TRADES, 1, listingExchange="SOMEWHERE")
    commit(svc, flex(trades=trades))
    security = svc.session.scalars(select(Security)).one()
    assert report_ticker(svc.session, security) is None


def test_cli_shows_rows_and_holdings(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "flex.xml"
    path.write_bytes(ms.ibkr_flex_xml())
    lines: list[str] = []
    committed = run([path], Options(portfolio="Portfolio"), settings, lambda q: "y", lines.append)
    assert committed == 1
    assert any(line.startswith("added 4,") for line in lines)
    assert any(line.startswith("holdings at 2025-06-30: 1 position(s)") for line in lines)


# --- the Flex Web Service -----------------------------------------------------------------------

SENT = b"<FlexStatementResponse><Status>Success</Status><ReferenceCode>REF1</ReferenceCode>" \
       b"</FlexStatementResponse>"  # fmt: skip


def failure(code: str, message: str) -> bytes:
    return (
        f"<FlexStatementResponse><Status>Fail</Status><ErrorCode>{code}</ErrorCode>"
        f"<ErrorMessage>{message}</ErrorMessage></FlexStatementResponse>"
    ).encode()


def fake(answers: list[bytes], calls: list[tuple[str, dict[str, str]]]) -> ibkr_api.Get:
    def get(endpoint: str, params: dict[str, str]) -> bytes:
        calls.append((endpoint, params))
        return answers.pop(0)

    return get


def test_fetch_waits_for_the_report() -> None:
    calls: list[tuple[str, dict[str, str]]] = []
    report = ms.ibkr_flex_xml()
    answers = [SENT, failure("1019", "Statement generation in progress"),
               failure("1018", "Too many requests"), report]  # fmt: skip
    assert fetch_statement("TOKEN", "42", fake(answers, calls), wait=0) == report
    assert calls[0] == ("SendRequest", {"t": "TOKEN", "q": "42", "v": "3"})
    assert calls[1:] == [("GetStatement", {"t": "TOKEN", "q": "REF1", "v": "3"})] * 3
    assert file_name(report) == "ibkr-flex-20250601-20250630.xml"


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ([failure("1012", "Token has expired.")], r"IBKR: Token has expired. \(code 1012\)"),
        ([b"<html>down</html"], "wasn't XML"),
        (
            [b"<FlexStatementResponse><Status>Success</Status></FlexStatementResponse>"],
            "no reference code",
        ),
        ([SENT, failure("1020", "Invalid request")], r"Invalid request \(code 1020\)"),
        ([SENT, *[failure("1019", "In progress")] * 3], r"In progress \(code 1019\)"),
        ([SENT, b"<FlexStatementResponse />"], r"unknown error \(code \?\)"),
    ],
)
def test_fetch_fails_without_the_token(answers: list[bytes], message: str) -> None:
    with pytest.raises(IbkrApiError, match=message) as e:
        fetch_statement("SECRET-TOKEN", "42", fake(list(answers), []), wait=0, tries=3)
    assert "SECRET-TOKEN" not in str(e.value)


def test_file_name_needs_a_statement() -> None:
    with pytest.raises(IbkrApiError, match="no statement"):
        file_name(b"<FlexQueryResponse type='AF'><FlexStatements /></FlexQueryResponse>")


def test_http_get_never_echoes_the_url(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def ok(request: Any, timeout: float) -> io.BytesIO:
        seen["url"] = request.full_url
        return io.BytesIO(b"<ok />")

    monkeypatch.setattr("urllib.request.urlopen", ok)
    assert http_get("SendRequest", {"t": "SECRET", "q": "1", "v": "3"}) == b"<ok />"
    assert seen["url"].startswith(ibkr_api.SERVICE + "SendRequest?t=SECRET&q=1")

    def http_error(request: Any, timeout: float) -> None:
        raise urllib.error.HTTPError(request.full_url, 503, "down", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr("urllib.request.urlopen", http_error)
    with pytest.raises(IbkrApiError, match="HTTP 503") as e:
        http_get("SendRequest", {"t": "SECRET"})
    assert "SECRET" not in str(e.value)

    def unreachable(request: Any, timeout: float) -> None:
        raise urllib.error.URLError(OSError("no route"))

    monkeypatch.setattr("urllib.request.urlopen", unreachable)
    with pytest.raises(IbkrApiError, match=r"can't reach IBKR \(OSError\)"):
        http_get("SendRequest", {"t": "SECRET"})


@pytest.mark.parametrize(
    ("headers", "body", "codes"),
    [
        ({"Server": "cloudflare"}, b"error code: 1010", ("http:403", "cloudflare:1010")),
        ({"CF-RAY": "x"}, b"<html>private words</html>", ("http:403", "server:cloudflare")),
        ({"Server": "AkamaiGHost"}, b"Access Denied", ("http:403", "server:akamai")),
        ({}, b"error code: 1010", ("http:403",)),  # not known to be Cloudflare's
        ({"Server": "cloudflare"}, failure("1012", "Expired"), ("http:403", "ibkr:1012")),
    ],
)
def test_a_refusal_keeps_only_its_codes(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str], body: bytes, codes: tuple[str, ...]
) -> None:
    sent: list[Any] = []

    def refuse(request: Any, timeout: float) -> None:
        sent.append(request)
        message = Message()
        for name, value in headers.items():
            message[name] = value
        raise urllib.error.HTTPError(request.full_url, 403, "no", message, io.BytesIO(body))

    monkeypatch.setattr("urllib.request.urlopen", refuse)
    with pytest.raises(IbkrApiError, match="HTTP 403") as e:
        http_get("SendRequest", {"t": "SECRET"})
    assert e.value.codes == codes
    assert clean_codes(codes) == list(codes)  # the error log accepts them
    assert "SECRET" not in str(e.value) and "private" not in str(e.value)
    known = "ibkr:1012" in codes
    assert ("necessarily" in str(e.value)) is not known
    assert ("(code 1012)" in str(e.value)) is known
    assert re.fullmatch(r"Python/\d+\.\d+\.\d+", sent[0].get_header("User-agent"))


def test_a_refusal_whose_page_cant_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    class Cut(io.BytesIO):
        def read(self, *_: Any) -> bytes:
            raise http.client.IncompleteRead(b"")

    def refuse(request: Any, timeout: float) -> None:
        raise urllib.error.HTTPError(request.full_url, 403, "no", Message(), Cut())

    monkeypatch.setattr("urllib.request.urlopen", refuse)
    with pytest.raises(IbkrApiError) as e:
        http_get("SendRequest", {"t": "SECRET"})
    assert e.value.codes == ("http:403",)


def test_an_answer_cut_off_midway_is_a_failed_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    class Cut(io.BytesIO):
        def read(self, *_: Any) -> bytes:
            raise http.client.IncompleteRead(b"private")

    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout: Cut())
    with pytest.raises(IbkrApiError, match=r"cut off \(IncompleteRead\)") as e:
        http_get("SendRequest", {"t": "SECRET"})
    assert "private" not in str(e.value)


def test_a_refused_report_is_tried_once_more() -> None:
    calls: list[str] = []
    report = ms.ibkr_flex_xml()

    def get(endpoint: str, params: dict[str, str]) -> bytes:
        calls.append(endpoint)
        if calls == ["SendRequest", "GetStatement"]:
            raise IbkrApiError("refused", ("http:403",))
        return SENT if endpoint == "SendRequest" else report

    assert fetch_statement("T", "4", get, wait=0) == report
    assert calls == ["SendRequest", "GetStatement", "GetStatement"]


def refusing(times: int, codes: tuple[str, ...], calls: list[str]) -> ibkr_api.Get:
    answers = [SENT, ms.ibkr_flex_xml()]

    def get(endpoint: str, params: dict[str, str]) -> bytes:
        calls.append(endpoint)
        if len(calls) <= times:
            raise IbkrApiError("refused", codes)
        return answers.pop(0)

    return get


def test_a_refused_connection_is_tried_once_more() -> None:
    calls: list[str] = []
    report = fetch_statement("T", "4", refusing(1, ("http:403",), calls), wait=0)
    assert report == ms.ibkr_flex_xml()
    assert calls == ["SendRequest", "SendRequest", "GetStatement"]


@pytest.mark.parametrize(
    ("codes", "asked"),
    [(("http:403",), 2), (("http:403", "ibkr:1012"), 1), (("http:503",), 1)],
)
def test_a_refusal_that_stays_fails(codes: tuple[str, ...], asked: int) -> None:
    calls: list[str] = []
    with pytest.raises(IbkrApiError, match="refused"):
        fetch_statement("T", "4", refusing(9, codes, calls), wait=0)
    assert calls == ["SendRequest"] * asked


def test_read_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IBKR_FLEX_TOKEN", raising=False)
    monkeypatch.delenv("IBKR_FLEX_QUERY_ID", raising=False)
    env = tmp_path / ".env"
    with pytest.raises(IbkrApiError, match="set IBKR_FLEX_TOKEN"):
        read_keys(env)
    env.write_text("IBKR_FLEX_TOKEN='abc' # read-only\nexport IBKR_FLEX_QUERY_ID=7\n")
    assert read_keys(env) == ("abc", "7")
    monkeypatch.setenv("IBKR_FLEX_TOKEN", "from-env")
    assert read_keys(env) == ("from-env", "7")


def test_fetch_command(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(ibkr_api, "read_keys", lambda env: ("t", "q"))
    monkeypatch.setattr(ibkr_api, "fetch_statement", lambda t, q: ms.ibkr_flex_xml())
    monkeypatch.setattr("builtins.input", lambda q: "y")  # create the portfolio, commit
    assert main(["fetch", "ibkr", "--portfolio", "Portfolio"]) == 0
    out = capsys.readouterr().out
    assert "ibkr-flex-20250601-20250630.xml" in out and "committed" in out
    db = open_database(get_settings())
    with db.sessions() as s:
        assert s.scalar(select(func.count()).select_from(Transaction)) == 4
        assert s.scalars(select(Account)).one().institution is Institution.IBKR
    db.close()
    assert (
        main(["fetch", "ibkr", "--portfolio", "Portfolio", "--yes"]) == 0
    )  # the same report: no-op
    assert "already imported" in capsys.readouterr().out

    def failing(t: str, q: str) -> bytes:
        raise IbkrApiError("IBKR: Token has expired. (code 1012)")

    monkeypatch.setattr(ibkr_api, "fetch_statement", failing)
    assert main(["fetch", "ibkr", "--portfolio", "Portfolio"]) == 1
    assert "can't fetch: IBKR: Token has expired." in capsys.readouterr().out

    def unreadable_env(env: Path) -> tuple[str, str]:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(ibkr_api, "read_keys", unreadable_env)
    assert main(["fetch", "ibkr", "--portfolio", "Portfolio"]) == 1
    assert "can't fetch: 'utf-8' codec" in capsys.readouterr().out


def test_an_account_imported_before_its_opening_day_was_read_gets_it(svc: ImportService) -> None:
    """An account created before tik read dateOpened gets it from its next report."""
    account = commit(svc, flex())
    account.opened_at = None
    svc.session.flush()
    later = svc.stage(later_report())  # found by its account number
    svc.commit(later.id)
    assert account.opened_at == date(2025, 6, 2)
    assert account_health(svc.session, account).coverage.start == date(2025, 6, 2)


def test_a_row_before_the_opening_day_fails_health(svc: ImportService) -> None:
    """A row from another file (a manual correction, say) dated before the opening day would
    count nowhere once the history starts there: health fails instead."""
    account = commit(svc, flex())
    first = svc.session.scalars(select(Transaction)).first()
    assert first is not None
    early = Transaction(account_id=account.id, import_id=first.import_id, fingerprint="early",
                        value_date=date(2025, 6, 1), type=TT.CASH_DEPOSIT, raw_action="deposit",
                        currency="USD", amount_ccy=D(500), raw_json={})  # fmt: skip
    svc.session.add(early)
    svc.session.flush()
    health = account_health(svc.session, account)
    assert health.status == "fail"
    assert any("1 transaction(s) dated before the account opened (02/06/2025)" in m.text
               for m in health.messages)  # fmt: skip


def test_another_opening_day_is_kept_with_a_warning(svc: ImportService) -> None:
    account = commit(svc, flex())
    other = later_report().data.replace(b'dateOpened="20250602"', b'dateOpened="20250603"')
    later = svc.stage(ReportFile("other.xml", other))
    assert any("opened on 03/06/2025; keeping 02/06/2025" in w
               for w in svc.preview(later.id).warnings)  # fmt: skip
    assert account.opened_at == date(2025, 6, 2)


def test_a_report_without_the_opening_day(svc: ImportService) -> None:
    """A Flex query without dateOpened: the history starts on the report's first day."""
    data = ms.ibkr_flex_xml().replace(b' dateOpened="20250602"', b"")
    assert parse(ReportFile("flex.xml", data)).opened is None
    account = commit(svc, ReportFile("flex.xml", data))
    assert account.opened_at is None
    assert account_health(svc.session, account).coverage.start == date(2025, 6, 1)
