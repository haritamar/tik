"""The demo's two homes: when each is known from, and what came in and went out (#28), in the same
files a user fills in. A manager rents the flat out, so its rent waits in the manager's cash until
the next payout; the home its owner lives in has only costs."""

from __future__ import annotations

import csv
import io
from datetime import date, timedelta
from decimal import Decimal as D

from tik.db.enums import Institution, PropertyItem
from tik.demo.ledger import Clock, Demo, DemoFile, add_months, cents, first_month
from tik.demo.writers.mortgages import Loan, mortgage_notice_pdf, mortgage_yearly_pdf
from tik.importers.added import SUFFIX
from tik.importers.added import write as write_added
from tik.importers.manual import MANAGER, OWNER, PROPERTY_COLUMNS, TITLE

HOME, FLAT = "דירת מגורים", "דירה להשקעה"
RENT, FEE, INCOME_TAX = D(3600), D("0.08"), D("0.1")
RATE = D("0.0045")  # a month's interest on both mortgages
BORROWED, MONTHLY, LOAN_NUMBER = D(900000), D("5400.00"), "12-3456789-01"  # the home's
FLAT_BORROWED, FLAT_MONTHLY, FLAT_LOAN = D(450000), D("2700.00"), "12-3456789-02"
BANK_ACCOUNT = "246810"
# The flat's block, parcel and sub-parcel, invented like the rest.
FLAT_PARCEL = "990001-12-5"
Item = PropertyItem
Row = tuple[date, PropertyItem, str, D, str]  # day, what it is, through whom, amount, source


def home_since(today: date) -> date:
    return add_months(first_month(today), 3)


def flat_since(today: date) -> date:
    return add_months(home_since(today), 6)


def _file(name: str, home: str, start: date, today: date, rows: list[Row]) -> DemoFile:
    out = io.StringIO()
    write = csv.writer(out, lineterminator="\n").writerow
    write([TITLE, 1])
    write(["property", home])
    first = min([start, *(r[0] for r in rows)])
    write(["covers", f"{first:%d/%m/%Y}", f"{today:%d/%m/%Y}"])
    write([])
    write(PROPERTY_COLUMNS)
    for day, item, through, amount, source in sorted(rows, key=lambda r: r[0]):
        if day <= today:
            write([f"{day:%d/%m/%Y}", item, through, "ILS", amount, source, ""])
    return DemoFile(name, out.getvalue().encode("utf-8-sig"), home)


def mortgage_files(
    start: date, today: date, home: str, number: str, borrowed: D, monthly: D, *, notices: bool
) -> list[DemoFile]:
    """A home's mortgage, first paid a month after the purchase: a statement of each year that
    has ended, and with `notices` those since the start of the last of those years. Two of them
    are missing: that year's, so tik works it out, and (from April on) one of this year, which
    Data asks for."""
    files: list[DemoFile] = []
    prefix = "mortgage" if home == HOME else "flat-mortgage"
    owed, month = borrowed, add_months(start.replace(day=1), 1)
    principal, months = D(0), [D(0)] * 12
    while add_months(month, 1) <= today.replace(day=1):  # a notice comes the month after
        interest = cents(owed * RATE)
        owed -= monthly - interest
        principal += monthly - interest
        months[month.month - 1] = monthly
        missing = 8 if month.year < today.year else 2
        if notices and month.year >= today.year - 1 and month.month != missing:
            data = mortgage_notice_pdf(month.month, month.year, interest, account=BANK_ACCOUNT)
            files.append(DemoFile(f"mortgage-{month:%Y-%m}.pdf", data, home))
        if month.month == 12:
            loan = Loan(number, months, principal=principal,
                        interest=sum(months, D(0)) - principal, owed_principal=owed)  # fmt: skip
            data = mortgage_yearly_pdf([loan], month.year)
            files.append(DemoFile(f"{prefix}-{month.year}.pdf", data, home))
            principal, months = D(0), [D(0)] * 12
        month = add_months(month, 1)
    return files


