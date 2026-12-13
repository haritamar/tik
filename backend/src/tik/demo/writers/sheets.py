"""Broker reports that are spreadsheets: Otsar Ha-Hayal, Excellence and Spark.

Each writer lays out invented rows as the real export does (sheet names, titles, metadata rows,
header names, units and signs); the caller gives every value. The demo portfolio
(`tik.demo.generate`) and the tests' synthetic fixtures (`tests/synthetic/make_synthetic.py`)
share them, so a layout is described once. See docs/plan/05-parsers.
"""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import openpyxl
import xlwt

FIXED_TIME = (2025, 7, 1, 0, 0, 0)  # in every file: the same rows give the same bytes
OTSAR_TX_TITLE = 'תנועות בני"ע-אקסל מורחב'


EXCEL_EPOCH = date(1899, 12, 30)


def serial(d: date) -> int:
    return (d - EXCEL_EPOCH).days


def dmy(d: date) -> str:
    return d.strftime("%d/%m/%Y")


def deterministic_zip(data: bytes, transform: dict[str, Any] | None = None) -> bytes:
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


# openpyxl writes 16 digits, so 90.54 becomes 90.54000000000001, another number once read back.
_NUMBER = re.compile(rb"<v>(-?\d+\.\d{12,})</v>")


def xlsx(sheet_name: str, rows: list[list[Any]], transform: Any = None) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = sheet_name
    for row in rows:
        ws.append([float(v) if isinstance(v, D) else v for v in row])
    wb.properties.created = wb.properties.modified = datetime(*FIXED_TIME)
    buf = io.BytesIO()
    wb.save(buf)

    def finish(sheet: bytes) -> bytes:
        sheet = _NUMBER.sub(lambda m: b"<v>%.15g</v>" % float(m[1]), sheet)
        return bytes(transform(sheet)) if transform else sheet

    return deterministic_zip(buf.getvalue(), {"xl/worksheets/sheet1.xml": finish})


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


def otsar_transactions_xls(
    txs: Sequence[OtsarTx],
    *,
    branch: str,
    account: str,
    period: tuple[date, date],
    exported: date,
    currency: str | None = None,
    title: str = OTSAR_TX_TITLE,
) -> bytes:
    """The bank's transactions export (.xls): every figure in major units except the price, which
    is in agorot. `currency` overrides every row's currency (the label as the bank writes it)."""
    wb = xlwt.Workbook(encoding="utf-8")
    ws = wb.add_sheet("Activities")
    ws.write(1, 1, title)
    ws.write(2, 1, f"סניף: {branch}")
    ws.write(2, 2, f"חשבון:  {account}")  # double space, as the bank writes it
    ws.write(2, 3, f"תאריך ייצוא: {exported:%d.%m.%Y}")
    ws.write(2, 4, "שעת ייצוא: 09:30")
    ws.write(3, 1, f"מתאריך :{dmy(period[0])} עד תאריך :{dmy(period[1])}")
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


OtsarForeignHolding = tuple[str, str, str, D, D, D, bool]


