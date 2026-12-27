"""Write synthetic broker reports with the real formats' structure and quirks, and expected.yaml.

Every value here is invented. Run `uv run python -m tests.synthetic.make_synthetic` from backend/
to regenerate the committed files; tests also call the builders to make variants.

Quirks reproduced: sheet names and titles, metadata rows, header rows located by name, Excel
serial dates (Otsar), agorot prices, all-positive amounts (Excellence), newest-first order and a
running balance (Spark), a bidi-reversed name (Spark holdings), a numeric cell holding a space,
a row without cell positions with blanks as placeholders (Otsar holdings), legacy asset
names, a FEE-credit row, 10-decimal amounts and a UTC time that is the next day in Israel
(Kraken), zip-wrapped CSV, and for Phoenix's PDFs: text read back by pypdf in logical order with
a row's amounts run together, labels marked with "*", glossary lines that repeat the labels after
the tables, chat-widget lines between them, and a deposit row wrapped across a page break.
Interactive Brokers' Flex XML: a deposit booked after the day it was sent, a currency conversion
with its commission in the other currency, a rounded trade price, and empty sections.
"""

from __future__ import annotations

import csv
import io
import os
from datetime import date
from decimal import Decimal as D
from functools import partial
from pathlib import Path
from typing import Any

# openpyxl writes different (equally valid) bytes when lxml is installed; pin its own writer so
# the committed fixtures don't depend on what else is installed. Set before openpyxl is imported.
os.environ["OPENPYXL_LXML"] = "False"

import openpyxl
import yaml

from tik.demo.writers import feeds, pensions, policies, sheets
from tik.demo.writers.feeds import MAYA_HEADER, TASE_HISTORY_HEADER
from tik.demo.writers.mortgages import Loan, mortgage_notice_pdf, mortgage_yearly_pdf
from tik.demo.writers.pdf import money as _money  # noqa: F401 - for the tests
from tik.demo.writers.pdf import pdf as _pdf
from tik.demo.writers.pdf import vis as _vis
from tik.demo.writers.pensions import ClalMove, Parts, PhxMove
from tik.demo.writers.policies import (
    POLICY_COST_PAID,
    POLICY_COST_SAVINGS,
    POLICY_DEPOSITS,  # noqa: F401 - for the tests
    POLICY_GAINS,
    POLICY_IN,
    POLICY_LOSSES,
    POLICY_OUT,  # noqa: F401 - for the tests
    POLICY_ZERO,
    PhxPolicyMove,
    PolicyMove,
    PolicyParts,
    _rev,  # noqa: F401 - for the tests
)
from tik.demo.writers.policies import policy_amounts as _policy_amounts  # noqa: F401
from tik.demo.writers.policies import policy_parts as _policy_parts
from tik.demo.writers.sheets import (
    OTSAR_STATEMENT_HEADER,  # noqa: F401 - for the tests
    ExcTx,
    OtsarForeignHolding,
    OtsarTx,
    SparkTx,
)
from tik.demo.writers.sheets import currency_row as _ccy
from tik.demo.writers.sheets import foreign_trade as _trade

# openpyxl reads the variable once, on import; if something imported it earlier, say so plainly
# instead of failing the drift check with "rerun make_synthetic".
if openpyxl.xml.LXML:
    raise RuntimeError("openpyxl was imported before make_synthetic set OPENPYXL_LXML")

HERE = Path(__file__).parent
EMPLOYER = "חברה לדוגמה"  # invented: the payer in the Clal reports' deposit rows
# --- Otsar Ha-Hayal ----------------------------------------------------------------------------

OTSAR_BRANCH, OTSAR_ACCOUNT = "123", "45678"
ETF = ("2222222", "תעודת סל סינתטית")
MMF = ("1111111", "קרן כספית סינתטית")
USD_STOCK = ("3333333", "מניה זרה סינתטית")
USD_BOND = ("4444444", 'אג"ח זר סינתטי')
IL_BOND = ("5555555", 'אג"ח ממשלתי סינתטי')
IL_TRACKER = ("7777771", "מחקה מדד סינתטי")
USD_ETF = ("88888881", "תעודת סל זרה סינתטית")  # Otsar's own 8-digit number for a foreign security
EX_A = ("6666661", "מניה לפני איחוד סינתטית")  # exchanged into EX_B
EX_B = ("6666662", "מניה אחרי איחוד סינתטית")
EX_C = ("6666663", "מניה לפני פיצול סינתטית")  # an exchange of it, later cancelled
EX_D = ("6666664", "מניה אחרי פיצול סינתטית")

OTSAR_TXS = [
    OtsarTx(date(2025, 1, 5), "קניה בבורסה", ETF, D(100), D(1500), D("-1500.00"), D("-5.00")),
    OtsarTx(date(2025, 1, 10), "קניה מחוץ לבורסה", MMF, D(50), D(12000), D("-6000.00")),
    OtsarTx(date(2025, 2, 3), "מכירה מחוץ לבורסה", MMF, D(-20), D(12100), D("2420.00"),
            tax_il=D("-12.34")),
    OtsarTx(date(2025, 3, 31), "דמי נהול פקדון ניע", None, D(0), D(0), D(0), D("-7.50"),
            D("-7.50"), tax_il=D("-1.28")),
    OtsarTx(date(2025, 4, 15), "העברה חיצונית מח-ן", ETF, D(-40), D(1550), D(0), D("-25.00")),
    OtsarTx(date(2025, 4, 15), "העברה חיצונית מח-ן", None, D(0), D(0), D(0), D("-10.00")),
    OtsarTx(date(2025, 6, 30), "דמי נהול פקדון ניע", None, D(0), D(0), D(0), D("-7.50"),
            D("-7.50")),
]  # fmt: skip

# The actions a later export has (issue old#284), after the rows above in `otsar_transactions_
# extended.xls`. Every security here ends the period at zero, so the holdings report stays true.
OTSAR_TXS_EXTRA = [
    # USD, per unit: a buy, a dividend with tax withheld, a foreign-tax refund, a refund row of 0,
    # a tax correction, interest, then a sale with a fee.
    OtsarTx(date(2025, 4, 20), "קניה בבורסה", USD_STOCK, D(8), D(100), D("-800.00"),
            currency="USD"),
    OtsarTx(date(2025, 5, 2), "דיבידנד", USD_STOCK, D(0), D(0), D("12.00"),
            tax_foreign=D("-3.00"), currency="USD"),
    OtsarTx(date(2025, 5, 2), 'החזר מס חו"ל', USD_STOCK, D(0), D(0), D("1.50"), currency="USD"),
    OtsarTx(date(2025, 5, 2), 'החזר מס חו"ל', USD_STOCK, D(0), D(0), D(0), currency="USD"),
    OtsarTx(date(2025, 5, 10), "תיקון מס ר", USD_STOCK, D(0), D(0), D("0.75"), currency="USD"),
    OtsarTx(date(2025, 5, 15), "ריבית", None, D(0), D(0), D("4.20"), currency="USD"),
    OtsarTx(date(2025, 5, 15), "ריבית", None, D(0), D(0), D("6.10")),
    OtsarTx(date(2025, 6, 2), "מכירה בבורסה", USD_STOCK, D(-8), D(110), D("880.00"),
            D("-1.50"), currency="USD"),
    # USD bond quoted per 100 units: bought, then redeemed.
    OtsarTx(date(2025, 4, 22), "קניה בבורסה", USD_BOND, D(1000), D("98.25"), D("-982.50"),
            currency="USD"),
    OtsarTx(date(2025, 6, 10), "פידיון", USD_BOND, D(-1000), D(100), D("1000.00"),
            currency="USD"),
    # A shekel bond: a purchase off the exchange with its pending order and expiry, a sale with
    # its pending order and expiry, and a redemption of the rest.
    OtsarTx(date(2025, 4, 24), "קניה מחוץ לבורסה", IL_BOND, D(1000), D(1000), D("-10000.00")),
    OtsarTx(date(2025, 4, 24), "קנ. מחוץ לבורסה-המ", IL_BOND, D(1000), D(1000), D("-10000.00")),
    OtsarTx(date(2025, 4, 24), "פקיעה קנ. מחוץ לבו", IL_BOND, D(-1000), D(1000), D("10000.00")),
    OtsarTx(date(2025, 5, 20), "מכירה מחוץ לבורסה", IL_BOND, D(-400), D(1010), D("4040.00")),
    OtsarTx(date(2025, 5, 20), "מכ. מחוץ לבורסה-המ", IL_BOND, D(-400), D(1010), D("4040.00")),
    OtsarTx(date(2025, 5, 20), "פקיעה מכ. מחוץ לבו", IL_BOND, D(400), D(1010), D("-4040.00")),
    OtsarTx(date(2025, 6, 20), "פידיון", IL_BOND, D(-600), D(1020), D("6120.00")),
    # A security exchange with fees on the giver, then the new security sold.
    OtsarTx(date(2025, 3, 10), "קניה בבורסה", EX_A, D(100), D(500), D("-500.00")),
    OtsarTx(date(2025, 5, 12), "אחוד/פצול הון נותן", EX_A, D(-100), D(0), D(0), D("-3.00"),
            D("-1.00")),
    OtsarTx(date(2025, 5, 12), "אחוד/פצול הון מקבל", EX_B, D(10), D(0), D(0)),
    OtsarTx(date(2025, 6, 5), "מכירה בבורסה", EX_B, D(-10), D(5200), D("520.00")),
    # An exchange the bank cancelled (both rows), the units sold afterwards.
    OtsarTx(date(2025, 3, 20), "קניה בבורסה", EX_C, D(50), D(400), D("-200.00")),
    OtsarTx(date(2025, 4, 1), "אחוד/פצול הון נותן", EX_C, D(-50), D(0), D(0)),
    OtsarTx(date(2025, 4, 1), "אחוד/פצול הון מקבל", EX_D, D(5), D(0), D(0)),
    OtsarTx(date(2025, 4, 8), "בטול אחוד/פצול הו", EX_C, D(50), D(0), D(0)),
    OtsarTx(date(2025, 4, 8), "בטול אחוד/פצול הו", EX_D, D(-5), D(0), D(0)),
    OtsarTx(date(2025, 6, 25), "מכירה בבורסה", EX_C, D(-50), D(450), D("225.00")),
]  # fmt: skip
OTSAR_TXS_EXTENDED = [*OTSAR_TXS, *OTSAR_TXS_EXTRA]


def otsar_transactions_xls(
    txs: list[OtsarTx] = OTSAR_TXS,
    currency: str | None = None,
    title: str = sheets.OTSAR_TX_TITLE,
) -> bytes:
    """`currency` overrides every row's currency (the label as the bank writes it)."""
    return sheets.otsar_transactions_xls(
        txs,
        branch=OTSAR_BRANCH,
        account=OTSAR_ACCOUNT,
        period=(date(2025, 1, 1), date(2025, 6, 30)),
        exported=date(2025, 7, 1),
        currency=currency,
        title=title,
    )


CHECKING_BALANCE = D("12345.67")
OTSAR_HOLDINGS = [  # (group, number, name, quantity, price agorot, cost agorot)
    ("ניע ישראלים", ETF[0], ETF[1], D(60), D(1600), D(1500)),
    ("קרנות נאמנות", MMF[0], MMF[1], D(30), D(12200), D(12000)),
]


def otsar_holdings_xlsx(
    holdings: list[tuple[str, str, str, D, D, D]] = OTSAR_HOLDINGS,
    value_shift: D = D(0),
    foreign: list[OtsarForeignHolding] | None = None,
    foreign_label: str = "USD",
    foreign_shift: D = D(0),
    foreign_value_missing: bool = False,
    wide: bool = False,
) -> bytes:
    """See the writer. `wide` adds, after the other rows, the layout of an account with a wider
    mix (old#564, otsar_holdings_wide.xlsx): Israeli and foreign securities each split into bonds
    (`אג״ח`, with gershayim) and index trackers, blank spacer rows between groups, and foreign
    rows labelled `$` with a symbol, the bond with an ISIN and quoted per 100 units."""
    wide_value = sum((q * p / 100 for _, _, q, p in OTSAR_WIDE_ILS), D(0)) + sum(
        (q * p / (100 if per_100 else 1) * USD_RATE for *_, q, p, per_100 in OTSAR_WIDE_USD), D(0)
    )
    return sheets.otsar_holdings_xlsx(
        holdings,
        branch=OTSAR_BRANCH,
        account=OTSAR_ACCOUNT,
        day=date(2025, 6, 30),
        cash=CHECKING_BALANCE,
        usd_rate=USD_RATE,
        value_shift=value_shift,
        foreign=foreign or [],
        foreign_label=foreign_label,
        foreign_shift=foreign_shift,
        foreign_value_missing=foreign_value_missing,
        more_rows=_otsar_wide_rows() if wide else [],
        more_value=wide_value if wide else D(0),
        quirks=True,
    )


# The wide layout's rows (invented). Shekel: (group, (number, name), quantity, price agorot).
OTSAR_WIDE_ILS = [
    ("אג״ח", IL_BOND, D(10000), D("101.5")),
    ("מחקי מדד", IL_TRACKER, D(25), D(4000)),
]
# Dollar: (group, (number, name), symbol, ISIN, quantity, price, quoted per 100 units).
OTSAR_WIDE_USD = [
    ("אג״ח", USD_BOND, "SYNB 4.250", "XS0000000001", D(3000), D("97.5"), True),
    ("מחקי מדד", USD_ETF, "SYNX", None, D(12), D("450.25"), False),
]
_BLANK = [None, *[" "] * 20]  # a spacer row: cells that hold only blanks


