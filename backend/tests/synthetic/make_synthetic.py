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
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from functools import partial
from pathlib import Path
from typing import Any

# openpyxl writes different (equally valid) bytes when lxml is installed; pin its own writer so
# the committed fixtures don't depend on what else is installed. Set before openpyxl is imported.
os.environ["OPENPYXL_LXML"] = "False"

import openpyxl
import xlwt
import yaml

# openpyxl reads the variable once, on import; if something imported it earlier, say so plainly
# instead of failing the drift check with "rerun make_synthetic".
if openpyxl.xml.LXML:
    raise RuntimeError("openpyxl was imported before make_synthetic set OPENPYXL_LXML")

HERE = Path(__file__).parent
FIXED_TIME = (2025, 7, 1, 0, 0, 0)
EXCEL_EPOCH = date(1899, 12, 30)


def serial(d: date) -> int:
    return (d - EXCEL_EPOCH).days


def dmy(d: date) -> str:
    return d.strftime("%d/%m/%Y")


def _deterministic_zip(data: bytes, transform: dict[str, Any] | None = None) -> bytes:
    """Rewrite a zip with fixed timestamps (reproducible bytes), optionally editing members."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
        for name in sorted(src.namelist()):
            content = src.read(name)
            if name == "docProps/core.xml":  # openpyxl stamps the save time here
                content = re.sub(
                    rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*",
                    rb"\g<1>2025-07-01T00:00:00Z",
                    content,
                )
            if transform and name in transform:
                content = transform[name](content)
            info = zipfile.ZipInfo(name, FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            dst.writestr(info, content)
    return out.getvalue()


def _xlsx(sheet_name: str, rows: list[list[Any]], transform: Any = None) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = sheet_name
    for row in rows:
        ws.append([float(v) if isinstance(v, D) else v for v in row])
    wb.properties.created = wb.properties.modified = datetime(*FIXED_TIME)
    buf = io.BytesIO()
    wb.save(buf)
    edits = {"xl/worksheets/sheet1.xml": transform} if transform else None
    return _deterministic_zip(buf.getvalue(), edits)


# --- Otsar Ha-Hayal ----------------------------------------------------------------------------

OTSAR_BRANCH, OTSAR_ACCOUNT = "123", "45678"
OTSAR_TX_HEADER = [
    "שם נייר", "מספר נייר", "סימבול", "תאריך ערך", "תיאור פעולה", "כמות", "שער", "הערה",
    "סוג ח-ן", "סוג מטבע", "תמורה ברוטו", "תמורה", "מס בארץ", "מס בחו''ל", "עמלה",
    "עמלת דנ''פ", "סיבת אי-ביצוע", "תאריך רישום", "תאריך תמורה",
]  # fmt: skip


@dataclass
class OtsarTx:
    day: date
    action: str
    security: tuple[str, str] | None  # (number, name)
    quantity: D
    price: D
    gross: D
    fee: D = D(0)  # negative = cost, as in the file
    custody: D = D(0)  # subset of fee
    tax_il: D = D(0)
    tax_foreign: D = D(0)
    not_executed: str = ""
    currency: str = 'ש"ח'
    net_override: D | None = None  # a net the costs don't explain (pending orders)

    @property
    def net(self) -> D:
        if self.net_override is not None:
            return self.net_override
        return self.gross + self.fee + self.tax_il + self.tax_foreign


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
    title: str = 'תנועות בני"ע-אקסל מורחב',
) -> bytes:
    """`currency` overrides every row's currency (the label as the bank writes it)."""
    wb = xlwt.Workbook(encoding="utf-8")
    ws = wb.add_sheet("Activities")
    ws.write(1, 1, title)
    ws.write(2, 1, f"סניף: {OTSAR_BRANCH}")
    ws.write(2, 2, f"חשבון:  {OTSAR_ACCOUNT}")  # double space, as the bank writes it
    ws.write(2, 3, "תאריך ייצוא: 01.07.2025")
    ws.write(2, 4, "שעת ייצוא: 09:30")
    ws.write(3, 1, "מתאריך :01/01/2025 עד תאריך :30/06/2025")
    for j, h in enumerate(OTSAR_TX_HEADER):
        ws.write(5, j + 1, h)
    for i, t in enumerate(txs):
        num, name = t.security or ("", "")
        values: list[Any] = [
            name, float(num) if num else "", "", serial(t.day), t.action, float(t.quantity),
            float(t.price), "", 1, currency or t.currency, float(t.gross), float(t.net),
            float(t.tax_il), float(t.tax_foreign), float(t.fee), float(t.custody), t.not_executed,
            serial(t.day), serial(t.day) + 2,
        ]  # fmt: skip
        for j, v in enumerate(values):
            if v != "":
                ws.write(6 + i, j + 1, v)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


OTSAR_HOLDINGS_HEADER = [
    "נייר", "מספר נייר", "סימבול", "ISIN", "כמות", "שער אחרון", "מטבע", "שינוי יומי בסכום",
    "שינוי יומי באחוז", "שער עלות מותאם", "שער עלות נומינלי", "שינוי משער עלות מותאם בשח",
    "שינוי משער עלות מותאם באחוז", "שינוי משער עלות נומינלי בשח", "שינוי משער עלות נומינלי באחוז",
    "שווי אחזקה בשח", "שווי אחזקה במטבע", "הכנסה לקבל בשח", "הכנסה לקבל במטבע", "אחוז מהתיק",
]  # fmt: skip
CHECKING_BALANCE = D("12345.67")
OTSAR_HOLDINGS = [  # (group, number, name, quantity, price agorot, cost agorot)
    ("ניע ישראלים", ETF[0], ETF[1], D(60), D(1600), D(1500)),
    ("קרנות נאמנות", MMF[0], MMF[1], D(30), D(12200), D(12000)),
]


_PLACEHOLDER = '<c t="n"><v> </v></c>'  # how the exporter writes a blank cell


def _col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def _without_positions(row_xml: str, row_no: int) -> str:
    """Every cell written in order without an `r`, blanks as space-valued numeric cells."""
    cells = {
        _col(m.group(1)): re.sub(rf' r="{m.group(1)}{row_no}"', "", m.group(0))
        for m in re.finditer(rf'<c r="([A-Z]+){row_no}"[^>]*?(?:/>|>.*?</c>)', row_xml)
    }
    body = "".join(cells.get(i, _PLACEHOLDER) for i in range(max(cells) + 1))
    return re.sub(r"(<row[^>]*>).*(</row>)", lambda m: m.group(1) + body + m.group(2), row_xml)


def _otsar_holdings_quirks(xml: bytes) -> bytes:
    s = xml.decode()
    # A numeric cell holding a space (breaks strict readers) in the first holding row.
    s, n1 = re.subn(r'(<c r="T12")[^>]*?(/>|>.*?</c>)', r'\1 t="n"><v> </v></c>', s, count=1)
    # The second holding row written without cell positions, gaps as placeholders.
    s, n2 = re.subn(
        r'<row r="15"[^>]*>.*?</row>', lambda m: _without_positions(m.group(0), 15), s, count=1
    )
    assert (n1, n2) == (1, 1), "a quirk was not applied"
    return s.encode()


# (group, number, name, quantity, price in dollars, cost price, quoted per 100 units)
OtsarForeignHolding = tuple[str, str, str, D, D, D, bool]


