"""Managers' insurance policies' yearly reports (PDF pages, as lines of text): Clal's and
Phoenix's. `pdf.pdf` turns the pages into a file. See `sheets.py` for what these writers are for.

Clal's is laid out as pypdf returns it: visual text order like its pension reports, eight money
columns (the total, then seven parts), a label that wraps onto the next line, a date on the line
after its balance row, and every date as stored, reversed (31.12.2025 is `5202.21.13`; a deposit
row's `DD/MM/YY` is `YY/MM/DD` with its digits reversed). Phoenix's has the same template in
reading order: the label, seven parts, then the total, all run together. Its sixth part is the
disability cover's: the deposits pay it, the savings never hold it, and what it doesn't use is
taken out of the gains row's total.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal as D

from tik.demo.writers.pdf import money, vis

POLICY_PARTS = 7


PolicyParts = tuple[D, D, D, D, D, D, D]


POLICY_ZERO: PolicyParts = (D(0), D(0), D(0), D(0), D(0), D(0), D(0))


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


POLICY_FIRST_LINE = {
    POLICY_GAINS: "רווחים בניכוי הוצאות ניהול",
    POLICY_LOSSES: "הפסדים בניכוי הוצאות ניהול",
    POLICY_ADJUSTMENT: "התאמות ליתרת סגירה לשנה",
}


def policy_parts(*parts: str | int | D) -> PolicyParts:
    values = tuple(D(p) for p in parts)
    assert len(values) == POLICY_PARTS
    return values  # type: ignore[return-value]


@dataclass(frozen=True)
class PolicyMove:
    label: str
    parts: PolicyParts
    off: D = D(0)  # the printed total misses its parts by this much


def _rev(text: str) -> str:
    return text[::-1]


def policy_amounts(parts: PolicyParts, off: D = D(0)) -> str:
    return " ".join(money(v) for v in (sum(parts) + off, *parts))


def clal_policy_yearly(
    moves: Sequence[PolicyMove],
    deposits: Sequence[tuple[date, str, PolicyParts]],
    *,
    year: int,
    opening: PolicyParts,
    track: str | None,  # the `מסלול ההשקעה` line (None: the report has none)
    employer: str,
    late: PolicyParts | None = None,  # a deposit made after the year: after the table's total
    adjustment: PolicyParts | None = None,  # restates the previous closing (opening row, then this)
    close_out: bool = False,  # a last row moves the whole balance to another policy
    closing_off: D = D(0),  # the printed closing total misses its parts by this much
    hide_deposits: int = 0,  # rows left out of the deposits table (its totals keep them)
    redemption: bool | None = None,  # the redemption-value row (default: unless closed out)
) -> tuple[list[list[str]], PolicyParts]:
    """Clal's yearly report's pages, and the parts its closing balance is made of."""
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
        lines = [f"{policy_amounts(parts, off)} " + vis(first)]
        if label in POLICY_CONTINUED:
            lines.append(vis(POLICY_CONTINUED[label]))
        return lines

    def balance(day: date, parts: PolicyParts, off: D = D(0), dated: str = "ל-") -> list[str]:
        label = f"{policy_amounts(parts, off)} " + vis(f"יתרת החיסכון המצטבר {dated}".strip())
        return [label, printed(day)]

    def deposit_row(day: date, month: str, parts: PolicyParts) -> str:
        stamp = _rev(f"{month}") + " " + _rev(f"{day:%d/%m/%y}")
        return f"{policy_amounts(parts)} {stamp} " + vis(employer)

    table = [deposit_row(*d) for d in deposits[hide_deposits:]]
    page1 = [
        vis("כלל חברה לביטוח ופיננסים"),
        vis("דוח שנתי מפורט לכל אחת מפוליסות ביטוח חיים הכוללות מרכיב חיסכון"),
        vis(f"דוח שנתי לתקופה {start:%d.%m.%Y} - {end:%d.%m.%Y}"),
        *([vis(f"{track} מסלול ההשקעה בו מנוהלים כספי החיסכון הצבור")] if track else []),
        vis("פירוט הפקדות כספים לפוליסה"),
        vis('סה"כ'),  # a column header, not the table's total
        *table,
        f"{policy_amounts(deposit_parts)} " + vis('סה"כ'),
        vis("פירוט הפקדות בגין השנה שהופקדו לאחר תום השנה:"),
        *(
            [deposit_row(date(year + 1, 1, 10), f"12/{year % 100:02d}", late)]
            if late is not None
            else []
        ),
    ]
    page2 = [
        vis("תנועות ויתרות כספים בפוליסה"),
        *balance(date(year - 1, 12, 31), opening),
        *(row(POLICY_ADJUSTMENT, adjustment) if adjustment else []),
        *(balance(date(year - 1, 12, 31), held, dated="") if adjustment else []),
        *row(POLICY_DEPOSITS, deposit_parts),
        "1/2 " + vis("עמוד"),  # a page break inside the table
        *(line for m in moves for line in row(m.label, m.parts, m.off)),
        *balance(end, closing, closing_off),
        *(balance(end, closing, closing_off, dated="") if redemption else []),
        vis("*ראה טבלה ריכוז דמי ניהול שנגבו בפועל מחשבון העמית בפוליסה"),
        "1.50% 2.50% 3.50% 4.50% 5.50% " + vis("תשואה"),  # another table, five columns
    ]
    return [page1, page2], closing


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


def phoenix_policy_pages(
    moves: Sequence[PhxPolicyMove],
    *,
    year: int,
    opening: PolicyParts,
    monthly: tuple[D, D, D, D],  # a deposit: three savings parts and the disability cover's
    salary: D,
    months: range,  # the deposits' months
    adjustment: PolicyParts | None = None,
    late: date | None = None,  # a deposit listed after the table's total
    split_total: bool = False,  # the deposits' total row printed over three lines
) -> tuple[list[list[str]], PolicyParts]:
    """Phoenix's yearly report's pages, and the parts its closing balance is made of."""
    a, b, c, disability = monthly

    def amounts(parts: PolicyParts, off: D = D(0)) -> str:
        return "".join(money(v) for v in (*parts, sum(parts, D(0)) + off))

    def deposit(day: date, month: str) -> str:
        values = (salary, *monthly, sum(monthly, D(0)))
        return f"{day:%d/%m/%Y}{month}" + "".join(money(v) for v in values)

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
    totals = "".join(money(n * v) for v in (*monthly, sum(monthly, D(0))))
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
    return [first_page, second_page], closing
