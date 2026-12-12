"""Account health end to end on synthetic imports: coverage, opening position, completeness."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.config import Settings, get_settings
from tik.db.enums import AccountKind, TransactionType
from tik.db.migrate import migrate
from tik.db.models import Account, Portfolio, Security, Transaction
from tik.db.session import open_database
from tik.importers.base import ReportFile
from tik.ingest.staging import ImportService
from tik.reconcile.health import account_health
from tik.reconcile.report import run as report

from .synthetic import make_synthetic as ms

JUNE_30 = date(2025, 6, 30)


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


def load(
    svc: ImportService,
    name: str,
    data: bytes,
    account: Account | None = None,
    kind: AccountKind | None = None,
    **update: object,
) -> Account:
    imp = svc.stage(ReportFile(name, data))
    if account is not None:
        svc.update(imp.id, account_id=account.id)
    elif svc.preview(imp.id).account_id is None:
        account = svc.create_account(imp.id, name, kind)
    if update:
        svc.update(imp.id, **update)  # type: ignore[arg-type]
    account_id = imp.account_id
    svc.commit(imp.id)
    found = svc.session.get(Account, account_id)
    assert found is not None
    return found


def test_otsar_ok(svc: ImportService) -> None:
    account = load(svc, "o.xls", ms.otsar_transactions_xls())
    load(svc, "oh.xlsx", ms.otsar_holdings_xlsx())
    h = account_health(svc.session, account)
    assert h.status == "ok", h.messages
    assert h.anchor == JUNE_30 and h.coverage.start == date(2025, 1, 1)
    assert h.opening is not None and h.opening.quantities == {} and h.opening.cash == {}


def test_spark_cash_from_running_balance_and_snapshot_mismatch(svc: ImportService) -> None:
    year = (date(2025, 1, 1), date(2025, 12, 31))
    remap = [("שונות מזומן בשח", "התאמה", TransactionType.FEE_OTHER)]
    account = load(svc, "s.xlsx", ms.spark_transactions_xlsx(), kind=AccountKind.HISHTALMUT,
                   period=year, mappings=remap)  # fmt: skip
    h = account_health(svc.session, account)
    assert h.status == "warning"  # no holdings report yet
    assert h.opening is not None and h.opening.cash == {"ILS": D(0)}
    load(svc, "sh.xlsx", ms.spark_holdings_xlsx(), account=account, as_of=JUNE_30)
    h = account_health(svc.session, account)
    assert h.status == "ok", h.messages
    assert h.opening is not None and h.opening.quantities == {} and h.opening.cash == {"ILS": D(0)}
    # An earlier holdings report the transactions don't reproduce: the fund was bought on Jan 5.
    load(svc, "early.xlsx", ms.spark_holdings_xlsx(share=D(80)), account=account,
         as_of=date(2025, 1, 3))  # fmt: skip
    h = account_health(svc.session, account)
    assert h.status == "fail"
    (differs,) = [m for m in h.messages if m.code == "holdings_differ"]
    assert "differs from the transactions by 30 units" in differs.text
    # The sign travels: the report shows more or fewer units than the transactions explain.
    assert differs.params["units"] == "30" and differs.params["direction"] == "more"


def test_spark_chain_break(svc: ImportService) -> None:
    remap = [("שונות מזומן בשח", "התאמה", TransactionType.FEE_OTHER)]
    account = load(svc, "s.xlsx", ms.spark_transactions_xlsx(), kind=AccountKind.HISHTALMUT,
                   mappings=remap)  # fmt: skip
    assert account_health(svc.session, account).status == "warning"  # no holdings yet
    # A stored row goes missing: the reported balances no longer chain.
    fee = svc.session.scalar(
        select(Transaction).where(Transaction.raw_action == "דמי טפול מזומן בשח")
    )
    assert fee is not None
    svc.session.delete(fee)
    svc.session.flush()
    h = account_health(svc.session, account)
    assert h.status == "fail"
    assert any("running cash balance breaks" in m.text for m in h.messages)


def test_kraken_ok_and_broken(svc: ImportService) -> None:
    account = load(svc, "k.zip", ms.kraken_zip())
    h = account_health(svc.session, account)
    assert h.status == "ok", h.messages
    assert h.opening is not None and h.opening.cash == {"USD": D(0)}
    assert h.opening.quantities == {}
    tampered = [
        (r[0].replace("LTX", "MTX"), *r[1:9], "0.0031250001" if r[0] == "LTX006" else r[9])
        for r in ms.KRAKEN_ROWS
    ]
    other = load(svc, "k2.zip", ms.kraken_zip(tampered))
    broken = account_health(svc.session, other)
    assert broken.status == "fail"
    assert any(m.code == "ledger_chain_breaks" and m.params["wallet"] == "earn / liquid"
               for m in broken.messages)  # fmt: skip
    assert any("XXBT (earn / liquid): the ledger balance chain breaks" in m.text
               for m in broken.messages)  # fmt: skip


def fill_currencies(svc: ImportService) -> None:
    """The synthetic foreign fund's currency isn't in its holdings report (the transactions
    fill it in a real import): say it, so only the checks under test speak."""
    for security in svc.session.scalars(select(Security).where(Security.currency.is_(None))):
        security.currency = "USD"
    svc.session.flush()


def test_excellence_with_reported_cash(svc: ImportService) -> None:
    remap = [("מכירה", None, TransactionType.SELL)]
    account = load(svc, "e.xlsx", ms.excellence_transactions_xlsx(), mappings=remap)
    flows = D(10000) - D(1507) + D("9.37") + D(305)
    # Reported cash smaller than the period's net inflows: the opening would be negative.
    load(svc, "eod.xlsx", ms.excellence_end_of_day_xlsx())
    fill_currencies(svc)
    h = account_health(svc.session, account)
    assert h.opening is not None
    assert h.opening.cash == {"ILS": D(1315) - flows, "USD": D("42.5")}
    assert h.status == "fail"
    assert [m.text for m in h.messages] == [
        "negative opening ILS cash: transactions or a cash balance are missing"
    ]
    # With realistic cash the account is OK, and the foreign fund predates the transactions.
    lines = [(*line[:2], D(10000), *line[3:5], D(10000)) if line[1] == "-" else line
             for line in ms.EXC_EOD_LINES]  # fmt: skip
    load(svc, "eod2.xlsx", ms.excellence_end_of_day_xlsx(lines), account=account)
    h = account_health(svc.session, account)
    assert h.status == "ok", h.messages
    assert h.opening is not None and h.opening.cash == {"ILS": D(10000) - flows, "USD": D("42.5")}
    assert sorted(h.opening.quantities.values()) == [D(50)]


def test_excellence_gap_and_missing_cash(svc: ImportService) -> None:
    remap = [("מכירה", None, TransactionType.SELL)]
    account = load(svc, "e.xlsx", ms.excellence_transactions_xlsx(), mappings=remap,
                   period=(date(2025, 4, 1), date(2025, 6, 28)))  # fmt: skip
    load(svc, "eh.xlsx", ms.excellence_holdings_xlsx())
    h = account_health(svc.session, account)
    assert h.status == "fail" and h.opening is None
    assert any("transactions missing from 29/06/2025 to 30/06/2025" in m.text for m in h.messages)


def test_negative_opening_and_cash_assumptions(svc: ImportService) -> None:
    remap = [("מכירה", None, TransactionType.SELL)]
    bought_more = [dataclasses.replace(ms.EXC_TXS[1], quantity=D(20), total=D("3000.00")),
                   *ms.EXC_TXS[2:]]  # fmt: skip
    account = load(svc, "e.xlsx", ms.excellence_transactions_xlsx([ms.EXC_TXS[0], *bought_more]),
                   mappings=remap)  # fmt: skip
    load(svc, "eh.xlsx", ms.excellence_holdings_xlsx())  # holds 8, transactions add 18
    h = account_health(svc.session, account)
    assert h.status == "fail"
    assert any("negative opening quantity" in m.text for m in h.messages)
    assert not any("assumed 0" in m.text for m in h.messages)  # the sweep line is reported cash


def test_no_transactions_and_manual_start(svc: ImportService) -> None:
    account = load(svc, "oh.xlsx", ms.otsar_holdings_xlsx())
    h = account_health(svc.session, account)
    assert h.status == "fail" and any("no transactions" in m.text for m in h.messages)
    load(svc, "o.xls", ms.otsar_transactions_xls(), account=account)
    account.manual_start_date = date(2025, 3, 1)
    svc.session.flush()
    h = account_health(svc.session, account)
    assert h.coverage.start == date(2025, 3, 1)
    assert h.status == "ok", h.messages
    assert h.opening is not None and h.opening.quantities  # holdings rolled back to March


def test_health_command(svc: ImportService, capsys: pytest.CaptureFixture[str]) -> None:
    out: list[str] = []
    assert report("Nobody", get_settings(), out.append) == 1
    svc.session.commit()
    assert report("Portfolio", get_settings(), out.append) == 0
    assert "no accounts yet" in out[-1]
    load(svc, "o.xls", ms.otsar_transactions_xls())
    load(svc, "oh.xlsx", ms.otsar_holdings_xlsx())
    svc.session.commit()
    out.clear()
    assert report("Portfolio", get_settings(), out.append) == 0
    text = "\n".join(out)
    assert "OK" in text and "start date (T): 01/01/2025" in text
    assert (
        "expected report: monthly (detected); data as of 30/06/2025, was due by 10/08/2025" in text
    )


def test_cash_fallbacks_and_early_snapshot(svc: ImportService) -> None:
    remap = [("מכירה", None, TransactionType.SELL)]
    account = load(svc, "e.xlsx", ms.excellence_transactions_xlsx(), mappings=remap)
    no_cash = [line for line in ms.EXC_EOD_LINES if line[1] not in ("-", "77777")]
    load(svc, "eod.xlsx", ms.excellence_end_of_day_xlsx(no_cash))
    h = account_health(svc.session, account)
    assert any("assumed 0" in m.text for m in h.messages)
    account.manual_cash_balance = D(500)
    svc.session.flush()
    h = account_health(svc.session, account)
    assert any("manual balance" in m.text for m in h.messages)
    assert h.opening is not None and h.opening.cash["ILS"] == D(500) - (
        D(10000) - D(1507) + D("9.37") + D(305)
    )
    # A holdings report before the chosen start date isn't checked against the transactions.
    early = ms.excellence_end_of_day_xlsx(no_cash[:1], as_of="01/04/2025")
    load(svc, "early.xlsx", early, account=account)
    assert any("differs" in m.text for m in account_health(svc.session, account).messages)
    account.manual_start_date = date(2025, 4, 2)  # after that report: it's no longer checked
    svc.session.flush()
    assert not any("differs" in m.text for m in account_health(svc.session, account).messages)


def test_spark_row_without_running_balance(svc: ImportService) -> None:
    remap = [("שונות מזומן בשח", "התאמה", TransactionType.FEE_OTHER)]
    account = load(svc, "s.xlsx", ms.spark_transactions_xlsx(), kind=AccountKind.HISHTALMUT,
                   mappings=remap)  # fmt: skip
    row = svc.session.scalar(select(Transaction).where(Transaction.account_id == account.id))
    assert row is not None
    row.raw_json = {k: v for k, v in row.raw_json.items() if k != "יתרה שקלית"}
    svc.session.flush()
    h = account_health(svc.session, account)
    assert any("no running balance" in m.text for m in h.messages)


def test_kraken_coins_held_before_the_export(svc: ImportService) -> None:
    prior = D("0.001")
    # Kraken balances are per wallet: the coins sat in the spot wallet before the export.
    shifted = [
        (*r[:9], str(D(r[9]) + prior)) if (r[5], r[6]) == ("XXBT", "spot / main") else r
        for r in ms.KRAKEN_ROWS
    ]
    account = load(svc, "k.zip", ms.kraken_zip(shifted))
    h = account_health(svc.session, account)
    assert h.status == "ok", h.messages
    assert h.opening is not None and list(h.opening.quantities.values()) == [prior]
    # A stored quantity that doesn't match the ledger.
    buy = svc.session.scalar(
        select(Transaction).where(Transaction.type == TransactionType.CRYPTO_BUY)
    )
    assert buy is not None and buy.quantity is not None
    buy.quantity = buy.quantity + D("0.0001")
    reward = svc.session.scalar(
        select(Transaction).where(Transaction.type == TransactionType.STAKING_REWARD)
    )
    assert reward is not None
    reward.raw_json = {k: v for k, v in reward.raw_json.items() if k != "balance"}
    svc.session.flush()
    h = account_health(svc.session, account)
    assert h.status == "fail"
    texts = [m.text for m in h.messages]
    assert any("don't reach the ledger's final balance" in t for t in texts)
    assert any("no ledger balance" in t for t in texts)


def test_health_command_prints_positions_and_problems(svc: ImportService) -> None:
    remap = [("מכירה", None, TransactionType.SELL)]
    load(svc, "e.xlsx", ms.excellence_transactions_xlsx(), mappings=remap,
         period=(date(2025, 4, 1), date(2025, 6, 28)))  # fmt: skip
    load(svc, "eod.xlsx", ms.excellence_end_of_day_xlsx())
    load(svc, "k.zip", ms.kraken_zip())
    svc.session.commit()
    out: list[str] = []
    assert report("Portfolio", get_settings(), out.append) == 1  # the Excellence gap fails
    text = "\n".join(out)
    assert "! transactions missing from 29/06/2025 to 30/06/2025" in text
    assert "opening cash: USD 0" in text and "opening positions: none" in text


def test_manual_start_after_the_holdings_date_rolls_forward(svc: ImportService) -> None:
    """T after the holdings date: the opening is the snapshot plus the movements in between."""
    account = load(svc, "o.xls", ms.otsar_transactions_xls())
    load(svc, "oh.xlsx", ms.otsar_holdings_xlsx(), as_of=date(2025, 3, 1))
    account.manual_start_date = date(2025, 6, 1)
    svc.session.flush()
    h = account_health(svc.session, account)
    assert h.status == "ok", h.messages
    assert h.opening is not None
    by_key = {svc.session.get(Security, s).tase_number: q  # type: ignore[union-attr]
              for s, q in h.opening.quantities.items()}  # fmt: skip
    # Holdings on 01/03 (ETF 60, MMF 30); the ETF transfer of 15/04 (-40) happens before T.
    assert by_key == {ms.ETF[0]: D(20), ms.MMF[0]: D(30)}


def test_opening_cash_at_a_later_start(svc: ImportService) -> None:
    remap = [("שונות מזומן בשח", "התאמה", TransactionType.FEE_OTHER)]
    spark = load(svc, "s.xlsx", ms.spark_transactions_xlsx(), kind=AccountKind.HISHTALMUT,
                 mappings=remap, period=(date(2025, 1, 1), JUNE_30))  # fmt: skip
    load(svc, "sh.xlsx", ms.spark_holdings_xlsx(), account=spark, as_of=JUNE_30)
    spark.manual_start_date = date(2025, 2, 1)
    kraken = load(svc, "k.zip", ms.kraken_zip())
    kraken.manual_start_date = date(2025, 1, 5)
    svc.session.flush()
    h = account_health(svc.session, spark)
    assert h.status == "ok", h.messages
    assert h.opening is not None and h.opening.cash == {"ILS": D("1287.50")}  # after Jan's rows
    assert list(h.opening.quantities.values()) == [D(30)]  # bought on Jan 5
    k = account_health(svc.session, kraken)
    assert k.status == "ok", k.messages
    assert k.opening is not None and k.opening.cash == {"USD": D("194.5")}
    assert list(k.opening.quantities.values()) == [D("0.003125")]


def test_holdings_older_than_transactions_and_later_gaps_fail(svc: ImportService) -> None:
    remap = [("מכירה", None, TransactionType.SELL)]
    account = load(svc, "e.xlsx", ms.excellence_transactions_xlsx(), mappings=remap)
    load(svc, "old.xlsx", ms.excellence_end_of_day_xlsx(as_of="15/03/2025"), account=account)
    h = account_health(svc.session, account)
    assert h.status == "fail" and h.opening is None
    assert any("missing from 16/03/2025 to 31/03/2025" in m.text for m in h.messages)

    otsar = load(svc, "o1.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS[:2]),
                 period=(date(2025, 1, 1), date(2025, 1, 31)))  # fmt: skip
    load(svc, "o2.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS[3:]), account=otsar,
         period=(date(2025, 3, 1), date(2025, 6, 30)))  # fmt: skip
    load(svc, "oh.xlsx", ms.otsar_holdings_xlsx(), account=otsar, as_of=date(2025, 1, 31))
    h = account_health(svc.session, otsar)
    assert any("missing from 01/02/2025 to 28/02/2025" in m.text for m in h.messages)


def test_kraken_partial_autoallocation_and_missing_balance(svc: ImportService) -> None:
    half = D("0.0015625")
    rows = [
        *ms.KRAKEN_ROWS[:4],
        ("LTX005", "RAUTO1", "2025-01-10 08:00:00", "earn", "autoallocation", "XXBT",
         "spot / main", f"-{half}", "0", str(half)),
        ("LTX006", "RAUTO1", "2025-01-10 08:00:00", "earn", "autoallocation", "XXBT",
         "earn / liquid", str(half), "0", str(half)),
        ("LTX007", "RRWD01", "2025-02-01 00:30:00", "earn", "reward", "XXBT", "earn / liquid",
         "0.0000012345", "0.0000000100", str(half + D("0.0000012245"))),
        ms.KRAKEN_ROWS[7],
    ]  # fmt: skip
    account = load(svc, "k.zip", ms.kraken_zip(rows))
    h = account_health(svc.session, account)
    assert h.status == "ok", h.messages  # balances are per wallet
    reward = svc.session.scalar(
        select(Transaction).where(Transaction.type == TransactionType.STAKING_REWARD)
    )
    assert reward is not None
    reward.raw_json = {k: v for k, v in reward.raw_json.items() if k != "balance"}
    svc.session.flush()
    h = account_health(svc.session, account)
    assert h.status == "fail"
    assert any("LTX007 (row): no ledger balance" in m.text for m in h.messages)


def test_spark_without_running_balance_falls_back(svc: ImportService) -> None:
    remap = [("שונות מזומן בשח", "התאמה", TransactionType.FEE_OTHER)]
    account = load(svc, "s.xlsx", ms.spark_transactions_xlsx(), kind=AccountKind.HISHTALMUT,
                   mappings=remap)  # fmt: skip
    row = svc.session.scalar(select(Transaction).where(Transaction.account_id == account.id))
    assert row is not None
    row.raw_json = {k: v for k, v in row.raw_json.items() if k != "יתרה שקלית"}
    svc.session.flush()
    texts = [m.text for m in account_health(svc.session, account).messages]
    assert any("no running balance" in t for t in texts)
    assert any("assumed 0" in t for t in texts)


def test_kraken_asset_under_two_names_in_one_wallet_fails(svc: ImportService) -> None:
    renamed = [(*r[:5], "XBT", *r[6:]) if r[0] == "LTX007" else r for r in ms.KRAKEN_ROWS]
    account = load(svc, "k.zip", ms.kraken_zip(renamed))
    h = account_health(svc.session, account)
    assert h.status == "fail"
    assert any("appears under several names (XBT, XXBT)" in m.text for m in h.messages)


def test_no_holdings_report_says_cash_is_unknown(svc: ImportService) -> None:
    remap = [("מכירה", None, TransactionType.SELL)]
    account = load(svc, "e.xlsx", ms.excellence_transactions_xlsx(), mappings=remap)
    account.manual_cash_balance = D(100)
    svc.session.flush()
    texts = [m.text for m in account_health(svc.session, account).messages]
    assert "no holdings report: opening cash unknown, assumed 0" in texts
    assert not any("manual balance" in t for t in texts)


@pytest.mark.parametrize(("short", "status"), [(D("0.01"), "ok"), (D("0.02"), "fail")])
def test_a_cent_short_is_rounding(svc: ImportService, short: D, status: str) -> None:
    remap = [("מכירה", None, TransactionType.SELL)]
    account = load(svc, "e.xlsx", ms.excellence_transactions_xlsx(), mappings=remap)
    flows = D(10000) - D(1507) + D("9.37") + D(305)
    cash = flows - short
    lines = [(*line[:2], cash, *line[3:5], cash) if line[1] == "-" else line
             for line in ms.EXC_EOD_LINES]  # fmt: skip
    load(svc, "eod.xlsx", ms.excellence_end_of_day_xlsx(lines), account=account)
    fill_currencies(svc)
    h = account_health(svc.session, account)
    assert h.opening is not None and abs(h.opening.cash["ILS"] + short) < D("0.001")
    assert h.status == status, h.messages
