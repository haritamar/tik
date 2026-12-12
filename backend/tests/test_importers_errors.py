"""Each parser fails loudly on files that break its assumptions ("correct or loud")."""

from __future__ import annotations

import dataclasses
import io
import zipfile
from datetime import date
from decimal import Decimal as D

import pytest

from tik.db.enums import Institution, PriceUnit, SecurityKind, TransactionType
from tik.importers.base import ParsedTransaction, ParseError, ParseResult, ReportFile
from tik.importers.detect import UnrecognizedFormatError, detect, parse_file
from tik.importers.excellence import ExcellenceHoldings, ExcellenceTransactions
from tik.importers.kraken import KrakenLedgers
from tik.importers.otsar import (
    STATEMENT_SUMMARY_LABEL,
    OtsarHoldings,
    OtsarStatement,
    OtsarTransactions,
)
from tik.importers.spark import SparkHoldings, SparkTransactions
from tik.importers.workbook import Sheet

from .synthetic import make_synthetic as ms


def f(name: str, data: bytes | str) -> ReportFile:
    return ReportFile(name, data.encode() if isinstance(data, str) else data)


# --- detection ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("notes.txt", b"hello"),
        ("broken.xlsx", b"not a zip"),
        ("broken.xls", b"not an xls"),
        ("broken.zip", b"not a zip"),
        ("other.csv", b"a,b,c\n1,2,3\n"),
    ],
)
def test_unrecognized_formats(name: str, data: bytes) -> None:
    with pytest.raises(UnrecognizedFormatError):
        detect(f(name, data))


def test_kraken_csv_without_zip_is_detected() -> None:
    assert isinstance(detect(f("ledgers.csv", ms.kraken_csv())), KrakenLedgers)


# --- Otsar -------------------------------------------------------------------------------------


def otsar_tx(**changes: object) -> ReportFile:
    txs = [dataclasses.replace(ms.OTSAR_TXS[0], **changes)]  # type: ignore[arg-type]
    return f("o.xls", ms.otsar_transactions_xls(txs))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"not_executed": "חסר כיסוי"}, "not executed"),
        ({"custody": D("-6.00")}, "subset"),
    ],
)
def test_otsar_transaction_errors(changes: dict[str, object], message: str) -> None:
    with pytest.raises(ParseError, match=message):
        OtsarTransactions().parse(otsar_tx(**changes))


def test_otsar_unknown_currency() -> None:
    data = ms.otsar_transactions_xls(ms.OTSAR_TXS[:1], currency="דולר")
    with pytest.raises(ParseError, match="unknown currency"):
        OtsarTransactions().parse(f("o.xls", data))


def test_otsar_broken_net_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms.OtsarTx, "net", property(lambda self: self.gross + D(1)))
    with pytest.raises(ParseError, match="תמורה"):
        OtsarTransactions().parse(f("o.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS[:1])))


def test_otsar_wrong_title_is_not_detected() -> None:
    data = ms.otsar_transactions_xls(title="משהו אחר")
    assert OtsarTransactions().detect(f("o.xls", data)) == 0
    with pytest.raises(ParseError, match="sheet"):
        OtsarTransactions().parse(f("o.xlsx", ms.spark_holdings_xlsx()))


def test_otsar_holdings_unexpected_row_and_warning() -> None:
    rows = [("קבוצה לא מוכרת", "", "שורה", D(1), D(1), D(1)), *ms.OTSAR_HOLDINGS]
    with pytest.raises(ParseError, match="unexpected row without a security number"):
        OtsarHoldings().parse(f("h.xlsx", ms.otsar_holdings_xlsx(rows)))
    with pytest.raises(ParseError, match="sheet"):
        OtsarHoldings().parse(f("h.xlsx", ms.spark_holdings_xlsx()))


def stmt_row(
    changes: dict[int, object], base: list[object] | None = None
) -> list[tuple[str, str, str, D, D, str, D, D | None]]:
    """The statement's holdings with the first row's fields replaced (by tuple position)."""
    first = list(ms.OTSAR_STATEMENT[0])
    for i, v in changes.items():
        first[i] = v
    return [tuple(first), *ms.OTSAR_STATEMENT[1:]]  # type: ignore[list-item]


def test_otsar_statement_is_told_apart_from_the_other_otsar_reports() -> None:
    statement = f("s.xls", ms.otsar_statement_xls())
    transactions = f("t.xls", ms.otsar_transactions_xls())
    report = f("h.xlsx", ms.otsar_holdings_xlsx())
    assert detect(statement).version == "otsar-statement-1"
    assert detect(transactions).version == "otsar-tx-1"
    assert detect(report).version == "otsar-holdings-1"
    assert OtsarStatement().detect(transactions) == 0
    assert OtsarStatement().detect(report) == 0
    assert OtsarTransactions().detect(statement) == 0
    assert OtsarHoldings().detect(statement) == 0
    with pytest.raises(ParseError, match="title"):
        OtsarStatement().parse(transactions)


def test_otsar_statement_stray_row_fails() -> None:
    with pytest.raises(ParseError, match="without a security number"):
        OtsarStatement().parse(f("s.xls", ms.otsar_statement_xls(stray_row=True)))


def test_otsar_statement_total_must_match_the_holdings() -> None:
    with pytest.raises(ParseError, match="total != sum") as e:
        OtsarStatement().parse(f("s.xls", ms.otsar_statement_xls(total_shift=D(5))))
    assert e.value.gap is not None and e.value.gap.amount == D(-5)
    OtsarStatement().parse(f("s.xls", ms.otsar_statement_xls(total_shift=D("0.9"))))  # within 1


def test_otsar_statement_missing_total_fails() -> None:
    data = ms.otsar_statement_xls().replace(
        "שווי תיק".encode("utf-16-le"), "שווי חיק".encode("utf-16-le")
    )
    with pytest.raises(ParseError, match="total not found"):
        OtsarStatement().parse(f("s.xls", data))


def off_value(num: str, extra: D, factor: D = D(1)) -> object:
    original = ms._statement_value

    def patched(n: str, qty: D, price: D, currency: str) -> tuple[D, D]:
        ils, ccy = original(n, qty, price, currency)
        return (ils * factor + extra, ccy * factor + extra) if n == num else (ils, ccy)

    return patched


def test_otsar_statement_shekel_value_mismatch_fails_with_its_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ms, "_statement_value", off_value("1111111", D(100)))
    data = ms.otsar_statement_xls()
    with pytest.raises(ParseError, match="quantity \\* price / 100") as e:
        OtsarStatement().parse(f("s.xls", data))
    assert e.value.gap is not None and e.value.gap.amount == D(-100)


def test_otsar_statement_usd_row_fitting_neither_unit_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ms, "_statement_value", off_value("3333333", D(0), D(2)))
    data = ms.otsar_statement_xls()
    with pytest.raises(ParseError, match="per unit or per 100"):
        OtsarStatement().parse(f("s.xls", data))


