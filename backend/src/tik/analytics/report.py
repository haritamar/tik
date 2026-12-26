"""`tik report`: value and money-weighted returns per account and in total; returns by year
and by security, costs and allocation on request."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tik.analytics.allocation import (
    StockShare,
    allocation,
    classify_holdings,
    stock_figures,
    stock_share,
)
from tik.analytics.classification import by_class, fund_balance_accounts
from tik.analytics.costs import (
    FundFeeState,
    LeftOut,
    YearCosts,
    account_costs,
    left_out_entry,
    scope_years,
    unknown_after,
)
from tik.analytics.early import with_early
from tik.analytics.flows import AccountData, AnalyticsError, View, exact_from, scope_flows
from tik.analytics.fund_metadata import FundFacts
from tik.analytics.known import (
    Holding,
    Outdated,
    checked,
    estimated_history,
    fit_homes,
    has_begun,
    history_notes,
    outdated,
    settle,
    since,
    values_rest_on,
    without_history,
)
from tik.analytics.market import (
    CHECKED_MARK,
    HELD_SAID,
    LAST_KNOWN_KINDS,
    LAST_KNOWN_MARK,
    ApproximateKey,
    ApproximateValue,
    Market,
    MarketError,
)
from tik.analytics.periods import PeriodReturn, by_year, held_securities, period_return
from tik.analytics.property_value import Estimate, PropertyEstimate, ValueBasis, property_estimates
from tik.analytics.returns import Return, deflate, on_real_days, real_xirr, when_paid, xirr
from tik.analytics.risk import Moves, Risk, period_risk
from tik.db.enums import PortfolioGroup, PropertyItem, PropertyValueKind
from tik.db.models import Account, Import, Portfolio, Security, Transaction, portfolio_accounts
from tik.importers.manual import CORRECTION_ACTION, HISTORY_ACTION, MANUAL_PREFIX
from tik.importers.phoenix import RESTATED
from tik.ingest.estimates import ESTIMATES
from tik.notes import Note
from tik.reconcile.track_estimate import TrackEstimate
from tik.reconcile.unreported import EMPTY, derived_gaps


@dataclass
class Line:
    name: str
    since: date
    value: Decimal
    nominal: Return
    real: Return | None  # None when CPI doesn't cover the period (`no_real`), or not in shekels
    warnings: list[str] = field(default_factory=list)  # health warnings: assumed values
    notes: list[str] = field(default_factory=list)  # e.g. that it includes manual history
    account_id: int | None = None  # None for a total
    group: PortfolioGroup | None = None  # the account's, or the group total's; None: everything
    valued_to: date | None = None  # valued only to this day, before the report's end
    estimate: TrackEstimate | None = None  # months after the latest report, from its track
    outdated: Outdated | None = None  # an account counted at its last known value
    # The day from which it is exact, when days before it are estimated from statements.
    exact_from: date | None = None
    home: PropertyEstimate | None = None  # a property: what its value rests on
    no_real: Note | None = None  # why there is no real return in shekels


@dataclass
class PortfolioReport:
    end: date
    currency: str
    view: View
    lines: list[Line] = field(default_factory=list)
    total: Line | None = None
    group_totals: list[Line] = field(default_factory=list)  # when accounts span both groups
    problems: list[Note] = field(default_factory=list)
    # Those of the problems that are a move of a counted account, without a value.
    uncounted: list[Note] = field(default_factory=list)
    # Why lines have no real return, each reason once: their values and other returns stand.
    no_real: list[Note] = field(default_factory=list)
    # The accounts that can't be counted in the total (not those that start after the end).
    left_out: list[int] = field(default_factory=list)
    # The accounts in the total, as far as each is known (analytics/known.py).
    settled: list[AccountData] = field(default_factory=list, repr=False)
    # The approximate prices and rates those accounts' values rest on (`known.values_rest_on`).
    rests_on: set[ApproximateKey] = field(default_factory=set, repr=False)
    approximate: set[str] = field(default_factory=set)
    # Each last known price or rate used, and each cost, first price held back or currency being
    # checked that the values rest on (never cut from the report, unlike `approximate`).
    last_known: list[ApproximateValue] = field(default_factory=list)


def _line(
    market: Market,
    name: str,
    scope: list[AccountData],
    end: date,
    currency: str,
    view: View,
) -> Line:
    """The scope's value (each account at its last known one) and its return (each account with a
    history, up to its last valued day, but for a home its owner lives in). Every account has
    begun by `end`. `since` is the return's first day, so such a home sets it only where nothing
    else is in scope."""
    flows = scope_flows([d for d in scope if d.has_returns], market, date.min, end, currency, view,
                        when_paid=True)  # fmt: skip
    value = sum((since(d, market, end, currency).value(end) for d in scope), Decimal(0))
    first = min(
        [f.day for f in flows if f.kind == "opening"]
        + [d.last_day(end) for d in scope if not d.history],
        default=None,
    ) or min(d.start for d in scope)
    paid = when_paid(flows, date.min)
    nominal = on_real_days(xirr(flows), flows, paid)
    real: Return | None = None
    no_real: Note | None = None
    if currency == "ILS" and flows:  # the Israeli CPI deflates shekels, not dollars
        try:
            real_flows = flows if paid == flows else deflate(paid, market, end)
            real = on_real_days(real_xirr(flows, market, end), flows, real_flows)
        except MarketError as e:
            no_real = e.note
    exact = exact_from(scope, date.min, end)
    return Line(name, first, value, nominal, real, exact_from=exact, no_real=no_real)


def manual_history_note(session: Session, account: Account, end: date) -> str | None:
    """What of the account's rows up to `end` were typed in: 'includes manual history (N rows,
    from-to)' and/or 'includes N manual correction(s)'."""
    notes = []
    for prefix, label in ((HISTORY_ACTION, "history"), (CORRECTION_ACTION, "correction")):
        count, first, last = session.execute(
            select(func.count(), func.min(Transaction.value_date), func.max(Transaction.value_date))
            .join(Import, Import.id == Transaction.import_id)
            .where(
                Transaction.account_id == account.id,
                Transaction.value_date <= end,
                Import.parser_version.startswith(MANUAL_PREFIX),
                Transaction.raw_action.startswith(prefix),
            )
        ).one()
        if not count:
            continue
        if label == "history":
            notes.append(
                f"includes manual history ({count} row(s), {first:%d/%m/%Y}-{last:%d/%m/%Y})"
            )
        else:
            notes.append(
                f"includes {count} manual correction(s) ({first:%d/%m/%Y}-{last:%d/%m/%Y})"
            )
    return "; ".join(notes) or None


