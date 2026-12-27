"""Building the demo portfolio: the generated files through the real import pipeline.

A build makes a new portfolio beside the demo people see, hidden until it is complete
(`Portfolio.hidden_since`), then puts it in the old one's place in one short transaction and
deletes the old one. Whatever stops a build leaves the old demo as it was. Nothing of any other
portfolio is read or changed. See docs/plan/20-demo-portfolio.md.
"""

from __future__ import annotations

import fcntl
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import Connection, delete, event, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from tik import proposals
from tik.analytics.comparable_sales import Sale
from tik.api.figures_cache import uncached
from tik.api.routes.tags import create_tag, set_security_tags
from tik.api.schemas import TagIn, TagsIn
from tik.config import Settings
from tik.db.enums import (
    AddressCheck,
    CostKind,
    Occupancy,
    PaidBy,
    PriceSource,
    PropertyValueKind,
    SecurityKind,
)
from tik.db.models import (
    Account,
    FundFee,
    FxRate,
    Import,
    Portfolio,
    Price,
    Property,
    Proposal,
    Security,
    SecuritySplit,
)
from tik.demo import standins
from tik.demo.catalog import BOND, FUND, HOLDINGS, INVENTED, Holding
from tik.demo.delete import delete_portfolio, note_raw_file
from tik.demo.generate import generate
from tik.demo.homes import BORROWED, FLAT, FLAT_PARCEL, HOME, bills, flat_since, home_since
from tik.demo.ledger import Demo, DemoFile, add_months, first_month
from tik.importers.base import ReportFile
from tik.ingest.claims import others_hold
from tik.ingest.raw_store import sha256_hex
from tik.ingest.staging import ImportService
from tik.marketdata import price_files
from tik.marketdata.fx import FxError, FxTable
from tik.marketdata.price_files import raw_key
from tik.marketdata.prices import (
    PricePoint,
    PriceTable,
)
from tik.marketdata.splits import split_factor
from tik.properties import (
    Value,
    add_property,
    compare_sales,
    index_of,
    save_sales,
    set_costs,
    set_payments,
    set_value,
)
from tik.reconcile.closed import answer_closed
from tik.reconcile.freshness import data_as_of
from tik.reconcile.health import account_health
from tik.reconcile.quiet import confirm_quiet, suggest_quiet
from tik.reconcile.transfers import (
    confirm_arrival,
    confirm_pair,
    suggest_arrivals,
    suggest_cash_pairs,
)
from tik.reconcile.typed_rows import Cost, Payment

NAME = "Demo"
LOCK_KEY = 0x74696B64  # "tikd": the Postgres advisory lock of the one build at work
LOCK_FILE = ".demo-build.lock"  # the same on SQLite, in the data directory


class DemoError(RuntimeError):
    """The generated files didn't import as they should: a bug, never something to work around."""


class DemoBusyError(RuntimeError):
    """Another build is at work."""


class DemoLockLostError(RuntimeError):
    """The database closed the connection that keeps other builds out, before the new demo was in
    place."""

    def __init__(self) -> None:
        super().__init__(
            "the database closed the connection that keeps other builds of the demo out, so this "
            "one stopped without replacing the demo"
        )


@dataclass(frozen=True)
class Built:
    portfolio_id: int
    files: int
    # Securities the stand-ins priced, for at least part of the demo's time: tik learns of a
    # security when the first demo is built, so its prices are fetched only after that.
    without_prices: int