def otsar_holdings_xlsx(
    holdings: list[tuple[str, str, str, D, D, D]] = OTSAR_HOLDINGS,
    value_shift: D = D(0),
    foreign: list[OtsarForeignHolding] | None = None,
    foreign_label: str = "USD",
    foreign_shift: D = D(0),
    foreign_value_missing: bool = False,
    wide: bool = False,
) -> bytes:
    """`value_shift` is added to each shekel row's holding value (a row whose value isn't
    quantity times price), `foreign_shift` to each dollar row's
    (`foreign_value_missing` leaves its dollar value empty). `foreign` adds dollar rows
    labelled `foreign_label`, priced per unit or per 100 units. `wide` adds, after these, the
    layout of an account with a wider mix (old#564, otsar_holdings_wide.xlsx): Israeli and foreign
    securities each split into bonds (`אג״ח`, with gershayim) and index trackers, blank spacer
    rows between groups, and foreign rows labelled `$` with a symbol, the bond with an ISIN and
    quoted per 100 units."""
    foreign = foreign or []
    foreign_values = [
        q * p / (100 if per_100 else 1) + foreign_shift for _, _, _, q, p, _, per_100 in foreign
    ]
    total = sum((q * p / 100 for _, _, _, q, p, _ in holdings), D(0)) + sum(
        (v * USD_RATE for v in foreign_values), D(0)
    )
    if wide:
        total += sum((q * p / 100 for _, _, q, p in OTSAR_WIDE_ILS), D(0)) + sum(
            (q * p / (100 if per_100 else 1) * USD_RATE for *_, q, p, per_100 in OTSAR_WIDE_USD),
            D(0),
        )
    rows: list[list[Any]] = [
        [],
        [None, 'תיק ני"ע'],
        [None, f"סניף: {OTSAR_BRANCH}", f"חשבון: {OTSAR_ACCOUNT}", "תאריך ייצוא: 30/06/2025",
         "שעת ייצוא: 18:00"],
        [None, "סיכומים ברמת תיק:"],
        [None, 'שווי תיק בש"ח: ', total, 'יתרה למסחר בש"ח: ', CHECKING_BALANCE],
        [],
        [None, "ILS", total],
        [],
        [None, *OTSAR_HOLDINGS_HEADER],
        [],
    ]  # fmt: skip
    for group, num, name, qty, price, cost in holdings:
        value = qty * price / 100 + value_shift
        rows.append([None, group])
        rows.append([None, name, num, None, None, qty, price, "₪", D(0), D(0), cost, cost,
                     D(0), D(0), D(0), D(0), value, value, None, D(0), D(50)])  # fmt: skip
        rows.append([None, f':סה"כ {group}', *[None] * 14, value])
    for (group, num, name, qty, price, cost, _), ccy in zip(foreign, foreign_values, strict=True):
        ils = ccy * USD_RATE
        rows.append([None, group])
        rows.append([None, name, num, None, None, qty, price, foreign_label, D(0), D(0), cost,
                     cost, D(0), D(0), D(0), D(0), ils, None if foreign_value_missing else ccy,
                     None, D(0), D(50)])  # fmt: skip
        rows.append([None, f':סה"כ {group}', *[None] * 14, ils])
    if wide:
        rows.extend(_otsar_wide_rows())
    return _xlsx("Portfolio", rows, _otsar_holdings_quirks)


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


OTSAR_STATEMENT_HEADER = [
    "שם נייר", "מספר נייר", "סימבול", "כמות", "שער", "מטבע", "שער עלות מותאם",
    "שער עלות נומינלי", "שינוי משער עלות מותאם בשח", "שינוי משער עלות מותאם באחוז",
    "שינוי משער עלות נומינלי בשח", "שינוי משער עלות נומינלי באחוז", "שווי אחזקה בשח",
    "שווי אחזקה במטבע", "הכנסה לקבל בשח", "הכנסה לקבל במטבע", "מטבע הכנסה לקבל", "אחוז מהתיק",
]  # fmt: skip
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
    """The older monthly holdings statement: sheet `Activities`, title `תיק לתאריך ...`, an
    export date later than the statement date, group subtotal rows. `total_shift` is added to
    the stated portfolio total; `stray_row` adds a row with no security number; `mislabelled`
    holds the numbers of USD rows whose currency label is written as shekels (their amounts
    stay in dollars); `day` is the statement's date, exported five days later."""
    total = sum((_statement_value(n, q, p, c)[0] for _, n, _, q, p, c, _, _ in holdings), D(0))
    wb = xlwt.Workbook(encoding="utf-8")
    ws = wb.add_sheet("Activities")
    ws.write(1, 1, f"תיק לתאריך {day:%d/%m/%Y}")
    ws.write(3, 1, f"סניף: {OTSAR_BRANCH}")
    ws.write(3, 2, f"חשבון: {OTSAR_ACCOUNT}")
    ws.write(3, 3, f"תאריך ייצוא: {day + timedelta(days=5):%d/%m/%Y}")
    ws.write(3, 4, "שעת ייצוא: 09:30")
    ws.write(5, 1, "סיכומים ברמת תיק:")
    ws.write(6, 1, 'שווי תיק בש"ח:')
    ws.write(6, 2, float(total + total_shift))
    ws.write(6, 3, 'סך הכנסה לקבל בש"ח:')
    ws.write(6, 4, float(sum((i for *_, i in holdings if i), D(0))))
    for j, h in enumerate(OTSAR_STATEMENT_HEADER):
        ws.write(8, j + 1, h)
    r, group_sum, previous = 9, D(0), None
    for group, num, name, qty, price, currency, cost, income in holdings:
        if previous is not None and group != previous:
            ws.write(r, 1, f'סה"כ {previous}:')
            ws.write(r, 13, float(group_sum))
            r, group_sum = r + 2, D(0)
        previous = group
        value_ils, value_ccy = _statement_value(num, qty, price, currency)
        group_sum += value_ils
        values: list[Any] = [
            name, float(num), "", float(qty), float(price),
            'ש"ח' if num in mislabelled else currency,
            float(cost) if cost is not None else "לא חושב",
            float(cost) if cost is not None and currency == 'ש"ח' else "",
            0, 0, 0, 0, float(value_ils),
            float(value_ccy) if value_ccy is not None else "",
            float(income) if income else "", float(income) if income else "",
            'ש"ח' if income else "", 10,
        ]  # fmt: skip
        for j, v in enumerate(values):
            if v != "":
                ws.write(r, j + 1, v)
        r += 1
    ws.write(r, 1, f'סה"כ {previous}:')
    ws.write(r, 13, float(group_sum))
    if stray_row:
        ws.write(r + 2, 1, "שורה לא מוכרת")
        ws.write(r + 2, 4, 5)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# --- Excellence --------------------------------------------------------------------------------

EXC_ACCOUNT = "123-456789"
EXC_TX_HEADER = [
    "שם נייר", "מספר נייר", "פעולה", "תאריך הזנה", "תאריך נכונות", "כמות", "שער", "שער המרה",
    'סכום מס בחו"ל', "סכום מס ישראל", "אחוז מס", "שווי כולל", "שווי כולל בשקלים", "עמלה",
]  # fmt: skip


@dataclass
class ExcTx:
    day: date
    action: str
    security: tuple[str, str]  # (number or "-", name)
    quantity: D
    price: D
    total: D  # positive, as in the file
    commission: D = D(0)
    tax_il: D = D(0)
    fx: D = D(1)
    total_ils: D | None = None  # defaults to total (shekel rows)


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
def _ccy(day: date, action: str, sec: tuple[str, str], qty: D, rate: D) -> ExcTx:
    """A row on a currency instrument, priced at the rate: total = amount, ILS = amount * rate."""
    return ExcTx(day, action, sec, qty, rate, qty, fx=rate, total_ils=qty * rate)