def test_otsar_statement_other_text_in_the_cost_cell_fails() -> None:
    good = ms.otsar_statement_xls()
    data = good.replace("לא חושב".encode("utf-16-le"), "לא ידוע".encode("utf-16-le"))
    assert data != good
    with pytest.raises(ParseError, match="number"):
        OtsarStatement().parse(f("s.xls", data))


def test_otsar_statement_unknown_currency_fails() -> None:
    rows = stmt_row({5: "EUR"})
    with pytest.raises(ParseError, match="unknown currency 'EUR'"):
        OtsarStatement().parse(f("s.xls", ms.otsar_statement_xls(rows)))


# --- Excellence --------------------------------------------------------------------------------


def exc_tx(**changes: object) -> ReportFile:
    txs = [dataclasses.replace(ms.EXC_TXS[1], **changes)]  # type: ignore[arg-type]
    return f("e.xlsx", ms.excellence_transactions_xlsx(txs))


def test_excellence_foreign_row_outside_the_known_cycle_fails_loudly() -> None:
    # A shekel security priced in a foreign currency, with no settlement rows: not a known pattern.
    with pytest.raises(ParseError, match="outside a known pattern"):
        ExcellenceTransactions().parse(exc_tx(fx=D("3.7")))


def test_excellence_agorot_mismatch() -> None:
    with pytest.raises(ParseError, match="agorot"):
        ExcellenceTransactions().parse(exc_tx(total=D("15.00")))


def test_excellence_sell_and_withdrawal_signs() -> None:
    result = ExcellenceTransactions().parse(exc_tx(action="מכירה"))
    sell, withdrawal = result.transactions[0], dataclasses.replace(result.transactions[0])
    sell.type, withdrawal.type = TransactionType.SELL, TransactionType.CASH_WITHDRAWAL
    result.transactions = [sell, withdrawal]
    ExcellenceTransactions().finalize(result)
    assert (sell.quantity, sell.amount_ccy) == (D(-10), D(1493))  # 1500 - 7 commission
    assert withdrawal.amount_ccy == D(-1507)


def test_excellence_wrong_sheet() -> None:
    with pytest.raises(ParseError, match="sheet"):
        ExcellenceTransactions().parse(f("x.xlsx", ms.spark_holdings_xlsx()))
    with pytest.raises(ParseError, match="sheet"):
        ExcellenceHoldings().parse(f("x.xlsx", ms.spark_holdings_xlsx()))


# --- Spark -------------------------------------------------------------------------------------


def test_spark_order_must_be_newest_first() -> None:
    data = ms.spark_transactions_xlsx(newest_first=False)
    with pytest.raises(ParseError, match="newest-first"):
        SparkTransactions().parse(f("s.xlsx", data))


def test_spark_amount_must_match_agorot_price() -> None:
    bad = [dataclasses.replace(ms.SPARK_TXS[1], amount=D("-37.05"))]
    with pytest.raises(ParseError, match="agorot"):
        SparkTransactions().parse(f("s.xlsx", ms.spark_transactions_xlsx(bad)))


def test_spark_holdings_share_warning() -> None:
    result = SparkHoldings().parse(f("s.xlsx", ms.spark_holdings_xlsx(share=D(100))))
    assert any("100%" in w for w in result.warnings)


def test_spark_wrong_layout() -> None:
    other = f("x.xlsx", ms.excellence_holdings_xlsx())
    assert SparkTransactions().detect(other) == SparkHoldings().detect(other) == 0
    with pytest.raises(ParseError):
        SparkTransactions().parse(other)
    with pytest.raises(ParseError):
        SparkHoldings().parse(other)


# --- Kraken ------------------------------------------------------------------------------------