def estimated_dates_note(session: Session, account: Account, end: date) -> list[Note]:
    """'includes N transfer(s) on an estimated date' when the account's rows up to `end` include
    any (a pension's transfer its report dates only by year; see ingest/estimates.py)."""
    days = [
        t.value_date
        for t in session.scalars(
            select(Transaction).where(
                Transaction.account_id == account.id, Transaction.value_date <= end
            )
        )
        if (t.raw_json or {}).get("date_basis") in ESTIMATES
    ]
    if not days:
        return []
    days.sort()
    listed = ", ".join(f"{d:%d/%m/%Y}" for d in days)
    return [
        Note(
            "estimated_dates_one_day" if days[0] == days[-1] else "estimated_dates",
            f"includes {len(days)} transfer(s) on an estimated date ({listed})",
            count=len(days),
            first=days[0],
            last=days[-1],
        )
    ]


def unreported_note(session: Session, account: Account, end: date) -> list[Note]:
    """'includes an estimated unreported period (DD/MM/YYYY-DD/MM/YYYY)', one note for each gap
    between the account's reports that tik estimated (see reconcile/unreported.py) and that
    starts by `end`."""
    return [
        Note(
            "unreported_period",
            f"includes an estimated unreported period ({g.start:%d/%m/%Y}-{g.end:%d/%m/%Y})",
            start=g.start,
            end=g.end,
        )
        for g in derived_gaps(session, account.id)
        if g.start <= end and g.basis != EMPTY
    ]


def restated_note(session: Session, account: Account, end: date) -> list[Note]:
    """One note for each restated opening up to `end`: a later report started where an earlier
    one didn't end, and tik booked the difference as money in or out (see ingest/staging.py,
    `_restate`)."""
    rows = session.scalars(
        select(Transaction).where(
            Transaction.account_id == account.id,
            Transaction.raw_action == RESTATED,
            Transaction.value_date <= end,
        )
    ).all()
    return [
        Note(
            "fund_restated",
            "the fund restated its balance: booked as money in or out, not as return, on "
            f"{t.value_date:%d/%m/%Y} (₪{abs(t.amount_ccy):,.0f} "
            f"{'out' if t.amount_ccy < 0 else 'in'})",
            date=t.value_date,
            amount=abs(t.amount_ccy),
            direction="out" if t.amount_ccy < 0 else "in",
        )
        for t in sorted(rows, key=lambda t: t.value_date)
    ]