def _trade(
    day: date, action: str, sec: tuple[str, str], qty: D, price: D, comm: D, rate: D
) -> ExcTx:
    return ExcTx(day, action, sec, qty, price, qty * price, comm, fx=rate,
                 total_ils=qty * price * rate)  # fmt: skip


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
    rows: list[list[Any]] = [
        [], [], [], ["תנועות היסטוריות"], [f"חשבון: {EXC_ACCOUNT}"],
        ["תאריך הפקת הקובץ: 01/07/2025"], ["תאריך נכונות הנתונים: 30/06/2025"], [],
        ["תאריכים הנכללים בתקופה: 01/04/2025 עד 30/06/2025"], [], EXC_TX_HEADER,
    ]  # fmt: skip
    for t in txs:
        rows.append([
            t.security[1], t.security[0], t.action, dmy(t.day), dmy(t.day), t.quantity, t.price,
            t.fx, D(0), t.tax_il, D(25) if t.tax_il else D(0), t.total,
            t.total if t.total_ils is None else t.total_ils, t.commission,
        ])  # fmt: skip
    return _xlsx("תנועות היסטוריות", rows)


EXC_HOLDINGS_HEADER = [
    "שם נייר", "מספר נייר", "שער אחרון", "כמות בתיק", "שווי אחזקה (₪)", "שווי במטבע",
    "שינוי יומי %", "שינוי יומי במטבע", "שער עלות", "שינוי מעלות %", "שינוי מעלות במטבע",
    "שינוי מעלות (₪)", "נתח מהתיק", "כמות מושאלת",
]  # fmt: skip
EXC_FOREIGN = "4444444"
EXC_HOLDINGS = [  # (number, name, quantity, price, value_ils, value_ccy, cost)
    (EXC_STOCK[0], EXC_STOCK[1], D(8), D(15600), D("1248.00"), D("1248.00"), D(15000)),
    (EXC_FOREIGN, "SYNTH WORLD UCITS ETF LN", D(5), D("100.50"), D("1733.63"), D("502.50"),
     D("98.00")),
    ("9999905", "פחק בבנק", D(8000), D(1), D("8000.00"), D("8000.00"), D(1)),
]  # fmt: skip


def excellence_holdings_xlsx() -> bytes:
    rows: list[list[Any]] = [
        [], [], [], ["יתרות מקוונות"], [f"חשבון: {EXC_ACCOUNT}"],
        ["תאריך הפקת הקובץ: 01/07/2025"], ["תאריך נכונות הנתונים: 30/06/2025, בשעה 17:45"],
        [], [], EXC_HOLDINGS_HEADER,
    ]  # fmt: skip
    for num, name, qty, price, v_ils, v_ccy, cost in EXC_HOLDINGS:
        rows.append([name, num, price, qty, v_ils, v_ccy, D(0), D(0), cost, D(0), D(0), D(0),
                     D("0.1"), D(0)])  # fmt: skip
    return _xlsx("יתרות מקוונות", rows)


EXC_EOD_HEADER = [
    "שם נייר", "מספר נייר", "כמות בתיק", "מחיר ממוצע", "שער בסיס", "רווח / הפסד לא ממומש", "ערך",
    "תאריך פעולה אחרונה", "כמות מושאלת",
]  # fmt: skip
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
    rows: list[list[Any]] = [
        [], [], [], ["תיק סוף יום"], [f"חשבון: {EXC_ACCOUNT}"],
        ["תאריך הפקת הקובץ: 01/07/2025"], [f"תאריך נכונות הנתונים: {as_of}"], [], [],
        EXC_EOD_HEADER,
    ]  # fmt: skip
    for name, num, qty, avg, price, value in lines:
        rows.append([name, num, qty, avg, price, D(0), value, "30/06/2025", D(0)])
    return _xlsx("תיק סוף יום", rows)


# --- Spark -------------------------------------------------------------------------------------

SPARK_TX_HEADER = [
    "תאריך", "סוג פעולה", "שם נייר", "מס' נייר / סימבול", "כמות", "שער ביצוע", "מטבע",
    "עמלת פעולה", "עמלות נלוות", 'תמורה במט"ח', "תמורה בשקלים", "יתרה שקלית",
    "אומדן מס רווחי הון",
]  # fmt: skip
SPARK_FUND = ("5555555", "סל.עולמי.SYNTH", "SYNTH.סל.עולמי")  # tx name, reversed in holdings


@dataclass
class SparkTx:
    day: date
    action: str
    description: str
    amount: D
    quantity: D = D(0)
    price: D = D(0)
    commission: D = D(0)
    security: str | None = None  # default: the fund when there's a quantity, else cash (900)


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
    balance = start_balance
    lines = []
    for t in txs:
        balance += t.amount
        security = t.security or (SPARK_FUND[0] if t.quantity else "900")
        lines.append([
            dmy(t.day), t.action, t.description, D(security), t.quantity, t.price, "₪ ",
            t.commission, D(0), D(0), t.amount, balance, D(0),
        ])  # fmt: skip
    rows = [SPARK_TX_HEADER, *(lines[::-1] if newest_first else lines)]
    return _xlsx("Sheet 1", rows)


SPARK_HOLDINGS_HEADER = [
    "שם נייר", "מספר נייר", "סימבול", "סוג נייר", "מטבע", "כמות נוכחית", "שער", "% שינוי",
    "שווי נוכחי", "רווח/הפסד יומי", "שינוי מעלות", "שינוי מעלות ב%", "שינוי מעלות במטבע מקור",
    "שינוי מעלות במטבע מקור ב%", "עלות", "מחיר ממוצע", "מחיר ממוצע במטבע מקור", "אחוז אחזקה",
    "עלות FIFO בוקר", "% ש.מעלות FIFO בוקר", "ש.מעלות FIFO בשקלים בוקר", "מ.ממוצע FIFO",
]  # fmt: skip
SPARK_HOLDING = (SPARK_FUND[0], D(30), D(12500), D("3704.50"), D("82.83"))


def spark_holdings_xlsx(share: D = SPARK_HOLDING[4], value_shift: D = D(0)) -> bytes:
    num, qty, price, cost, _ = SPARK_HOLDING
    value = qty * price / 100 + value_shift
    row = [
        SPARK_FUND[2], D(num), "SYN1", 'מניות בש"ח', "שקל חדש                    001", qty, price,
        "-0.25%", value, D(0), D(0), D(0), D(0), D(0), cost, D(0), D(0), share, cost, D(0), D(0),
        D(0),
    ]  # fmt: skip
    return _xlsx("Sheet 1", [SPARK_HOLDINGS_HEADER, row])


# --- Kraken ------------------------------------------------------------------------------------

KRAKEN_HEADER = [
    "txid",
    "refid",
    "time",
    "type",
    "subtype",
    "aclass",
    "subclass",
    "asset",
    "wallet",
    "amount",
    "fee",
    "balance",
    "amountusd",
    "feeusd",
    "balanceusd",
    "feecurrency",
]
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
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(KRAKEN_HEADER)
    for txid, ref, time, typ, sub, asset, wallet, amount, fee, bal in rows:
        aclass, subclass = ("currency", "hold") if asset == "USD.HOLD" else ("currency", "crypto")
        writer.writerow([txid, ref, time, typ, sub, aclass, subclass, asset, wallet, amount, fee,
                         bal, "0", "0", "0", asset])  # fmt: skip
    return out.getvalue()


def kraken_zip(rows: list[tuple[str, ...]] = KRAKEN_ROWS, member: str = KRAKEN_MEMBER) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        info = zipfile.ZipInfo(member, FIXED_TIME)
        info.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(info, kraken_csv(rows))
    return out.getvalue()


# --- files and expected values -----------------------------------------------------------------

# --- Phoenix pension PDFs ------------------------------------------------------------------------
# A tiny PDF writer: one built-in font whose ToUnicode map turns single-byte codes into the
# characters used (Hebrew included), so pypdf reads each line back exactly as written. Nothing
# here renders legibly; only the text layer matters.

_PDF_CHARS = [chr(c) for c in range(0x20, 0x7F)] + [chr(c) for c in range(0x5D0, 0x5EB)] + ["₪"]
_PDF_CODES = {ch: 0x20 + i for i, ch in enumerate(_PDF_CHARS)}