class StoredBook:
    """The stored prices, splits and rates, read once; the stand-ins where none is stored, scaled
    to meet the first one that is."""

    def __init__(self, session: Session, since: date) -> None:
        self._since = since
        self._prices: dict[Holding, PriceTable] = {}
        self._rates: dict[str, FxTable] = {}
        self.invented: set[Holding] = set()  # those a stand-in priced, on any day asked for
        for holding in HOLDINGS:
            if holding in INVENTED:  # their prices are the demo's own, never a source for them
                continue
            table = _stored_prices(session, holding)
            if table.days:
                self._prices[holding] = table
        for currency in standins.RATES:
            rates = session.execute(
                select(FxRate.date, FxRate.source, FxRate.rate_to_ils).where(
                    FxRate.currency == currency
                )
            )
            self._rates[currency] = FxTable(currency, [(d, s, r) for d, s, r in rates])

    def price(self, holding: Holding, day: date) -> Decimal:
        table = self._prices.get(holding)
        if table is None or day < table.days[0]:
            self.invented.add(holding)
        if table is None:
            return holding.standin(day)
        first = table.days[0]
        major = 100 if holding.tase else 1
        if day >= first:
            return rounded_price(holding, table.quote(day).price * major)
        scale = table.quote(first).price * major / holding.standin(first)
        as_traded = split_factor(day, table.splits) / split_factor(first, table.splits)
        return rounded_price(holding, holding.standin(day) * scale * as_traded)

    def rate(self, currency: str, day: date) -> Decimal:
        table = self._rates[currency]
        try:
            return table.quote(day).rate
        except FxError:
            first = (table.days[0], table.best[table.days[0]][1]) if table.days else None
            return standins.rate(currency, day, first)

    def splits(self, holding: Holding) -> list[tuple[date, Decimal]]:
        table = self._prices.get(holding)
        found = [] if table is None else sorted(table.splits)
        if any(ratio < 1 and day >= self._since for day, ratio in found):
            # Units would leave for nothing, which most of these brokers' layouts can't say.
            raise DemoError(f"{holding.name} has a reverse split: choose another for the demo")
        return found


def rounded_price(holding: Holding, price: Decimal) -> Decimal:
    return price.quantize(Decimal("0.01" if holding.tase else "0.0001"))


def _security(session: Session, holding: Holding) -> Security | None:
    """The security the reports' importers give the holding, when it is in the database."""
    if holding.tase:
        which = Security.tase_number == holding.key
    elif holding.symbol:
        which = Security.isin == holding.key
    else:
        which = (Security.symbol == holding.key) & (Security.kind == SecurityKind.CRYPTO)
    return session.scalar(select(Security).where(which).order_by(Security.id).limit(1))


def _stored_prices(session: Session, holding: Holding) -> PriceTable:
    security = _security(session, holding)
    if security is None:
        return PriceTable([])
    points = [
        PricePoint(p.date, p.source, p.close, p.unit, p.currency)
        for p in session.scalars(select(Price).where(Price.security_id == security.id))
        if p.currency == ("ILS" if holding.tase else "USD") and p.close > 0
    ]
    splits = session.execute(
        select(SecuritySplit.date, SecuritySplit.ratio).where(
            SecuritySplit.security_id == security.id
        )
    )
    return PriceTable(points, [(day, ratio) for day, ratio in splits])


# --- importing -----------------------------------------------------------------------------------


def _file_key(file: DemoFile) -> str:
    """The key the raw store gives a generated report."""
    return sha256_hex(file.data) + Path(file.name).suffix.lower()


def _import_files(
    session: Session, service: ImportService, demo: Demo, check_lock: Callable[[], None]
) -> dict[str, int]:
    """Import every file into its account, as a user who accepts each preview; returns each
    account's id by its key. Nothing may need a choice the demo doesn't make."""
    accounts = {a.key: a for a in demo.accounts}
    ids: dict[str, int] = {}
    for file in demo.files:
        check_lock()
        note = note_raw_file(service.portfolio_id, _file_key(file))
        session.add(note)  # the file is stored before its import is committed, as below
        session.commit()
        imp = service.stage(ReportFile(file.name, file.data))
        if file.account not in ids:
            account = accounts[file.account]
            made = service.create_account(imp.id, account.name, account.kind)
            ids[file.account] = made.id
        service.update(imp.id, account_id=ids[file.account], period=file.period, as_of=file.as_of)
        _commit(session, service, imp, note)
    return ids


def _commit(session: Session, service: ImportService, imp: Import, note: Import) -> None:
    if blockers := service.preview(imp.id).blockers:
        raise DemoError(f"{imp.file_name}: {'; '.join(blockers)}")
    service.commit(imp.id, backup=False)
    session.delete(note)  # the import's own row names the file now
    session.commit()


def _import_home_files(
    session: Session, service: ImportService, demo: Demo, check_lock: Callable[[], None]
) -> None:
    """What the homes earned and cost. Each file names its home, which is there by now."""
    for file in demo.home_files:
        check_lock()
        note = note_raw_file(service.portfolio_id, _file_key(file))
        session.add(note)
        session.commit()
        imp = service.stage(ReportFile(file.name, file.data))
        if imp.account_id is None:  # a mortgage's file names no home: a user is asked, once
            service.update(imp.id, account_id=session.scalars(
                select(Account.id).where(Account.portfolio_id == service.portfolio_id,
                                         Account.display_name == file.account)).one())  # fmt: skip
        _commit(session, service, imp, note)