def portfolio_report(
    session: Session,
    market: Market,
    portfolio: Portfolio,
    end: date,
    currency: str,
    view: View,
    group: PortfolioGroup | None = None,
) -> PortfolioReport:
    """A line per account and a total; per portfolio group too when the accounts span both
    (investments and retirement have different horizons). `group` keeps only one group."""
    report = PortfolioReport(end, currency, view)
    accounts = [
        a
        for a in session.scalars(portfolio_accounts(portfolio.id))
        if group is None or a.group is group
    ]
    complete = report.settled
    old: set[int] = set()  # accounts counted at an outdated value
    partly: set[int] = set()  # accounts counted without a report that doesn't fit
    warned: set[int] = set()
    manual: dict[int, set[str]] = {}  # which kinds of manual rows each account includes
    earlier: set[int] = set()  # accounts valued only up to a day before `end`
    estimated: set[int] = set()  # accounts with transfers on an estimated date
    unreported: set[int] = set()  # accounts with an estimated unreported period
    track_estimated: set[int] = set()  # accounts with months estimated from their track
    for account in accounts:
        found = settle(session, account, market, end, currency, view)
        if isinstance(found, Note):  # it never had a value
            report.problems.append(found)
            report.left_out.append(account.id)
            continue
        if not has_begun(found, end):
            report.problems.append(
                Note(
                    "starts_after_end",
                    f"{account.display_name}: starts after the end date",
                    account=account.display_name,
                )
            )
            continue
        line = _line(market, account.display_name, [found], end, currency, view)
        line.account_id = account.id
        line.group = account.group
        line.home = next(iter(property_estimates([found], end)), None)
        health = found.health
        line.warnings = [m.text for m in health.messages]
        stale = outdated(found, market, end, currency)
        if health.estimate is not None and health.estimate.start <= end:
            est = health.estimate
            until = min(end, est.to)
            said = (
                f"estimated from {est.start:%d/%m/%Y} to {until:%m/%Y} from its track's "
                "monthly returns (after its latest report)"
            )
            if est.to < end:
                said += ": its returns end there"
                line.valued_to = est.to
            line.notes.append(said)
            line.estimate = est
            track_estimated.add(account.id)
        elif stale is None and health.valued_to is not None and health.valued_to < end:
            line.notes.append(
                f"valued as of {health.valued_to:%d/%m/%Y}, its latest report: its returns "
                "end there"
            )
            earlier.add(account.id)
            line.valued_to = health.valued_to
        if stale is not None:
            line.outdated = stale
            if stale.without_report:
                said = "counted without a holdings report that doesn't fit its other data"
            else:
                said = f"outdated, as of {stale.as_of:%d/%m/%Y}"
                line.valued_to = stale.as_of if stale.as_of < end else None
            line.notes.append(f"{said}: {stale.reason}")
            (partly if stale.without_report else old).add(account.id)
        if line.warnings:
            warned.add(account.id)
        if notes := estimated_dates_note(session, account, end):
            line.notes.extend(notes)
            estimated.add(account.id)
        if notes := unreported_note(session, account, end):
            line.notes.extend(notes)
            unreported.add(account.id)
        line.notes.extend(restated_note(session, account, end))
        if note := manual_history_note(session, account, end):
            line.notes.append(note)
            manual[account.id] = {k for k in ("history", "correction") if k in note}
        if said_history := estimated_history(found, end):
            line.notes.append(said_history)
        line.notes.extend(history_notes(found))
        if found.estimated_note is not None:  # its figures still show, said more strongly
            line.notes.append(found.estimated_note)
        unpriced = since(found, market, end, currency).unpriced
        report.problems += unpriced
        report.uncounted += unpriced
        report.lines.append(line)
        complete.append(found)

    def total(name: str, scope: list[AccountData], g: PortfolioGroup | None) -> Line:
        ids = {d.account.id for d in scope}
        missing = [a.display_name for a in accounts
                   if a.id in report.left_out and (g is None or a.group is g)]  # fmt: skip
        if missing:
            name += f" (without {', '.join(missing)})"
        if ids & old:
            name += ", some accounts outdated"
        if ids & partly:
            name += ", a report that doesn't fit left out"
        if ids & warned:
            name += ", with assumed values"
        if ids & earlier:
            name += ", some accounts as of their latest report"
        if ids & estimated:
            name += ", some transfer dates estimated"
        if ids & unreported:
            name += ", an unreported period estimated"
        if any(d.home is not None for d in scope):
            name += ", property values estimated"
        if any(d.home is not None and d.home.lived_in for d in scope):
            name += ", the return without the home lived in"
        if ids & track_estimated:
            name += ", some pension values estimated from their track"
        if exact := exact_from(scope, date.min, end):
            name += f", history before {exact:%d/%m/%Y} partly estimated from statements"
        kinds = set().union(*(manual.get(i, set()) for i in ids))
        if kinds:
            labels = {"history": "manual history", "correction": "manual corrections"}
            name += ", includes " + " and ".join(labels[k] for k in sorted(kinds, reverse=True))
        return _line(market, name, scope, end, currency, view)

    if complete:
        groups = sorted({a.group for a in accounts})
        if len(groups) > 1:
            for g in groups:
                scope = [d for d in complete if d.account.group is g]
                if scope:
                    line = total(f"{_group_name(g)} total", scope, g)
                    line.group = g
                    report.group_totals.append(line)
        name = f"{_group_name(group)} total" if group else "Total"
        report.total = total(name, complete, None)
        report.total.group = group
    for line in [*report.lines, *report.group_totals, *([report.total] if report.total else [])]:
        if line.no_real is not None and line.no_real not in report.no_real:
            report.no_real.append(line.no_real)
    report.approximate = set(market.approximate)
    report.rests_on = values_rest_on(complete, market, end, currency)
    report.last_known = last_known_values(market, report)
    return report


