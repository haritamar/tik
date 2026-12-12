"""What is missing from the figures and cuts an account's history (#39): a security with no price
at all on days the account held it, an exchange rate, a monthly statement. Data lists each with what
would bring the days back; Returns names the same causes among its `problems`. Reads the DB only."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.flows import DAY, AccountData
from tik.analytics.known import checked, has_begun, history_notes, settle, since
from tik.analytics.market import Market, MarketError
from tik.db.models import Account, Security
from tik.notes import Note
from tik.reconcile.price_gaps import held_days, takes_price_file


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
    # When the account's history counts from a later day because of this security alone: the day
    # it would start from with a price for it.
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
        out += _of_account(session, account, market, today)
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
        if (
            note.code == "history_from_price"
            and loaded is not None
            and set(unpriced) == {about}
            and _rates_known(loaded, market)
        ):
            restores = loaded.start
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
    return out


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


def _rates_known(d: AccountData, market: Market) -> bool:
    """Whether every currency the account ever had has a rate the day before its start (once there
    is one, the last is kept), so that no rate would cut its history after the prices are in."""
    opening = d.health.opening
    assert opening is not None
    ids = {t.security_id for t in d.transactions} | set(opening.quantities)
    currencies = {t.currency for t in d.transactions} | set(opening.cash)
    for security_id in ids - {None}:
        currencies.add(market.session.get_one(Security, security_id).currency or "ILS")
    try:
        with market.unrecorded():
            for currency in currencies:
                market.rate(currency, d.start - DAY)
    except MarketError:
        return False
    return True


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
    for security_id, days in held_days(d, today).items():
        if not days:
            continue
        first, last = min(days), max(days)
        if fails(security_id, first) or fails(security_id, last):
            without = [x for x in sorted(days) if fails(security_id, x)]
            out[security_id] = (without[0], without[-1])
    return dict(sorted(out.items(), key=lambda x: (x[1], x[0])))
