"""Pension funds' reports (PDF pages, as lines of text): Phoenix's yearly report, its website's
current-balance page and its quarterly report, and Clal's yearly and quarterly reports. `pdf.pdf`
turns the pages into a file. See `sheets.py` for what these writers are for.

Phoenix's text comes out of the PDF in reading order, a row's amounts run together. Clal's is
laid out as pypdf returns it: a line's words and letters in visual order (reversed), the money
columns as printed ahead of the label, the total first, then the severance, the employer's and
the member's parts. `pdf.vis` turns reading order into that order (and back).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal as D

from tik.demo.writers.pdf import money, shekels, total, vis, whole

# (deposit day, salary month MM/YYYY, salary, the member's, the employer's and the severance parts)
PhxDeposit = tuple[date, str, D, D, D, D]
ORDINALS = ("הראשון", "השני", "השלישי", "הרביעי")


@dataclass(frozen=True)
class PhxMove:
    label: str
    parts: tuple[D, D, D]  # three parts of the movement; the report prints them, then the total


def _phx_row(label: str, parts: tuple[D, D, D], date_prefix: str = "") -> str:
    return date_prefix + label + "".join(money(v) for v in (*parts, total(parts)))


def phoenix_yearly_pages(
    moves: Sequence[PhxMove],
    deposits: Sequence[PhxDeposit],
    *,
    year: int,
    opening: tuple[D, D, D],
    fund: str,
    track: str | None,  # the `מסלול ההשקעה` line (None: the report has none)
    late: tuple[D, D, D, D, D] | None = None,  # a deposit made after the year (see below)
    closing_shift: D = D(0),
    hide_deposits: int = 0,  # rows left out of the deposits table (its totals keep them)
    track_more: str | None = None,  # a line that continues the track's name
    adjustment: tuple[D, D, D] | None = None,  # the fund restates the opening: parts added to it
    employer: str | None = None,  # deposit rows start with the employer's name (variant A)
    employer_wrap: str | None = None,  # words that continue the name on a line before the row
    short_deposits: bool = False,  # deposit rows are a day, the total and the member's part
    short_split: bool = False,  # ... and the member pays only part (else all of it)
) -> list[list[str]]:
    """The yearly report. `late` is the salary, the parts and the total of a deposit for the
    year's last salary, made after the year: it is listed after the deposits table's total."""
    if (
        short_deposits and not short_split
    ):  # only the member pays in: the table has no employer or severance column
        deposits = [(d[0], d[1], d[2], d[3] + d[4] + d[5], D(0), D(0)) for d in deposits]
    deposit_parts = (
        total(d[3] for d in deposits),
        total(d[4] for d in deposits),
        total(d[5] for d in deposits),
    )
    stated = opening  # the opening the report's first balance row states
    if adjustment is not None:
        opening = tuple(o + a for o, a in zip(opening, adjustment, strict=True))  # type: ignore[assignment]
    closing = [opening[i] + deposit_parts[i] + total(m.parts[i] for m in moves) for i in range(3)]
    closing[0] += closing_shift

    def deposit_row(day: date, month: str, sal: D, a: D, b: D, c: D) -> list[str]:
        if short_deposits:
            return [f"{day:%d/%m/%Y}{money(a + b + c)}{money(a)}"]
        row = f"{day:%d/%m/%Y}{month}" + "".join(money(v) for v in (sal, a, b, c, a + b + c))
        if employer is None:
            return [row]
        return [*([employer_wrap] if employer_wrap else []), employer + row]

    page1 = [
        "הפניקס השקעות, ביטוח, אשראי, פיננסים",
        f"תאריך הדוח: 15/03/{year + 1}",
        "דוח שנתי מפורט לעמיתים בקרן פנסיה חדשה",
        f"31.12.{year} - 1.1.{year} דוח שנתי לתקופה",
        "א.2 ריכוז נתונים לעמית בקרן הפנסיה",
        f"שם הקרן{fund}",
        "סוג הקרןקרן פנסיה חדשה מקיפה",
        *([f"מסלול ההשקעה{track}"] if track else []),
        *([track_more] if track and track_more else []),
        f"5.1 פירוט הפקדות כספים בקרן בשנת {year}",
        "מועד הפקדה עבור חודש משכורת",
        'סה"כ הפקדות לקרן',
        *(line for row in deposits[hide_deposits:] for line in deposit_row(*row)),
        ':סה"כ'
        + (
            money(total(deposit_parts)) + money(deposit_parts[0])  # the total, the member's part
            if short_deposits
            else ""
        ),
        *(
            []
            if short_deposits
            else ["".join(money(v) for v in (*deposit_parts, total(deposit_parts)))]
        ),
        *(
            []
            if short_deposits or late is None
            else [
                f"פירוט הפקדות בגין שנת {year} שהופקדו לאחר תום השנה:",
                f"10/01/{year + 1}12/{year}" + "".join(money(v) for v in late),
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
        _phx_row("הפקדות כספים לחשבון", deposit_parts),
        *(_phx_row(m.label, m.parts) for m in moves),
        _phx_row("יתרת החיסכון המצטבר ל", tuple(closing), f"31.12.{year} -"),  # type: ignore[arg-type]
        "*ראה טבלה א.7 ריכוז דמי ניהול שנגבו בפועל מחשבון העמית בקרן",
        "א.7 דמי ניהול שנגבו בפועל מהעמית",
        ".כספים שהעברת לחשבון - סכומים שהועברו לקרן מקופת גמל אחרת במהלך שנת הדוח",
        ".יתרת החיסכון המצטבר ל - יתרת הסגירה כפי שדווחה לעמית בדוח שנתי לשנה קודמת",
    ]
    return [page1, page2]


def phoenix_current_pages(
    moves: Sequence[tuple[str, D]],
    deposits: Sequence[tuple[date, D, D]],
    *,
    opening: D,
    rounding: D,
    fund: str,
    as_of: date,
    printed: date,
    previous: tuple[date, D, D],
    employer: str,
) -> list[list[str]]:
    """The website's current-balance page, in whole shekels: deposits are (day, salary, deposit),
    `previous` the last one of the year before, which the table also lists. `rounding` is how far
    the figures, each rounded, miss the closing."""
    deposited = sum((d[2] for d in deposits), D(0))
    closing = opening + deposited + sum((v for _, v in moves), D(0)) + rounding
    rows = [f"{day:%d.%m.%Y}{employer} {shekels(sal)}{shekels(dep)}" for day, sal, dep in deposits]
    salaries = previous[1] + sum((d[1] for d in deposits), D(0))
    page1 = [
        f"תאריך הדפסה: {printed:%d/%m/%Y}",
        fund,
        f"עדכון: {as_of:%d.%m.%Y}",
        "היי ,",
        "כיצד נוכל לסייע לך?",
        "מה השתנה בקרן הפנסיה שלך בשנה האחרונה?",
        f"{closing:,.0f}₪",
        f"{as_of:%d.%m.%y}-יתרת הכספים בקרן נכון ל",
        "יתרה לתחילת שנה",
        f"יתרת הכספים בקרן בתחילת השנה{shekels(opening)}",
        "הפקדות",
        f"כספים שהופקדו לקרן{shekels(deposited)}",
        *(f"{label}{shekels(value)}" for label, value in moves),
        "יתרה נוכחית",
        f"{as_of:%d.%m.%y}-יתרת הכספים בקרן נכון ל{shekels(closing)}",
        "פירוט יתרת הכספים הנוכחית בקרן בסוף החודש המדווח",
        "פירוט הפקדות",
        f"הפרמיה המשולמת לשנת {as_of.year}",
        f"{as_of:%d.%m.%Y}-הנתונים נכונים ל",
        f"{previous[0]:%d.%m.%Y}{employer} {shekels(previous[1])}{shekels(previous[2])}",
        *rows[:-1],
        f"{deposits[-1][0]:%d.%m.%Y}{employer}",  # wraps onto the next page
    ]
    page2 = [
        f"תאריך הדפסה: {printed:%d/%m/%Y}",
        "היי ,",
        f"{shekels(deposits[-1][1])}{shekels(deposits[-1][2])}",
        f':סה"כ{shekels(salaries)}{shekels(deposited + previous[2])}',
        "מסלולי השקעה",
    ]
    return [page1, page2]


def phoenix_quarterly_pages(
    moves: Sequence[tuple[str, D]],
    deposits: Sequence[PhxDeposit],
    *,
    opening: D,
    rounding: D,
    fund: str,  # "מקיפה" or "משלימה"
    end: date,  # the quarter's last day
) -> list[list[str]]:
    """The quarterly report: the year to the quarter's end, whole shekels, no ₪ sign. `rounding`
    is how far the rounded movements miss the closing."""
    sums = [
        total(d[2] for d in deposits),
        total(d[3] for d in deposits),
        total(d[4] for d in deposits),
        total(d[5] for d in deposits),
    ]
    deposited = total(sums[1:])
    closing = opening + deposited + sum((v for _, v in moves), D(0)) + rounding
    rows = []
    for label, value in moves:
        if label.startswith("עדכון"):  # too long for its cell: wraps after "מנגנון"
            rows += ["עדכון יתרת הכספים בגין הפעלת מנגנון", f"איזון אקטוארי{whole(value)}"]
        else:
            rows.append(f"{label}{whole(value)}")
    table = [
        "\t".join([f"{day:%d/%m/%Y}", month, *(whole(v) for v in (sal, *parts, total(parts)))])
        for day, month, sal, *parts in deposits
    ]
    page = [
        'הפניקס פנסיה בע"מ',
        f"{end + timedelta(days=15):%d/%m/%Y} :תאריך הפקה",
        f"{end.year} דוח רבעוני לעמיתים בקרן הפנסיה החדשה הפניקס פנסיה {fund} "
        f"לרבעון {ORDINALS[end.month // 3 - 1]}",
        "א. תנועות בחשבון",
        'סכום בש"ח',
        f"יתרת הכספים בקרן בתחילת השנה{whole(opening)}",
        f"כספים שהופקדו לקרן{whole(deposited)}",
        *rows,
        f"{end:%d/%m/%Y} יתרת הכספים בקרן ליום{whole(closing)}",
        "ה. פירוט הפקדות לקרן",
        'מועד הפקדה\tעבור חודש\tמשכורת\tתגמולי\tתגמולי\tסה"כ',  # noqa: RUF001
        "משכורת\tעובד\tמעסיק\tהפקדות",  # noqa: RUF001
        *table,
        ':סה"כ',
        "\t".join(whole(v) for v in (*sums, deposited)),
    ]
    return [page]


Parts = tuple[D, D, D]  # member, employer, severance


def _clal_amounts(parts: Parts, off: D = D(0)) -> str:
    """A table row's amounts as they are printed: the total, then the severance, the employer's
    and the member's parts. `off` is the printed total's own rounding."""
    member, employer, severance = parts
    total = member + employer + severance + off
    return " ".join(money(v) for v in (total, severance, employer, member))


@dataclass(frozen=True)
class ClalMove:
    label: str
    parts: Parts
    off: D = D(0)  # the printed total misses its parts by this much


def _clal_deposit_row(day: date, month: str, parts: Parts, salary: D, rounded: bool = False) -> str:
    fmt = whole if rounded else money
    summed = total(parts)
    member, employer, severance = parts
    numbers = " ".join(fmt(v) for v in (summed, severance, employer, member, salary))
    return f"{numbers} {month} {day:%d/%m/%Y}"


def clal_yearly(
    moves: Sequence[ClalMove],
    deposits: Sequence[tuple[date, str, Parts]],
    *,
    year: int,
    opening: Parts,
    salary: D,
    fund: str,
    track: str | None,  # the `מסלול ההשקעה` line (None: the report has none)
    employer: str,
    late: Parts | None = None,  # a deposit made after the year: after the table's total
    closing_off: D = D(0),  # the printed closing total misses its parts by this much
    hide_deposits: int = 0,  # rows left out of the deposits table (its totals keep them)
    close_out: bool = False,  # a last row moves the whole balance to another fund
) -> tuple[list[list[str]], Parts]:
    """The yearly report's pages, and the parts its closing balance is made of."""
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
        return f"{_clal_amounts(parts, off)} " + vis(f"{day:%d.%m.%Y}יתרת החיסכון המצטבר ל-")

    def row(label: str, parts: Parts, off: D = D(0)) -> str:
        return f"{_clal_amounts(parts, off)} " + vis(label)

    table = [
        f"{_clal_deposit_row(day, month, parts, salary)} " + vis(employer)
        for day, month, parts in deposits[hide_deposits:]
    ]
    page1 = [
        vis("כלל חברה לביטוח ופיננסים"),
        vis("דוח שנתי מפורט לעמיתים בקרן פנסיה חדשה"),
        vis(f"דוח שנתי לתקופה {start:%d.%m.%Y} - {end:%d.%m.%Y}"),
        vis("סוג הקרן קרן פנסיה חדשה כלל פנסיה (מקיפה)"),
        *([vis(f"{fund} מסלול ההשקעה {track}")] if track else []),
        vis(f"פירוט הפקדות כספים בקרן בשנת {year}"),
        vis('סה"כ'),  # a column header, not the table's total
        *table,
        f"{_clal_amounts(deposit_parts)} " + vis('סה"כ'),
        vis(f"פירוט הפקדות בגין שנת {year} שהופקדו לאחר תום השנה:"),
        *(
            [
                f"{_clal_deposit_row(date(year + 1, 1, 12), f'12/{year}', late, salary)} "
                + vis(employer)
            ]
            if late is not None
            else []
        ),
    ]
    closing_total = sum(closing) + closing_off
    page2 = [
        vis("תנועות ויתרות כספים בקרן"),
        vis("מרכיב תגמולים עמית"),
        balance(date(year - 1, 12, 31), opening),
        row("הפקדות כספים לחשבון", deposit_parts),
        *(row(m.label, m.parts, m.off) for m in moves),
        # The closing row: its total is its parts' (plus `closing_off`); the rows' printed
        # totals carry the report's own rounding, so they may miss it by a cent.
        f"{money(closing_total)} "
        + " ".join(money(v) for v in (closing[2], closing[1], closing[0]))
        + " "
        + vis(f"{end:%d.%m.%Y}יתרת החיסכון המצטבר ל-"),
        vis("*ראה טבלה ריכוז דמי ניהול שנגבו בפועל מחשבון העמית בקרן"),
    ]
    return [page1, page2], closing