def _group_name(group: PortfolioGroup) -> str:
    return group.value.replace("_", " ").capitalize()


BASIS_SAID = {
    ValueBasis.ENTERED: "as entered",
    ValueBasis.DISTRICT_INDEX: "estimated from the district index",
    ValueBasis.NATIONAL_INDEX: "estimated from the national index",
    ValueBasis.AREA_INDEX: "estimated from the area's index",
    ValueBasis.AWAITING_INDEX: "held flat until its index is fetched",
    ValueBasis.FLAT: "held flat, as no index covers it",
}
KIND_SAID = {
    PropertyValueKind.PURCHASE: "the purchase price",
    PropertyValueKind.KNOWN_VALUE: "a known value",
    PropertyValueKind.APPRAISAL: "an appraisal",
    PropertyValueKind.COMPARABLE_SALES: "sales",
    PropertyValueKind.TAX_ASSESSMENT: "a tax assessment",
}


def mortgage_lines(p: PropertyEstimate) -> list[str]:
    """What is owed on a property, and what of it isn't known, as the CLI says it."""
    seller = []
    if p.to_seller:
        seller = [f"{p.to_seller:,.0f} {p.currency} of the price still to pay the seller"]
    if p.loan_gap is not None:
        seller.append(f"the mortgage's statement lent {p.loan_gap:,.0f} {p.currency} more for the "
                      "purchase than the payments marked as paid by it say (less, below 0): "
                      "check them")  # fmt: skip
    if p.before_mortgage:
        return ["before mortgage: no statement of its mortgage is in, so its value and returns are "
                "as if it had none", *seller]  # fmt: skip
    if p.mortgage is None:
        return seller
    if p.owed is None:
        return ["what was owed on its mortgage then isn't known, so it counts from "
                f"{p.mortgage.known_from:%d/%m/%Y}"]  # fmt: skip
    loan = p.owed - p.to_seller
    out = [f"{loan:,.0f} {p.currency} owed on its mortgage (its last statement is of "
           f"{p.mortgage.as_of:%d/%m/%Y}): {p.estimate.value - p.owed:,.0f} {p.currency} of it is "
           "the owner's", *seller]  # fmt: skip
    if p.mortgage.missing:
        years = ", ".join(map(str, p.mortgage.missing))
        out.append(f"no mortgage statement of {years}: its returns start after")
    return out