def _to_unicode_cmap() -> bytes:
    pairs = "".join(f"<{code:02X}> <{ord(ch):04X}>\n" for ch, code in _PDF_CODES.items())
    return (
        "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
        "/CMapName /Synthetic def\n/CMapType 2 def\n"
        "1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        f"{len(_PDF_CODES)} beginbfchar\n{pairs}endbfchar\n"
        "endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
    ).encode()


_HEBREW_SPAN = re.compile(r"[^\dA-Za-z]*[\u05d0-\u05ea](?:[^\dA-Za-z]*[\u05d0-\u05ea])*")
_LEADING_NEUTRALS = re.compile(r"^[^\dA-Za-z\u05d0-\u05ea]*")


def _visual_chunks(line: str) -> list[str]:
    """The line as a PDF stores it, in pieces: Hebrew in visual (reversed) order, each piece its
    own text object (pypdf reverses Hebrew runs back, and neutral characters such as "-", "₪"
    or ":" join the run before them, so a piece after Hebrew stores its leading ones reversed)."""
    chunks: list[str] = []
    pos, after_hebrew = 0, False
    for span in [*_HEBREW_SPAN.finditer(line), None]:
        start = len(line) if span is None else span.start()
        if start > pos:
            other = line[pos:start]
            if after_hebrew:
                lead = _LEADING_NEUTRALS.match(other)
                n = lead.end() if lead else 0
                other = other[:n][::-1] + other[n:]
            chunks.append(other)
        if span is None:
            break
        chunks.append(span.group()[::-1])
        pos, after_hebrew = span.end(), True
    return chunks


def _pdf(pages: list[list[str]]) -> bytes:
    """A PDF whose pages hold these lines of text, top to bottom (a tab separates a table's
    cells). Checks that pypdf reads every line back exactly as given (without the tabs)."""
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    cmap = _to_unicode_cmap()
    cmap_id = add(b"<< /Length %d >>\nstream\n" % len(cmap) + cmap + b"\nendstream")
    font_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode %d 0 R >>"
                  % cmap_id)  # fmt: skip
    pages_id = len(objects) + 1 + 2 * len(pages)
    kids = []
    for lines in pages:
        ops = []
        for i, line in enumerate(lines):
            # A tab splits a line into cells: separate pieces, as a table's cells are.
            chunks = [c for cell in line.split("\t") for c in _visual_chunks(cell)]
            for j, chunk in enumerate(chunks):
                codes = "".join(f"{_PDF_CODES[ch]:02X}" for ch in chunk)
                ops.append(f"BT /F1 9 Tf {40 + j} {800 - 14 * i} Td <{codes}> Tj ET")
        stream = "\n".join(ops).encode()
        content = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        kids.append(add(
            b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 595 842] "
            b"/Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>"
            % (pages_id, font_id, content)
        ))  # fmt: skip
    refs = " ".join(f"{k} 0 R" for k in kids).encode()
    add(b"<< /Type /Pages /Kids [%s] /Count %d >>" % (refs, len(kids)))
    catalog = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id)
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, catalog, xref)  # fmt: skip
    _check_pdf_text(bytes(out), [line.replace("\t", "") for lines in pages for line in lines])
    return bytes(out)


def _check_pdf_text(data: bytes, lines: list[str]) -> None:
    import pypdf  # the reader the parsers use

    reader = pypdf.PdfReader(io.BytesIO(data))
    got = [line for page in reader.pages for line in (page.extract_text() or "").splitlines()]
    for want, have in zip(lines, got, strict=True):
        if want != have:
            raise AssertionError(f"pypdf reads {have!r}, not {want!r}")


def _money(value: D) -> str:
    """As the reports print it: thousands separators, two decimals, a leading minus."""
    return f"{value:,.2f}"


def _shekels(value: D) -> str:
    """As the website prints it: whole shekels, the minus before the sign (-₪1,234)."""
    return ("-" if value < 0 else "") + f"₪{abs(value):,.0f}"


@dataclass(frozen=True)
class PhxMove:
    label: str
    parts: tuple[D, D, D]  # three parts of the movement; the report prints them, then the total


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


def _phx_row(label: str, parts: tuple[D, D, D], date_prefix: str = "") -> str:
    return date_prefix + label + "".join(_money(v) for v in (*parts, sum(parts)))


def phoenix_yearly_pdf(**kwargs: Any) -> bytes:
    return _pdf(phoenix_yearly_pages(**kwargs))