def kraken(rows: list[tuple[str, ...]]) -> ParseResult:
    return KrakenLedgers().parse(f("k.zip", ms.kraken_zip(rows)))


def row(**changes: str) -> tuple[str, ...]:
    keys = ["txid", "ref", "time", "type", "sub", "asset", "wallet", "amount", "fee", "bal"]
    base = dict(zip(keys, ms.KRAKEN_ROWS[0], strict=True))
    base.update(changes)
    return tuple(base[k] for k in keys)


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([row(type="spend", ref="R1")], "paired"),
        ([row(type="spend", ref="R1"), row(type="receive", ref="R1", asset="XXBT", amount="0")],
         "nothing received"),
        ([row(type="spend", ref="R1", asset="XETH"), row(type="receive", ref="R1", asset="XXBT")],
         "crypto-to-crypto"),
        ([row(type="earn", sub="autoallocation", asset="XXBT", amount="-1")],
         "autoallocation must"),
        ([row(type="earn", sub="autoallocation", asset="XXBT", amount="-1", ref="RA"),
          row(type="earn", sub="autoallocation", asset="XETH", amount="1", ref="RA")],
         "autoallocation must"),
        ([row(type="earn", sub="autoallocation", asset="XXBT", amount="-1", ref="RA", fee="0.1"),
          row(type="earn", sub="autoallocation", asset="XXBT", amount="1", ref="RA")],
         "autoallocation must"),
        ([row(ref=" ")], "blank refid"),
        ([row(amount="abc")], "bad amount"),
        ([row(time="yesterday")], "bad time"),
    ],
)  # fmt: skip
def test_kraken_errors(rows: list[tuple[str, ...]], message: str) -> None:
    with pytest.raises(ParseError, match=message):
        kraken(rows)


def test_kraken_unseen_types_stay_unknown_and_period_falls_back() -> None:
    rows = [row(type="withdrawal", asset="XXBT", amount="-0.1", fee="0.0001")]
    data = ms.kraken_zip(rows, member="ledgers.csv")
    result = parse_file(f("k.zip", data), [])
    t = result.transactions[0]
    assert (t.type, t.quantity, t.amount_ccy) == (TransactionType.UNKNOWN, D("-0.1001"), 0)
    assert result.period_from is None and result.as_of == date(2025, 1, 3)


def test_kraken_missing_member() -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("readme.txt", "no csv")
    with pytest.raises(ParseError, match="not found"):
        KrakenLedgers().parse(f("k.zip", out.getvalue()))


# --- mapping -----------------------------------------------------------------------------------


def test_classify_prefers_priority_then_specificity() -> None:
    from tik.db.enums import MappingCondition
    from tik.importers.mapping import MappingRule, classify_row

    row_ = ParsedTransaction(
        file_row_index=1, value_date=date(2025, 1, 1), raw_action="x", currency="ILS",
        amount_ccy=D(-1), raw={}, raw_description="דמי ניהול ינואר",
    )  # fmt: skip
    generic = MappingRule(Institution.SPARK, "x", TransactionType.FEE_OTHER)
    specific = MappingRule(Institution.SPARK, "x", TransactionType.FEE_MGMT,
                           description_regex="דמי ניהול")  # fmt: skip
    negative = MappingRule(Institution.SPARK, "x", TransactionType.CASH_WITHDRAWAL,
                           MappingCondition.AMOUNT_NEGATIVE, priority=5)  # fmt: skip
    other_inst = MappingRule(Institution.OTSAR, "x", TransactionType.BUY, priority=9)
    assert classify_row([generic, specific], Institution.SPARK, row_) is TransactionType.FEE_MGMT
    assert classify_row([generic, specific, negative, other_inst], Institution.SPARK, row_) is (
        TransactionType.CASH_WITHDRAWAL
    )
    assert classify_row([other_inst], Institution.SPARK, row_) is TransactionType.UNKNOWN


def test_kraken_fee_in_another_currency_fails() -> None:
    csv_text = ms.kraken_csv([ms.KRAKEN_ROWS[0]]).replace(",USD.HOLD\n", ",ZUSD\n")
    with pytest.raises(ParseError, match="fee charged in ZUSD"):
        KrakenLedgers().parse(f("k.csv", csv_text))


def test_kraken_explicit_offset_is_respected() -> None:
    result = kraken([row(time="2025-03-31T23:30:00+02:00")])
    assert result.transactions[0].value_date == date(2025, 4, 1)  # 21:30 UTC = 00:30 Israel


def test_excellence_type_rules() -> None:
    parser = ExcellenceTransactions()
    result = parser.parse(exc_tx(action="מכירה"))
    refund = result.transactions[0]
    refund.type, refund.tax_il = TransactionType.TAX_REFUND, D(5)
    parser.finalize(result)
    assert refund.amount_ccy == D(1500)  # a refund is not reduced by tax
    assert result.amounts_unsigned is False

    result = parser.parse(exc_tx(action="מכירה"))
    result.transactions[0].type = TransactionType.SECURITY_TRANSFER_OUT
    with pytest.raises(ParseError, match="no amount rule"):
        parser.finalize(result)