def _otsar_wide_rows() -> list[list[Any]]:
    rows: list[list[Any]] = [_BLANK, [None, "ניע ישראלים"]]
    for group, (num, name), qty, price in OTSAR_WIDE_ILS:
        value = qty * price / 100
        rows += [
            [None, group],
            [None, name, num, None, None, qty, price, "₪", D(0), D(0), price, price,
             D(0), D(0), D(0), D(0), value, value, None, D(0), D(5)],
            [None, f':סה"כ {group}', *[None] * 14, value],
            _BLANK,
        ]  # fmt: skip
    rows.append([None, "ניע זרים"])
    for group, (num, name), symbol, isin, qty, price, per_100 in OTSAR_WIDE_USD:
        ccy = qty * price / (100 if per_100 else 1)
        rows += [
            [None, group],
            [None, name, num, symbol, isin, qty, price, "$", D(0), D(0), price, price,
             D(0), D(0), D(0), D(0), ccy * USD_RATE, ccy, None, D(0), D(5)],
            [None, f':סה"כ {group}', *[None] * 14, ccy * USD_RATE],
            _BLANK,
        ]  # fmt: skip
    return rows


USD_RATE = D("3.5")
# (group, number, name, quantity, price, currency, cost price, income receivable ILS)
OTSAR_STATEMENT = [
    ("קרנות", MMF[0], MMF[1], D("30.5"), D(12200), 'ש"ח', D(12000), None),
    ("קרנות", ETF[0], ETF[1], D(60), D(1600), 'ש"ח', None, None),
    ('אג"ח', IL_BOND[0], IL_BOND[1], D(1000), D(1015), 'ש"ח', D(1000), D("12.5")),
    ("מניות", USD_STOCK[0], USD_STOCK[1], D(8), D("125.5"), "USD", D(100), None),
    ("מניות", USD_BOND[0], USD_BOND[1], D(2000), D("98.25"), "USD", D(95), None),
]
OTSAR_STATEMENT_PER_100 = {USD_BOND[0]}  # USD securities quoted per 100 units


def _statement_value(num: str, qty: D, price: D, currency: str) -> tuple[D, D]:
    """(value in shekels, value in the security's currency) of a statement row."""
    if currency == 'ש"ח':
        value = qty * price / 100
        return value, value
    ccy = qty * price / (100 if num in OTSAR_STATEMENT_PER_100 else 1)
    return ccy * USD_RATE, ccy


def otsar_statement_xls(
    holdings: list[tuple[str, str, str, D, D, str, D | None, D | None]] = OTSAR_STATEMENT,
    total_shift: D = D(0),
    stray_row: bool = False,
    mislabelled: frozenset[str] = frozenset(),
    day: date = date(2025, 6, 30),
) -> bytes:
    return sheets.otsar_statement_xls(
        holdings,
        branch=OTSAR_BRANCH,
        account=OTSAR_ACCOUNT,
        day=day,
        value_of=_statement_value,
        total_shift=total_shift,
        stray_row=stray_row,
        mislabelled=mislabelled,
    )


# --- Excellence --------------------------------------------------------------------------------

EXC_ACCOUNT = "123-456789"
EXC_STOCK = ("3333333", "מניה סינתטית")
EXC_TXS = [
    ExcTx(date(2025, 4, 2), "העברה", ("-", "העברה"), D(10000), D(100), D("10000.00")),
    ExcTx(date(2025, 4, 3), "ק/רצף", EXC_STOCK, D(10), D(15000), D("1500.00"), D("7.00")),
    ExcTx(date(2025, 5, 31), "ריבית", ("9999905", "פחק בבנק"), D(0), D(0), D("12.50"),
          tax_il=D("3.13")),
    ExcTx(date(2025, 6, 10), "מכירה", EXC_STOCK, D(2), D(15500), D("310.00"), D("5.00")),
]  # fmt: skip


# A foreign purchase cycle in the export's layout (values invented): buy dollars a few days
# before; on the buy day an FX fee, the settlement rows (dollars = the cost, two cancelling
# liabilities; their "total" column isn't the currency amount) and the fund buy in USD.
USD, USD_FEE, USD_LIABILITY = (
    ("7777777", "דולר ארהב"),
    ("7777778", "ע.מטחSYNF LN"),
    (
        "7777779",
        "התחיבות$SYNF L",
    ),
)
SYNF = ("8888888", "SYNTH FUND (SYNF)")
FX1, FX2 = D("3.70"), D("3.71")
BUY_DAY = date(2025, 7, 6)
EXC_FOREIGN_TXS = [
    ExcTx(date(2025, 7, 1), "העברה", ("-", "העברה"), D(20000), D(1), D("20000.00")),
    ExcTx(date(2025, 7, 2), "קניה", USD, D("5050.00"), FX1, D("5050.00"), fx=FX1,
          total_ils=D("18685.00")),
    ExcTx(BUY_DAY, "מש/עמל", USD_FEE, D("7.50"), FX2, D("7.50"), fx=FX2, total_ils=D("27.83")),
    ExcTx(BUY_DAY, "משיכה", ("7777777", "דולר $SYNF L"), D("5000.00"), FX2, D("18550.00"),
          fx=FX2, total_ils=D("18550.00")),
    ExcTx(BUY_DAY, "משיכה", USD_LIABILITY, D("5000.00"), FX2, D("18550.00"), fx=FX2,
          total_ils=D("18550.00")),
    ExcTx(BUY_DAY, "משיכה", USD_LIABILITY, D("-5000.00"), FX2, D("-18550.00"), fx=FX2,
          total_ils=D("-18550.00")),
    ExcTx(BUY_DAY, "ק/חול", SYNF, D(50), D("100.00"), D("5000.00"), D("7.50"), fx=FX2,
          total_ils=D("18550.00")),
]  # fmt: skip


# More patterns of the export's layout (values invented): a dollar fund bought with no settlement
# rows at all (its currency comes from the fund's symbol in a dollar instrument; its cash comes
# from the dollar balance), a euro buy
# settled with a "תש." pair, a switch day selling a euro and a dollar fund and buying another
# (receivable "לקבל" and "תק." pairs that cancel), the euro left converted into dollars, a day
# whose currency rows carry a rate of 1, debit interest in dollars, tax-shield bookkeeping rows
# (not cash), and an interest row reversed and booked again.
SYNU, SYNE, SYNA = (
    ("8800001", "SYNU LN"),
    ("8800002", "SYNE GY"),
    (
        "8800003",
        "SYNTH ALL WORLD",
    ),  # its FX fee instrument says "SYNA": the two names may differ
)
USD_R1, EUR_R1, USD_R2, EUR_R2 = D("3.70"), D("4.00"), D("3.60"), D("3.90")
D_LEGLESS, D_CCY, D_BUYS, D_SWITCH = (
    date(2025, 4, 2), date(2025, 4, 10), date(2025, 4, 11), date(2025, 5, 20)
)  # fmt: skip
D_INTEREST, D_REVERSAL, D_DEBIT, D_RATE1 = (
    date(2025, 6, 1), date(2025, 6, 5), date(2025, 6, 10), date(2025, 6, 15)
)  # fmt: skip
SWEEP = ("9999905", "פחק בבנק")
EXC_SWITCH_TXS = [
    ExcTx(date(2025, 4, 1), "העברה", ("-", "העברה"), D(50000), D(1), D("50000.00")),
    _trade(D_LEGLESS, "ק/חול", SYNU, D(10), D("50.00"), D("2.00"), USD_R1),
    _ccy(D_CCY, "קניה", USD, D("1000.00"), USD_R1),
    _ccy(D_CCY, "קניה", ("7777770", "B EUR/ILS 4.000"), D("600.00"), EUR_R1),
    # A euro buy and a dollar buy on one day.
    _ccy(D_BUYS, "משיכה", ("7777780", "יורוSYNE G"), D("500.00"), EUR_R1),
    _ccy(D_BUYS, "משיכה", ("7777781", "יורו תש.SYNE G"), D("500.00"), EUR_R1),
    _ccy(D_BUYS, "משיכה", ("7777781", "יורו תש.SYNE G"), D("-500.00"), EUR_R1),
    _ccy(D_BUYS, "מש/עמל", ("7777782", "ע.מטחSYNE GY"), D("3.00"), EUR_R1),
    _trade(D_BUYS, "ק/חול", SYNE, D(5), D("100.00"), D("3.00"), EUR_R1),
    _ccy(D_BUYS, "משיכה", ("7777783", "דולר $SYNU L"), D("200.00"), USD_R1),
    _ccy(D_BUYS, "משיכה", ("7777784", "התחיבות$SYNU L"), D("200.00"), USD_R1),
    _ccy(D_BUYS, "משיכה", ("7777784", "התחיבות$SYNU L"), D("-200.00"), USD_R1),
    _ccy(D_BUYS, "מש/עמל", ("7777785", "ע.מטחSYNU LN"), D("2.00"), USD_R1),
    _trade(D_BUYS, "ק/חול", SYNU, D(4), D("50.00"), D("2.00"), USD_R1),
    # The switch: sell both, buy SYNA, convert the euro left (97 + 550 - 3 = 644) into dollars.
    _trade(D_SWITCH, "מ/חול", SYNE, D(5), D("110.00"), D("3.00"), EUR_R2),
    _ccy(D_SWITCH, "הפקדה", ("7777780", "יורוSYNE G"), D("550.00"), EUR_R2),
    _ccy(D_SWITCH, "הפקדה", ("7777786", "יורו תק.SYNE G"), D("550.00"), EUR_R2),
    _ccy(D_SWITCH, "הפקדה", ("7777786", "יורו תק.SYNE G"), D("-550.00"), EUR_R2),
    _ccy(D_SWITCH, "מש/עמל", ("7777782", "ע.מטחSYNE GY"), D("3.00"), EUR_R2),
    _trade(D_SWITCH, "מ/חול", SYNU, D(14), D("55.00"), D("2.00"), USD_R2),
    _ccy(D_SWITCH, "הפקדה", ("7777783", "דולר $SYNU L"), D("770.00"), USD_R2),
    _ccy(D_SWITCH, "הפקדה", ("7777787", "$ לקבלSYNU L"), D("770.00"), USD_R2),
    _ccy(D_SWITCH, "הפקדה", ("7777787", "$ לקבלSYNU L"), D("-770.00"), USD_R2),
    _ccy(D_SWITCH, "מש/עמל", ("7777785", "ע.מטחSYNU LN"), D("2.00"), USD_R2),
    _trade(D_SWITCH, "ק/חול", SYNA, D(20), D("60.00"), D("2.50"), USD_R2),
    _ccy(D_SWITCH, "משיכה", ("7777788", "דולר $SYNA L"), D("1200.00"), USD_R2),
    _ccy(D_SWITCH, "משיכה", ("7777789", "התחיבות$SYNA L"), D("1200.00"), USD_R2),
    _ccy(D_SWITCH, "משיכה", ("7777789", "התחיבות$SYNA L"), D("-1200.00"), USD_R2),
    _ccy(D_SWITCH, "מש/עמל", ("7777790", "ע.מטחSYNA LN"), D("2.50"), USD_R2),
    _ccy(D_SWITCH, "מש/המר", ("7777791", "123.USD 1/S EUR"), D("644.00"), EUR_R2),
    ExcTx(D_SWITCH, "הפ/המר", ("7777791", "123.USD 1/S EUR"), D("697.67"), USD_R2, D("697.67"),
          fx=USD_R2, total_ils=D("2511.61")),  # one agora off the euro side's 2511.60
    ExcTx(D_SWITCH, "הפקדה", ("7777792", "מס עתידי"), D(100), D(100), D("100.00")),
    ExcTx(D_INTEREST, "משיכה", ("7777792", "מס עתידי"), D(100), D(100), D("100.00")),
    # Interest, then a reversal of it (negative, tax too) and the corrected amount.
    ExcTx(D_INTEREST, "ריבית", SWEEP, D(0), D(0), D("20.00"), tax_il=D("5.00")),
    ExcTx(D_REVERSAL, "ריבית", SWEEP, D(0), D(0), D("-20.00"), tax_il=D("-5.00")),
    ExcTx(D_REVERSAL, "ריבית", SWEEP, D(0), D(0), D("22.00"), tax_il=D("5.50")),
    # Debit interest in an instrument that names no currency; the nearest dollar rate is 3.60.
    _ccy(D_DEBIT, "מש/ריב", ("7777793", "ריבית חובה05 .1"), D("1.50"), D("3.61")),
    # A day whose currency rows say rate 1: total and ILS value are both in shekels.
    ExcTx(D_RATE1, "קניה", USD, D("300.00"), D(1), D("1080.00")),
    _trade(D_RATE1, "ק/חול", SYNA, D(5), D("60.00"), D("2.00"), USD_R2),
    ExcTx(D_RATE1, "משיכה", ("7777788", "דולר $SYNA L"), D("300.00"), D(1), D("1080.00")),
    ExcTx(D_RATE1, "משיכה", ("7777789", "התחיבות$SYNA L"), D("300.00"), D(1), D("1080.00")),
    ExcTx(D_RATE1, "משיכה", ("7777789", "התחיבות$SYNA L"), D("-300.00"), D(1), D("-1080.00")),
    ExcTx(D_RATE1, "מש/עמל", ("7777790", "ע.מטחSYNA LN"), D("2.00"), D(1), D("7.20")),
]  # fmt: skip


def excellence_transactions_xlsx(txs: list[ExcTx] = EXC_TXS) -> bytes:
    return sheets.excellence_transactions_xlsx(
        txs,
        account=EXC_ACCOUNT,
        period=(date(2025, 4, 1), date(2025, 6, 30)),
        produced=date(2025, 7, 1),
    )


