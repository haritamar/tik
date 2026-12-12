"""Otsar transactions: USD rows and the actions a later export has (issue old#284), on the
extended synthetic file and on small variations of it, against hand-computed values."""

from __future__ import annotations

import dataclasses
from datetime import date
from decimal import Decimal as D

import pytest

from tik.db.enums import PriceUnit, TransactionType
from tik.db.seed import SEED_MAPPINGS
from tik.importers.base import ParsedTransaction, ParseError, ParseResult, ReportFile
from tik.importers.detect import parse_file
from tik.importers.mapping import MappingRule

from .synthetic import make_synthetic as ms

T = TransactionType
RULES = [
    MappingRule(m.institution, m.raw_action, m.normalized_type, m.condition, m.description_regex)
    for m in SEED_MAPPINGS
]
EXTRA = ms.OTSAR_TXS_EXTRA


def parse(txs: list[ms.OtsarTx]) -> ParseResult:
    return parse_file(ReportFile("o.xls", ms.otsar_transactions_xls(txs)), RULES)


def one(result: ParseResult, security: str, type_: TransactionType) -> list[ParsedTransaction]:
    return [
        t
        for t in result.transactions
        if t.type is type_ and t.security is not None and t.security.key == security
    ]


def row(action: str, **changes: object) -> ms.OtsarTx:
    """The first extra row with that action, with fields replaced."""
    base = next(t for t in EXTRA if t.action == action)
    return dataclasses.replace(base, **changes)  # type: ignore[arg-type]


def test_extended_file_reads_every_new_action() -> None:
    result = parse(ms.OTSAR_TXS_EXTENDED)
    assert len(result.transactions) == 26
    assert not [t for t in result.transactions if t.type is T.UNKNOWN]
    # Dropped: both pending pairs and both rows each of the cancelled exchange and its cancel.
    kept = {t.raw_action for t in result.transactions}
    assert not {a for a in kept if "-המ" in a or a.startswith("פקיעה") or a.startswith("בטול")}
    by_type = {
        t: [x for x in result.transactions if x.type is t]
        for t in (T.DIVIDEND, T.INTEREST, T.TAX_REFUND, T.INTERNAL_TRANSFER)
    }
    # A dividend: amount in dollars after the tax withheld, no units, the tax in its column.
    (dividend,) = by_type[T.DIVIDEND]
    assert (dividend.currency, dividend.amount_ccy, dividend.amount_ils) == ("USD", D(9), None)
    assert (dividend.quantity, dividend.tax_foreign) == (None, D(3))
    assert dividend.security is not None and dividend.security.price_unit is PriceUnit.MAJOR
    assert sorted((t.currency, t.amount_ccy) for t in by_type[T.INTEREST]) == [
        ("ILS", D("6.10")),
        ("USD", D("4.20")),
    ]
    # The refund of foreign tax, the one of amount 0, and the correction by its sign.
    assert sorted(t.amount_ccy for t in by_type[T.TAX_REFUND]) == [D(0), D("0.75"), D("1.50")]
    # The exchange: the giver pays only fees (commission 2 + custody 1); the receiver nothing.
    giver, receiver = sorted(by_type[T.INTERNAL_TRANSFER], key=lambda t: t.quantity or D(0))
    assert (giver.quantity, giver.amount_ccy) == (D(-100), D(-3))
    assert (giver.commission, giver.custody_fee) == (D(2), D(1))
    assert (receiver.quantity, receiver.amount_ccy) == (D(10), D(0))
    assert giver.security is not None and receiver.security is not None
    assert (giver.security.key, receiver.security.key) == (ms.EX_A[0], ms.EX_B[0])


def test_sales_and_redemptions() -> None:
    result = parse(ms.OTSAR_TXS_EXTENDED)
    (usd_sale,) = one(result, ms.USD_STOCK[0], T.SELL)
    assert (usd_sale.quantity, usd_sale.price, usd_sale.amount_ccy) == (D(-8), D(110), D("878.50"))
    assert (usd_sale.commission, usd_sale.currency) == (D("1.50"), "USD")
    # Shekel redemptions and sales keep the agorot rule.
    sells = sorted(one(result, ms.IL_BOND[0], T.SELL), key=lambda t: t.value_date)
    assert [(t.quantity, t.price, t.price_unit) for t in sells] == [
        (D(-400), D(1010), PriceUnit.AGOROT),
        (D(-600), D(1020), PriceUnit.AGOROT),
    ]
    assert [t.raw_action for t in sells] == ["מכירה מחוץ לבורסה", "פידיון"]


