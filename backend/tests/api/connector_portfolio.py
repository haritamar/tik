"""A portfolio in which Data asks a question of every kind, for the connector's tests: its accounts
have numbers, its figures are known and its files' names hold a number. All of it is invented."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal as D

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    KindSource,
    PriceUnit,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.models import Account, Import, Portfolio, Security, StagedTransaction

from .. import test_cash_pairs as cash_pairs
from .. import test_same_fund as funds
from .. import test_track_estimate as pensions
from ..analytics.test_early import otsar, statement
from ..analytics.test_known import World
from . import test_closed_accounts as emptied

T = TransactionType
# Parts of these are looked for in the answers: digits found in no date, unit or amount here.
NUMBER = "77-{}8391{}"
KINDS = {
    "quiet_days", "split_or_trade", "transfer", "pension_track", "closed_account", "same_fund",
    "what_security", "unknown_action",
}  # fmt: skip


@dataclass
class Made:
    accounts: dict[str, int] = field(default_factory=dict)
    securities: dict[str, int] = field(default_factory=dict)
    numbers: list[str] = field(default_factory=list)
    file_names: list[str] = field(default_factory=list)


def questions_of_every_kind(session: Session, portfolio: Portfolio) -> Made:
    made = Made()
    w = World(session)
    session.delete(w.portfolio)
    w.portfolio = portfolio
    w.count = 1000  # its files and rows beside the other builders'

    def keep(name: str, account: Account) -> Account:
        n = len(made.numbers) + 10
        account.display_name = name
        account.external_account_no = NUMBER.format(n, n)
        made.accounts[name] = account.id
        made.numbers.append(account.external_account_no)
        return account

    prices = {date(2025, 1, 1): "100"}
    keep("Emptied", emptied.build(session, portfolio))

    # Ten units became a hundred in February, at about the same value.
    split = w.security("7300001", {date(2025, 3, 31): "12"})
    grew = keep("Grew", otsar(w, {split: "100"}))
    statement(w, grew, date(2025, 1, 31), {split: ("10", "100", "1000")})
    statement(w, grew, date(2025, 2, 28), {split: ("100", "11", "1100")})

    pensions.add_track(session, {"2026-01": "1.0"}, 5001, name="A general track")
    keep("Pension", pensions.base(session, portfolio, track_name="A general track"))

    one = funds.security(session, tase_number="9012345", name="ABCD LN")
    other = funds.security(session, isin=funds.ISIN, symbol="ABCD", name="Example Index ETF")
    funds.buy(session, keep("Bank abroad", funds.account(session, portfolio,
                                                         Institution.EXCELLENCE)), one)  # fmt: skip
    funds.buy(session, keep("Broker", funds.account(session, portfolio, Institution.IBKR)), other,
              {"symbol": "ABCD", "listingExchange": "LSEETF"})  # fmt: skip

    old = Security(tase_number="7300002", name="Old paper", currency="ILS",
                   price_unit=PriceUnit.AGOROT, kind=SecurityKind.ETF)  # fmt: skip
    session.add(old)
    session.flush()
    funds.buy(session, session.get_one(Account, made.accounts["Bank abroad"]), old)

    left = keep("Sent money", cash_pairs.inside(session, portfolio, "s"))
    came = keep("Got money", cash_pairs.inside(session, portfolio, "g"))
    cash_pairs.cash(session, left, T.CASH_WITHDRAWAL, date(2025, 3, 3), "4321")
    cash_pairs.cash(session, came, T.CASH_DEPOSIT, date(2025, 3, 4), "4321")

    # Units of one security arrive, of another are held with no arrival, of a third are gone.
    paired, held, gone = (w.security(f"730001{i}", prices) for i in range(3))
    sender = keep("Sent units", w.account("", Institution.OTSAR, CashModel.OUTSIDE))
    year = (date(2025, 1, 1), date(2025, 12, 31))
    file = w.file(sender, period=year)
    for security in (paired, held, gone):
        w.row(file, date(2025, 2, 3), T.BUY, "-5000", security, "40")
        w.row(file, date(2025, 4, 15), T.SECURITY_TRANSFER_OUT, "0", security, "-40")
    w.holdings(sender, date(2025, 12, 31), {split: "1"})
    taker = keep("Got units", w.account("", Institution.OTSAR, CashModel.OUTSIDE))
    file = w.file(taker, period=year)
    w.row(file, date(2025, 4, 16), T.SECURITY_TRANSFER_IN, "0", paired, "40")
    w.holdings(taker, date(2025, 12, 31), {paired: "40", held: "40"})

    # The transactions stop ten days before the holdings report.
    quiet = keep("Quiet", w.account("", Institution.OTSAR, CashModel.OUTSIDE))
    w.file(quiet, period=(date(2025, 5, 1), date(2025, 6, 20)))
    w.holdings(quiet, date(2025, 6, 30), {split: "3"})

    staged(session, portfolio, quiet, f"fee for account {quiet.external_account_no}")
    for name, security in {"split": split, "one": one, "other": other, "old": old,
                           "paired": paired, "held": held, "gone": gone}.items():  # fmt: skip
        made.securities[name] = security.id
    for imp in session.query(Import).filter(Import.portfolio_id == portfolio.id):
        imp.file_name = f"report {made.numbers[0]} {imp.id}.xls"
        made.file_names.append(imp.file_name)
    # Only one security is in no list with nothing to say what it is.
    held = set(session.scalars(select(Security.id))) - {old.id}
    session.execute(
        update(Security).where(Security.id.in_(held)).values(kind_source=KindSource.CATALOG)
    )
    session.flush()
    return made


def staged(session: Session, portfolio: Portfolio, account: Account, description: str) -> Import:
    """A file that waits for an action's type."""
    imp = Import(
        portfolio_id=portfolio.id, account_id=account.id, institution=account.institution,
        report_kind=ReportKind.TRANSACTIONS, file_name="x", file_sha256="5" * 64, raw_path="x",
        imported_at=datetime.now(UTC), status=ImportStatus.STAGED, parser_version="otsar-1",
        period_from=date(2025, 7, 1), period_to=date(2025, 7, 31),
        preview_json={
            "unknown_actions": [{"raw_action": "An odd action", "description": description}]
        },
    )  # fmt: skip
    session.add(imp)
    session.flush()
    session.add(StagedTransaction(
        import_id=imp.id, raw_action="An odd action", type=T.UNKNOWN, fingerprint="odd",
        value_date=date(2025, 7, 5), currency="ILS", amount_ccy=D("-66.55"), raw_json={},
    ))  # fmt: skip
    session.flush()
    return imp


def brokerage(
    session: Session, portfolio: Portfolio, name: str, number: str | None = None,
    institution: Institution = Institution.SPARK,
) -> Account:  # fmt: skip
    account = Account(
        portfolio_id=portfolio.id, institution=institution, display_name=name,
        external_account_no=number, account_kind=AccountKind.BROKERAGE,
        cash_model=CashModel.INSIDE, base_currency="ILS",
    )  # fmt: skip
    session.add(account)
    session.flush()
    return account