def otsar_holdings_xlsx(
    holdings: Sequence[tuple[str, str, str, D, D, D]],
    *,
    branch: str,
    account: str,
    day: date,
    cash: D,
    usd_rate: D,
    value_shift: D = D(0),
    foreign: Sequence[OtsarForeignHolding] = (),
    foreign_label: str = "USD",
    foreign_shift: D = D(0),
    foreign_value_missing: bool = False,
    more_rows: Sequence[list[Any]] = (),
    more_value: D = D(0),
    quirks: bool = False,
) -> bytes:
    """The bank's holdings export on `day`: shekel rows `(group, number, name, quantity, price in
    agorot, cost)` and the checking account's `cash`. `value_shift` is added to
    each shekel row's holding value (a row whose value isn't quantity times price),
    `foreign_shift` to each dollar row's (`foreign_value_missing` leaves its dollar value empty).
    `foreign` adds dollar rows labelled `foreign_label`, priced per unit or per 100 units.
    `more_rows` follow these, worth `more_value` shekels. `quirks` writes the first two rows as
    the exporter sometimes does: a numeric cell holding a space, and a row without cell positions
    (it needs two rows)."""
    foreign_values = [
        q * p / (100 if per_100 else 1) + foreign_shift for _, _, _, q, p, _, per_100 in foreign
    ]
    total = (
        sum((q * p / 100 for _, _, _, q, p, _ in holdings), D(0))
        + sum((v * usd_rate for v in foreign_values), D(0))
        + more_value
    )
    rows: list[list[Any]] = [
        [],
        [None, 'תיק ני"ע'],
        [None, f"סניף: {branch}", f"חשבון: {account}", f"תאריך ייצוא: {dmy(day)}",
         "שעת ייצוא: 18:00"],
        [None, "סיכומים ברמת תיק:"],
        [None, 'שווי תיק בש"ח: ', total, 'יתרה למסחר בש"ח: ', cash],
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
        ils = ccy * usd_rate
        rows.append([None, group])
        rows.append([None, name, num, None, None, qty, price, foreign_label, D(0), D(0), cost,
                     cost, D(0), D(0), D(0), D(0), ils, None if foreign_value_missing else ccy,
                     None, D(0), D(50)])  # fmt: skip
        rows.append([None, f':סה"כ {group}', *[None] * 14, ils])
    rows.extend(more_rows)
    return xlsx("Portfolio", rows, _otsar_holdings_quirks if quirks else None)


OTSAR_STATEMENT_HEADER = [
    "שם נייר", "מספר נייר", "סימבול", "כמות", "שער", "מטבע", "שער עלות מותאם",
    "שער עלות נומינלי", "שינוי משער עלות מותאם בשח", "שינוי משער עלות מותאם באחוז",
    "שינוי משער עלות נומינלי בשח", "שינוי משער עלות נומינלי באחוז", "שווי אחזקה בשח",
    "שווי אחזקה במטבע", "הכנסה לקבל בשח", "הכנסה לקבל במטבע", "מטבע הכנסה לקבל", "אחוז מהתיק",
]  # fmt: skip


def otsar_statement_xls(
    holdings: Sequence[tuple[str, str, str, D, D, str, D | None, D | None]],
    *,
    branch: str,
    account: str,
    day: date,
    value_of: Callable[[str, D, D, str], tuple[D, D]],
    total_shift: D = D(0),
    stray_row: bool = False,
    mislabelled: frozenset[str] = frozenset(),
) -> bytes:
    """The older monthly holdings statement: sheet `Activities`, title `תיק לתאריך ...`, an
    export date later than the statement date, group subtotal rows. A holding is `(group, number,
    name, quantity, price, currency label, cost price, income receivable)`; `value_of` gives its
    value in shekels and in its own currency. `total_shift` is added to
    the stated portfolio total; `stray_row` adds a row with no security number; `mislabelled`
    holds the numbers of USD rows whose currency label is written as shekels (their amounts
    stay in dollars); `day` is the statement's date, exported five days later."""
    total = sum((value_of(n, q, p, c)[0] for _, n, _, q, p, c, _, _ in holdings), D(0))
    wb = xlwt.Workbook(encoding="utf-8")
    ws = wb.add_sheet("Activities")
    ws.write(1, 1, f"תיק לתאריך {day:%d/%m/%Y}")
    ws.write(3, 1, f"סניף: {branch}")
    ws.write(3, 2, f"חשבון: {account}")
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
        value_ils, value_ccy = value_of(num, qty, price, currency)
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


def currency_row(day: date, action: str, sec: tuple[str, str], qty: D, rate: D) -> ExcTx:
    """A row on a currency instrument, priced at the rate: total = amount, ILS = amount * rate."""
    return ExcTx(day, action, sec, qty, rate, qty, fx=rate, total_ils=qty * rate)


def foreign_trade(
    day: date, action: str, sec: tuple[str, str], qty: D, price: D, comm: D, rate: D
) -> ExcTx:
    return ExcTx(day, action, sec, qty, price, qty * price, comm, fx=rate,
                 total_ils=qty * price * rate)  # fmt: skip


def excellence_transactions_xlsx(
    txs: Sequence[ExcTx], *, account: str, period: tuple[date, date], produced: date
) -> bytes:
    """The transactions export: positive amounts, the action says the direction."""
    rows: list[list[Any]] = [
        [], [], [], ["תנועות היסטוריות"], [f"חשבון: {account}"],
        [f"תאריך הפקת הקובץ: {dmy(produced)}"], [f"תאריך נכונות הנתונים: {dmy(period[1])}"], [],
        [f"תאריכים הנכללים בתקופה: {dmy(period[0])} עד {dmy(period[1])}"], [], EXC_TX_HEADER,
    ]  # fmt: skip
    for t in txs:
        rows.append([
            t.security[1], t.security[0], t.action, dmy(t.day), dmy(t.day), t.quantity, t.price,
            t.fx, D(0), t.tax_il, D(25) if t.tax_il else D(0), t.total,
            t.total if t.total_ils is None else t.total_ils, t.commission,
        ])  # fmt: skip
    return xlsx("תנועות היסטוריות", rows)


EXC_HOLDINGS_HEADER = [
    "שם נייר", "מספר נייר", "שער אחרון", "כמות בתיק", "שווי אחזקה (₪)", "שווי במטבע",
    "שינוי יומי %", "שינוי יומי במטבע", "שער עלות", "שינוי מעלות %", "שינוי מעלות במטבע",
    "שינוי מעלות (₪)", "נתח מהתיק", "כמות מושאלת",
]  # fmt: skip


def excellence_holdings_xlsx(
    holdings: Sequence[tuple[str, str, D, D, D, D, D]], *, account: str, day: date, produced: date
) -> bytes:
    """The online balances: `(number, name, quantity, price, shekel value, value in the security's
    currency, cost)` per line."""
    rows: list[list[Any]] = [
        [], [], [], ["יתרות מקוונות"], [f"חשבון: {account}"],
        [f"תאריך הפקת הקובץ: {dmy(produced)}"],
        [f"תאריך נכונות הנתונים: {dmy(day)}, בשעה 17:45"],
        [], [], EXC_HOLDINGS_HEADER,
    ]  # fmt: skip
    for num, name, qty, price, v_ils, v_ccy, cost in holdings:
        rows.append([name, num, price, qty, v_ils, v_ccy, D(0), D(0), cost, D(0), D(0), D(0),
                     D("0.1"), D(0)])  # fmt: skip
    return xlsx("יתרות מקוונות", rows)


EXC_EOD_HEADER = [
    "שם נייר", "מספר נייר", "כמות בתיק", "מחיר ממוצע", "שער בסיס", "רווח / הפסד לא ממומש", "ערך",
    "תאריך פעולה אחרונה", "כמות מושאלת",
]  # fmt: skip


def excellence_end_of_day_xlsx(
    lines: Sequence[tuple[str, str, D, D, D, D]],
    *,
    account: str,
    as_of: str,
    last_action: date,
    produced: date,
) -> bytes:
    """The end-of-day report: `(name, number, quantity, average price, price, value)` per line,
    the value in the line's own currency. `as_of` is the data date as printed (DD/MM/YYYY)."""
    rows: list[list[Any]] = [
        [], [], [], ["תיק סוף יום"], [f"חשבון: {account}"],
        [f"תאריך הפקת הקובץ: {dmy(produced)}"], [f"תאריך נכונות הנתונים: {as_of}"], [], [],
        EXC_EOD_HEADER,
    ]  # fmt: skip
    for name, num, qty, avg, price, value in lines:
        rows.append([name, num, qty, avg, price, D(0), value, dmy(last_action), D(0)])
    return xlsx("תיק סוף יום", rows)


SPARK_TX_HEADER = [
    "תאריך", "סוג פעולה", "שם נייר", "מס' נייר / סימבול", "כמות", "שער ביצוע", "מטבע",
    "עמלת פעולה", "עמלות נלוות", 'תמורה במט"ח', "תמורה בשקלים", "יתרה שקלית",
    "אומדן מס רווחי הון",
]  # fmt: skip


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


def spark_transactions_xlsx(
    txs: Sequence[SparkTx],
    *,
    fund: str,
    newest_first: bool = True,
    start_balance: D = D(0),
) -> bytes:
    """The transactions export, from chronological rows: newest first, with the running balance.
    A row with a quantity is on security `fund` unless it names its own; any other is cash (900)."""
    balance = start_balance
    lines = []
    for t in txs:
        balance += t.amount
        security = t.security or (fund if t.quantity else "900")
        lines.append([
            dmy(t.day), t.action, t.description, D(security), t.quantity, t.price, "₪ ",
            t.commission, D(0), D(0), t.amount, balance, D(0),
        ])  # fmt: skip
    rows: list[list[Any]] = [SPARK_TX_HEADER, *(lines[::-1] if newest_first else lines)]
    return xlsx("Sheet 1", rows)


SPARK_HOLDINGS_HEADER = [
    "שם נייר", "מספר נייר", "סימבול", "סוג נייר", "מטבע", "כמות נוכחית", "שער", "% שינוי",
    "שווי נוכחי", "רווח/הפסד יומי", "שינוי מעלות", "שינוי מעלות ב%", "שינוי מעלות במטבע מקור",
    "שינוי מעלות במטבע מקור ב%", "עלות", "מחיר ממוצע", "מחיר ממוצע במטבע מקור", "אחוז אחזקה",
    "עלות FIFO בוקר", "% ש.מעלות FIFO בוקר", "ש.מעלות FIFO בשקלים בוקר", "מ.ממוצע FIFO",
]  # fmt: skip


def spark_holdings_xlsx(
    holdings: Sequence[tuple[str, str, str, D, D, D, D]], value_shift: D = D(0)
) -> bytes:
    """The holdings export: `(number, name, symbol, quantity, price in agorot, cost, share of the
    account in percent)` per line. The file says neither its account nor its date."""
    rows = [_spark_holding(*h, value_shift) for h in holdings]
    return xlsx("Sheet 1", [SPARK_HOLDINGS_HEADER, *rows])


def _spark_holding(
    num: str, name: str, symbol: str, qty: D, price: D, cost: D, share: D, value_shift: D
) -> list[Any]:
    value = qty * price / 100 + value_shift
    return [
        name, D(num), symbol, 'מניות בש"ח', "שקל חדש                    001", qty, price,
        "-0.25%", value, D(0), D(0), D(0), D(0), D(0), cost, D(0), D(0), share, cost, D(0), D(0),
        D(0),
    ]  # fmt: skip