def _import_bills(
    session: Session,
    service: ImportService,
    today: date,
    stored: list[str],
    check_lock: Callable[[], None],
) -> None:
    """Rows as an assistant sends them, which name their account by its id. `stored` gets the raw
    file's name, for a build that stops."""
    check_lock()
    account = session.scalars(
        select(Account.id).where(
            Account.portfolio_id == service.portfolio_id, Account.display_name == HOME
        )
    ).one()
    file = bills(account, today)
    stored.append(_file_key(file))
    note = note_raw_file(service.portfolio_id, _file_key(file))
    session.add(note)
    session.commit()
    imp = service.stage(ReportFile(file.name, file.data), added=True)
    _commit(session, service, imp, note)


def _import_price_files(
    session: Session, settings: Settings, demo: Demo, portfolio_id: int
) -> None:
    """The invented fund's and bond's price files. Stored prices of such files are shared and never
    change, so the ones an earlier demo stored are replaced whole: no one else can hold either. Left
    for the swap to commit, so that a build that stops leaves the old demo's prices and files in
    place."""
    files = (
        (FUND, demo.fund_prices, PriceSource.MAYA_FILE),
        (BOND, demo.bond_prices, PriceSource.TASE_FILE),
    )
    notes = [note_raw_file(portfolio_id, raw_key(sha256_hex(data))) for _, data, _ in files]
    session.add_all(notes)  # the files are stored before the commit: if this stops in between
    session.commit()
    for holding, data, source in files:
        security = _security(session, holding)
        if security is None or others_hold(session, security.id, portfolio_id):
            raise DemoError("an invented security of the demo is missing, or someone else holds it")
        security.no_ticker = True  # there is nowhere to fetch its prices from
        session.execute(
            delete(Price).where(Price.security_id == security.id, Price.source == source)
        )
        session.execute(delete(FundFee).where(FundFee.security_id == security.id))
        price_files.commit(session, settings, data, portfolio_id, security.id, backup=False)
    for note in notes:
        session.delete(note)  # each price file's own row names it now


def _answer(
    session: Session,
    settings: Settings,
    demo: Demo,
    portfolio_id: int,
    ids: dict[str, int],
    today: date,
) -> None:
    """Answer what a user would: the quiet days, the transfers between the accounts and the
    account that closed. What the demo leaves open stays a question."""
    quiet = {ids[key] for key in demo.quiet}
    for gap in suggest_quiet(session, settings, portfolio_id):
        if gap.account_id in quiet:
            confirm_quiet(session, settings, portfolio_id, gap.account_id, gap.start, gap.end)
            quiet.discard(gap.account_id)
    for arrival in demo.arrivals:
        receiver = ids[arrival.receiver]
        found = [
            s
            for s in suggest_arrivals(session, portfolio_id)
            if s.sender_id == ids[arrival.sender]
            and s.account_id == receiver
            and s.value_date == arrival.day
        ]
        if len(found) != 1:
            raise DemoError(f"the transfer of {arrival.day} isn't suggested")
        confirm_arrival(session, portfolio_id, found[0].out_id, receiver)
    for pair in suggest_cash_pairs(session, portfolio_id):
        confirm_pair(session, portfolio_id, pair.out_id, pair.in_id)
    for key in demo.closed:
        account = session.get_one(Account, ids[key])
        health = account_health(session, account)
        end = data_as_of(health)
        if end is None:
            raise DemoError(f"{key}: no data")
        answer_closed(session, account, health, today, True, min(end, today))
    if quiet:
        raise DemoError("the last days without an export aren't suggested as quiet")
    session.commit()


def _propose(session: Session, settings: Settings, portfolio_id: int) -> None:
    """What an assistant would suggest for the one question left open, waiting for an approval.
    Nobody's assistant: the demo has no members. Doesn't commit: shared prices that the build has
    just added wait for the swap, so the checks are read without ending the transaction."""
    with uncached(session):
        asked = proposals.asked_now(session, settings, portfolio_id)
    for q in asked:
        if {"answer": "given"} in q.offers and q.subject is not None:
            session.add(Proposal(
                portfolio_id=portfolio_id, subject=q.subject, asked=q.digest, question=q.key,
                answer={"answer": "given"},
                reason="לפי מכתב מהבנק, היחידות האלה ניתנו במתנה לבן משפחה.",
                source="מכתב מהבנק על ההעברה (מומצא, לתיק ההדגמה)",
                created_at=datetime.now(UTC),
            ))  # fmt: skip
    session.flush()


