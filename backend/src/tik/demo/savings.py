"""The demo's retirement savings: two pension funds and two managers' insurance policies, at Phoenix
and Clal."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN
from decimal import Decimal as D

from tik.demo import standins
from tik.demo.ledger import (
    EMPLOYER,
    Clock,
    Demo,
    DemoAccount,
    DemoFile,
    add_months,
    cents,
)
from tik.demo.writers import pensions, policies
from tik.demo.writers.pdf import pdf, total
from tik.demo.writers.pensions import ClalMove, Parts, PhxDeposit, PhxMove
from tik.demo.writers.policies import PhxPolicyMove, PolicyMove, PolicyParts, policy_parts

LAST_REPORT = (3, 20)  # the yearly reports of a year are out by this day of the next
QUARTER_OUT = timedelta(days=15)  # ... and a quarterly report this long after its quarter

# --- pensions and policies -----------------------------------------------------------------------

GAINS, LOSSES = policies.POLICY_GAINS, policies.POLICY_LOSSES
PENSION = standins.Shape(100, 0.07, 0.03, 0.0)  # the index every pension track follows


def _return(start: date, end: date) -> D:
    """What a pension track made between two days, as a fraction."""
    before, after = (standins.level("pension", PENSION, d) for d in (start, end))
    return standins.rounded(after / before - 1, "0.0001")


def _reported_years(clock: Clock) -> list[int]:
    """The years whose yearly report is out."""
    return [
        year
        for year in range(clock.start.year, clock.today.year)
        if clock.today >= date(year + 1, *LAST_REPORT)
    ]


def _grown(parts: tuple[D, ...], added: tuple[D, ...], made: D) -> tuple[D, ...]:
    """Each part's gains over a period in which `added` came in evenly."""
    return tuple(cents((p + a / 2) * made) for p, a in zip(parts, added, strict=True))


def _share(parts: tuple[D, ...], fraction: D) -> tuple[D, ...]:
    return tuple(-cents(p * fraction) for p in parts)


def _three(parts: tuple[D, ...]) -> Parts:
    a, b, c = parts
    return a, b, c


def old_pension(demo: Demo, clock: Clock) -> tuple[int, Parts]:
    """Clal's pension fund, from an old job: two years of deposits, then all of it moves to the
    new fund. Returns the year it moved and the parts that did."""
    demo.accounts.append(DemoAccount("old-pension", "קרן פנסיה ישנה"))
    held: Parts = (D("21000.00"), D("22750.00"), D("29150.00"))
    monthly: Parts = (D("420.00"), D("455.00"), D("583.10"))
    salary, moved_in = D("7000.00"), clock.start.year + 2
    parts: Parts = (D(0), D(0), D(0))
    for year in range(clock.start.year, moved_in + 1):
        leaving = year == moved_in
        first = clock.start.month if year == clock.start.year else 1
        deposits = [] if leaving else [
            (date(year, m, 12), f"{m - 1 or 12:02d}/{year if m > 1 else year - 1}", monthly)
            for m in range(first, 13)
        ]  # fmt: skip
        added = _three(tuple(p * len(deposits) for p in monthly))
        made = _return(date(year, 1, 1), date(year, 6, 30) if leaving else date(year, 12, 31))
        moves = [
            ClalMove(GAINS if made >= 0 else LOSSES, _three(_grown(held, added, made))),
            ClalMove("דמי ניהול שנגבו בשנה זו*", _three(_share(held, D("0.0022")))),
            ClalMove("עלות הביטוח לסיכוני נכות", (D("-60.00"), D("0.00"), D("-84.00"))),
        ]
        pages, closing = pensions.clal_yearly(
            moves,
            deposits,
            year=year,
            opening=held,
            salary=salary,
            fund="כלל פנסיה מקיפה",
            track=None,
            employer=EMPLOYER,
            close_out=leaving,
        )
        if leaving:
            parts = _three(tuple(h + total(m.parts[i] for m in moves) for i, h in enumerate(held)))
        held = closing
        demo.files.append(DemoFile(f"clal-pension-{year}.pdf", pdf(pages), "old-pension"))
    demo.closed.append("old-pension")
    return moved_in, parts