def clal_quarterly_pages(
    moves: Sequence[tuple[str, D]],
    deposits: Sequence[tuple[date, str, Parts]],
    *,
    year: int,
    quarter: int,
    opening: D,
    salary: D,
    employer: str,
    rounding: D,  # the closing is this far off the rounded movements
) -> list[list[str]]:
    """The quarterly report: the year to the quarter's end, in whole shekels."""
    deposited = total(total(d[2]) for d in deposits)
    closing = opening + deposited + total(v for _, v in moves) + rounding
    end = date(year, quarter * 3, 30 if quarter in (2, 3) else 31)
    table = [
        f"{_clal_deposit_row(day, month, parts, salary, rounded=True)}\t" + vis(employer)
        for day, month, parts in deposits
    ]
    parts_total = tuple(total(d[2][i] for d in deposits) for i in (2, 1, 0))
    page = [
        vis("כלל חברה לביטוח ופיננסים"),
        vis("דוח רבעוני לעמיתים בקרן כלל פנסיה"),
        vis(f"הרבעון {ORDINALS[quarter - 1]} {year}"),
        vis("תנועות בקרן בתקופת הדוח"),
        f"{whole(opening)} " + vis("יתרת הכספים בקרן בתחילת השנה"),
        f"{whole(deposited)} " + vis("כספים שהופקדו לקרן"),
        *(f"{whole(v)} " + vis(label) for label, v in moves),
        f"{whole(closing)} " + vis("יתרת הכספים בסוף הרבעון"),
        vis(f"פירוט הפקדות לקרן בתקופת הדוח עד {end:%d/%m/%Y}"),
        *table,
        " ".join(whole(v) for v in (deposited, *parts_total)) + " " + vis('סה"כ'),
    ]
    return [page]