def _tag(session: Session, demo: Demo, portfolio: Portfolio) -> None:
    """Make the demo's tags and label its securities, with the app's own code."""
    tags = {name: create_tag(TagIn(name=name), session, portfolio).id for name in demo.tags}
    for holding in dict.fromkeys(h for labelled in demo.tags.values() for h in labelled):
        security = _security(session, holding)
        if security is None:
            raise DemoError(f"{holding.name} has a tag, but no report holds it")
        ids = [tags[name] for name, labelled in demo.tags.items() if holding in labelled]
        set_security_tags(security.id, TagsIn(tag_ids=ids), session, portfolio)


def _place(home: Property, latitude: float, longitude: float) -> None:
    """An invented address with a point in the middle of its town, for the map: never looked up."""
    home.street = "Example Street 1"
    home.address_check = AddressCheck.CONFIRMED
    home.matched_address = f"{home.street}, {home.city}"
    home.latitude, home.longitude = latitude, longitude


def _add_homes(session: Session, portfolio: Portfolio, today: date) -> None:
    """Two invented homes, added with the app's own code: one its owner lives in, whose purchase
    is known by its month, was paid for in several payments, and was appraised since, and one
    rented out, with the costs of buying it."""
    bought, seen = home_since(today), add_months(today, -14)
    home = add_property(
        session, portfolio, name=HOME, country="IL", city="Haifa",
        occupancy=Occupancy.LIVED_IN, has_mortgage=True, area_sqm=Decimal(92), today=today,
        index_series=index_of("IL", "Haifa"),
        first=Value(bought, Decimal(1_850_000), PropertyValueKind.PURCHASE, month_only=True),
    )  # fmt: skip
    # The owner paid 20% at the signing, 15% two months later and the rest with the keys; the
    # mortgage's loan was paid out on the first day. Until the keys, the rest was owed the seller.
    set_payments(session, home, [
        Payment(bought, Decimal(370_000)),
        Payment(bought, BORROWED, PaidBy.MORTGAGE),
        Payment(bought + timedelta(days=60), Decimal(280_000)),
        Payment(bought + timedelta(days=120), Decimal(1_850_000) - BORROWED - 650_000),
    ], today)  # fmt: skip
    appraisal = Value(seen, Decimal(2_100_000), PropertyValueKind.APPRAISAL)
    set_value(session, home, appraisal, today)
    _place(home, 32.8115, 34.9986)
    # Older notices aren't asked for, as after a click on Data.
    home.notices_dismissed_to = date(today.year - 2, 12, 1)
    flat = add_property(
        session, portfolio, name=FLAT, country="IL", city="Be'er Sheva",
        occupancy=Occupancy.RENTED, has_mortgage=True, area_sqm=Decimal(64), today=today,
        index_series=index_of("IL", "Be'er Sheva"),
        first=Value(flat_since(today), Decimal(890_000), PropertyValueKind.PURCHASE),
    )  # fmt: skip
    flat.land_parcel = FLAT_PARCEL
    # The costs of buying it, paid on three days: the lawyer with the contract, the agent a week
    # later, and the purchase tax when it was due.
    signed = flat_since(today)
    set_costs(session, flat, [
        Cost(Decimal(5_300), kind=CostKind.LAWYER),
        Cost(Decimal(2_500), signed + timedelta(days=7), CostKind.AGENT),
        Cost(Decimal(23_700), signed + timedelta(days=50), CostKind.PURCHASE_TAX),
    ], today)  # fmt: skip
    checked = add_months(today, -2)
    sales = [
        Sale(add_months(checked, -months), Decimal(area), Decimal(price), rooms=Decimal(rooms),
             land_parcel=parcel)
        for months, area, price, rooms, parcel in [
            (2, 60, 876_000, 3, "990001-12-9"), (4, 66, 957_000, 3, "990001-30-2"),
            (5, 71, 1_058_000, 4, "990001-31-7"), (8, 58, 818_000, 3, "990002-4-1"),
        ]
    ]  # fmt: skip
    worth = compare_sales(session, flat, sales, checked, today).amount
    assert worth is not None
    save_sales(session, flat, sales, today, amount=worth, day=checked)
    flat.notices_dismissed_to = today.replace(day=1)  # it has only the yearly statements
    _place(flat, 31.2439, 34.7939)
    session.commit()