def phoenix_yearly_pages(
    moves: list[PhxMove] = PHX_MOVES,
    deposits: list[tuple[date, str, D, D, D, D]] = PHX_DEPOSITS,
    closing_shift: D = D(0),
    year: int = 2024,
    hide_deposits: int = 0,  # rows left out of the deposits table (its totals keep them)
    opening: tuple[D, D, D] = PHX_OPENING,
    track: str | None = PHX_TRACK,  # the `מסלול ההשקעה` line (None: the report has none)
    track_more: str | None = None,  # a line that continues the track's name
    adjustment: tuple[D, D, D] | None = None,  # the fund restates the opening: parts added to it
    employer: str | None = None,  # deposit rows start with the employer's name (variant A)
    employer_wrap: str | None = None,  # words that continue the name on a line before the row
    short_deposits: bool = False,  # deposit rows are a day, the total and the member's part
    short_split: bool = False,  # ... and the member pays only part (else all of it)
) -> list[list[str]]:
    deposits = [(d[0].replace(year=year), *d[1:]) for d in deposits]  # type: ignore[misc]
    if (
        short_deposits and not short_split
    ):  # only the member pays in: the table has no employer or severance column
        deposits = [(d[0], d[1], d[2], d[3] + d[4] + d[5], D(0), D(0)) for d in deposits]
    deposit_parts = tuple(sum(d[i] for d in deposits) for i in (3, 4, 5))
    stated = opening  # the opening the report's first balance row states
    if adjustment is not None:
        opening = tuple(o + a for o, a in zip(opening, adjustment, strict=True))  # type: ignore[assignment]
    closing = [opening[i] + deposit_parts[i] + sum(m.parts[i] for m in moves) for i in range(3)]
    closing[0] += closing_shift

    def deposit_row(day: date, month: str, sal: D, a: D, b: D, c: D) -> list[str]:
        if short_deposits:
            return [f"{day:%d/%m/%Y}{_money(a + b + c)}{_money(a)}"]
        row = f"{day:%d/%m/%Y}{month}" + "".join(_money(v) for v in (sal, a, b, c, a + b + c))
        if employer is None:
            return [row]
        return [*([employer_wrap] if employer_wrap else []), employer + row]

    page1 = [
        "הפניקס השקעות, ביטוח, אשראי, פיננסים",
        f"תאריך הדוח: 15/03/{year + 1}",
        "דוח שנתי מפורט לעמיתים בקרן פנסיה חדשה",
        f"31.12.{year} - 1.1.{year} דוח שנתי לתקופה",
        "א.2 ריכוז נתונים לעמית בקרן הפנסיה",
        f"שם הקרן{PHX_FUND}",
        "סוג הקרןקרן פנסיה חדשה מקיפה",
        *([f"מסלול ההשקעה{track}"] if track else []),
        *([track_more] if track and track_more else []),
        f"5.1 פירוט הפקדות כספים בקרן בשנת {year}",
        "מועד הפקדה עבור חודש משכורת",
        'סה"כ הפקדות לקרן',
        *(
            line
            for row in deposits[hide_deposits:]
            for line in deposit_row(*row)  # type: ignore[arg-type]
        ),
        ':סה"כ'
        + (
            _money(sum(deposit_parts)) + _money(deposit_parts[0])  # the total, the member's part
            if short_deposits
            else ""
        ),
        *(
            []
            if short_deposits
            else ["".join(_money(v) for v in (*deposit_parts, sum(deposit_parts)))]
        ),
        *(
            []
            if short_deposits
            else [
                f"פירוט הפקדות בגין שנת {year} שהופקדו לאחר תום השנה:",
                f"10/01/{year + 1}12/{year}" + "".join(_money(v) for v in PHX_LATE_DEPOSIT),
            ]
        ),
    ]
    page2 = [
        "א.6 תנועות ויתרות כספים בקרן",
        'סה"כ מעסיק עמית',
        "מרכיב פיצויים מרכיב תגמולים מרכיב תגמולים",
        _phx_row("יתרת החיסכון המצטבר ל", stated, f"31.12.{year - 1} -"),
        *(
            [
                _phx_row("התאמות ליתרת סגירה לשנה קודמת", adjustment),
                _phx_row("יתרת החיסכון המצטבר מעודכנת ל", opening, f"31.12.{year - 1} -"),
            ]
            if adjustment is not None
            else []
        ),
        _phx_row("הפקדות כספים לחשבון", deposit_parts),  # type: ignore[arg-type]
        *(_phx_row(m.label, m.parts) for m in moves),
        _phx_row("יתרת החיסכון המצטבר ל", tuple(closing), f"31.12.{year} -"),  # type: ignore[arg-type]
        "*ראה טבלה א.7 ריכוז דמי ניהול שנגבו בפועל מחשבון העמית בקרן",
        "א.7 דמי ניהול שנגבו בפועל מהעמית",
        ".כספים שהעברת לחשבון - סכומים שהועברו לקרן מקופת גמל אחרת במהלך שנת הדוח",
        ".יתרת החיסכון המצטבר ל - יתרת הסגירה כפי שדווחה לעמית בדוח שנתי לשנה קודמת",
    ]
    return [page1, page2]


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
    opening = PHX_CURRENT_OPENING if opening is None else opening
    deposits = sum(d[2] for d in PHX_CURRENT_DEPOSITS)
    closing = opening + deposits + sum(v for _, v in moves) + rounding
    rows = [
        f'{day:%d.%m.%Y}חברה לדוגמה בע"מ {_shekels(sal)}{_shekels(dep)}'
        for day, sal, dep in PHX_CURRENT_DEPOSITS
    ]
    page1 = [
        "תאריך הדפסה: 20/06/2025",
        PHX_FUND,
        "עדכון: 15.06.2025",
        "היי ,",
        "כיצד נוכל לסייע לך?",
        "מה השתנה בקרן הפנסיה שלך בשנה האחרונה?",
        f"{closing:,.0f}₪",
        "15.06.25-יתרת הכספים בקרן נכון ל",
        "יתרה לתחילת שנה",
        f"יתרת הכספים בקרן בתחילת השנה{_shekels(opening)}",
        "הפקדות",
        f"כספים שהופקדו לקרן{_shekels(deposits)}",
        *(f"{label}{_shekels(value)}" for label, value in moves),
        "יתרה נוכחית",
        f"15.06.25-יתרת הכספים בקרן נכון ל{_shekels(closing)}",
        "פירוט יתרת הכספים הנוכחית בקרן בסוף החודש המדווח",
        "פירוט הפקדות",
        "הפרמיה המשולמת לשנת 2025",
        "15.06.2025-הנתונים נכונים ל",
        f'10.12.2024חברה לדוגמה בע"מ {_shekels(D(20000))}{_shekels(D(4166))}',  # last year's
        *rows[:-1],
        f'{PHX_CURRENT_DEPOSITS[-1][0]:%d.%m.%Y}חברה לדוגמה בע"מ',  # wraps onto the next page
    ]
    page2 = [
        "תאריך הדפסה: 20/06/2025",
        "היי ,",
        f"{_shekels(PHX_CURRENT_DEPOSITS[-1][1])}{_shekels(PHX_CURRENT_DEPOSITS[-1][2])}",
        f':סה"כ{_shekels(D(140000))}{_shekels(deposits + D(4166))}',
        "מסלולי השקעה",
    ]
    return [page1, page2]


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


def _whole(value: D) -> str:
    """As the quarterly report prints it: whole shekels, a leading minus."""
    return f"{value:,.0f}"


def phoenix_quarterly_pdf(**kwargs: Any) -> bytes:
    return _pdf(phoenix_quarterly_pages(**kwargs))


def phoenix_quarterly_pages(
    moves: list[tuple[str, D]] = PHX_QUARTER_MOVES,
    opening: D = PHX_QUARTER_OPENING,
    rounding: D = PHX_QUARTER_ROUNDING,
    fund: str = "מקיפה",
) -> list[list[str]]:
    deposits = sum(sum(d[3:]) for d in PHX_QUARTER_DEPOSITS)
    closing = opening + deposits + sum(v for _, v in moves) + rounding
    rows = []
    for label, value in moves:
        if label.startswith("עדכון"):  # too long for its cell: wraps after "מנגנון"
            rows += ["עדכון יתרת הכספים בגין הפעלת מנגנון", f"איזון אקטוארי{_whole(value)}"]
        else:
            rows.append(f"{label}{_whole(value)}")
    table = [
        "\t".join([f"{day:%d/%m/%Y}", month, *(_whole(v) for v in (sal, *parts, sum(parts)))])
        for day, month, sal, *parts in PHX_QUARTER_DEPOSITS
    ]
    page = [
        'הפניקס פנסיה בע"מ',
        "15/04/2025 :תאריך הפקה",
        f"2025 דוח רבעוני לעמיתים בקרן הפנסיה החדשה הפניקס פנסיה {fund} לרבעון הראשון",
        "א. תנועות בחשבון",
        'סכום בש"ח',
        f"יתרת הכספים בקרן בתחילת השנה{_whole(opening)}",
        f"כספים שהופקדו לקרן{_whole(deposits)}",
        *rows,
        f"31/03/2025 יתרת הכספים בקרן ליום{_whole(closing)}",
        "ה. פירוט הפקדות לקרן",
        'מועד הפקדה\tעבור חודש\tמשכורת\tתגמולי\tתגמולי\tסה"כ',  # noqa: RUF001
        "משכורת\tעובד\tמעסיק\tהפקדות",  # noqa: RUF001
        *table,
        ':סה"כ',
        "\t".join(_whole(v) for v in (D(45000), D(2700), D(2925), D(3749), deposits)),
    ]
    return [page]


# --- Clal pension PDFs ---------------------------------------------------------------------------
# The same kinds of reports as Phoenix's, but laid out as pypdf returns Clal's: a line's words and
# letters in visual order (reversed), the money columns as printed ahead of the label, the total
# first, then the severance, the employer's and the member's parts. `_vis` turns reading order
# into that order (and back).

CLAL_FUND = "כלל פנסיה מקיפה"
CLAL_TRACK = "מסלול מנייתי לדוגמה"  # the investment track the yearly report names
CLAL_ORDINALS = ["הראשון", "השני", "השלישי", "הרביעי"]
CLAL_FEE_REFUND = 'החזר דמי ניהול בגין תשלום דמי סליקה ע"י המעסיק'
CLAL_PARTS = (D("900.00"), D("975.00"), D("1250.00"))  # a deposit's member, employer, severance
CLAL_SALARY = D("15000.00")
Parts = tuple[D, D, D]  # member, employer, severance


def _vis(text: str) -> str:
    """Reading order turned into the visual order of Clal's PDFs (also the way back)."""
    return " ".join(word[::-1] for word in reversed(text.split(" ")))


def _clal_amounts(parts: Parts, off: D = D(0)) -> str:
    """A table row's amounts as they are printed: the total, then the severance, the employer's
    and the member's parts. `off` is the printed total's own rounding."""
    member, employer, severance = parts
    total = member + employer + severance + off
    return " ".join(_money(v) for v in (total, severance, employer, member))