EXC_FOREIGN = "4444444"
EXC_HOLDINGS = [  # (number, name, quantity, price, value_ils, value_ccy, cost)
    (EXC_STOCK[0], EXC_STOCK[1], D(8), D(15600), D("1248.00"), D("1248.00"), D(15000)),
    # The export leaves an HTML entity in a name (#282).
    (EXC_FOREIGN, "SYNTH R&amp;D WORLD UCITS ETF LN", D(5), D("100.50"), D("1733.63"), D("502.50"),
     D("98.00")),
    ("9999905", "פחק בבנק", D(8000), D(1), D("8000.00"), D("8000.00"), D(1)),
]  # fmt: skip


def excellence_holdings_xlsx() -> bytes:
    return sheets.excellence_holdings_xlsx(
        EXC_HOLDINGS, account=EXC_ACCOUNT, day=date(2025, 6, 30), produced=date(2025, 7, 1)
    )


# (name, number, quantity, average price, price, value): `ערך` is in each line's own currency.
EXC_EOD_LINES = [
    (EXC_STOCK[1], EXC_STOCK[0], D(8), D(15000), D(15600), D("1248.00")),  # agorot
    (SYNF[1], SYNF[0], D(50), D("100.15"), D("101.00"), D("5050.00")),  # foreign, in USD
    ("דולר ארהב", "77777", D("42.50"), D(1), D("3.71"), D("42.50")),  # USD cash
    (
        "יתרת מזומן שקלי",
        "-",
        D("1315.00"),
        D(1),
        D(0),
        D("1315.00"),
    ),  # ILS cash: price explains nothing
]


def excellence_end_of_day_xlsx(
    lines: list[tuple[str, str, D, D, D, D]] = EXC_EOD_LINES, as_of: str = "30/06/2025"
) -> bytes:
    return sheets.excellence_end_of_day_xlsx(
        lines,
        account=EXC_ACCOUNT,
        as_of=as_of,
        last_action=date(2025, 6, 30),
        produced=date(2025, 7, 1),
    )


# --- Spark -------------------------------------------------------------------------------------

SPARK_FUND = ("5555555", "סל.עולמי.SYNTH", "SYNTH.סל.עולמי")  # tx name, reversed in holdings


SPARK_TXS = [  # chronological; the file is written newest first
    SparkTx(date(2025, 1, 2), "העברה מזומן בשח", "ישראל ישראלי", D("5000.00")),
    SparkTx(date(2025, 1, 5), "קניה רצף", SPARK_FUND[1], D("-3704.50"), D(30), D(12340),
            D("2.50")),
    SparkTx(date(2025, 1, 31), "דמי ניהול מזומן בשח", "דמי ניהול 01/2025", D("-8.00")),
    SparkTx(date(2025, 2, 28), "שונות מזומן בשח", "דמי ניהול גלובלי 02/2025", D("-7.90")),
    SparkTx(date(2025, 3, 1), "דמי טפול מזומן בשח", "דמי טיפול", D("-3.00")),
    SparkTx(date(2025, 3, 15), "שונות מזומן בשח", "התאמה", D("1.00")),
    SparkTx(date(2025, 4, 1), "העברה מזומן בשח", "ישראל ישראלי", D("-500.00")),
]  # fmt: skip


def spark_transactions_xlsx(
    txs: list[SparkTx] = SPARK_TXS, newest_first: bool = True, start_balance: D = D(0)
) -> bytes:
    return sheets.spark_transactions_xlsx(
        txs, fund=SPARK_FUND[0], newest_first=newest_first, start_balance=start_balance
    )


SPARK_HOLDING = (SPARK_FUND[0], D(30), D(12500), D("3704.50"), D("82.83"))


def spark_holdings_xlsx(share: D = SPARK_HOLDING[4], value_shift: D = D(0)) -> bytes:
    num, qty, price, cost, _ = SPARK_HOLDING
    holding = (num, SPARK_FUND[2], "SYN1", qty, price, cost, share)
    return sheets.spark_holdings_xlsx([holding], value_shift)


# --- Kraken ------------------------------------------------------------------------------------

KRAKEN_MEMBER = "kraken-spot-ledgers-2025-01-01-2025-06-30.csv"
KRAKEN_ROWS = [  # txid, refid, time (UTC), type, subtype, asset, wallet, amount, fee, balance
    ("LTX001", "RDEP01", "2025-01-03 10:00:00", "deposit", "", "USD.HOLD", "spot / main",
     "500.0", "2.5", "497.5"),
    ("LTX002", "RFEE01", "2025-01-03 10:00:01", "deposit", "", "FEE", "spot / main", "1.0", "0",
     "1.0"),
    ("LTX003", "RBUY01", "2025-01-04 12:00:00", "spend", "", "USD.HOLD", "spot / main",
     "-300.00", "3.00", "194.5"),
    ("LTX004", "RBUY01", "2025-01-04 12:00:00", "receive", "", "XXBT", "spot / main",
     "0.0031250000", "0", "0.0031250000"),
    ("LTX005", "RAUTO1", "2025-01-10 08:00:00", "earn", "autoallocation", "XXBT", "spot / main",
     "-0.0031250000", "0", "0.0000000000"),
    ("LTX006", "RAUTO1", "2025-01-10 08:00:00", "earn", "autoallocation", "XXBT",
     "earn / liquid", "0.0031250000", "0", "0.0031250000"),
    ("LTX007", "RRWD01", "2025-02-01 00:30:00", "earn", "reward", "XXBT", "earn / liquid",
     "0.0000012345", "0.0000000100", "0.0031262245"),
    ("LTX008", "RDEP02", "2025-03-31 22:30:00", "deposit", "", "USD.HOLD", "spot / main",
     "100.0", "0.5", "294.0"),  # 01:30 on 2025-04-01 in Israel
]  # fmt: skip


def kraken_csv(rows: list[tuple[str, ...]] = KRAKEN_ROWS) -> str:
    return feeds.kraken_csv(rows)


def kraken_zip(rows: list[tuple[str, ...]] = KRAKEN_ROWS, member: str = KRAKEN_MEMBER) -> bytes:
    return feeds.kraken_zip(rows, member)


# --- Otsar's yearly mortgage statement ------------------------------------------------------------
# Two loans side by side, the second linked to the CPI, so its indexation has a number in only one
# column. The older layout has the same table, stored column by column with a point per empty cell.

MORTGAGE_UNLINKED = Loan(
    "12-3456789-01", months=(D("2500.00"),) * 12, principal=D("18000.00"),
    interest=D("11940.50"), other_payments=D("59.50"), owed_principal=D("582000.00"),
)  # fmt: skip
MORTGAGE_LINKED = Loan(
    "12-3456789-02-03", months=(D("0"),) * 3 + (D("1010.10"),) * 8 + (D("1019.20"),),
    principal=D("5000.00"), principal_indexation=D("210.25"), interest=D("3700.00"),
    interest_indexation=D("189.75"), owed_principal=D("195000.00"),
    owed_indexation=D("8200.75"),
)  # fmt: skip


def mortgage_pdf(*loans: Loan, year: int = 2031, **kwargs: Any) -> bytes:
    return mortgage_yearly_pdf(loans or (MORTGAGE_UNLINKED, MORTGAGE_LINKED), year, **kwargs)


# --- files and expected values -----------------------------------------------------------------

# --- Phoenix pension PDFs ------------------------------------------------------------------------
# A tiny PDF writer: one built-in font whose ToUnicode map turns single-byte codes into the
# characters used (Hebrew included), so pypdf reads each line back exactly as written. Nothing
# here renders legibly; only the text layer matters.

PHX_FUND = "הפניקס פנסיה מקיפה"
PHX_TRACK = "מסלול כללי לדוגמה"  # the investment track the yearly report names
PHX_OPENING = (D("30000.00"), D("40000.00"), D("30000.00"))
# (deposit day, salary month, salary, three parts): the parts add up to the deposit.
PHX_DEPOSITS = [
    (date(2024, m, 10), f"{m - 1 or 12:02d}/{2024 if m > 1 else 2023}", D("20000.00"),
     D("1200.00"), D("1300.00"), D("1666.00"))
    for m in range(1, 13)
]  # fmt: skip
# A deposit for the year's last salary, made after the year: listed after the table's total.
PHX_LATE_DEPOSIT = (D("20000.00"), D("1200.00"), D("1300.00"), D("1666.00"), D("4166.00"))
PHX_MOVES = [
    PhxMove("כספים שהעברת לחשבון", (D("5000.00"), D("10000.00"), D("10000.00"))),
    PhxMove("רווחים בניכוי הוצאות ניהול השקעות", (D("3000.00"), D("4000.00"), D("5000.00"))),
    PhxMove("*דמי ניהול שנגבו בשנה זו", (D("-300.00"), D("-400.00"), D("-500.00"))),
    PhxMove("עלות הביטוח לסיכוני נכות", (D("-200.00"), D("0.00"), D("-400.00"))),
    PhxMove("עלות הביטוח לשאירים", (D("-80.00"), D("0.00"), D("-160.00"))),
    PhxMove(
        "עדכון יתרת הכספים בגין הפעלת מנגנון איזון אקטוארי",
        (D("-30.00"), D("-40.00"), D("-50.00")),
    ),
]


def phoenix_yearly_pdf(**kwargs: Any) -> bytes:
    return _pdf(phoenix_yearly_pages(**kwargs))


def phoenix_yearly_pages(
    moves: list[PhxMove] = PHX_MOVES,
    deposits: list[tuple[date, str, D, D, D, D]] = PHX_DEPOSITS,
    year: int = 2024,
    opening: tuple[D, D, D] = PHX_OPENING,
    track: str | None = PHX_TRACK,
    **layout: Any,
) -> list[list[str]]:
    deposits = [(d[0].replace(year=year), *d[1:]) for d in deposits]
    return pensions.phoenix_yearly_pages(
        moves,
        deposits,
        year=year,
        opening=opening,
        fund=PHX_FUND,
        track=track,
        late=PHX_LATE_DEPOSIT,
        **layout,
    )


PHX_ADJUSTMENT = (D("1000.00"), D("0.00"), D("500.00"))  # a restated year adds this to the opening
PHX_EMPLOYER = 'חברה לדוגמה בע"מ'  # an invented employer, which the deposit rows start with

# Website figures, whole shekels. (deposit day, salary, deposit).
PHX_CURRENT_DEPOSITS = [(date(2025, m, 10), D(20000), D(4166)) for m in range(1, 7)]
PHX_CURRENT_MOVES = [
    ("רווחים בניכוי הוצאות ניהול השקעות", D(5000)),
    ("כספים שהעברת לפוליסה", D(0)),
    ("דמי ניהול שנגבו בשנה זו", D(-500)),
    ("עלות הביטוח לסיכוני נכות", D(-300)),
    ("*עלות הביטוח למקרה מוות", D(-100)),
    ("עדכון יתרת הכספים בגין הפעלת מנגנון איזון אקטוארי", D(-50)),
]
PHX_CURRENT_OPENING = D(184832)
PHX_CURRENT_ROUNDING = D(1)  # the figures, each rounded, miss the closing by a shekel


def phoenix_current_pdf(**kwargs: Any) -> bytes:
    return _pdf(phoenix_current_pages(**kwargs))


def phoenix_current_pages(
    moves: list[tuple[str, D]] = PHX_CURRENT_MOVES,
    rounding: D = PHX_CURRENT_ROUNDING,
    opening: D | None = None,
) -> list[list[str]]:
    return pensions.phoenix_current_pages(
        moves,
        PHX_CURRENT_DEPOSITS,
        opening=PHX_CURRENT_OPENING if opening is None else opening,
        rounding=rounding,
        fund=PHX_FUND,
        as_of=date(2025, 6, 15),
        printed=date(2025, 6, 20),
        previous=(date(2024, 12, 10), D(20000), D(4166)),
        employer=PHX_EMPLOYER,
    )


# The quarterly report: the year to the quarter's end, whole shekels, no ₪ sign.
PHX_QUARTER_OPENING = PHX_CURRENT_OPENING  # the synthetic 2024 yearly report's closing
# (deposit day, salary month, salary, the member's, the employer's and the severance parts)
PHX_QUARTER_DEPOSITS = [
    (date(2025, 1, 10), "12/2024", D(20000), D(1200), D(1300), D(1666)),
    (date(2025, 2, 10), "01/2025", D(5000), D(300), D(325), D(417)),  # a partial month
    (date(2025, 3, 10), "02/2025", D(20000), D(1200), D(1300), D(1666)),
]
PHX_QUARTER_MOVES = [
    ("רווחים בניכוי הוצאות ניהול השקעות", D(1500)),
    ("דמי ניהול שנגבו בשנה זו", D(-120)),
    ("*עלות ביטוח למקרה מוות", D(-40)),
    ("עלות ביטוח לסיכוני נכות", D(-90)),
    ("עדכון יתרת הכספים בגין הפעלת מנגנון איזון אקטוארי", D(-15)),  # wraps
]
PHX_QUARTER_ROUNDING = D(1)  # the closing is a shekel off the rounded movements


def phoenix_quarterly_pdf(**kwargs: Any) -> bytes:
    return _pdf(phoenix_quarterly_pages(**kwargs))


def phoenix_quarterly_pages(
    moves: list[tuple[str, D]] = PHX_QUARTER_MOVES,
    opening: D = PHX_QUARTER_OPENING,
    rounding: D = PHX_QUARTER_ROUNDING,
    fund: str = "מקיפה",
) -> list[list[str]]:
    return pensions.phoenix_quarterly_pages(
        moves,
        PHX_QUARTER_DEPOSITS,
        opening=opening,
        rounding=rounding,
        fund=fund,
        end=date(2025, 3, 31),
    )


# --- Clal pension PDFs ---------------------------------------------------------------------------
# The same kinds of reports as Phoenix's, but laid out as pypdf returns Clal's: a line's words and
# letters in visual order (reversed), the money columns as printed ahead of the label, the total
# first, then the severance, the employer's and the member's parts. `_vis` turns reading order
# into that order (and back).