def property_line(e: Estimate, currency: str) -> str:
    """What a property's value rests on, as the CLI says it."""
    said = BASIS_SAID[e.basis]
    if e.index_day is not None:
        said += f" of {e.index_day:%m/%Y}"
    day = f"{e.checked.day:%m/%Y}" if e.checked.month_only else f"{e.checked.day:%d/%m/%Y}"
    return (f"{said}, last checked against {KIND_SAID[e.checked.kind]} of {day}; "
            f"between {e.low:,.0f} and {e.high:,.0f} {currency}")  # fmt: skip


MAX_LISTED = 10  # approximate values named in the report


def last_known_values(market: Market, report: PortfolioReport) -> list[ApproximateValue]:
    """The last known prices and rates the numbers rest on, one per security or currency and
    day they are from; and the costs and first prices held back (old#444) and the securities whose
    currency is being checked (old#335) that the values rest on: those used on the report's end,
    or by the value of an account valued only to an earlier day. One used only elsewhere in the
    history stays with the other approximate values."""
    return [
        v
        for v in market.approximate_values(report.end, report.rests_on)
        if v.kind in LAST_KNOWN_KINDS
        or ((v.kind in HELD_SAID or v.kind == "currency_checked") and v.in_value)
    ]


def _last_known_line(v: ApproximateValue) -> str:
    if v.kind == "currency_checked":
        return f"value of {v.name} is uncertain: its currency is being checked"
    assert v.as_of is not None
    if v.kind in HELD_SAID:
        return f"price of {v.name}: {HELD_SAID[v.kind]} {v.as_of:%d/%m/%Y}"
    what = f"price of {v.name}" if v.what == "price" else f"{v.name} exchange rate"
    return f"last known {what}: from {v.as_of:%d/%m/%Y}"


def _is_day_of(label: str, v: ApproximateValue) -> bool:
    """Whether a day-by-day label (`Market.approximate`) is one of the days of this held price or
    checked currency."""
    if v.kind == "currency_checked":
        mark = CHECKED_MARK
    elif v.kind in HELD_SAID:
        mark = f"({HELD_SAID[v.kind]} {v.as_of:%d/%m/%Y})"
    else:
        return False
    return label.startswith(f"price of {v.name} on ") and label.endswith(f" {mark}")


def _rate(r: Return | None) -> str:
    if r is None or r.rate is None:
        return "n/a"
    return f"{r.rate:.2%}" + ("" if r.annualized else f" ({r.days}d, cumulative)")


def format_report(report: PortfolioReport) -> list[str]:
    out = [f"As of {report.end:%d/%m/%Y}, in {report.currency}, {report.view.value} view"]
    rows = [*report.lines, *report.group_totals, *([report.total] if report.total else [])]
    real_note = "" if report.currency == "ILS" else " (shekels only)"
    for line in rows:
        out.append(f"{line.name}: since {line.since:%d/%m/%Y}, value {line.value:,.2f}, "
                   f"XIRR {_rate(line.nominal)}, real {_rate(line.real)}{real_note}")  # fmt: skip
        out.extend(f"  warning: {w}" for w in line.warnings)
        out.extend(f"  note: {n}" for n in line.notes)
        if (home := line.home) is not None:
            out.append(f"  note: {property_line(home.estimate, home.currency)}")
            out.extend(f"  note: {said}" for said in mortgage_lines(home))
            if not home.has_purchase:
                out.append("  note: no purchase history: its return starts at its first value")
            if home.lived_in:
                out.append("  note: lived in: counted in the value, not in the returns")
    for problem in report.problems:
        counted = problem in report.uncounted  # the account is in the total, one of its moves isn't
        out.append(f"{'a move that is not counted:' if counted else 'skipped'} {problem}")
    out.extend(f"no real return: {why}" for why in report.no_real)
    out.extend(_last_known_line(v) for v in report.last_known)
    other = {
        a
        for a in report.approximate
        if LAST_KNOWN_MARK not in a and not any(_is_day_of(a, v) for v in report.last_known)
    }
    if other:
        out.append(f"approximate values used: {len(other)} (a nearby trade price, "
                   "the same fund listed abroad or an earlier rate, where no market value was "
                   "stored)")  # fmt: skip
        listed = sorted(other)
        out.extend(f"  {item}" for item in listed[:MAX_LISTED])
        if len(listed) > MAX_LISTED:
            out.append(f"  ... and {len(listed) - MAX_LISTED} more")
    return out