def _check(session: Session, ids: dict[str, int]) -> None:
    """The reports agree with each other: no gap between an account's transactions, and its holdings
    report is exactly what they leave (units tik had to place before the first one would be a
    difference between the two)."""
    for key, account_id in ids.items():
        health = account_health(session, session.get_one(Account, account_id))
        failed = [m.text for m in health.messages if m.level == "fail"]
        if len(health.coverage.segments) != 1:
            failed.append("a period has no transactions")
        if health.anchor is not None and health.opening is not None:
            before = [*health.opening.quantities.values(), *health.opening.cash.values()]
            if any(abs(v) > Decimal("0.01") for v in before):
                failed.append("the holdings aren't what the transactions leave")
        if failed:
            raise DemoError(f"{key}: {'; '.join(failed)}")


# --- the swap ------------------------------------------------------------------------------------


def keep_builds_out(conn: Connection | Session) -> None:
    """On Postgres: let no build start until this transaction ends. Raises DemoBusyError when one
    is at work."""
    if not conn.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": LOCK_KEY}):
        raise DemoBusyError


@contextmanager
def _only_build(
    sessions: sessionmaker[Session], settings: Settings
) -> Iterator[Callable[[], None]]:
    """Hold the one place a build may have, until it ends or its process does: an advisory lock on
    Postgres (a transaction's own, so it works through a pooler), a locked file locally. Yields a
    check that raises DemoLockLostError once the lock is gone, as it is when the database closes
    the connection that holds it."""
    session = sessions()
    try:
        if session.get_bind().dialect.name == "postgresql":
            keep_builds_out(session)

            def check_lock() -> None:
                try:  # the lock lasts as long as this transaction, and that as its connection
                    session.execute(text("SELECT 1"))
                except DBAPIError as error:
                    raise DemoLockLostError from error

            yield check_lock
            return
    finally:
        # A connection that is gone has released the lock: nothing for a finished build to fail on.
        with suppress(DBAPIError):
            session.close()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with (settings.data_dir / LOCK_FILE).open("w") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise DemoBusyError from None
        yield lambda: None  # held as long as the file is open


@contextmanager
def _only_into(
    session: Session, portfolio_id: int, hidden_since: datetime
) -> Iterator[Callable[[], None]]:
    """While this lasts, the session commits nothing once the portfolio isn't the hidden one the
    build made: with the lock lost, another build can delete that one, which it first hides anew,
    and `tik copy-db` then commits one of its own with the same id. Every commit checks, whatever
    code makes it. Yields the check: it raises DemoLockLostError, or keeps the portfolio from being
    deleted until the transaction ends."""
    ours = (
        select(Portfolio.id)
        .where(Portfolio.id == portfolio_id, Portfolio.hidden_since == hidden_since)
        # What a foreign key to it takes: only a deletion is kept out. One already at work holds
        # the row, and waiting for it could be a deadlock, as it waits for rows written here.
        .with_for_update(read=True, key_share=True, skip_locked=True)
    )

    def check_ours(_session: Session | None = None) -> None:
        with session.no_autoflush:  # what isn't written yet needn't be
            if session.scalar(ours) is None:
                raise DemoLockLostError

    event.listen(session, "before_commit", check_ours)
    try:
        yield check_ours
    finally:
        event.remove(session, "before_commit", check_ours)


def _delete_leftovers(session: Session, settings: Settings) -> int:
    """What a build that died left: with this build alone at work, every hidden portfolio. Returns
    how many there were."""
    hidden = select(Portfolio.id).where(Portfolio.hidden_since.is_not(None)).order_by(Portfolio.id)
    found = session.scalars(hidden).all()
    for portfolio_id in found:
        # Hidden anew, so that a build that lost its lock no longer finds the portfolio it made
        # (`_only_into`): it commits no row for it between the steps of the deletion.
        session.execute(
            update(Portfolio)
            .where(Portfolio.id == portfolio_id, Portfolio.hidden_since.is_not(None))
            .values(hidden_since=datetime.now(UTC))
        )
        session.commit()
        delete_portfolio(session, settings, portfolio_id, only_hidden=True)
    return len(found)