CLAL_FUND = "כלל פנסיה מקיפה"
CLAL_TRACK = "מסלול מנייתי לדוגמה"  # the investment track the yearly report names
CLAL_FEE_REFUND = 'החזר דמי ניהול בגין תשלום דמי סליקה ע"י המעסיק'
CLAL_PARTS = (D("900.00"), D("975.00"), D("1250.00"))  # a deposit's member, employer, severance
CLAL_SALARY = D("15000.00")
CLAL_MOVES = [
    ClalMove("כספים שהעברת לחשבון", (D("20000.00"), D("30000.00"), D("10000.00"))),
    ClalMove(
        "רווחים בניכוי הוצאות ניהול השקעות",
        (D("1500.50"), D("2000.25"), D("800.10")),
        D("0.01"),
    ),
    ClalMove("דמי ניהול שנגבו בשנה זו*", (D("-150.00"), D("-200.00"), D("-60.00"))),
    ClalMove(CLAL_FEE_REFUND, (D("10.00"), D("12.00"), D("0.00"))),
    ClalMove("עלות הביטוח לסיכוני נכות", (D("-90.00"), D("0.00"), D("-120.00"))),
    ClalMove("עלות הביטוח לשארים", (D("-30.00"), D("0.00"), D("-40.00"))),
    ClalMove(
        "עדכון יתרת הכספים בגין הפעלת מנגנון איזון אקטוארי",
        (D("-5.00"), D("-6.00"), D("-3.00")),
    ),
]  # fmt: skip


def clal_deposits(year: int, months: range = range(3, 13)) -> list[tuple[date, str, Parts]]:
    """(deposit day, salary month, parts): a deposit on the 12th for the month before."""
    return [(date(year, m, 12), f"{m - 1:02d}/{year}", CLAL_PARTS) for m in months]


def _clal_yearly(
    year: int = 2023,
    opening: Parts = (D(0), D(0), D(0)),
    moves: list[ClalMove] = CLAL_MOVES,
    deposits: list[tuple[date, str, Parts]] | None = None,
    track: str | None = CLAL_TRACK,
    **layout: Any,
) -> tuple[list[list[str]], Parts]:
    return pensions.clal_yearly(
        moves,
        clal_deposits(year) if deposits is None else deposits,
        year=year,
        opening=opening,
        salary=CLAL_SALARY,
        fund=CLAL_FUND,
        track=track,
        employer=EMPLOYER,
        late=CLAL_PARTS,
        **layout,
    )


def clal_yearly_pages(**kwargs: Any) -> list[list[str]]:
    return _clal_yearly(**kwargs)[0]


def clal_yearly_closing(**kwargs: Any) -> Parts:
    """The balances a yearly report built with these arguments closes at (its parts)."""
    return _clal_yearly(**kwargs)[1]


def clal_yearly_pdf(**kwargs: Any) -> bytes:
    return _pdf(clal_yearly_pages(**kwargs))


CLAL_QUARTER_MOVES = [
    ("רווחים בניכוי הוצאות ניהול השקעות", D(2000)),
    ("דמי ניהול שנגבו בתקופת הדוח", D(-300)),
    ("עלות ביטוח לסיכוני נכות", D(-150)),
    ("עלות ביטוח למקרה מוות", D(-60)),
]


def clal_quarterly_pages(
    year: int = 2023,
    quarter: int = 3,
    opening: D = D(0),
    moves: list[tuple[str, D]] = CLAL_QUARTER_MOVES,
    rounding: D = D(1),
    months: range = range(3, 10),
) -> list[list[str]]:
    return pensions.clal_quarterly_pages(
        moves,
        clal_deposits(year, months),
        year=year,
        quarter=quarter,
        opening=opening,
        salary=CLAL_SALARY,
        employer=EMPLOYER,
        rounding=rounding,
    )


def clal_quarterly_pdf(**kwargs: Any) -> bytes:
    return _pdf(clal_quarterly_pages(**kwargs))


# --- Clal managers' insurance policy PDFs --------------------------------------------------------
# The yearly report of a policy, laid out as pypdf returns it: visual text order like Clal's
# pension reports, eight money columns (the total, then seven parts), a label that wraps onto the
# next line, a date on the line after its balance row, and every date as stored, reversed
# (31.12.2025 is `5202.21.13`; a deposit row's `DD/MM/YY` is `YY/MM/DD` with its digits reversed).

POLICY_TRACK = "מסלול כללי לדוגמה"  # the investment track the report names
# A deposit: the savings parts, and part 7, a dedicated column the deposits fund for the cover.
POLICY_DEPOSIT: PolicyParts = (D("400.00"), D(0), D("700.00"), D("600.00"), D(0), D(0), D("100.00"))
POLICY_MOVES = [
    PolicyMove(POLICY_IN, _policy_parts(30000, 0, 20000, 10000, 0, 0, 0)),
    PolicyMove(POLICY_GAINS, _policy_parts("1100.50", 0, "800.25", "400.10", 0, 0, 0), D("0.01")),
    PolicyMove("דמי ניהול שניגבו בשנה זו*", _policy_parts(-120, 0, -80, -60, 0, 0, 0)),
    PolicyMove(POLICY_COST_PAID, _policy_parts(0, 0, 0, 0, 0, 0, -60)),
    PolicyMove(POLICY_COST_SAVINGS, _policy_parts(-20, 0, 0, 0, 0, 0, 0)),
    PolicyMove(POLICY_COST_PAID, _policy_parts(0, 0, 0, 0, 0, 0, -40)),
]  # fmt: skip


def policy_deposits(year: int, months: range = range(3, 13)) -> list[tuple[date, str, PolicyParts]]:
    """(deposit day, salary month, parts): a deposit on the 10th for the month before."""
    return [(date(year, m, 10), f"{m - 1:02d}/{year % 100:02d}", POLICY_DEPOSIT) for m in months]


def _policy_yearly(
    year: int = 2023,
    opening: PolicyParts = POLICY_ZERO,
    moves: list[PolicyMove] = POLICY_MOVES,
    deposits: list[tuple[date, str, PolicyParts]] | None = None,
    track: str | None = POLICY_TRACK,
    **layout: Any,
) -> tuple[list[list[str]], PolicyParts]:
    return policies.clal_policy_yearly(
        moves,
        policy_deposits(year) if deposits is None else deposits,
        year=year,
        opening=opening,
        track=track,
        employer=EMPLOYER,
        late=POLICY_DEPOSIT,
        **layout,
    )


def policy_yearly_pages(**kwargs: Any) -> list[list[str]]:
    return _policy_yearly(**kwargs)[0]


def policy_yearly_closing(**kwargs: Any) -> PolicyParts:
    """The parts a policy's yearly report built with these arguments closes at."""
    return _policy_yearly(**kwargs)[1]


def policy_yearly_pdf(**kwargs: Any) -> bytes:
    return _pdf(policy_yearly_pages(**kwargs))


def policy_quarterly_pdf() -> bytes:
    return _pdf([[
        _vis('דו"ח רבעוני לפוליסה כלל חברה לביטוח ופיננסים'),
        _vis("תנועות ויתרות כספים בפוליסה"),
        f"{policies.policy_amounts(POLICY_ZERO)} " + _vis("יתרת החיסכון המצטבר ל-"),
    ]])  # fmt: skip


def _policy_second_year() -> bytes:
    """The next year: opens at the first one's closing, deposits stopped, everything moves out."""
    return policy_yearly_pdf(
        year=2024,
        opening=policy_yearly_closing(),
        moves=[POLICY_MOVES[1], POLICY_MOVES[2], POLICY_MOVES[4]],
        deposits=[],
        close_out=True,
    )


def _policy_third_year() -> bytes:
    """The year after: opens at zero, a prior-year adjustment brings a small residual back."""
    return policy_yearly_pdf(
        year=2025,
        adjustment=_policy_parts("120.40", 0, "50.20", "30.10", 0, 0, 0),
        moves=[
            PolicyMove(POLICY_LOSSES, _policy_parts(-3, 0, -2, -1, 0, 0, 0)),
            PolicyMove(
                "דמי ניהול שניגבו בשנה זו*", _policy_parts(-1, 0, "-0.50", "-0.50", 0, 0, 0)
            ),
        ],
        deposits=[],
    )


# --- Phoenix managers' insurance policy ----------------------------------------------------------
# The same template as Clal's, in reading order: the label, seven parts, then the total, all run
# together. The sixth part is the disability cover's: the deposits pay it, the savings never hold
# it, and what it doesn't use is taken out of the gains row's total.


PHX_POLICY_COST = "עלות הביטוח למקרה"
PHX_POLICY_FEE = "דמי ניהול שנגבו בשנה זו"
PHX_POLICY_OUT = "כספים שהעברת מהפוליסה"
PHX_POLICY_WITHDRAWAL = "כספים שמשכת מהפוליסה"
PHX_POLICY_OPENING = _policy_parts(5000, 0, 0, 6000, 8000, 0, 0)
PHX_POLICY_DEPOSIT = (D("500.00"), D("650.00"), D("833.00"), D("120.00"))
PHX_POLICY_MOVES = [
    # 5.60 of the disability deposits is unused: 1,440 - 14.40 - 900 - 520
    PhxPolicyMove(
        POLICY_GAINS, _policy_parts("300.10", 0, 0, "400.20", "500.30", 0, 0), D("-5.60")
    ),
    PhxPolicyMove(PHX_POLICY_FEE, _policy_parts(-50, 0, 0, -60, -70, "-14.40", 0), D("-0.02")),
    PhxPolicyMove(PHX_POLICY_COST, POLICY_ZERO),
    # the covers' totals split the cost differently than their parts: 1 agora off together
    PhxPolicyMove(PHX_POLICY_COST, _policy_parts(0, 0, 0, 0, 0, -900, 0), D("0.30")),
    PhxPolicyMove(PHX_POLICY_COST, _policy_parts(0, 0, 0, 0, 0, -520, 0), D("-0.31")),
]
PHX_POLICY_ADJUSTED: dict[str, Any] = {
    "year": 2023,
    "opening": _policy_parts("11250.10", 0, 0, "14140.20", "18426.30", 0, 0),
    "adjustment": _policy_parts(480, 0, 0, 620, 800, 0, 0),
    "months": range(2, 5),
    "late": None,
    "split_total": True,
    "moves": [
        PhxPolicyMove(POLICY_LOSSES, _policy_parts(-200, 0, 0, -300, "-400.50", 0, 0), D("-1.40")),
        PhxPolicyMove(PHX_POLICY_FEE, _policy_parts(-40, 0, 0, -50, -60, "-3.60", 0)),
        PhxPolicyMove(PHX_POLICY_COST, _policy_parts(0, 0, 0, 0, 0, -225, 0)),
        PhxPolicyMove(PHX_POLICY_COST, _policy_parts(0, 0, 0, 0, 0, -130, 0)),
    ],
}
PHX_POLICY_WITHDRAWN: dict[str, Any] = {
    "year": 2024,
    "opening": _policy_parts("12990.10", 0, 0, "16360.20", "21264.80", 0, 0),
    "months": range(0),
    "late": None,
    "moves": [
        PhxPolicyMove(PHX_POLICY_WITHDRAWAL, _policy_parts(0, 0, 0, 0, -12000, 0, 0)),
        PhxPolicyMove(POLICY_GAINS, _policy_parts(500, 0, 0, 600, 700, 0, 0)),
        PhxPolicyMove(PHX_POLICY_FEE, _policy_parts(-30, 0, 0, -40, -50, 0, 0)),
        PhxPolicyMove(PHX_POLICY_COST, POLICY_ZERO),
    ],
}
PHX_POLICY_MOVED: dict[str, Any] = {
    "year": 2025,
    "opening": _policy_parts("13460.10", 0, 0, "16920.20", "9914.80", 0, 0),
    "months": range(0),
    "late": None,
    "moves": [
        PhxPolicyMove(PHX_POLICY_OUT,
                      _policy_parts("-13340.10", 0, 0, "-16740.20", "-9824.80", 0, 0)),
        PhxPolicyMove(POLICY_LOSSES, _policy_parts(-100, 0, 0, -150, -80, 0, 0)),
        PhxPolicyMove(PHX_POLICY_FEE, _policy_parts(-20, 0, 0, -30, -10, 0, 0)),
    ],
}  # fmt: skip


def phoenix_policy_pages(
    year: int = 2022,
    opening: PolicyParts = PHX_POLICY_OPENING,
    moves: list[PhxPolicyMove] = PHX_POLICY_MOVES,
    months: range = range(1, 13),
    adjustment: PolicyParts | None = None,
    late: date | None = date(2022, 12, 30),
    split_total: bool = False,
) -> list[list[str]]:
    return policies.phoenix_policy_pages(
        moves,
        year=year,
        opening=opening,
        monthly=PHX_POLICY_DEPOSIT,
        salary=D("10000.00"),
        months=months,
        adjustment=adjustment,
        late=late,
        split_total=split_total,
    )[0]


def phoenix_policy_pdf(**kwargs: Any) -> bytes:
    return _pdf(phoenix_policy_pages(**kwargs))


