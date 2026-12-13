"""The import flow end to end on synthetic files: stage, assign, map, preview, commit."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import threading
import zipfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tik.config import Settings, get_settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    ImportStatus,
    Institution,
    SecurityKind,
    TransactionType,
)
from tik.db.migrate import migrate
from tik.db.models import (
    Account,
    ActionMapping,
    CashSnapshot,
    HoldingsSnapshot,
    Import,
    Portfolio,
    Security,
    StagedTransaction,
    Transaction,
)
from tik.db.seed import sync_seed_mappings
from tik.db.session import open_database
from tik.importers.base import ReportFile, SecurityRef
from tik.importers.manual import CORRECTION_VERSION
from tik.ingest.staging import (
    AlreadyImportedError,
    AlreadyWaitingError,
    ImportError_,
    ImportService,
    ReplacedError,
    mapping_rules,
    suggest_period,
    waiting_imports,
)

from .synthetic import make_synthetic as ms

TODAY = date(2026, 11, 1)


@pytest.fixture
def settings() -> Settings:
    s = get_settings()
    migrate(s)
    return s


@pytest.fixture
def session(settings: Settings) -> Iterator[Session]:
    db = open_database(settings)
    with db.sessions() as s:
        yield s
    db.close()


@pytest.fixture
def portfolio(session: Session) -> Portfolio:
    o = Portfolio(name="Test Portfolio")
    session.add(o)
    session.flush()
    return o


def service(session: Session, settings: Settings, portfolio: Portfolio) -> ImportService:
    return ImportService(session, settings, portfolio.id, today=TODAY)


def rezip(data: bytes, method: int = zipfile.ZIP_STORED) -> bytes:
    """Same content, different bytes (different compression)."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
        for info in src.infolist():
            dst.writestr(info, src.read(info.filename), compress_type=method)
    return out.getvalue()


def spark(txs: list[ms.SparkTx], name: str = "spark.xlsx") -> ReportFile:
    return ReportFile(name, ms.spark_transactions_xlsx(txs))


def commit_new_spark(
    svc: ImportService, file: ReportFile, name: str, period: tuple[date, date]
) -> int:
    imp = svc.stage(file)
    account = svc.create_account(imp.id, name, AccountKind.HISHTALMUT)
    svc.update(
        imp.id, period=period, mappings=[("שונות מזומן בשח", "התאמה", TransactionType.FEE_OTHER)]
    )
    svc.commit(imp.id)
    return account.id


def count(session: Session, account_id: int) -> int:
    return session.scalar(select(func.count()).where(Transaction.account_id == account_id)) or 0


YEAR_2025 = (date(2025, 1, 1), date(2025, 12, 31))


@pytest.mark.postgres
def test_otsar_auto_creates_and_commits(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
    preview = svc.preview(imp.id)
    assert preview.account_id is None and preview.blockers == ["assign an account"]
    assert preview.period == (date(2025, 1, 1), date(2025, 6, 30))  # from the file
    account = svc.create_account(imp.id, "Otsar")
    assert account.external_account_no == f"{ms.OTSAR_BRANCH}-{ms.OTSAR_ACCOUNT}"
    preview = svc.commit(imp.id)
    assert preview.diff is not None and len(preview.diff.added) == len(ms.OTSAR_TXS)
    assert count(session, account.id) == len(ms.OTSAR_TXS)
    assert session.scalar(select(func.count()).select_from(StagedTransaction)) == 0
    assert session.scalar(select(Security.name).where(Security.tase_number == ms.ETF[0]))
    # The next Otsar file finds the account by its number.
    imp2 = svc.stage(ReportFile("o2.xls", rezip_xls_title()))
    assert svc.preview(imp2.id).account_id == account.id


def rezip_xls_title() -> bytes:
    return ms.otsar_transactions_xls(ms.OTSAR_TXS[:3])


@pytest.mark.postgres
def test_idempotency(session: Session, settings: Settings, portfolio: Portfolio) -> None:
    svc = service(session, settings, portfolio)
    data = ms.excellence_transactions_xlsx(ms.EXC_TXS[:3])
    imp = svc.stage(ReportFile("e.xlsx", data))
    account = svc.create_account(imp.id, "Excellence")
    svc.commit(imp.id)
    with pytest.raises(AlreadyImportedError, match="already imported"):
        svc.stage(ReportFile("e-again.xlsx", data))
    # Same rows, different bytes: zero changes.
    imp2 = svc.stage(ReportFile("e-copy.xlsx", rezip(data)))
    preview = svc.preview(imp2.id)
    assert preview.account_id == account.id
    assert preview.diff is not None and preview.diff.is_noop
    svc.commit(imp2.id)
    assert count(session, account.id) == 3


@pytest.mark.postgres
def test_overlap_no_duplicates(session: Session, settings: Settings, portfolio: Portfolio) -> None:
    svc = service(session, settings, portfolio)
    first = ms.SPARK_TXS[:4]  # Jan 2 .. Feb 28
    second = ms.SPARK_TXS[2:]  # Jan 31 .. Apr 1
    account_id = commit_new_spark(svc, spark(first, "a.xlsx"), "Fund",
                                  (date(2025, 1, 1), date(2025, 2, 28)))  # fmt: skip
    imp = svc.stage(spark(second, "b.xlsx"))
    svc.update(imp.id, account_id=account_id, period=(date(2025, 1, 31), date(2025, 4, 30)),
               mappings=[])  # fmt: skip
    preview = svc.commit(imp.id)
    assert preview.diff is not None
    assert len(preview.diff.unchanged) == 2  # Jan 31 and Feb 28 were already there
    assert count(session, account_id) == len(ms.SPARK_TXS)


@pytest.mark.postgres
def test_identical_rows_stay_two(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    buy = ms.OTSAR_TXS[0]
    imp = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls([buy, buy])))
    account = svc.create_account(imp.id, "Otsar")
    svc.commit(imp.id)
    fps = session.scalars(
        select(Transaction.fingerprint).where(Transaction.account_id == account.id)
    ).all()
    assert len(fps) == 2 and len(set(fps)) == 2