def test_excellence_rejects_negative_amounts_and_bad_holdings() -> None:
    with pytest.raises(ParseError, match="negative amount"):
        ExcellenceTransactions().parse(exc_tx(total=D("-1500.00")))
    original = ms.EXC_HOLDINGS[0]
    ms.EXC_HOLDINGS[0] = (*original[:4], D("999.00"), D("999.00"), original[6])
    try:
        with pytest.raises(ParseError, match="agorot"):
            ExcellenceHoldings().parse(f("h.xlsx", ms.excellence_holdings_xlsx()))
    finally:
        ms.EXC_HOLDINGS[0] = original


def test_otsar_trade_price_must_match_gross() -> None:
    from tik.importers.mapping import MappingRule

    buy = MappingRule(Institution.OTSAR, "קניה בבורסה", TransactionType.BUY)
    with pytest.raises(ParseError, match="price unit"):
        parse_file(otsar_tx(price=D(15)), [buy])  # quoted in shekels, not agorot


def test_otsar_dividend_row_reaches_mapping() -> None:
    """A dividend row (positive gross, a holding quantity) must parse and arrive as UNKNOWN,
    so the import flow can ask for its type, instead of failing the trade price check."""
    dividend = ms.OtsarTx(date(2025, 3, 10), "דיבידנד", ms.ETF, D(60), D("0.5"), D("30.00"),
                          tax_il=D("-7.50"))  # fmt: skip
    data = ms.otsar_transactions_xls([dividend])
    result = parse_file(f("o.xls", data), [])
    (row_,) = result.transactions
    assert row_.type is TransactionType.UNKNOWN
    assert (row_.amount_ccy, row_.tax_il) == (D("22.50"), D("7.50"))


def test_amount_conditions_need_signed_amounts() -> None:
    from tik.db.enums import MappingCondition
    from tik.importers.mapping import MappingRule, classify

    rule = MappingRule(Institution.EXCELLENCE, "העברה", TransactionType.CASH_WITHDRAWAL,
                       MappingCondition.AMOUNT_POSITIVE)  # fmt: skip
    result = ExcellenceTransactions().parse(f("e.xlsx", ms.excellence_transactions_xlsx()))
    classify(result, [rule])
    assert all(t.type is TransactionType.UNKNOWN for t in result.transactions)


def test_income_rows_carry_no_quantity() -> None:
    from tik.db.enums import MappingCondition
    from tik.importers.mapping import MappingRule

    rule = MappingRule(Institution.OTSAR, "קניה בבורסה", TransactionType.DIVIDEND,
                       MappingCondition.ANY)  # fmt: skip
    result = parse_file(otsar_tx(), [rule])
    assert result.transactions[0].type is TransactionType.DIVIDEND
    assert result.transactions[0].quantity is None


def test_detect_with_no_parsers() -> None:
    with pytest.raises(UnrecognizedFormatError):
        detect(f("o.xls", ms.otsar_transactions_xls()), [])


def test_kraken_derived_price_fits_the_money_type() -> None:
    """300 / 0.0031 doesn't terminate: the derived price is rounded to 12 places."""
    rows = [
        row(type="spend", ref="R1", amount="-300.00", fee="0"),
        row(type="receive", ref="R1", asset="XXBT", amount="0.0031", fee="0"),
    ]
    (buy,) = kraken(rows).transactions
    assert buy.price is not None and -buy.price.as_tuple().exponent <= 12  # type: ignore[operator]
    assert (buy.quantity, buy.amount_ccy) == (D("0.0031"), D("-300.00"))  # exact


def foreign(changes: dict[int, dict[str, object]], drop: tuple[int, ...] = ()) -> ReportFile:
    txs = [dataclasses.replace(t, **changes.get(i, {})) for i, t in enumerate(ms.EXC_FOREIGN_TXS)  # type: ignore[arg-type]
           if i not in drop]  # fmt: skip
    return f("e.xlsx", ms.excellence_transactions_xlsx(txs))


@pytest.mark.parametrize(
    ("changes", "drop", "message"),
    [
        ({5: {"quantity": D("-4999.00")}}, (), "liability rows don't cancel"),
        ({3: {"quantity": D("4990.00")}}, (), "don't match the trades' totals"),
        ({6: {"price": D("80.00")}}, (), "quantity \\* price != total"),
        ({1: {"quantity": D("-5050.00")}}, (), "negative currency amount"),
    ],
)
def test_excellence_foreign_cycle_errors(
    changes: dict[int, dict[str, object]], drop: tuple[int, ...], message: str
) -> None:
    with pytest.raises(ParseError, match=message):
        ExcellenceTransactions().parse(foreign(changes, drop))


def test_excellence_fee_without_a_purchase_has_no_currency() -> None:
    fee_alone = [ms.EXC_FOREIGN_TXS[2]]
    with pytest.raises(ParseError, match="can't tell the currency"):
        ExcellenceTransactions().parse(f("e.xlsx", ms.excellence_transactions_xlsx(fee_alone)))


def test_excellence_withdrawal_on_another_day_stays_unknown() -> None:
    """A dollar "משיכה" that doesn't settle a purchase may be a real withdrawal: never absorbed."""
    from tik.db.seed import SEED_MAPPINGS
    from tik.importers.mapping import MappingRule

    rules = [MappingRule(m.institution, m.raw_action, m.normalized_type, m.condition,
                         m.description_regex) for m in SEED_MAPPINGS]  # fmt: skip
    late = dataclasses.replace(ms.EXC_FOREIGN_TXS[3], day=date(2025, 7, 20))
    result = parse_file(f("e.xlsx", ms.excellence_transactions_xlsx([*ms.EXC_FOREIGN_TXS, late])),
                        rules)  # fmt: skip
    withdrawal = [t for t in result.transactions if t.value_date == date(2025, 7, 20)]
    assert [(t.raw_action, t.type, t.currency) for t in withdrawal] == [
        ("משיכה", TransactionType.UNKNOWN, "USD")
    ]


