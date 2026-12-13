"""What is missing from the figures and cuts an account's history (#39): a security with no price
at all on days the account held it, an exchange rate, a monthly statement. Data lists each with what
would bring the days back; Returns names the same causes among its `problems`. In shekels, the
pages' default: a rate only a dollar view needs is said on that view. Reads the DB only."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.early import early_history
from tik.analytics.flows import AccountData
from tik.analytics.known import checked, has_begun, history_notes, settle, since
from tik.analytics.market import Market, MarketError
from tik.db.enums import PriceSource, PriceUnit
from tik.db.models import Account, Security
from tik.marketdata.prices import PricePoint
from tik.notes import Note
from tik.reconcile.price_gaps import held_days, takes_price_file

log = logging.getLogger(__name__)


class Fix(StrEnum):
    """What would bring the missing days back."""

    PRICE = "price"  # the security's ticker, or a price entered by hand
    PRICE_FILE = "price_file"  # or, for a fund, its price history from Maya
    RATE = "rate"  # a refresh of the exchange rates
    STATEMENT = "statement"  # a monthly statement that shows what is missing


@dataclass(frozen=True)
class Missing:
    account_id: int
    note: Note
    fix: Fix | None  # None: tik can't tell
    # When this security alone cuts the account's history: the day it would start from with a
    # price for it. None also when that day depends on what the price is.
    restores_from: date | None = None


# What each of the figures' notes needs. The others are said elsewhere on Data: a failed check
# with its account, a change that looks like a split among the questions.
FIXES: dict[str, Fix | None] = {
    "history_from": None,
    "no_price": Fix.PRICE,
    "history_from_price": Fix.PRICE,
    "no_rate": Fix.RATE,
    "history_from_rate": Fix.RATE,
    "statement_no_rate": Fix.RATE,
    "statements_gap": Fix.STATEMENT,
    "statement_unpriced": Fix.STATEMENT,
}


def missing_data(session: Session, portfolio_id: int, today: date) -> list[Missing]:
    """What is missing, account by account: what cut its history first, then every other security
    it held with no price."""
    market = Market(session, portfolio_id)
    out: list[Missing] = []
    for account in session.scalars(
        select(Account).where(Account.portfolio_id == portfolio_id).order_by(Account.id)
    ):
        try:
            out += _of_account(session, account, market, today)
        except Exception as e:  # type only: one account failing leaves the others
            log.warning("couldn't list what an account misses (%s)", type(e).__name__)
    return out


def _of_account(session: Session, account: Account, market: Market, today: date) -> list[Missing]:
    loaded = checked(session, account)
    unpriced = {} if loaded is None else _unpriced(loaded, market, today)
    out: list[Missing] = []
    said: set[object] = set()  # each security and each currency once
    for note in _figure_notes(session, account, market, today):
        security_id = note.params.get("security_id")
        if note.code not in FIXES or (note.code == "no_price" and security_id in unpriced):
            continue  # the second is said below, with the days
        about = security_id or note.params.get("currency") or note.code
        if about in said:
            continue
        said.add(about)
        restores = None
        if note.code == "history_from_price" and isinstance(security_id, int):
            cut = date.fromisoformat(str(note.params["date"]))
            restores = _start_with_a_price(session, account, security_id, cut, today)
        out.append(
            Missing(account.id, note, _fix(session, FIXES[note.code], security_id), restores)
        )
    for security_id, (first, last) in unpriced.items():
        if security_id in said:
            continue
        name, security = account.display_name, session.get_one(Security, security_id)
        note = Note(
            "no_price_held",
            f"{name}: {security.name} has no price at all on the days it was held, from "
            f"{first:%d/%m/%Y} to {last:%d/%m/%Y}",
            account=name, security_id=security_id, security_name=security.name, start=first,
            end=last,
        )  # fmt: skip
        out.append(Missing(account.id, note, _fix(session, Fix.PRICE, security_id)))
    if not unpriced:
        return out
    # What the missing prices hide: the figures stop at the first cause they meet, so a missing
    # rate or statement behind it is found as if every security had a price.
    priced = Market(session, account.portfolio_id)
    for security_id, (first, _) in unpriced.items():
        _suppose_priced(priced, security_id, first)
    for note in _figure_notes(session, account, priced, today):
        fix = FIXES.get(note.code)
        about = note.params.get("security_id") or note.params.get("currency") or note.code
        if fix in (Fix.RATE, Fix.STATEMENT) and about not in said:
            said.add(about)
            if note.code == "history_from_rate":
                note = _no_rate_before(priced, note)
            out.append(Missing(account.id, note, fix))
    return out


def _no_rate_before(market: Market, note: Note) -> Note:
    """A missing rate found behind a missing price, with the day the account needs it up to:
    the history doesn't start there while the price is missing (the price's own line says where)."""
    name, currency = note.params["account"], str(note.params["currency"])
    # The history starts the day after the first one that can be valued: there may be a rate then.
    day = date.fromisoformat(str(note.params["date"]))
    try:
        market.rate(currency, day - timedelta(days=1))
        day -= timedelta(days=1)
    except MarketError:
        pass
    return Note(
        "no_rate_before",
        f"{name}: there is also no {currency} exchange rate before {day:%d/%m/%Y}",
        account=name, currency=currency, date=day,
    )  # fmt: skip


def _suppose_priced(market: Market, security_id: int, day: date) -> None:
    """One price of the security, on `day` (worked out on a market made for it)."""
    currency = market.session.get_one(Security, security_id).currency or "ILS"
    market.suppose(
        security_id, PricePoint(day, PriceSource.MANUAL, Decimal(1), PriceUnit.MAJOR, currency)
    )


def _fix(session: Session, fix: Fix | None, security_id: object) -> Fix | None:
    if fix is Fix.PRICE and takes_price_file(session, session.get_one(Security, security_id)):
        return Fix.PRICE_FILE
    return fix


def _figure_notes(session: Session, account: Account, market: Market, today: date) -> list[Note]:
    """What the figures (Returns, and the chart, which need every day) say about the account."""
    found = settle(session, account, market, today, daily=True)
    if isinstance(found, Note):
        return [found]
    notes = history_notes(found)
    if found.reason is not None:
        notes.append(found.reason)
    if has_begun(found, today):
        notes += since(found, market, today, "ILS").unpriced
    return [n if "account" in n.params else n.with_params(account=account.display_name)
            for n in notes]  # fmt: skip


def _start_with_a_price(
    session: Session, account: Account, security_id: int, day: date, today: date
) -> date | None:
    """The day the account's history would start from if the security had one price, on `day`
    (worked out, with a market of its own where it has); None when something else still cuts it, or
    when the day depends on what the price is."""
    market = Market(session, account.portfolio_id)
    _suppose_priced(market, security_id, day)
    found = settle(session, account, market, today, daily=True)
    if isinstance(found, Note) or not found.history or found.known_from is not None:
        return None
    return None if _may_be_split(market, found, security_id) else found.start


def _may_be_split(market: Market, d: AccountData, security_id: int) -> bool:
    """Whether the security's units differ between the last monthly statement that counts and the
    opening. Only its real price can tell whether that looks like a split, and then the statements
    wait for an answer; the supposed price can neither raise that question nor rule it out."""
    if any(q.security_id == security_id for q in early_history(market, d).questions):
        return True
    if d.early is None:
        return False
    last = d.early.parts[-1]
    before, after = last.before.held.get(security_id), last.after.held.get(security_id)
    return before is not None and after is not None and before.quantity != after.quantity


def _unpriced(d: AccountData, market: Market, today: date) -> dict[int, tuple[date, date]]:
    """The securities the account held on a day with no price at all, with the first and the last
    such day, the earliest first. A security priced once is priced from then on (and before: its
    first price is held back), so only its first and last day tell whether there is any."""

    def fails(security_id: int, day: date) -> bool:
        try:
            with market.unrecorded():
                market.quote(security_id, day)
        except MarketError:
            return True
        return False

    out: dict[int, tuple[date, date]] = {}
    for security_id, days in held_days(d, today, needed=True).items():
        if not days:
            continue
        first, last = min(days), max(days)
        if fails(security_id, first) or fails(security_id, last):
            without = [x for x in sorted(days) if fails(security_id, x)]
            out[security_id] = (without[0], without[-1])
    return dict(sorted(out.items(), key=lambda x: (x[1], x[0])))