def bills(account: int, today: date) -> DemoFile:
    """Two bills of the home that an assistant read and a person saved."""
    source = "חשבונות שהגיעו במייל"
    rows: list[dict[str, object]] = [
        {
            "date": (today - timedelta(days=back)).isoformat(), "action": item.value,
            "through": OWNER, "currency": "ILS", "amount": amount, "source_text": text,
        }
        for back, item, amount, text in (
            (64, Item.REPAIR, "460", "תיקון נזילה במטבח, סה״כ לתשלום 460 ש״ח"),
            (31, Item.OTHER_COST, "320", "ועד הבית, לתשלום 320 ש״ח"),
        )
    ]  # fmt: skip
    data = write_added(account=account, institution=Institution.MANUAL, source=source, rows=rows)
    return DemoFile(f"{source}{SUFFIX}", data, HOME)


def homes(demo: Demo, clock: Clock) -> None:
    today = clock.today
    start = home_since(today)
    lived: list[Row] = [
        # Paid before the contract was signed: it counts on the purchase day.
        (start - timedelta(days=12), Item.PURCHASE_COSTS, OWNER, D(2500), "חשבון בדק בית"),
        (start, Item.PURCHASE_COSTS, OWNER, D(36000), "חשבון עורך דין ומס רכישה"),
        (start + timedelta(days=95), Item.OTHER_COST, OWNER, D(640), "חשבון ועד הבית"),
    ]
    start = flat_since(today)
    flat: list[Row] = [
        (start, Item.DEPOSIT, MANAGER, D(1000), "הסכם ניהול"),
        (start + timedelta(days=210), Item.REPAIR, MANAGER, D(780), "דוח חברת הניהול"),
        (start + timedelta(days=400), Item.IMPROVEMENT, OWNER, D(24000), "חשבון קבלן"),
        (start + timedelta(days=410), Item.PROPERTY_TAX, OWNER, D(520), "חשבון ארנונה"),
        (date(start.year + 1, 8, 14), Item.INCOME_TAX_REFUND, OWNER, D(180), "הודעת מס הכנסה"),
    ]
    collected: dict[int, D] = {}
    months = (today.year - start.year) * 12 + today.month - start.month
    for n in range(months + 1):
        day = add_months(start, n)
        if n % 12 == 1:
            lived.append((day, Item.INSURANCE, OWNER, D(1450), "פוליסת ביטוח דירה"))
            flat.append((day, Item.INSURANCE, OWNER, D(890), "פוליסת ביטוח דירה"))
            flat.append((day, Item.ACCOUNTING, OWNER, D(600), "חשבון רואה חשבון"))
        if n == 13:
            continue  # between two tenants
        rent = RENT + 100 * (n // 12)
        fee = cents(rent * FEE)
        collected[day.year] = collected.get(day.year, D(0)) + rent
        source = f"דוח חברת הניהול {day:%m/%Y}"
        flat += [
            (day, Item.RENT, MANAGER, rent, source),
            (day, Item.MANAGEMENT_FEE, MANAGER, fee, source),
            (day + timedelta(days=9), Item.WITHDRAWAL, MANAGER, rent - fee, source),
        ]
    flat += [
        # A tenth of the year's rent, by the end of the January after it.
        (date(year + 1, 1, 30), Item.INCOME_TAX, OWNER, cents(rent * INCOME_TAX),
         f"אישור תשלום מס הכנסה, {year}")
        for year, rent in collected.items()
    ]  # fmt: skip
    demo.home_files = [
        _file("home-costs.csv", HOME, home_since(today), today, lived),
        _file("flat-rent.csv", FLAT, start, today, flat),
        *mortgage_files(
            home_since(today), today, HOME, LOAN_NUMBER, BORROWED, MONTHLY, notices=True
        ),
        *mortgage_files(start, today, FLAT, FLAT_LOAN, FLAT_BORROWED, FLAT_MONTHLY, notices=False),
    ]