def delete_demo(sessions: sessionmaker[Session], settings: Settings) -> int:
    """Delete the demo and whatever builds left hidden; returns how many portfolios that was.
    Raises DemoBusyError when a build is at work."""
    with _only_build(sessions, settings), sessions() as session:
        # Hidden first, all at once: a demo whose turn comes later can't be told from one that was
        # copied over its id meanwhile.
        session.execute(
            update(Portfolio)
            .where(Portfolio.is_demo.is_(True))
            .values(is_demo=False, hidden_since=datetime.now(UTC))
        )
        session.commit()
        return _delete_leftovers(session, settings)


def _swap(session: Session, portfolio_id: int) -> list[int]:
    """Put the new demo in the old one's place, in one transaction; returns the replaced one, now
    hidden. The unique index allows one demo, so the old one is cleared first. When the new one is
    gone (the lock was lost just now, and another build deleted it), nothing is committed, also
    when a portfolio that isn't hidden has its id since: that one is someone's own."""
    old = list(session.scalars(select(Portfolio.id).where(Portfolio.is_demo.is_(True))))
    session.execute(
        update(Portfolio)
        .where(Portfolio.id.in_(old))
        .values(is_demo=False, hidden_since=datetime.now(UTC))
    )
    placed = session.scalar(
        update(Portfolio)
        .where(Portfolio.id == portfolio_id, Portfolio.hidden_since.is_not(None))
        .values(is_demo=True, hidden_since=None)
        .returning(Portfolio.id)
    )
    if placed is None:
        raise DemoLockLostError
    session.commit()
    return old


def build_demo(sessions: sessionmaker[Session], settings: Settings, today: date) -> Built:
    """Build the demo as of `today` and put it in place of the one there is. Raises DemoBusyError
    when another build is at work, DemoLockLostError when one could have started meanwhile."""
    with _only_build(sessions, settings) as check_lock, sessions() as session:
        _delete_leftovers(session, settings)
        book = StoredBook(session, first_month(today))
        demo = generate(today, book)
        since, swapping = datetime.now(UTC), False
        portfolio = Portfolio(name=NAME, hidden_since=since)
        session.add(portfolio)
        session.commit()
        portfolio_id = portfolio.id
        added: list[str] = []
        try:
            with _only_into(session, portfolio_id, since) as check_ours:
                service = ImportService(session, settings, portfolio_id, today)
                ids = _import_files(session, service, demo, check_lock)
                _answer(session, settings, demo, portfolio_id, ids, today)
                _check(session, ids)
                _tag(session, demo, portfolio)
                _add_homes(session, portfolio, today)
                _import_home_files(session, service, demo, check_lock)
                _import_bills(session, service, today, added, check_lock)
                _import_price_files(session, settings, demo, portfolio_id)
                _propose(session, settings, portfolio_id)
                check_lock()
                check_ours()  # and it isn't deleted until the swap commits
            swapping = True
            old = _swap(session, portfolio_id)
        except BaseException as error:  # Ctrl-C too: nothing half-built stays
            session.rollback()
            ours = session.get(Portfolio, portfolio_id, populate_existing=True)
            if swapping and ours is not None and ours.is_demo:
                raise  # it is in place: this is the demo
            # Gone also when another build is deleting it (`_delete_leftovers`), or when another
            # portfolio has its id since (`delete_portfolio`).
            gone = ours is None or ours.hidden_since != since
            # Every file by name, as the notes went with a portfolio that another build deleted.
            stored = [
                *map(_file_key, [*demo.files, *demo.home_files]),
                raw_key(sha256_hex(demo.fund_prices)),
                raw_key(sha256_hex(demo.bond_prices)),
                *added,
            ]
            delete_portfolio(session, settings, portfolio_id, stored, only_hidden=True)
            if gone and isinstance(error, Exception):
                # Only a build that started once the lock was lost deletes another's portfolio.
                raise DemoLockLostError from error
            if isinstance(error, DBAPIError):
                check_lock()  # every connection was closed, the lock's too: say that instead
            raise
        for replaced in old:
            delete_portfolio(session, settings, replaced, only_hidden=True)
    return Built(
        portfolio_id, len(demo.files) + len(demo.home_files) + 3, len(book.invented - set(INVENTED))
    )
