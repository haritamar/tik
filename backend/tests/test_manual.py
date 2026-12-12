"""Manual history files: parsing, the rules staging applies, and how reports label them."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from tik.cli import main
from tik.config import Settings, get_settings
from tik.db.enums import Institution, TransactionType
from tik.db.migrate import migrate
from tik.db.models import Account, Portfolio
from tik.db.session import open_database
from tik.importers.base import ParseError, ReportFile
from tik.importers.detect import detect, parse_file
from tik.importers.manual import TEMPLATE, ManualHistory
from tik.ingest.staging import ImportError_, ImportService
from tik.reconcile.health import account_health

from .synthetic import make_synthetic as ms

OTSAR_NO = f"{ms.OTSAR_BRANCH}-{ms.OTSAR_ACCOUNT}"


def manual(rows: list[str], institution: str = "otsar", number: str = OTSAR_NO,
           covers: str = "01/01/2024,31/12/2024") -> ReportFile:  # fmt: skip
    head = ["tik manual history,1", f"institution,{institution}", f"account number,{number}"]
    if covers:
        head.append(f"covers,{covers}")
    body = ["", "date,action,security,name,quantity,price,currency,amount,fee,tax,note", *rows]
    return ReportFile("m.csv", ("\n".join([*head, *body]) + "\n").encode("utf-8-sig"))


def test_the_template_parses() -> None:
    file = ReportFile("t.csv", TEMPLATE.encode("utf-8-sig"))
    assert isinstance(detect(file), ManualHistory)
    result = parse_file(file, [])  # no mappings needed: rows are typed by their action
    assert (result.institution, result.external_account_no) == (Institution.OTSAR, None)
    assert (result.period_from, result.period_to) == (date(2021, 12, 1), date(2023, 12, 31))
    buy, sell = result.transactions
    assert (buy.type, buy.quantity, buy.amount_ccy, buy.commission) == (
        TransactionType.BUY, D(40), D("-6009.00"), D("9.00")
    )  # fmt: skip
    assert (sell.type, sell.quantity, sell.amount_ccy) == (TransactionType.SELL, D(-1000), D(3400))
    assert buy.security is not None and buy.security.key == "2222222"
    assert buy.raw_action == "manual: buy"


def test_every_action() -> None:
    rows = [
        "01/01/2024,deposit,,,,,USD,1000,,,",
        "02/01/2024,buy,BTC,Bitcoin,0.01,40000,USD,,5,,",
        "03/01/2024,interest,,,,,USD,10,,2,",
        "04/01/2024,dividend,BTC,,,,USD,8,,1,",
        "05/01/2024,fee,,,,,USD,3,,,",
        "06/01/2024,tax,,,,,USD,4,,,",
        "07/01/2024,transfer_out,BTC,,0.005,,USD,,1,,",
        "08/01/2024,transfer_in,ETH,,0.1,,USD,,,,",
        "09/01/2024,withdrawal,,,,,USD,100,,,",
    ]
    result = ManualHistory().parse(manual(rows, institution="excellence", number=""))
    got = [(t.type, t.amount_ccy, t.quantity) for t in result.transactions]
    assert got == [
        (TransactionType.CASH_DEPOSIT, D(1000), None),
        (TransactionType.BUY, D(-405), D("0.01")),
        (TransactionType.INTEREST, D(8), None),
        (TransactionType.DIVIDEND, D(7), None),
        (TransactionType.FEE_OTHER, D(-3), None),
        (TransactionType.TAX, D(-4), None),
        (TransactionType.SECURITY_TRANSFER_OUT, D(-1), D("-0.005")),
        (TransactionType.SECURITY_TRANSFER_IN, D(0), D("0.1")),
        (TransactionType.CASH_WITHDRAWAL, D(-100), None),
    ]


def test_fees_and_taxes_are_always_paid_from_the_rows_cash() -> None:
    """Whatever the action, amount_ccy is net of the row's fee and tax (the cost columns sit
    inside it, as in every parser)."""
    rows = [
        "01/01/2024,deposit,,,,,USD,1000,5,,",
        "02/01/2024,withdrawal,,,,,USD,1000,5,,",
        "03/01/2024,dividend,BTC,,,,USD,100,2,10,",
        "04/01/2024,buy,BTC,,1,100,USD,,1,7,",
        "05/01/2024,sell,BTC,,1,100,USD,,1,7,",
    ]
    result = ManualHistory().parse(manual(rows, institution="excellence", number=""))
    got = [(t.amount_ccy, t.commission, t.tax_il) for t in result.transactions]
    assert got == [
        (D(995), D(5), D(0)),
        (D(-1005), D(5), D(0)),
        (D(88), D(2), D(10)),
        (D(-108), D(1), D(7)),
        (D(92), D(1), D(7)),
    ]
    assert result.transactions[1].amount_ils is None  # dollars: converted by the analytics
    assert result.external_account_no is None


@pytest.mark.parametrize(
    ("rows", "covers", "message"),
    [
        (["01/01/2024,swap,X,,1,1,ILS,,,,"], "", "unknown action 'swap'"),
        (["01/01/2024,buy,X,,1,1,,,,,"], "", "3-letter code"),
        (["01/01/2024,buy,X,,1,1,NIS,,,,"], "", "3-letter code"),
        (["01/01/2024,buy,X,,1,-1,ILS,,,,"], "", "price must be positive"),
        (["01/01/2024,buy,X,,1,0,ILS,,,,"], "", "price must be positive"),
        (["01/01/2024,fee,,,,,ILS,10,3,,"], "", "leave its fee and tax columns empty"),
        (["01/01/2024,deposit,,,,,ILS,1,234,,,extra"], "", "more cells than columns"),
        (["01/01/2024,buy,X,,1,1,ILS,,-1,,"], "", "fee must be positive"),
        (["01/01/2024,buy,X,,1,,ILS,,,,"], "", "needs a quantity and a price"),
        (["01/01/2024,buy,X,,2,10,ILS,25,,,"], "", "amount isn't quantity x price"),
        (["01/01/2024,deposit,,,,,ILS,,,,"], "", "needs an amount"),
        (["01/01/2024,transfer_in,X,,,,ILS,,,,"], "", "needs a quantity"),
        (["01/01/2024,buy,,,1,1,ILS,,,,"], "", "needs a security"),
        ([",buy,X,,1,1,ILS,,,,"], "", "no date"),
        ([], "", "no movements"),
        (["01/01/2024,buy,X,,1,1,ILS,,,,"], "01/02/2024,31/12/2024", "outside the 'covers' dates"),
        (["01/01/2024,buy,X,,1,1,ILS,,,,"], "01/02/2024", "needs the period's first and last"),
    ],
)
def test_errors(rows: list[str], covers: str, message: str) -> None:
    with pytest.raises(ParseError, match=message):
        ManualHistory().parse(manual(rows, covers=covers or "01/01/2024,31/12/2024"))


def test_header_errors() -> None:
    with pytest.raises(ParseError, match="institution"):
        ManualHistory().parse(manual(["01/01/2024,buy,X,,1,1,ILS,,,,"], institution="bank"))
    with pytest.raises(ParseError, match="Kraken's history comes from its API"):
        ManualHistory().parse(manual(["01/01/2024,buy,X,,1,1,ILS,,,,"], institution="kraken"))
    no_header = ReportFile("m.csv", b"tik manual history,1\ninstitution,otsar\n")
    with pytest.raises(ParseError, match="no header row"):
        ManualHistory().parse(no_header)
    columns = ReportFile("m.csv", b"tik manual history,1\ninstitution,otsar\ndate,security\n")
    with pytest.raises(ParseError, match="missing column"):
        ManualHistory().parse(columns)
    with pytest.raises(ParseError, match="not a manual history file"):
        ManualHistory().parse(ReportFile("x.csv", b"a,b\n"))
    assert ManualHistory().detect(ReportFile("x.xlsx", ms.spark_holdings_xlsx())) == 0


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
    portfolio = Portfolio(name="Portfolio")
    session.add(portfolio)
    session.flush()
    return ImportService(session, settings, portfolio.id, today=date(2026, 11, 1))


# The official holdings show 100 more ETF units than the official transactions explain: they
# were bought before the export starts (01/01/2025).
HOLDINGS = [(g, n, name, q + 100 if n == ms.ETF[0] else q, p, c)
            for g, n, name, q, p, c in ms.OTSAR_HOLDINGS]  # fmt: skip


def official_otsar(svc: ImportService) -> Account:
    imp = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
    account = svc.create_account(imp.id, "Otsar")
    svc.commit(imp.id)
    imp = svc.stage(ReportFile("oh.xlsx", ms.otsar_holdings_xlsx(HOLDINGS)))
    svc.update(imp.id, account_id=account.id)
    svc.commit(imp.id)
    return account


# The manual history explains them: 100 units bought in December 2024.
BEFORE = ["10/12/2024,buy,2222222,ETF,100,14.80,ILS,,5,,"]


def test_manual_history_before_official_reports(svc: ImportService, session: Session) -> None:
    from tik.analytics.report import manual_history_note

    account = official_otsar(svc)
    h = account_health(session, account)
    assert h.opening is not None and h.coverage.start == date(2025, 1, 1)
    assert list(h.opening.quantities.values()) == [D(100)]  # held from the start, unexplained
    imp = svc.stage(manual(BEFORE, covers="01/12/2024,31/12/2024"))
    preview = svc.preview(imp.id)
    assert preview.account_id == account.id  # by its account number
    assert preview.blockers == [] and preview.unknown_actions == []
    svc.commit(imp.id)
    h = account_health(session, account)
    assert h.coverage.start == date(2024, 12, 1)  # one segment, earlier start
    assert h.opening is not None and h.opening.quantities == {}  # now explained
    assert h.status == "ok", h.messages
    note = manual_history_note(session, account, date(2025, 6, 30))
    assert note == "includes manual history (1 row(s), 10/12/2024-10/12/2024)"
    assert manual_history_note(session, account, date(2024, 12, 1)) is None


def test_manual_history_must_end_before_official_reports(svc: ImportService) -> None:
    official_otsar(svc)
    imp = svc.stage(manual(BEFORE, covers="01/12/2024,05/01/2025"))
    blockers = svc.preview(imp.id).blockers
    assert blockers == [
        "manual history must end before the account's official reports begin (01/01/2025); "
        "set its 'covers' dates to end earlier"
    ]
    with pytest.raises(ImportError_, match="must end before"):
        svc.commit(imp.id)


def test_no_cash_rows_for_an_account_whose_cash_is_outside(svc: ImportService) -> None:
    official_otsar(svc)
    rows = [*BEFORE, "01/12/2024,deposit,,,,,ILS,2000,,,"]
    imp = svc.stage(manual(rows, covers="01/12/2024,31/12/2024"))
    (blocker,) = svc.preview(imp.id).blockers
    assert blocker.startswith("this account's cash is outside it") and blocker.endswith(" 8")


def test_a_fully_manual_account(svc: ImportService, session: Session) -> None:
    imp = svc.stage(manual(["02/01/2024,buy,XYZ,A fund abroad,10,40,USD,,5,,",
                            "01/01/2024,deposit,,,,,USD,1000,,,"],
                           institution="excellence", number="999-1"))  # fmt: skip
    account = svc.create_account(imp.id, "Old broker")
    svc.commit(imp.id)
    h = account_health(session, account)
    assert h.coverage.start == date(2024, 1, 1)
    assert h.status == "warning"  # no holdings report: opening assumed zero, as said
    assert account.external_account_no == "999-1"
    from tik.db.enums import SecurityKind
    from tik.db.models import Security

    xyz = session.scalars(
        __import__("sqlalchemy").select(Security).where(Security.symbol == "XYZ")
    ).one()
    assert xyz.kind is SecurityKind.ETF  # not crypto, as a symbol would default to


def test_an_official_file_reaching_into_manual_history_warns(svc: ImportService) -> None:
    imp = svc.stage(manual(["10/12/2024,buy,2222222,ETF,100,14.80,ILS,,5,,"],
                           covers="01/12/2024,31/01/2025"))  # fmt: skip
    svc.create_account(imp.id, "Otsar")
    svc.commit(imp.id)
    official = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
    warnings = svc.preview(official.id).warnings
    assert any(w.startswith("the account's manual history runs to 31/01/2025, past this file's "
                            "start (01/01/2025)") for w in warnings), warnings  # fmt: skip


def test_manual_template_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / "m.csv"
    assert main(["manual-template", str(target)]) == 0
    assert target.read_text(encoding="utf-8-sig") == TEMPLATE
    assert main(["manual-template", str(target)]) == 1
    assert "already exists" in capsys.readouterr().out


def correction(rows: list[str], covers: str = "", number: str = OTSAR_NO) -> ReportFile:
    head = ["tik manual history,1", "institution,otsar", f"account number,{number}",
            "kind,correction"]  # fmt: skip
    if covers:
        head.append(f"covers,{covers}")
    body = ["", "date,action,security,name,quantity,price,currency,amount,fee,tax,note", *rows]
    return ReportFile("c.csv", ("\n".join([*head, *body]) + "\n").encode("utf-8-sig"))


def test_a_correction_parses_with_its_own_period_and_conversions() -> None:
    from tik.importers.manual import CORRECTION_VERSION

    rows = ["31/07/2024,conversion_out,,,,,ILS,2000,,,currency bought",
            "31/07/2024,conversion_in,,,,,USD,530,,,",
            "02/08/2024,fee,,,,,ILS,3,,,"]  # fmt: skip
    result = ManualHistory().parse(correction(rows))
    assert result.parser_version == CORRECTION_VERSION
    assert (result.period_from, result.period_to) == (date(2024, 7, 31), date(2024, 8, 2))
    got = [(t.raw_action, t.type, t.currency, t.amount_ccy) for t in result.transactions]
    assert got == [
        ("correction: conversion_out", TransactionType.FX_CONVERSION, "ILS", D(-2000)),
        ("correction: conversion_in", TransactionType.FX_CONVERSION, "USD", D(530)),
        ("correction: fee", TransactionType.FEE_OTHER, "ILS", D(-3)),
    ]
    other = b"tik manual history,1\ninstitution,otsar\nkind,other\n\ndate,action,currency\n"
    with pytest.raises(ParseError, match="'kind' row"):
        ManualHistory().parse(ReportFile("c.csv", other))


def test_a_correction_adds_rows_inside_official_coverage(
    svc: ImportService, session: Session
) -> None:
    from sqlalchemy import select

    from tik.analytics.report import manual_history_note
    from tik.db.models import Transaction

    account = official_otsar(svc)
    segments = account_health(session, account).coverage.segments
    # A fee the official file left out, in its period: allowed, unlike manual history.
    imp = svc.stage(correction(["20/03/2025,fee,,,,,ILS,4,,,a fee the export left out"]))
    assert svc.preview(imp.id).blockers == []
    svc.commit(imp.id)
    h = account_health(session, account)
    assert h.coverage.segments == segments  # a correction covers no period of its own
    assert manual_history_note(session, account, date(2025, 6, 30)) == (
        "includes 1 manual correction(s) (20/03/2025-20/03/2025)"
    )
    # Importing the official file again (changed) never removes the correction.
    imp = svc.stage(ReportFile("o2.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS[:-1])))
    svc.update(imp.id, account_id=account.id)
    svc.commit(imp.id)
    fees = session.scalars(select(Transaction).where(
        Transaction.raw_action == "correction: fee")).all()  # fmt: skip
    assert [t.amount_ccy for t in fees] == [D(-4)]
    # Importing the corrections again (amended) replaces only them.
    imp = svc.stage(correction(["20/03/2025,fee,,,,,ILS,5,,,"], covers="01/03/2025,31/03/2025"))
    preview = svc.preview(imp.id)
    assert preview.diff is not None and len(preview.diff.changed) == 1  # amended in place
    svc.commit(imp.id)
    fees = session.scalars(select(Transaction).where(
        Transaction.raw_action == "correction: fee")).all()  # fmt: skip
    assert [t.amount_ccy for t in fees] == [D(-5)]
    assert session.scalars(select(Transaction).where(
        Transaction.raw_action.startswith("correction:"))).all() == fees  # fmt: skip


def test_a_corrections_file_replaces_all_of_the_accounts_corrections(
    svc: ImportService, session: Session
) -> None:
    from sqlalchemy import select

    from tik.db.models import Transaction

    official_otsar(svc)
    imp = svc.stage(correction(["05/03/2025,fee,,,,,ILS,4,,,", "20/03/2025,fee,,,,,ILS,6,,,"]))
    svc.commit(imp.id)
    imp = svc.stage(correction(["20/03/2025,fee,,,,,ILS,6,,,"]))  # the first one deleted
    svc.commit(imp.id)
    rows = session.scalars(
        select(Transaction).where(Transaction.raw_action.startswith("correction:"))
    ).all()
    assert [(t.value_date, t.amount_ccy) for t in rows] == [(date(2025, 3, 20), D(-6))]


def test_corrections_must_fall_inside_official_coverage(svc: ImportService) -> None:
    imp = svc.stage(correction(["20/03/2025,fee,,,,,ILS,4,,,"], number="999-9"))
    svc.create_account(imp.id, "Another Otsar account")
    (blocker,) = svc.preview(imp.id).blockers  # no official reports yet
    assert blocker.startswith("corrections go inside the account's official reports; rows before")
    svc.discard(imp.id)
    official_otsar(svc)
    imp = svc.stage(correction(["20/12/2024,fee,,,,,ILS,4,,,"]))
    (blocker,) = svc.preview(imp.id).blockers
    assert blocker.startswith("corrections go inside the account's official reports (from 01/01")


@pytest.mark.parametrize(
    "rows",
    [
        ["31/07/2024,conversion_out,,,,,ILS,2000,,,"],  # a lone leg
        ["31/07/2024,conversion_out,,,,,USD,10,,,", "31/07/2024,conversion_in,,,,,USD,10,,,"],
        ["31/07/2024,conversion_out,,,,,ILS,2000,,,", "01/08/2024,conversion_in,,,,,USD,530,,,"],
    ],
)
def test_conversions_come_in_pairs(rows: list[str]) -> None:
    with pytest.raises(ParseError, match="needs a conversion_out and a conversion_in"):
        ManualHistory().parse(correction(rows))


def test_a_conversion_has_no_security() -> None:
    rows = ["31/07/2024,conversion_out,X,,,,ILS,2000,,,", "31/07/2024,conversion_in,,,,,USD,530,,,"]
    with pytest.raises(ParseError, match="a conversion has no security"):
        ManualHistory().parse(correction(rows))


def test_a_security_key_too_long_for_its_column_fails_the_file_loudly(
    svc: ImportService, session: Session
) -> None:
    from tik.db.base import ValueTooLong

    rows = [
        f"02/01/2024,buy,{'K' * 71},A fund abroad,10,40,USD,,5,,",
        "01/01/2024,deposit,,,,,USD,1000,,,",
    ]
    with pytest.raises(ValueTooLong) as caught:
        svc.stage(manual(rows, institution="excellence", number="999-1"))
    assert caught.value.column.endswith(".security_key")
    assert "KKKK" not in str(caught.value)  # the field is named, never the value
    session.rollback()


def test_a_key_at_the_limit_finds_the_same_security_again(
    svc: ImportService, session: Session
) -> None:
    from sqlalchemy import func, select

    from tik.db.models import Security

    key = "K" * 64
    first = svc.stage(
        manual(
            [
                f"02/01/2024,buy,{key},A fund abroad,10,40,USD,,5,,",
                "01/01/2024,deposit,,,,,USD,1000,,,",
            ],
            institution="excellence",
            number="999-1",
        )
    )
    svc.create_account(first.id, "Old broker")
    svc.commit(first.id)
    second = svc.stage(
        manual(
            [f"03/02/2024,sell,{key},A fund abroad,10,41,USD,,5,,"],
            institution="excellence",
            number="999-1",
            covers="01/02/2024,28/02/2024",
        )
    )
    svc.commit(second.id)
    assert (
        session.scalar(select(func.count()).select_from(Security).where(Security.symbol == key))
        == 1
    )


def test_a_mapping_too_long_for_its_index_is_refused(svc: ImportService, session: Session) -> None:
    imp = svc.stage(manual(["01/01/2024,deposit,,,,,USD,1000,,,"], institution="excellence",
                           number="999-1"))  # fmt: skip
    with pytest.raises(ImportError_, match="too long to map"):
        svc.update(imp.id, mappings=[("א" * 700, None, TransactionType.CASH_DEPOSIT)])
    with pytest.raises(ImportError_, match="too long to map"):
        svc.update(imp.id, mappings=[("x", "א" * 700, TransactionType.CASH_DEPOSIT)])