def checked_accounts(
    session: Session, portfolio: Portfolio, group: PortfolioGroup | None = None
) -> tuple[list[AccountData], list[Account]]:
    """The portfolio's accounts with the latest data that passes their checks, and those with
    none: what is computed row by row (costs, returns by security) uses the first."""
    loaded: list[AccountData] = []
    others: list[Account] = []
    for account in session.scalars(portfolio_accounts(portfolio.id)):
        if group is not None and account.group is not group:
            continue
        found = checked(session, account)
        if found is None:
            others.append(account)
        else:
            loaded.append(found)
    return loaded, others


def _period(name: str, r: PeriodReturn, real: bool) -> str:
    label = f"{r.start:%d/%m/%Y}-{r.end:%d/%m/%Y}" + (" (partial)" if r.partial else "")
    line = f"{name} {label}: MWR {_rate(r.mwr)}, TWR {_rate(r.twr)}"
    if real:
        line += f", real MWR {_rate(r.real_mwr)}, real TWR {_rate(r.real_twr)}"
    if r.inflation is not None:
        line += f", inflation {r.inflation:.2%}"
    if r.exact_from is not None:
        line += (f", estimated from statements before {r.exact_from:%d/%m/%Y} (without dividends "
                 "and interest, so a little too low)")  # fmt: skip
    return line


def settled_daily(report: PortfolioReport, market: Market) -> list[AccountData]:
    """The report's accounts with a history that can be valued on every day of it, as a year's
    ends need (the report itself needs only its start and end)."""
    found = [settle(market.session, d.account, market, report.end, report.currency, report.view,
                    daily=True) for d in report.settled]  # fmt: skip
    return [d for d in found if isinstance(d, AccountData)]


def returns_by_year(
    loaded: list[AccountData], market: Market, end: date, currency: str, view: View
) -> list[str]:
    """Each account's returns and the total's, up to each account's last valued day. One known
    only by its value has none."""
    out = [f"skipped {without_history(d)}" for d in loaded if not d.history]
    out += [f"note: {d.account.display_name} is lived in, so it has no return"
            for d in loaded if d.history and not d.has_returns]  # fmt: skip
    loaded = [d for d in loaded if d.has_returns]
    out += [f"note: {note}" for d in loaded for note in history_notes(d)]
    groups = [(d.account.display_name, [d]) for d in loaded]
    if len(loaded) > 1:
        groups.append(("Total", loaded))
    for name, group in groups:
        mark = market.mark()
        try:
            out.extend(_period(f"{name} {r.start.year}", r, currency == "ILS")
                       for r in by_year(group, market, end, currency, view))  # fmt: skip
        except (MarketError, AnalyticsError) as e:
            market.forget_since(mark)
            out.append(f"skipped {name}: {e}")
    return out


def _moves(m: Moves) -> str:
    fall = m.fall
    when = ""
    if fall.peak is not None and fall.trough is not None:
        same = (fall.peak.year, fall.peak.month) == (fall.trough.year, fall.trough.month)
        form = "%d/%m/%Y" if same else "%m/%Y"
        when = f" ({fall.peak:{form}} to {fall.trough:{form}})"
    return f"volatility {m.volatility:.2%} a year, worst fall {fall.rate:.2%}{when}"


def risk_text(risk: Risk) -> str:
    """The three risk figures, or why there are none."""
    if risk.nominal is None:
        return f"none: {risk.why}"
    out = _moves(risk.nominal)
    out += ", Sharpe " + (
        f"none: {risk.no_sharpe}" if risk.sharpe is None else f"{risk.sharpe:.2f}"
    )
    if risk.real is not None:
        out += f"; real: {_moves(risk.real)}"
    elif risk.no_real is not None:
        out += f"; real: none: {risk.no_real}"
    return f"{out} (over {risk.months} whole months)"


def _behind_lines(risk: Risk, behind: set[ApproximateKey]) -> list[str]:
    """The line that follows risk figures resting on approximate values; none without figures."""
    if risk.nominal is None or not behind:
        return []
    return [f"  note: kinds of approximate values behind it: {len(behind)}"]


