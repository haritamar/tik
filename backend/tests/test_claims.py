"""What a report says about a security that others hold too (old#335): the import is saved with what
is stored, nothing shared changes until an admin accepts, and neither portfolio hears of the other.
Reports are built in the test (invented values), read through the real import flow."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D
from itertools import count
from threading import Barrier

import pytest
from sqlalchemy import delete, event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from tik.analytics.market import Market
from tik.config import Settings, get_settings
from tik.db.enums import (
    ClaimField,
    ClaimStatus,
    CurrencySource,
    FxSource,
    Institution,
    PriceSource,
    PriceUnit,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.migrate import migrate
from tik.db.models import (
    Account,
    FxRate,
    HoldingsSnapshot,
    Import,
    Portfolio,
    Price,
    Security,
    SecurityClaim,
    SecurityClaimSource,
    Transaction,
)
from tik.db.session import open_database
from tik.importers.base import (
    ParsedHolding,
    ParsedTransaction,
    ParseResult,
    ReportFile,
    SecurityRef,
)
from tik.importers.manual import MANUAL_PREFIX
from tik.ingest import claims
from tik.ingest.account_match import match_holdings
from tik.ingest.merge_securities import MergeConflictError, merge_security
from tik.ingest.rebuild import rebuild
from tik.ingest.staging import ImportError_, ImportService, Preview, PreviewChangedError
from tik.marketdata.edit import set_manual_price
from tik.marketdata.refresh import RefreshReport, drop_other_funds_rows
from tik.reconcile.health import account_health

ISIN, OTHER_ISIN = "IL0011111111", "IL0022222222"
DAY = date(2025, 6, 30)
BY_ISIN = SecurityRef(key=ISIN, isin=ISIN, currency="ILS", currency_stated=True,
                      price_unit=PriceUnit.MAJOR, name="Fund abroad",
                      kind=SecurityKind.ETF)  # fmt: skip
BY_NUMBER = SecurityRef(key="1111111", currency="ILS", currency_stated=True,
                        price_unit=PriceUnit.MAJOR, name="Fund")  # fmt: skip
BOTH = replace(BY_NUMBER, isin=ISIN)

Reader = Callable[[], ParseResult]


class Desk:
    """Two portfolios and what their reports say."""

    def __init__(self, session: Session, settings: Settings, reports: dict[bytes, Reader]):
        self.session, self.settings, self.reports = session, settings, reports
        self.first, self.second = Portfolio(name="First"), Portfolio(name="Second")
        session.add_all([self.first, self.second])
        session.commit()
        self.numbers = count(1)

    def service(self, portfolio: Portfolio, admin: bool = False) -> ImportService:
        return ImportService(self.session, self.settings, portfolio.id, admin=admin)

    def stage(
        self,
        portfolio: Portfolio,
        *refs: SecurityRef,
        day: date = DAY,
        admin: bool = False,
        trades: bool = False,
        account: str = "77",
    ) -> tuple[ImportService, int]:
        """A report holding 10 units at 100 of each security, or the buy of them."""
        said = list(refs)

        def read() -> ParseResult:
            result = ParseResult(Institution.OTSAR, ReportKind.HOLDINGS, "test-1", account)
            if not trades:
                result.as_of = day
                result.holdings = [
                    ParsedHolding(i, r, D(10), {}, price=D(100)) for i, r in enumerate(said)
                ]
                return result
            result.report_kind = ReportKind.TRANSACTIONS
            result.period_from, result.period_to = date(day.year, 1, 1), day
            result.transactions = [
                ParsedTransaction(i, day, "buy", r.currency or "ILS", D(-1000), {}, security=r,
                                  quantity=D(10), price=D(100), price_unit=r.price_unit,
                                  type=TransactionType.BUY)
                for i, r in enumerate(said)
            ]  # fmt: skip
            return result

        data = f"report {next(self.numbers)}".encode()
        self.reports[data] = read
        self.said = said  # a parser fix: change it, and the same file reads differently
        service = self.service(portfolio, admin)
        imp = service.stage(ReportFile("r.xlsx", data))
        if imp.account_id is None:
            service.create_account(imp.id, f"Account {account}")
        return service, imp.id

    def load(self, portfolio: Portfolio, *refs: SecurityRef, **kw: object) -> Preview:
        service, imp_id = self.stage(portfolio, *refs, **kw)  # type: ignore[arg-type]
        preview = service.commit(imp_id)
        self.session.commit()
        return preview

    def open(self, portfolio: Portfolio | None = None) -> list[tuple[ClaimField, str]]:
        found = claims.open_claims(self.session, portfolio.id if portfolio else None)
        return [(c.field, c.value) for c in found]

    def claim(self) -> SecurityClaim:
        [claim] = claims.open_claims(self.session)
        return claim

    def answer(self, accept: bool = True) -> int:
        """The admin's answer to the one open question, as it shows; its id."""
        claim = self.claim()
        security = self.session.get_one(Security, claim.security_id)
        other = claims.merges_with(self.session, security, claim)
        shown = (self.session, claim.id, claims.stored_value(security, claim.field),
                 other.id if other else None)  # fmt: skip
        if accept:
            claims.accept(*shown, merges_as=claims.merged_kind(security, other))
        else:
            claims.keep(*shown)
        self.session.commit()
        return claim.id

    def number(self, key: str = "1111111") -> Security:
        return self.session.scalars(select(Security).where(Security.tase_number == key)).one()

    def held(self, portfolio: Portfolio) -> set[int]:
        return {
            h.security_id
            for h in self.session.scalars(select(HoldingsSnapshot).join(Account).where(
                Account.portfolio_id == portfolio.id))
        }  # fmt: skip

    def facts(self) -> list[tuple[object, ...]]:
        self.session.expire_all()
        return [
            (s.id, s.name, s.tase_number, s.isin, s.symbol, s.currency, s.currency_source, s.kind)
            for s in self.session.scalars(select(Security).order_by(Security.id))
        ]

    def value(self, portfolio: Portfolio, security: Security) -> D:
        return Market(self.session, portfolio.id).value(security.id, D(10), DAY, "ILS")


@pytest.fixture
def desk(monkeypatch: pytest.MonkeyPatch) -> Iterator[Desk]:
    reports: dict[bytes, Reader] = {}
    monkeypatch.setattr(
        "tik.ingest.staging.parse_file", lambda file, rules=None: reports[file.data]()
    )
    settings = get_settings()
    migrate(settings)
    database = open_database(settings)
    with database.sessions() as session:
        session.add(FxRate(currency="USD", date=DAY, source=FxSource.BOI, rate_to_ils=D("3.5")))
        yield Desk(session, settings, reports)
    database.close()


def codes(preview: Preview) -> list[str]:
    return [w.code for w in preview.warnings]


CHANGES = [
    (replace(BY_NUMBER, isin=ISIN), ClaimField.ISIN, ISIN),
    (replace(BY_NUMBER, symbol="FND"), ClaimField.SYMBOL, "FND"),
    (replace(BY_NUMBER, currency="USD"), ClaimField.CURRENCY, "USD"),
]


@pytest.mark.parametrize(("says", "field", "value"), CHANGES)
def test_a_fact_of_a_security_others_hold_waits(
    desk: Desk, says: SecurityRef, field: ClaimField, value: str
) -> None:
    desk.load(desk.first, BY_NUMBER)
    before = desk.facts()
    preview = desk.load(desk.second, says)
    # Saved at once, on the same security, which is as it was.
    assert desk.facts() == before and desk.held(desk.second) == desk.held(desk.first)
    assert codes(preview) == ["security_checked"] and not preview.conflicts
    assert preview.warnings[0].params["value"] == value
    # The importer is told, the other holder isn't.
    assert desk.open(desk.second) == desk.open() == [(field, value)]
    assert desk.open(desk.first) == []
    accounts = {a.portfolio_id: a for a in desk.session.scalars(select(Account))}

    def checked(p: Portfolio) -> bool:
        messages = account_health(desk.session, accounts[p.id]).messages
        return "security_checked" in [m.code for m in messages]

    # (an ISIN or a symbol changes no value, so the account has nothing to warn about)
    assert checked(desk.second) == (field is ClaimField.CURRENCY) and not checked(desk.first)
    # Accepting changes it for both; taking that back asks again.
    claim_id = desk.answer()
    assert claims.stored_value(desk.number(), field) == value and desk.open() == []
    assert not checked(desk.second)
    claims.undo(desk.session, claim_id)
    desk.session.commit()
    assert desk.facts() == before and desk.open() == [(field, value)]
    # Keeping leaves it, and a later report that says the same doesn't ask again.
    desk.answer(accept=False)
    assert desk.facts() == before and desk.open() == []
    again = desk.load(desk.second, says, day=date(2025, 7, 31))
    assert codes(again) == (["currency_kept"] if field is ClaimField.CURRENCY else [])
    assert desk.facts() == before and desk.open() == []
    # Changing "keep" brings the question back.
    claims.undo(desk.session, claim_id)
    assert desk.open() == [(field, value)]


@pytest.mark.parametrize(("says", "field", "value"), CHANGES[:2])
def test_a_fact_only_the_importer_holds_is_filled_in(
    desk: Desk, says: SecurityRef, field: ClaimField, value: str
) -> None:
    desk.load(desk.first, BY_NUMBER)
    preview = desk.load(desk.first, says, day=date(2025, 7, 31))
    assert codes(preview) == [] and desk.open() == []
    assert claims.stored_value(desk.number(), field) == value