@dataclass(frozen=True)
class ClalMove:
    label: str
    parts: Parts
    off: D = D(0)  # the printed total misses its parts by this much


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


def _clal_deposit_row(day: date, month: str, parts: Parts, whole: bool = False) -> str:
    fmt = _whole if whole else _money
    total = sum(parts)
    member, employer, severance = parts
    numbers = " ".join(fmt(v) for v in (total, severance, employer, member, CLAL_SALARY))
    return f"{numbers} {month} {day:%d/%m/%Y}"


def _clal_yearly(
    year: int = 2023,
    opening: Parts = (D(0), D(0), D(0)),
    moves: list[ClalMove] = CLAL_MOVES,
    deposits: list[tuple[date, str, Parts]] | None = None,
    closing_off: D = D(0),  # the printed closing total misses its parts by this much
    hide_deposits: int = 0,  # rows left out of the deposits table (its totals keep them)
    close_out: bool = False,  # a last row moves the whole balance to another fund
    track: str | None = CLAL_TRACK,  # the `מסלול ההשקעה` line (None: the report has none)
) -> tuple[list[list[str]], Parts]:
    deposits = clal_deposits(year) if deposits is None else deposits
    deposit_parts: Parts = tuple(sum(d[2][i] for d in deposits) for i in range(3))  # type: ignore[assignment]
    moves = list(moves)
    if close_out:
        left: Parts = tuple(  # type: ignore[assignment]
            opening[i] + deposit_parts[i] + sum(m.parts[i] for m in moves) for i in range(3)
        )
        moves.append(ClalMove("כספים שהעברת מהחשבון", tuple(-v for v in left)))  # type: ignore[arg-type]
    closing: Parts = tuple(  # type: ignore[assignment]
        opening[i] + deposit_parts[i] + sum(m.parts[i] for m in moves) for i in range(3)
    )
    start, end = date(year, 1, 1), date(year, 12, 31)

    def balance(day: date, parts: Parts, off: D = D(0)) -> str:
        return f"{_clal_amounts(parts, off)} " + _vis(f"{day:%d.%m.%Y}יתרת החיסכון המצטבר ל-")

    def row(label: str, parts: Parts, off: D = D(0)) -> str:
        return f"{_clal_amounts(parts, off)} " + _vis(label)

    table = [
        f"{_clal_deposit_row(day, month, parts)} " + _vis("חברה לדוגמה")
        for day, month, parts in deposits[hide_deposits:]
    ]
    page1 = [
        _vis("כלל חברה לביטוח ופיננסים"),
        _vis("דוח שנתי מפורט לעמיתים בקרן פנסיה חדשה"),
        _vis(f"דוח שנתי לתקופה {start:%d.%m.%Y} - {end:%d.%m.%Y}"),
        _vis("סוג הקרן קרן פנסיה חדשה כלל פנסיה (מקיפה)"),
        *([_vis(f"{CLAL_FUND} מסלול ההשקעה {track}")] if track else []),
        _vis(f"פירוט הפקדות כספים בקרן בשנת {year}"),
        _vis('סה"כ'),  # a column header, not the table's total
        *table,
        f"{_clal_amounts(deposit_parts)} " + _vis('סה"כ'),
        _vis(f"פירוט הפקדות בגין שנת {year} שהופקדו לאחר תום השנה:"),
        # A deposit for the year's last salary, made after the year: after the table's total.
        f"{_clal_deposit_row(date(year + 1, 1, 12), f'12/{year}', CLAL_PARTS)} "
        + _vis("חברה לדוגמה"),
    ]
    closing_total = sum(closing) + closing_off
    page2 = [
        _vis("תנועות ויתרות כספים בקרן"),
        _vis("מרכיב תגמולים עמית"),
        balance(date(year - 1, 12, 31), opening),
        row("הפקדות כספים לחשבון", deposit_parts),
        *(row(m.label, m.parts, m.off) for m in moves),
        # The closing row: its total is its parts' (plus `closing_off`); the rows' printed
        # totals carry the report's own rounding, so they may miss it by a cent.
        f"{_money(closing_total)} "
        + " ".join(_money(v) for v in (closing[2], closing[1], closing[0]))
        + " "
        + _vis(f"{end:%d.%m.%Y}יתרת החיסכון המצטבר ל-"),
        _vis("*ראה טבלה ריכוז דמי ניהול שנגבו בפועל מחשבון העמית בקרן"),
    ]
    return [page1, page2], closing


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
    rounding: D = D(1),  # the closing is this far off the rounded movements
    months: range = range(3, 10),
) -> list[list[str]]:
    deposits = clal_deposits(year, months)
    total = sum(sum(d[2]) for d in deposits)
    closing = opening + total + sum(v for _, v in moves) + rounding
    end = date(year, quarter * 3, 30 if quarter in (2, 3) else 31)
    table = [
        f"{_clal_deposit_row(day, month, parts, whole=True)}\t" + _vis("חברה לדוגמה")
        for day, month, parts in deposits
    ]
    parts_total = tuple(sum(d[2][i] for d in deposits) for i in (2, 1, 0))
    page = [
        _vis("כלל חברה לביטוח ופיננסים"),
        _vis("דוח רבעוני לעמיתים בקרן כלל פנסיה"),
        _vis(f"הרבעון {CLAL_ORDINALS[quarter - 1]} {year}"),
        _vis("תנועות בקרן בתקופת הדוח"),
        f"{_whole(opening)} " + _vis("יתרת הכספים בקרן בתחילת השנה"),
        f"{_whole(total)} " + _vis("כספים שהופקדו לקרן"),
        *(f"{_whole(v)} " + _vis(label) for label, v in moves),
        f"{_whole(closing)} " + _vis("יתרת הכספים בסוף הרבעון"),
        _vis(f"פירוט הפקדות לקרן בתקופת הדוח עד {end:%d/%m/%Y}"),
        *table,
        " ".join(_whole(v) for v in (total, *parts_total)) + " " + _vis('סה"כ'),
    ]
    return [page]


def clal_quarterly_pdf(**kwargs: Any) -> bytes:
    return _pdf(clal_quarterly_pages(**kwargs))


# --- Clal managers' insurance policy PDFs --------------------------------------------------------
# The yearly report of a policy, laid out as pypdf returns it: visual text order like Clal's
# pension reports, eight money columns (the total, then seven parts), a label that wraps onto the
# next line, a date on the line after its balance row, and every date as stored, reversed
# (31.12.2025 is `5202.21.13`; a deposit row's `DD/MM/YY` is `YY/MM/DD` with its digits reversed).

POLICY_TRACK = "מסלול כללי לדוגמה"  # the investment track the report names
POLICY_PARTS = 7
PolicyParts = tuple[D, D, D, D, D, D, D]
POLICY_ZERO: PolicyParts = (D(0), D(0), D(0), D(0), D(0), D(0), D(0))
# A deposit: the savings parts, and part 7, a dedicated column the deposits fund for the cover.
POLICY_DEPOSIT: PolicyParts = (D("400.00"), D(0), D("700.00"), D("600.00"), D(0), D(0), D("100.00"))
POLICY_GAINS = "רווחים בניכוי הוצאות ניהול השקעות"
POLICY_LOSSES = "הפסדים בניכוי הוצאות ניהול השקעות"
POLICY_DEPOSITS = "הפקדות כספים לפוליסה"
POLICY_IN = "כספים שהעברת לפוליסה"
POLICY_OUT = "כספים שהעברת מהפוליסה"
POLICY_ADJUSTMENT = "התאמות ליתרת סגירה לשנה קודמת"
POLICY_COST_PAID = "עלות פיצוי חודשי באובדן"  # paid from the dedicated column
POLICY_COST_SAVINGS = "עלות שחרור מפרמיה באובדן"  # paid from the savings
POLICY_CONTINUED = {  # the rest of a wrapped label, on the line after the row
    POLICY_GAINS: "השקעות",
    POLICY_LOSSES: "השקעות",
    POLICY_ADJUSTMENT: "קודמת",
    POLICY_COST_PAID: "כושר עבודה לדוגמה",
    POLICY_COST_SAVINGS: "כושר עבודה לדוגמה",
}
# The labels as the report's first line prints them (the wrapped ones lose their last word).
POLICY_FIRST_LINE = {
    POLICY_GAINS: "רווחים בניכוי הוצאות ניהול",
    POLICY_LOSSES: "הפסדים בניכוי הוצאות ניהול",
    POLICY_ADJUSTMENT: "התאמות ליתרת סגירה לשנה",
}