def risk_lines(report: PortfolioReport, loaded: list[AccountData], market: Market) -> list[str]:
    """The risk figures of each account, of each group where the report has group totals, and of
    the total: the same as the Returns page's. `loaded`: the accounts from `settled_daily`.

    Every month end is valued for these, so what they rest on is counted apart: it would bury
    what the report's values rest on."""
    loaded = [d for d in loaded if d.has_returns]
    scopes = [(d.account.display_name, [d]) for d in loaded]
    for g in (line.group for line in report.group_totals if line.group is not None):
        scopes.append((f"{_group_name(g)} total", [d for d in loaded if d.account.group is g]))
    if len(loaded) > 1:
        scopes.append(("Total", loaded))
    out = []
    for name, scope in scopes:
        with market.recorded_apart() as behind:
            risk = period_risk(scope, market, date.min, report.end, report.currency, report.view)
        if risk is None:
            continue
        out.append(f"{name}: {risk_text(risk)}")
        out += _behind_lines(risk, behind)
        if risk.left_out and risk.nominal is not None:
            names = {d.account.id: d.account.display_name for d in scope}
            out += [f"  note: without {names[i]}: {why}" for i, why in risk.left_out]
    return ["Risk, from monthly time-weighted returns:", *out] if out else []


def returns_by_security(
    session: Session,
    loaded: list[AccountData],
    market: Market,
    end: date,
    currency: str,
    view: View,
) -> list[str]:
    out = ["Per security, across the accounts, before account fees:"]
    loaded = [with_early(market, d, currency) for d in loaded]
    out += [f"note: {d.early_note}" for d in loaded if d.early_note is not None]
    for security_id in held_securities(session, loaded, date.min, end):
        security = session.get(Security, security_id)
        name = security.name if security else str(security_id)
        mark = market.mark()
        try:
            found = period_return(loaded, market, date.min, end, currency, view, security_id)
        except (MarketError, AnalyticsError) as e:
            market.forget_since(mark)
            out.append(f"skipped {name}: {e}")
            continue
        if found is not None:
            out.append(_period(name, found, currency == "ILS"))
            with market.recorded_apart() as behind:  # counted apart, as in `risk_lines`
                risk = period_risk(loaded, market, date.min, end, currency, view, security_id)
            if risk is not None:
                out.append(f"  risk: {risk_text(risk)}")
                out += _behind_lines(risk, behind)
    return out


def costs_lines(
    loaded: list[AccountData],
    market: Market,
    end: date,
    currency: str,
    others: list[Account] | None = None,
) -> list[str]:
    """Costs per account and year, and the whole scope's per year: the same figures as the
    Costs page (paid costs plus the estimated fund fees, a minimum marked "at least"). `others`
    are the accounts in scope left out for incomplete data: they are in no total. An account known
    only to an earlier day is named in the periods after it."""
    out = [f"Costs in {currency} (the share isn't annualized for a partial year; fund fees are "
           f"estimated, inside the funds' prices):"]  # fmt: skip
    loaded, without = fit_homes(loaded, market, end, currency)
    out += [f"skipped {note}" for _, note in without]
    others = [*(others or []), *(account for account, _ in without)]
    facts = FundFacts(market.session, market.portfolio_id)
    kept: list[AccountData] = []
    left: list[LeftOut] = [
        e
        for a in others
        if (e := left_out_entry(market.session, AccountData.load(market.session, a), end))
    ]
    names = {a.id: a.display_name for a in others}
    for d in loaded:  # known only to an earlier day: its costs since are missing
        if (entry := unknown_after(market.session, d, end)) is not None:
            left.append(entry)
            names[d.account.id] = d.account.display_name
    for d in loaded:
        mark = market.mark()
        try:
            years = account_costs(d, market, end, currency, facts)
        except (MarketError, AnalyticsError) as e:
            market.forget_since(mark)
            out.append(f"skipped {d.account.display_name}: {e}")
            if (entry := left_out_entry(market.session, d, end)) is not None:
                left.append(entry)
            names[d.account.id] = d.account.display_name
            continue
        kept.append(d)
        out += [_costs_line(f"{d.account.display_name} {y.year}", y, market, names)
                for y in years]  # fmt: skip
    if len(kept) > 1 or (kept and left):
        out += [_costs_line(f"All accounts {y.year}", y, market, names)
                for y in scope_years(kept, market, end, currency, facts, left)]  # fmt: skip
    return out