def pension(demo: Demo, clock: Clock, arrived: tuple[int, Parts]) -> None:
    """Phoenix's pension fund: a yearly report per year that has one, then the newest quarterly."""
    demo.accounts.append(DemoAccount("pension", "קרן פנסיה"))
    fund = "הפניקס פנסיה מקיפה"
    held: Parts = (D("48200.00"), D("51600.00"), D("62300.00"))
    salary, each = D("18000.00"), (D("1260.00"), D("1350.00"), D("1499.40"))

    def deposit(year: int, m: int) -> PhxDeposit:
        return date(year, m, 10), f"{m - 1 or 12:02d}/{year if m > 1 else year - 1}", salary, *each

    years = _reported_years(clock)
    for year in years:
        deposits = [deposit(year, m) for m in range(1, 13)]
        added = _three(tuple(p * 12 for p in each))
        moves = []
        if year == arrived[0]:
            moves.append(PhxMove("כספים שהעברת לחשבון", arrived[1]))
            added = _three(tuple(a + b for a, b in zip(added, arrived[1], strict=True)))
        made = _return(date(year, 1, 1), date(year, 12, 31))
        moves += [
            PhxMove(GAINS if made >= 0 else LOSSES, _three(_grown(held, added, made))),
            PhxMove("*דמי ניהול שנגבו בשנה זו", _three(_share(held, D("0.0021")))),
            PhxMove("עלות הביטוח לסיכוני נכות", (D("-310.00"), D("0.00"), D("-420.00"))),
            PhxMove("עלות הביטוח לשאירים", (D("-140.00"), D("0.00"), D("-190.00"))),
        ]
        pages = pensions.phoenix_yearly_pages(
            moves, deposits, year=year, opening=held, fund=fund, track=None
        )
        paid = [p * 12 for p in each]
        held = _three(
            tuple(h + paid[i] + total(m.parts[i] for m in moves) for i, h in enumerate(held))
        )
        demo.files.append(DemoFile(f"phoenix-pension-{year}.pdf", pdf(pages), "pension"))
    quarter = _quarter(clock, years[-1] + 1)
    if quarter is None:
        return
    opening = total(held).quantize(D(1), ROUND_HALF_EVEN)
    rows = [deposit(quarter.year, m) for m in range(1, quarter.month + 1)]
    whole = [(d, m, *(v.quantize(D(1), ROUND_HALF_EVEN) for v in rest)) for d, m, *rest in rows]
    made = _return(date(quarter.year, 1, 1), quarter)
    months = quarter.month
    moves_whole = [
        (GAINS if made >= 0 else LOSSES, (opening * made).quantize(D(1), ROUND_HALF_EVEN)),
        ("דמי ניהול שנגבו בשנה זו", -(opening * D("0.0021") * months / 12).quantize(D(1))),
        ("עלות ביטוח לסיכוני נכות", D(-62 * months)),
    ]
    pages = pensions.phoenix_quarterly_pages(
        moves_whole,
        whole,  # type: ignore[arg-type]  # a deposit's date, month and four amounts
        opening=opening,
        rounding=D(0),
        fund="מקיפה",
        end=quarter,
    )
    demo.files.append(DemoFile(f"phoenix-pension-{quarter}.pdf", pdf(pages), "pension"))


def _quarter(clock: Clock, year: int) -> date | None:
    """The year's newest quarter whose report is out."""
    ends = [add_months(date(year, q * 3, 1), 1) - timedelta(days=1) for q in (1, 2, 3, 4)]
    return max((e for e in ends if e + QUARTER_OUT <= clock.today), default=None)


def both_policies(demo: Demo, clock: Clock) -> None:
    """Two managers' insurance policies, with a yearly report each: Phoenix's still gets deposits,
    Clal's doesn't."""
    demo.accounts.append(DemoAccount("policy", "ביטוח מנהלים פעיל"))
    held = policy_parts(14200, 0, 0, 15900, 21800, 0, 0)
    monthly = (D("310.00"), D("390.00"), D("500.00"), D("50.00"))
    disability = monthly[3] * 12
    for year in _reported_years(clock):
        added = (monthly[0] * 12, D(0), D(0), monthly[1] * 12, monthly[2] * 12, D(0), D(0))
        made = _return(date(year, 1, 1), date(year, 12, 31))
        fee = _share(held, D("0.0090"))
        moves = [
            PhxPolicyMove(GAINS if made >= 0 else LOSSES, _seven(_grown(held, added, made))),
            # The disability part of the deposits pays its fee and the cover: nothing is left.
            PhxPolicyMove("דמי ניהול שנגבו בשנה זו", _seven((*fee[:5], D("-6.00"), D(0)))),
            PhxPolicyMove(
                "עלות הביטוח למקרה", policy_parts(0, 0, 0, 0, 0, D("6.00") - disability, 0)
            ),
        ]
        pages, held = policies.phoenix_policy_pages(
            moves,
            year=year,
            opening=held,
            monthly=monthly,
            salary=D("9000.00"),
            months=range(1, 13),
        )
        demo.files.append(DemoFile(f"phoenix-policy-{year}.pdf", pdf(pages), "policy"))

    demo.accounts.append(DemoAccount("old-policy", "ביטוח מנהלים ישן"))
    frozen = policy_parts(26400, 0, 18100, 17500, 0, 0, 0)
    for year in _reported_years(clock):
        made = _return(date(year, 1, 1), date(year, 12, 31))
        zero = (D(0),) * len(frozen)
        rows = [
            PolicyMove(GAINS if made >= 0 else LOSSES, _seven(_grown(frozen, zero, made))),
            PolicyMove("דמי ניהול שניגבו בשנה זו*", _seven(_share(frozen, D("0.0110")))),
        ]
        pages, frozen = policies.clal_policy_yearly(
            rows, [], year=year, opening=frozen, track=None, employer=EMPLOYER
        )
        demo.files.append(DemoFile(f"clal-policy-{year}.pdf", pdf(pages), "old-policy"))


def _seven(parts: tuple[D, ...]) -> PolicyParts:
    return policy_parts(*parts)