@pytest.mark.postgres
def test_removal_and_change_and_warning(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
    account = svc.create_account(imp.id, "Otsar")
    svc.commit(imp.id)

    corrected = ms.OTSAR_TXS[:-1]  # one row fewer
    imp2 = svc.stage(ReportFile("o2.xls", ms.otsar_transactions_xls(corrected)))
    d = svc.preview(imp2.id).diff
    assert d is not None and len(d.removed) == 1 and not d.added and not d.changed
    assert not d.warning
    svc.commit(imp2.id)
    assert count(session, account.id) == len(ms.OTSAR_TXS) - 1

    changed = [dataclasses.replace(ms.OTSAR_TXS[0], fee=D("-6.00")), *ms.OTSAR_TXS[1:-1]]
    imp3 = svc.stage(ReportFile("o3.xls", ms.otsar_transactions_xls(changed)))
    d = svc.preview(imp3.id).diff
    assert d is not None and len(d.changed) == 1 and not d.added and not d.removed

    partial = ms.OTSAR_TXS[:2]
    imp4 = svc.stage(ReportFile("o4.xls", ms.otsar_transactions_xls(partial)))
    d = svc.preview(imp4.id).diff
    assert d is not None and d.warning  # 4 of 6 would go


def test_rows_outside_period_block(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
    account = svc.create_account(imp.id, "Otsar")
    svc.update(imp.id, period=(date(2025, 1, 1), date(2025, 1, 31)))
    with pytest.raises(ImportError_, match="outside the period"):
        svc.preview(imp.id)
    with pytest.raises(ImportError_, match="starts after"):
        svc.update(imp.id, period=(date(2025, 2, 1), date(2025, 1, 1)))
    assert account.id


def test_account_matching(session: Session, settings: Settings, portfolio: Portfolio) -> None:
    svc = service(session, settings, portfolio)
    a_txs = ms.SPARK_TXS[:4]  # a confident match needs at least 3 overlapping rows
    b_txs = [dataclasses.replace(t, amount=t.amount * 2, quantity=t.quantity * 2) for t in a_txs]
    a = commit_new_spark(svc, spark(a_txs, "a.xlsx"), "A", YEAR_2025)
    b = commit_new_spark(svc, spark(b_txs, "b.xlsx"), "B", YEAR_2025)
    imp = svc.stage(spark([*b_txs, ms.SPARK_TXS[5]], "b2.xlsx"))  # more of B's history
    matches = svc.preview(imp.id).matches
    assert matches[0].account_id == b and matches[0].confident
    assert all(not m.confident for m in matches if m.account_id == a)


@pytest.mark.postgres
def test_holdings_replace_and_match(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("h.xlsx", ms.spark_holdings_xlsx()))
    preview = svc.preview(imp.id)
    assert preview.as_of is None
    account = svc.create_account(imp.id, "Fund", AccountKind.GEMEL_LEHASHKAA)
    assert "set the holdings date (as_of)" in svc.preview(imp.id).blockers
    svc.update(imp.id, as_of=date(2025, 6, 30))
    svc.commit(imp.id)
    imp2 = svc.stage(ReportFile("h2.xlsx", rezip(ms.spark_holdings_xlsx())))
    matches = svc.preview(imp2.id).matches
    assert matches[0].account_id == account.id and matches[0].confident
    svc.update(imp2.id, account_id=account.id, as_of=date(2025, 6, 30))
    # The same holdings again (other bytes): nothing is replaced, so it saves with the others.
    preview = svc.preview(imp2.id)
    assert (preview.holdings_new, preview.holdings_replaced) == (1, 0)
    assert not preview.replaces_rows
    svc.commit(imp2.id)
    imp3 = svc.stage(ReportFile("h3.xlsx", ms.spark_holdings_xlsx(value_shift=D(5))))
    svc.update(imp3.id, account_id=account.id, as_of=date(2025, 6, 30))
    preview = svc.commit(imp3.id)  # another value that day: it replaces the stored holding
    assert (preview.holdings_new, preview.holdings_replaced) == (1, 1) and preview.replaces_rows
    assert session.scalar(select(func.count()).select_from(HoldingsSnapshot)) == 1
    assert session.scalar(select(HoldingsSnapshot.import_id)) == imp3.id


def test_the_same_holdings_and_cash_again_replace_nothing(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    first = svc.stage(ReportFile("eh.xlsx", ms.excellence_holdings_xlsx()))
    account = svc.create_account(first.id, "Excellence")
    svc.commit(first.id)
    again = svc.stage(ReportFile("eh-copy.xlsx", rezip(ms.excellence_holdings_xlsx())))
    preview = svc.preview(again.id)
    assert preview.account_id == account.id and preview.holdings_new > 0
    assert (preview.holdings_replaced, preview.cash_replaced) == (0, 0)
    assert not preview.replaces_rows
    before = session.scalars(select(HoldingsSnapshot.quantity)).all()
    svc.commit(again.id)
    assert session.scalars(select(HoldingsSnapshot.quantity)).all() == before
    assert session.scalar(select(CashSnapshot.amount)) == D(8000)
    # Other cash that day replaces the stored cash, though the holdings are the same.
    cash = session.scalars(select(CashSnapshot)).one()
    cash.amount = D(7000)
    session.flush()
    third = svc.stage(
        ReportFile("eh-3.xlsx", rezip(ms.excellence_holdings_xlsx(), zipfile.ZIP_BZIP2))
    )
    preview = svc.preview(third.id)
    assert (preview.holdings_replaced, preview.cash_replaced) == (0, 1)
    assert preview.replaces_rows


def test_a_file_already_waiting_is_not_staged_again(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    data = ms.excellence_transactions_xlsx(ms.EXC_TXS[:3])
    first = svc.stage(ReportFile("e.xlsx", data))
    with pytest.raises(AlreadyWaitingError, match="already waiting") as again:
        svc.stage(ReportFile("e-again.xlsx", data))
    assert again.value.import_id == first.id
    staged = select(Import).where(Import.status == ImportStatus.STAGED)
    assert session.scalars(staged).all() == [first]
    # In another portfolio the same bytes are a file of their own.
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    theirs = service(session, settings, other).stage(ReportFile("e.xlsx", data))
    assert theirs.portfolio_id == other.id and theirs.status is ImportStatus.STAGED
    # Once it is discarded, the file stages again.
    svc.discard(first.id)
    assert svc.stage(ReportFile("e.xlsx", data)).status is ImportStatus.STAGED


def test_a_later_period_of_the_same_bytes_replaces_the_waiting_copy(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    data = ms.kraken_csv().encode()
    first = svc.stage(ReportFile("kraken-spot-ledgers-2025-01-01-2025-06-30.csv", data))
    account = svc.create_account(first.id, "Kraken")
    with pytest.raises(AlreadyWaitingError):  # an earlier period doesn't replace it
        svc.stage(ReportFile("kraken-spot-ledgers-2025-01-01-2025-05-31.csv", data))
    later = svc.stage(ReportFile("kraken-spot-ledgers-2025-01-01-2025-07-15.csv", data))
    assert session.get_one(Import, first.id).status is ImportStatus.DISCARDED
    assert later.status is ImportStatus.STAGED and later.period_to == date(2025, 7, 15)
    # The account made for the older copy goes on with this one, and leaves with it.
    assert later.account_id == account.id
    assert (later.summary_json or {})["created_account_id"] == account.id
    preview = svc.preview(later.id)
    assert preview.blockers == [] and preview.diff is not None
    svc.commit(later.id)
    assert count(session, account.id) == len(preview.diff.added)


def test_excellence_holdings_cash_and_foreign(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("eh.xlsx", ms.excellence_holdings_xlsx()))
    svc.create_account(imp.id, "Excellence")
    svc.commit(imp.id)
    assert session.scalar(select(CashSnapshot.amount)) == D(8000)
    foreign = session.scalar(select(Security).where(Security.tase_number == ms.EXC_FOREIGN))
    assert foreign is not None and foreign.currency is None


def test_otsar_checking_balance_is_display_only(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("oh.xlsx", ms.otsar_holdings_xlsx()))
    svc.create_account(imp.id, "Otsar")
    svc.commit(imp.id)
    assert session.scalar(select(func.count()).select_from(CashSnapshot)) == 0
    assert imp.summary_json is not None
    assert imp.summary_json["checking_balance"] == format(ms.CHECKING_BALANCE, "f")


def test_otsar_bonds_are_stored_as_bonds(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """A row under the export's bond header becomes a bond (old#564), which the kind rule leaves
    alone; the others get the default kinds, and the foreign bond keeps its ISIN and symbol."""
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("oh.xlsx", ms.otsar_holdings_xlsx(wide=True)))
    svc.create_account(imp.id, "Otsar")
    svc.commit(imp.id)
    stored = {s.tase_number: s for s in session.scalars(select(Security))}
    assert stored[ms.IL_BOND[0]].kind is SecurityKind.BOND
    bond = stored[ms.USD_BOND[0]]
    assert (bond.kind, bond.currency, bond.isin) == (SecurityKind.BOND, "USD", "XS0000000001")
    assert bond.symbol == "SYNB 4.250"
    assert stored[ms.IL_TRACKER[0]].kind is not SecurityKind.BOND
    assert (stored[ms.USD_ETF[0]].kind, stored[ms.USD_ETF[0]].symbol) == (SecurityKind.ETF, "SYNX")


@pytest.mark.parametrize(
    ("stored", "expected"),
    [(SecurityKind.ETF, SecurityKind.BOND), (SecurityKind.MUTUAL_FUND, SecurityKind.BOND),
     (SecurityKind.CASH, SecurityKind.CASH)],
)  # fmt: skip
def test_a_holdings_export_makes_a_security_stored_before_a_bond(
    session: Session,
    settings: Settings,
    portfolio: Portfolio,
    stored: SecurityKind,
    expected: SecurityKind,
) -> None:
    """The transactions store the bond with a default kind; the export that lists it under a bond
    header replaces that, whichever comes first (old#586), and a kind that isn't a default stays."""
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS_EXTRA)))
    account = svc.create_account(imp.id, "Otsar")
    svc.commit(imp.id)
    numbers = (ms.IL_BOND[0], ms.USD_BOND[0])
    securities = session.scalars(select(Security)).all()
    bonds = [s for s in securities if s.tase_number in numbers]
    assert [b.kind for b in bonds] == [SecurityKind.ETF] * 2  # nothing said what they are
    others = {s.id: s.kind for s in securities if s not in bonds}
    for bond in bonds:
        bond.kind = stored
    session.commit()

    holdings = svc.stage(ReportFile("oh.xlsx", ms.otsar_holdings_xlsx(wide=True)))
    svc.update(holdings.id, account_id=account.id)
    assert "security_changes_for_all" not in [w.code for w in svc.preview(holdings.id).warnings]
    svc.commit(holdings.id)
    session.expire_all()
    assert [b.kind for b in bonds] == [expected] * 2
    assert {i: session.get_one(Security, i).kind for i in others} == others


def test_transactions_after_the_holdings_export_keep_the_bond(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("oh.xlsx", ms.otsar_holdings_xlsx(wide=True)))
    account = svc.create_account(imp.id, "Otsar")
    svc.commit(imp.id)
    later = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS_EXTRA)))
    svc.update(later.id, account_id=account.id)
    svc.commit(later.id)
    bond = session.scalars(select(Security).where(Security.tase_number == ms.IL_BOND[0])).one()
    assert bond.kind is SecurityKind.BOND