def test_excellence_fee_must_equal_the_commission() -> None:
    with pytest.raises(ParseError, match="fee rows don't equal the commissions"):
        ExcellenceTransactions().parse(foreign({2: {"quantity": D("9.00"), "total": D("9.00")}}))


def test_excellence_currency_purchase_total_must_be_its_amount() -> None:
    with pytest.raises(ParseError, match="total isn't its amount"):
        ExcellenceTransactions().parse(foreign({1: {"total": D("5051.00")}}))


def eod(lines: list[tuple[str, str, D, D, D, D]]) -> ReportFile:
    return f("eod.xlsx", ms.excellence_end_of_day_xlsx(lines))


@pytest.mark.parametrize(
    ("line", "message"),
    [
        (("שורה לא מוכרת", "-", D(5), D(1), D(1), D(5)), "without a security number"),
        ((ms.EXC_STOCK[1], ms.EXC_STOCK[0], D(8), D(1), D(15600), D("999.00")), "neither"),
        ((ms.EXC_STOCK[1], ms.EXC_STOCK[0], D(8), D(1), None, D("1248.00")), "no price"),
    ],
)
def test_excellence_end_of_day_errors(line: tuple[object, ...], message: str) -> None:
    from tik.importers.excellence import ExcellenceEndOfDay

    with pytest.raises(ParseError, match=message):
        ExcellenceEndOfDay().parse(eod([line]))  # type: ignore[list-item]
    assert ExcellenceEndOfDay().detect(f("x.xlsx", ms.spark_holdings_xlsx())) == 0
    with pytest.raises(ParseError, match="sheet"):
        ExcellenceEndOfDay().parse(f("x.xlsx", ms.spark_holdings_xlsx()))


def test_excellence_end_of_day_cash_sweep_line_is_cash() -> None:
    from tik.importers.excellence import ExcellenceEndOfDay

    sweep = ("פחק בבנק", "9999905", D(300), D(1), D(1), D("300.00"))
    result = ExcellenceEndOfDay().parse(eod([sweep]))
    assert [(c.currency, c.amount) for c in result.cash] == [("ILS", D("300.00"))]


def test_excellence_end_of_day_classification_edges() -> None:
    from tik.importers.excellence import ExcellenceEndOfDay

    lines = [
        ("יתרת מזומן שקלי", "-", D(100), D(1), D(0), D(100)),
        ("פחק בבנק", "9999905", D(50), D(1), D(1), D("50.00")),  # a second ILS cash line
        ("קרן כספית דולר", "5550001", D(10), D(1), D(1), D(10)),  # "$"-ish name, price 1: a fund
        ("TINY FOREIGN", "5550002", D("0.5"), D(1), D(1), D("0.5")),  # tiny: still major units
        ("דולר ארהב", "77777", D(-20), D(1), D("3.7"), D(-20)),  # negative USD cash is allowed
    ]
    result = ExcellenceEndOfDay().parse(eod(lines))  # type: ignore[arg-type]
    assert [(c.currency, c.amount) for c in result.cash] == [("ILS", D(150)), ("USD", D(-20))]
    by_key = {h.security.key: h for h in result.holdings}
    assert set(by_key) == {"5550001", "5550002"}
    assert all(h.security.price_unit.value == "major" for h in by_key.values())
    with pytest.raises(ParseError, match="appears twice"):
        ExcellenceEndOfDay().parse(eod([lines[2], lines[2]]))  # type: ignore[list-item]
    with pytest.raises(ParseError, match="unknown currency"):
        ExcellenceEndOfDay().parse(eod([("אירו כלשהו", "88", D(5), D(1), D(2), D(5))]))


def test_excellence_trade_without_settlement_rows_takes_its_cash_with_a_warning() -> None:
    result = ExcellenceTransactions().parse(foreign({}, drop=(2, 3, 4, 5)))
    buy = result.transactions[-1]
    # No dollar instrument names the fund, so the nearest day's dollar rate (3.70 vs 3.71) decides.
    assert buy.security is not None and buy.currency == buy.security.currency == "USD"
    assert result.warnings == [
        f"row {buy.file_row_index}: foreign trade on 2025-07-06 without settlement rows; its cash "
        "comes from the currency balance"
    ]
    assert not [t for t in result.transactions if (t.group_ref or "").startswith("fx-auto-")]


def switch(changes: dict[int, dict[str, object]], add: tuple[ms.ExcTx, ...] = ()) -> ReportFile:
    txs = [dataclasses.replace(t, **changes.get(i, {})) for i, t in enumerate(ms.EXC_SWITCH_TXS)]  # type: ignore[arg-type]
    return f("e.xlsx", ms.excellence_transactions_xlsx([*txs, *add]))


def _conversion_index(action: str) -> int:
    return next(i for i, t in enumerate(ms.EXC_SWITCH_TXS) if t.action == action)