# --- Interactive Brokers: an Activity Flex Query report (XML) ------------------------------------
# A shekel deposit booked days after it was sent (its dateTime before the period), shekels
# converted to dollars with the commission charged in dollars, and an ETF bought on the LSE with
# a rounded price (quantity x price is off the proceeds by a few cents). Empty sections are kept,
# as the report keeps them, plus sections tik doesn't read.
IBKR_ACCOUNT = "U0000001"
IBKR_PERIOD = ("20250601", "20250630")
IBKR_ISIN = "IE00TEST0001"
IBKR_OPENED = "20250602"  # inside the period: the account is younger than the report
IBKR_TRADES: list[dict[str, str]] = [
    {
        "assetCategory": "CASH",
        "symbol": "USD.ILS",
        "description": "USD.ILS",
        "currency": "ILS",
        "tradeDate": "20250604",
        "reportDate": "20250604",
        "settleDateTarget": "20250605",
        "dateTime": "20250604;093000",
        "transactionType": "ExchTrade",
        "buySell": "BUY",
        "quantity": "2500",
        "tradePrice": "3.6",
        "tradeMoney": "9000",
        "proceeds": "-9000",
        "netCash": "0",
        "ibCommission": "-2",
        "ibCommissionCurrency": "USD",
        "taxes": "0",
        "transactionID": "9000001",
        "levelOfDetail": "EXECUTION",
        "exchange": "IDEALFX",
    },
    {
        "assetCategory": "STK",
        "subCategory": "ETF",
        "symbol": "TSTX",
        "isin": IBKR_ISIN,
        "description": "TEST WORLD UCITS ETF",
        "currency": "USD",
        "listingExchange": "LSEETF",
        "tradeDate": "20250605",
        "reportDate": "20250605",
        "settleDateTarget": "20250606",
        "dateTime": "20250605;101500",
        "transactionType": "ExchTrade",
        "buySell": "BUY",
        "quantity": "20",
        "tradePrice": "110.25",
        "tradeMoney": "2205.04",
        "proceeds": "-2205.04",
        "netCash": "-2206.74",
        "ibCommission": "-1.7",
        "ibCommissionCurrency": "USD",
        "taxes": "0",
        "transactionID": "9000002",
        "levelOfDetail": "EXECUTION",
        "exchange": "TRWBUKETF",
    },
]
IBKR_CASH: list[dict[str, str]] = [
    {
        "type": "Deposits/Withdrawals",
        "currency": "ILS",
        "amount": "10000",
        "description": "CASH RECEIPTS / ELECTRONIC FUND TRANSFERS",
        "dateTime": "20250530",
        "reportDate": "20250603",
        "settleDate": "20250530",
        "transactionID": "9000000",
        "levelOfDetail": "DETAIL",
    },
]
IBKR_POSITIONS: list[dict[str, str]] = [
    {
        "assetCategory": "STK",
        "subCategory": "ETF",
        "symbol": "TSTX",
        "isin": IBKR_ISIN,
        "description": "TEST WORLD UCITS ETF",
        "currency": "USD",
        "listingExchange": "LSEETF",
        "position": "20",
        "markPrice": "111.5",
        "positionValue": "2230",
        "side": "Long",
        "reportDate": "20250630",
        "levelOfDetail": "SUMMARY",
    },
]
IBKR_CASH_REPORT: list[dict[str, str]] = [
    {
        "currency": "BASE_SUMMARY",
        "levelOfDetail": "BaseCurrency",
        "startingCash": "0",
        "endingCash": "3069.04",
    },
    {"currency": "ILS", "levelOfDetail": "Currency", "startingCash": "0", "endingCash": "1000"},
    {"currency": "USD", "levelOfDetail": "Currency", "startingCash": "0", "endingCash": "291.26"},
]


def ibkr_flex_xml(
    trades: list[dict[str, str]] = IBKR_TRADES,
    cash: list[dict[str, str]] = IBKR_CASH,
    positions: list[dict[str, str]] = IBKR_POSITIONS,
    cash_report: list[dict[str, str]] = IBKR_CASH_REPORT,
    period: tuple[str, str] = IBKR_PERIOD,
    extra: str = feeds.IBKR_EMPTY_SECTIONS,
) -> bytes:
    return feeds.ibkr_flex_xml(
        trades,
        cash,
        positions,
        cash_report,
        account=IBKR_ACCOUNT,
        opened=IBKR_OPENED,
        period=period,
        generated="20250701;080000",
        owner="Test Owner",
        ils_usd="0.28",
        extra=extra,
    )


# A fund's price history as downloaded from Maya (TASE's disclosure site): UTF-8 with a BOM,
# CRLF, one fund per file, newest day first, the fund number zero-padded to 8 digits, dates
# DD.MM.YYYY, prices in agorot (buy equal to redemption), and columns tik ignores.
MAYA_FUND = "7654321"  # invented
# Oldest first here; the file lists them newest first. Weekdays of March 2024, 100.00 shekels
# growing by 0.0137 each day.
MAYA_DAYS = [date(2024, 3, d) for d in (1, 4, 5, 6, 7, 8, 11, 12, 13, 14)]
MAYA_PRICES = {day: D("10000.00") + D("1.37") * i for i, day in enumerate(MAYA_DAYS)}


def maya_prices_csv(
    fund: str = MAYA_FUND, prices: dict[date, D] = MAYA_PRICES, header: str = MAYA_HEADER
) -> bytes:
    return feeds.maya_prices_csv(fund, prices, header)


# A bond's end-of-day history as downloaded from its page on TASE's site: a title with its name (no
# number anywhere), the range of dates, the header, then newest day first. The adjusted close is
# lower than the raw one, which is what tik reads.
TASE_BOND = "1199982"  # invented
TASE_BOND_NAME = "אגח לדוגמה 0330"
TASE_DAYS = [date(2024, 3, d) for d in (3, 4, 5, 6, 7, 10, 11, 12, 13, 14)]  # Sunday to Thursday
TASE_PRICES = {day: D("101.2500") + D("0.1137") * i for i, day in enumerate(TASE_DAYS)}


def tase_history_csv(
    name: str = TASE_BOND_NAME,
    prices: dict[date, D] = TASE_PRICES,
    header: str = TASE_HISTORY_HEADER,
    short: int = 3,
) -> bytes:
    """The oldest `short` rows leave the last five columns out, as TASE's site can."""
    lines = feeds.tase_history_csv(name, prices, header).split(b"\r\n")
    oldest = range(max(3, len(lines) - 1 - short), len(lines) - 1)  # the last line is empty
    for i in oldest:
        lines[i] = lines[i].removesuffix(b",,,,,")
    return b"\r\n".join(lines)


FUND_AS_OF = "27/11/2026 11:42"


def _csv_text(rows: list[list[str]]) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator="\r\n").writerows(rows)
    return out.getvalue()


def tase_mutual_funds_csv(rows: list[list[str]] | None = None) -> bytes:
    """Maya's mutual-funds download: BOM, one header row, a comma list of features in one cell,
    a blank fee, "Exempt", a blank rates date and a reverse-exposure fund."""
    from tik.marketdata.fund_catalog import MUTUAL_HEADER

    def fund(
        *,
        name: str,
        number: str,
        share: str,
        fx: str,
        cls: tuple[str, str, str],
        features: str,
        mgmt: str,
        trustee: str,
        rates: str,
        dist: str,
    ) -> list[str]:
        r = [""] * len(MUTUAL_HEADER)
        for col, value in {
            "Fund Name": name,
            "Fund Number": number,
            "Exposure Profile Share": share,
            "Exposure Profile FX": fx,
            "Classification Major": cls[0],
            "Classification Main": cls[1],
            "Classification Secondary": cls[2],
            "Features": features,
            "Manager Name": "Invented Managers",
            "Management Fee": mgmt,
            "Trustee Fee": trustee,
            "Rates As Of": rates,
            "Underlying Assets": "Invented index",
            "Distribution Commission": dist,
            "Asset Value": "123.4",
        }.items():
            r[MUTUAL_HEADER.index(col)] = value
        return r

    default = [
        fund(
            name="Invented Stocks",
            number="9000001",
            share="4",
            fx="A",
            cls=("Foreign Shares", "FX Geographical Stocks", "Global"),
            features="Unlimited, foreign securities,Tracking fund, by investment policy",
            mgmt="0.190",
            trustee="0.0070",
            rates="25/11/2026",
            dist="0.35%",
        ),
        fund(
            name="Invented Money",
            number="9000002",
            share="0",
            fx="0",
            cls=("Money Market Fund", "Shekel", ""),
            features="",
            mgmt="0.100",
            trustee="0.0200",
            rates="26/11/2026",
            dist="Exempt",
        ),
        fund(
            name="Invented Short",
            number="9000003",
            share="2",
            fx="0",
            cls=("Leveraged and Strategic", "Leveraged, High-Risk", ""),
            features="Leveraged,Reverse exposure fund, by investment policy ",
            mgmt="",
            trustee="",
            rates="",
            dist="",
        ),
    ]
    return (
        "\ufeff" + _csv_text([MUTUAL_HEADER, *(rows if rows is not None else default)])
    ).encode()


def _listing_csv(title: str, header: list[str], rows: list[list[str]], as_of: str) -> bytes:
    return ("\ufeff" + _csv_text([[title], [f"As of {as_of}"], header, *rows])).encode()


def tase_etfs_csv(rows: list[list[str]] | None = None) -> bytes:
    """Market.tase.co.il's ETF download: a title, an "As of" line, a header with trailing spaces,
    zero-padded numbers, a two-character exposure profile, one classification string."""
    from tik.marketdata.fund_catalog import ETF_HEADER

    def etf(number: str, profile: str, cls: str, features: str, mgmt: str, load: str) -> list[str]:
        r = [""] * len(ETF_HEADER)
        for col, value in {
            "Full Name": "Invented ETF",
            "Security No": number,
            "Underlying Asset": "Invented index",
            "Exposure profile": profile,
            "Classification": cls,
            "Fund Features": features,
            "Sales Load": load,
            "Distribution Commission": "Exempt",
            "ISIN ": "IL0009000011",
            "Management Fee (%)": mgmt,
        }.items():
            r[ETF_HEADER.index(col)] = value
        return r

    default = [
        etf(
            "09100001",
            "4A",
            "Israeli Shares - Stocks, General - Invented Index",
            "Tracking fund, by investment policy",
            "0.050",
            "0.000",
        ),
        etf(
            "09100002",
            "60",
            "Leveraged - Short Leveraged, High-Risk - Stocks in Israel",
            "Leveraged,Tracking fund, by investment policy,Reverse exposure fund, by investment "
            "policy,Reverse exposure fund, by investment policy ",
            "",
            "0.000",
        ),
    ]
    return _listing_csv(
        "Invented ETFs", ETF_HEADER, rows if rows is not None else default, FUND_AS_OF
    )


def tase_foreign_etfs_csv(rows: list[list[str]] | None = None) -> bytes:
    """Market.tase.co.il's foreign-ETF download: no fees, no exposure profile."""
    from tik.marketdata.fund_catalog import FOREIGN_ETF_HEADER as H

    def foreign(number: str, cls: str, manager: str, isin: str) -> list[str]:
        r = [""] * len(H)
        for col, value in {
            "Name": "Invented Foreign ETF",
            "Security No": number,
            "Classification": cls,
            "Underlying Asset": "Invented World Index",
            "Fund Mng.": manager,
            "ISIN ": isin,
        }.items():
            r[H.index(col)] = value
        return r

    default = [
        foreign(
            "09200001",
            "Foreign Shares-FX Geographical Stocks-Global",
            "INVENTED IRLND",
            "IE00INVENTED1",
        ),
    ]
    return _listing_csv(
        "Invented Foreign ETFs", H, rows if rows is not None else default, FUND_AS_OF
    )


def _hebrew_list(
    header: list[str], name_col: str, number_col: str, names: dict[str, str], title: str | None,
    extra: dict[str, str],
) -> bytes:  # fmt: skip
    rows = []
    for number, name in names.items():
        row = [""] * len(header)
        for col, value in {name_col: name, number_col: number, **extra}.items():
            row[header.index(col)] = value
        rows.append(row)
    top = [] if title is None else [[title], [f"נכון ל- {FUND_AS_OF}"]]
    return ("\ufeff" + _csv_text([*top, header, *rows])).encode()


def tase_mutual_funds_he_csv(names: dict[str, str] | None = None) -> bytes:
    """Maya's mutual-funds list from its Hebrew page: the same funds, dates with dots, names with
    a direction mark."""
    from tik.marketdata.fund_catalog import MUTUAL_HEADER_HE as H

    default = {
        "9000001": "קרן מניות חו''ל מומצאת 25",
        "9000002": "כספית מומצאת",
        "9000003": "MTF\u200f מח קרן מומצאת",
    }
    return _hebrew_list(H, "שם הקרן", "מס' קרן", default if names is None else names, None,
                        {"תאריך נכונות": "26.11.2026"})  # fmt: skip


def tase_etfs_he_csv(names: dict[str, str] | None = None) -> bytes:
    """Market.tase.co.il's ETF list from its Hebrew page: gershayim as two apostrophes."""
    from tik.marketdata.fund_catalog import ETF_HEADER_HE as H

    default = {"09100001": "תעודת סל מומצאת (4A) ת''א 125", "09100002": "ABC סל (S&P 500 (60"}
    return _hebrew_list(H, "שם מלא", "מס' ני''ע", default if names is None else names,
                        "קרנות סל מומצאות", {})  # fmt: skip


def tase_foreign_etfs_he_csv(names: dict[str, str] | None = None) -> bytes:
    """Market.tase.co.il's foreign-ETF list from its Hebrew page."""
    from tik.marketdata.fund_catalog import FOREIGN_ETF_HEADER_HE as H

    default = {"09200001": "מומצא.חוץ עולם"}
    return _hebrew_list(H, "שם", "מס' ני''ע", default if names is None else names,
                        "קרנות חוץ מומצאות", {})  # fmt: skip


# --- Pensia-net / Gemel-net track files (invented tracks, months and values) -----------------

