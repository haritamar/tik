"""`tik health --portfolio NAME`: per-account status, coverage, start date and what's missing."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date

from sqlalchemy import select

from tik.access import find_portfolio, local_user
from tik.config import Settings
from tik.db.models import Account, Security
from tik.db.session import open_database
from tik.marketdata.maya import history_range, maya_history_url
from tik.reconcile.followups import (
    arrival_question,
    cash_pair_question,
    quiet_question,
    unmatched_question,
)
from tik.reconcile.freshness import Freshness, account_freshness, local_today
from tik.reconcile.health import AccountHealth, portfolio_health
from tik.reconcile.price_gaps import price_gaps
from tik.reconcile.quiet import suggest_quiet
from tik.reconcile.raw_audit import raw_audit
from tik.reconcile.transfers import transfer_questions

Out = Callable[[str], None]
MARK = {"ok": "OK", "warning": "WARNING", "fail": "FAIL"}


def _date(d: object) -> str:
    return "-" if d is None else f"{d:%d/%m/%Y}"


CADENCE = {
    "monthly": "monthly",
    "quarterly": "quarterly",
    "yearly": "yearly",
    "on_fetch": "on fetch",
}


def freshness_line(health: AccountHealth, f: Freshness) -> str:
    """E.g. "expected report: monthly (detected); data as of 30/09/2026, was due by 10/11/2026"."""
    source = "detected" if health.account.report_cadence is None else "set"
    line = f"  expected report: {CADENCE[f.cadence.value]} ({source}); "
    if f.data_as_of is None:
        return line + "no data yet"
    if f.closed:
        return line + f"data as of {_date(f.data_as_of)}, closed: no report is expected"
    when = "was due by" if f.stale else "next due by"
    return line + f"data as of {_date(f.data_as_of)}, {when} {_date(f.due_by)}"


def describe(
    health: AccountHealth, label: Callable[[int], str], today: date | None = None
) -> list[str]:
    a, cov = health.account, health.coverage
    lines = [f"[{a.id}] {a.display_name} ({a.institution.value}, {a.account_kind.value})  "
             f"{MARK[health.status]}"]  # fmt: skip
    if cov.segments:
        spans = ", ".join(f"{_date(s.start)}-{_date(s.end)}" for s in cov.segments)
        lines.append(f"  transactions cover: {spans}")
    lines.append(f"  start date (T): {_date(cov.start)}   holdings date: {_date(health.anchor)}")
    lines.append(freshness_line(health, account_freshness(health, today or local_today())))
    if health.estimate is not None:
        e = health.estimate
        lines.append(
            f"  estimated from {_date(e.start)} to {e.to:%m/%Y} from track {e.track_id}"
            + (f" ({e.track_name})" if e.track_name else "")
        )
    if health.opening is not None:
        cash = ", ".join(f"{c} {v}" for c, v in sorted(health.opening.cash.items())) or "-"
        positions = ", ".join(
            f"{label(s)}: {q}" for s, q in sorted(health.opening.quantities.items())
        )
        lines.append(f"  opening positions: {positions or 'none'}")
        lines.append(f"  opening cash: {cash}")
    for m in health.messages:
        lines.append(f"  {'!' if m.level == 'fail' else '~'} {m.text}")
    return lines


def run(portfolio_name: str, settings: Settings, out: Out) -> int:
    """Print every account's health; return 1 if any account fails."""
    db = open_database(settings)
    try:
        with db.sessions() as session:
            portfolio = find_portfolio(session, local_user(session), portfolio_name)
            if portfolio is None:
                out(f"no portfolio named {portfolio_name!r}")
                return 1

            def label(security_id: int) -> str:
                s = session.get(Security, security_id)
                return (s.tase_number or s.symbol or str(security_id)) if s else str(security_id)

            lost = raw_audit(session, settings, portfolio.id)
            if lost:
                out(f"files missing from the raw store: {len(lost)}")
                for m in lost:
                    out(f"  import {m.import_id}: {m.institution}, {m.file_name} "
                        f"(imported {_date(m.imported_on)})")  # fmt: skip
            results = portfolio_health(session, portfolio.id)
            if not results:
                out("no accounts yet: import some reports first")
            for h in results:
                out("\n".join(describe(h, label)))
            for q in suggest_quiet(session, settings, portfolio.id):
                out(f"\nto confirm: {quiet_question(session, q)}")
                out(f"  if so: tik quiet --portfolio {portfolio_name} --confirm {q.account_id}")
            found = transfer_questions(session, portfolio.id)
            arrivals = found.arrivals
            for t in arrivals:
                if t.account_id == t.accounts[0]:  # once per transfer
                    out(f"\nto confirm: {arrival_question(session, t)}")
                which = "so" if len(t.accounts) == 1 else f"account {t.account_id}"
                out(f"  if {which}: tik transfers --portfolio {portfolio_name} --arrival "
                    f"{t.out_id} {t.account_id}")  # fmt: skip
            for c in found.cash_pairs:
                out(f"\nto confirm: {cash_pair_question(session, c)}")
                out(
                    f"  if so: tik transfers --portfolio {portfolio_name} --confirm "
                    f"{c.out_id} {c.in_id}"
                )
                out(f"  if not: tik transfers --portfolio {portfolio_name} --outcome {c.out_id} "
                    f"not_a_transfer --deposit {c.in_id}")  # fmt: skip
            for u in found.unmatched:
                out(f"\nto answer: {unmatched_question(session, u)}")
                out(f"  tik transfers --portfolio {portfolio_name} --outcome {u.out_id} "
                    "sold|given|elsewhere")  # fmt: skip
            accounts = list(
                session.scalars(select(Account).where(Account.portfolio_id == portfolio.id))
            )
            today = local_today()
            for g in price_gaps(session, portfolio.id, accounts, today):
                start, end = history_range(g.first, g.last, today)
                said = (f"has no price on {g.missing} day(s) it was held "
                        f"({g.missing_first:%m/%Y}-{g.missing_last:%m/%Y})"
                        if g.missing_first and g.missing_last else
                        f"is priced between known prices on {g.days} day(s) it was held "
                        f"({g.first:%m/%Y}-{g.last:%m/%Y})")  # fmt: skip
                out(f"\nto improve: {g.name} ({g.tase_number}) {said}; download its price "
                    f"history from {maya_history_url(g.tase_number, start, end)}")  # fmt: skip
                if g.money_market:
                    out("  a money-market fund: the effect of the estimates is small, "
                        "so this isn't urgent")  # fmt: skip
                out("  then: tik import FILE")
            return 1 if any(h.status == "fail" for h in results) else 0
    finally:
        db.close()