@pytest.mark.parametrize(
    ("changes", "add", "message"),
    [
        # A euro leg on a day with only a dollar trade.
        ({}, (ms._ccy(ms.D_RATE1, "משיכה", ("7777780", "יורוSYNE G"), D("5.00"), D("3.90")),),
         "in EUR without a trade"),
        ({_conversion_index("הפ/המר"): {"action": "מש/המר"}}, (), "one row out and one in"),
        ({_conversion_index("הפ/המר"): {"total_ils": D("2600.00")}}, (),
         "differ in shekels"),
        # The incoming side priced at the euro rate: both sides in one currency.
        ({_conversion_index("הפ/המר"): {"price": D("3.90"), "fx": D("3.90")}}, (),
         "within one currency"),
        # Debit interest whose rate is as far from the dollar's as from the euro's.
        ({next(i for i, t in enumerate(ms.EXC_SWITCH_TXS) if t.action == "מש/ריב"):
          {"price": D("3.75"), "fx": D("3.75")}}, (), "can't tell the currency"),
    ],
)  # fmt: skip
def test_excellence_switch_errors(
    changes: dict[int, dict[str, object]], add: tuple[ms.ExcTx, ...], message: str
) -> None:
    with pytest.raises(ParseError, match=message):
        ExcellenceTransactions().parse(switch(changes, add))


def test_excellence_negative_rows_only_where_they_occur() -> None:
    """Only interest reversals and cancelling pairs may be negative."""
    interest = dataclasses.replace(ms.EXC_TXS[2], total=D("-12.50"), tax_il=D("-3.13"))
    result = ExcellenceTransactions().parse(
        f("e.xlsx", ms.excellence_transactions_xlsx([interest]))
    )
    result.transactions[0].type = TransactionType.INTEREST
    ExcellenceTransactions().finalize(result)
    assert result.transactions[0].amount_ccy == D("-9.37")


def test_spark_patterns_from_real_exports() -> None:
    """A management fee booked as an outgoing transfer, interest on the cash sweep, units bought
    under a promotion, and a promotion credited and taken back."""
    from tik.db.seed import SEED_MAPPINGS
    from tik.importers.mapping import MappingRule

    rules = [MappingRule(m.institution, m.raw_action, m.normalized_type, m.condition,
                         m.description_regex) for m in SEED_MAPPINGS]  # fmt: skip
    day = date(2025, 5, 1)
    txs = [
        ms.SparkTx(day, "העברה מזומן בשח", "ישראל ישראלי", D("1000.00")),
        ms.SparkTx(day, "העברה מזומן בשח", "דמי ניהול לחודש 04.2025", D("-9.00")),
        ms.SparkTx(day, "ריבית בניע", 'פח"ק בבנק', D("1.20"), D(3), D(40), security="9999905"),
        ms.SparkTx(day, "הטבה", ms.SPARK_FUND[1], D("-123.40"), D(1), D(12340)),
        ms.SparkTx(day, "שונות מזומן בשח", "מבצע סמארט", D("50.00")),
        ms.SparkTx(day, "שונות מזומן בשח", "מבצע סמארט", D("-50.00")),
        ms.SparkTx(day, "העברה מזומן בשח", "ישראל ישראלי", D("-100.00")),
    ]
    result = parse_file(f("s.xlsx", ms.spark_transactions_xlsx(txs)), rules)
    got = [(t.type, t.amount_ccy, t.security is not None) for t in result.transactions]
    assert sorted(got, key=str) == sorted([
        (TransactionType.CASH_DEPOSIT, D("1000.00"), False),
        (TransactionType.FEE_MGMT, D("-9.00"), False),  # not a withdrawal
        (TransactionType.INTEREST, D("1.20"), False),  # the sweep is cash, not a holding
        (TransactionType.BUY, D("-123.40"), True),
        (TransactionType.FEE_OTHER, D("50.00"), False),
        (TransactionType.FEE_OTHER, D("-50.00"), False),
        (TransactionType.CASH_WITHDRAWAL, D("-100.00"), False),
    ], key=str)  # fmt: skip


@pytest.mark.parametrize(
    ("action", "name", "quantity", "price", "total"),
    [
        ("הפקדה", "קרן כספית דולרית", D(100), D(10000), D("10000.00")),  # units moved in
        ("קניה", "יורוקום", D(10), D(15000), D("1500.00")),
    ],
)
def test_excellence_currency_word_in_a_shekel_security_name_is_not_cash(
    action: str, name: str, quantity: D, price: D, total: D
) -> None:
    row = ms.ExcTx(date(2025, 4, 3), action, ("5555555", name), quantity, price, total)
    result = ExcellenceTransactions().parse(f("e.xlsx", ms.excellence_transactions_xlsx([row])))
    (t,) = result.transactions
    assert t.currency == "ILS" and t.security is not None and t.security.key == "5555555"


def test_excellence_negative_only_on_cancelling_currency_instruments() -> None:
    odd = ms.ExcTx(date(2025, 4, 3), "הפקדה", ("5555555", "קרן תק.ישראל"), D(1), D(100),
                   D("-1.00"))  # fmt: skip
    with pytest.raises(ParseError, match="negative amount"):
        ExcellenceTransactions().parse(f("e.xlsx", ms.excellence_transactions_xlsx([odd])))