TRACK_HEADER_TAIL = (
    "DEPOSITS,WITHDRAWLS,INTERNAL_TRANSFERS,NET_MONTHLY_DEPOSITS,TOTAL_ASSETS,"
    "AVG_ANNUAL_MANAGEMENT_FEE,AVG_DEPOSIT_FEE,MONTHLY_YIELD,YEAR_TO_DATE_YIELD"
)
TRACK_HEADER_YIELDS = (
    "YIELD_TRAILING_3_YRS,YIELD_TRAILING_5_YRS,AVG_ANNUAL_YIELD_TRAILING_3YRS,"
    "AVG_ANNUAL_YIELD_TRAILING_5YRS,STANDARD_DEVIATION,ALPHA,SHARPE_RATIO,LIQUID_ASSETS_PERCENT,"
    "STOCK_MARKET_EXPOSURE,FOREIGN_EXPOSURE,FOREIGN_CURRENCY_EXPOSURE,MANAGING_CORPORATION_LEGAL_ID"
)
PENSIA_HEADER = (
    "FUND_ID,FUND_NAME,PARENT_COMPANY_ID,PARENT_COMPANY_NAME,FUND_CLASSIFICATION,"
    "CONTROLLING_CORPORATION,MANAGING_CORPORATION,REPORT_PERIOD,INCEPTION_DATE,"
    f"{TRACK_HEADER_TAIL},ACTUARIAL_ADJUSTMENT,{TRACK_HEADER_YIELDS}"
)
GEMEL_HEADER = (
    "FUND_ID,FUND_NAME,FUND_CLASSIFICATION,CONTROLLING_CORPORATION,MANAGING_CORPORATION,"
    "REPORT_PERIOD,INCEPTION_DATE,TARGET_POPULATION,SPECIALIZATION,SUB_SPECIALIZATION,"
    f"{TRACK_HEADER_TAIL},{TRACK_HEADER_YIELDS}"
)

# id -> (name, classification, controlling corporation, managing corporation)
PENSIA_TRACKS = {
    1001: ("מסלול כללי לדוגמה", "קרנות חדשות", "תאגיד שליטה א", "חברה מנהלת א"),
    1002: ("מסלול מנייתי לדוגמה", "קרנות חדשות", "תאגיד שליטה א", "חברה מנהלת א"),
}
# id -> (name, classification, controlling, managing, target population, specialization, sub)
GEMEL_TRACKS = {
    2001: ("גמל כללי לדוגמה", "קופות גמל", "תאגיד שליטה ב", "חברה מנהלת ב", "כלל האוכלוסייה",
           "מניות", "חו\"ל"),
    2002: ("גמל להשקעה לדוגמה", "קופות גמל להשקעה", "תאגיד שליטה ב", "חברה מנהלת ב",
           "כלל האוכלוסייה", "", ""),
}  # fmt: skip
# (id, yyyymm) -> monthly return %, total assets (millions), management fee %, deposit fee %,
# stock exposure, foreign exposure, FX exposure (millions); "" is a blank cell (unknown)
PENSIA_2023 = {
    (1001, 202311): ("1.23", "1500.5", "0.22", "1.5", "600.2", "300.1", "150.05"),
    (1001, 202312): ("-0.45", "1510.75", "0.22", "1.5", "605", "301", "150.5"),
    (1002, 202311): ("", "800.4", "0.3", "", "400.2", "", ""),
    (1002, 202312): ("0.1", "805", "0.3", "1.2", "402.5", "100.25", "50"),
}
PENSIA_2024 = {
    (1001, 202401): ("2.5", "1530.1", "0.22", "1.5", "615", "305", "152"),
    (1001, 202402): ("-1.07", "1525", "0.21", "1.5", "610.5", "303", "151"),
    (1002, 202401): ("0.0", "810", "0.3", "1.2", "405", "101", "50.5"),
    (1002, 202402): ("0.33", "812.4", "0.3", "1.2", "406.2", "101.5", "51"),
}
GEMEL_2023 = {
    (2001, 202312): ("0.8", "300.5", "0.7", "", "150.25", "90.5", "45"),
    (2002, 202312): ("-0.2", "120", "0.9", "0", "", "", ""),
}
GEMEL_2024 = {
    (2001, 202401): ("1.1", "305", "0.7", "", "152", "91", "45.5"),
    (2001, 202402): ("0.25", "306.5", "0.7", "", "153", "91.5", "46"),
    (2002, 202401): ("0.4", "121", "0.9", "0", "50", "20", "10"),
}
TRACK_INCEPTIONS = ("38353", "01/05/2006", "2007-03-01T00:00:00")  # a serial, dd/mm/yyyy, ISO


def _track_cells(
    header: str, dataset: str, key: tuple[int, int], values: tuple[str, ...], last: str
) -> list[str]:
    track, month = key
    if dataset == "pensia":
        name, cls, control, manage = PENSIA_TRACKS[track]
        meta = {"FUND_NAME": name, "PARENT_COMPANY_ID": "7", "PARENT_COMPANY_NAME": "קבוצה לדוגמה",
                "FUND_CLASSIFICATION": cls, "CONTROLLING_CORPORATION": control,
                "MANAGING_CORPORATION": manage}  # fmt: skip
    else:
        name, cls, control, manage, population, special, sub = GEMEL_TRACKS[track]
        meta = {"FUND_NAME": name, "FUND_CLASSIFICATION": cls, "CONTROLLING_CORPORATION": control,
                "MANAGING_CORPORATION": manage, "TARGET_POPULATION": population,
                "SPECIALIZATION": special, "SUB_SPECIALIZATION": sub}  # fmt: skip
    ret, assets, mgmt, dep, stock, foreign, fx = values
    cells = {
        **meta,
        "FUND_ID": str(track),
        "REPORT_PERIOD": str(month),
        "INCEPTION_DATE": TRACK_INCEPTIONS[track % 3],
        "DEPOSITS": "10.5",
        "WITHDRAWLS": "-4.25",
        "INTERNAL_TRANSFERS": "0",
        "NET_MONTHLY_DEPOSITS": "6.25",
        "TOTAL_ASSETS": assets,
        "AVG_ANNUAL_MANAGEMENT_FEE": mgmt,
        "AVG_DEPOSIT_FEE": dep,
        "MONTHLY_YIELD": ret,
        "YEAR_TO_DATE_YIELD": "3.5",
        "ACTUARIAL_ADJUSTMENT": "0.1",
        "STANDARD_DEVIATION": "4.2",
        "ALPHA": "-0.3",
        "SHARPE_RATIO": "",
        "STOCK_MARKET_EXPOSURE": stock,
        "FOREIGN_EXPOSURE": foreign,
        "FOREIGN_CURRENCY_EXPOSURE": fx,
        "MANAGING_CORPORATION_LEGAL_ID": "510000000",
        last: str(month // 100) if last == "REPORTING_YEAR" else "27/11/2026",
    }
    return [cells.get(name, "") for name in [*header.split(","), last]]


def tracks_csv(
    dataset: str,
    rows: dict[tuple[int, int], tuple[str, ...]],
    last: str = "REPORTING_YEAR",
    encoding: str = "utf-8-sig",
    header: str | None = None,
) -> bytes:
    """A Pensia-net (`dataset` "pensia") or Gemel-net ("gemel") CSV: one header row, one row per
    track and month; `last` is the final column (REPORTING_YEAR, or CURRENT_DATE in the newest
    file, which is Windows-1255 with no BOM)."""
    base = (
        header if header is not None else (PENSIA_HEADER if dataset == "pensia" else GEMEL_HEADER)
    )
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow([*base.split(","), last])
    for key, values in rows.items():
        writer.writerow(_track_cells(base, dataset, key, values, last))
    return out.getvalue().encode(encoding)


# The ten main classes (group 2), as shares of 100 (percent points) per track and month
MIX_MAIN = (
    (4701, 'אג"ח ממשלתי סחיר', "20.5"),
    (4703, 'אג"ח קונצרני סחיר', "10.25"),
    (4704, 'אג"ח קונצרני לא סחיר', "5"),
    (4705, "מניות", "30.75"),
    (4706, "פיקדונות", "2"),
    (4707, "הלוואות", "3"),
    (4708, "מזומן", "4.5"),
    (4709, "קרנות נאמנות", "6"),
    (4710, "נכסים אחרים", "1"),
    (4712, 'אג"ח מיועדות', "17"),
)
# The exposures (group 1000), as shares of the track's assets: not part of the 100%. The stock
# exposure is larger than the stocks line, as in a track that gets its stocks through derivatives
MIX_EXPOSURE = (
    (4751, "חשיפה למניות", "45"),
    (4752, 'חשיפה לחו"ל', "35.5"),
    (4761, 'חשיפה למט"ח', "15.25"),
)
MIX_TRACKS = {1001: (50, "קרן פנסיה לדוגמה"), 1002: (50, "קרן פנסיה לדוגמה")}


def _mix_row(track: int, month: int, code: int, name: str, group: int, group_name: str,
             amount: str, pct: str) -> str:  # fmt: skip
    fund, fund_name = MIX_TRACKS[track]
    return (
        f"<ROW><ID_KRN>{fund}</ID_KRN><SHM_KRN>{fund_name}</SHM_KRN>"
        f"<ID_MASLUL_RISHUY>{track}</ID_MASLUL_RISHUY><TKF_DIVUACH>{month}</TKF_DIVUACH>"
        f"<ID_SUG_NECHES>{code}</ID_SUG_NECHES><SHM_SUG_NECHES>{name}</SHM_SUG_NECHES>"
        f"<ID_SUG_NECHES_KVUTZA>{group}</ID_SUG_NECHES_KVUTZA>"
        f"<KVUTZAT_NECHASIM>{group_name}</KVUTZAT_NECHASIM>"
        f"<SCHUM_SUG_NECHES>{amount}</SCHUM_SUG_NECHES><ACHUZ_SUG_NECHES>{pct}</ACHUZ_SUG_NECHES>"
        "</ROW>"
    )


def pensia_mix_xml(
    month: int = 202312, tracks: tuple[int, ...] = (1001, 1002), main: Any = MIX_MAIN
) -> bytes:
    """Pensia-net's asset-mix XML for one month: the 10 main classes per track, a traded
    split (group 3), an Israel/abroad split (group 4) and the exposures (group 1000), and one
    empty ROW."""
    rows = []
    for track in tracks:
        for code, name, pct in main:
            amount = f"{D(pct) * 1000:.1f}"
            rows.append(_mix_row(track, month, code, name, 2, "עשרת הסוגים העיקריים", amount, pct))
        rows.append(_mix_row(track, month, 5001, "סחיר", 3, "סחיר ולא סחיר", "70000", "70"))
        rows.append(_mix_row(track, month, 5002, "לא סחיר", 3, "סחיר ולא סחיר", "30000", "30"))
        rows.append(_mix_row(track, month, 5101, "בישראל", 4, 'ישראל וחו"ל', "80000", "80"))
        rows.append(_mix_row(track, month, 5102, 'בחו"ל', 4, 'ישראל וחו"ל', "20000", "20"))
        for code, name, pct in MIX_EXPOSURE:
            amount = f"{D(pct) * 1000:.1f}"
            rows.append(_mix_row(track, month, code, name, 1000, "חשיפות", amount, pct))
    rows.insert(3, "<ROW/>")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<ROWSET><DESCRIPTION></DESCRIPTION>'
        + "".join(rows)
        + "</ROWSET>\n"
    ).encode()


# The Tax Authority's deals export: an HTML table saved as .xls. A whole sale; one of two halves;
# one of three thirds (0.999); a quarter sold alone; two halves of which one isn't at a market
# price; and one the Tax Authority put at more than was declared.
DEAL_COLUMNS = ["גוש חלקה", "יום מכירה", 'תמורה מוצהרת בש"ח', 'שווי מכירה בש"ח', "מהות",
                "חלק נמכר", "ישוב", "שנת בניה", "שטח", "חדרים"]  # fmt: skip
FLAT_KIND = "דירה בבית קומות"


def _deal(parcel: str, day: str, price: str, share: str, built: str, area: str, rooms: str,
          value: str | None = None, kind: str = FLAT_KIND) -> list[str]:  # fmt: skip
    return [parcel, day, price, value or price, kind, share, "חיפה", built, area, rooms]


DEALS = [
    _deal("10001-0020-003", "12/05/2024", "1,400,000", "1.000", "1985", "70", "3"),
    *[_deal("10001-0021-005", "03/06/2024", "770,000", "0.500", "1975", "70", "3")] * 2,
    *[_deal("10001-0022-001", "20/02/2024", "560,000", "0.333", "", "70", "3.5")] * 3,
    _deal("10002-0007-002", "10/09/2023", "365,000", "0.250", "1990", "73", ""),
    _deal("10002-0011-009", "15/01/2024", "800,000", "0.500", "1968", "80", "4"),
    _deal("10002-0011-009", "15/01/2024", "200,000", "0.500", "1968", "80", "4"),
    _deal("10003-0001-014", "07/07/2024", "1,650,000", "1.000", "2004", "75", "3", "1,720,000",
          "דירת גן"),
]  # fmt: skip


# Another export: sales near the demo's flat (`tik.demo.homes.FLAT_PARCEL`), written in the order
# the site gives them. The second and the third are in its building, the third the flat itself.
BUILDING_DEALS = [
    [*row[:6], "באר שבע", *row[7:]]
    for row in (
        _deal("990001-0030-002", "02/09/2024", "960,000", "1.000", "1992", "66", "3"),
        _deal("990001-0012-009", "11/08/2024", "880,000", "1.000", "1988", "60", "3"),
        _deal("990001-0012-005", "14/03/2024", "890,000", "1.000", "1988", "64", "3"),
        _deal("990002-0004-000", "20/01/2024", "930,000", "1.000", "1979", "62", "3"),
    )
]