def test_usd_price_per_unit_and_per_100() -> None:
    result = parse(ms.OTSAR_TXS_EXTENDED)
    (stock,) = one(result, ms.USD_STOCK[0], T.BUY)
    assert (stock.price, stock.amount_ccy, "quoted_per_100" in stock.raw) == (
        D(100),
        D(-800),
        False,
    )
    (bond,) = one(result, ms.USD_BOND[0], T.BUY)
    # 1000 units quoted 98.25 per 100: 982.50 dollars, stored per unit.
    assert (bond.price, bond.amount_ccy, bond.price_unit) == (
        D("0.9825"),
        D("-982.50"),
        PriceUnit.MAJOR,
    )
    assert bond.raw["quoted_per_100"] == "true"
    (redemption,) = one(result, ms.USD_BOND[0], T.SELL)
    assert (redemption.price, redemption.amount_ccy, redemption.raw_action) == (
        D(1),
        D(1000),
        "פידיון",
    )
    assert redemption.raw["quoted_per_100"] == "true"
    assert bond.amount_ils is None and bond.fx_rate is None


def test_usd_row_fitting_neither_unit_fails() -> None:
    bad = dataclasses.replace(row("קניה בבורסה", price=D(50)))  # 8 x 50 = 400 vs 800 or 8
    with pytest.raises(ParseError, match="per unit or per 100") as e:
        parse([bad])
    assert e.value.location is not None and e.value.gap is not None


def test_shekel_row_keeps_the_agorot_rule() -> None:
    bad = row("קניה מחוץ לבורסה", price=D(1500))
    with pytest.raises(ParseError, match="price unit"):
        parse([bad])


def test_other_currency_still_fails() -> None:
    with pytest.raises(ParseError, match="unknown currency"):
        parse([row("דיבידנד", currency="EUR")])


# --- pending orders and their expiry ------------------------------------------------------------

BUY_PENDING = row("קנ. מחוץ לבורסה-המ")
BUY_EXPIRY = row("פקיעה קנ. מחוץ לבו")
PLAIN_BUY = row("קניה מחוץ לבורסה")


def test_pending_pair_cancels_and_the_trade_stays() -> None:
    result = parse([PLAIN_BUY, BUY_PENDING, BUY_EXPIRY])
    assert [(t.type, t.quantity, t.amount_ccy) for t in result.transactions] == [
        (T.BUY, D(1000), D(-10000))
    ]
    # Order in the file doesn't matter.
    assert len(parse([BUY_EXPIRY, PLAIN_BUY, BUY_PENDING]).transactions) == 1


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([PLAIN_BUY, BUY_PENDING], "pending order with no matching expiry"),
        ([PLAIN_BUY, BUY_EXPIRY], "expiry row with no matching pending"),
        (
            [BUY_PENDING, dataclasses.replace(BUY_EXPIRY, day=date(2025, 4, 25))],
            "pending order with no matching expiry",
        ),
        (
            [BUY_PENDING, dataclasses.replace(BUY_EXPIRY, quantity=D(-900), gross=D(10000))],
            "pending order with no matching expiry",
        ),
        (
            [BUY_PENDING, dataclasses.replace(BUY_EXPIRY, gross=D(9000))],
            "pending order with no matching expiry",
        ),
        (
            [BUY_PENDING, dataclasses.replace(BUY_EXPIRY, security=ms.MMF)],
            "pending order with no matching expiry",
        ),
        # A sell expiry does not close a buy pending order.
        ([BUY_PENDING, row("פקיעה מכ. מחוץ לבו")], "pending order with no matching expiry"),
    ],
)
def test_unpaired_or_mismatched_pending_fails_loudly(rows: list[ms.OtsarTx], message: str) -> None:
    with pytest.raises(ParseError, match=message) as e:
        parse(rows)
    assert e.value.location is not None


def test_a_pending_pair_whose_net_differs_from_its_gross_still_cancels() -> None:
    """In the export a pending order and its expiry state a net the costs don't explain;
    they cancel on opposite quantity and net, so the amount check doesn't apply to them."""
    pending = dataclasses.replace(BUY_PENDING, net_override=BUY_PENDING.net - D(7))
    expiry = dataclasses.replace(BUY_EXPIRY, net_override=BUY_EXPIRY.net + D(7))
    assert [t.type for t in parse([PLAIN_BUY, pending, expiry]).transactions] == [T.BUY]
    with pytest.raises(ParseError, match="pending order with no matching expiry"):
        parse([PLAIN_BUY, pending, BUY_EXPIRY])
    # Any other row still has to add up.
    with pytest.raises(ParseError, match="תמורה !="):
        parse([dataclasses.replace(PLAIN_BUY, net_override=PLAIN_BUY.net - D(7))])


def test_one_expiry_cannot_close_two_pending_orders() -> None:
    with pytest.raises(ParseError, match="pending order with no matching expiry"):
        parse([BUY_PENDING, BUY_PENDING, BUY_EXPIRY])


# --- exchanges and their cancellation -----------------------------------------------------------