def test_excellence_trade_symbol_must_agree_with_the_rates() -> None:
    """A trade whose symbol names a dollar instrument but whose rate is clearly the euro's."""
    txs = [t for t in ms.EXC_SWITCH_TXS if t.day != ms.D_LEGLESS]
    euro_priced = ms._trade(date(2025, 5, 25), "ק/חול", ms.SYNU, D(1), D("10.00"), D(0),
                            ms.EUR_R2)  # fmt: skip
    result = ExcellenceTransactions().parse(
        f("e.xlsx", ms.excellence_transactions_xlsx([*txs, euro_priced]))
    )
    late = [t for t in result.transactions if t.value_date == date(2025, 5, 25)]
    trade = next(t for t in late if t.security is not None)
    assert trade.currency == "EUR"


def test_excellence_tax_shield_rows_that_dont_net_to_zero_are_flagged() -> None:
    half = [t for t in ms.EXC_SWITCH_TXS if not (t.action == "משיכה" and "מס" in t.security[1])]
    result = ExcellenceTransactions().parse(f("e.xlsx", ms.excellence_transactions_xlsx(half)))
    assert "the tax-shield rows don't net to zero in this file" in result.warnings


def test_excellence_conversion_leg_mapped_to_another_type_fails() -> None:
    result = ExcellenceTransactions().parse(f("e.xlsx", ms.excellence_transactions_xlsx(
        ms.EXC_FOREIGN_TXS)))  # fmt: skip
    leg = next(t for t in result.transactions if t.group_ref)
    leg.type = TransactionType.CASH_WITHDRAWAL
    with pytest.raises(ParseError, match="can only be FX_CONVERSION"):
        ExcellenceTransactions().finalize(result)


def test_spark_cash_sweep_in_holdings_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    from tik.importers.spark import SparkHoldings

    monkeypatch.setattr(ms, "SPARK_HOLDING", ("9999905", *ms.SPARK_HOLDING[1:]))
    with pytest.raises(ParseError, match="cash sweep"):
        SparkHoldings().parse(f("h.xlsx", ms.spark_holdings_xlsx()))


def test_excellence_sale_without_settlement_rows_keeps_its_currency() -> None:
    sale = {6: {"action": "מ/חול"}}
    result = ExcellenceTransactions().parse(foreign(sale, drop=(2, 3, 4, 5)))
    (warning,) = result.warnings
    assert warning.endswith("without settlement rows; its cash comes from the currency balance")


def test_a_files_own_date() -> None:
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Jerusalem")
    late = datetime(2026, 11, 6, 22, 30, tzinfo=UTC)  # already the 7th in Israel
    workbook = ReportFile("w.xlsx", ms.spark_holdings_xlsx(), late)
    assert workbook.own_date(tz) == date(2025, 7, 1)  # the workbook's own creation time wins
    legacy = ReportFile("o.xls", ms.otsar_transactions_xls(), late)  # not a zip: time on disk
    assert legacy.own_date(tz) == date(2026, 11, 7)
    assert ReportFile("o.xls", ms.otsar_transactions_xls()).own_date(tz) is None


def test_otsar_statement_total_label_without_a_number_fails() -> None:
    sheet = Sheet("Activities", [[STATEMENT_SUMMARY_LABEL, None, ""]])
    with pytest.raises(ParseError, match="total not found"):
        OtsarStatement._portfolio_total(sheet)


def test_otsar_statement_usd_row_without_its_currency_value_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = ms._statement_value

    def patched(n: str, qty: D, price: D, currency: str) -> tuple[D, D | None]:
        ils, ccy = original(n, qty, price, currency)
        return (ils, None) if n == "3333333" else (ils, ccy)

    monkeypatch.setattr(ms, "_statement_value", patched)
    with pytest.raises(ParseError, match="no value in the security's currency"):
        OtsarStatement().parse(f("s.xls", ms.otsar_statement_xls()))


OTSAR_FOREIGN: list[ms.OtsarForeignHolding] = [
    ("ניע זרים", ms.USD_STOCK[0], ms.USD_STOCK[1], D(8), D("125.5"), D(100), False),
    ("ניע זרים", ms.USD_BOND[0], ms.USD_BOND[1], D(2000), D("98.25"), D(95), True),
]


def test_otsar_holdings_reads_usd_prices_per_unit_or_per_100() -> None:
    """Like the monthly statement (old#289): a dollar price is per unit or per 100 units (bonds),
    whichever reproduces the row's value, and is stored per unit."""
    result = OtsarHoldings().parse(f("h.xlsx", ms.otsar_holdings_xlsx(foreign=OTSAR_FOREIGN)))
    rows = {h.security.key: h for h in result.holdings}
    stock, bond = rows[ms.USD_STOCK[0]], rows[ms.USD_BOND[0]]
    assert (stock.price, stock.value_ccy, stock.value_ils, stock.cost_basis_ils) == (
        D("125.5"), D(1004), D(3514), None
    )  # fmt: skip
    assert (stock.security.currency, stock.security.price_unit) == ("USD", PriceUnit.MAJOR)
    assert "quoted_per_100" not in stock.raw
    assert (bond.price, bond.value_ccy, bond.value_ils) == (D("0.9825"), D(1965), D("6877.5"))
    assert bond.quantity * bond.price == bond.value_ccy  # type: ignore[operator]
    assert bond.raw["quoted_per_100"] == "true"
    assert rows[ms.ETF[0]].price == D(1600)  # shekel rows unchanged (agorot)