def tax_deals_xls(
    rows: list[list[str]] = DEALS,
    columns: list[str] = DEAL_COLUMNS,
    count: int | None = None,
    search: dict[str, str] | None = None,
) -> bytes:
    """`count`: what the file says it has (the rows' number when not given)."""
    if search is None:
        search = {"סוג נכס": "דירה", "מתאריך": "01/01/2023", "עד תאריך": "31/12/2024",
                  "ישוב": "חיפה", "רחוב": "הדוגמה"}  # fmt: skip
    above = "".join(f"<tr><td>{k}:</td><td>{v}</td></tr>" for k, v in search.items())
    head = "".join(f"<th>{c}</th>" for c in columns)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>\n" for r in rows)
    return (
        "\ufeff<html><head><meta charset='utf-8'><style>td {mso-number-format: '@'}</style></head>"
        f"<body dir='rtl'><table>{above}</table>"
        f"<div>מספר תוצאות: {len(rows) if count is None else count}</div>\n"
        f"<table border='1'><tr>{head}</tr>\n{body}</table></body></html>\n"
    ).encode()


FILES = {
    "otsar_transactions.xls": otsar_transactions_xls,
    "otsar_transactions_extended.xls": lambda: otsar_transactions_xls(OTSAR_TXS_EXTENDED),
    "otsar_holdings.xlsx": otsar_holdings_xlsx,
    # Its own file: the plain one agrees with otsar_transactions.xls, which the e2e seed imports.
    "otsar_holdings_wide.xlsx": lambda: otsar_holdings_xlsx(wide=True),
    "otsar_statement.xls": otsar_statement_xls,
    "excellence_transactions.xlsx": excellence_transactions_xlsx,
    "excellence_holdings.xlsx": excellence_holdings_xlsx,
    "excellence_foreign.xlsx": lambda: excellence_transactions_xlsx(EXC_FOREIGN_TXS),
    "excellence_switch.xlsx": lambda: excellence_transactions_xlsx(EXC_SWITCH_TXS),
    "excellence_end_of_day.xlsx": excellence_end_of_day_xlsx,
    "spark_transactions.xlsx": spark_transactions_xlsx,
    "spark_holdings.xlsx": spark_holdings_xlsx,
    "kraken_ledgers.zip": kraken_zip,
    "phoenix_yearly.pdf": phoenix_yearly_pdf,
    # The older yearly layouts: a restated opening, the employer's name first, a day and two
    # figures per deposit.
    "phoenix_yearly_restated.pdf": partial(phoenix_yearly_pdf, adjustment=PHX_ADJUSTMENT),
    "phoenix_yearly_employer.pdf": partial(phoenix_yearly_pdf, employer=PHX_EMPLOYER),
    "phoenix_yearly_short.pdf": partial(phoenix_yearly_pdf, short_deposits=True),
    "phoenix_current.pdf": phoenix_current_pdf,
    "phoenix_quarterly.pdf": phoenix_quarterly_pdf,
    "phoenix_policy_yearly.pdf": phoenix_policy_pdf,
    "phoenix_policy_adjusted.pdf": lambda: phoenix_policy_pdf(**PHX_POLICY_ADJUSTED),
    "phoenix_policy_withdrawal.pdf": lambda: phoenix_policy_pdf(**PHX_POLICY_WITHDRAWN),
    "phoenix_policy_transfer_out.pdf": lambda: phoenix_policy_pdf(**PHX_POLICY_MOVED),
    "clal_yearly.pdf": clal_yearly_pdf,
    "clal_quarterly.pdf": clal_quarterly_pdf,
    "clal_policy_yearly.pdf": policy_yearly_pdf,
    "clal_policy_transfer_out.pdf": _policy_second_year,
    "clal_policy_residual.pdf": _policy_third_year,
    "clal_policy_quarterly.pdf": policy_quarterly_pdf,
    "otsar_mortgage.pdf": mortgage_pdf,
    # A year whose notices are all due by now, for the browser test of the missing ones.
    "otsar_mortgage_2024.pdf": partial(mortgage_pdf, year=2024),
    "otsar_mortgage_notice.pdf": partial(mortgage_notice_pdf, 5, 2031, D("1320.45"), D("3.10")),
    "otsar_mortgage_older.pdf": partial(mortgage_pdf, year=2030, older=True),
    "tax_deals.xls": tax_deals_xls,
    "tax_deals_building.xls": lambda: tax_deals_xls(BUILDING_DEALS),
    "ibkr_flex.xml": ibkr_flex_xml,
    "maya_fund_prices.csv": maya_prices_csv,
    "tase_bond_prices.csv": tase_history_csv,
    "tase_mutual_funds.csv": tase_mutual_funds_csv,
    "tase_etfs.csv": tase_etfs_csv,
    "tase_foreign_etfs.csv": tase_foreign_etfs_csv,
    "tase_mutual_funds_he.csv": tase_mutual_funds_he_csv,
    "tase_etfs_he.csv": tase_etfs_he_csv,
    "tase_foreign_etfs_he.csv": tase_foreign_etfs_he_csv,
    "pensia_tracks_2023.csv": lambda: tracks_csv("pensia", PENSIA_2023),
    "pensia_tracks_2024.csv": lambda: tracks_csv("pensia", PENSIA_2024, "CURRENT_DATE", "cp1255"),
    "gemel_tracks_2023.csv": lambda: tracks_csv("gemel", GEMEL_2023),
    "gemel_tracks_2024.csv": lambda: tracks_csv("gemel", GEMEL_2024, "CURRENT_DATE", "cp1255"),
    "pensia_asset_mix.xml": pensia_mix_xml,
}


def _s(value: D) -> str:
    return format(value.normalize() if value == value.to_integral() else value, "f")