def _policy_parts(*parts: str | D) -> PolicyParts:
    values = tuple(D(p) for p in parts)
    assert len(values) == POLICY_PARTS
    return values  # type: ignore[return-value]


@dataclass(frozen=True)
class PolicyMove:
    label: str
    parts: PolicyParts
    off: D = D(0)  # the printed total misses its parts by this much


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


def _rev(text: str) -> str:
    return text[::-1]


def _policy_amounts(parts: PolicyParts, off: D = D(0)) -> str:
    return " ".join(_money(v) for v in (sum(parts) + off, *parts))


def _policy_yearly(
    year: int = 2023,
    opening: PolicyParts = POLICY_ZERO,
    moves: list[PolicyMove] = POLICY_MOVES,
    deposits: list[tuple[date, str, PolicyParts]] | None = None,
    adjustment: PolicyParts | None = None,  # restates the previous closing (opening row, then this)
    close_out: bool = False,  # a last row moves the whole balance to another policy
    closing_off: D = D(0),  # the printed closing total misses its parts by this much
    hide_deposits: int = 0,  # rows left out of the deposits table (its totals keep them)
    track: str | None = POLICY_TRACK,  # the `מסלול ההשקעה` line (None: the report has none)
    redemption: bool | None = None,  # the redemption-value row (default: unless closed out)
) -> tuple[list[list[str]], PolicyParts]:
    deposits = policy_deposits(year) if deposits is None else deposits
    deposit_parts: PolicyParts = tuple(  # type: ignore[assignment]
        sum((d[2][i] for d in deposits), D(0)) for i in range(POLICY_PARTS)
    )
    moves = list(moves)
    held: PolicyParts = tuple(  # type: ignore[assignment]
        opening[i] + (adjustment[i] if adjustment else D(0)) for i in range(POLICY_PARTS)
    )

    def closing_of(rows: list[PolicyMove]) -> PolicyParts:
        return tuple(  # type: ignore[return-value]
            held[i] + deposit_parts[i] + sum((m.parts[i] for m in rows), D(0))
            for i in range(POLICY_PARTS)
        )

    if close_out:
        left = closing_of(moves)
        moves.append(PolicyMove(POLICY_OUT, tuple(-v for v in left)))  # type: ignore[arg-type]
    closing = closing_of(moves)
    redemption = not close_out if redemption is None else redemption
    start, end = date(year, 1, 1), date(year, 12, 31)

    def printed(day: date) -> str:  # a date as stored: the whole text reversed
        return _rev(f"{day:%d.%m.%Y}")

    def row(label: str, parts: PolicyParts, off: D = D(0)) -> list[str]:
        first = POLICY_FIRST_LINE.get(label, label)
        lines = [f"{_policy_amounts(parts, off)} " + _vis(first)]
        if label in POLICY_CONTINUED:
            lines.append(_vis(POLICY_CONTINUED[label]))
        return lines

    def balance(day: date, parts: PolicyParts, off: D = D(0), dated: str = "ל-") -> list[str]:
        label = f"{_policy_amounts(parts, off)} " + _vis(f"יתרת החיסכון המצטבר {dated}".strip())
        return [label, printed(day)]

    def deposit_row(day: date, month: str, parts: PolicyParts) -> str:
        stamp = _rev(f"{month}") + " " + _rev(f"{day:%d/%m/%y}")
        return f"{_policy_amounts(parts)} {stamp} " + _vis("חברה לדוגמה")

    table = [deposit_row(*d) for d in deposits[hide_deposits:]]
    late = deposit_row(date(year + 1, 1, 10), f"12/{year % 100:02d}", POLICY_DEPOSIT)
    page1 = [
        _vis("כלל חברה לביטוח ופיננסים"),
        _vis("דוח שנתי מפורט לכל אחת מפוליסות ביטוח חיים הכוללות מרכיב חיסכון"),
        _vis(f"דוח שנתי לתקופה {start:%d.%m.%Y} - {end:%d.%m.%Y}"),
        *([_vis(f"{track} מסלול ההשקעה בו מנוהלים כספי החיסכון הצבור")] if track else []),
        _vis("פירוט הפקדות כספים לפוליסה"),
        _vis('סה"כ'),  # a column header, not the table's total
        *table,
        f"{_policy_amounts(deposit_parts)} " + _vis('סה"כ'),
        _vis("פירוט הפקדות בגין השנה שהופקדו לאחר תום השנה:"),
        late,  # a deposit for the year's last salary, made after the year: after the total
    ]
    page2 = [
        _vis("תנועות ויתרות כספים בפוליסה"),
        *balance(date(year - 1, 12, 31), opening),
        *(row(POLICY_ADJUSTMENT, adjustment) if adjustment else []),
        *(balance(date(year - 1, 12, 31), held, dated="") if adjustment else []),
        *row(POLICY_DEPOSITS, deposit_parts),
        "1/2 " + _vis("עמוד"),  # a page break inside the table
        *(line for m in moves for line in row(m.label, m.parts, m.off)),
        *balance(end, closing, closing_off),
        *(balance(end, closing, closing_off, dated="") if redemption else []),
        _vis("*ראה טבלה ריכוז דמי ניהול שנגבו בפועל מחשבון העמית בפוליסה"),
        "1.50% 2.50% 3.50% 4.50% 5.50% " + _vis("תשואה"),  # another table, five columns
    ]
    return [page1, page2], closing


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
        f"{_policy_amounts(POLICY_ZERO)} " + _vis("יתרת החיסכון המצטבר ל-"),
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


@dataclass(frozen=True)
class PhxPolicyMove:
    label: str
    parts: PolicyParts
    off: D = D(0)  # the printed total less the parts' sum