DAY = date(2025, 4, 1)
GIVER = row(
    "אחוד/פצול הון נותן", security=ms.EX_C, quantity=D(-50), fee=D(0), custody=D(0), day=DAY
)
RECEIVER = row("אחוד/פצול הון מקבל", security=ms.EX_D, quantity=D(5), day=DAY)
CANCEL_GIVER = row("בטול אחוד/פצול הו", security=ms.EX_C, quantity=D(50), day=date(2025, 4, 8))
CANCEL_RECEIVER = row("בטול אחוד/פצול הו", security=ms.EX_D, quantity=D(-5), day=date(2025, 4, 8))


def test_exchange_stands_without_a_cancel() -> None:
    result = parse([GIVER, RECEIVER])
    assert [
        (t.type, t.security.key if t.security else None, t.quantity) for t in result.transactions
    ] == [
        (T.INTERNAL_TRANSFER, ms.EX_C[0], D(-50)),
        (T.INTERNAL_TRANSFER, ms.EX_D[0], D(5)),
    ]


def test_cancel_drops_the_exchange_row_and_leaves_others() -> None:
    result = parse([GIVER, RECEIVER, CANCEL_GIVER, CANCEL_RECEIVER])
    assert result.transactions == []
    # Only the matching row goes: the receiver's remains when just the giver is cancelled.
    result = parse([GIVER, RECEIVER, CANCEL_GIVER])
    assert [t.security.key for t in result.transactions if t.security] == [ms.EX_D[0]]


def test_cancel_takes_the_latest_earlier_row() -> None:
    first = dataclasses.replace(GIVER, day=date(2025, 3, 1))
    second = dataclasses.replace(GIVER, day=date(2025, 4, 1))
    result = parse([first, second, CANCEL_GIVER])
    assert [t.value_date for t in result.transactions] == [date(2025, 3, 1)]


@pytest.mark.parametrize(
    "rows",
    [
        [CANCEL_GIVER],  # nothing to cancel
        [GIVER, dataclasses.replace(CANCEL_GIVER, quantity=D(40))],  # not the opposite quantity
        [GIVER, dataclasses.replace(CANCEL_GIVER, security=ms.EX_D)],  # another security number
        [GIVER, dataclasses.replace(CANCEL_GIVER, day=date(2025, 3, 1))],  # before the exchange
        [GIVER, CANCEL_GIVER, CANCEL_GIVER],  # one row can't be cancelled twice
    ],
)
def test_unmatched_cancel_fails_loudly(rows: list[ms.OtsarTx]) -> None:
    with pytest.raises(ParseError, match="no earlier exchange row") as e:
        parse(rows)
    assert e.value.location is not None


def test_cancel_of_a_fee_bearing_row_fails_loudly() -> None:
    giver = dataclasses.replace(GIVER, fee=D("-3.00"), custody=D("-1.00"))
    with pytest.raises(ParseError, match="amount or fees"):
        parse([giver, CANCEL_GIVER])
    with pytest.raises(ParseError, match="amount or fees"):  # a cancel row that has money
        parse([GIVER, dataclasses.replace(CANCEL_GIVER, fee=D("-1.00"))])


def test_the_exchange_receiver_may_be_cancelled_before_its_giver_in_the_file() -> None:
    result = parse([CANCEL_RECEIVER, RECEIVER, GIVER])
    assert [t.security.key for t in result.transactions if t.security] == [ms.EX_C[0]]


def test_usd_row_that_is_not_a_trade_stores_no_price() -> None:
    transfer = dataclasses.replace(
        row("קניה בבורסה"),
        action="העברה חיצונית מח-ן",
        security=ms.USD_BOND,
        quantity=D(-1000),
        price=D("98.25"),
        gross=D(0),
        fee=D("-2.00"),
    )
    dividend = row("דיבידנד", price=D("5"))
    result = parse([transfer, dividend])
    assert [t.type for t in result.transactions] == [T.SECURITY_TRANSFER_OUT, T.DIVIDEND]
    assert [t.price for t in result.transactions] == [None, None]
    assert result.transactions[0].raw["שער"] == "98.25"


def test_exchange_row_with_a_gross_amount_fails() -> None:
    with pytest.raises(ParseError, match="gross amount"):
        parse([dataclasses.replace(GIVER, gross=D("10.00"))])


@pytest.mark.parametrize(
    ("action", "gross"),
    [('החזר מס חו"ל', D("1.50")), ("תיקון מס ר", D("0.75")), ("תיקון מס ר", D("-0.75"))],
)
def test_tax_row_with_units_fails_loudly(action: str, gross: D) -> None:
    """Tax moves no units, so such a row is not what tik takes it for."""
    assert parse([row(action, gross=gross)]).transactions[0].quantity is None
    with pytest.raises(ParseError, match="tax row with a quantity") as e:
        parse([row(action, gross=gross, quantity=D(5))])
    assert e.value.location is not None