def test_two_stated_currencies_block_the_only_holder(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    service, imp_id = desk.stage(desk.first, replace(BY_NUMBER, currency="USD"), day=DAY)
    assert [c.code for c in service.preview(imp_id).conflicts] == ["currency_conflict"]
    with pytest.raises(ImportError_, match="can't commit"):
        service.commit(imp_id)


IN_DOLLARS = replace(BY_NUMBER, currency="USD")
NEXT, LAST = date(2025, 7, 31), date(2025, 8, 31)


def dollars_no_rows_state(desk: Desk, whose: Portfolio) -> Security:
    """The first portfolio is the only holder, and the report that stated dollars (`whose`) was
    replaced by one without the security."""
    desk.load(desk.first, replace(BY_NUMBER, currency=None, currency_stated=False))
    desk.load(whose, IN_DOLLARS, day=NEXT)
    fund = desk.number()
    if fund.currency is None:  # two hold it: an admin takes the first one's word
        desk.answer()
    desk.load(whose, replace(BY_NUMBER, key="2222222"), day=NEXT)
    assert (fund.currency, fund.currency_source) == ("USD", CurrencySource.REPORT)
    assert fund.id in desk.held(desk.first) and fund.id not in desk.held(desk.second)
    return fund


@pytest.mark.parametrize("whose", ["first", "second"])
@pytest.mark.parametrize("admin", [False, True])
def test_a_currency_no_rows_state_any_more_is_asked_not_blocked(
    desk: Desk, whose: str, admin: bool
) -> None:
    fund = dollars_no_rows_state(desk, getattr(desk, whose))
    if whose == "second":  # (accepting settled only what was stored: unknown)
        assert claims.find(desk.session, fund.id, ClaimField.CURRENCY, "ILS") is None
    preview = desk.load(desk.first, BY_NUMBER, day=LAST, admin=admin)
    assert codes(preview) == ["security_checked"] and not preview.conflicts
    assert fund.currency == "USD" and desk.open(desk.first) == [(ClaimField.CURRENCY, "ILS")]
    # Reading every file again, the one that stated dollars too, changes nothing and works.
    rebuild(desk.session, desk.settings)
    assert fund.currency == "USD" and desk.open() == [(ClaimField.CURRENCY, "ILS")]
    desk.answer()
    assert (fund.currency, fund.price_unit) == ("ILS", PriceUnit.MAJOR) and desk.open() == []
    rebuild(desk.session, desk.settings)
    assert fund.currency == "ILS" and desk.open() == []
    # From now on the only holder's own report stands behind the shekels, and the dollars were
    # decided against.
    assert codes(desk.load(desk.first, IN_DOLLARS, day=date(2025, 9, 30))) == ["currency_kept"]


def test_a_currency_the_only_holders_trade_states_still_blocks(desk: Desk) -> None:
    desk.load(desk.first, IN_DOLLARS, trades=True)
    desk.load(desk.first, replace(BY_NUMBER, currency=None, currency_stated=False), day=NEXT)
    service, imp_id = desk.stage(desk.first, BY_NUMBER, day=LAST)
    assert [c.code for c in service.preview(imp_id).conflicts] == ["currency_conflict"]


def unknown_fund(desk: Desk) -> None:
    desk.load(desk.first, replace(BY_NUMBER, currency=None, currency_stated=False), account="1")


def picked_fund(desk: Desk, currency: str, source: CurrencySource | None) -> None:
    unknown_fund(desk)
    desk.number().currency, desk.number().currency_source = currency, source
    desk.session.commit()


STORED: dict[str, tuple[Callable[[Desk], None], str, list[str]]] = {
    # what is stored before the file that states shekels, then dollars; the currency it settles;
    # what else the preview says
    "new": (lambda desk: None, "ILS", []),
    "unknown": (unknown_fund, "ILS", []),
    "assumed, one of the two": (lambda d: picked_fund(d, "USD", None), "USD", []),
    "assumed, neither": (lambda d: picked_fund(d, "EUR", None), "ILS", []),
    "picked, one of the two": (
        lambda d: picked_fund(d, "USD", CurrencySource.MANUAL), "USD", []),
    "picked, neither": (
        lambda d: picked_fund(d, "EUR", CurrencySource.MANUAL), "ILS", ["currency_replaced"]),
    "stated by another report": (
        lambda d: void(d.load(d.first, IN_DOLLARS, account="1")), "USD", []),
    "stored by its ISIN": (
        lambda d: void(d.load(d.first, replace(BY_ISIN, currency="USD"), account="1")),
        "USD", []),
}  # fmt: skip


def void(_: object) -> None:
    return None


@pytest.mark.parametrize("stored", STORED)
def test_a_file_that_states_two_currencies_says_so_and_asks(desk: Desk, stored: str) -> None:
    before, settled, also = STORED[stored]
    before(desk)
    isin = ISIN if "ISIN" in stored else None
    both = [replace(r, isin=isin) for r in (BY_NUMBER, IN_DOLLARS)]
    service, imp_id = desk.stage(desk.first, *both, trades=True)
    preview = service.preview(imp_id)
    assert sorted(codes(preview)) == sorted([*also, "two_currencies"]) and not preview.conflicts
    other = "USD" if settled == "ILS" else "ILS"
    [note] = [w for w in preview.warnings if w.code == "two_currencies"]
    assert (note.params["first"], note.params["second"]) == (settled, other)
    service.commit(imp_id)
    desk.session.commit()
    [fund] = desk.session.scalars(select(Security))
    assert (fund.currency, fund.currency_source) == (settled, CurrencySource.REPORT)
    assert desk.open(desk.first) == [(ClaimField.CURRENCY, other)]
    # Reading it again changes nothing and works, before the answer and after either one.
    saved = desk.facts()
    rebuild(desk.session, desk.settings)
    assert desk.facts() == saved and desk.open() == [(ClaimField.CURRENCY, other)]
    claim_id = desk.answer(accept=False)
    rebuild(desk.session, desk.settings)
    assert desk.facts() == saved and desk.open() == []
    claims.undo(desk.session, claim_id)
    desk.session.commit()
    desk.answer()
    rebuild(desk.session, desk.settings)
    assert desk.number().currency == other and desk.open() == []


def test_a_file_with_two_currencies_saved_before_it_was_asked_about_doesnt_stop_a_rebuild(
    desk: Desk,
) -> None:
    """Such a file was saved with the first currency and nothing said."""
    desk.load(desk.first, BY_NUMBER, trades=True)
    desk.said.append(IN_DOLLARS)
    assert desk.open() == []
    rebuild(desk.session, desk.settings)
    assert desk.number().currency == "ILS" and desk.open() == [(ClaimField.CURRENCY, "USD")]


def test_a_later_file_in_the_second_currency_is_asked_about_not_blocked(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER, IN_DOLLARS, trades=True)
    preview = desk.load(desk.first, IN_DOLLARS, day=LAST)
    assert codes(preview) == ["security_checked"] and not preview.conflicts
    assert desk.open() == [(ClaimField.CURRENCY, "USD")]


def test_two_currencies_that_are_both_not_the_one_another_report_states_still_block(
    desk: Desk,
) -> None:
    desk.load(desk.first, replace(BY_NUMBER, currency="EUR"), account="1")
    service, imp_id = desk.stage(desk.first, BY_NUMBER, IN_DOLLARS, trades=True)
    [conflict] = service.preview(imp_id).conflicts
    assert conflict.code == "currency_conflict"
    assert (conflict.params["stored"], conflict.params["reported"]) == ("EUR", "ILS")


@pytest.mark.parametrize("picked", [None, "EUR"])
def test_a_second_currency_the_admin_decided_against_names_the_one_the_file_sets(
    desk: Desk, picked: str | None
) -> None:
    desk.load(desk.first, BY_NUMBER, IN_DOLLARS, trades=True, account="1")
    desk.answer(accept=False)
    desk.number().currency = picked
    desk.number().currency_source = CurrencySource.MANUAL if picked else None
    desk.session.commit()
    preview = desk.load(desk.first, BY_NUMBER, IN_DOLLARS, trades=True)
    [kept] = [w for w in preview.warnings if w.code == "currency_kept"]
    assert (kept.params["stored"], kept.params["reported"]) == ("ILS", "USD")
    assert desk.number().currency == "ILS" and desk.open() == []


def test_a_blocked_file_names_the_currency_the_admin_kept(desk: Desk) -> None:
    in_euros = replace(BY_NUMBER, currency="EUR")
    desk.load(desk.first, BY_NUMBER, in_euros, trades=True)
    desk.answer(accept=False)
    service, imp_id = desk.stage(desk.first, IN_DOLLARS, in_euros, trades=True, account="2")
    preview = service.preview(imp_id)
    [conflict], [kept] = preview.conflicts, preview.warnings
    assert (conflict.params["stored"], conflict.params["reported"]) == ("ILS", "USD")
    assert (kept.code, kept.params["stored"]) == ("currency_kept", "ILS")


def test_a_holdings_report_with_one_security_in_two_currencies_still_blocks(desk: Desk) -> None:
    """Two rows of one security on a day can't be saved, whatever an admin would answer."""
    desk.load(desk.first, BY_NUMBER, trades=True)
    service, imp_id = desk.stage(desk.first, BY_NUMBER, IN_DOLLARS, day=LAST)
    conflicts = service.preview(imp_id).conflicts
    assert [c.code for c in conflicts] == ["currency_conflict", "security_twice"]


def nothing_stored(desk: Desk) -> None:
    pass


def number_stored(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)


def isin_stored(desk: Desk) -> None:
    desk.load(desk.first, BY_ISIN)


def both_stored(desk: Desk) -> None:
    desk.load(desk.first, BOTH)


def two_stored(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER, account="1")
    desk.load(desk.first, BY_ISIN, account="2")


COIN = SecurityRef(key="BTC", symbol="BTC", currency="USD", price_unit=PriceUnit.CRYPTO)
BEFORE = [nothing_stored, number_stored, isin_stored, both_stored, two_stored]


@pytest.mark.parametrize("before", BEFORE)
@pytest.mark.parametrize(
    "rows",
    [
        (BY_NUMBER, BY_NUMBER),
        (BY_NUMBER, replace(BY_NUMBER, currency=None, currency_stated=False)),
        (BY_ISIN, BY_ISIN),
        (BOTH, BY_ISIN),
        (BY_ISIN, BOTH),
        (COIN, COIN),
    ],
)
def test_a_holdings_report_with_a_security_twice_is_refused_in_plain_words(
    desk: Desk,
    monkeypatch: pytest.MonkeyPatch,
    before: Callable[[Desk], None],
    rows: tuple[SecurityRef, ...],
) -> None:
    before(desk)
    facts, held = desk.facts(), desk.held(desk.first)
    other = replace(BY_NUMBER, key="2222222", name="Other fund")
    service, imp_id = desk.stage(desk.first, rows[0], other, rows[1], day=LAST)
    desk.session.commit()
    [conflict] = service.preview(imp_id).conflicts
    assert conflict.code == "security_twice"
    assert conflict.params["security_name"] in ("Fund", "Fund abroad", "BTC")
    with pytest.raises(ImportError_, match=r"can't commit yet: .* more than one row"):
        service.commit(imp_id)
    desk.session.rollback()
    # What the preview doesn't foresee, saving refuses itself, never with a database error.
    monkeypatch.setattr(service, "_twice_notes", lambda *args: [])
    with pytest.raises(ImportError_, match=r"^(Fund|Fund abroad|BTC): .* more than one row"):
        service.commit(imp_id)
    desk.session.rollback()
    assert (desk.facts(), desk.held(desk.first)) == (facts, held)


def test_a_security_on_three_rows_is_named_once(desk: Desk) -> None:
    service, imp_id = desk.stage(desk.first, BY_NUMBER, BY_NUMBER, BY_NUMBER)
    assert [c.code for c in service.preview(imp_id).conflicts] == ["security_twice"]


ABROAD = replace(BY_ISIN, currency="USD", symbol="FND")


@pytest.mark.parametrize("before", BEFORE)
@pytest.mark.parametrize(
    "rows",
    [
        (BY_ISIN, ABROAD),  # another listing
        (ABROAD, BY_ISIN),
        (BOTH, ABROAD),
        (BOTH, replace(BOTH, key="2222222")),  # two TASE numbers, whatever ISIN they say
    ],
)
def test_two_securities_of_one_isin_are_not_one_twice(
    desk: Desk, before: Callable[[Desk], None], rows: tuple[SecurityRef, ...]
) -> None:
    before(desk)
    assert desk.load(desk.first, *rows, day=LAST).conflicts == []
    stored = desk.session.scalars(select(HoldingsSnapshot).where(HoldingsSnapshot.as_of == LAST))
    assert len({h.security_id for h in stored}) == 2


SWDA, EUNL, IWDA = (
    replace(BY_ISIN, currency=currency, symbol=symbol, name=symbol)
    for currency, symbol in (("USD", "SWDA"), ("EUR", "EUNL"), ("EUR", "IWDA"))
)


@pytest.mark.parametrize("dollars", ["same file", "stored", "others hold"])
def test_listings_of_one_isin_in_one_currency_are_told_apart_by_their_symbols(
    desk: Desk, dollars: str
) -> None:
    """Another listing has the ISIN, so each of these is its own security."""
    if dollars != "same file":
        desk.load(desk.first if dollars == "stored" else desk.second, SWDA)
    rows = [SWDA, EUNL, IWDA] if dollars == "same file" else [EUNL, IWDA]
    facts = desk.facts()
    service, imp_id = desk.stage(desk.first, *rows, day=LAST)
    assert service.preview(imp_id).conflicts == [] and desk.facts() == facts
    service.commit(imp_id)
    stored = desk.session.scalars(select(HoldingsSnapshot).where(HoldingsSnapshot.as_of == LAST))
    assert len({h.security_id for h in stored}) == len(rows)
    desk.session.commit()
    rebuild(desk.session, desk.settings)


@pytest.mark.parametrize("rows", [(EUNL, IWDA), (EUNL, IWDA, SWDA)])
def test_listings_that_all_get_the_isin_are_one_twice(
    desk: Desk, rows: tuple[SecurityRef, ...]
) -> None:
    """Nothing tells tik that the second one isn't the security that has the ISIN."""
    service, imp_id = desk.stage(desk.first, *rows)
    facts = desk.facts()
    [conflict] = service.preview(imp_id).conflicts
    # It isn't stored, so there is nothing to link to.
    assert conflict.params == {"security_name": "EUNL"}
    assert conflict.code == "security_twice" and desk.facts() == facts


def test_a_replaced_currency_beside_the_accepted_one_is_refused_and_says_why(desk: Desk) -> None:
    """#204: the portfolio's earlier report in the replaced currency is on the security, so a
    listing of its own for the next one would split the holding."""
    desk.load(desk.first, BOTH)
    desk.load(desk.second, replace(BOTH, currency="USD"))
    desk.answer()
    facts, asked = desk.facts(), desk.open()
    service, imp_id = desk.stage(desk.first, SWDA, BY_ISIN, day=LAST)
    [conflict] = service.preview(imp_id).conflicts
    assert conflict.code == "currencies_joined"
    assert conflict.params["security_id"] == desk.number().id
    assert (conflict.params["stored"], conflict.params["reported"]) == ("USD", "ILS")
    with pytest.raises(ImportError_, match="decided that the two are one security"):
        service.commit(imp_id)
    desk.session.rollback()
    assert (desk.facts(), desk.open()) == (facts, asked)


@pytest.mark.parametrize("rows", [(SWDA, BY_ISIN), (BY_ISIN, SWDA)])
def test_a_first_file_with_the_accepted_and_the_replaced_currency_has_two_listings(
    desk: Desk, rows: tuple[SecurityRef, ...]
) -> None:
    """#204, for a portfolio without earlier reports in the replaced currency."""
    desk.load(desk.first, BOTH)
    desk.load(desk.second, replace(BOTH, currency="USD"))
    desk.answer()
    other = Portfolio(name="Third")
    desk.session.add(other)
    desk.session.commit()
    facts = desk.facts()
    for day in (LAST, date(2025, 9, 30)):
        assert desk.load(other, *rows, day=day).conflicts == []
    both = securities_of(desk, other)
    [listing] = both - {desk.number().id}
    security = desk.session.get_one(Security, listing)
    assert (security.currency, security.isin) == ("ILS", None)
    assert len(both) == 2 and desk.facts()[: len(facts)] == facts
    # Each alone goes on where it was.
    desk.load(other, BY_ISIN, day=date(2025, 10, 31))
    assert [s for _, s in where(desk)].count(listing) == 3
    rebuild_changes_nothing(desk)


def with_trades(
    desk: Desk, trades: list[SecurityRef], held: list[SecurityRef]
) -> tuple[ImportService, int]:
    """A report with both, as Interactive Brokers' is."""
    service, imp_id = desk.stage(desk.first, *trades, trades=True)
    data = f"report {next(desk.numbers) - 1}".encode()
    read = desk.reports[data]

    def both() -> ParseResult:
        result = read()
        result.as_of = DAY
        result.holdings = [ParsedHolding(i, r, D(10), {}, price=D(100)) for i, r in enumerate(held)]
        return result

    desk.reports[data] = both
    desk.session.get_one(Import, imp_id).as_of = DAY
    desk.session.commit()
    return service, imp_id


def test_a_files_trades_are_tried_before_its_holdings(desk: Desk) -> None:
    """The dollar trade takes the ISIN, so the two positions in euros are two listings."""
    service, imp_id = with_trades(desk, [SWDA], [EUNL, IWDA])
    assert service.preview(imp_id).conflicts == []
    service.commit(imp_id)
    assert len(desk.held(desk.first)) == 2


def test_a_files_trades_dont_hide_a_security_twice(desk: Desk) -> None:
    service, imp_id = with_trades(desk, [EUNL], [EUNL, IWDA])
    assert [c.code for c in service.preview(imp_id).conflicts] == ["security_twice"]


@pytest.mark.parametrize(
    "error", [ImportError_("no"), OperationalError("update", {}, Exception("deadlock"))]
)
def test_a_try_that_fails_for_another_reason_says_nothing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    service, imp_id = desk.stage(desk.first, EUNL, IWDA)
    facts = desk.facts()

    def fail(*args: object) -> None:
        service._held[7] = True
        raise error

    monkeypatch.setattr(service, "_write_snapshot", fail)
    assert service.preview(imp_id).conflicts == [] and desk.facts() == facts
    assert 7 not in service._held


def test_the_preview_leaves_nothing_of_what_it_tries(desk: Desk) -> None:
    """Also where the rows would merge two stored securities."""
    two_stored(desk)
    service, imp_id = desk.stage(desk.first, BY_ISIN, BOTH, day=LAST)
    desk.session.commit()
    before = desk.facts()
    held = desk.held(desk.first)
    assert [c.code for c in service.preview(imp_id).conflicts] == ["security_twice"]
    assert (desk.facts(), desk.held(desk.first)) == (before, held)
    desk.session.rollback()
    assert (desk.facts(), desk.held(desk.first)) == (before, held)


@pytest.mark.parametrize("flip", [False, True])
def test_a_number_and_an_isin_that_wait_for_an_admin_are_not_one_twice(
    desk: Desk, flip: bool
) -> None:
    """Others hold the one with the ISIN: the number is its own security meanwhile."""
    desk.load(desk.second, BY_ISIN)
    rows = (BY_ISIN, BOTH) if flip else (BOTH, BY_ISIN)
    assert desk.load(desk.first, *rows).conflicts == []
    assert len(desk.held(desk.first)) == 2


def test_the_currency_a_file_settles_doesnt_depend_on_which_rows_it_already_had(
    desk: Desk,
) -> None:
    """The rows a file shares with an earlier one are written first."""
    in_dollars = replace(IN_DOLLARS, currency_stated=False)
    desk.load(desk.first, in_dollars, trades=True)
    desk.number().currency, desk.number().currency_source = None, None
    desk.session.commit()
    preview = desk.load(desk.first, BY_NUMBER, IN_DOLLARS, trades=True)
    [note] = preview.warnings
    assert (note.code, note.params["first"]) == ("two_currencies", "ILS")
    assert desk.number().currency == "ILS" and desk.open() == [(ClaimField.CURRENCY, "USD")]


def test_two_currencies_of_a_security_others_hold_are_both_asked_about(desk: Desk) -> None:
    desk.load(desk.second, replace(BY_NUMBER, currency=None, currency_stated=False))
    before = desk.facts()
    preview = desk.load(desk.first, BY_NUMBER, IN_DOLLARS, trades=True)
    assert codes(preview) == ["security_checked", "two_currencies"]
    assert desk.facts() == before
    assert sorted(desk.open()) == [(ClaimField.CURRENCY, "ILS"), (ClaimField.CURRENCY, "USD")]
    assert desk.open(desk.second) == []


def test_each_file_is_read_once_however_many_securities_conflict(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    both = [BY_NUMBER, replace(BY_NUMBER, key="2222222", name="Other fund")]
    desk.load(desk.first, *(replace(r, currency=None, currency_stated=False) for r in both))
    for r in both:
        desk.number(r.key).currency = "USD"
        desk.number(r.key).currency_source = CurrencySource.REPORT
    service, imp_id = desk.stage(desk.first, *both, day=LAST)
    parse, read = service._parse, []

    def counted(imp: Import) -> ParseResult:
        read.append(imp.id)
        return parse(imp)

    monkeypatch.setattr(service, "_parse", counted)
    assert codes(service.preview(imp_id)) == ["security_checked"] * 2
    assert len(read) == len(set(read)) == 2


def test_a_blocked_file_of_another_account_is_looked_at_again(desk: Desk) -> None:
    desk.load(desk.first, IN_DOLLARS, account="1")
    service, imp_id = desk.stage(desk.first, BY_NUMBER, day=LAST, account="2")
    waiting = desk.session.get_one(Import, imp_id)
    [conflict] = service.preview(imp_id).conflicts
    waiting.preview_json, waiting.preview_due = {"conflicts": [{"code": conflict.code}]}, None
    desk.session.commit()
    desk.load(desk.first, replace(BY_NUMBER, key="2222222"), account="1")
    desk.session.expire_all()
    assert waiting.preview_due is not None and service.preview(imp_id).conflicts == []
    waiting.preview_json, waiting.preview_due = {"conflicts": []}, None
    desk.session.commit()
    desk.load(desk.first, replace(BY_NUMBER, key="2222222"), day=NEXT, account="1")
    desk.session.expire_all()
    assert waiting.preview_due is None


def test_a_report_that_cant_be_read_may_state_the_currency(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    dollars_no_rows_state(desk, desk.second)
    service, imp_id = desk.stage(desk.first, BY_NUMBER, day=LAST)
    read = service.raw.get
    new = desk.session.get_one(Import, imp_id).raw_path

    def get(key: str) -> bytes:
        if key != new:
            raise FileNotFoundError(key)
        return read(key)

    monkeypatch.setattr(service.raw, "get", get)
    assert [c.code for c in service.preview(imp_id).conflicts] == ["currency_conflict"]


def test_the_importers_value_while_a_currency_is_checked_and_after(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, replace(BY_NUMBER, currency="USD"))
    fund = desk.number()

    def doubts(p: Portfolio) -> list[tuple[str, int | None]]:
        market = Market(desk.session, p.id)
        market.value(fund.id, D(10), DAY, "ILS")
        return [(v.kind, v.security_id) for v in market.approximate_values()
                if v.kind == "currency_checked"]  # fmt: skip

    # 10 units at 100, in the stored shekels: uncertain, for the importer only.
    assert desk.value(desk.second, fund) == 1000 == desk.value(desk.first, fund)
    assert doubts(desk.second) == [("currency_checked", fund.id)] and doubts(desk.first) == []
    market = Market(desk.session, desk.second.id)
    with market.unrecorded():
        market.quote(fund.id, DAY)
    assert market.approximate_values() == []
    claim_id = desk.answer()
    assert desk.value(desk.second, fund) == 3500 and doubts(desk.second) == []
    # The reports that stated shekels say so again: decided already, so no question, no block.
    later = desk.load(desk.first, BY_NUMBER, day=date(2025, 7, 31))
    assert codes(later) == ["currency_kept"] and desk.open() == [] and not later.conflicts
    assert fund.currency == "USD" and [c.id for c in claims.answered(desk.session)] == [claim_id]
    claims.undo(desk.session, claim_id)
    assert (fund.currency, fund.currency_source) == ("ILS", CurrencySource.REPORT)
    desk.session.commit()
    desk.answer(accept=False)
    assert desk.value(desk.second, fund) == 1000 and doubts(desk.second) == []


def test_a_currency_the_admin_overruled_is_said_only_to_who_reported_it(desk: Desk) -> None:
    def overruled() -> list[dict[int, list[str]]]:
        portfolios = (desk.first, desk.second)
        return [claims.overruled_currencies(desk.session, p.id) for p in portfolios]

    in_dollars = replace(BY_NUMBER, currency="USD")
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, replace(in_dollars, symbol="FND"))
    fund = desk.number()
    by_field = {c.field: c.id for c in claims.open_claims(desk.session)}
    claims.keep(desk.session, by_field[ClaimField.SYMBOL], None, None)
    desk.session.commit()
    assert overruled() == [{}, {}]  # still asked; a symbol the admin refused isn't a currency
    kept = desk.answer(accept=False)
    assert overruled() == [{}, {fund.id: ["USD"]}]
    # No doubt about the value: it is the admin's decision.
    assert claims.currencies_in_doubt(desk.session, desk.second.id) == set()
    rebuild(desk.session, desk.settings)
    assert overruled() == [{}, {fund.id: ["USD"]}]
    # Asked again, it isn't decided; accepted, the stored currency is the one the report states.
    claims.undo(desk.session, kept)
    desk.session.commit()
    assert overruled() == [{}, {}]
    desk.answer()
    assert fund.currency == "USD" and overruled() == [{}, {}]
    # Now a report of the other portfolio states the currency that was replaced.
    desk.load(desk.first, BY_NUMBER, day=date(2025, 7, 31))
    assert overruled() == [{fund.id: ["ILS"]}, {}]
    # It goes with the rows of the report that states it.
    desk.session.execute(
        delete(HoldingsSnapshot).where(HoldingsSnapshot.as_of == date(2025, 7, 31))
    )
    assert overruled() == [{}, {}]


def test_a_kept_currency_of_a_security_without_one_isnt_overruled(desk: Desk) -> None:
    desk.load(desk.first, replace(BY_NUMBER, currency=None, currency_stated=False))
    desk.load(desk.second, replace(BY_NUMBER, currency="USD"))
    desk.answer(accept=False)
    assert desk.number().currency is None
    assert claims.overruled_currencies(desk.session, desk.second.id) == {}


def test_an_unknown_currency_is_asked_only_when_a_report_states_it(desk: Desk) -> None:
    unknown = replace(BY_NUMBER, currency=None, currency_stated=False)
    desk.load(desk.first, unknown)
    assumed = desk.load(desk.second, replace(BY_NUMBER, currency="USD", currency_stated=False))
    assert codes(assumed) == [] and desk.open() == [] and desk.number().currency is None
    desk.load(desk.second, replace(BY_NUMBER, currency="USD"), day=date(2025, 7, 31))
    assert desk.open() == [(ClaimField.CURRENCY, "USD")] and desk.number().currency is None
    assert claims.currencies_in_doubt(desk.session, desk.second.id) == set()  # not valued at all
    claim_id = desk.answer()
    assert desk.number().currency == "USD"
    claims.undo(desk.session, claim_id)
    assert desk.number().currency is None


def test_a_currency_picked_by_hand_yields_only_for_the_only_holder(desk: Desk) -> None:
    desk.load(desk.first, replace(BY_NUMBER, currency=None, currency_stated=False))
    fund = desk.number()
    fund.currency, fund.currency_source = "EUR", CurrencySource.MANUAL
    desk.session.commit()
    preview = desk.load(desk.second, replace(BY_NUMBER, currency="USD"))
    assert codes(preview) == ["security_checked"] and fund.currency == "EUR"
    # The same currency stated by a report confirms the pick only where nobody else holds it.
    desk.load(desk.second, replace(BY_NUMBER, currency="EUR"), day=date(2025, 7, 31))
    assert fund.currency_source is CurrencySource.MANUAL


@pytest.mark.parametrize("by", [BY_NUMBER, BY_ISIN])
def test_a_shared_assumed_currency_gets_its_source_from_any_report(
    desk: Desk, by: SecurityRef
) -> None:
    in_dollars = replace(by, currency="USD")
    desk.load(desk.first, replace(in_dollars, currency_stated=False))
    [fund] = desk.session.scalars(select(Security))
    assert (fund.currency, fund.currency_source) == ("USD", None)
    # A report that only assumes the same currency, or states another, confirms nothing.
    desk.load(desk.second, replace(in_dollars, currency_stated=False))
    assert fund.currency_source is None
    if by is BY_NUMBER:
        desk.load(desk.second, by, day=date(2025, 7, 31))
        assert fund.currency_source is None and desk.open() == [(ClaimField.CURRENCY, "ILS")]
        desk.answer(accept=False)
    before = desk.facts()
    preview = desk.load(desk.second, in_dollars, day=date(2025, 8, 31))
    assert codes(preview) == [] and not preview.conflicts and desk.open() == []
    # Only the source changed.
    [old], [new] = before, desk.facts()
    assert new == (*old[:6], CurrencySource.REPORT, old[7])


def test_a_refresh_drops_another_funds_prices_once_any_report_states_the_currency(
    desk: Desk,
) -> None:
    in_dollars = replace(BY_NUMBER, currency="USD")
    desk.load(desk.first, replace(in_dollars, currency_stated=False))
    fund = desk.number()
    desk.session.add(Price(security_id=fund.id, date=DAY, source=PriceSource.FUNDER,
                           close=D("101.25"), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    desk.session.commit()
    from_funder = select(Price.security_id).where(Price.source == PriceSource.FUNDER)
    drop_other_funds_rows(desk.session, RefreshReport())
    assert len(desk.session.scalars(from_funder).all()) == 1  # only assumed: they wait
    desk.load(desk.second, in_dollars)
    drop_other_funds_rows(desk.session, RefreshReport())
    assert desk.session.scalars(from_funder).all() == []


def test_a_shared_symbol_keeps_its_assumed_currency_unsourced(desk: Desk) -> None:
    """The source would keep the other holder's own file, whose cash is in another currency, off
    the security its earlier rows are on."""
    ticker = SecurityRef(key="FND", symbol="FND", currency="USD", price_unit=PriceUnit.MAJOR)
    in_shekels = replace(ticker, currency="ILS")
    desk.load(desk.first, ticker)
    desk.load(desk.second, replace(ticker, currency_stated=True))
    [fund] = desk.session.scalars(select(Security))
    assert (fund.currency, fund.currency_source) == ("USD", None)
    desk.load(desk.first, in_shekels, day=date(2025, 7, 31))
    assert desk.held(desk.first) == {fund.id}


def rows_of(desk: Desk, security: Security) -> int:
    found = select(HoldingsSnapshot).where(HoldingsSnapshot.security_id == security.id)
    return len(desk.session.scalars(found).all())


def test_a_number_of_a_security_others_hold_by_isin_is_its_own_until_accepted(desk: Desk) -> None:
    desk.load(desk.first, BY_ISIN)
    before = desk.facts()
    [theirs] = desk.held(desk.first)
    preview = desk.load(desk.second, BOTH)
    note = preview.warnings[0]
    assert codes(preview) == ["security_checked"]
    assert "security_id" not in note.params and "abroad" not in note  # nothing of the other's
    assert desk.facts()[:1] == before
    fund = desk.number()
    assert fund.isin is None and desk.held(desk.second) == {fund.id} != {theirs}
    # A file that names it by the number alone joins the same one: the importer's rows stay whole.
    desk.load(desk.second, BY_NUMBER, trades=True)
    assert desk.session.scalars(select(Transaction.security_id)).all() == [fund.id]
    assert desk.open() == [(ClaimField.ISIN, ISIN)]
    duplicate = desk.session.get_one(Security, theirs)
    assert claims.moves(desk.session, duplicate) == claims.Moves(0, 1, 0)
    # Accepted: one security, every row once.
    desk.answer()
    desk.session.expire_all()
    [merged] = desk.session.scalars(select(Security)).all()
    assert (merged.tase_number, merged.isin) == ("1111111", ISIN) and rows_of(desk, merged) == 2
    assert desk.held(desk.first) == desk.held(desk.second) == {merged.id}
    assert desk.value(desk.first, merged) == desk.value(desk.second, merged) == 1000
    # For good: not among the answers that can be changed back.
    claim = desk.session.scalars(select(SecurityClaim)).one()
    assert claim.final and claims.answered(desk.session) == []
    with pytest.raises(claims.CannotUndoError):
        claims.undo(desk.session, claim.id)
    # Both kinds of report find it from now on.
    desk.load(desk.first, BY_ISIN, day=date(2025, 7, 31))
    desk.load(desk.second, BOTH, day=date(2025, 7, 31))
    assert len(desk.facts()) == 1 and desk.open() == []


def test_two_stored_securities_merge_only_when_accepted(desk: Desk) -> None:
    desk.load(desk.first, BY_ISIN, account="1")
    desk.load(desk.first, BY_NUMBER, account="2")
    before = desk.facts()
    desk.load(desk.second, BOTH)
    assert desk.facts() == before and desk.held(desk.second) == {desk.number().id}
    desk.answer(accept=False)
    assert codes(desk.load(desk.second, BOTH, day=date(2025, 7, 31))) == []
    assert desk.facts() == before and desk.open() == []


REPORT, MANUAL = CurrencySource.REPORT, CurrencySource.MANUAL


def test_a_merge_gives_the_kind_it_said_whichever_is_the_bond(desk: Desk) -> None:
    """The one that stays decides, also when the one that goes is the bond; and an answer that was
    told another kind is refused."""
    desk.load(desk.first, replace(BY_ISIN, kind=SecurityKind.BOND))
    desk.load(desk.second, BOTH)
    claim, numbered = desk.claim(), desk.number()
    other = claims.merges_with(desk.session, numbered, claim)
    assert other is not None and other.kind is SecurityKind.BOND
    numbered.kind = SecurityKind.ETF
    desk.session.commit()
    assert claims.merged_kind(numbered, other) is SecurityKind.ETF
    for told in (None, "bond", "mutual_fund"):
        with pytest.raises(claims.ClaimChangedError):
            claims.accept(desk.session, claim.id, None, other.id, merges_as=told)
    claims.accept(desk.session, claim.id, None, other.id, merges_as="etf")
    desk.session.commit()
    [left] = desk.session.scalars(select(Security))
    assert (left.id, left.isin, left.kind) == (numbered.id, ISIN, SecurityKind.ETF)


@pytest.mark.parametrize(
    ("survivors", "duplicates", "merged"),
    [
        (None, REPORT, REPORT),
        (None, MANUAL, MANUAL),
        (MANUAL, REPORT, REPORT),
        (MANUAL, None, MANUAL),
        (REPORT, MANUAL, REPORT),
        (REPORT, None, REPORT),
        (None, None, None),
    ],
)
def test_a_merge_keeps_the_better_source_of_a_shared_currency(
    desk: Desk,
    survivors: CurrencySource | None,
    duplicates: CurrencySource | None,
    merged: CurrencySource | None,
) -> None:
    def assumed(ref: SecurityRef) -> SecurityRef:
        return replace(ref, currency="USD", currency_stated=False)

    desk.load(desk.first, assumed(BY_ISIN))
    desk.load(desk.second, assumed(BY_NUMBER))
    desk.load(desk.second, assumed(BOTH), day=date(2025, 7, 31))
    survivor = desk.number()
    [duplicate] = desk.session.scalars(select(Security).where(Security.isin == ISIN))
    survivor.currency_source, duplicate.currency_source = survivors, duplicates
    desk.session.commit()
    desk.answer()
    [fund] = desk.session.scalars(select(Security))
    assert (fund.tase_number, fund.isin) == ("1111111", ISIN)
    assert (fund.currency, fund.currency_source) == ("USD", merged)


@pytest.mark.parametrize("picked", [None, "assumed", "manual"])
def test_a_merge_never_hides_that_two_reports_state_two_currencies(
    desk: Desk, picked: str | None
) -> None:
    """The stored currency was stated of the security the import merges into the other one."""
    desk.load(desk.first, BY_ISIN, account="88")
    desk.load(desk.first, replace(BY_NUMBER, currency_stated=False))
    number = desk.number()
    number.currency = None if picked is None else "ILS"
    number.currency_source = MANUAL if picked == "manual" else None
    desk.session.commit()
    says = replace(BOTH, currency="USD")
    before = desk.facts()
    service, imp_id = desk.stage(desk.first, says, day=date(2025, 7, 31))
    preview = service.preview(imp_id)
    [conflict] = preview.conflicts
    assert conflict.code == "currency_conflict" and codes(preview) == []
    assert (conflict.params["stored"], conflict.params["reported"]) == ("ILS", "USD")
    with pytest.raises(ImportError_, match="can't commit"):
        service.commit(imp_id)
    desk.session.rollback()
    assert desk.facts() == before and number.isin is None


@pytest.mark.parametrize("picked", [None, "ILS"])
def test_a_merge_asks_about_a_currency_no_rows_state_any_more(
    desk: Desk, picked: str | None
) -> None:
    desk.load(desk.first, BY_ISIN, account="88")
    desk.load(desk.first, replace(BY_NUMBER, currency_stated=False))
    desk.load(desk.first, replace(BY_NUMBER, key="2222222"), account="88")
    desk.number().currency = picked
    desk.session.commit()
    preview = desk.load(desk.first, replace(BOTH, currency="USD"), day=NEXT)
    assert codes(preview) == ["security_checked"] and not preview.conflicts
    fund = desk.number()
    for _ in range(2):  # a rebuild changes nothing
        assert (fund.isin, fund.currency, fund.currency_source) == (ISIN, "ILS", REPORT)
        assert desk.open() == [(ClaimField.CURRENCY, "USD")]
        rebuild(desk.session, desk.settings)


@pytest.mark.parametrize("picked", [False, True])
def test_a_merge_midway_keeps_what_the_preview_decided(desk: Desk, picked: bool) -> None:
    """The merge gives the security that stays a stated currency, which a live report of it states
    too (it waits for an admin, or agrees with a pick): the question is still recorded."""
    desk.load(desk.second, replace(BY_NUMBER, currency=None, currency_stated=False))
    if picked:
        desk.number().currency, desk.number().currency_source = "ILS", MANUAL
        desk.session.commit()
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, replace(BY_NUMBER, key="3333333"))  # the second's rows go
    desk.load(desk.first, BY_ISIN, account="88")
    desk.load(desk.first, replace(BY_NUMBER, key="2222222"), account="88")
    assert desk.number().currency_source is (MANUAL if picked else None)
    preview = desk.load(desk.first, replace(BOTH, currency="USD"), day=NEXT)
    assert codes(preview) == ["security_checked"] and not preview.conflicts
    for _ in range(2):  # a rebuild changes nothing
        fund = desk.number()
        assert (fund.isin, fund.currency, fund.currency_source) == (ISIN, "ILS", REPORT)
        assert desk.open() == [(ClaimField.CURRENCY, "USD")]
        rebuild(desk.session, desk.settings)


def duplicate_asked_about_dollars(desk: Desk, kept: bool = True) -> None:
    """Both portfolios hold the security known by its ISIN, whose currency nobody knew: the
    second's report states dollars, the first's shekels. The admin took the shekels, and then
    (`kept`) answered that the dollars aren't it."""
    desk.load(desk.first, replace(BY_ISIN, currency=None, currency_stated=False), account="88")
    desk.load(desk.second, replace(BY_ISIN, currency="USD"), account="99")
    desk.load(desk.first, BY_ISIN, account="88")
    [shekels] = [c for c in claims.open_claims(desk.session) if c.value == "ILS"]
    claims.accept(desk.session, shekels.id, None, None)
    desk.session.commit()
    assert desk.open() == [(ClaimField.CURRENCY, "USD")]
    if kept:
        desk.answer(accept=False)


@pytest.mark.parametrize("picked", [None, "assumed", "stated"])
@pytest.mark.parametrize("kept", [True, False])
@pytest.mark.parametrize("shared", [True, False])
def test_a_merge_knows_what_was_asked_about_the_duplicate(
    desk: Desk, shared: bool, kept: bool, picked: str | None
) -> None:
    """By an admin while another portfolio holds it, or by the only holder left."""
    duplicate_asked_about_dollars(desk, kept)
    if not shared:
        desk.load(desk.second, replace(BY_NUMBER, key="2222222"), account="99")
    currency = "ILS" if picked else None
    desk.load(desk.first, replace(BY_NUMBER, currency=currency, currency_stated=picked == "stated"))
    preview = desk.load(desk.first, replace(BOTH, currency="USD"), day=NEXT, admin=shared)
    said = "currency_kept" if kept else "security_checked"
    assert codes(preview) == [*(["securities_merge_for_all"] if shared else []), said]
    assert not preview.conflicts
    if kept:
        assert (preview.warnings[-1].params["stored"], str(preview.warnings[-1])) == (
            "ILS",
            "Fund: the report says USD; keeping ILS, as the administrator decided",
        )
    for _ in range(2):  # a rebuild keeps the security and its question as they are
        fund = desk.number()
        assert (fund.isin, fund.currency, fund.currency_source) == (ISIN, "ILS", REPORT)
        assert desk.open() == ([] if kept else [(ClaimField.CURRENCY, "USD")])
        rebuild(desk.session, desk.settings)


@pytest.mark.parametrize("shared", [True, False])
@pytest.mark.parametrize("duplicates", [None, MANUAL])
@pytest.mark.parametrize("survivors", [None, "assumed", MANUAL, REPORT])
def test_an_answer_counts_also_where_no_report_stated_the_duplicates_currency(
    desk: Desk, survivors: str | None, duplicates: CurrencySource | None, shared: bool
) -> None:
    """Dollars were kept out of a duplicate whose currency is unknown, or was picked by hand."""
    desk.load(desk.first, replace(BY_ISIN, currency=None, currency_stated=False), account="88")
    desk.load(desk.second, replace(BY_ISIN, currency="USD"), account="99")
    desk.answer(accept=False)
    if duplicates:
        [duplicate] = desk.session.scalars(select(Security))
        duplicate.currency, duplicate.currency_source = "ILS", duplicates
    if not shared:
        desk.load(desk.second, replace(BY_NUMBER, key="2222222"), account="99")
    desk.load(desk.first, replace(BY_NUMBER, currency="ILS" if survivors else None,
                                  currency_stated=survivors == REPORT))  # fmt: skip
    if survivors == MANUAL:
        desk.number().currency_source = MANUAL
    desk.session.commit()
    preview = desk.load(desk.first, replace(BOTH, currency="USD"), day=NEXT, admin=shared)
    known = bool(survivors or duplicates)  # nothing is kept where neither has a currency
    merges = ["securities_merge_for_all"] if shared else []
    # The second portfolio's security had no currency, and gets the other one's.
    gains = ["merge_changes_for_all"] if shared and survivors and not duplicates else []
    assert codes(preview) == [*merges, *(["currency_kept"] if known else []), *gains]
    assert not preview.conflicts and desk.open() == []
    fund = desk.number()
    assert (fund.isin, fund.currency) == (ISIN, "ILS" if known else None)
    if known:
        assert preview.warnings[len(merges)].params["stored"] == "ILS"


def test_an_answer_about_the_duplicate_settles_the_same_question_about_the_other(
    desk: Desk,
) -> None:
    duplicate_asked_about_dollars(desk)
    desk.load(desk.first, replace(BY_NUMBER, currency=None, currency_stated=False))
    desk.load(desk.second, IN_DOLLARS)
    assert desk.open() == [(ClaimField.CURRENCY, "USD")]
    preview = desk.load(desk.first, replace(BOTH, currency="USD"), day=NEXT, admin=True)
    assert codes(preview) == ["securities_merge_for_all", "currency_kept", "merge_changes_for_all"]
    merge, _, gains = preview.warnings  # each names both securities, with their ids
    assert all(isinstance(n.params["other_id"], int) for n in (merge, gains))
    assert merge.params["other_id"] != merge.params["security_id"]
    assert preview.warnings[-1].params["value"] == "ILS"  # the number had no currency
    assert desk.number().currency == "ILS" and desk.open() == []


@pytest.mark.parametrize("source", [None, MANUAL])
def test_an_admins_merge_asks_about_two_stated_currencies(
    desk: Desk, source: CurrencySource | None
) -> None:
    desk.load(desk.second, BY_ISIN)
    desk.load(desk.first, replace(BY_NUMBER, currency_stated=False))
    desk.number().currency_source = source
    desk.session.commit()
    says = replace(BOTH, currency="USD")
    preview = desk.load(desk.first, says, day=date(2025, 7, 31), admin=True)
    assert codes(preview) == ["securities_merge_for_all", "security_checked"]
    assert not preview.conflicts and desk.open() == [(ClaimField.CURRENCY, "USD")]
    [fund] = desk.session.scalars(select(Security))
    assert (fund.isin, fund.currency, fund.currency_source) == (ISIN, "ILS", REPORT)


def test_a_merge_lets_a_refresh_drop_another_funds_prices(desk: Desk) -> None:
    """Through the only holder's own import, which says no currency itself."""
    desk.load(desk.first, replace(BY_ISIN, currency="USD"), account="88")
    in_dollars = replace(BOTH, currency="USD", currency_stated=False)
    desk.load(desk.first, replace(in_dollars, isin=None))
    desk.session.add(Price(security_id=desk.number().id, date=DAY, source=PriceSource.FUNDER,
                           close=D("101.25"), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    desk.session.commit()
    from_funder = select(Price.security_id).where(Price.source == PriceSource.FUNDER)
    drop_other_funds_rows(desk.session, RefreshReport())
    assert len(desk.session.scalars(from_funder).all()) == 1
    desk.load(desk.first, in_dollars, day=date(2025, 7, 31))
    [fund] = desk.session.scalars(select(Security))
    assert (fund.currency, fund.currency_source) == ("USD", REPORT)
    drop_other_funds_rows(desk.session, RefreshReport())
    assert desk.session.scalars(from_funder).all() == []


def test_a_merge_an_account_contradicts_is_refused(desk: Desk) -> None:
    desk.load(desk.first, BY_ISIN, BY_NUMBER)  # one account holds both on one day
    desk.load(desk.second, BOTH)
    with pytest.raises(MergeConflictError):
        desk.answer()
    desk.session.rollback()
    assert len(desk.facts()) == 2 and desk.open() == [(ClaimField.ISIN, ISIN)]


def test_the_question_is_checked_again_when_answered(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BOTH)
    claim = desk.claim()
    # Shown as filling in an ISIN; meanwhile another security came with it: now a merge.
    desk.load(desk.first, BY_ISIN, account="2")
    with pytest.raises(claims.ClaimChangedError):
        claims.accept(desk.session, claim.id, None, None)
    with pytest.raises(claims.ClaimChangedError):
        claims.keep(desk.session, claim.id, "something else", None)
    desk.answer()
    for gone in (claim.id, 999):
        with pytest.raises(claims.ClaimClosedError):
            claims.accept(desk.session, gone, ISIN, None)
    with pytest.raises(claims.ClaimClosedError):
        claims.undo(desk.session, 999)


def test_another_listing_is_never_a_question(desk: Desk) -> None:
    desk.load(desk.first, replace(BY_ISIN, currency="USD"))
    preview = desk.load(desk.second, BOTH)  # the same ISIN in shekels: two listings
    assert codes(preview) == [] and desk.open() == [] and desk.number().isin is None


def test_who_holds_it_is_read_at_the_commit(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    service, imp_id = desk.stage(desk.first, BOTH, day=date(2025, 7, 31))
    seen = service.preview(imp_id)
    assert codes(seen) == []
    desk.load(desk.second, BY_NUMBER)
    assert not service.preview(imp_id).still_as_seen(seen.token)  # the app shows it again
    service.commit(imp_id)
    assert desk.number().isin is None and desk.open(desk.first) == [(ClaimField.ISIN, ISIN)]


def test_a_question_goes_with_the_report_that_asked_it(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    service, imp_id = desk.stage(desk.second, BOTH)
    service.preview(imp_id)
    service.discard(imp_id)
    assert desk.open() == []  # a preview asks nothing
    desk.load(desk.second, BOTH)
    desk.load(desk.second, replace(BY_NUMBER, symbol="FND"), day=date(2025, 7, 31))
    assert desk.open() == [(ClaimField.ISIN, ISIN), (ClaimField.SYMBOL, "FND")]
    desk.load(desk.second, BY_NUMBER)  # the same day's holdings again, without the ISIN
    assert desk.open() == [(ClaimField.SYMBOL, "FND")]


def test_two_portfolios_that_say_the_same_ask_once(desk: Desk) -> None:
    third = Portfolio(name="Third")
    desk.session.add(third)
    desk.session.commit()
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BOTH)
    desk.load(third, BOTH)
    assert desk.open() == desk.open(third) == desk.open(desk.second) == [(ClaimField.ISIN, ISIN)]
    assert len(desk.session.scalars(select(SecurityClaimSource)).all()) == 2


@pytest.mark.parametrize("says", [c[0] for c in CHANGES[:2]])
def test_an_admins_import_says_it_changes_the_security_for_everyone(
    desk: Desk, says: SecurityRef
) -> None:
    desk.load(desk.first, BY_NUMBER)
    preview = desk.load(desk.second, says, admin=True)
    assert codes(preview) == ["security_changes_for_all"] and preview.replaces_rows
    assert desk.open() == [] and (desk.number().isin or desk.number().symbol)


BOND = replace(BY_NUMBER, kind=SecurityKind.BOND)


def test_only_an_admins_import_makes_a_security_others_hold_a_bond(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    before = desk.facts()
    preview = desk.load(desk.second, BOND)
    assert codes(preview) == ["security_checked"] and desk.facts() == before
    assert (preview.warnings[0].params["field"], preview.warnings[0].params["value"]) == (
        "kind", "bond"
    )  # fmt: skip
    assert desk.open() == desk.open(desk.second) == [(ClaimField.KIND, "bond")]
    assert desk.open(desk.first) == []
    preview = desk.load(desk.second, BOND, admin=True, day=date(2025, 7, 31))
    assert codes(preview) == ["security_changes_for_all"] and preview.replaces_rows
    assert preview.warnings[0].params["field"] == "kind"
    assert preview.warnings[0].params["value"] == "bond"
    assert desk.number().kind is SecurityKind.BOND
    assert desk.open() == []
    # Said once: it is a bond now.
    assert codes(desk.load(desk.second, BOND, admin=True, day=date(2025, 8, 31))) == []


def test_an_admins_merge_into_a_bond_says_the_kind_changes_too(desk: Desk) -> None:
    desk.load(desk.first, BY_ISIN)
    desk.load(desk.second, BY_NUMBER)
    preview = desk.load(desk.second, replace(BOND, isin=ISIN), admin=True, day=date(2025, 7, 31))
    assert codes(preview) == ["securities_merge_for_all", "security_changes_for_all"]
    assert desk.number().kind is SecurityKind.BOND
    assert desk.held(desk.first) == {desk.number().id}


def two_to_merge(
    desk: Desk,
    holders: str,
    symbols: tuple[str | None, str | None] = (None, ISIN),
    currencies: tuple[str | None, str | None] = ("ILS", "ILS"),
) -> None:
    """The security with the number (first in each pair) and its duplicate with the ISIN, with the
    others' portfolio (the second) holding one or both of them, as `holders` says."""
    desk.load(desk.second if "number" in holders else desk.first, BY_NUMBER)
    desk.load(desk.second if "isin" in holders else desk.first, BY_ISIN, account="88")
    [duplicate] = desk.session.scalars(select(Security).where(Security.isin == ISIN))
    for security, symbol, currency in zip(
        (desk.number(), duplicate), symbols, currencies, strict=True
    ):
        security.symbol, security.currency, security.currency_source = symbol, currency, None
    desk.session.commit()


def merged_facts(
    desk: Desk, says: SecurityRef
) -> tuple[list[tuple[str, object, object]], Security]:
    """What the admin's preview says changes for everyone, and the security the merge leaves."""
    preview = desk.load(desk.first, says, day=NEXT, admin=True, account="66")
    said = [(w.code, w.params["field"], w.params["value"]) for w in preview.warnings
            if "field" in w.params]  # fmt: skip
    desk.session.expire_all()
    [left] = desk.session.scalars(select(Security))
    return said, left


HOLDERS = ["number", "isin", "number and isin", "nobody"]


@pytest.mark.parametrize("holders", HOLDERS)
@pytest.mark.parametrize("reports", [None, "FND"])
@pytest.mark.parametrize("duplicates", [ISIN, "DUP"])
@pytest.mark.parametrize("survivors", [None, "SRV"])
def test_an_admins_merge_names_the_symbol_others_get(
    desk: Desk, survivors: str | None, duplicates: str, reports: str | None, holders: str
) -> None:
    two_to_merge(desk, holders, symbols=(survivors, duplicates))
    said, left = merged_facts(desk, replace(BOTH, symbol=reports))
    real = duplicates if duplicates != ISIN else None  # the ISIN only stood in for one
    assert left.symbol == (survivors or real or reports)
    before = {"number": survivors, "isin": duplicates}
    changes = any(k in holders and v != left.symbol for k, v in before.items())
    code = "merge_changes_for_all" if survivors or real else "security_changes_for_all"
    assert said == ([(code, "symbol", left.symbol)] if changes and left.symbol else [])


@pytest.mark.parametrize("holders", HOLDERS)
@pytest.mark.parametrize("reports", [(None, False), ("USD", False), ("ILS", True)])
@pytest.mark.parametrize("duplicates", [None, "ILS"])
@pytest.mark.parametrize("survivors", [None, "ILS"])
def test_an_admins_merge_names_the_currency_others_get(
    desk: Desk,
    survivors: str | None,
    duplicates: str | None,
    reports: tuple[str | None, bool],
    holders: str,
) -> None:
    two_to_merge(desk, holders, currencies=(survivors, duplicates))
    currency, stated = reports
    said, left = merged_facts(desk, replace(BOTH, currency=currency, currency_stated=stated))
    assert left.currency == (survivors or duplicates or currency)
    before = {"number": survivors, "isin": duplicates}
    changes = any(k in holders and v != left.currency for k, v in before.items())
    # The report's own, where it says so and the security with the number had none.
    gives = survivors is None and (stated or duplicates is None)
    code = "security_changes_for_all" if gives else "merge_changes_for_all"
    assert said == ([(code, "currency", left.currency)] if changes else [])


def test_a_file_that_states_and_assumes_a_currency_names_the_one_stored(desk: Desk) -> None:
    """Its first row only assumes one, so there the merge's stands; its second states another."""
    two_to_merge(desk, "number", currencies=(None, "ILS"))
    states = replace(BOTH, currency="USD")
    preview = desk.load(desk.first, replace(states, currency_stated=False), states, day=NEXT,
                        admin=True, trades=True, account="66")  # fmt: skip
    said = [w.params["value"] for w in preview.warnings if w.params.get("field") == "currency"]
    assert said == [desk.number().currency] == ["USD"]


def test_a_symbol_after_a_merge_without_one_is_filled_in(desk: Desk) -> None:
    two_to_merge(desk, "nobody")
    assert merged_facts(desk, BOTH)[1].symbol is None  # not the ISIN
    desk.load(desk.first, replace(BOTH, symbol="FND"), day=LAST, account="66")
    assert desk.number().symbol == "FND"


REAL = replace(BOTH, symbol="FND")
BY_ISIN_REAL = replace(BY_ISIN, symbol="FND")


def isin_for_a_symbol(desk: Desk, *others: Portfolio, numbered: bool = True) -> Security:
    """The first portfolio's security, stored by its ISIN without a symbol, so with the ISIN in
    the symbol's place, and with its TASE number since (`numbered`); then the others' too."""
    desk.load(desk.first, BY_ISIN)
    if numbered:
        desk.load(desk.first, BOTH, day=JULY)
    for other in others:
        desk.load(other, BY_ISIN)
    [fund] = desk.session.scalars(select(Security))
    assert (fund.isin, fund.symbol) == (ISIN, ISIN) and (fund.tase_number is not None) == numbered
    return fund


def found_by_its_isin(desk: Desk, fund: Security) -> None:
    """A new report that names the security by its ISIN alone is on it, and asks nothing."""
    other = third(desk)
    assert codes(desk.load(other, BY_ISIN, trades=True)) == []
    assert codes(desk.load(other, BY_ISIN)) == []
    assert desk.held(other) == {fund.id} and len(desk.facts()) == 1


@pytest.mark.parametrize("numbered", [True, False])
@pytest.mark.parametrize("says", [REAL, BY_ISIN_REAL])
def test_the_only_holders_symbol_replaces_an_isin_in_its_place(
    desk: Desk, says: SecurityRef, numbered: bool
) -> None:
    fund = isin_for_a_symbol(desk, numbered=numbered)
    assert codes(desk.load(desk.first, says, day=LAST)) == [] and desk.open() == []
    assert (fund.isin, fund.symbol) == (ISIN, "FND")
    # The next report's symbol doesn't replace a real one.
    desk.load(desk.first, replace(says, symbol="FNDX"), day=LAST)
    assert fund.symbol == "FND" and desk.open() == []
    found_by_its_isin(desk, fund)
    rebuild(desk.session, desk.settings)
    assert fund.symbol == "FND" and len(desk.facts()) == 1


def test_a_symbol_for_an_isin_in_its_place_waits_while_others_hold_the_security(
    desk: Desk,
) -> None:
    fund = isin_for_a_symbol(desk, desk.second)
    before = desk.facts()
    preview = desk.load(desk.first, REAL, day=LAST)
    assert codes(preview) == ["security_checked"] and desk.facts() == before
    assert desk.open() == desk.open(desk.first) == [(ClaimField.SYMBOL, "FND")]
    # The question says that no symbol is stored, not that the ISIN is one.
    assert claims.stored_value(fund, ClaimField.SYMBOL) is None
    claim_id = desk.answer()
    assert fund.symbol == "FND" and desk.open() == []
    claims.undo(desk.session, claim_id)
    desk.session.commit()
    assert desk.facts() == before and desk.open() == [(ClaimField.SYMBOL, "FND")]
    desk.answer(accept=False)
    desk.load(desk.first, REAL, day=date(2025, 9, 30))
    assert desk.facts() == before and desk.open() == []
    claims.undo(desk.session, claim_id)
    desk.answer()
    found_by_its_isin(desk, fund)


def test_an_admins_symbol_for_an_isin_in_its_place_is_said_to_change_for_everyone(
    desk: Desk,
) -> None:
    fund = isin_for_a_symbol(desk, desk.second)
    preview = desk.load(desk.first, REAL, day=LAST, admin=True)
    [note] = preview.warnings
    assert note.code == "security_changes_for_all" and preview.replaces_rows
    assert (note.params["field"], note.params["value"]) == ("symbol", "FND")
    assert fund.symbol == "FND" and desk.open() == []
    found_by_its_isin(desk, fund)


@pytest.mark.parametrize("admin", [True, False])
def test_an_isin_that_a_report_gives_as_the_symbol_isnt_one(desk: Desk, admin: bool) -> None:
    isin_for_a_symbol(desk, desk.second)
    before = desk.facts()
    for day, says in ((LAST, BOTH), (date(2025, 9, 30), BY_NUMBER)):
        preview = desk.load(desk.first, replace(says, symbol=ISIN), day=day, admin=admin)
        assert codes(preview) == []
    assert desk.facts() == before and desk.open() == []


def test_an_isin_asked_about_as_the_symbol_is_settled_once_it_is_known(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, replace(BY_NUMBER, symbol=ISIN))
    assert desk.open() == [(ClaimField.SYMBOL, ISIN)]  # (nothing says it is an ISIN)
    desk.load(desk.first, BOTH, day=JULY, admin=True)
    assert desk.number().isin == ISIN and desk.open() == []


@pytest.mark.parametrize("real", ["FND", None])
def test_a_merge_into_a_listing_with_the_isin_for_a_symbol_takes_the_real_one(
    desk: Desk, real: str | None
) -> None:
    """The listing of its own (no ISIN, so stored with it as the symbol) is the one that stays."""
    desk.load(desk.first, replace(BY_ISIN, currency="USD", symbol=real))
    desk.load(desk.second, BY_ISIN)
    own = desk.session.scalars(select(Security).where(Security.isin.is_(None))).one()
    assert own.symbol == ISIN
    [duplicate] = desk.session.scalars(select(Security).where(Security.isin == ISIN))
    merge_security(desk.session, duplicate, own)
    own.isin = ISIN
    desk.session.commit()
    assert own.symbol == (real or ISIN) and claims.stored_value(own, ClaimField.SYMBOL) == real


def test_an_account_is_still_matched_by_the_isin_once_the_symbol_is_known(desk: Desk) -> None:
    isin_for_a_symbol(desk, numbered=False)
    desk.load(desk.first, BY_ISIN_REAL, day=LAST)
    [account] = desk.session.scalars(select(Account))
    for quantities in (None, {ISIN: D(10)}):
        [match] = match_holdings(desk.session, desk.first.id, Institution.OTSAR, {ISIN}, quantities)
        assert match.account_id == account.id and match.confident
        assert match.method == ("quantities" if quantities else "securities")


def test_a_bonds_new_holder_is_checked_at_the_commit(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    service, imp_id = desk.stage(desk.first, BOND, day=date(2025, 7, 31), admin=True)
    preview = service.preview(imp_id)
    assert codes(preview) == []
    desk.load(desk.second, BY_NUMBER)
    with pytest.raises(PreviewChangedError):
        service.commit(imp_id, seen=preview.token)


@pytest.mark.parametrize("shared", [False, True])
def test_a_rebuild_makes_a_bond_only_of_what_one_portfolio_holds(desk: Desk, shared: bool) -> None:
    """A bond stored before its report's kind counted (old#586)."""
    desk.load(desk.first, BY_NUMBER)
    said = desk.said
    if shared:
        desk.load(desk.second, BY_NUMBER)
    said[0] = BOND
    rebuild(desk.session, desk.settings)
    assert desk.number().kind is (SecurityKind.ETF if shared else SecurityKind.BOND)
    assert desk.open() == ([(ClaimField.KIND, "bond")] if shared else [])
    desk.number().kind = SecurityKind.BOND  # as an admin's import sets it
    desk.session.commit()
    rebuild(desk.session, desk.settings)
    assert desk.number().kind is SecurityKind.BOND


def test_a_bond_whose_currency_is_not_taken_changes_no_kind(desk: Desk) -> None:
    """A broker's own number for a dollar bond may be a TASE fund's: the fund stays one."""
    desk.load(desk.first, BY_NUMBER)
    preview = desk.load(desk.second, replace(BOND, currency="USD"), admin=True)
    assert codes(preview) == ["security_checked"]
    assert desk.number().kind is SecurityKind.ETF and desk.number().currency == "ILS"
    assert desk.open() == [(ClaimField.CURRENCY, "USD")]  # the kind is part of that question


@pytest.mark.parametrize("admin", [False, True])
def test_a_dollar_bonds_currency_brings_its_kind(desk: Desk, admin: bool) -> None:
    """An admin's import too: the stated shekels of the other holder are in doubt for both."""
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, replace(BOND, currency="USD"), admin=admin)
    claims.accept(desk.session, desk.claim().id, "ILS", None, kind="bond")
    desk.session.commit()
    assert (desk.number().currency, desk.number().kind) == ("USD", SecurityKind.BOND)
    assert desk.open() == []
    assert codes(desk.load(desk.second, replace(BOND, currency="USD"), day=JULY)) == []


def test_a_kind_is_still_asked_after_the_merge_it_waited_with(desk: Desk) -> None:
    desk.load(desk.first, BY_ISIN, account="1")
    desk.load(desk.first, BY_NUMBER, account="2")
    preview = desk.load(desk.second, replace(BOND, isin=ISIN))
    assert codes(preview) == ["security_checked", "security_checked"]
    asked = {c.field: c for c in claims.open_claims(desk.session)}
    assert set(asked) == {ClaimField.ISIN, ClaimField.KIND}
    other = claims.merges_with(desk.session, desk.number(), asked[ClaimField.ISIN])
    assert other is not None
    claims.accept(desk.session, asked[ClaimField.ISIN].id, None, other.id)
    desk.session.commit()
    assert desk.number().kind is SecurityKind.ETF and desk.open() == [(ClaimField.KIND, "bond")]


def test_the_only_holders_waiting_currency_brings_the_kind(desk: Desk) -> None:
    """No report's rows state the stored currency any more, so an admin is asked (#109)."""
    fund = dollars_no_rows_state(desk, desk.second)
    shekels = replace(BOND, currency="ILS")
    assert codes(desk.load(desk.first, shekels, day=LAST)) == ["security_checked"]
    claim = desk.claim()
    assert claim.field is ClaimField.CURRENCY
    claims.accept(desk.session, claim.id, fund.currency, None, kind="bond")
    assert (fund.currency, fund.kind) == ("ILS", SecurityKind.BOND)


def test_a_kept_kind_isnt_asked_or_said_again(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BOND)
    claim_id = desk.answer(accept=False)
    assert codes(desk.load(desk.second, BOND, day=JULY)) == [] and desk.open() == []
    claims.undo(desk.session, claim_id)
    assert desk.open() == [(ClaimField.KIND, "bond")]


def test_a_bond_of_an_unknown_currency_is_asked_about_by_its_kind(desk: Desk) -> None:
    """The report only assumes its currency, so that isn't a question that brings the kind."""
    desk.load(desk.first, replace(BY_NUMBER, currency=None, currency_stated=False))
    preview = desk.load(desk.second, replace(BOND, currency_stated=False))
    assert codes(preview) == ["security_checked"]
    assert desk.open() == [(ClaimField.KIND, "bond")]


def calls_it_a_bond(desk: Desk, security: Security) -> None:
    """The latest import's report says the security is a bond."""
    latest = desk.session.scalars(select(Import.id).order_by(Import.id.desc())).first()
    assert latest is not None
    claims.record(desk.session, security.id, ClaimField.KIND, "bond", latest)
    desk.session.commit()


def test_a_kind_is_accepted_kept_and_changed_back(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BY_NUMBER)
    fund = desk.number()
    calls_it_a_bond(desk, fund)
    assert desk.open() == desk.open(desk.second) == [(ClaimField.KIND, "bond")]
    assert desk.open(desk.first) == []
    claim_id = desk.claim().id
    with pytest.raises(claims.ClaimChangedError):  # a refresh reclassified it meanwhile
        claims.accept(desk.session, claim_id, "mutual_fund", None)
    desk.answer()
    assert fund.kind is SecurityKind.BOND and desk.open() == []
    assert [c.replaced_value for c in claims.answered(desk.session)] == ["etf"]
    claims.undo(desk.session, claim_id)
    assert fund.kind is SecurityKind.ETF and desk.open() == [(ClaimField.KIND, "bond")]
    desk.answer(accept=False)
    assert fund.kind is SecurityKind.ETF and desk.open() == []
    claims.undo(desk.session, claim_id)
    fund.kind = SecurityKind.CRYPTO  # not a default kind: no report changes it
    assert desk.open() == []


def test_accepting_a_currency_settles_the_kind_its_report_says(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, replace(BY_NUMBER, currency="USD"))
    fund = desk.number()
    calls_it_a_bond(desk, fund)
    # One question: the row may be about another security with that number.
    claim = desk.claim()
    assert claim.field is ClaimField.CURRENCY and desk.open(desk.second) == desk.open()
    also = claims.settles_kind(desk.session, claim)
    assert also is not None and also.value == "bond"
    with pytest.raises(claims.ClaimChangedError):  # the admin wasn't told
        claims.accept(desk.session, claim.id, "ILS", None)
    desk.session.rollback()
    claims.accept(desk.session, claim.id, "ILS", None, kind="bond")
    desk.session.commit()
    assert (fund.currency, fund.kind) == ("USD", SecurityKind.BOND) and desk.open() == []
    assert {c.field for c in claims.answered(desk.session)} == {
        ClaimField.CURRENCY, ClaimField.KIND
    }  # fmt: skip
    claims.undo(desk.session, claim.id)  # both go back, and one question returns
    assert (fund.currency, fund.kind) == ("ILS", SecurityKind.ETF)
    assert desk.open() == [(ClaimField.CURRENCY, "USD")]
    claims.keep(desk.session, claim.id, "ILS", None)
    assert desk.open() == [] and fund.kind is SecurityKind.ETF


def test_one_securitys_currency_hides_no_other_securitys_kind(desk: Desk) -> None:
    """Both in one report; the admin keeps the first one's currency."""
    other = replace(BY_NUMBER, key="2222222")
    desk.load(desk.first, BY_NUMBER, other)
    desk.load(desk.second, replace(BY_NUMBER, currency="USD"), other)
    calls_it_a_bond(desk, desk.number())
    calls_it_a_bond(desk, desk.number("2222222"))

    def asked() -> set[tuple[int, ClaimField]]:
        return {(c.security_id, c.field) for c in claims.open_claims(desk.session)}

    first, second = desk.number().id, desk.number("2222222").id
    assert asked() == {(first, ClaimField.CURRENCY), (second, ClaimField.KIND)}
    [dollars] = [c for c in claims.open_claims(desk.session) if c.security_id == first]
    claims.keep(desk.session, dollars.id, "ILS", None)
    assert asked() == {(second, ClaimField.KIND)}


def test_a_question_goes_with_its_own_securitys_rows(desk: Desk) -> None:
    """The report still has rows of another security that it says something about."""
    other = replace(BY_NUMBER, key="2222222")
    desk.load(desk.first, BY_NUMBER, other)
    desk.load(desk.second, replace(BY_NUMBER, currency="USD"), replace(other, symbol="FND"))
    calls_it_a_bond(desk, desk.number())
    dollars = claims.find(desk.session, desk.number().id, ClaimField.CURRENCY, "USD")
    assert dollars is not None and claims.settles_kind(desk.session, dollars) is not None
    latest = desk.session.scalars(select(Import.id).order_by(Import.id.desc())).first()
    desk.session.execute(
        delete(HoldingsSnapshot).where(
            HoldingsSnapshot.security_id == desk.number().id, HoldingsSnapshot.import_id == latest
        )
    )
    assert desk.open() == [(ClaimField.SYMBOL, "FND")]
    assert claims.settles_kind(desk.session, dollars) is None


def test_a_kind_the_admin_kept_stands_for_every_import(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BY_NUMBER)
    calls_it_a_bond(desk, desk.number())
    desk.answer(accept=False)
    assert codes(desk.load(desk.second, BOND, admin=True, day=date(2025, 7, 31))) == []
    assert desk.number().kind is SecurityKind.ETF
    rebuild(desk.session, desk.settings)
    assert desk.number().kind is SecurityKind.ETF


def kept_out_of_the_duplicate(desk: Desk, field: ClaimField, value: str, shared: bool) -> None:
    """The security known by its ISIN, about which the admin was asked and kept what is stored,
    and the one with the number (no symbol, unknown currency); both the first portfolio's, the
    duplicate also the second's if `shared`."""
    desk.load(desk.first, BY_ISIN, account="88")
    if shared:
        desk.load(desk.second, BY_ISIN, account="99")
    [duplicate] = desk.session.scalars(select(Security))
    duplicate.symbol = None
    latest = desk.session.scalars(select(Import.id).order_by(Import.id.desc())).first()
    assert latest is not None
    claims.record(desk.session, duplicate.id, field, value, latest, PriceUnit.MAJOR)
    desk.session.commit()
    desk.answer(accept=False)
    desk.load(desk.first, replace(BY_NUMBER, currency=None, currency_stated=False))


@pytest.mark.parametrize("asked", [False, True])
@pytest.mark.parametrize("shared", [True, False])
def test_a_kind_kept_out_of_the_duplicate_stands_in_the_import_that_merges_it(
    desk: Desk, shared: bool, asked: bool
) -> None:
    """By an admin while another portfolio holds it, or by the only holder; also when the same
    question about the other security is still open."""
    kept_out_of_the_duplicate(desk, ClaimField.KIND, "bond", shared)
    if asked:
        calls_it_a_bond(desk, desk.number())
        assert desk.open() == [(ClaimField.KIND, "bond")]
    preview = desk.load(desk.first, replace(BOND, isin=ISIN), day=NEXT, admin=shared)
    assert codes(preview) == (["securities_merge_for_all"] if shared else [])
    for _ in range(2):
        fund = desk.number()
        assert (fund.isin, fund.kind) == (ISIN, SecurityKind.ETF) and desk.open() == []
        rebuild(desk.session, desk.settings)


@pytest.mark.parametrize("shared", [True, False])
def test_a_symbol_kept_out_of_the_duplicate_isnt_announced_by_the_import_that_merges_it(
    desk: Desk, shared: bool
) -> None:
    kept_out_of_the_duplicate(desk, ClaimField.SYMBOL, "FND", shared)
    if shared:  # so that a symbol taken would be a change for everyone
        desk.load(desk.second, replace(BY_NUMBER, currency=None, currency_stated=False))
    preview = desk.load(desk.first, replace(BOTH, symbol="FND"), day=NEXT, admin=shared)
    said = [(w.code, w.params.get("field")) for w in preview.warnings]
    # (the currency the report states is the one the duplicate has)
    assert said == (
        [("securities_merge_for_all", None), ("security_changes_for_all", "currency")]
        if shared
        else []
    )
    for _ in range(2):
        fund = desk.number()
        assert (fund.isin, fund.symbol) == (ISIN, None) and desk.open() == []
        rebuild(desk.session, desk.settings)


@pytest.mark.parametrize("source", [REPORT, MANUAL, None])
@pytest.mark.parametrize("shared", [True, False])
def test_a_bond_in_an_assumed_currency_is_one_at_the_import_and_after_a_rebuild(
    desk: Desk, shared: bool, source: CurrencySource | None
) -> None:
    """The admin kept that currency out of the duplicate, whose own the merge fills in: the
    assumed one says nothing against it, so the report is about this security."""
    kept_out_of_the_duplicate(desk, ClaimField.CURRENCY, "USD", shared)
    duplicate = desk.session.scalars(select(Security).where(Security.isin == ISIN)).one()
    duplicate.currency_source = source
    desk.session.commit()
    says = replace(BOND, isin=ISIN, currency="USD", currency_stated=False)
    preview = desk.load(desk.first, says, day=NEXT, admin=shared)
    merges = ["securities_merge_for_all", "security_changes_for_all"]
    assert codes(preview) == (merges if shared else [])
    fund = desk.number()
    assert (fund.kind, fund.currency, fund.currency_source) == (SecurityKind.BOND, "ILS", source)
    rebuild_changes_nothing(desk)


def test_a_currency_accepted_for_the_duplicate_comes_with_the_merge(desk: Desk) -> None:
    """Nothing is kept against the report that says the same, so its kind counts too."""
    desk.load(desk.first, replace(BY_ISIN, currency=None, currency_stated=False), account="88")
    desk.load(desk.second, BY_ISIN, account="99")
    desk.answer()
    desk.load(desk.first, replace(BY_NUMBER, currency=None, currency_stated=False))
    preview = desk.load(desk.first, replace(BOND, isin=ISIN), day=NEXT, admin=True)
    assert codes(preview) == ["securities_merge_for_all", "security_changes_for_all"]
    assert preview.warnings[-1].params["field"] == "kind"
    assert (desk.number().currency, desk.number().kind) == ("ILS", SecurityKind.BOND)
    assert desk.open() == []


@pytest.mark.parametrize("shared", [True, False])
def test_a_currency_the_merge_brings_isnt_said_to_be_kept_out(desk: Desk, shared: bool) -> None:
    """The admin kept shekels out of the security that stays, but the duplicate has them."""
    desk.load(desk.first, replace(BY_NUMBER, currency=None, currency_stated=False))
    desk.load(desk.second, BY_NUMBER, account="99")
    desk.answer(accept=False)
    if not shared:
        desk.load(desk.second, replace(BY_NUMBER, key="2222222"), account="99")
    desk.load(desk.first, BY_ISIN, account="88")
    preview = desk.load(desk.first, replace(BOND, isin=ISIN), day=NEXT, admin=shared)
    said = [(w.code, w.params.get("field")) for w in preview.warnings]
    for_all = "security_changes_for_all"
    assert said == (
        [("securities_merge_for_all", None), (for_all, "currency"), (for_all, "kind")]
        if shared
        else []
    )
    assert (desk.number().currency, desk.number().kind) == ("ILS", SecurityKind.BOND)
    assert desk.open() == []


def test_a_kind_kept_on_the_one_that_stays_stands_when_the_duplicate_is_a_bond(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    calls_it_a_bond(desk, desk.number())
    desk.answer(accept=False)
    desk.load(desk.first, replace(BY_ISIN, kind=SecurityKind.BOND), account="88")
    assert codes(desk.load(desk.first, replace(BOND, isin=ISIN), day=NEXT)) == []
    assert (desk.number().isin, desk.number().kind) == (ISIN, SecurityKind.ETF)


def test_a_kind_settled_with_a_currency_can_be_changed_back_alone(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, replace(BY_NUMBER, currency="USD"))
    fund = desk.number()
    calls_it_a_bond(desk, fund)
    currency = desk.claim()
    claims.accept(desk.session, currency.id, "ILS", None, kind="bond")
    [kind] = [c for c in claims.answered(desk.session) if c.field is ClaimField.KIND]
    claims.undo(desk.session, kind.id)
    assert (fund.currency, fund.kind) == ("USD", SecurityKind.ETF)
    assert desk.open() == [(ClaimField.KIND, "bond")]  # the currency is right now: a question
    desk.answer()  # answered on its own, so the currency's undoing leaves it
    claims.undo(desk.session, currency.id)
    assert (fund.currency, fund.kind) == ("ILS", SecurityKind.BOND)


def test_a_second_accepted_currency_leaves_the_kind(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, replace(BY_NUMBER, currency="USD"))
    fund = desk.number()
    calls_it_a_bond(desk, fund)
    claims.accept(desk.session, desk.claim().id, "ILS", None, kind="bond")
    desk.session.commit()
    desk.load(third(desk), replace(BY_NUMBER, currency="EUR"))
    euros = desk.claim()
    assert claims.settles_kind(desk.session, euros) is None
    claims.accept(desk.session, euros.id, "USD", None)
    claims.undo(desk.session, euros.id)
    assert (fund.currency, fund.kind) == ("USD", SecurityKind.BOND)


def test_a_currency_settles_no_kind_that_was_kept_or_another_report_says(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    fund = desk.number()
    desk.load(desk.second, BY_NUMBER)
    calls_it_a_bond(desk, fund)  # a report in the stored currency
    desk.load(third(desk), replace(BY_NUMBER, currency="USD"))
    assert {f for f, _ in desk.open()} == {ClaimField.KIND, ClaimField.CURRENCY}
    asked = {c.field: c for c in claims.open_claims(desk.session)}
    assert claims.settles_kind(desk.session, asked[ClaimField.CURRENCY]) is None
    claims.keep(desk.session, asked[ClaimField.KIND].id, "etf", None)
    calls_it_a_bond(desk, fund)  # now the dollar report says so too, but it was decided
    assert claims.settles_kind(desk.session, asked[ClaimField.CURRENCY]) is None
    claims.accept(desk.session, asked[ClaimField.CURRENCY].id, "ILS", None)
    assert (fund.currency, fund.kind) == ("USD", SecurityKind.ETF)


def test_a_kind_accepted_for_a_merged_duplicate_is_asked_again(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BY_ISIN)
    duplicate = desk.session.scalars(select(Security).where(Security.isin == ISIN)).one()
    calls_it_a_bond(desk, duplicate)
    desk.answer()
    merge_security(desk.session, duplicate, desk.number())
    desk.session.commit()
    assert desk.number().kind is SecurityKind.ETF and desk.open() == [(ClaimField.KIND, "bond")]


def test_a_merge_keeps_which_currency_settled_a_kind(desk: Desk) -> None:
    """Both securities have the currency's claim, so the duplicate's goes."""
    session = desk.session
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BY_ISIN)
    duplicate = session.scalars(select(Security).where(Security.isin == ISIN)).one()
    survivor = desk.number()
    source = session.scalars(select(Import.id).order_by(Import.id.desc())).first()
    assert source is not None
    for security in (survivor, duplicate):
        claims.record(session, security.id, ClaimField.CURRENCY, "USD", source)
    claims.record(session, duplicate.id, ClaimField.KIND, "bond", source)
    mine = claims.find(session, survivor.id, ClaimField.CURRENCY, "USD")
    theirs = claims.find(session, duplicate.id, ClaimField.CURRENCY, "USD")
    kind = claims.find(session, duplicate.id, ClaimField.KIND, "bond")
    assert mine is not None and theirs is not None and kind is not None
    kind.status, kind.settled_by = ClaimStatus.ACCEPTED, theirs.id
    kind.answered_at = datetime.now(UTC)
    survivor.kind = duplicate.kind = SecurityKind.BOND
    session.flush()
    merge_security(session, duplicate, survivor)
    session.expire_all()
    assert (kind.security_id, kind.status, kind.settled_by) == (
        survivor.id, ClaimStatus.ACCEPTED, mine.id
    )  # fmt: skip
    for status, taken_back in [
        (ClaimStatus.PENDING, []),
        (ClaimStatus.KEPT, []),
        (ClaimStatus.ACCEPTED, [kind]),
    ]:
        mine.status = status
        assert claims.settled_with(session, mine) == taken_back


def test_an_admins_import_numbers_or_merges_with_a_warning(desk: Desk) -> None:
    desk.load(desk.first, BY_ISIN)
    preview = desk.load(desk.second, BOTH, admin=True)
    assert codes(preview) == ["security_changes_for_all"]
    assert preview.warnings[0].params["field"] == "tase_number"
    assert desk.held(desk.first) == desk.held(desk.second) == {desk.number().id}
    other = replace(BOTH, key="2222222", isin=OTHER_ISIN)
    desk.load(desk.first, replace(BY_ISIN, key=OTHER_ISIN, isin=OTHER_ISIN), account="5")
    desk.load(desk.first, replace(other, isin=None), account="6")
    preview = desk.load(desk.second, other, admin=True, day=date(2025, 7, 31))
    assert codes(preview) == ["securities_merge_for_all"] and preview.replaces_rows
    assert preview.warnings[0].params["holdings"] == 1
    assert desk.number("2222222").isin == OTHER_ISIN and desk.open() == []


def test_an_admin_is_still_asked_about_two_stated_currencies(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    preview = desk.load(desk.second, replace(BY_NUMBER, currency="USD"), admin=True)
    assert codes(preview) == ["security_checked"] and desk.number().currency == "ILS"
    assert desk.open() == [(ClaimField.CURRENCY, "USD")]


def test_an_admins_answer_stands_when_nobody_else_holds_it(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, replace(BY_NUMBER, currency="USD"))
    dollars = replace(BY_NUMBER, currency="USD")
    # Still waiting, and the other holder is gone: not a conflict that blocks, it is asked.
    desk.session.query(HoldingsSnapshot).filter(
        HoldingsSnapshot.account_id.in_(
            select(Account.id).where(Account.portfolio_id == desk.first.id)
        )
    ).delete()
    desk.session.commit()
    assert codes(desk.load(desk.second, dollars, day=date(2025, 7, 31))) == ["security_checked"]
    desk.answer(accept=False)
    assert codes(desk.load(desk.second, dollars, day=date(2025, 8, 31))) == ["currency_kept"]
    assert desk.number().currency == "ILS"


def test_a_rebuild_keeps_the_questions_and_answers(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, replace(BOTH, symbol="FND", currency="USD"))
    said = desk.said
    by_field = {c.field: c for c in claims.open_claims(desk.session)}
    assert len(by_field) == 3
    claims.keep(desk.session, by_field[ClaimField.SYMBOL].id, None, None)
    claims.accept(desk.session, by_field[ClaimField.CURRENCY].id, "ILS", None)
    desk.session.commit()
    before = desk.facts()

    def state() -> list[tuple[object, ...]]:
        return [(c.id, c.field, c.value, c.status) for c in desk.session.scalars(
            select(SecurityClaim).order_by(SecurityClaim.id))]  # fmt: skip

    answers = state()
    rebuild(desk.session, desk.settings)
    assert desk.facts() == before and state() == answers
    assert desk.open() == desk.open(desk.second) == [(ClaimField.ISIN, ISIN)]
    # The file now reads another ISIN (a parser fix): the question follows, the fact still waits.
    said[0] = replace(said[0], isin=OTHER_ISIN)
    rebuild(desk.session, desk.settings)
    assert desk.facts() == before and desk.open() == [(ClaimField.ISIN, OTHER_ISIN)]


def test_a_rebuild_asks_about_what_only_a_parser_fix_says(desk: Desk) -> None:
    """The importer's file replays first, when nobody's rows are back yet."""
    desk.load(desk.second, BY_NUMBER)
    said = desk.said
    desk.load(desk.first, BY_NUMBER)
    said[0] = replace(BOTH, currency="USD")
    before = desk.facts()
    rebuild(desk.session, desk.settings)
    assert desk.facts() == before
    assert set(desk.open(desk.second)) == {(ClaimField.ISIN, ISIN), (ClaimField.CURRENCY, "USD")}


def test_a_merge_takes_the_duplicates_claims(desk: Desk) -> None:
    session = desk.session
    desk.load(desk.first, BY_ISIN)
    desk.load(desk.first, BY_NUMBER, account="2")
    duplicate = session.scalars(select(Security).where(Security.isin == ISIN)).one()
    survivor = desk.number()
    imports = list(session.scalars(select(Import.id).order_by(Import.id)))
    for security, value, status in [
        (duplicate, "AAA", ClaimStatus.KEPT),
        (survivor, "AAA", ClaimStatus.PENDING),
        (duplicate, "BBB", ClaimStatus.PENDING),
    ]:
        for import_id in imports if security is duplicate else imports[:1]:
            claims.record(session, security.id, ClaimField.SYMBOL, value, import_id)
        found = claims.find(session, security.id, ClaimField.SYMBOL, value)
        assert found is not None
        found.status = status
        found.answered_at = datetime.now(UTC) if status is ClaimStatus.KEPT else None
    merge_security(session, duplicate, survivor)
    session.expire_all()
    left = {c.value: c for c in session.scalars(select(SecurityClaim))}
    assert {c.security_id for c in left.values()} == {survivor.id} and set(left) == {"AAA", "BBB"}
    assert left["AAA"].status is ClaimStatus.KEPT
    assert len(session.scalars(select(SecurityClaimSource)).all()) == 2 * len(imports)


def third(desk: Desk) -> Portfolio:
    portfolio = Portfolio(name="Third")
    desk.session.add(portfolio)
    desk.session.commit()
    return portfolio


def troubles(desk: Desk, portfolio: Portfolio) -> list[str]:
    account = desk.session.scalars(
        select(Account).where(Account.portfolio_id == portfolio.id)
    ).one()
    return [m.code for m in account_health(desk.session, account).messages if m.level == "fail"]


JULY = date(2025, 7, 31)
IN_AGOROT = replace(BY_NUMBER, price_unit=PriceUnit.AGOROT)
IN_DOLLARS = replace(BY_NUMBER, currency="USD")
DOLLARS_BY_ISIN = replace(BY_ISIN, currency="USD")


def test_a_currency_and_its_price_unit_change_together(desk: Desk) -> None:
    desk.load(desk.first, IN_AGOROT)
    desk.load(desk.second, IN_DOLLARS)
    fund = desk.number()
    assert desk.value(desk.first, fund) == 10  # 10 units at 100 agorot
    claim_id = desk.answer()
    assert (fund.currency, fund.price_unit) == ("USD", PriceUnit.MAJOR)
    assert desk.value(desk.second, fund) == 3500
    # A price typed by hand is in dollars, not in cents.
    set_manual_price(desk.session, fund, DAY, D(110), confirm=True)
    assert desk.value(desk.second, fund) == 3850
    desk.session.rollback()
    claims.undo(desk.session, claim_id)
    assert (fund.currency, fund.price_unit) == ("ILS", PriceUnit.AGOROT)
    assert desk.value(desk.first, fund) == 10


def test_an_admins_change_is_checked_against_what_they_saw_at_the_commit(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    service, imp_id = desk.stage(desk.first, BOTH, day=JULY, admin=True)
    seen = service.preview(imp_id).token
    desk.load(desk.second, BY_NUMBER)
    with pytest.raises(PreviewChangedError):
        service.commit(imp_id, seen=seen)
    assert codes(service.commit(imp_id, seen=service.preview(imp_id).token)) == [
        "security_changes_for_all"
    ]


def test_the_only_holders_stated_currency_brings_its_unit(desk: Desk) -> None:
    desk.load(desk.first, replace(IN_AGOROT, currency_stated=False))
    desk.load(desk.first, IN_DOLLARS, day=JULY)
    assert (desk.number().currency, desk.number().price_unit) == ("USD", PriceUnit.MAJOR)


@pytest.mark.parametrize("unit", [PriceUnit.MAJOR, PriceUnit.AGOROT])
def test_reports_by_isin_in_the_replaced_currency_stay_on_the_security(
    desk: Desk, unit: PriceUnit
) -> None:
    desk.load(desk.first, replace(BOTH, currency="USD"))  # the number, the ISIN, dollars
    other = third(desk)
    desk.load(other, DOLLARS_BY_ISIN, trades=True)
    desk.load(desk.second, replace(BY_NUMBER, price_unit=unit))
    claim_id = desk.answer()
    assert desk.number().currency == "ILS"
    later = desk.load(other, DOLLARS_BY_ISIN)
    assert codes(later) == ["currency_kept"] and desk.open() == []
    assert desk.held(other) == {desk.number().id} and troubles(desk, other) == []
    # Those reports don't rely on the answer, so it can still be changed back.
    claims.undo(desk.session, claim_id)
    desk.session.commit()
    desk.load(other, DOLLARS_BY_ISIN, day=JULY)
    assert desk.held(other) == {desk.number().id}


def test_a_kept_currency_doesnt_join_another_listing(desk: Desk) -> None:
    """An admin said the number is in shekels: the dollar shares abroad are another listing."""
    desk.load(desk.first, BOTH)
    desk.load(desk.second, IN_DOLLARS)
    desk.answer(accept=False)
    other = third(desk)
    desk.load(other, replace(DOLLARS_BY_ISIN, symbol="FND"))
    assert desk.held(other).isdisjoint({desk.number().id})


NO_CURRENCY = {"currency": None, "currency_stated": False}
ABROAD = replace(DOLLARS_BY_ISIN, symbol="FND")
SHEKELS = replace(ABROAD, currency="ILS")


def settle(desk: Desk, value: str, accept: bool = True) -> int:
    """The admin's answer to the open question about this currency."""
    [claim] = [c for c in claims.open_claims(desk.session) if c.value == value]
    security = desk.session.get_one(Security, claim.security_id)
    (claims.accept if accept else claims.keep)(desk.session, claim.id, security.currency, None)
    desk.session.commit()
    return claim.id


def where(desk: Desk) -> list[tuple[int, int | None]]:
    """Which security each import's rows are on."""
    return sorted(
        (row.import_id, row.security_id or 0)
        for model in (Transaction, HoldingsSnapshot)
        for row in desk.session.scalars(select(model))
    )


def rebuild_changes_nothing(desk: Desk) -> None:
    before = desk.facts(), where(desk), desk.open()
    for _ in range(2):  # what the first one stored again serves the second
        rebuild(desk.session, desk.settings)
        assert (desk.facts(), where(desk), desk.open()) == before


def dollars_beside_shekels(desk: Desk, stored: SecurityRef, kept: bool) -> Security:
    """The second portfolio's dollar report is on a security whose currency nobody knew, and an
    admin then accepts the shekels of the first one. The dollars wait, or were kept out."""
    desk.load(desk.first, replace(stored, **NO_CURRENCY))
    desk.load(desk.second, ABROAD, trades=True)
    if kept:
        settle(desk, "USD", accept=False)
    desk.load(desk.first, replace(stored, currency="ILS"), day=JULY)
    settle(desk, "ILS")
    security = desk.session.scalars(select(Security)).one()
    assert security.currency == "ILS"
    return security


@pytest.mark.parametrize("stored", [BY_ISIN, BOTH])
@pytest.mark.parametrize("kept", [False, True])
def test_reports_by_isin_stay_where_a_waiting_or_kept_currency_left_them(
    desk: Desk, stored: SecurityRef, kept: bool
) -> None:
    security = dollars_beside_shekels(desk, stored, kept)
    waiting = [] if kept else [(ClaimField.CURRENCY, "USD")]
    asked = [c for c in desk.open() if c[0] is ClaimField.CURRENCY]
    assert asked == waiting
    rebuild_changes_nothing(desk)
    # Nor does the portfolio's next report go elsewhere, also of another account, or when it
    # replaces the only rows that were there.
    preview = desk.load(desk.second, ABROAD)
    assert ("currency_kept" in codes(preview)) == kept and not preview.conflicts
    desk.load(desk.second, ABROAD)
    desk.load(desk.second, ABROAD, trades=True)
    desk.load(desk.second, ABROAD, account="88")
    assert {s for _, s in where(desk)} == {security.id}
    assert desk.value(desk.second, security) == 1000  # in the stored currency
    assert [c for c in desk.open() if c[0] is ClaimField.CURRENCY] == waiting
    # Someone who had no rows there holds another listing.
    other = third(desk)
    desk.load(other, ABROAD)
    assert desk.held(other).isdisjoint({security.id})
    rebuild_changes_nothing(desk)
    desk.load(desk.second, ABROAD, day=date(2025, 8, 31))
    assert desk.held(desk.second) == {security.id}


def test_dollars_accepted_after_all_leave_every_report_where_it_was(desk: Desk) -> None:
    """Someone else's listing of the same symbol, stored while the dollars waited, doesn't take
    the reports that were on the one with the ISIN."""
    security = dollars_beside_shekels(desk, BOTH, kept=False)
    other = third(desk)
    desk.load(other, ABROAD)
    [theirs] = desk.held(other)
    settle(desk, "USD")
    rebuild_changes_nothing(desk)
    for day in (JULY, date(2025, 8, 31)):
        desk.load(desk.second, ABROAD, day=day)
        desk.load(other, ABROAD, day=day)
        assert desk.held(desk.second) == {security.id} and desk.held(other) == {theirs}
    rebuild_changes_nothing(desk)


def test_a_report_saved_while_tik_agreed_stays_when_the_answer_is_taken_back(desk: Desk) -> None:
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, ABROAD)
    dollars = settle(desk, "USD")
    desk.load(desk.second, ABROAD)  # the only report with rows, and it asked nothing
    claims.undo(desk.session, dollars)
    desk.session.commit()
    desk.load(desk.first, BY_ISIN, day=JULY)
    settle(desk, "ILS")
    before = where(desk)
    rebuild(desk.session, desk.settings)
    assert where(desk) == before
    desk.load(desk.second, ABROAD, day=JULY)
    assert len(desk.held(desk.second) | desk.held(desk.first)) == 1


@pytest.mark.parametrize("kept", [False, True])
def test_a_banks_dollars_by_number_dont_move_the_listing_abroad(desk: Desk, kept: bool) -> None:
    """The portfolio's bank states dollars for the number in shekels, and its broker's dollar
    shares by ISIN are another listing, before and after, also when a file of the bank is gone."""
    desk.load(desk.first, BOTH)
    desk.load(desk.second, IN_DOLLARS)
    if kept:
        desk.answer(accept=False)
    desk.load(desk.second, ABROAD, account="88", trades=True)
    desk.load(desk.second, ABROAD, account="88")
    assert len(desk.held(desk.second)) == 2
    assert rows_of(desk, desk.number()) == 2
    rebuild_changes_nothing(desk)
    for imp in desk.session.scalars(select(Import).where(Import.portfolio_id == desk.second.id)):
        if imp.id in {h.import_id for h in desk.session.scalars(select(HoldingsSnapshot).where(
                HoldingsSnapshot.security_id == desk.number().id))}:  # fmt: skip
            imp.institution = Institution.SPARK  # its own broker
            del desk.reports[desk.service(desk.second).raw.get(imp.raw_path)]
    desk.session.commit()
    desk.load(desk.second, ABROAD, account="88", day=JULY)
    assert rows_of(desk, desk.number()) == 2


@pytest.mark.parametrize("kept", [None, False, True])
@pytest.mark.parametrize("later", ["holdings", "trades of another account"])
def test_a_report_with_only_dividends_stays_with_the_rest(
    desk: Desk, kept: bool | None, later: str
) -> None:
    """Rows other than priced trades assume the currency, so nothing says that their report
    states it. `kept` None: no report of the portfolio has stated it yet."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, replace(ABROAD, currency_stated=False), trades=True)
    more = {"trades": True, "account": "88"} if later != "holdings" else {}
    if kept is not None:
        desk.load(desk.second, ABROAD, **more)
        if kept:
            settle(desk, "USD", accept=False)
    desk.load(desk.first, BY_ISIN, day=JULY)
    settle(desk, "ILS")
    rebuild_changes_nothing(desk)
    desk.load(desk.second, ABROAD, **{**more, "day": JULY})
    assert len({s for _, s in where(desk)}) == 1
    rebuild_changes_nothing(desk)


def test_a_file_with_both_listings_keeps_them_apart_in_a_rebuild(desk: Desk) -> None:
    """One broker's file has the shares in two currencies: the euros are another listing."""
    euros = replace(ABROAD, currency="EUR", symbol="FNDE")
    desk.load(desk.first, replace(ABROAD, symbol=None))
    desk.load(desk.second, ABROAD, euros)
    assert len(desk.held(desk.second)) == 2
    rebuild_changes_nothing(desk)
    desk.load(desk.second, ABROAD, euros, day=JULY)
    assert len(desk.held(desk.second)) == 2


def trades_of(desk: Desk, portfolio: Portfolio, *rows: tuple[SecurityRef, int]) -> Preview:
    """A report of buys in these months, from the first one's to the last one's; it replaces the
    rows of earlier reports in between."""
    service, imp_id = desk.stage(portfolio, *(r for r, _ in rows), trades=True)
    key = service.raw.get(desk.session.get_one(Import, imp_id).raw_path)
    read = desk.reports[key]
    days = [date(2025, month, 15) for _, month in rows]

    def dated() -> ParseResult:
        result = read()
        for t, day in zip(result.transactions, days, strict=True):
            t.value_date = day
        result.period_from, result.period_to = min(days), max(days)
        return result

    desk.reports[key] = dated
    imp = desk.session.get_one(Import, imp_id)
    imp.period_from, imp.period_to = min(days), max(days)
    preview = service.commit(imp_id)
    desk.session.commit()
    return preview


@pytest.mark.parametrize("others", ["none", "hold it", "and an admin was asked"])
@pytest.mark.parametrize("stated", [False, True])
def test_listings_of_overlapping_files_stay_apart(desk: Desk, others: str, stated: bool) -> None:
    """A later file takes over the euro rows of one with both listings: what that file still
    names in euros isn't on the security in dollars."""
    euros = replace(ABROAD, currency="EUR", symbol="FNDE", currency_stated=stated)
    asked = others == "and an admin was asked"
    if others != "none":
        desk.load(desk.first, replace(ABROAD, symbol=None, **(NO_CURRENCY if asked else {})))
    if asked:  # an admin accepted the dollars, so euros could be a report's that was there
        desk.load(third(desk), ABROAD)
        settle(desk, "USD")
    trades_of(desk, desk.second, (ABROAD, 2), (euros, 6))
    trades_of(desk, desk.second, (euros, 6), (euros, 9))
    [dollars, abroad] = desk.session.scalars(select(Security).order_by(Security.id))
    rebuild(desk.session, desk.settings)
    trades_of(desk, desk.second, (euros, 10), (euros, 12))
    rebuild_changes_nothing(desk)
    assert [s for _, s in where(desk)].count(abroad.id) == 4
    assert (abroad.currency, dollars.currency) == ("EUR", "USD")


def test_a_rebuild_leaves_no_empty_listing_for_rows_another_file_took_over(desk: Desk) -> None:
    """#184: the first file still has rows, of another security and of this one in the other
    currency, when a later file takes over its dollars: read again, they make no listing."""
    other = replace(BY_NUMBER, key="2222222", name="Another fund")
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    trades_of(desk, desk.second, (other, 1), (SHEKELS, 2), (ABROAD, 5))
    trades_of(desk, desk.second, (ABROAD, 5), (ABROAD, 9))
    settle(desk, "ILS")
    assert len(desk.facts()) == 2
    rebuild_changes_nothing(desk)


def test_a_currency_a_parser_fix_corrects_is_another_listing_in_a_rebuild(desk: Desk) -> None:
    desk.load(desk.second, ABROAD, trades=True)
    desk.said[0] = replace(ABROAD, currency="EUR")
    rebuild(desk.session, desk.settings)
    [row] = desk.session.scalars(select(Transaction))
    assert desk.session.get_one(Security, row.security_id).currency == "EUR"


def test_a_currency_an_admins_import_gives_leaves_the_waiting_one_where_it_is(desk: Desk) -> None:
    """An admin's import fills an unknown currency without being asked."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, ABROAD)
    desk.load(desk.first, BY_ISIN, day=JULY, admin=True)
    rebuild_changes_nothing(desk)
    desk.load(desk.second, ABROAD, day=JULY)
    assert len({s for _, s in where(desk)}) == 1


DIVIDEND = replace(ABROAD, currency_stated=False)


@pytest.mark.parametrize("how", ["an admin's import", "a merge"])
@pytest.mark.parametrize("later", ["holdings", "trades"])
def test_only_dividends_stay_when_nobody_was_asked_about_a_currency(
    desk: Desk, how: str, later: str
) -> None:
    """#184: the shekels came without a question, so only the dividend's row says where the
    portfolio's dollars are."""
    if how == "a merge":
        desk.load(desk.first, replace(BY_NUMBER, symbol="FND"))
    desk.load(third(desk), replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, DIVIDEND, trades=True)
    if how == "a merge":
        desk.load(desk.first, BOTH, day=JULY)
        [claim] = claims.open_claims(desk.session, desk.first.id)
        [duplicate] = securities_of(desk, desk.second)
        claims.accept(desk.session, claim.id, None, duplicate)
        desk.session.commit()
    else:
        desk.load(desk.first, BY_ISIN, admin=True)
    [security] = desk.session.scalars(select(Security))
    assert security.currency == "ILS"
    assert not desk.session.scalars(
        select(SecurityClaim).where(SecurityClaim.field == ClaimField.CURRENCY)
    ).all()
    rebuild_changes_nothing(desk)
    preview = desk.load(desk.second, ABROAD, day=JULY, trades=later == "trades", account="88")
    assert not preview.conflicts
    assert {s for _, s in where(desk)} == {security.id}
    assert (ClaimField.CURRENCY, "USD") in desk.open(desk.second)
    rebuild_changes_nothing(desk)


def test_dividends_dont_block_the_only_holders_dollar_shares(desk: Desk) -> None:
    """Its bank states shekels for the number, so the dollars abroad are another listing: on the
    same security they would be two stated currencies, which nobody else can settle."""
    desk.load(desk.second, replace(BOTH, **NO_CURRENCY))
    desk.load(desk.second, DIVIDEND, trades=True, account="88")
    desk.load(desk.second, BOTH, day=JULY)
    number = desk.number()
    assert number.currency == "ILS" and {s for _, s in where(desk)} == {number.id}
    assert desk.load(desk.second, ABROAD, account="88").conflicts == []
    assert len(securities_of(desk, desk.second)) == 2
    rebuild_changes_nothing(desk)  # the dividend too


def test_dividends_stay_once_nobody_elses_report_has_the_security(desk: Desk) -> None:
    """No report left states the shekels, so the dollars are asked about, not blocked."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, DIVIDEND, trades=True)
    desk.load(desk.first, BY_ISIN, admin=True)
    leave(desk, desk.first)
    assert desk.load(desk.second, ABROAD, day=JULY).conflicts == []
    assert len(securities_of(desk, desk.second)) == 1
    assert (ClaimField.CURRENCY, "USD") in desk.open(desk.second)
    rebuild_changes_nothing(desk)


def shekels_beside_a_dividend(desk: Desk) -> int:
    """The security, in shekels nobody was asked about, with the second portfolio's dollar
    dividend on it."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, DIVIDEND, trades=True)
    desk.load(desk.first, BY_ISIN, admin=True)
    [security] = desk.session.scalars(select(Security))
    assert security.currency == "ILS"
    return security.id


@pytest.mark.parametrize("trades", [True, False])
@pytest.mark.parametrize("rows", [(SHEKELS, ABROAD), (ABROAD, SHEKELS)])
def test_a_file_with_both_listings_keeps_them_apart_beside_a_dividend(
    desk: Desk, trades: bool, rows: tuple[SecurityRef, ...]
) -> None:
    shared = shekels_beside_a_dividend(desk)
    both = desk.load(desk.second, *rows, day=JULY, trades=trades, account="88")
    assert both.conflicts == []
    # The dividend goes along with its currency's listing, and the preview says so.
    [moves] = [w for w in both.warnings if w.code == "dividends_move"]
    assert (moves.params["security_id"], moves.params["currency"]) == (shared, "USD")
    assert moves.params["rows"] == 1 and both.replaces_rows
    [own] = securities_of(desk, desk.second) - {shared}
    [dividend] = desk.session.scalars(
        select(Transaction.security_id).where(Transaction.import_id == 2)
    )
    assert dividend == own
    rebuild_changes_nothing(desk)
    desk.load(desk.second, *rows, day=LAST, account="88")
    desk.load(desk.second, ABROAD, day=date(2025, 9, 30), account="88")
    assert [s for _, s in where(desk)].count(own) == 4
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("answer", [None, False])
def test_a_holdings_report_with_both_listings_is_saved_once_dollars_were_asked_about(
    desk: Desk, answer: bool | None
) -> None:
    """One row a day each: the dollars beside shekels can't be on the same security."""
    shared = shekels_beside_a_dividend(desk)
    desk.load(desk.second, ABROAD, day=JULY)
    assert desk.held(desk.second) == {shared}
    if answer is not None:
        settle(desk, "USD", accept=answer)
    assert desk.load(desk.second, SHEKELS, ABROAD, day=LAST).conflicts == []
    last = select(HoldingsSnapshot.security_id).where(HoldingsSnapshot.as_of == LAST)
    assert len(set(desk.session.scalars(last))) == 2
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("asked", ["by this file's portfolio", "before the shekels"])
@pytest.mark.parametrize("accept", [True, False])
def test_an_answer_after_both_listings_are_saved_moves_neither(
    desk: Desk, asked: str, accept: bool
) -> None:
    if asked == "before the shekels":
        dollars_beside_shekels(desk, BY_ISIN, kept=False)
    else:
        shekels_beside_a_dividend(desk)
        desk.load(desk.second, ABROAD, day=JULY)
    desk.load(desk.second, SHEKELS, ABROAD, day=LAST)
    both = desk.held(desk.second) | securities_of(desk, desk.second)
    assert len(both) == 2
    settle(desk, "USD", accept=accept)
    before = where(desk)
    rebuild(desk.session, desk.settings)  # (it may ask whether the two in dollars are one)
    assert where(desk) == before
    for day, rows in (
        (date(2025, 9, 30), (SHEKELS, ABROAD)),
        (date(2025, 10, 31), (ABROAD, SHEKELS)),
    ):
        assert desk.load(desk.second, *rows, day=day).conflicts == []
    assert securities_of(desk, desk.second) == both
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("left", [SHEKELS, ABROAD])
def test_a_replaced_file_with_both_listings_doesnt_stop_a_rebuild(
    desk: Desk, left: SecurityRef
) -> None:
    """A later report of the day took over its rows, and then the dollars are accepted."""
    dollars_beside_shekels(desk, BY_ISIN, kept=False)
    desk.load(desk.second, SHEKELS, ABROAD, day=LAST)
    desk.load(desk.second, left, day=LAST)
    settle(desk, "USD")
    before = where(desk)
    rebuild(desk.session, desk.settings)
    assert where(desk) == before
    rebuild_changes_nothing(desk)


def test_a_replaced_file_with_both_listings_after_the_currency_is_taken_back(desk: Desk) -> None:
    """No stored currency: both of its rows would fit the security with the ISIN."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, DIVIDEND)
    desk.load(desk.first, BY_ISIN, day=JULY)
    shekels = settle(desk, "ILS")
    desk.load(desk.first, replace(ABROAD, currency="EUR"), SHEKELS, day=LAST)
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY), day=LAST)
    take_back(desk, shekels)
    before = where(desk)
    rebuild(desk.session, desk.settings)
    assert where(desk) == before
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("whose", ["the dollars'", "the shekels'"])
def test_a_replaced_file_with_both_listings_after_they_are_merged(desk: Desk, whose: str) -> None:
    """Its rows are gone when an admin says that the two are one."""
    dollars_beside_shekels(desk, BY_ISIN, kept=False)
    holder = desk.second if whose == "the dollars'" else desk.first
    desk.load(holder, SHEKELS, ABROAD, day=LAST)
    if holder is desk.first:
        desk.load(holder, ABROAD, day=date(2025, 9, 30))
    settle(desk, "USD")
    desk.load(holder, ABROAD, day=LAST)
    [claim] = [c for c in claims.open_claims(desk.session) if c.field is ClaimField.ISIN]
    security = desk.session.get_one(Security, claim.security_id)
    other = claims.merges_with(desk.session, security, claim)
    assert other is not None
    claims.accept(desk.session, claim.id, None, other.id)
    desk.session.commit()
    before = where(desk)
    rebuild(desk.session, desk.settings)
    assert where(desk) == before
    rebuild_changes_nothing(desk)


def test_a_files_trades_go_with_its_holding_of_the_same_listing(desk: Desk) -> None:
    """A row's name and kind may differ from the holding's."""
    shared = shekels_beside_a_dividend(desk)
    desk.load(desk.second, ABROAD, day=JULY)
    bought_as = replace(ABROAD, name="Its buy")
    service, imp_id = desk.stage(desk.second, bought_as, trades=True, day=LAST)
    key = service.raw.get(desk.session.get_one(Import, imp_id).raw_path)
    read = desk.reports[key]

    def with_holdings() -> ParseResult:
        result = read()
        result.as_of = LAST
        result.holdings = [
            ParsedHolding(i, r, D(10), {}, price=D(100)) for i, r in enumerate((SHEKELS, ABROAD))
        ]
        return result

    desk.reports[key] = with_holdings
    desk.session.get_one(Import, imp_id).as_of = LAST
    service.commit(imp_id)
    desk.session.commit()
    [bought] = desk.session.scalars(
        select(Transaction.security_id).where(Transaction.import_id == imp_id)
    )
    assert bought != shared and bought in desk.held(desk.second)
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("accept", [None, True])
def test_two_currencies_that_both_wait_are_two_listings_in_a_holdings_report(
    desk: Desk, accept: bool | None
) -> None:
    euros = replace(ABROAD, currency="EUR")
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, DIVIDEND, replace(euros, currency_stated=False), trades=True)
    desk.load(desk.first, BY_ISIN, admin=True)
    assert desk.load(desk.second, ABROAD, euros, day=JULY).conflicts == []
    both = desk.held(desk.second)
    assert len(both) == 2
    if accept:
        settle(desk, "USD")
    rebuild(desk.session, desk.settings)
    assert desk.load(desk.second, euros, ABROAD, day=LAST).conflicts == []
    assert desk.held(desk.second) == both
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("source", [None, CurrencySource.MANUAL])
def test_shekels_beside_dollars_no_report_states_replace_them(
    desk: Desk, source: CurrencySource | None
) -> None:
    """An assumed or picked currency yields to a stated one, also in a file with both."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, SHEKELS, day=JULY)
    [shared] = desk.held(desk.second)
    desk.load(desk.first, DIVIDEND, trades=True, admin=True, account="88")
    security = desk.session.get_one(Security, shared)
    assert security.currency == "USD" and security.currency_source is None
    security.currency_source = source
    desk.session.commit()
    preview = desk.load(desk.second, SHEKELS, ABROAD, day=LAST, admin=True)
    assert "security_changes_for_all" in codes(preview)
    assert security.currency == "ILS" and rows_of(desk, security) == 3  # the dollars aren't there


@pytest.mark.parametrize("rows", [(SHEKELS, IN_DOLLARS), (IN_DOLLARS, SHEKELS)])
def test_a_trade_by_isin_of_a_holding_by_number(
    desk: Desk, rows: tuple[SecurityRef, SecurityRef]
) -> None:
    """The holding in the trade's currency names it by a TASE number."""
    shekels_beside_a_dividend(desk)
    desk.load(desk.second, ABROAD, day=JULY)
    held = tuple(replace(r, isin=ISIN, symbol="FND") for r in rows)
    service, imp_id = desk.stage(desk.second, ABROAD, trades=True, day=LAST)
    imp = desk.session.get_one(Import, imp_id)
    key = service.raw.get(imp.raw_path)
    read = desk.reports[key]

    def with_holdings() -> ParseResult:
        result = read()
        result.as_of = LAST
        result.holdings = [ParsedHolding(i, r, D(10), {}, price=D(100)) for i, r in enumerate(held)]
        return result

    desk.reports[key] = with_holdings
    imp.as_of = LAST
    assert service.commit(imp_id).conflicts == []
    desk.session.commit()
    rebuild(desk.session, desk.settings)


def test_a_holding_by_number_beside_the_dollars_by_isin(desk: Desk) -> None:
    desk.load(desk.first, replace(BOTH, **NO_CURRENCY))
    desk.load(desk.second, DIVIDEND, trades=True)
    desk.load(desk.first, BOTH, admin=True)
    for day in (JULY, LAST):
        assert desk.load(desk.second, BY_NUMBER, ABROAD, day=day).conflicts == []
    assert len(desk.held(desk.second)) == 2
    rebuild(desk.session, desk.settings)
    rebuild_changes_nothing(desk)


def test_a_question_by_another_portfolio_doesnt_stop_a_rebuild_of_both_listings(
    desk: Desk,
) -> None:
    desk.load(desk.first, replace(BOTH, **NO_CURRENCY))
    desk.load(desk.second, DIVIDEND, trades=True)
    desk.load(desk.first, BOTH, admin=True)
    desk.load(desk.second, SHEKELS, ABROAD, day=JULY)
    both = desk.held(desk.second)
    desk.load(third(desk), IN_DOLLARS)
    assert len(both) == 2
    rebuild_changes_nothing(desk)
    assert desk.held(desk.second) == both


def test_both_listings_stay_when_the_other_ones_currency_is_accepted(desk: Desk) -> None:
    """The dollars are on their own listing already, so the shekels needn't leave."""
    desk.load(desk.first, BOTH)
    desk.load(desk.second, SHEKELS, ABROAD)
    both = desk.held(desk.second)
    desk.load(third(desk), IN_DOLLARS)
    settle(desk, "USD")
    rebuild_changes_nothing(desk)
    desk.load(desk.second, SHEKELS, ABROAD, day=JULY)
    assert len(both) == 2 and desk.held(desk.second) == both
    rebuild_changes_nothing(desk)


def test_a_rebuild_keeps_dividends_of_a_file_that_also_has_shekels(desk: Desk) -> None:
    """A later file took over its dividend: the first one read again makes no listing for it."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, DIVIDEND, trades=True, account="88")
    trades_of(desk, desk.second, (replace(SHEKELS, currency_stated=False), 2), (DIVIDEND, 5))
    trades_of(desk, desk.second, (DIVIDEND, 5), (DIVIDEND, 9))
    desk.load(desk.first, BY_ISIN, day=JULY, admin=True)
    assert len({s for _, s in where(desk)}) == 1
    rebuild_changes_nothing(desk)


def test_another_holder_doesnt_move_the_reports_on_a_listing(desk: Desk) -> None:
    """Dollars on a listing of their own stay there whoever else holds the security."""
    desk.load(desk.second, replace(BOTH, **NO_CURRENCY))
    desk.load(desk.second, DIVIDEND, trades=True, account="88")
    desk.load(desk.second, BOTH, day=JULY)
    desk.load(desk.second, ABROAD, account="88")
    [own] = securities_of(desk, desk.second) - {desk.number().id}
    desk.load(desk.first, BY_ISIN)
    desk.load(desk.second, ABROAD, day=JULY, account="88")
    assert rows_of(desk, desk.session.get_one(Security, own)) == 2 and desk.open() == []
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("source", [None, CurrencySource.MANUAL])
@pytest.mark.parametrize("admin", [True, False])
def test_dividends_dont_change_a_currency_no_report_states(
    desk: Desk, source: CurrencySource | None, admin: bool
) -> None:
    shared = shekels_beside_a_dividend(desk)
    desk.session.get_one(Security, shared).currency_source = source
    desk.session.commit()
    desk.load(desk.second, ABROAD, day=JULY, admin=admin)
    assert desk.session.get_one(Security, shared).currency == "ILS"
    assert desk.held(desk.second).isdisjoint({shared})


def test_another_price_unit_is_another_listing_where_nobody_was_asked(desk: Desk) -> None:
    agorot = replace(SHEKELS, price_unit=PriceUnit.AGOROT)
    desk.load(desk.first, agorot)
    desk.load(desk.second, agorot, trades=True)
    desk.load(desk.second, SHEKELS, day=JULY)
    assert len(securities_of(desk, desk.second)) == 2
    rebuild_changes_nothing(desk)


def test_a_rebuild_leaves_an_account_split_before_as_it_is(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    security = dollars_beside_shekels(desk, BY_ISIN, kept=True)
    with monkeypatch.context() as before:
        before.setattr(ImportService, "_followed", lambda *_: None)
        desk.load(desk.second, ABROAD)
    assert desk.held(desk.second).isdisjoint({security.id})
    rebuild_changes_nothing(desk)


def listing_beside_dollars(desk: Desk) -> tuple[Portfolio, int, int]:
    """An admin accepted dollars for a security whose currency nobody knew, and a third
    portfolio's shekel report by ISIN went to a listing of its own: the portfolio, its listing,
    and the answer."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, DOLLARS_BY_ISIN)
    dollars = settle(desk, "USD")
    other = third(desk)
    desk.load(other, SHEKELS)
    [own] = desk.held(other)
    assert own not in desk.held(desk.first)
    return other, own, dollars


def take_back(desk: Desk, claim_id: int) -> None:
    claims.undo(desk.session, claim_id)
    desk.session.commit()


def securities_of(desk: Desk, portfolio: Portfolio) -> set[int]:
    imports = set(desk.session.scalars(select(Import.id).where(
        Import.portfolio_id == portfolio.id)))  # fmt: skip
    return {s for i, s in where(desk) if i in imports}


@pytest.mark.parametrize("stated", [True, False])
def test_a_listing_of_its_own_stays_when_the_currency_is_unknown_again(
    desk: Desk, stated: bool
) -> None:
    """#182: no stored currency fits any report, also one whose portfolio is on a listing."""
    says = replace(SHEKELS, currency_stated=stated)
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    before = desk.facts(), where(desk)
    rebuild(desk.session, desk.settings)
    assert (desk.facts(), where(desk)) == before
    # The next reports stay too: one that replaces the only rows there, a later day's, trades,
    # another account's.
    desk.load(other, says)
    desk.load(other, says, day=JULY)
    desk.load(other, says, trades=True)
    desk.load(other, says, account="88")
    assert securities_of(desk, other) == {own}
    rebuild_changes_nothing(desk)
    # Someone with no rows there is on the one with the ISIN, as before.
    fourth = Portfolio(name="Fourth")
    desk.session.add(fourth)
    desk.session.commit()
    desk.load(fourth, SHEKELS)
    assert desk.held(fourth) == desk.held(desk.first) == desk.held(desk.second) != {own}
    # And so it goes on once an admin accepts the shekels that the fourth one's report states.
    settle(desk, "ILS")
    desk.load(other, says, day=date(2025, 8, 31))
    desk.load(fourth, SHEKELS, day=JULY)
    assert securities_of(desk, other) == {own} and own not in desk.held(fourth)
    rebuild_changes_nothing(desk)


def test_an_admin_is_asked_whether_a_listing_is_the_one_with_the_isin(desk: Desk) -> None:
    """With no currency stored nothing says that they are two, and only an admin may join them."""
    other, own, dollars = listing_beside_dollars(desk)
    assert desk.open() == []
    take_back(desk, dollars)
    preview = desk.load(other, SHEKELS, day=JULY)
    assert codes(preview) == ["security_checked"]
    assert desk.open(other) == [(ClaimField.ISIN, ISIN)]
    [claim] = claims.open_claims(desk.session, other.id)
    [shared] = desk.held(desk.first)
    claims.accept(desk.session, claim.id, None, shared)
    desk.session.commit()
    assert {s for _, s in where(desk)} == {own}
    rebuild_changes_nothing(desk)
    desk.load(other, SHEKELS, day=date(2025, 8, 31))
    desk.load(desk.second, DOLLARS_BY_ISIN, day=JULY)
    assert {s for _, s in where(desk)} == {own}


ALONE_FND = replace(SHEKELS, isin=None, key="FND")


def merge_listings(desk: Desk, other: Portfolio) -> None:
    """An admin says that the listing and the one with the ISIN are one."""
    [claim] = [c for c in claims.open_claims(desk.session, other.id) if c.field is ClaimField.ISIN]
    security = desk.session.get_one(Security, claim.security_id)
    duplicate = claims.merges_with(desk.session, security, claim)
    assert duplicate is not None
    claims.accept(desk.session, claim.id, None, duplicate.id)
    desk.session.commit()


@pytest.mark.parametrize("left", [[SHEKELS], [replace(SHEKELS, symbol="FNDX")], []])
def test_a_replaced_file_with_two_symbols_after_the_listings_are_merged(
    desk: Desk, left: list[SecurityRef]
) -> None:
    """#209: both of its rows are on one security by now, and none is left."""
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    desk.load(other, SHEKELS, replace(SHEKELS, symbol="FNDX"), day=JULY)
    assert len(desk.held(other)) == 2
    desk.load(other, *left, day=JULY)
    desk.load(other, SHEKELS, day=LAST)
    merge_listings(desk, other)
    assert {s for _, s in where(desk)} == {own}
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("trades", [True, False])
def test_a_report_by_the_symbol_alone_stays_after_the_listings_are_merged(
    desk: Desk, trades: bool
) -> None:
    """#209: the one that is left has an ISIN, which such a report doesn't give."""
    other, own, dollars = listing_beside_dollars(desk)
    desk.load(other, ALONE_FND, account="88", trades=trades)
    assert desk.held(other) == {own}
    take_back(desk, dollars)
    desk.load(other, SHEKELS, day=JULY)
    merge_listings(desk, other)
    assert {s for _, s in where(desk)} == {own}
    rebuild_changes_nothing(desk)
    desk.load(other, ALONE_FND, account="88", day=JULY, trades=trades)
    assert {s for _, s in where(desk)} == {own}
    rebuild_changes_nothing(desk)


def merged_with_a_report_by_symbol(desk: Desk) -> tuple[Portfolio, int]:
    """The listing is merged with the one that has the ISIN; account 88 names its symbol alone."""
    other, own, dollars = listing_beside_dollars(desk)
    desk.load(other, ALONE_FND, account="88")
    take_back(desk, dollars)
    desk.load(other, SHEKELS, day=JULY)
    merge_listings(desk, other)
    return other, own


def test_a_symbol_alone_is_the_merged_one_only_where_the_portfolios_reports_are_on_it(
    desk: Desk,
) -> None:
    other, own = merged_with_a_report_by_symbol(desk)
    # Somebody else's report by the symbol alone is a listing of its own, as ever.
    fourth = Portfolio(name="Fourth")
    desk.session.add(fourth)
    desk.session.commit()
    desk.load(fourth, ALONE_FND)
    assert own not in desk.held(fourth)
    # It takes none of this portfolio's, which go on with the merged one, in any account.
    desk.load(other, ALONE_FND, day=LAST, account="88")
    desk.load(other, ALONE_FND, day=LAST, account="99")
    assert securities_of(desk, other) == {own}
    # Another currency or a coin with that symbol is something else.
    desk.load(other, replace(ALONE_FND, currency="USD"), day=LAST, account="66")
    desk.load(other, replace(ALONE_FND, price_unit=PriceUnit.CRYPTO), day=LAST, account="55")
    assert len(securities_of(desk, other)) == 3
    rebuild_changes_nothing(desk)


def test_a_report_by_the_symbol_alone_again_after_one_by_isin_stays(desk: Desk) -> None:
    other, own = merged_with_a_report_by_symbol(desk)
    desk.load(other, SHEKELS, day=JULY, account="88")
    desk.load(other, ALONE_FND, day=LAST, account="88")
    assert securities_of(desk, other) == {own}
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("trades", [True, False])
def test_few_files_are_read_to_know_where_a_symbol_alone_is(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, trades: bool
) -> None:
    """The portfolio has a security with that symbol, which its many reports name by the ISIN."""
    for month in range(1, 9):
        desk.load(desk.first, SHEKELS, day=date(2025, month, 28))
    service, imp_id = desk.stage(desk.first, ALONE_FND, day=LAST, account="88", trades=trades)
    read, parsed = service._parse, set()

    def parse(imp: Import) -> ParseResult:
        parsed.add(imp.id)
        return read(imp)

    monkeypatch.setattr(service, "_parse", parse)
    service.commit(imp_id)
    assert len(parsed) <= 3
    assert len(securities_of(desk, desk.first)) == 2


@pytest.mark.parametrize("trades", [True, False])
@pytest.mark.parametrize("says", [
    {"key": ISIN, "symbol": None},  # the merge gives it the real symbol
    {"price_unit": PriceUnit.AGOROT},
    NO_CURRENCY,
])  # fmt: skip
def test_other_ways_to_name_the_symbol_alone_stay_too(
    desk: Desk, says: dict[str, object], trades: bool
) -> None:
    other, own, dollars = listing_beside_dollars(desk)
    if "key" in says:  # (manual history, with the ISIN for a symbol)
        listing = desk.session.get_one(Security, own)
        listing.symbol = ISIN
        desk.session.commit()
    alone = replace(ALONE_FND, **says)  # type: ignore[arg-type]
    desk.load(other, alone, account="88", trades=trades)
    assert desk.held(other) == {own}
    claims.undo(desk.session, dollars)
    desk.session.commit()
    both = desk.session.get_one(Security, own)
    [shared] = desk.held(desk.first)
    merge_security(desk.session, desk.session.get_one(Security, shared), both)
    both.isin, both.symbol = ISIN, "FND"
    desk.session.commit()
    rebuild_changes_nothing(desk)
    desk.load(other, alone, account="88", trades=trades, day=JULY)
    assert {s for _, s in where(desk)} == {own}
    rebuild_changes_nothing(desk)


MANUAL_FND = SecurityRef(
    key="FND", currency="ILS", price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF
)


def test_manual_history_of_one_symbol_in_two_currencies_stays_apart(desk: Desk) -> None:
    """Its rows state no currency of the security: the other listing would fit them too."""
    other, own, dollars = listing_beside_dollars(desk)
    both = MANUAL_FND, replace(MANUAL_FND, currency="USD")
    desk.load(other, *both, trades=True, account="88")
    [abroad] = securities_of(desk, other) - {own}
    take_back(desk, dollars)
    desk.load(other, SHEKELS, day=JULY)
    merge_listings(desk, other)

    def on() -> set[tuple[str, int | None]]:
        return {(t.currency, t.security_id) for t in desk.session.scalars(select(Transaction))}

    assert on() == {("ILS", own), ("USD", abroad)}
    rebuild_changes_nothing(desk)
    desk.load(other, *both, trades=True, account="88")
    desk.load(other, MANUAL_FND, trades=True, account="99")
    desk.load(other, replace(MANUAL_FND, **NO_CURRENCY), trades=True, account="66")
    assert on() == {("ILS", own), ("USD", abroad)}
    rebuild_changes_nothing(desk)


def mixed(desk: Desk, portfolio: Portfolio, trade: SecurityRef, *held: SecurityRef) -> int:
    """A report of trades in one listing and of holdings; its import."""
    service, imp_id = desk.stage(portfolio, trade, trades=True)
    [read] = list(desk.reports.values())[-1:]

    def with_holdings() -> ParseResult:
        result = read()
        result.as_of = DAY
        result.holdings = [ParsedHolding(9 + i, r, D(10), {}, price=D(100))
                           for i, r in enumerate(held)]  # fmt: skip
        return result

    desk.reports[list(desk.reports)[-1]] = with_holdings
    imp = desk.session.get_one(Import, imp_id)
    imp.as_of = DAY
    service.commit(imp_id)
    desk.session.commit()
    return imp_id


@pytest.mark.parametrize("says", [{"currency": "USD"}, {"price_unit": PriceUnit.CRYPTO}])
def test_replaced_trades_by_the_symbol_alone_arent_the_holding_by_isin(
    desk: Desk, says: dict[str, object]
) -> None:
    """The holding is the only row left of a file whose trades are in something else."""
    trade = replace(ALONE_FND, **says)  # type: ignore[arg-type]
    mixed(desk, desk.first, trade, SHEKELS)
    desk.load(desk.first, trade, trades=True)
    assert len(securities_of(desk, desk.first)) == 2
    rebuild_changes_nothing(desk)


def test_replaced_trades_by_the_symbol_alone_arent_a_dividend_by_number(desk: Desk) -> None:
    """The dividend, paid in the trade's currency, is the only row left of the file."""
    numbered = replace(BY_NUMBER, symbol="FND")
    trade = replace(ALONE_FND, currency="USD")
    desk.load(desk.first, numbered)
    paid = replace(numbered, currency="USD", currency_stated=False)
    trades_of(desk, desk.first, (paid, 1), (trade, 3))
    trades_of(desk, desk.first, (trade, 3))
    assert len(securities_of(desk, desk.first)) == 2
    rebuild_changes_nothing(desk)


def test_a_rebuild_keeps_the_question_of_replaced_holdings(desk: Desk) -> None:
    """Its trades still have rows of the security."""
    desk.load(desk.second, BY_NUMBER)
    mixed(desk, desk.first, BY_NUMBER, replace(BY_NUMBER, symbol="FND"))
    desk.load(desk.first)
    assert desk.open() == [(ClaimField.SYMBOL, "FND")]
    rebuild_changes_nothing(desk)


def test_an_admins_trades_that_merge_the_listing_go_on_with_it(desk: Desk) -> None:
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    desk.load(other, SHEKELS, ALONE_FND, trades=True, day=LAST, admin=True)
    assert {s for _, s in where(desk)} == {own}
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("admin", [True, False])
def test_holdings_with_both_names_of_the_listing_are_refused(desk: Desk, admin: bool) -> None:
    """The portfolio's reports have both names on it, whoever imports."""
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    service, imp_id = desk.stage(other, SHEKELS, ALONE_FND, day=LAST, admin=admin)
    assert [c.code for c in service.preview(imp_id).conflicts] == ["security_twice"]
    assert securities_of(desk, other) == {own}


def test_a_symbol_alone_has_one_security_in_a_file_that_also_holds_it_by_isin(desk: Desk) -> None:
    """#218: its trade stayed on the merged one, and the next rebuild moved it to the holding."""
    other, own = merged_with_a_report_by_symbol(desk)
    imp = mixed(desk, other, ALONE_FND, SHEKELS, ALONE_FND)
    traded = desk.session.scalars(
        select(Transaction.security_id).where(Transaction.import_id == imp)
    ).one()
    held = set(
        desk.session.scalars(
            select(HoldingsSnapshot.security_id).where(HoldingsSnapshot.import_id == imp)
        )
    )
    assert traded != own and held == {own, traded}
    rebuild_changes_nothing(desk)


def test_a_holdings_report_with_the_merged_one_and_its_symbol_alone_keeps_both(desk: Desk) -> None:
    """A day holds one row of a security, so one of them has to be another."""
    other, own = merged_with_a_report_by_symbol(desk)
    assert desk.load(other, SHEKELS, ALONE_FND, day=LAST).conflicts == []
    assert len(securities_of(desk, other)) == 2
    rebuild_changes_nothing(desk)
    # The next one by the symbol alone goes where the last one was.
    desk.load(other, ALONE_FND, day=LAST, account="88")
    assert [s for _, s in where(desk)].count(own) == len(where(desk)) - 2
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("theirs", [True, False])
def test_trades_by_both_names_are_on_the_merged_one(desk: Desk, theirs: bool) -> None:
    """Also where no report names the symbol alone without the ISIN beside it."""
    other, own, dollars = listing_beside_dollars(desk)
    both = ALONE_FND, replace(SHEKELS, symbol="FNDX")
    take_back(desk, dollars)
    desk.load(other, *both, trades=True)
    desk.load(other, SHEKELS, day=JULY)
    merge_listings(desk, other)
    assert securities_of(desk, other) == {own}
    rebuild_changes_nothing(desk)
    if theirs:  # somebody else's listing with the symbol
        desk.load(desk.second, ALONE_FND, account="88")
    desk.load(other, ALONE_FND, trades=True, day=JULY, account="88")
    assert securities_of(desk, other) == {own}
    rebuild_changes_nothing(desk)


def test_a_report_by_the_symbol_alone_stays_after_a_second_merge(desk: Desk) -> None:
    """The merged one turns out to be a TASE number's too, in an admin's import that also names
    the symbol alone."""
    other, own = merged_with_a_report_by_symbol(desk)
    desk.load(other, BY_NUMBER, account="66")
    number = desk.number()
    desk.load(other, ALONE_FND, BOTH, ALONE_FND, trades=True, day=LAST, account="55", admin=True)
    assert {s for _, s in where(desk)} == {number.id} != {own}
    before = where(desk)
    rebuild(desk.session, desk.settings)
    assert where(desk) == before
    desk.load(other, ALONE_FND, day=LAST, account="88")
    assert {s for _, s in where(desk)} == {number.id}


def test_listings_of_one_currency_both_stay_when_it_is_unknown_again(desk: Desk) -> None:
    """Two listings in shekels, told apart by their symbols, aren't one security on two rows."""
    other, _, dollars = listing_beside_dollars(desk)
    both = SHEKELS, replace(SHEKELS, symbol="FNDX")
    desk.load(other, *both)
    listings = desk.held(other)
    take_back(desk, dollars)
    assert desk.load(other, *both, day=JULY).conflicts == []
    assert len(listings) == 2 and securities_of(desk, other) == listings
    rebuild_changes_nothing(desk)


RENAMED = replace(SHEKELS, symbol="FNDX")
AUGUST, SEPTEMBER = date(2025, 8, 31), date(2025, 9, 30)


@pytest.mark.parametrize("stated", [True, False])
@pytest.mark.parametrize("day", [DAY, JULY])  # on the same day it replaces the only rows there
@pytest.mark.parametrize("trades", [True, False])
def test_a_renamed_symbol_stays_on_the_only_listing(
    desk: Desk, stated: bool, day: date, trades: bool
) -> None:
    """#198: the symbol alone finds a listing of its own, so a new one has to be followed."""
    says = replace(RENAMED, currency_stated=stated)
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    desk.load(other, says, day=day, trades=trades)
    if trades:
        desk.load(other, says, day=day)
    assert securities_of(desk, other) == {own}
    rebuild_changes_nothing(desk)
    # So do the next ones: again, another account's, the old symbol, a third one.
    desk.load(other, says, day=AUGUST)
    desk.load(other, says, account="88")
    desk.load(other, SHEKELS, day=SEPTEMBER)
    desk.load(other, replace(says, symbol="FNDY"), day=LAST)
    assert securities_of(desk, other) == {own}
    rebuild_changes_nothing(desk)
    # Somebody who has no rows there is on the one with the ISIN.
    desk.load(desk.second, RENAMED, day=JULY)
    assert own not in desk.held(desk.second)


@pytest.mark.parametrize("currency", ["USD", "ILS"])
@pytest.mark.parametrize("theirs", [True, False])
def test_a_renamed_symbol_stays_when_a_currency_is_accepted_again(
    desk: Desk, currency: str, theirs: bool
) -> None:
    """Also when another portfolio has a listing of its own with the new symbol (`theirs`)."""
    other, own, dollars = listing_beside_dollars(desk)
    if theirs:
        fourth = Portfolio(name="Fourth")
        desk.session.add(fourth)
        desk.session.commit()
        desk.load(fourth, RENAMED)
        assert own not in desk.held(fourth)
    take_back(desk, dollars)
    desk.load(other, RENAMED, day=JULY)
    desk.load(desk.second, replace(BY_ISIN, currency=currency), day=JULY)
    settle(desk, currency)
    before = where(desk)
    rebuild(desk.session, desk.settings)
    assert where(desk) == before
    desk.load(other, RENAMED, day=AUGUST)
    desk.load(other, RENAMED, day=AUGUST, trades=True)
    assert securities_of(desk, other) == {own}
    rebuild_changes_nothing(desk)


def test_a_renamed_symbol_beside_the_dollars_of_one_file_stays(desk: Desk) -> None:
    """The portfolio also holds the dollar shares, which are on the one with the ISIN."""
    other, own, dollars = listing_beside_dollars(desk)
    desk.load(other, ABROAD, SHEKELS)
    both = desk.held(other)
    take_back(desk, dollars)
    for day in (JULY, AUGUST):
        desk.load(other, ABROAD, RENAMED, day=day)
    assert len(both) == 2 and securities_of(desk, other) == both
    desk.load(desk.second, DOLLARS_BY_ISIN, day=JULY)
    rebuild_changes_nothing(desk)
    on_own = [i for i, s in where(desk) if s == own]
    assert len(on_own) == 3


def test_a_new_symbol_beside_two_listings_is_on_neither(desk: Desk) -> None:
    other, _, dollars = listing_beside_dollars(desk)
    desk.load(other, SHEKELS, RENAMED)
    listings = desk.held(other)
    take_back(desk, dollars)
    desk.load(other, replace(SHEKELS, symbol="FNDY"), day=JULY)
    assert len(listings) == 2
    assert securities_of(desk, other) == listings | desk.held(desk.first)
    before = where(desk)
    rebuild(desk.session, desk.settings)
    assert where(desk) == before


@pytest.mark.parametrize("trades", [True, False])
@pytest.mark.parametrize("old", [SHEKELS, replace(SHEKELS, isin=None, key="FND")])
def test_a_file_with_the_old_symbol_too_has_two_listings(
    desk: Desk, trades: bool, old: SecurityRef
) -> None:
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    assert desk.load(other, old, RENAMED, day=JULY, trades=trades).conflicts == []
    both = {own} | desk.held(desk.first)
    assert securities_of(desk, other) == both
    # The new symbol is the other one's from now on.
    desk.load(other, RENAMED, day=AUGUST)
    desk.load(other, SHEKELS, day=SEPTEMBER)
    assert desk.load(other, SHEKELS, RENAMED, day=LAST).conflicts == []
    assert securities_of(desk, other) == both
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("dollars_too", [True, False])
@pytest.mark.parametrize("account", ["77", "88"])
def test_a_rebuild_leaves_rows_taken_for_renamed_where_they_were(
    desk: Desk, dollars_too: bool, account: str
) -> None:
    """A later file names both symbols: they were two listings after all. Moving the earlier rows
    could put a file's dollars and shekels on one security, which can't be saved."""
    other, own, dollars = listing_beside_dollars(desk)
    more = [ABROAD] if dollars_too else []
    desk.load(other, *more, SHEKELS)
    take_back(desk, dollars)
    desk.load(other, *more, RENAMED, day=JULY)
    desk.load(other, *more, RENAMED, day=JULY)  # (the first one's rows are all replaced)
    [shared] = desk.held(desk.first)
    assert securities_of(desk, other) == ({own, shared} if dollars_too else {own})
    assert desk.load(other, SHEKELS, RENAMED, day=AUGUST, account=account).conflicts == []
    desk.load(other, RENAMED, day=SEPTEMBER)
    assert (max(i for i, _ in where(desk)), shared) in where(desk)
    rebuild_changes_nothing(desk)


def test_a_followed_row_stays_in_a_rebuild_after_the_dollars_are_accepted_again(desk: Desk) -> None:
    """Rows with the new symbol on the one with the ISIN don't mean that they replaced it."""
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    desk.load(other, RENAMED, day=JULY)
    desk.load(other, SHEKELS, RENAMED, day=JULY, trades=True)
    desk.load(desk.second, DOLLARS_BY_ISIN, day=JULY)
    settle(desk, "USD")
    for _ in range(2):
        rebuild(desk.session, desk.settings)
        [row] = desk.session.scalars(
            select(HoldingsSnapshot)
            .join(Account)
            .where(Account.portfolio_id == other.id, HoldingsSnapshot.as_of == JULY)
        )
        assert row.security_id == own


ALONE = replace(SHEKELS, isin=None, key="FNDX", symbol="FNDX")


@pytest.mark.parametrize("trades", [True, False])
def test_a_file_with_the_new_symbol_also_alone_keeps_both(desk: Desk, trades: bool) -> None:
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    for day in (JULY, AUGUST):
        loaded = desk.load(other, RENAMED, ALONE, day=day, trades=trades)
        assert loaded.conflicts == []
        rebuild_changes_nothing(desk)
    assert len(securities_of(desk, other)) == 2 and own in securities_of(desk, other)


def test_a_followed_symbol_stays_when_another_file_names_it_alone(desk: Desk) -> None:
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    desk.load(other, RENAMED, day=JULY)
    desk.load(other, ALONE, day=JULY, account="88")
    desk.load(other, RENAMED, day=AUGUST)
    assert [s for _, s in where(desk)].count(own) == 3
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("followed", [True, False])
def test_manual_history_doesnt_hide_whose_a_listing_is(desk: Desk, followed: bool) -> None:
    """It names securities by their symbols alone, in the account that the reports are for."""
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    if followed:
        desk.load(other, RENAMED, day=JULY)
    desk.load(other, replace(ALONE, key="FND", symbol=None), day=date(2025, 1, 31))
    manual = desk.session.scalars(select(Import).order_by(Import.id.desc())).first()
    assert manual is not None
    manual.parser_version = MANUAL_PREFIX + "test"
    desk.session.commit()
    desk.load(other, RENAMED, day=AUGUST)
    assert securities_of(desk, other) == {own}
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("beside", [BY_NUMBER, ABROAD])
@pytest.mark.parametrize("dollars_too", [True, False])
def test_a_followed_symbol_stays_when_the_old_ones_file_is_partly_replaced(
    desk: Desk, beside: SecurityRef, dollars_too: bool
) -> None:
    """Files of overlapping periods: the one that named the old symbol has only other rows left."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, DOLLARS_BY_ISIN)
    dollars = settle(desk, "USD")
    other = third(desk)
    trades_of(desk, other, (beside, 1), (SHEKELS, 3))
    [own] = [s.id for s in desk.session.scalars(select(Security)) if s.symbol == "FND"
             and s.isin is None]  # fmt: skip
    take_back(desk, dollars)
    if dollars_too:
        desk.load(other, ABROAD, RENAMED, day=JULY)
    for months in ((2, 5), (6, 8)):
        trades_of(desk, other, *((RENAMED, month) for month in months))
    assert [s for _, s in where(desk)].count(own) == 4 + dollars_too
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("trades", [True, False])
@pytest.mark.parametrize("replaced", [True, False])  # no rows left of the one with the symbol
@pytest.mark.parametrize("dollars_too", [True, False])  # the other fund's, a listing of its own
@pytest.mark.parametrize("symbols", [("ZED", "FNDX"), (None, None)])
def test_a_rebuild_keeps_two_funds_with_one_symbol_apart(
    desk: Desk,
    trades: bool,
    replaced: bool,
    dollars_too: bool,
    symbols: tuple[str | None, str | None],
) -> None:
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    fund = replace(SHEKELS, isin=OTHER_ISIN, key=OTHER_ISIN)  # with the same symbol
    desk.load(other, fund, day=JULY)
    [second] = desk.held(other) - {own}
    both = [replace(x, symbol=s) for x, s in zip((fund, SHEKELS), symbols, strict=True)]
    more = [replace(both[0], currency="USD")] if dollars_too else []
    desk.load(other, *both, *more, day=AUGUST, trades=trades)
    if replaced:
        desk.load(other, both[0], day=JULY)
    assert securities_of(desk, other) >= {own, second}
    assert len(securities_of(desk, other)) == 2 + dollars_too
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize(
    "case", ["held", "new to the portfolio", "known by number", "on a listing of its own"]
)
def test_few_files_are_read_when_nothing_is_renamed(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A portfolio with securities it names by their symbols alone. Neither the files read nor the
    queries grow with its earlier imports, nor the queries with each pair of securities."""
    alone = [replace(ALONE, key=f"ALONE{i}", symbol=f"ALONE{i}") for i in range(6)]
    own = case == "on a listing of its own"  # the dollar shares beside the shekels
    desk.load(desk.second, BOTH if case == "known by number" else BY_ISIN)
    said = {"held": [BY_ISIN], "known by number": [BOTH]}.get(case, [ABROAD] if own else [])
    for month in range(1, 9):
        desk.load(desk.first, *alone, *said, day=date(2025, month, 28))
    service, imp_id = desk.stage(desk.first, *alone, ABROAD if own else SHEKELS, day=LAST)
    read, parsed = service._parse, set()

    def parse(imp: Import) -> ParseResult:
        parsed.add(imp.id)
        return read(imp)

    monkeypatch.setattr(service, "_parse", parse)
    queries = count()
    event.listen(desk.session.get_bind(), "before_cursor_execute", lambda *_: next(queries))
    assert service.preview(imp_id).conflicts == []
    assert len(parsed) <= 2
    assert next(queries) < 150


def test_a_listing_of_something_else_takes_no_renamed_symbol(desk: Desk) -> None:
    """Two securities, each with a listing of its own, both renamed in one file; and one that the
    portfolio names by its symbol alone."""
    other, own, dollars = listing_beside_dollars(desk)
    second = {"isin": OTHER_ISIN, "key": OTHER_ISIN}
    desk.load(desk.first, replace(BY_ISIN, **second, **NO_CURRENCY), account="99")
    desk.load(desk.second, replace(DOLLARS_BY_ISIN, **second), account="99")
    more = settle(desk, "USD")
    two = replace(SHEKELS, **second, symbol="TWO")
    desk.load(other, SHEKELS, two, replace(SHEKELS, isin=None, key="ALONE", symbol="ALONE"))
    listings = desk.held(other)
    take_back(desk, dollars)
    take_back(desk, more)
    two = replace(two, symbol="TWOX")
    for day in (DAY, JULY):
        assert desk.load(other, RENAMED, two, day=day).conflicts == []
    assert len(listings) == 3 and len(desk.held(other)) == 2 and own in desk.held(other)
    assert desk.held(other) < listings
    rebuild_changes_nothing(desk)
    third_isin = replace(SHEKELS, isin="IL0033333333", key="IL0033333333", symbol="NEW")
    desk.load(desk.first, replace(third_isin, **NO_CURRENCY), account="55")
    desk.load(other, third_isin, day=AUGUST)
    assert len(securities_of(desk, other)) == 3


def test_a_renamed_symbol_is_followed_when_a_file_is_gone(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the report was matched to says whose rows the listing has."""
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    service, imp_id = desk.stage(other, RENAMED, day=JULY)
    read = service._parse

    def parse(imp: Import) -> ParseResult:
        if imp.id != imp_id:
            raise FileNotFoundError
        return read(imp)

    monkeypatch.setattr(service, "_parse", parse)
    service.commit(imp_id)
    assert securities_of(desk, other) == {own}


def test_an_import_that_merges_a_renamed_listing_goes_on_with_it(desk: Desk) -> None:
    other, own, dollars = listing_beside_dollars(desk)
    leave(desk, desk.first, desk.second)
    take_back(desk, dollars)
    desk.load(other, RENAMED, RENAMED, trades=True, day=LAST)
    assert securities_of(desk, other) == {own}
    assert desk.session.get_one(Security, own).isin == ISIN
    before = where(desk)
    rebuild(desk.session, desk.settings)
    assert where(desk) == before


def leave(desk: Desk, *portfolios: Portfolio) -> None:
    """Their reports of the day don't have the security any more."""
    for portfolio in portfolios:
        desk.load(portfolio, replace(BY_NUMBER, key="2222222"))


@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.parametrize("trades", [True, False])
def test_an_import_that_merges_the_listings_goes_on_with_the_one_left(
    desk: Desk, admin: bool, trades: bool
) -> None:
    """An admin's import, or the only holder's, merges the one with the ISIN into the first
    listing it names and that one into the next: the rows after them go there too."""
    other, _, dollars = listing_beside_dollars(desk)
    renamed = replace(SHEKELS, symbol="FNDX")
    desk.load(other, SHEKELS, renamed, day=JULY, trades=True, account="88")
    assert len(securities_of(desk, other)) == 2
    if not admin:
        leave(desk, desk.first, desk.second)
    take_back(desk, dollars)
    if trades:
        desk.load(other, SHEKELS, renamed, SHEKELS, trades=True, day=LAST, admin=admin)
    else:
        desk.load(other, SHEKELS, day=LAST, admin=admin)
        desk.load(other, renamed, day=date(2025, 9, 30), admin=admin)
    assert len(securities_of(desk, other)) == 1
    before = where(desk)
    rebuild(desk.session, desk.settings)
    assert where(desk) == before
    desk.load(other, SHEKELS, day=date(2025, 10, 31), admin=admin)
    assert len(securities_of(desk, other)) == 1


@pytest.mark.parametrize("admin", [True, False])
def test_a_holdings_report_with_both_listings_merges_neither(desk: Desk, admin: bool) -> None:
    """Either fits the one with the ISIN, but a day holds one row of each."""
    other, _, dollars = listing_beside_dollars(desk)
    renamed = replace(SHEKELS, symbol="FNDX")
    desk.load(other, SHEKELS, renamed, day=JULY)
    if not admin:
        leave(desk, desk.first, desk.second)
    take_back(desk, dollars)
    both = securities_of(desk, other)
    assert desk.load(other, SHEKELS, renamed, day=LAST, admin=admin).conflicts == []
    assert securities_of(desk, other) == both and len(both) == 2
    rebuild_changes_nothing(desk)


@pytest.mark.parametrize("rows", [(SHEKELS,), (SHEKELS, ABROAD), (ABROAD, SHEKELS)])
def test_listings_held_on_one_day_are_not_merged_by_their_only_holder(
    desk: Desk, rows: tuple[SecurityRef, ...]
) -> None:
    """The dollars and the shekels are on one day, so they can't be one: the import is saved."""
    other, own, dollars = listing_beside_dollars(desk)
    desk.load(other, ABROAD, SHEKELS)
    both = desk.held(other)
    leave(desk, desk.first, desk.second)
    take_back(desk, dollars)
    service, imp_id = desk.stage(other, *rows, day=JULY)
    assert service.preview(imp_id).conflicts == []
    service.commit(imp_id)
    desk.session.commit()
    assert own in both and desk.held(other) == both
    rebuild(desk.session, desk.settings)
    july = desk.session.scalars(select(HoldingsSnapshot).where(HoldingsSnapshot.as_of == JULY))
    assert len({h.security_id for h in july}) == len(rows)
    assert len(securities_of(desk, other)) == 2


def test_a_file_that_names_the_symbol_alone_too_keeps_both(desk: Desk) -> None:
    alone = replace(SHEKELS, isin=None, key="FND")
    desk.load(desk.second, SHEKELS, alone, SHEKELS, trades=True)
    assert len(securities_of(desk, desk.second)) == 2
    rebuild_changes_nothing(desk)


def test_a_rebuild_leaves_rows_split_by_an_answer_taken_back_as_they_are(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    other, _, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    with monkeypatch.context() as before:
        before.setattr(ImportService, "_followed", lambda *_: None)
        desk.load(other, SHEKELS, day=JULY)
    assert len(securities_of(desk, other)) == 2
    rebuild_changes_nothing(desk)


def test_rows_on_the_one_with_the_isin_first_leave_the_listings(desk: Desk) -> None:
    """The portfolio's older rows by that ISIN are on the security that has it."""
    other = third(desk)
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(other, SHEKELS)
    [shared] = desk.held(other)
    own = Security(symbol="FND", name="Fund abroad", currency="ILS",
                   price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
    desk.session.add(own)
    desk.load(other, SHEKELS, day=JULY)
    for row in desk.session.scalars(select(HoldingsSnapshot).where(HoldingsSnapshot.as_of == JULY)):
        row.security_id = own.id  # as an earlier version could leave them
    desk.session.commit()
    assert securities_of(desk, other) == {own.id, shared}
    rebuild_changes_nothing(desk)


def test_rows_that_name_the_symbol_alone_dont_move_a_report_by_isin(desk: Desk) -> None:
    other = third(desk)
    desk.load(other, replace(SHEKELS, isin=None, key="FND"))
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    [listing] = desk.held(other)
    desk.load(other, SHEKELS, account="88")
    assert securities_of(desk, other) == {listing, *desk.held(desk.first)}
    rebuild_changes_nothing(desk)


def test_a_listings_file_that_is_gone_still_keeps_its_rows_together(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    other, own, dollars = listing_beside_dollars(desk)
    take_back(desk, dollars)
    service, imp_id = desk.stage(other, SHEKELS, day=JULY)
    read = service._parse

    def parse(imp: Import) -> ParseResult:
        if imp.id != imp_id:
            raise FileNotFoundError
        return read(imp)

    monkeypatch.setattr(service, "_parse", parse)
    service.commit(imp_id)
    assert securities_of(desk, other) == {own}


def test_a_file_that_is_gone_still_keeps_its_portfolios_rows_together(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    security = dollars_beside_shekels(desk, BY_ISIN, kept=False)
    service, imp_id = desk.stage(desk.second, ABROAD)
    read = service._parse

    def parse(imp: Import) -> ParseResult:
        if imp.id != imp_id:
            raise FileNotFoundError
        return read(imp)

    monkeypatch.setattr(service, "_parse", parse)
    service.commit(imp_id)
    assert desk.held(desk.second) == {security.id}


def test_an_accepted_isin_a_report_relied_on_cant_be_undone(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BOTH)
    claim_id = desk.answer()
    # Reports that name it by its number don't rely on the ISIN.
    desk.load(desk.second, BOTH, day=JULY)
    assert [c.id for c in claims.answered(desk.session)] == [claim_id]
    other = third(desk)
    desk.load(other, BY_ISIN, trades=True)
    assert claims.answered(desk.session) == []
    with pytest.raises(claims.CannotUndoError):
        claims.undo(desk.session, claim_id)
    desk.load(other, BY_ISIN)
    assert desk.held(other) == {desk.number().id} and troubles(desk, other) == []


def test_an_accepted_currency_a_report_by_isin_relied_on_cant_be_undone(desk: Desk) -> None:
    desk.load(desk.first, BOTH)
    desk.load(desk.second, IN_DOLLARS)
    claim_id = desk.answer()
    other = third(desk)
    desk.load(other, DOLLARS_BY_ISIN, trades=True)
    assert desk.session.scalars(select(Transaction.security_id)).all() == [desk.number().id]
    with pytest.raises(claims.CannotUndoError):
        claims.undo(desk.session, claim_id)


@pytest.mark.parametrize("unit", [PriceUnit.MAJOR, PriceUnit.AGOROT])
def test_a_listing_of_its_own_stays_where_it_was(desk: Desk, unit: PriceUnit) -> None:
    """A portfolio holds the dollar shares abroad as their own security when an admin accepts
    dollars for the one with the ISIN: its next report stays with its rows."""
    abroad = replace(DOLLARS_BY_ISIN, symbol="FND")
    desk.load(desk.first, replace(BOTH, price_unit=unit))
    other = third(desk)
    desk.load(other, abroad, trades=True)
    [theirs] = desk.session.scalars(select(Transaction.security_id)).all()
    assert theirs != desk.number().id
    desk.load(desk.second, IN_DOLLARS)
    dollars = desk.answer()
    desk.load(other, abroad)
    assert desk.held(other) == {theirs} and troubles(desk, other) == []
    # Nothing relied on the answer.
    assert [c.id for c in claims.answered(desk.session)] == [dollars]
    # Someone's report under another symbol joins the one with the ISIN; this one still stays.
    fourth = Portfolio(name="Fourth")
    desk.session.add(fourth)
    desk.session.commit()
    desk.load(fourth, replace(abroad, symbol="FNDX"))
    assert desk.held(fourth) == {desk.number().id} and claims.answered(desk.session) == []
    desk.answer(accept=False)  # (its symbol, which is asked about too)
    desk.load(other, abroad)
    assert desk.held(other) == {theirs} and troubles(desk, other) == []
    # So it does when the portfolio holds both, and when another currency replaces the answer.
    desk.load(other, BY_NUMBER, account="88")
    desk.load(other, abroad, day=JULY)
    desk.load(fourth, replace(BY_NUMBER, currency="EUR"), account="99")
    desk.answer()
    desk.load(other, abroad, day=date(2025, 8, 31))
    assert rows_of(desk, desk.session.get_one(Security, theirs)) == 3


def test_reports_that_joined_by_the_accepted_currency_stay_too(desk: Desk) -> None:
    """The shares abroad are stored as their own security only after a report joined the one with
    the ISIN: that report's account goes on there."""
    abroad = replace(DOLLARS_BY_ISIN, symbol="FND")
    desk.load(desk.first, BOTH)
    desk.load(desk.second, IN_DOLLARS)
    desk.answer()
    other = third(desk)
    desk.load(other, abroad, trades=True)
    desk.session.add(Security(symbol="FND", name="Typed", currency="USD",
                              price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF))  # fmt: skip
    desk.session.commit()
    desk.load(other, abroad)
    assert desk.held(other) == {desk.number().id} and troubles(desk, other) == []


def test_a_report_that_joined_by_a_replaced_answer_keeps_it(desk: Desk) -> None:
    """Shekels, then dollars, then euros; a dollar report by ISIN joins, and euros are undone:
    dollars can't be."""
    desk.load(desk.first, BOTH)
    desk.load(desk.second, IN_DOLLARS)
    dollars = desk.answer()
    desk.load(desk.second, replace(BY_NUMBER, currency="EUR"), day=JULY)
    euros = desk.answer()
    other = third(desk)
    desk.load(other, DOLLARS_BY_ISIN, trades=True)
    claims.undo(desk.session, euros)
    desk.session.commit()
    with pytest.raises(claims.CannotUndoError):
        claims.undo(desk.session, dollars)
    desk.load(other, DOLLARS_BY_ISIN)
    assert desk.held(other) == {desk.number().id} and troubles(desk, other) == []


def test_undoing_a_second_currency_returns_to_the_first_answer(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, IN_DOLLARS)
    dollars = desk.answer()
    desk.load(third(desk), replace(BY_NUMBER, currency="EUR"))
    euros = desk.answer()
    assert [c.id for c in claims.answered(desk.session)] == [euros]
    # What was decided before isn't asked again.
    again = desk.load(desk.second, IN_DOLLARS, day=JULY)
    assert codes(again) == ["currency_kept"] and desk.open() == []
    claims.undo(desk.session, euros)
    assert desk.number().currency == "USD" and desk.open() == [(ClaimField.CURRENCY, "EUR")]
    assert [c.id for c in claims.answered(desk.session)] == [dollars]
    claims.undo(desk.session, dollars)
    assert desk.number().currency == "ILS"


def kind_claim(desk: Desk) -> SecurityClaim:
    found = claims.find(desk.session, desk.number().id, ClaimField.KIND, "bond")
    assert found is not None
    return found


def test_a_kind_isnt_asked_once_another_currency_is_accepted(desk: Desk) -> None:
    """The only report that says bond states the currency that was replaced (#257): its row may be
    about another security with that number."""
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BOND, account="1")
    assert desk.open() == [(ClaimField.KIND, "bond")]  # the currency agrees: no question
    desk.load(desk.second, IN_DOLLARS, account="2")
    dollars = settle(desk, "USD")
    assert desk.open() == [] and desk.number().kind is SecurityKind.ETF
    # As for any report in a currency that an admin decided against.
    assert claims.overruled_currencies(desk.session, desk.second.id) == {desk.number().id: ["ILS"]}
    rebuild_changes_nothing(desk)
    both = {(ClaimField.KIND, "bond"), (ClaimField.CURRENCY, "USD")}
    claims.undo(desk.session, dollars)
    desk.session.commit()
    assert desk.number().currency == "ILS" and set(desk.open()) == both
    settle(desk, "USD")  # accepted again, with no rebuild in between
    assert desk.open() == []
    claims.undo(desk.session, dollars)
    desk.session.commit()
    rebuild_changes_nothing(desk)
    assert set(desk.open()) == both
    settle(desk, "USD")
    assert desk.open() == []


def test_a_kind_taken_back_isnt_asked_in_a_replaced_currency(desk: Desk) -> None:
    """The report was read while tik had the kind it says, and the currency (#257)."""
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BOND)
    kind = desk.answer()
    desk.load(desk.second, BOND, day=JULY)  # a holdings report of its own
    desk.load(third(desk), IN_DOLLARS)
    settle(desk, "USD")
    claims.undo(desk.session, kind)
    desk.session.commit()
    assert desk.number().kind is SecurityKind.ETF and desk.open() == []
    rebuild_changes_nothing(desk)


def test_a_rebuild_remembers_the_currency_of_a_kind_asked_before_it_was_kept(desk: Desk) -> None:
    """An import from before #257 recorded the kind alone."""
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BOND)
    shekels = claims.find(desk.session, desk.number().id, ClaimField.CURRENCY, "ILS")
    desk.session.delete(shekels)
    desk.session.commit()
    rebuild_changes_nothing(desk)
    desk.load(third(desk), IN_DOLLARS)
    settle(desk, "USD")
    assert desk.open() == [] and kind_claim(desk).status is ClaimStatus.PENDING


@pytest.mark.parametrize("bond", [False, True])
def test_a_merge_keeps_the_currency_accepted_for_the_duplicate(desk: Desk, bond: bool) -> None:
    """Also where a bond's import recorded that currency for the one that stays (#257)."""
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, BY_ISIN)
    shekels = settle(desk, "ILS")
    desk.load(third(desk), BY_NUMBER)
    desk.load(desk.second, replace(BOND if bond else BY_NUMBER, isin=ISIN), account="2")
    [isin] = [c for c in claims.open_claims(desk.session) if c.field is ClaimField.ISIN]
    other = claims.merges_with(desk.session, desk.number(), isin)
    assert other is not None
    claims.accept(desk.session, isin.id, None, other.id)
    desk.session.commit()
    [answer] = claims.answered(desk.session)
    assert (answer.field, answer.value) == (ClaimField.CURRENCY, "ILS")
    assert answer.security_id == desk.number().id and (answer.id == shekels) is not bond
    assert answer.replaced_value is None and answer.newest_security is not None
    assert desk.open() == ([(ClaimField.KIND, "bond")] if bond else [])
    rebuild_changes_nothing(desk)


def test_a_report_that_assumes_a_bonds_currency_says_nothing_against_another(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, replace(BOND, currency_stated=False))
    assert claims.find(desk.session, desk.number().id, ClaimField.CURRENCY, "ILS") is None
    desk.load(third(desk), IN_DOLLARS)
    settle(desk, "USD")
    assert desk.open() == [(ClaimField.KIND, "bond")]
    rebuild_changes_nothing(desk)


def rebuilt(desk: Desk, says: SecurityRef) -> None:
    rebuild(desk.session, desk.settings)


def imported_again(desk: Desk, says: SecurityRef) -> None:
    desk.load(desk.second, says)


def said_by_another(desk: Desk, says: SecurityRef) -> None:
    """Another portfolio's report says it too, and the one that asked is gone."""
    desk.load(third(desk), says)
    desk.load(desk.second, BY_NUMBER)


@pytest.mark.parametrize("since", [rebuilt, imported_again, said_by_another])
@pytest.mark.parametrize(("says", "field", "value"), CHANGES)
def test_an_answer_taken_back_asks_again_whatever_was_read_since(
    desk: Desk,
    says: SecurityRef,
    field: ClaimField,
    value: str,
    since: Callable[[Desk, SecurityRef], None],
) -> None:
    """The reports read while the accepted fact was stored agreed with it (#167)."""
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, says)
    before = desk.facts()
    claim_id = desk.answer()
    since(desk, says)
    assert [c for c in desk.open() if c[0] is field and c[1] == value] == []
    claims.undo(desk.session, claim_id)
    desk.session.commit()
    assert desk.facts() == before and (field, value) in desk.open()
    rebuild(desk.session, desk.settings)
    assert desk.facts() == before and (field, value) in desk.open()


def test_a_kind_settled_with_a_currency_is_asked_again_after_a_rebuild(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, replace(IN_DOLLARS, kind=SecurityKind.BOND))
    fund = desk.number()
    calls_it_a_bond(desk, fund)
    currency = desk.claim()
    claims.accept(desk.session, currency.id, "ILS", None, kind="bond")
    desk.session.commit()
    rebuild(desk.session, desk.settings)
    assert (fund.currency, fund.kind) == ("USD", SecurityKind.BOND) and desk.open() == []
    claims.undo(desk.session, currency.id)
    desk.session.commit()
    assert (fund.currency, fund.kind) == ("ILS", SecurityKind.ETF)
    again = claims.settles_kind(desk.session, desk.claim())
    assert desk.open() == [(ClaimField.CURRENCY, "USD")] and again is not None


@pytest.mark.parametrize("again", [False, True])
def test_the_second_currency_of_a_file_is_asked_about_again(desk: Desk, again: bool) -> None:
    desk.load(desk.first, BY_NUMBER, IN_DOLLARS, trades=True)
    dollars = desk.answer()
    if again:
        desk.load(desk.first, BY_NUMBER, IN_DOLLARS, trades=True)
    else:
        rebuild(desk.session, desk.settings)
    assert desk.number().currency == "USD" and desk.open() == []
    claims.undo(desk.session, dollars)
    desk.session.commit()
    assert desk.number().currency == "ILS" and desk.open() == [(ClaimField.CURRENCY, "USD")]
    rebuild_changes_nothing(desk)


def test_a_currency_of_a_report_by_isin_is_asked_about_again(desk: Desk) -> None:
    desk.load(desk.first, replace(BY_ISIN, **NO_CURRENCY))
    desk.load(desk.second, ABROAD, trades=True)
    dollars, before = settle(desk, "USD"), where(desk)
    rebuild(desk.session, desk.settings)
    claims.undo(desk.session, dollars)
    desk.session.commit()
    assert (ClaimField.CURRENCY, "USD") in desk.open() and where(desk) == before
    rebuild_changes_nothing(desk)


def test_an_agreed_fact_is_looked_up_once_however_many_rows_say_it(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, IN_DOLLARS)
    desk.answer()
    looked, about = [], claims.about

    def counted(
        session: Session, security_id: int, said: dict[ClaimField, str]
    ) -> list[SecurityClaim]:
        looked.append(said)
        return about(session, security_id, said)

    monkeypatch.setattr(claims, "about", counted)
    desk.load(desk.second, IN_DOLLARS, IN_DOLLARS, IN_DOLLARS, trades=True)
    assert looked == [{ClaimField.CURRENCY: "USD"}]


def test_a_report_that_only_assumes_the_accepted_currency_doesnt_ask(desk: Desk) -> None:
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, IN_DOLLARS)
    dollars = desk.answer()
    desk.load(desk.second, replace(IN_DOLLARS, currency_stated=False))
    claims.undo(desk.session, dollars)
    assert desk.number().currency == "ILS" and desk.open() == []


def test_an_accepted_currency_replaced_after_a_rebuild_is_said_to_its_reporter(desk: Desk) -> None:
    """Its report agreed with tik when it was last read, but was asked about once."""
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, IN_DOLLARS)
    desk.answer()
    rebuild(desk.session, desk.settings)
    assert claims.overruled_currencies(desk.session, desk.second.id) == {}
    desk.load(third(desk), replace(BY_NUMBER, currency="EUR"))
    desk.answer()
    assert claims.overruled_currencies(desk.session, desk.second.id) == {desk.number().id: ["USD"]}


def test_an_admins_merge_that_cant_be_done_is_asked_instead(desk: Desk) -> None:
    desk.load(desk.first, BY_ISIN, BY_NUMBER)  # one account holds both on one day
    preview = desk.load(desk.second, BOTH, admin=True)
    assert codes(preview) == ["security_checked"] and desk.open() == [(ClaimField.ISIN, ISIN)]
    with pytest.raises(MergeConflictError):
        desk.answer()
    desk.session.rollback()
    desk.answer(accept=False)
    assert desk.open() == []


@pytest.mark.postgres_only
def test_two_imports_of_the_same_securities_dont_deadlock(desk: Desk) -> None:
    """Each changes one of two securities and adds rows of both, in opposite orders."""
    two = replace(BY_NUMBER, key="2222222", name="Two")
    desk.load(desk.first, BY_NUMBER, two)
    desk.load(desk.second, BY_NUMBER, two)
    mine = desk.stage(desk.first, replace(BY_NUMBER, symbol="ONE"), two, day=JULY, admin=True)[1]
    theirs = desk.stage(desk.second, replace(two, symbol="TWO"), BY_NUMBER, day=JULY, admin=True)[1]
    desk.session.commit()
    start = Barrier(2)

    def commit(portfolio_id: int, imp_id: int) -> None:
        database = open_database(desk.settings)
        try:
            with database.sessions() as session:
                service = ImportService(session, desk.settings, portfolio_id, admin=True)
                start.wait(timeout=30)
                service.commit(imp_id)
                session.commit()
        finally:
            database.close()

    jobs = [(desk.first.id, mine), (desk.second.id, theirs)]
    desk.session.commit()
    with ThreadPoolExecutor(2) as pool:
        for done in [pool.submit(commit, *job) for job in jobs]:
            done.result(timeout=60)
    desk.session.expire_all()
    assert (desk.number().symbol, desk.number("2222222").symbol) == ("ONE", "TWO")


@pytest.mark.postgres_only
def test_an_import_waits_for_another_that_is_adding_the_security(desk: Desk) -> None:
    """Postgres: another portfolio's rows of the security aren't committed yet when this import
    asks who else holds it. It waits for them, then leaves the fact to an admin."""
    desk.load(desk.first, BY_NUMBER)
    service, imp_id = desk.stage(desk.first, BOTH, day=date(2025, 7, 31))
    desk.session.commit()
    database = open_database(desk.settings)
    try:
        with database.sessions() as other, ThreadPoolExecutor(1) as pool:
            theirs = ImportService(other, desk.settings, desk.second.id)
            desk.session.commit()
            desk.reports[b"race"] = lambda: ParseResult(
                Institution.OTSAR, ReportKind.HOLDINGS, "test-1", "88", as_of=DAY,
                holdings=[ParsedHolding(0, BY_NUMBER, D(10), {}, price=D(100))],
            )  # fmt: skip
            imp = theirs.stage(ReportFile("race.xlsx", b"race"))
            theirs.create_account(imp.id, "Account 88")
            theirs.commit(imp.id)  # written, not committed
            waiting = pool.submit(service.commit, imp_id)
            with pytest.raises(FutureTimeout):
                waiting.result(timeout=1)
            other.commit()
            assert codes(waiting.result(timeout=30)) == ["security_checked"]
        desk.session.commit()
    finally:
        database.close()
    assert desk.number().isin is None and desk.open(desk.first) == [(ClaimField.ISIN, ISIN)]


@pytest.mark.postgres_only
def test_accepting_a_currency_waits_for_a_listing_that_is_being_saved(desk: Desk) -> None:
    """Postgres: the first dollar buy by ISIN creates a listing of its own, not committed yet when
    an admin accepts dollars for the security with the ISIN. The answer waits for it, so that
    portfolio's next report stays with its rows."""
    abroad = replace(DOLLARS_BY_ISIN, symbol="FND")
    desk.load(desk.first, BOTH)
    desk.load(desk.second, IN_DOLLARS)
    other = third(desk)
    _, imp_id = desk.stage(other, abroad, trades=True)
    other_id = other.id
    desk.session.commit()
    database = open_database(desk.settings)
    try:
        with database.sessions() as session, ThreadPoolExecutor(1) as pool:
            ImportService(session, desk.settings, other_id).commit(imp_id)  # written, not committed
            waiting = pool.submit(desk.answer)
            try:
                with pytest.raises(FutureTimeout):
                    waiting.result(timeout=1)
            finally:
                session.commit()
            waiting.result(timeout=30)
    finally:
        database.close()
    [theirs] = desk.session.scalars(select(Transaction.security_id)).all()
    assert theirs != desk.number().id and desk.number().currency == "USD"
    desk.load(other, abroad)
    assert desk.held(other) == {theirs} and troubles(desk, other) == []


@pytest.mark.postgres_only
def test_a_new_listing_waits_for_a_currency_that_is_being_accepted(desk: Desk) -> None:
    """Postgres, the other way round: the import waits for the answer, then its rows go to the
    security with the ISIN, as its next report's do."""
    abroad = replace(DOLLARS_BY_ISIN, symbol="FND")
    desk.load(desk.first, BOTH)
    desk.load(desk.second, IN_DOLLARS)
    other = third(desk)
    service, imp_id = desk.stage(other, abroad, trades=True)
    claim_id = desk.claim().id
    desk.session.commit()
    database = open_database(desk.settings)
    try:
        with database.sessions() as session, ThreadPoolExecutor(1) as pool:
            claims.accept(session, claim_id, "ILS", None)  # written, not committed
            waiting = pool.submit(service.commit, imp_id)
            try:
                with pytest.raises(FutureTimeout):
                    waiting.result(timeout=1)
            finally:
                session.commit()
            waiting.result(timeout=30)
        desk.session.commit()
    finally:
        database.close()
    assert desk.session.scalars(select(Transaction.security_id)).all() == [desk.number().id]
    desk.load(other, abroad)
    assert desk.held(other) == {desk.number().id} and troubles(desk, other) == []


@pytest.mark.postgres_only
def test_a_preview_beside_an_import_that_is_adding_its_security_doesnt_fail(desk: Desk) -> None:
    """Postgres: the preview tries to store the ISIN another portfolio's import is storing."""
    service, imp_id = desk.stage(desk.first, EUNL, IWDA)
    _, theirs = desk.stage(desk.second, SWDA)
    second = desk.second.id
    desk.session.commit()
    database = open_database(desk.settings)
    try:
        with database.sessions() as session, ThreadPoolExecutor(1) as pool:
            ImportService(session, desk.settings, second).commit(theirs)  # written, not committed
            waiting = pool.submit(service.preview, imp_id)
            try:
                with pytest.raises(FutureTimeout):
                    waiting.result(timeout=1)
            finally:
                session.commit()
            assert waiting.result(timeout=30).conflicts == []
    finally:
        database.close()
    service.commit(imp_id)  # the other one has the ISIN, so they are two listings
    assert len(desk.held(desk.first)) == 2