def expected() -> dict[str, Any]:
    """Expected parse results, written by hand from the invented data (never parser output)."""
    otsar_types = {
        "BUY": OTSAR_TXS[0].net + OTSAR_TXS[1].net,
        "SELL": OTSAR_TXS[2].net,
        "FEE_CUSTODY": OTSAR_TXS[3].net + OTSAR_TXS[6].net,
        "SECURITY_TRANSFER_OUT": OTSAR_TXS[4].net,
        "FEE_OTHER": OTSAR_TXS[5].net,
    }
    spark_types = {
        "CASH_DEPOSIT": D("5000.00"),
        "BUY": D("-3704.50"),
        "FEE_MGMT": D("-15.90"),
        "FEE_ACCOUNT": D("-3.00"),
        "UNKNOWN": D("1.00"),
        "CASH_WITHDRAWAL": D("-500.00"),
    }
    return {
        "otsar_transactions.xls": {
            "institution": "otsar", "report_kind": "transactions",
            "external_account_no": f"{OTSAR_BRANCH}-{OTSAR_ACCOUNT}",
            "period": ["2025-01-01", "2025-06-30"], "as_of": "2025-07-01",
            "row_count": len(OTSAR_TXS),
            "sums_by_type": {k: _s(v) for k, v in otsar_types.items()},
            "column_totals": {"commission": "40", "custody_fee": "15", "tax_il": "13.62",
                              "tax_foreign": "0"},
            "date_samples": {sheets.serial(date(2025, 1, 5)): "2025-01-05"},
        },
        "otsar_transactions_extended.xls": {
            "institution": "otsar", "report_kind": "transactions",
            "external_account_no": f"{OTSAR_BRANCH}-{OTSAR_ACCOUNT}",
            "period": ["2025-01-01", "2025-06-30"], "as_of": "2025-07-01",
            # 4 pending/expiry rows and 4 exchange/cancel rows cancel out.
            "row_count": len(OTSAR_TXS_EXTENDED) - 8,
            "sums_by_type_and_currency": {
                "BUY/ILS": "-18205",  # -(1500+5) - 6000 - 10000 - 500 - 200
                "SELL/ILS": "13312.66",  # 2407.66 + 4040 + 6120 + 520 + 225
                "FEE_CUSTODY/ILS": "-16.28",
                "SECURITY_TRANSFER_OUT/ILS": "-25",
                "FEE_OTHER/ILS": "-10",
                "INTEREST/ILS": "6.1",
                "INTERNAL_TRANSFER/ILS": "-3",  # the giver's fees; the receiver has no money
                "BUY/USD": "-1782.5",  # -800 - 982.5
                "SELL/USD": "1878.5",  # (880 - 1.5) + 1000
                "DIVIDEND/USD": "9",  # 12 - 3 withheld
                "TAX_REFUND/USD": "2.25",  # 1.5 + 0 + 0.75
                "INTEREST/USD": "4.2",
            },
            "column_totals": {"commission": "43.5", "custody_fee": "16", "tax_il": "13.62",
                              "tax_foreign": "3"},
            "date_samples": {sheets.serial(date(2025, 1, 5)): "2025-01-05"},
        },
        "otsar_holdings.xlsx": {
            "institution": "otsar", "report_kind": "holdings",
            "external_account_no": f"{OTSAR_BRANCH}-{OTSAR_ACCOUNT}", "as_of": "2025-06-30",
            "quantities": {num: _s(q) for _, num, _, q, _, _ in OTSAR_HOLDINGS},
            "value_ils": "4620", "checking_balance": _s(CHECKING_BALANCE),
        },
        "otsar_holdings_wide.xlsx": {
            "institution": "otsar", "report_kind": "holdings",
            "external_account_no": f"{OTSAR_BRANCH}-{OTSAR_ACCOUNT}", "as_of": "2025-06-30",
            "quantities": {
                **{num: _s(q) for _, num, _, q, _, _ in OTSAR_HOLDINGS},
                **{num: _s(q) for _, (num, _), q, _ in OTSAR_WIDE_ILS},
                **{num: _s(q) for _, (num, _), _, _, q, _, _ in OTSAR_WIDE_USD},
            },
            # 4620 (fund groups) + 10150 + 1000 (shekel bond, tracker)
            # + (2925 + 5403) * 3.5 (dollar bond per 100, ETF)
            "value_ils": "44918", "checking_balance": _s(CHECKING_BALANCE),
        },
        "otsar_statement.xls": {
            "institution": "otsar", "report_kind": "holdings",
            "external_account_no": f"{OTSAR_BRANCH}-{OTSAR_ACCOUNT}", "as_of": "2025-06-30",
            "quantities": {num: _s(q) for _, num, _, q, _, _, _, _ in OTSAR_STATEMENT},
            "value_ils": "25222.5",
        },
        "excellence_transactions.xlsx": {
            "institution": "excellence", "report_kind": "transactions",
            "external_account_no": EXC_ACCOUNT, "period": ["2025-04-01", "2025-06-30"],
            "as_of": "2025-06-30", "row_count": len(EXC_TXS),
            "sums_by_type": {"CASH_DEPOSIT": "10000", "BUY": "-1507", "INTEREST": "9.37",
                             "UNKNOWN": "310"},
            "unknown_actions": [["מכירה", None]],
        },
        "excellence_foreign.xlsx": {
            "institution": "excellence", "report_kind": "transactions",
            "external_account_no": EXC_ACCOUNT, "period": ["2025-04-01", "2025-06-30"],
            "as_of": "2025-06-30", "row_count": 4,
            "sums_by_type_and_currency": {
                "CASH_DEPOSIT/ILS": "20000", "FX_CONVERSION/ILS": "-18685",
                "FX_CONVERSION/USD": "5050", "BUY/USD": "-5007.5",
            },
            "usd_left_over": "42.5",  # 5050 bought - 5000 cost - 7.50 commission, once
        },
        "excellence_switch.xlsx": {
            "institution": "excellence", "report_kind": "transactions",
            "external_account_no": EXC_ACCOUNT, "period": ["2025-04-01", "2025-06-30"],
            "as_of": "2025-06-30", "row_count": 20,
            "sums_by_type_and_currency": {
                "CASH_DEPOSIT/ILS": "50000",
                "BUY/USD": "-2208.5",  # -(500 + 2) - (200 + 2) - (1200 + 2.50) - (300 + 2)
                "FX_CONVERSION/ILS": "-7180",  # 3700 + 2400 + 1080
                "FX_CONVERSION/USD": "1997.67",  # 1000 + 697.67 + 300
                "FX_CONVERSION/EUR": "-44",  # 600 - 644
                "BUY/EUR": "-503",
                "SELL/EUR": "547",  # 550 - 3
                "SELL/USD": "768",  # 770 - 2
                "INTEREST/ILS": "16.5",  # (20 - 5) - (20 - 5) + (22 - 5.50)
                "FEE_OTHER/USD": "-1.5",
            },
            "cash_left": {"EUR": "0", "USD": "555.67"},
            "warnings": 2,  # the trade without settlement rows, the skipped tax-shield rows
        },
        "excellence_end_of_day.xlsx": {
            "institution": "excellence", "report_kind": "holdings",
            "external_account_no": EXC_ACCOUNT, "as_of": "2025-06-30",
            "quantities": {EXC_STOCK[0]: "8", SYNF[0]: "50"},
            "cash": {"ILS": "1315", "USD": "42.5"},
        },
        "excellence_holdings.xlsx": {
            "institution": "excellence", "report_kind": "holdings",
            "external_account_no": EXC_ACCOUNT, "as_of": "2025-06-30",
            "quantities": {EXC_STOCK[0]: "8", EXC_FOREIGN: "5"},
            "foreign_securities": [EXC_FOREIGN], "cash": "8000",
        },
        "spark_transactions.xlsx": {
            "institution": "spark", "report_kind": "transactions", "external_account_no": None,
            "row_count": len(SPARK_TXS),
            "sums_by_type": {k: _s(v) for k, v in spark_types.items()},
            "unknown_actions": [["שונות מזומן בשח", "התאמה"]], "commission": "2.5",
        },
        "spark_holdings.xlsx": {
            "institution": "spark", "report_kind": "holdings", "external_account_no": None,
            "quantities": {SPARK_FUND[0]: "30"}, "value_ils": "3750",
        },
        "kraken_ledgers.zip": {
            "institution": "kraken", "report_kind": "transactions", "external_account_no": None,
            "period": ["2025-01-01", "2025-06-30"], "as_of": "2025-04-01", "row_count": 6,
            "sums_by_type": {"CASH_DEPOSIT": "597", "CRYPTO_BUY": "-303", "STAKING_REWARD": "0",
                             "INTERNAL_TRANSFER": "0"},
            "commission": "6", "quantities": {"BTC": "0.0031262245"},
            "value_dates": {"LTX008": "2025-04-01"}, "skipped_fee_rows": 1,
        },
        "phoenix_yearly.pdf": {
            "institution": "phoenix", "report_kind": "transactions", "external_account_no": None,
            "period": ["2024-01-01", "2024-12-31"], "account_name": PHX_FUND,
            "track_name": PHX_TRACK,
            "statement": {"opening": "100000", "closing": "184832", "rounded": False},
            # 12 deposits, the transfer, 12 monthly fees, 12 + 12 insurance, 2 at the year's end
            "row_count": 51,
            "sums_by_type": {"CASH_DEPOSIT": "74992",  # 12 x 4,166 + the 25,000 transfer
                             "FEE_MGMT": "-1200", "INSURANCE": "-840",  # 600 + 240
                             "FUND_RETURN": "11880"},  # 12,000 gains - 120 actuarial
            # Dated by estimate: the report gives only its year, the fund didn't open empty.
            "estimated": [["כספים שהעברת לחשבון", "25000", "2024-07-01", "mid-period"]],
        },
        # The older layouts: the same year and movements. The restated year opens at the updated
        # balance (100,000 + 1,000 + 500), so it also closes 1,500 higher; its adjustment is no row.
        "phoenix_yearly_restated.pdf": {
            "institution": "phoenix", "report_kind": "transactions", "external_account_no": None,
            "period": ["2024-01-01", "2024-12-31"], "account_name": PHX_FUND,
            "track_name": PHX_TRACK,
            "statement": {"opening": "101500", "closing": "186332", "rounded": False},
            "row_count": 51,
            "sums_by_type": {"CASH_DEPOSIT": "74992", "FEE_MGMT": "-1200", "INSURANCE": "-840",
                             "FUND_RETURN": "11880"},
            "estimated": [["כספים שהעברת לחשבון", "25000", "2024-07-01", "mid-period"]],
        },
        "phoenix_yearly_employer.pdf": {
            "institution": "phoenix", "report_kind": "transactions", "external_account_no": None,
            "period": ["2024-01-01", "2024-12-31"], "account_name": PHX_FUND,
            "track_name": PHX_TRACK,
            "statement": {"opening": "100000", "closing": "184832", "rounded": False},
            "row_count": 51,
            "sums_by_type": {"CASH_DEPOSIT": "74992", "FEE_MGMT": "-1200", "INSURANCE": "-840",
                             "FUND_RETURN": "11880"},
            "estimated": [["כספים שהעברת לחשבון", "25000", "2024-07-01", "mid-period"]],
        },
        # Each deposit is all the member's: 4,166 a month, the same year's total.
        "phoenix_yearly_short.pdf": {
            "institution": "phoenix", "report_kind": "transactions", "external_account_no": None,
            "period": ["2024-01-01", "2024-12-31"], "account_name": PHX_FUND,
            "track_name": PHX_TRACK,
            "statement": {"opening": "100000", "closing": "184832", "rounded": False},
            "row_count": 51,
            "sums_by_type": {"CASH_DEPOSIT": "74992", "FEE_MGMT": "-1200", "INSURANCE": "-840",
                             "FUND_RETURN": "11880"},
            "estimated": [["כספים שהעברת לחשבון", "25000", "2024-07-01", "mid-period"]],
        },
        "phoenix_current.pdf": {
            "institution": "phoenix", "report_kind": "transactions", "external_account_no": None,
            "period": ["2025-01-01", "2025-06-15"], "account_name": PHX_FUND,
            "statement": {"opening": "184832", "closing": "213879", "rounded": True},
            "row_count": 26,  # 6 deposits, 6 monthly fees, 6 + 6 insurance, 2 at its end
            "sums_by_type": {"CASH_DEPOSIT": "24996", "FEE_MGMT": "-500", "INSURANCE": "-400",
                             "FUND_RETURN": "4951"},  # 5,000 - 50 + the shekel of rounding
            "estimated": [],
            "warnings": 1,
        },
        "phoenix_quarterly.pdf": {
            "institution": "phoenix", "report_kind": "transactions", "external_account_no": None,
            "period": ["2025-01-01", "2025-03-31"], "account_name": PHX_FUND,
            "statement": {"opening": "184832", "closing": "195442", "rounded": True},
            "row_count": 14,  # 3 deposits, 3 monthly fees, 3 + 3 insurance, 2 at its end
            "sums_by_type": {"CASH_DEPOSIT": "9374", "FEE_MGMT": "-120", "INSURANCE": "-130",
                             "FUND_RETURN": "1486"},  # 1,500 - 15 + the shekel of rounding
            "estimated": [],
            "warnings": 1,
        },
        "clal_yearly.pdf": {
            "institution": "clal", "report_kind": "transactions", "external_account_no": None,
            "period": ["2023-01-01", "2023-12-31"], "account_name": CLAL_FUND,
            "track_name": CLAL_TRACK,
            # opens at zero; the gains row's printed total is a cent over its parts, which the
            # closing's parts don't have (the cent is booked back out of the gains)
            "statement": {"opening": "0", "closing": "94868.85", "rounded": False},
            # 10 deposits, the transfer in, the fee refund, 10 monthly fees, 10 + 10 insurance
            # (from the first deposit), 2 at the year's end (gains, actuarial adjustment)
            "row_count": 44,
            "sums_by_type": {"CASH_DEPOSIT": "91250",  # 10 x 3,125 + the 60,000 transfer
                             "FEE_MGMT": "-388", "INSURANCE": "-280",  # 410 - 22; 210 + 70
                             "FUND_RETURN": "4286.85"},  # 4,300.85 + 0.01 - 0.01 - 14
            # Dated by estimate: money into a fund that opened empty, with its first deposit.
            "estimated": [["כספים שהעברת לחשבון", "60000", "2023-03-12", "first deposit"]],
            "warnings": 1,
        },
        "clal_quarterly.pdf": {
            "institution": "clal", "report_kind": "transactions", "external_account_no": None,
            "period": ["2023-01-01", "2023-09-30"], "account_name": CLAL_FUND,
            "statement": {"opening": "0", "closing": "23366", "rounded": True},
            "row_count": 29,  # 7 deposits, 7 monthly fees, 7 + 7 insurance, 1 at its end
            "sums_by_type": {"CASH_DEPOSIT": "21875", "FEE_MGMT": "-300", "INSURANCE": "-210",
                             "FUND_RETURN": "2001"},  # 2,000 + the shekel of rounding
            "estimated": [],
            "warnings": 1,
        },
        "phoenix_policy_yearly.pdf": {
            # 12 deposits, 12 fees, 2 covers x 12, the gains (with 3 agorot of rounding)
            "institution": "phoenix", "report_kind": "transactions", "external_account_no": None,
            "period": ["2022-01-01", "2022-12-31"], "account_name": "הפניקס ביטוח מנהלים",
            "statement": {"opening": "19000", "closing": "43816.60", "rounded": False},
            "row_count": 49,
            "sums_by_type": {"CASH_DEPOSIT": "25236", "FEE_MGMT": "-194.42",
                             "INSURANCE": "-1420.01", "FUND_RETURN": "1195.03"},
            "estimated": [],
            "warnings": 1,
        },
        "phoenix_policy_adjusted.pdf": {
            # opens at the adjusted balance: 43,816.60 + 1,900; 3 deposits
            "institution": "phoenix", "report_kind": "transactions", "external_account_no": None,
            "period": ["2023-01-01", "2023-12-31"], "account_name": "הפניקס ביטוח מנהלים",
            "statement": {"opening": "45716.60", "closing": "50615.10", "rounded": False},
            "row_count": 40,
            "sums_by_type": {"CASH_DEPOSIT": "6309", "FEE_MGMT": "-153.60",
                             "INSURANCE": "-355", "FUND_RETURN": "-901.90"},
            "estimated": [],
            "warnings": 0,
        },
        "phoenix_policy_withdrawal.pdf": {
            # no deposits; 12 fees, the gains, the withdrawal
            "institution": "phoenix", "report_kind": "transactions", "external_account_no": None,
            "period": ["2024-01-01", "2024-12-31"], "account_name": "הפניקס ביטוח מנהלים",
            "statement": {"opening": "50615.10", "closing": "40295.10", "rounded": False},
            "row_count": 14,
            "sums_by_type": {"CASH_WITHDRAWAL": "-12000", "FEE_MGMT": "-120",
                             "FUND_RETURN": "1800"},
            "estimated": [["כספים שמשכת מהפוליסה", "-12000", "2024-07-01", "mid-period"]],
            "warnings": 0,
        },
        "phoenix_policy_transfer_out.pdf": {
            # no deposits; everything moves out: closes at zero
            "institution": "phoenix", "report_kind": "transactions", "external_account_no": None,
            "period": ["2025-01-01", "2025-12-31"], "account_name": "הפניקס ביטוח מנהלים",
            "statement": {"opening": "40295.10", "closing": "0", "rounded": False},
            "row_count": 14,
            "sums_by_type": {"CASH_WITHDRAWAL": "-39905.10", "FEE_MGMT": "-60",
                             "FUND_RETURN": "-330"},
            "estimated": [["כספים שהעברת מהפוליסה", "-39905.10", "2025-07-02", "mid-period"]],
            "warnings": 0,
        },
        "clal_policy_yearly.pdf": {
            "institution": "clal", "report_kind": "transactions", "external_account_no": None,
            "period": ["2023-01-01", "2023-12-31"], "account_name": "כלל ביטוח מנהלים",
            "track_name": POLICY_TRACK,
            # opens at zero; the gains row's printed total is a cent over its parts, which the
            # closing's parts don't have (the cent is booked back out of the gains)
            "statement": {"opening": "0", "closing": "79920.85", "rounded": False},
            # 10 deposits and the transfer in, 10 monthly fees, 3 insurance costs x 10 months
            # (from the first deposit), the gains at the year's end
            "row_count": 52,
            "sums_by_type": {"CASH_DEPOSIT": "78000",  # 10 x 1,800 + the 60,000 transfer
                             "FEE_MGMT": "-260", "INSURANCE": "-120",  # 60 + 20 + 40
                             "FUND_RETURN": "2300.85"},
            "estimated": [["כספים שהעברת לפוליסה", "60000", "2023-03-10", "first deposit"]],
            "warnings": 1,
        },
        "clal_policy_transfer_out.pdf": {
            "institution": "clal", "report_kind": "transactions", "external_account_no": None,
            "period": ["2024-01-01", "2024-12-31"], "account_name": "כלל ביטוח מנהלים",
            "track_name": POLICY_TRACK,
            # the first year's closing; the whole balance moves to another fund: closes at zero
            "statement": {"opening": "79920.85", "closing": "0", "rounded": False},
            "row_count": 26,  # 12 monthly fees, 12 insurance, the gains, the transfer out
            "sums_by_type": {"CASH_WITHDRAWAL": "-81941.70",  # 79,920.85 + 2,300.85 - 260 - 20
                             "FEE_MGMT": "-260", "INSURANCE": "-20", "FUND_RETURN": "2300.85"},
            "estimated": [["כספים שהעברת מהפוליסה", "-81941.70", "2024-07-01", "mid-period"]],
            "warnings": 1,
        },
        "clal_policy_residual.pdf": {
            "institution": "clal", "report_kind": "transactions", "external_account_no": None,
            "period": ["2025-01-01", "2025-12-31"], "account_name": "כלל ביטוח מנהלים",
            "track_name": POLICY_TRACK,
            # opens at zero, a prior-year adjustment brings 200.70 back (the statement's opening
            # is the adjusted one: staging books the difference from the previous closing)
            "statement": {"opening": "200.70", "closing": "192.70", "rounded": False},
            "row_count": 13,  # 12 monthly fees, the losses
            "sums_by_type": {"FEE_MGMT": "-2", "FUND_RETURN": "-6"},
            "estimated": [],
            "warnings": 0,
        },
        "ibkr_flex.xml": {
            "institution": "ibkr", "report_kind": "transactions",
            "external_account_no": IBKR_ACCOUNT, "period": ["2025-06-01", "2025-06-30"],
            "as_of": "2025-06-30",
            "row_count": 4,  # the deposit, the conversion's two legs, the ETF buy
            # The legs: -9,000 shekels, and 2,500 dollars less the 2-dollar commission.
            "sums_by_type": {"CASH_DEPOSIT": "10000", "FX_CONVERSION": "-6502",
                             "BUY": "-2206.74"},  # 2,205.04 + 1.70 commission
            "quantities": {IBKR_ISIN: "20"},
            "cash": {"ILS": "1000", "USD": "291.26"},  # 10,000 - 9,000; 2,498 - 2,206.74
            "value_dates": {"ibkr-9000000": "2025-06-03"},  # booked, not sent (30/05)
        },
    }  # fmt: skip


def main() -> None:
    for name, build in FILES.items():
        (HERE / name).write_bytes(build())
    with (HERE / "expected.yaml").open("w", encoding="utf-8") as f:
        f.write("# Generated by make_synthetic.py from invented data. Do not edit by hand.\n")
        yaml.safe_dump(expected(), f, allow_unicode=True, sort_keys=False)


if __name__ == "__main__":
    main()