def test_otsar_holdings_usd_row_without_units_keeps_no_price() -> None:
    """Zero units fit both readings, so a bond's per-100 price must not pass as per unit."""
    group, num, name, _, price, cost, per_100 = OTSAR_FOREIGN[1]
    file = ms.otsar_holdings_xlsx(foreign=[(group, num, name, D(0), price, cost, per_100)])
    row = next(h for h in OtsarHoldings().parse(f("h.xlsx", file)).holdings if not h.quantity)
    assert (row.security.key, row.price, row.value_ccy) == (num, None, D(0))
    assert "quoted_per_100" not in row.raw


def test_otsar_holdings_usd_row_without_its_currency_value_fails() -> None:
    file = ms.otsar_holdings_xlsx(foreign=OTSAR_FOREIGN[:1], foreign_value_missing=True)
    with pytest.raises(ParseError, match="no value in the security's currency"):
        OtsarHoldings().parse(f("h.xlsx", file))


def test_otsar_holdings_usd_price_that_fits_neither_reading_fails() -> None:
    file = ms.otsar_holdings_xlsx(foreign=OTSAR_FOREIGN[:1], foreign_shift=D(30))
    with pytest.raises(ParseError, match=r"per unit or per 100\) != value") as e:
        OtsarHoldings().parse(f("h.xlsx", file))
    assert e.value.gap is not None and e.value.gap.currency == "USD"
    with pytest.raises(ParseError, match="unknown currency"):  # an unseen label still fails
        OtsarHoldings().parse(
            f("h.xlsx", ms.otsar_holdings_xlsx(foreign=OTSAR_FOREIGN, foreign_label="€"))
        )


def test_otsar_holdings_wider_mix() -> None:
    """The layout of an account with bonds, index trackers and foreign securities (old#564): bond
    and tracker groups under the Israeli and foreign headers (`אג״ח` with gershayim), blank
    spacer rows, `$` for dollars, and a foreign bond quoted per 100 units, with its ISIN."""
    result = OtsarHoldings().parse(f("h.xlsx", ms.otsar_holdings_xlsx(wide=True)))
    rows = {h.security.key: h for h in result.holdings}
    assert list(rows) == [ms.ETF[0], ms.MMF[0], ms.IL_BOND[0], ms.IL_TRACKER[0],
                          ms.USD_BOND[0], ms.USD_ETF[0]]  # fmt: skip
    il_bond, tracker = rows[ms.IL_BOND[0]], rows[ms.IL_TRACKER[0]]
    usd_bond, usd_etf = rows[ms.USD_BOND[0]], rows[ms.USD_ETF[0]]
    # The rows under a bond header are bonds; the rest are left to the catalogs.
    assert [h.security.kind for h in rows.values()] == [None, None, SecurityKind.BOND, None,
                                                        SecurityKind.BOND, None]  # fmt: skip
    assert (il_bond.price, il_bond.value_ils, il_bond.security.currency) == (
        D("101.5"), D(10150), "ILS"
    )  # fmt: skip
    assert il_bond.security.price_unit is PriceUnit.AGOROT and "quoted_per_100" not in il_bond.raw
    assert (tracker.price, tracker.value_ils) == (D(4000), D(1000))
    assert (usd_bond.security.currency, usd_bond.security.price_unit) == ("USD", PriceUnit.MAJOR)
    assert (usd_bond.price, usd_bond.value_ccy, usd_bond.value_ils) == (
        D("0.975"), D(2925), D("10237.5")
    )  # fmt: skip
    assert usd_bond.raw["quoted_per_100"] == "true"
    assert (usd_bond.security.symbol, usd_bond.security.isin) == ("SYNB 4.250", "XS0000000001")
    assert (usd_etf.price, usd_etf.value_ccy, usd_etf.security.currency) == (
        D("450.25"), D(5403), "USD"
    )  # fmt: skip
    assert "quoted_per_100" not in usd_etf.raw
    assert (usd_etf.security.symbol, usd_etf.security.isin) == ("SYNX", None)
    assert usd_bond.cost_basis_ils is None and il_bond.cost_basis_ils == D(10150)
    assert not result.warnings


def test_otsar_holdings_bond_group_ends_at_its_total() -> None:
    """A row after a bond group's total, under a group header the parser knows, is not a bond;
    and a row with no header since the last total isn't one either."""
    rows = [('אג"ח', ms.IL_BOND[0], ms.IL_BOND[1], D(100), D(100), D(100)), *ms.OTSAR_HOLDINGS]
    result = OtsarHoldings().parse(f("h.xlsx", ms.otsar_holdings_xlsx(rows)))
    kinds = {h.security.key: h.security.kind for h in result.holdings}
    assert kinds == {ms.IL_BOND[0]: SecurityKind.BOND, ms.ETF[0]: None, ms.MMF[0]: None}
    file = ms.otsar_holdings_xlsx(foreign=[("", *OTSAR_FOREIGN[1][1:])], wide=True)
    bond = next(h for h in OtsarHoldings().parse(f("h.xlsx", file)).holdings
                if h.security.key == ms.USD_BOND[0])  # fmt: skip
    assert bond.security.kind is None  # no bond header above it: never guessed from the price
