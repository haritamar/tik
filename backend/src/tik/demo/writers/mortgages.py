"""Otsar's yearly mortgage statement, in both of its layouts (docs/plan/05-parsers/
21-otsar-mortgage.md). The values come from the caller."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal as D

from tik.demo.writers.pdf import Placed, money, placed_pdf

MONTHS = ("ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני",
          "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר")  # fmt: skip
ZERO = D(0)
ROW = 9.0  # points between two rows


@dataclass(frozen=True)
class Loan:
    """A loan's column: its twelve payments, what they were made of, and what is owed after."""

    number: str
    months: Sequence[D]
    principal: D = ZERO
    principal_indexation: D = ZERO
    interest: D = ZERO
    interest_indexation: D = ZERO
    other_payments: D = ZERO
    early_repayment_fees: D = ZERO
    late_interest: D = ZERO
    owed_principal: D = ZERO
    owed_indexation: D = ZERO
    owed_arrears: D = ZERO
    owed_late_interest: D = ZERO

    @property
    def parts(self) -> list[D]:
        return [self.principal, self.principal_indexation, self.interest,
                self.interest_indexation, self.other_payments, self.early_repayment_fees,
                self.late_interest]  # fmt: skip

    @property
    def owed(self) -> list[D]:
        return [self.owed_principal, self.owed_indexation, self.owed_arrears,
                self.owed_late_interest]  # fmt: skip


def _rows(loans: Sequence[Loan], older: bool) -> list[tuple[str, list[D | None]]]:
    """The table's rows below its header: the label, and a number (or none) per loan."""

    def each(values: list[list[D]], n: int) -> list[D | None]:
        return [v[n] or None for v in values]

    months, parts = [list(loan.months) for loan in loans], [loan.parts for loan in loans]
    owed = [loan.owed for loan in loans]
    blank: list[D | None] = [None for _ in loans]
    return [
        *((month, each(months, n)) for n, month in enumerate(MONTHS)),
        ('סה"כ תשלומים לווה' if older else 'סה"כ תשלומי לווה', [sum(m, ZERO) for m in months]),
        ("שינויים כספיים", blank),
        ("השתתפות בתשלומים", blank),
        ("סך כל התשלומים", blank),
        ("פירוט מרכיבי התשלומים", blank),
        ("קרן", each(parts, 0)),
        ("הפרשי הצמדה על הקרן", each(parts, 1)),
        ("ריבית", each(parts, 2)),
        ("הפרשי הצמדה על הריבית", each(parts, 3)),
        ("תשלומים נלווים", each(parts, 4)),
        ("עמלות פרעון מוקדם", each(parts, 5)),
        ("ריבית פיגורים שזוכתה", each(parts, 6)),
        ('ס"ה תשלומים', [sum(p, ZERO) for p in parts]),  # noqa: RUF001
        ('תשלום פיגורים ע"ח שנה קודמת', blank),
        ("יתרה ליום", blank),
        ("קרן הלוואה" if older else "קרן ההלוואה", each(owed, 0)),
        ("הפרשי הצמדה", each(owed, 1)),
        ("חוב בפיגור", each(owed, 2)),
        ("ריבית פיגורים", each(owed, 3)),
        ('ס"ה יתרות', [sum(o, ZERO) for o in owed]),  # noqa: RUF001
        ("יתרת מענקים מותנים ו/או הלוואות עומדות", blank),
    ]


def mortgage_yearly_pdf(loans: Sequence[Loan], year: int, *, older: bool = False) -> bytes:
    """The first loan is the rightmost column. `older`: stored column by column, with a point for
    each empty cell (also of the columns no loan uses) a little below its row's label."""
    lefts = [322.0 - 88 * n if older else 316.0 - 88 * n for n in range(len(loans))]
    top, pieces = 645.0, []
    said = {"פירוט מרכיבי התשלומים": ":", "יתרה ליום": f":31.12.{year}"}
    header: list[Placed] = [(470, top, "מס' הלוואה" if older else "מספר הלוואה")]
    header += [(447, top - 2 * ROW, "תאריך סיום ההלוואה")]
    header += [(457, top - 3 * ROW, "תשלומים בשנת"), (441, top - 3 * ROW, f"{year}")]
    pieces += header
    cells: list[list[Placed]] = []
    for left, loan in zip(lefts, loans, strict=True):
        start, end = loan.number[:11], loan.number[11:]
        cells.append([(left, top + 1.3, start), (left + 27, top - ROW + 0.8, end),
                      (left + 4, top - 2 * ROW, "15/06/2049")])  # fmt: skip
    empty: list[Placed] = []
    for n, (label, values) in enumerate(_rows(loans, older), start=4):
        y = top - ROW * n
        pieces.append((440, y, label))
        if label in said:
            pieces.append((425, y, said[label]))
        for column, left, value in zip(cells, lefts, values, strict=True):
            if value is not None and value < 1:  # printed as a point and its decimals, apart
                column += [(left, y + 0.2, "."), (left, y + 0.2, money(value)[-2:])]
            elif value is not None:
                column.append((left + (14 if value < 10000 else 10), y + 0.2, money(value)))
            elif older:
                column.append((left + 28, y, "."))
        if older:
            empty += [(87, y - 1.4, "."), (175 - 88 * (len(loans) - 2), y - 1.4, ".")]
    if older:
        pieces += [p for column in cells for p in column] + empty
    else:  # row by row
        pieces += sorted((p for column in cells for p in column), key=lambda p: -p[1])
    return placed_pdf([pieces])


def mortgage_notice_pdf(
    month: int, year: int, interest: D, fees: D = ZERO, account: str = "123456"
) -> bytes:
    """Otsar's monthly notice of fees and interest. The account's own fees and interest (invented
    here) come first; only the housing loans' are the property's."""

    def row(y: float, label: str, value: D) -> list[Placed]:
        # A character with no letter stands where the shekel sign is, and a point after it.
        return [(434, y, label), (408, y, "בסך"), (370, y, money(value)), (365, y, ".")]

    return placed_pdf([[
        (421, 656, "סיכום עמלות וריביות חודשי"), (500, 656, "הודעה בגין"),
        (492, 638, "להלן: בסכומים"), (441, 638, "חודש במהלך"),
        (425, 638, f"{month:02}/{year}"), (346, 638, "מספר חשבונך חויב"), (314, 638, account),
        *row(628, "עמלות", D("12.30")), *row(618, "ריביות", D("4.56")),
        *row(608, "עמלות בגין הלוואות לדיור", fees),
        *row(598, "ריביות בגין הלוואות לדיור", interest),
        (496, 560, "סוג הריבית"), (285, 560, "סכום"),
        (440, 540, 'סה"כ ריביות בגין הלוואות לדיור בש"ח'), (288, 540, money(interest)),
    ]])  # fmt: skip
