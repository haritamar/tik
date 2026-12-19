"""Parsing tests on the committed synthetic fixtures (backend/tests/synthetic/): run everywhere."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from tik.db.enums import Institution, PriceUnit, ReportKind, SecurityKind, TransactionType
from tik.db.seed import SEED_MAPPINGS
from tik.importers.base import ParsedTransaction, ParseResult, ReportFile
from tik.importers.detect import detect, parse_file
from tik.importers.mapping import MappingRule, unknown_actions

from .synthetic import make_synthetic

SYNTHETIC = Path(__file__).parent / "synthetic"
EXPECTED: dict[str, Any] = yaml.safe_load((SYNTHETIC / "expected.yaml").read_text("utf-8"))
RULES = [
    MappingRule(m.institution, m.raw_action, m.normalized_type, m.condition, m.description_regex)
    for m in SEED_MAPPINGS
]


def parse(name: str) -> ParseResult:
    return parse_file(ReportFile.from_path(SYNTHETIC / name), RULES)


def as_date(value: str) -> date:
    return date.fromisoformat(value)


def test_committed_fixtures_match_the_generator() -> None:
    for name, build in make_synthetic.FILES.items():
        assert (SYNTHETIC / name).read_bytes() == build(), f"{name}: rerun make_synthetic"
    assert yaml.safe_load(yaml.safe_dump(make_synthetic.expected(), allow_unicode=True)) == EXPECTED


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_detection_and_header(name: str) -> None:
    exp = EXPECTED[name]
    parser = detect(ReportFile.from_path(SYNTHETIC / name))
    assert (parser.institution, parser.report_kind) == (
        Institution(exp["institution"]),
        ReportKind(exp["report_kind"]),
    )
    result = parse(name)
    assert result.external_account_no == exp["external_account_no"]
    if "period" in exp:
        assert [result.period_from, result.period_to] == [as_date(d) for d in exp["period"]]
    if "as_of" in exp:
        assert result.as_of == as_date(exp["as_of"])
    assert result.track_name == exp.get("track_name")
    if "row_count" in exp:
        assert len(result.transactions) == exp["row_count"]
    if "sums_by_type" in exp:
        sums: dict[str, Decimal] = defaultdict(Decimal)
        for t in result.transactions:
            sums[t.type.value] += t.amount_ccy
        assert dict(sums) == {k: Decimal(v) for k, v in exp["sums_by_type"].items()}
    if "sums_by_type_and_currency" in exp:
        by_currency: dict[str, Decimal] = defaultdict(Decimal)
        for t in result.transactions:
            by_currency[f"{t.type.value}/{t.currency}"] += t.amount_ccy
        assert dict(by_currency) == {
            k: Decimal(v) for k, v in exp["sums_by_type_and_currency"].items()
        }
    if "unknown_actions" in exp:
        assert unknown_actions(result) == [tuple(u) for u in exp["unknown_actions"]]
    if "quantities" in exp:
        if result.holdings:
            got = {h.security.key: h.quantity for h in result.holdings}
        else:
            got = defaultdict(Decimal)
            for t in result.transactions:
                if t.security and t.quantity is not None:
                    got[t.security.key] += t.quantity
        assert dict(got) == {k: Decimal(v) for k, v in exp["quantities"].items()}


def test_otsar_transactions_details() -> None:
    exp, result = EXPECTED["otsar_transactions.xls"], parse("otsar_transactions.xls")
    for column, total in exp["column_totals"].items():
        assert sum(getattr(t, column) for t in result.transactions) == Decimal(total), column
    by_serial = {Decimal(str(t.raw["תאריך ערך"])): t.value_date for t in result.transactions}
    for serial, d in exp["date_samples"].items():
        assert by_serial[Decimal(serial)] == as_date(d)
    buy = result.transactions[0]
    assert (buy.commission, buy.custody_fee, buy.price_unit) == (Decimal(5), 0, PriceUnit.AGOROT)
    assert buy.settle_date == date(2025, 1, 7) and buy.trade_date == date(2025, 1, 5)
    transfer = next(
        t for t in result.transactions if t.type is TransactionType.SECURITY_TRANSFER_OUT
    )
    assert transfer.quantity == Decimal(-40) and transfer.security is not None
    assert -transfer.quantity * transfer.price / 100 == Decimal(620)  # type: ignore[operator]


@pytest.mark.parametrize("name", ["otsar_holdings.xlsx", "otsar_holdings_wide.xlsx"])
def test_otsar_holdings_details(name: str) -> None:
    exp, result = EXPECTED[name], parse(name)
    assert sum(h.value_ils or 0 for h in result.holdings) == Decimal(exp["value_ils"])
    assert [(c.amount, c.display_only) for c in result.cash] == [
        (Decimal(exp["checking_balance"]), True)
    ]
    for h in result.holdings:
        if h.security.currency == "ILS":
            assert h.quantity * h.price / 100 == h.value_ils  # type: ignore[operator]
            assert h.cost_basis_ils is not None
        else:  # per unit, a bond's price per 100 already divided
            assert h.quantity * h.price == h.value_ccy  # type: ignore[operator]
    bonds = {h.security.key for h in result.holdings if h.security.kind is SecurityKind.BOND}
    wide = name == "otsar_holdings_wide.xlsx"
    assert bonds == ({make_synthetic.IL_BOND[0], make_synthetic.USD_BOND[0]} if wide else set())
    assert not result.warnings


def test_otsar_statement_details() -> None:
    exp, result = EXPECTED["otsar_statement.xls"], parse("otsar_statement.xls")
    assert result.as_of == date(2025, 6, 30)  # the title's date, not the later export date
    assert sum(h.value_ils or 0 for h in result.holdings) == Decimal(exp["value_ils"])
    assert not result.cash and not result.warnings
    rows = {h.security.key: h for h in result.holdings}
    assert list(rows) == [
        "1111111",
        "2222222",
        "5555555",
        "3333333",
        "4444444",
    ]  # subtotals skipped
    fund = rows["1111111"]
    assert (fund.quantity, fund.price, fund.value_ils, fund.value_ccy) == (
        Decimal("30.5"), Decimal(12200), Decimal(3721), Decimal(3721)
    )  # fmt: skip
    assert fund.cost_basis_ils == Decimal("30.5") * 12000 / 100
    assert (fund.security.currency, fund.security.price_unit) == ("ILS", PriceUnit.AGOROT)
    etf = rows["2222222"]  # cost cell says "not calculated": cost unknown, row still parses
    assert (etf.price, etf.value_ils, etf.cost_basis_ils) == (Decimal(1600), Decimal(960), None)
    bond = rows["5555555"]
    assert (bond.price, bond.value_ils, bond.cost_basis_ils) == (
        Decimal(1015), Decimal(10150), Decimal(10000)
    )  # fmt: skip
    assert bond.raw["הכנסה לקבל בשח"] == "12.5"
    stock = rows["3333333"]  # USD, quoted per unit
    assert (stock.price, stock.value_ccy, stock.value_ils, stock.cost_basis_ils) == (
        Decimal("125.5"), Decimal(1004), Decimal(3514), None
    )  # fmt: skip
    assert (stock.security.currency, stock.security.price_unit) == ("USD", PriceUnit.MAJOR)
    assert "quoted_per_100" not in stock.raw
    usd_bond = rows["4444444"]  # USD, quoted per 100: stored per unit
    assert (usd_bond.price, usd_bond.value_ccy, usd_bond.value_ils) == (
        Decimal("0.9825"), Decimal(1965), Decimal("6877.5")
    )  # fmt: skip
    assert usd_bond.quantity * usd_bond.price == usd_bond.value_ccy  # type: ignore[operator]
    assert usd_bond.security.price_unit is PriceUnit.MAJOR
    assert usd_bond.raw["quoted_per_100"] == "true"


def test_excellence_details() -> None:
    result = parse("excellence_transactions.xlsx")
    interest = next(t for t in result.transactions if t.type is TransactionType.INTEREST)
    assert interest.security is None  # the cash sweep is cash
    assert (interest.amount_ccy, interest.tax_il) == (Decimal("9.37"), Decimal("3.13"))
    buy = next(t for t in result.transactions if t.type is TransactionType.BUY)
    assert (buy.quantity, buy.amount_ccy, buy.commission) == (10, Decimal(-1507), 7)

    exp, holdings = EXPECTED["excellence_holdings.xlsx"], parse("excellence_holdings.xlsx")
    foreign = {h.security.key: h for h in holdings.holdings}[exp["foreign_securities"][0]]
    assert (foreign.security.price_unit, foreign.security.currency) == (PriceUnit.MAJOR, None)
    assert [c.amount for c in holdings.cash] == [Decimal(exp["cash"])]
    assert len(holdings.warnings) == 1


def test_spark_details() -> None:
    exp, result = EXPECTED["spark_transactions.xlsx"], parse("spark_transactions.xlsx")
    dates = [t.value_date for t in result.transactions]
    assert dates == sorted(dates)
    assert [t.file_row_index for t in result.transactions] == list(range(7, 0, -1))
    assert sum(t.commission for t in result.transactions) == Decimal(exp["commission"])
    mgmt = [t for t in result.transactions if t.type is TransactionType.FEE_MGMT]
    assert {t.raw_action for t in mgmt} == {"דמי ניהול מזומן בשח", "שונות מזומן בשח"}

    holdings = parse("spark_holdings.xlsx")
    assert holdings.holdings[0].security.name == make_synthetic.SPARK_FUND[2]  # reversed: kept
    assert not holdings.warnings


def test_kraken_details() -> None:
    exp, result = EXPECTED["kraken_ledgers.zip"], parse("kraken_ledgers.zip")
    assert sum(t.commission for t in result.transactions) == Decimal(exp["commission"])
    by_txid = {t.external_id: t for t in result.transactions}
    for txid, d in exp["value_dates"].items():
        assert by_txid[txid].value_date == as_date(d)  # UTC 22:30 is the next day in Israel
    buy = next(t for t in result.transactions if t.type is TransactionType.CRYPTO_BUY)
    assert buy.security is not None and buy.security.key == "BTC"  # XXBT normalized
    assert (buy.quantity, buy.amount_ccy, buy.commission) == (
        Decimal("0.0031250000"),
        Decimal("-303.00"),
        Decimal("3.00"),
    )
    assert buy.external_id == "LTX004" and buy.group_ref == "RBUY01"
    reward = next(t for t in result.transactions if t.type is TransactionType.STAKING_REWARD)
    assert reward.quantity == Decimal("0.0000012245")  # net of fee, 10 decimals
    internal = [t for t in result.transactions if t.type is TransactionType.INTERNAL_TRANSFER]
    assert len(internal) == 2 and sum(t.quantity or 0 for t in internal) == 0
    assert any(f"{exp['skipped_fee_rows']} FEE-credit" in w for w in result.warnings)


def test_excellence_foreign_cycle() -> None:
    exp, result = EXPECTED["excellence_foreign.xlsx"], parse("excellence_foreign.xlsx")
    sums: dict[str, Decimal] = defaultdict(Decimal)
    for t in result.transactions:
        sums[f"{t.type.value}/{t.currency}"] += t.amount_ccy
    assert dict(sums) == {k: Decimal(v) for k, v in exp["sums_by_type_and_currency"].items()}
    usd = sum(t.amount_ccy for t in result.transactions if t.currency == "USD")
    assert usd == Decimal(exp["usd_left_over"])
    buy = next(t for t in result.transactions if t.type is TransactionType.BUY)
    assert buy.security is not None and buy.security.currency == "USD"
    assert (buy.security.price_unit, buy.quantity) == (PriceUnit.MAJOR, Decimal(50))
    assert buy.amount_ils == buy.amount_ccy * Decimal("3.71")
    assert sum(1 for k in buy.raw if k.startswith("settlement") and k.endswith(".פעולה")) == 3
    assert sum(1 for k in buy.raw if k.startswith("commission") and k.endswith(".פעולה")) == 1
    assert buy.commission == Decimal("7.50")  # counted once, inside the buy
    assert not [t for t in result.transactions if t.type is TransactionType.FEE_OTHER]
    legs = [t for t in result.transactions if t.type is TransactionType.FX_CONVERSION]
    assert sum(t.amount_ils for t in legs if t.amount_ils is not None) == 0
    assert len({t.group_ref for t in legs}) == 1


def test_excellence_end_of_day() -> None:
    exp, result = EXPECTED["excellence_end_of_day.xlsx"], parse("excellence_end_of_day.xlsx")
    assert {c.currency: c.amount for c in result.cash} == {
        k: Decimal(v) for k, v in exp["cash"].items()
    }
    assert not any(c.display_only for c in result.cash)
    by_key = {h.security.key: h for h in result.holdings}
    shekel, foreign = by_key[make_synthetic.EXC_STOCK[0]], by_key[make_synthetic.SYNF[0]]
    assert (shekel.security.price_unit, shekel.value_ils) == (PriceUnit.AGOROT, Decimal("1248.00"))
    assert shekel.cost_basis_ils == Decimal(1200)
    assert (foreign.security.price_unit, foreign.security.currency) == (PriceUnit.MAJOR, None)
    assert (foreign.value_ils, foreign.value_ccy) == (None, Decimal("5050.00"))
    assert len(result.warnings) == 1


def test_excellence_switch_and_other_real_patterns() -> None:
    exp, result = EXPECTED["excellence_switch.xlsx"], parse("excellence_switch.xlsx")
    sums: dict[str, Decimal] = defaultdict(Decimal)
    for t in result.transactions:
        sums[f"{t.type.value}/{t.currency}"] += t.amount_ccy
    assert dict(sums) == {k: Decimal(v) for k, v in exp["sums_by_type_and_currency"].items()}
    for currency, left in exp["cash_left"].items():
        assert sum(t.amount_ccy for t in result.transactions if t.currency == currency) == Decimal(
            left
        )
    assert len(result.warnings) == exp["warnings"]
    assert any("without settlement rows" in w for w in result.warnings)
    assert any("tax-shield" in w for w in result.warnings)

    quantities: dict[str, Decimal] = defaultdict(Decimal)
    for t in result.transactions:
        if t.security and t.quantity is not None:
            quantities[t.security.key] += t.quantity
    synu, syne, syna = make_synthetic.SYNU[0], make_synthetic.SYNE[0], make_synthetic.SYNA[0]
    assert dict(quantities) == {synu: 0, syne: 0, syna: 25}
    currencies = {t.security.key: t.security.currency for t in result.transactions if t.security}
    assert currencies == {synu: "USD", syne: "EUR", syna: "USD"}

    switch = [t for t in result.transactions if t.value_date == make_synthetic.D_SWITCH]
    conversion = [t for t in switch if t.type is TransactionType.FX_CONVERSION]
    assert [(t.currency, t.amount_ccy) for t in conversion] == [
        ("EUR", Decimal("-644.00")),
        ("USD", Decimal("697.67")),
    ]
    assert sum(t.amount_ils for t in conversion if t.amount_ils is not None) == 0
    sells = [t for t in switch if t.type is TransactionType.SELL]

    def folded(t: ParsedTransaction, prefix: str) -> int:
        return sum(1 for k in t.raw if k.startswith(prefix) and k.endswith(".פעולה"))

    # The day's dollar rows (two legs, two cancelling pairs, two fees) go with its first dollar
    # trade, the SYNU sale; the euro rows with the SYNE sale; none with the SYNA buy.
    assert (folded(sells[1], "settlement"), folded(sells[1], "commission")) == (6, 2)
    assert (folded(sells[0], "settlement"), folded(sells[0], "commission")) == (3, 1)
    buy = next(t for t in switch if t.type is TransactionType.BUY)
    assert folded(buy, "settlement") == folded(buy, "commission") == 0
    assert [t.quantity for t in sells] == [Decimal(-5), Decimal(-14)]
    assert sells[0].amount_ils == Decimal("547.00") * Decimal("3.90")

    rate_one = [t for t in result.transactions if t.value_date == make_synthetic.D_RATE1]
    usd_bought = next(
        t for t in rate_one if t.type is TransactionType.FX_CONVERSION and t.currency == "USD"
    )
    assert (usd_bought.amount_ccy, usd_bought.amount_ils) == (Decimal("300.00"), Decimal("1080.00"))
    assert usd_bought.fx_rate == Decimal("3.6")
    debit = next(t for t in result.transactions if t.type is TransactionType.FEE_OTHER)
    assert (debit.currency, debit.amount_ccy, debit.amount_ils) == (
        "USD",
        Decimal("-1.50"),
        Decimal("-1.50") * Decimal("3.61"),
    )


def test_a_name_with_an_html_entity_is_read_as_its_character() -> None:
    """The report's cell says "R&amp;D" (#282); the raw row keeps it as it is."""
    result = parse("excellence_holdings.xlsx")
    held = next(h for h in result.holdings if h.security.key == make_synthetic.EXC_FOREIGN)
    assert held.security.name == "SYNTH R&D WORLD UCITS ETF LN"
    assert "SYNTH R&amp;D WORLD UCITS ETF LN" in held.raw.values()
    noted = [w.params["security_name"] for w in result.warnings if "security_name" in w.params]
    assert noted == ["SYNTH R&D WORLD UCITS ETF LN"]