def _costs_line(label: str, y: YearCosts, market: Market, names: dict[int, str]) -> str:
    least = "at least " if y.minimum else ""
    if y.fund_fees_state is FundFeeState.UNKNOWN:
        fees = "fund fees unknown (held, but none of it could be counted)"
    else:
        fees = f"fund fees (estimated) {y.fund_fees:,.2f}"
    items = ", ".join(f"{item.value.replace('_', ' ')} {y.property_items[item]:,.2f}"
                      for item in PropertyItem if item in y.property_items)  # fmt: skip
    home = f"property costs {y.property_costs:,.2f} ({items}) + " if items else ""
    if y.mortgage_interest or y.mortgage_fees:
        home += (f"mortgage interest {y.mortgage_interest:,.2f} + mortgage fees "
                 f"{y.mortgage_fees:,.2f} + ")  # fmt: skip
    line = (f"{label}: total {least}{y.total:,.2f} = trading {y.trading:,.2f} + account fees "
            f"{y.account_fees:,.2f} + crypto {y.crypto:,.2f} + {home}{fees}")  # fmt: skip
    if y.share is not None:
        line += f"; {least}{y.share:.2%} of the average value"

    def named(ids: frozenset[int]) -> str:
        return ", ".join(sorted(
            s.name if (s := market.session.get(Security, i)) else str(i) for i in ids))  # fmt: skip

    if y.left_out:
        line += "; costs missing (all or in part) for " + ", ".join(
            sorted(names.get(i, str(i)) for i in y.left_out))  # fmt: skip
    if y.fund_fees_missing:
        line += f"; no fee figure for {named(y.fund_fees_missing)}"
    if y.fund_fees_unvalued:
        line += f"; days that couldn't be valued left out for {named(y.fund_fees_unvalued)}"
    return line


def allocation_lines(
    session: Session, loaded: list[AccountData], market: Market, end: date, currency: str
) -> list[str]:
    mark = market.mark()
    try:
        found = allocation(loaded, market, end, currency)
    except (MarketError, AnalyticsError) as e:
        market.forget_since(mark)
        return [f"skipped allocation: {e}"]
    names = {d.account.id: d.account.display_name for d in loaded}

    def security_name(h: Holding) -> str:
        if h.property_country is not None:
            return names[h.account_id]
        if h.security_id is None:
            return f"cash {h.currency}"
        security = session.get(Security, h.security_id)
        return security.name if security else str(h.security_id)

    balances = fund_balance_accounts(session, [d.account for d in loaded])
    tracks = {d.account.id: d.account.pension_track_id for d in loaded}
    facts = FundFacts(session, market.portfolio_id)
    figures = stock_figures(found, session, balances, facts, tracks=tracks)
    pairs = list(zip(found.holdings, figures, strict=True))
    out = [f"Allocation on {end:%d/%m/%Y}, total {found.total:,.2f} {currency}"]
    out.append(_stocks_line("Stocks", stock_share(pairs)))
    for d in loaded:
        if has_begun(d, end):
            part = stock_share([p for p in pairs if p[0].account_id == d.account.id])
            out.append(_stocks_line(f"  {d.account.display_name}", part))
    estimated = sum(1 for _, f in pairs if f is not None and f.estimated)
    if estimated:
        out.append(f"  ({estimated} holding(s) use an estimated stock share: a TASE band, a "
                   "classification or a kind default)")  # fmt: skip
    institutions = {d.account.id: d.account.institution for d in loaded}
    held = [
        c
        for c in classify_holdings(found, session, balances, institutions, facts, tracks=tracks)
        if c is not None
    ]
    classes = by_class(held)
    if classes:
        out.append("By asset class:")
        for c in classes:
            share = "" if c.share is None else f" ({c.share:.1%})"
            out.append(f"  {c.key.replace('_', ' ')}: {c.value:,.2f}{share}")
    for title, key in (("account", lambda h: names[h.account_id]),
                       ("currency", lambda h: h.currency),
                       ("security", security_name)):  # fmt: skip
        out.append(f"By {title}:")
        for k, value in found.by(key).items():
            weight = found.weight(value)
            out.append(f"  {k}: {value:,.2f}" + ("" if weight is None else f" ({weight:.1%})"))
    return out


def _stocks_line(label: str, part: StockShare) -> str:
    if part.share is None or part.coverage is None:
        return f"{label}: stock share unknown (no holding has a figure)"
    return f"{label}: {part.share:.0%} stocks, covering {part.coverage:.0%} of the exposure"