PHX_POLICY_WRAP = {  # a label's first line and the rest, printed on the next one
    "הפקדות כספים לפוליסה": ("הפקדות כספים", "לפוליסה"),
    "כספים שמשכת מהפוליסה": ("כספים שמשכת", "מהפוליסה"),
    "כספים שהעברת מהפוליסה": ("כספים שהעברת", "מהפוליסה"),
    "כספים שהעברת לפוליסה": ("כספים שהעברת", "לפוליסה"),
    "רווחים בניכוי הוצאות ניהול השקעות": ("רווחים בניכוי הוצאות", "ניהול השקעות"),
    "הפסדים בניכוי הוצאות ניהול השקעות": ("הפסדים בניכוי הוצאות", "ניהול השקעות"),
    "דמי ניהול שנגבו בשנה זו": ("דמי ניהול שנגבו בשנה", "*זו"),
    "התאמות ליתרת סגירה לשנה קודמת": ("התאמות ליתרת", "סגירה לשנה קודמת"),
    "עלות הביטוח למקרה": ("עלות הביטוח למקרה", "כיסוי לדוגמה"),
}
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
    months: range = range(1, 13),  # the deposits' months
    adjustment: PolicyParts | None = None,
    late: date | None = date(2022, 12, 30),  # a deposit listed after the table's total
    split_total: bool = False,  # the deposits' total row printed over three lines
) -> list[list[str]]:
    a, b, c, disability = PHX_POLICY_DEPOSIT

    def amounts(parts: PolicyParts, off: D = D(0)) -> str:
        return "".join(_money(v) for v in (*parts, sum(parts, D(0)) + off))

    def deposit(day: date, month: str) -> str:
        values = (D("10000.00"), *PHX_POLICY_DEPOSIT, sum(PHX_POLICY_DEPOSIT))
        return f"{day:%d/%m/%Y}{month}" + "".join(_money(D(v)) for v in values)

    def row(move: PhxPolicyMove) -> list[str]:
        first, rest = PHX_POLICY_WRAP.get(move.label, (move.label, ""))
        return [first + amounts(move.parts, move.off), *([rest] if rest else [])]

    def add(x: PolicyParts, y: PolicyParts) -> PolicyParts:
        return tuple(i + j for i, j in zip(x, y, strict=True))  # type: ignore[return-value]

    n = len(months)
    deposited: PolicyParts = (n * a, D(0), D(0), n * b, n * c, n * disability, D(0))
    started = add(opening, adjustment) if adjustment else opening
    closing = add(started, deposited)
    for move in moves:
        closing = add(closing, move.parts)
    closing = (*closing[:5], D(0), closing[6])  # the disability part never stays
    heading = [f"{year} . פירוט הפקדות כספים לפוליסה בשנת5.ב", "מועד הפקדה"]
    rows = [
        deposit(date(year, m, 10), f"{m - 1 or 12:02d}/{year if m > 1 else year - 1}")
        for m in months
    ]
    totals = "".join(_money(n * v) for v in (*PHX_POLICY_DEPOSIT, sum(PHX_POLICY_DEPOSIT)))
    title = [
        "דוח שנתי מפורט לביטוח חיים",
        f"31.12.{year} - 1.1.{year} דוח שנתי לתקופה",
        "הפניקס חברה לביטוח",
        "דוח שנתי מפורט לכל אחת מפוליסות ביטוח חיים הכוללות מרכיב חיסכון",
        "חלק זה מפרט את הפוליסה",
        "הפניקס חברה לביטוח",
        "מספר הפוליסה" + "0000000000",
    ]
    table = [*heading, 'סה"כ הפקדות', "לפוליסה"]
    if rows:  # the table goes on after a page break, under the same heading
        first_page = [*title, *table, *rows[:-1], "1 מתוך 2 עמוד"]
        total = ['סה"כ', "01/20000.00", totals] if split_total else ['סה"כ' + totals]
        second_page = [*table, rows[-1], *total]
    else:
        first_page = [*title, *heading, f"לא היו הפקדות שוטפות{year} בשנת"]
        second_page = []
    if late is not None:
        second_page += [
            f"שהופקדו לאחר תום השנה{year} פירוט הפקדות בגין שנת",
            deposit(late, f"12/{year}"),
        ]
    second_page += [
        ". תנועות ויתרות כספים בפוליסה" + "6.ב",
        'סה"כ',
        "יתרת החיסכון" + amounts(opening),
        f"31/12/{year % 100 - 1:02d} -המצטבר ל",
    ]
    if adjustment is not None:
        second_page += [
            *row(PhxPolicyMove(POLICY_ADJUSTMENT, adjustment)),
            "יתרת החיסכון" + amounts(started),
            "-המצטבר מעודכנת ל",
            f"31/12/{year % 100 - 1:02d}",
        ]
    second_page += [
        *row(PhxPolicyMove(POLICY_DEPOSITS, deposited)),
        *(line for move in moves for line in row(move)),
        "יתרת החיסכון" + amounts(closing),
        f"31/12/{year % 100:02d} -המצטבר ל",
        ". ראה דמי ניהול שנגבו בפועל מהפוליסה" + "7 .*",
    ]
    return [first_page, second_page]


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


def _xml_rows(tag: str, rows: list[dict[str, str]]) -> str:
    def attr(v: str) -> str:
        return v.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")

    return "".join(
        f'<{tag} accountId="{IBKR_ACCOUNT}" '
        + " ".join(f'{k}="{attr(v)}"' for k, v in row.items())
        + " />\n"
        for row in rows
    )


def ibkr_flex_xml(
    trades: list[dict[str, str]] = IBKR_TRADES,
    cash: list[dict[str, str]] = IBKR_CASH,
    positions: list[dict[str, str]] = IBKR_POSITIONS,
    cash_report: list[dict[str, str]] = IBKR_CASH_REPORT,
    period: tuple[str, str] = IBKR_PERIOD,
    extra: str = "<Transfers />\n<CorporateActions />\n",
) -> bytes:
    sections = (
        f'<AccountInformation accountId="{IBKR_ACCOUNT}" currency="USD" '
        f'accountType="Individual" name="Test Owner" dateOpened="{IBKR_OPENED}" />\n'
        f"<CashReport>\n{_xml_rows('CashReportCurrency', cash_report)}</CashReport>\n"
        f"<OpenPositions>\n{_xml_rows('OpenPosition', positions)}</OpenPositions>\n"
        f"<Trades>\n{_xml_rows('Trade', trades)}</Trades>\n"
        "<TransactionTaxes />\n"
        f"<CashTransactions>\n{_xml_rows('CashTransaction', cash)}</CashTransactions>\n"
        "<InterestAccruals />\n"
        + extra
        + '<ConversionRates>\n<ConversionRate reportDate="20250630" fromCurrency="ILS" '
        'toCurrency="USD" rate="0.28" />\n</ConversionRates>\n'
    )
    return (
        '<FlexQueryResponse queryName="tik" type="AF">\n<FlexStatements count="1">\n'
        f'<FlexStatement accountId="{IBKR_ACCOUNT}" fromDate="{period[0]}" '
        f'toDate="{period[1]}" period="Last365CalendarDays" whenGenerated="20250701;080000">\n'
        f"{sections}</FlexStatement>\n</FlexStatements>\n</FlexQueryResponse>\n"
    ).encode()


# A fund's price history as downloaded from Maya (TASE's disclosure site): UTF-8 with a BOM,
# CRLF, one fund per file, newest day first, the fund number zero-padded to 8 digits, dates
# DD.MM.YYYY, prices in agorot (buy equal to redemption), and columns tik ignores.
MAYA_FUND = "7654321"  # invented
MAYA_HEADER = (
    "מס' קרן,תאריך,מחיר קניה,מחיר פדיון,דמי ניהול (%),שווי נכסים במיל' ₪,"
    "דמי נאמנות (%),שיעור הוספה (%)"
)
# Oldest first here; the file lists them newest first. Weekdays of March 2024, 100.00 shekels
# growing by 0.0137 each day.
MAYA_DAYS = [date(2024, 3, d) for d in (1, 4, 5, 6, 7, 8, 11, 12, 13, 14)]
MAYA_PRICES = {day: D("10000.00") + D("1.37") * i for i, day in enumerate(MAYA_DAYS)}


def maya_prices_csv(
    fund: str = MAYA_FUND, prices: dict[date, D] = MAYA_PRICES, header: str = MAYA_HEADER
) -> bytes:
    lines = [header]
    for day in sorted(prices, reverse=True):
        p = f"{prices[day]:.2f}"
        lines.append(f"{fund.zfill(8)},{day:%d.%m.%Y},{p},{p},0.25,123.4,0.05,0")
    return ("\r\n".join(lines) + "\r\n").encode("utf-8-sig")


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
    "ibkr_flex.xml": ibkr_flex_xml,
    "maya_fund_prices.csv": maya_prices_csv,
    "tase_mutual_funds.csv": tase_mutual_funds_csv,
    "tase_etfs.csv": tase_etfs_csv,
    "tase_foreign_etfs.csv": tase_foreign_etfs_csv,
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
            "date_samples": {serial(date(2025, 1, 5)): "2025-01-05"},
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
            "date_samples": {serial(date(2025, 1, 5)): "2025-01-05"},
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