def test_remapping_updates_instead_of_duplicating(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(spark(ms.SPARK_TXS))
    for ttype in (TransactionType.FEE_OTHER, TransactionType.CASH_DEPOSIT):
        svc.update(imp.id, mappings=[("שונות מזומן בשח", "התאמה", ttype)])
    rules = session.scalars(select(ActionMapping).where(ActionMapping.is_seed.is_(False))).all()
    assert [r.normalized_type for r in rules] == [TransactionType.CASH_DEPOSIT]
    assert [r.portfolio_id for r in rules] == [portfolio.id]
    # Overriding a seed row: the seed stays; the portfolio gets its own row with the seed's key.
    svc.update(imp.id, mappings=[("קניה רצף", None, TransactionType.SELL)])
    rows = session.scalars(
        select(ActionMapping)
        .where(ActionMapping.raw_action == "קניה רצף")
        .order_by(ActionMapping.is_seed.desc())
    ).all()
    assert [(r.is_seed, r.portfolio_id, r.normalized_type) for r in rows] == [
        (True, None, TransactionType.BUY),
        (False, portfolio.id, TransactionType.SELL),
    ]


@pytest.mark.postgres
def test_two_confirmations_at_once_do_not_fail(
    session: Session, settings: Settings, portfolio: Portfolio, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both found no row to remap; the second insert meets the unique index and updates instead."""
    svc = service(session, settings, portfolio)
    imp = svc.stage(spark(ms.SPARK_TXS))
    action = "שונות מזומן בשח"
    svc.update(imp.id, mappings=[(action, "התאמה", TransactionType.FEE_OTHER)])
    real = svc._find_mapping
    calls = []

    def blind_once(*args: object) -> ActionMapping | None:
        calls.append(args)
        return None if len(calls) == 1 else real(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(svc, "_find_mapping", blind_once)
    svc.update(imp.id, mappings=[(action, "התאמה", TransactionType.CASH_DEPOSIT)])
    rows = session.scalars(select(ActionMapping).where(ActionMapping.is_seed.is_(False))).all()
    assert [(r.portfolio_id, r.normalized_type) for r in rows] == [
        (portfolio.id, TransactionType.CASH_DEPOSIT)
    ]


def second_portfolio(session: Session) -> Portfolio:
    other = Portfolio(name="Other Portfolio")
    session.add(other)
    session.flush()
    return other


def test_a_choice_in_one_portfolio_does_not_change_another(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    other = second_portfolio(session)
    action = "שונות מזומן בשח"
    one = service(session, settings, portfolio)
    two = service(session, settings, other)
    imp1 = one.stage(spark(ms.SPARK_TXS))
    imp2 = two.stage(spark(ms.SPARK_TXS))
    assert one.preview(imp1.id).unknown_actions == [(action, "התאמה")]
    one.update(imp1.id, mappings=[(action, "התאמה", TransactionType.FEE_OTHER)])
    assert one.preview(imp1.id).unknown_actions == []
    # The other portfolio's import still doesn't know the action, also after it is staged again.
    assert two.preview(imp2.id).unknown_actions == [(action, "התאמה")]
    two.update(imp2.id, period=YEAR_2025)
    assert two.preview(imp2.id).unknown_actions == [(action, "התאמה")]
    staged = session.scalars(
        select(StagedTransaction.type).where(StagedTransaction.import_id == imp2.id)
    )
    assert TransactionType.UNKNOWN in set(staged)
    # Its own, different answer is its own row.
    two.update(imp2.id, mappings=[(action, "התאמה", TransactionType.CASH_DEPOSIT)])
    rows = session.scalars(select(ActionMapping).where(ActionMapping.is_seed.is_(False))).all()
    assert sorted((r.portfolio_id, r.normalized_type.value) for r in rows) == sorted(
        [(portfolio.id, "FEE_OTHER"), (other.id, "CASH_DEPOSIT")]
    )
    one.update(imp1.id, period=YEAR_2025)  # staging again keeps each portfolio's own answer
    for imp, expected in ((imp1, "FEE_OTHER"), (imp2, "CASH_DEPOSIT")):
        types = {
            t.value
            for t in session.scalars(
                select(StagedTransaction.type).where(StagedTransaction.import_id == imp.id)
            )
        }
        assert expected in types and "UNKNOWN" not in types


def test_an_answer_for_one_file_clears_the_portfolios_other_held_files(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    other = second_portfolio(session)
    one, two = service(session, settings, portfolio), service(session, settings, other)
    first = one.stage(spark(ms.SPARK_TXS))
    mine = one.create_account(first.id, "Fund", AccountKind.HISHTALMUT).id
    second = one.stage(spark(ms.SPARK_TXS[2:], "later.xlsx"))
    one.update(second.id, account_id=mine)
    theirs_file = two.stage(spark(ms.SPARK_TXS))
    theirs = two.create_account(theirs_file.id, "Fund", AccountKind.HISHTALMUT).id
    assert waiting_imports(session, portfolio.id) == {mine: 2}
    one.update(first.id, mappings=[("שונות מזומן בשח", "התאמה", TransactionType.FEE_OTHER)])
    assert waiting_imports(session, portfolio.id) == {}
    assert one.preview(second.id).unknown_actions == []
    assert waiting_imports(session, other.id) == {theirs: 1}  # another portfolio's answer


def test_a_portfolios_override_of_a_seed_applies_to_it_only(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    other = second_portfolio(session)
    sync_seed_mappings(session)
    key = ("קניה רצף",)
    one = service(session, settings, portfolio)
    imp = one.stage(spark(ms.SPARK_TXS))
    one.create_account(imp.id, "Fund", AccountKind.HISHTALMUT)
    one.update(imp.id, mappings=[(key[0], None, TransactionType.SELL)])

    def types_for(pid: int) -> set[TransactionType]:
        rules = mapping_rules(session, pid)
        return {r.normalized_type for r in rules if r.raw_action == key[0]}

    assert types_for(portfolio.id) == {TransactionType.BUY, TransactionType.SELL}
    assert types_for(other.id) == {TransactionType.BUY}
    best = max(
        (r for r in mapping_rules(session, portfolio.id) if r.raw_action == key[0]),
        key=lambda r: (r.priority, r.specificity),
    )
    assert best.normalized_type is TransactionType.SELL


def test_unknown_actions_mapping_and_blockers(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(spark(ms.SPARK_TXS))
    svc.create_account(imp.id, "Fund", AccountKind.HISHTALMUT)
    preview = svc.preview(imp.id)
    assert preview.unknown_actions == [("שונות מזומן בשח", "התאמה")]
    with pytest.raises(ImportError_, match="map the unknown actions"):
        svc.commit(imp.id)
    svc.update(imp.id, mappings=[("שונות מזומן בשח", "התאמה", TransactionType.FEE_OTHER)])
    assert svc.preview(imp.id).unknown_actions == []
    rule = session.scalar(select(ActionMapping).where(ActionMapping.is_seed.is_(False)))
    assert rule is not None and rule.description_regex == "^התאמה$" and rule.priority == 10
    staged = session.scalars(
        select(StagedTransaction.type).where(StagedTransaction.import_id == imp.id)
    )
    assert TransactionType.UNKNOWN not in set(staged)


@pytest.mark.postgres
def test_kraken_upsert(session: Session, settings: Settings, portfolio: Portfolio) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("k.zip", ms.kraken_zip()))
    account = svc.create_account(imp.id, "Kraken")
    svc.commit(imp.id)
    n = count(session, account.id)
    rows = list(ms.KRAKEN_ROWS)
    rows[-1] = (*rows[-1][:7], "150.0", "0.5", "344.0")  # the last deposit was bigger
    imp2 = svc.stage(ReportFile("k2.zip", ms.kraken_zip(rows)))
    (match,) = svc.preview(imp2.id).matches  # no account number: matched by txids
    assert match.account_id == account.id and match.confident
    svc.update(imp2.id, account_id=match.account_id)
    d = svc.preview(imp2.id).diff
    assert d is not None and len(d.changed) == 1 and not d.added and not d.removed
    svc.commit(imp2.id)
    assert count(session, account.id) == n
    amounts = session.scalars(
        select(Transaction.amount_ccy).where(Transaction.external_id == "LTX008")
    )
    assert list(amounts) == [D("149.5")]


@pytest.mark.postgres
def test_wrong_institution_portfolio_scope_and_discard(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
    otsar = svc.create_account(imp.id, "Otsar")
    svc.commit(imp.id)
    imp2 = svc.stage(spark(ms.SPARK_TXS))
    with pytest.raises(ImportError_, match="different institution"):
        svc.update(imp2.id, account_id=otsar.id)
    with pytest.raises(ImportError_, match="choose the account kind"):
        svc.create_account(imp2.id, "Fund")
    other = Portfolio(name="Someone Else")
    session.add(other)
    session.flush()
    with pytest.raises(ImportError_, match="not found"):
        ImportService(session, settings, other.id).preview(imp2.id)
    with pytest.raises(ImportError_, match="not found"):
        ImportService(session, settings, other.id).update(imp.id, account_id=otsar.id)
    svc.discard(imp2.id)
    with pytest.raises(ImportError_, match="discarded"):
        svc.preview(imp2.id)
    assert imp2.status is ImportStatus.DISCARDED


@pytest.mark.sqlite_only
def test_backups_rotate(session: Session, settings: Settings, portfolio: Portfolio) -> None:
    svc = service(session, settings, portfolio)
    for _ in range(32):
        assert svc.backup() is not None
    assert len(list(settings.backups_dir.glob("tik-*.db"))) == 30


@pytest.mark.parametrize(
    ("first", "last", "covered_to", "expected"),
    [
        # Rows in one year: no whole-year guess, for a past year or the current one.
        (date(2025, 3, 1), date(2025, 5, 4), None, (date(2025, 3, 1), date(2025, 5, 4), "rows")),
        (date(2026, 3, 1), date(2026, 5, 4), None, (date(2026, 3, 1), date(2026, 5, 4), "rows")),
        # Two years.
        (date(2024, 12, 1), date(2025, 2, 1), None, (date(2024, 12, 1), date(2025, 2, 1), "rows")),
        # The last row 7 days before the upload, 8 days, the same day, and after it (settling).
        (date(2026, 8, 3), date(2026, 10, 25), None, (date(2026, 8, 3), TODAY, "upload")),
        (date(2026, 8, 3), date(2026, 10, 24), None,
         (date(2026, 8, 3), date(2026, 10, 24), "rows")),
        (date(2026, 8, 3), TODAY, None, (date(2026, 8, 3), TODAY, "rows")),
        (date(2026, 8, 3), date(2026, 11, 3), None, (date(2026, 8, 3), date(2026, 11, 3), "rows")),
        # The account is covered to 31/01: the next day is 31 days before the first row, 32 days,
        # the day before it, the first row's own day, and after it (the files overlap).
        (date(2025, 3, 4), date(2025, 5, 4), date(2025, 1, 31),
         (date(2025, 2, 1), date(2025, 5, 4), "continues")),
        (date(2025, 3, 5), date(2025, 5, 4), date(2025, 1, 31),
         (date(2025, 3, 5), date(2025, 5, 4), "rows")),
        (date(2025, 2, 2), date(2025, 5, 4), date(2025, 1, 31),
         (date(2025, 2, 1), date(2025, 5, 4), "continues")),
        (date(2025, 2, 1), date(2025, 5, 4), date(2025, 1, 31),
         (date(2025, 2, 1), date(2025, 5, 4), "rows")),
        (date(2025, 1, 9), date(2025, 5, 4), date(2025, 1, 31),
         (date(2025, 1, 9), date(2025, 5, 4), "rows")),
        # Both: it continues, and runs to the upload day.
        (date(2026, 8, 3), date(2026, 10, 30), date(2026, 7, 31),
         (date(2026, 8, 1), TODAY, "continues")),
    ],
)  # fmt: skip
def test_suggest_period(
    first: date, last: date, covered_to: date | None, expected: tuple[date, date, str]
) -> None:
    assert suggest_period(first, last, TODAY, covered_to) == expected


def suggestion(imp: Import) -> tuple[date | None, date | None, str | None, str | None]:
    summary = imp.summary_json or {}
    return imp.period_from, imp.period_to, summary["period_source"], summary.get("period_basis")


def test_a_suggested_period_follows_the_account(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """The account is known only after staging, and another of its files may be saved later: the
    suggestion is made again each time, until the user sets the period."""
    svc = service(session, settings, portfolio)
    txs = ms.SPARK_TXS
    account_id = commit_new_spark(
        svc, spark(txs[:3], "a.xlsx"), "Fund", (date(2025, 1, 1), date(2025, 2, 10))
    )
    imp = svc.stage(spark(txs[3:5], "b.xlsx"))  # Feb 28 .. Mar 1
    by_rows = (date(2025, 2, 28), date(2025, 3, 1), "suggested", "rows")
    assert suggestion(imp) == by_rows
    empty = svc.create_account(imp.id, "New", AccountKind.HISHTALMUT)
    assert suggestion(imp) == by_rows  # that account has nothing to continue
    svc.update(imp.id, account_id=account_id)
    continues = (date(2025, 2, 11), date(2025, 3, 1), "suggested", "continues")
    assert suggestion(imp) == continues
    svc.update(imp.id, account_id=empty.id)
    assert suggestion(imp) == by_rows
    svc.update(imp.id, account_id=account_id)

    # Two more wait: one whose period the user set, one still a suggestion. Saving the first
    # file changes only the suggestion (and marks its preview due).
    later = svc.stage(spark(txs[5:], "c.xlsx"))  # Mar 15 .. Apr 1
    mine = svc.stage(spark(txs[6:], "d.xlsx"))  # Apr 1
    svc.update(later.id, account_id=account_id)
    chosen = (date(2025, 3, 20), date(2025, 4, 30))
    svc.update(mine.id, account_id=account_id, period=chosen)
    assert suggestion(later) == (date(2025, 3, 15), date(2025, 4, 1), "suggested", "rows")
    assert suggestion(mine) == (*chosen, "user", None)
    svc.commit(imp.id)
    assert suggestion(later) == (date(2025, 3, 2), date(2025, 4, 1), "suggested", "continues")
    assert later.preview_due is not None
    assert suggestion(mine) == (*chosen, "user", None)
    # The saved rows before it stay, and the coverage is one stretch.
    preview = svc.commit(later.id)
    assert preview.diff is not None and not preview.diff.removed
    assert count(session, account_id) == len(txs)


def test_the_suggested_end_is_the_files_own_upload_day(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """A file answered days after its upload still runs to the upload day, in Israel."""
    svc = ImportService(session, settings, portfolio.id)
    imp = svc.stage(spark(ms.SPARK_TXS))  # its last row: Apr 1
    imp.imported_at = datetime(2025, 4, 2, 22, 30, tzinfo=UTC)  # 01:30 on Apr 3 in Israel
    svc.create_account(imp.id, "Fund", AccountKind.HISHTALMUT)
    assert suggestion(imp) == (date(2025, 1, 2), date(2025, 4, 3), "suggested", "upload")


def test_a_waiting_files_suggestion_follows_a_rebuild(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """An importer fix may read other rows in a file that waits: its suggestion holds them all."""
    svc = service(session, settings, portfolio)
    imp = svc.stage(spark(ms.SPARK_TXS))
    whole = suggestion(imp)
    imp.period_to = date(2025, 3, 1)  # as suggested when the later rows weren't read
    svc.replay(imp, commit=False)
    assert suggestion(imp) == whole
    chosen = (date(2025, 1, 1), date(2025, 6, 30))
    svc.update(imp.id, period=chosen)
    svc.replay(imp, commit=False)
    assert suggestion(imp) == (*chosen, "user", None)


def test_a_file_imported_again_keeps_the_period_it_had(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """One saved with a period tik had suggested (a whole year, before #62) isn't narrowed to its
    rows when an importer fix makes it read differently."""
    svc = service(session, settings, portfolio)
    file = spark(ms.SPARK_TXS)
    account_id = commit_new_spark(svc, file, "Fund", YEAR_2025)
    done = session.scalars(select(Import).where(Import.account_id == account_id)).one()
    done.summary_json = {**(done.summary_json or {}), "period_source": "suggested"}
    row = session.scalars(select(Transaction).where(Transaction.import_id == done.id)).first()
    assert row is not None
    session.delete(row)  # as if an older importer had missed it
    session.flush()
    again = svc.stage(file)
    assert (again.summary_json or {})["refreshes"] == done.id
    kept = (*YEAR_2025, "suggested", None)
    assert suggestion(again) == kept
    svc.update(again.id, account_id=account_id)
    assert suggestion(again) == kept


def test_corrections_cover_nothing_for_a_suggested_period(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    account_id = commit_new_spark(
        svc, spark(ms.SPARK_TXS[:2], "a.xlsx"), "Fund", (date(2024, 12, 1), date(2025, 1, 5))
    )
    done = session.scalars(select(Import).where(Import.account_id == account_id)).one()
    imp = svc.stage(spark(ms.SPARK_TXS[2:4], "b.xlsx"))  # Jan 31 ..
    svc.update(imp.id, account_id=account_id)
    assert suggestion(imp)[0] == date(2025, 1, 6)
    done.parser_version = CORRECTION_VERSION
    session.flush()
    svc.update(imp.id, account_id=account_id)
    assert suggestion(imp)[0] == date(2025, 1, 31)


def test_account_for_number_less_file_with_no_candidates(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(spark(ms.SPARK_TXS))
    assert svc.preview(imp.id).matches == []
    assert session.scalar(select(func.count()).select_from(Account)) == 0


def test_account_match_edges(session: Session, settings: Settings, portfolio: Portfolio) -> None:
    from tik.db.enums import Institution
    from tik.ingest import account_match
    from tik.ingest.fingerprint import RowIdentity

    svc = service(session, settings, portfolio)
    # An account with no data yet is not a candidate; neither is one with no overlapping dates.
    empty = Account(
        portfolio_id=portfolio.id,
        institution=Institution.SPARK,
        display_name="Empty",
        account_kind=AccountKind.HISHTALMUT,
        cash_model=CashModel.INSIDE,
        base_currency="ILS",
    )
    session.add(empty)
    funded = commit_new_spark(svc, spark(ms.SPARK_TXS[:2], "a.xlsx"), "A", YEAR_2025)
    later = RowIdentity(date(2030, 1, 1), "CASH", "FEE_OTHER", "x", None, D(-1))
    assert account_match.match_transactions(session, portfolio.id, Institution.SPARK, [later]) == []
    assert account_match.match_transactions(session, portfolio.id, Institution.SPARK, []) == []
    # Holdings against an account without snapshots: its transactions' securities are used.
    (m,) = account_match.match_holdings(
        session, portfolio.id, Institution.SPARK, {ms.SPARK_FUND[0]}
    )
    assert (m.account_id, m.score, m.confident) == (funded, 1.0, True)
    assert account_match.match_holdings(session, portfolio.id, Institution.SPARK, set()) == []


def otsar_account(portfolio: Portfolio, name: str, number: str | None) -> Account:
    return Account(
        portfolio_id=portfolio.id,
        institution=Institution.OTSAR,
        display_name=name,
        account_kind=AccountKind.BANK_SECURITIES,
        cash_model=CashModel.OUTSIDE,
        external_account_no=number,
        base_currency="ILS",
    )


def test_account_number_must_match(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
    svc.create_account(imp.id, "Otsar")
    svc.commit(imp.id)
    other, blank = (
        otsar_account(portfolio, "Other", "999-1"),
        otsar_account(portfolio, "Blank", None),
    )
    session.add_all([other, blank])
    session.flush()
    imp2 = svc.stage(ReportFile("o2.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS[:2])))
    with pytest.raises(ImportError_, match="file is for account number"):
        svc.update(imp2.id, account_id=other.id)
    with pytest.raises(ImportError_, match="belongs to your account"):
        svc.update(imp2.id, account_id=blank.id)  # the number is already the first account's
    assert blank.external_account_no is None


def test_number_is_filled_in_on_an_account_without_one(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    blank = otsar_account(portfolio, "Blank", None)
    session.add(blank)
    session.flush()
    imp = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
    svc.update(imp.id, account_id=blank.id)
    assert blank.external_account_no == f"{ms.OTSAR_BRANCH}-{ms.OTSAR_ACCOUNT}"


def test_kraken_txids_in_another_account(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("k.zip", ms.kraken_zip()))
    svc.create_account(imp.id, "Kraken")
    svc.commit(imp.id)
    imp2 = svc.stage(ReportFile("k2.zip", rezip(ms.kraken_zip())))
    svc.create_account(imp2.id, "Kraken 2")
    with pytest.raises(ImportError_, match="belong to another account of this portfolio"):
        svc.preview(imp2.id)


@pytest.mark.postgres
def test_overlapping_commits_of_one_kraken_ledger(
    session: Session, settings: Settings, portfolio: Portfolio, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same ledger staged twice, each into its own new account, and committed at the same
    moment: the second waits for the first and is refused, so no row counts twice."""
    svc = service(session, settings, portfolio)
    ids = []
    for name, data in (("k.zip", ms.kraken_zip()), ("k2.zip", rezip(ms.kraken_zip()))):
        imp = svc.stage(ReportFile(name, data))
        svc.create_account(imp.id, name)
        ids.append(imp.id)
    portfolio_id = portfolio.id
    session.commit()
    both_read = threading.Barrier(2, timeout=5)
    both_checked = threading.Barrier(2, timeout=1)
    real = ImportService._check_refresh

    def after_the_check(self: ImportService, imp: Import) -> None:
        with contextlib.suppress(threading.BrokenBarrierError):
            both_checked.wait()  # both here at once only if nothing kept them apart
        real(self, imp)

    monkeypatch.setattr(ImportService, "_check_refresh", after_the_check)
    db = open_database(settings)

    def commit(imp_id: int) -> str:
        with db.sessions() as s:
            own = ImportService(s, settings, portfolio_id, today=TODAY)
            assert not own.preview(imp_id).blockers
            both_read.wait()
            try:
                own.commit(imp_id)
            except ImportError_ as e:
                return str(e)
            s.commit()
            return "committed"

    try:
        with ThreadPoolExecutor(2) as pool:
            refused, done = sorted(pool.map(commit, ids), key=lambda r: r == "committed")
    finally:
        db.close()
    assert done == "committed"
    assert "belong to another account of this portfolio" in refused
    session.expire_all()
    txids = session.scalars(select(Transaction.external_id)).all()
    assert txids and len(txids) == len(set(txids))


@pytest.mark.postgres
def test_an_import_committed_elsewhere_since_it_was_read_is_refused(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """A commit reads the import again under the lock, not as this session loaded it before."""
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("k.zip", ms.kraken_zip()))
    svc.create_account(imp.id, "Kraken")
    session.commit()
    assert imp.status is ImportStatus.STAGED
    db = open_database(settings)
    try:
        with db.sessions() as other:
            ImportService(other, settings, portfolio.id, today=TODAY).commit(imp.id)
            other.commit()
    finally:
        db.close()
    with pytest.raises(ImportError_, match="is committed, not staged"):
        svc.commit(imp.id)


@pytest.mark.postgres
def test_same_kraken_ledger_in_two_portfolios(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Transaction ids are unique per account: another portfolio's identical ledger imports as if
    the first weren't there, and a later export changes only its own portfolio's rows."""
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("k.zip", ms.kraken_zip()))
    mine = svc.create_account(imp.id, "Kraken")
    svc.commit(imp.id)
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    other_svc = ImportService(session, settings, other.id, today=TODAY)
    imp2 = other_svc.stage(ReportFile("k.zip", ms.kraken_zip()))
    assert imp2.account_id is None and other_svc.preview(imp2.id).matches == []
    theirs = other_svc.create_account(imp2.id, "Kraken")
    d = other_svc.preview(imp2.id).diff
    assert d is not None and d.added and not (d.changed or d.removed or d.refreshed)
    other_svc.commit(imp2.id)

    def rows(account_id: int) -> dict[str | None, D]:
        session.expire_all()
        found = session.scalars(select(Transaction).where(Transaction.account_id == account_id))
        return {t.external_id: t.amount_ccy for t in found}

    before = rows(mine.id)
    assert before and rows(theirs.id) == before
    changed = list(ms.KRAKEN_ROWS)
    changed[-1] = (*changed[-1][:7], "150.0", "0.5", "344.0")
    imp3 = other_svc.stage(ReportFile("k2.zip", ms.kraken_zip(changed)))
    other_svc.update(imp3.id, account_id=theirs.id)
    other_svc.commit(imp3.id)
    assert rows(theirs.id) == before | {"LTX008": D("149.5")}
    assert rows(mine.id) == before


@pytest.mark.postgres
def test_unchanged_rows_keep_their_ids(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
    account = svc.create_account(imp.id, "Otsar")
    svc.commit(imp.id)
    before = {(fp, i) for fp, i in session.execute(select(Transaction.fingerprint, Transaction.id))}
    noted = session.scalar(select(Transaction).order_by(Transaction.id.desc()))
    assert noted is not None
    noted.notes = "a note"
    changed = [dataclasses.replace(ms.OTSAR_TXS[0], fee=D("-6.00")), *ms.OTSAR_TXS[1:]]
    imp2 = svc.stage(ReportFile("o2.xls", ms.otsar_transactions_xls(changed)))
    svc.commit(imp2.id)
    after = {(fp, i) for fp, i in session.execute(select(Transaction.fingerprint, Transaction.id))}
    assert len(before & after) == len(ms.OTSAR_TXS) - 1  # only the changed row was replaced
    assert count(session, account.id) == len(ms.OTSAR_TXS)
    assert session.scalar(select(Transaction.notes).where(Transaction.id == noted.id)) == "a note"


def test_two_confident_matches_are_ambiguous(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    rows = ms.SPARK_TXS[:4]
    commit_new_spark(svc, spark(rows, "a.xlsx"), "A", YEAR_2025)
    commit_new_spark(svc, ReportFile("b.xlsx", rezip(ms.spark_transactions_xlsx(rows))), "B",
                     YEAR_2025)  # fmt: skip
    probe_bytes = rezip(ms.spark_transactions_xlsx(rows), zipfile.ZIP_BZIP2)
    probe = svc.stage(ReportFile("p.xlsx", probe_bytes))
    matches = svc.preview(probe.id).matches
    assert len(matches) == 2 and not any(m.confident for m in matches)


def test_refresh_updates_every_field_and_keeps_notes(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Same total, different split between fee and tax: the stored row is refreshed in place."""
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
    svc.create_account(imp.id, "Otsar")
    svc.commit(imp.id)
    buy = session.scalar(select(Transaction).where(Transaction.raw_action == "קניה בבורסה"))
    assert buy is not None and (buy.commission, buy.tax_il) == (D(5), D(0))
    buy.notes, buy_id = "keep me", buy.id
    resplit = [dataclasses.replace(ms.OTSAR_TXS[0], fee=D("-3.00"), tax_il=D("-2.00")),
               *ms.OTSAR_TXS[1:]]  # fmt: skip
    imp2 = svc.stage(ReportFile("o2.xls", ms.otsar_transactions_xls(resplit)))
    d = svc.preview(imp2.id).diff
    assert d is not None and len(d.refreshed) == 1 and not d.changed and not d.is_noop
    svc.commit(imp2.id)
    session.expire_all()
    refreshed = session.get(Transaction, buy_id)
    assert refreshed is not None
    assert (refreshed.commission, refreshed.tax_il, refreshed.notes) == (D(3), D(2), "keep me")
    assert refreshed.import_id == imp2.id


def test_same_number_in_two_portfolios_each_lands_in_its_own_account(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """An account number is unique per portfolio: another portfolio's identical number answers
    as if it did not exist, and each portfolio's import lands in its own account."""
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
    mine = svc.create_account(imp.id, "Otsar")
    svc.commit(imp.id)
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    other_svc = ImportService(session, settings, other.id, today=TODAY)
    imp2 = other_svc.stage(ReportFile("o2.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS[:2])))
    assert imp2.account_id is None  # the first portfolio's account is not matched
    theirs = other_svc.create_account(imp2.id, "Mine")
    assert theirs.id != mine.id and theirs.external_account_no == mine.external_account_no
    other_svc.commit(imp2.id)
    session.expire_all()
    rows = {
        a: session.scalars(select(Transaction).where(Transaction.account_id == a)).all()
        for a in (mine.id, theirs.id)
    }
    assert len(rows[theirs.id]) == 2 and len(rows[mine.id]) != 2
    # Within one portfolio the number stays taken, naming its own account.
    imp3 = svc.stage(ReportFile("o3.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS[:1])))
    assert imp3.account_id == mine.id


def test_holdings_without_cash_keep_other_reports_cash(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """The online-balances report on the end-of-day report's date must not wipe its USD cash."""
    svc = service(session, settings, portfolio)
    imp = svc.stage(ReportFile("eod.xlsx", ms.excellence_end_of_day_xlsx()))
    account = svc.create_account(imp.id, "Excellence")
    svc.commit(imp.id)
    imp2 = svc.stage(ReportFile("online.xlsx", ms.excellence_holdings_xlsx()))
    preview = svc.preview(imp2.id)
    assert preview.account_id == account.id
    assert any("no USD cash; keeping" in w for w in preview.warnings)
    svc.commit(imp2.id)
    rows = session.execute(select(CashSnapshot.currency, CashSnapshot.amount)).all()
    cash = {row.currency: row.amount for row in rows}
    assert cash == {"ILS": D(8000), "USD": D("42.5")}  # ILS replaced, USD kept


def test_a_file_read_differently_now_is_imported_again(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    # An older importer left a row the file doesn't have (as the removed implied conversions
    # did): the same file is no longer refused, and importing it again puts the rows right.
    svc = service(session, settings, portfolio)
    data = ms.excellence_transactions_xlsx(ms.EXC_TXS[:3])
    imp = svc.stage(ReportFile("e.xlsx", data))
    account = svc.create_account(imp.id, "Excellence")
    svc.commit(imp.id)
    rows = count(session, account.id)
    stale = session.scalars(select(Transaction).where(Transaction.import_id == imp.id)).first()
    assert stale is not None
    session.add(
        Transaction(
            account_id=account.id,
            import_id=imp.id,
            value_date=stale.value_date,
            type=TransactionType.FX_CONVERSION,
            raw_action="old importer's guess",
            currency="USD",
            amount_ccy=D("10"),
            fingerprint="stale",
            raw_json={"implied": True},
        )
    )
    session.flush()
    again = svc.stage(ReportFile("e-again.xlsx", data))
    preview = svc.preview(again.id)
    assert preview.account_id == account.id  # the first import's account and period
    assert preview.period == (imp.period_from, imp.period_to)
    assert preview.warnings[0] == (
        f"imported before (import {imp.id}), but tik now reads this file differently: "
        "importing it again updates the rows below"
    )
    assert preview.diff is not None
    assert [k.item.raw_action for k in preview.diff.removed] == ["old importer's guess"]
    assert preview.diff.added == []
    svc.commit(again.id)
    assert count(session, account.id) == rows
    # Now it reads the same: refused again.
    with pytest.raises(AlreadyImportedError, match=f"import {again.id}"):
        svc.stage(ReportFile("e-third.xlsx", data))


def test_a_holdings_file_is_still_refused_as_a_duplicate(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    data = ms.excellence_holdings_xlsx()
    imp = svc.stage(ReportFile("h.xlsx", data))
    svc.create_account(imp.id, "Excellence")
    svc.commit(imp.id)
    with pytest.raises(AlreadyImportedError, match="already imported"):
        svc.stage(ReportFile("h-again.xlsx", data))


def test_importing_again_keeps_what_the_user_gave(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    data = ms.phoenix_yearly_pdf()
    imp = svc.stage(ReportFile("yearly.pdf", data))
    svc.create_account(imp.id, ms.PHX_FUND)
    (estimated,) = svc.preview(imp.id).estimated
    svc.update(imp.id, row_dates={estimated.file_row_index: date(2024, 5, 1)})
    svc.commit(imp.id)
    # The same file reads the same (its portfolio-dated transfer included): refused.
    with pytest.raises(AlreadyImportedError):
        svc.stage(ReportFile("yearly-again.pdf", data))
    first = session.scalars(select(Transaction).where(Transaction.import_id == imp.id)).first()
    assert first is not None
    session.delete(first)  # an older importer missed a row
    session.flush()
    again = svc.stage(ReportFile("yearly-again.pdf", data))
    preview = svc.preview(again.id)
    assert preview.estimated == []  # the portfolio's date carries over
    assert preview.diff is not None and len(preview.diff.added) == 1
    svc.commit(again.id)
    transfer = session.scalar(
        select(Transaction).where(Transaction.raw_action == "כספים שהעברת לחשבון")
    )
    assert transfer is not None and transfer.value_date == date(2024, 5, 1)


def test_an_old_file_doesnt_undo_the_newer_one_that_replaced_it(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    svc = service(session, settings, portfolio)
    older = ms.excellence_transactions_xlsx([ms.EXC_TXS[0], ms.EXC_TXS[2]])
    imp = svc.stage(ReportFile("older.xlsx", older))
    account = svc.create_account(imp.id, "Excellence")
    svc.commit(imp.id)
    newer = svc.stage(ReportFile("newer.xlsx", ms.excellence_transactions_xlsx(ms.EXC_TXS[:3])))
    svc.update(newer.id, period=(imp.period_from, imp.period_to))  # type: ignore[arg-type]
    svc.commit(newer.id)
    rows = count(session, account.id)
    with pytest.raises(AlreadyImportedError, match="already imported"):
        svc.stage(ReportFile("older-again.xlsx", older))
    assert count(session, account.id) == rows


@pytest.mark.postgres
def test_a_refresh_is_refused_if_a_newer_file_replaced_it_meanwhile(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    # Staged to refresh its earlier import (it reads differently now), then held while a newer
    # export of the same period is committed: committing it would undo the newer one.
    svc = service(session, settings, portfolio)
    older = ms.excellence_transactions_xlsx([ms.EXC_TXS[0], ms.EXC_TXS[2]])
    imp = svc.stage(ReportFile("older.xlsx", older))
    account = svc.create_account(imp.id, "Excellence")
    svc.commit(imp.id)
    first = session.scalars(select(Transaction).where(Transaction.import_id == imp.id)).first()
    assert first is not None
    session.delete(first)  # an older importer missed a row
    session.flush()
    again = svc.stage(ReportFile("older-again.xlsx", older))
    assert svc.preview(again.id).diff is not None
    newer = svc.stage(ReportFile("newer.xlsx", ms.excellence_transactions_xlsx(ms.EXC_TXS[:3])))
    svc.update(newer.id, period=(imp.period_from, imp.period_to))  # type: ignore[arg-type]
    svc.commit(newer.id)
    rows = count(session, account.id)
    with pytest.raises(ReplacedError, match="replaced this file's period since it was staged"):
        svc.commit(again.id)
    assert count(session, account.id) == rows
    assert session.get_one(Import, again.id).status is ImportStatus.STAGED
    # Its earlier import gone altogether (a rebuild, say): refused, saying why.
    session.get_one(Import, again.id).summary_json = {"refreshes": 999_999}
    with pytest.raises(ReplacedError, match="can no longer read the import"):
        svc.commit(again.id)


def test_a_file_tik_cant_read_now_is_still_just_a_duplicate(
    session: Session, settings: Settings, portfolio: Portfolio, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = service(session, settings, portfolio)
    data = ms.excellence_transactions_xlsx(ms.EXC_TXS[:3])
    imp = svc.stage(ReportFile("e.xlsx", data))
    svc.create_account(imp.id, "Excellence")
    svc.commit(imp.id)

    def fail(*_: object, **__: object) -> None:
        raise ImportError_("rows outside the period")

    monkeypatch.setattr(svc, "_diff", fail)
    with pytest.raises(AlreadyImportedError, match="already imported"):
        svc.stage(ReportFile("e-again.xlsx", data))


def test_same_bytes_with_a_later_period_extend_coverage(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """Kraken's fetch names its period only in the file name: with nothing new the bytes repeat,
    but the ledger was checked through a later day."""
    svc = service(session, settings, portfolio)
    data = ms.kraken_csv().encode()
    first = svc.stage(ReportFile("kraken-spot-ledgers-2025-01-01-2025-06-30.csv", data))
    account = svc.create_account(first.id, "Kraken")
    svc.commit(first.id)
    same = "kraken-spot-ledgers-2025-01-01-2025-06-30.csv"
    with pytest.raises(AlreadyImportedError):  # the same bytes, the same period
        svc.stage(ReportFile(same, data))
    with pytest.raises(AlreadyImportedError):  # an earlier period doesn't extend it either
        svc.stage(ReportFile("kraken-spot-ledgers-2025-01-01-2025-05-31.csv", data))
    later = svc.stage(ReportFile("kraken-spot-ledgers-2025-01-01-2025-07-15.csv", data))
    assert later.period_to == date(2025, 7, 15)
    svc.update(later.id, account_id=account.id)
    preview = svc.preview(later.id)
    d = preview.diff
    assert d is not None and not (d.added or d.removed or d.changed)
    assert any("no new rows" in w and "15/07/2025" in w for w in preview.warnings)
    from tik.reconcile.freshness import data_as_of
    from tik.reconcile.health import account_health

    assert data_as_of(account_health(session, account)) == date(2025, 6, 30)
    before = count(session, account.id)
    svc.commit(later.id)
    assert count(session, account.id) == before
    assert data_as_of(account_health(session, account)) == date(2025, 7, 15)
    assert session.get_one(Import, later.id).period_to == date(2025, 7, 15)
    with pytest.raises(AlreadyImportedError):  # now that one is the latest
        svc.stage(ReportFile("kraken-spot-ledgers-2025-01-01-2025-07-15.csv", data))


def test_a_file_that_cannot_be_read_any_more_is_still_already_imported(
    session: Session, settings: Settings, portfolio: Portfolio, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.importers.base import ParseError

    svc = service(session, settings, portfolio)
    data = ms.kraken_csv().encode()
    name = "kraken-spot-ledgers-2025-01-01-2025-06-30.csv"
    first = svc.stage(ReportFile(name, data))
    svc.create_account(first.id, "Kraken")
    svc.commit(first.id)

    def unreadable(file: ReportFile, rules: object) -> object:
        raise ParseError("changed format")

    monkeypatch.setattr("tik.ingest.staging.parse_file", unreadable)
    with pytest.raises(AlreadyImportedError):
        svc.stage(ReportFile(name, data))


def test_a_picked_currency_doesnt_split_a_symbol_only_security_on_re_import(
    session: Session, settings: Settings, portfolio: Portfolio
) -> None:
    """A manual-history security (symbol only, ILS assumed) whose currency the user picked
    differently stays one security when its file is imported again: the file only says what
    tik assumed."""
    from tik.db.enums import CurrencySource, PriceUnit
    from tik.db.models import Security

    from .test_rebuild import MANUAL_A, manual

    svc = service(session, settings, portfolio)
    imp = svc.stage(manual("a.csv", MANUAL_A))
    svc.create_account(imp.id, "Manual")
    svc.commit(imp.id)
    zed = session.scalars(select(Security).where(Security.symbol == "ZZZ")).one()
    assert (zed.currency, zed.currency_source) == ("ILS", None)
    zed.currency, zed.currency_source = "USD", CurrencySource.MANUAL
    session.flush()
    again = svc.stage(
        manual("a2.csv", [*MANUAL_A[:-1], "29/01/2024,transfer_out,YYY,Why,1,,ILS,,,,"])
    )
    svc.update(again.id, account_id=imp.account_id)
    svc.commit(again.id)
    assert len(session.scalars(select(Security).where(Security.symbol == "ZZZ")).all()) == 1
    assert (zed.currency, zed.currency_source) == ("USD", CurrencySource.MANUAL)
    # A currency the file states for itself is another matter: a report-stated one is never
    # replaced by a pick (the other listing keeps its own security).
    zed.currency_source = CurrencySource.REPORT
    session.flush()
    assert svc._find_security(SecurityRef("ZZZ", "ILS", PriceUnit.MAJOR, name="Zed")) is None
