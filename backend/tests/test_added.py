"""Rows added through the connector (#302): the file they are kept in, where each may go, and that
adding never removes anything, nor does another manual file remove them. Invented values."""

from __future__ import annotations

import json
import random
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik.analytics.report import manual_history_note
from tik.api.previews import previewed
from tik.config import Settings, get_settings
from tik.db.enums import ImportStatus, Institution, PropertyItem, ReportKind, TransactionType
from tik.db.migrate import migrate
from tik.db.models import Account, Import, Portfolio, Transaction
from tik.db.session import open_database
from tik.importers.added import VERSION, AddedRows
from tik.importers.base import MORTGAGE_PREFIX, ParseError, ReportFile, StatedTotal
from tik.importers.detect import UnrecognizedFormatError, detect, parse_file
from tik.ingest.added_answers import Answer, answer
from tik.ingest.added_rows import ADDED, Kind, Refusal, Reports
from tik.ingest.rebuild import rebuild
from tik.ingest.staging import (
    COMMITTED_SEQ,
    AlreadyImportedError,
    AlreadyWaitingError,
    ImportError_,
    ImportService,
)
from tik.reconcile.health import account_health
from tik.reconcile.track_estimate import DERIVED_PARSERS
from tik.reconcile.unreported import UNREPORTED_RETURN

from .synthetic import make_synthetic as ms
from .test_manual import correction, manual, official_otsar
from .test_unreported import CLOSING_2023, balance_rows, estimated, raised, yearly
from .test_unreported import correction as pension_correction

T = TransactionType
BUY = {"action": "buy", "security": "2222222", "name": "ETF", "quantity": "10",
       "price": "15", "currency": "ILS"}  # fmt: skip


def row(day: str, **fields: Any) -> dict[str, Any]:
    return {"date": day, **(BUY if "action" not in fields else {}), **fields}


def deposit(day: str, amount: str = "100") -> dict[str, Any]:
    return row(day, action="deposit", currency="ILS", amount=amount)


def batch(
    account: int, *rows: dict[str, Any], institution: str = "otsar", **top: Any
) -> ReportFile:
    data = {"format": "tik added rows", "version": 1, "account": account,
            "institution": institution, "source": "a bill", "rows": list(rows), **top}  # fmt: skip
    return ReportFile("added.json", json.dumps(data).encode())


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
def svc(session: Session, settings: Settings) -> ImportService:
    portfolio = Portfolio(name="Portfolio")
    session.add(portfolio)
    session.flush()
    return ImportService(session, settings, portfolio.id, today=date(2026, 11, 1))


def add(svc: ImportService, file: ReportFile, left_out: tuple[int, ...] = ()) -> Import:
    imp = svc.stage(file, added=True)
    if left_out:
        answer(svc, imp, left_out, Answer.LEAVE_OUT)
    keep_all(svc, imp)
    svc.commit(imp.id)
    return imp


def keep_all(svc: ImportService, imp: Import) -> None:
    """Say of every row that looks like another movement that it isn't the same one."""
    check = svc.preview(imp.id).check
    assert check is not None  # also of a manual file, beside rows that were added
    for number, row_ in check.rows.items():
        for other in row_.alike:
            answer(svc, imp, [number], Answer.DIFFERENT, other.key)


def codes(svc: ImportService, file: ReportFile) -> dict[str, object]:
    """The conflicts of a batch's preview, each with the rows it names; then it is discarded."""
    imp = svc.stage(file, added=True)
    found: dict[str, object] = {c.code: c.params.get("rows") for c in svc.preview(imp.id).conflicts}
    if found:
        with pytest.raises(ImportError_, match="can't commit yet"):
            svc.commit(imp.id)
    svc.discard(imp.id)
    return found


def stored(session: Session) -> set[tuple[Any, ...]]:
    """Every row, but those tik derives itself."""
    derived = select(Import.id).where(Import.parser_version.in_(DERIVED_PARSERS))
    return {
        (t.account_id, t.import_id, t.fingerprint, t.external_id, t.value_date, t.raw_action,
         t.amount_ccy, t.quantity, t.raw_description)
        for t in session.scalars(select(Transaction).where(Transaction.import_id.not_in(derived)))
    }  # fmt: skip


def added(session: Session) -> dict[str, str]:
    """The added rows still there: what each was saved as."""
    rows = session.scalars(select(Transaction).where(Transaction.external_id.is_not(None)))
    return {t.external_id: t.raw_action for t in rows if (t.external_id or "").startswith("added:")}


def rebuilt(session: Session, settings: Settings) -> None:
    session.commit()
    rebuild(session, settings)
    session.expire_all()


# --- the file ---


def test_a_batch_parses_with_the_manual_files_rules() -> None:
    file = batch(
        7,
        row("2024-12-10", fee="5", note="first", source_text="10 units at 15"),
        row("2024-12-11", unclear=["price"], price=None, source_text="a blurred line"),
        period=["2024-12-01", "2024-12-31"],
        covers=["2024-12-01", "2024-12-31"],
        rows_seen=3,
        totals=[{"what": "buy", "currency": "ILS", "amount": "150.00"}],
    )
    assert isinstance(detect(file), AddedRows)
    result = parse_file(file, [])
    assert (result.institution, result.parser_version) == (Institution.OTSAR, VERSION)
    assert (result.period_from, result.period_to) == (date(2024, 12, 1), date(2024, 12, 31))
    (buy,) = result.transactions
    assert (buy.type, buy.value_date, buy.amount_ccy) == (T.BUY, date(2024, 12, 10), D(-155))
    assert buy.raw_description == "first · a bill"
    assert (buy.raw["source"], buy.raw["source_text"]) == ("a bill", "10 units at 15")
    assert buy.external_id is not None
    prefix, digest, index = buy.external_id.split(":")
    assert (prefix, len(digest), index) == ("added", 40, "1")
    said = result.added
    assert said is not None and (said.account_id, said.source, said.rows_seen) == (7, "a bill", 3)
    assert said.period == (date(2024, 12, 1), date(2024, 12, 31))
    assert said.totals == [StatedTotal("buy", "ILS", D("150.00"))]
    (unclear,) = said.unclear
    assert (unclear.file_row_index, unclear.fields) == (2, ("price",))
    assert (unclear.cells["quantity"], unclear.source_text) == ("10", "a blurred line")


def test_without_covers_a_batch_has_no_period() -> None:
    result = parse_file(batch(7, row("2024-12-10")), [])
    assert (result.period_from, result.period_to) == (None, None)


def test_a_propertys_rows_take_its_own_actions() -> None:
    rent = row("2026-01-01", action="rent", through="manager", currency="ILS", amount="4000")
    bill = row("2026-01-02", action="insurance", through="owner", currency="ILS", amount="900",
               source="a policy", note="yearly")  # fmt: skip
    one, two = parse_file(batch(7, rent, bill, institution="manual"), []).transactions
    assert (one.property_item, one.type, one.amount_ccy) == (PropertyItem.RENT, T.DIVIDEND, 4000)
    assert (one.raw_description, two.raw_description) == ("a bill", "yearly · a policy")
    assert (one.outside_cash, two.outside_cash, two.amount_ccy) == (False, True, D(-900))


GOOD = row("2024-12-10")


@pytest.mark.parametrize(
    ("rows", "top", "message"),
    [
        ([GOOD], {"version": 2}, "version"),
        ([GOOD], {"account": "7"}, "whole numbers"),
        ([GOOD], {"account": True}, "whole numbers"),
        ([GOOD], {"rows_seen": "3"}, "whole numbers"),
        ([GOOD], {"institution": "nowhere"}, "unknown institution"),
        ([GOOD], {"institution": "kraken"}, "can't be added"),
        ([GOOD], {"source": " "}, "name its source"),
        ([GOOD], {"source": 5}, "must be text"),
        ([GOOD], {"more": 1}, "unknown field 'more'"),
        ([GOOD], {"covers": "2024"}, "a first and a last day"),
        ([GOOD], {"covers": ["2024-12-31", "2024-12-01"]}, "starts after it ends"),
        ([GOOD], {"covers": ["2024-12-11", "2024-12-31"]}, "outside the 'covers' dates"),
        ([GOOD], {"totals": {}}, "must be a list"),
        ([GOOD], {"totals": [1]}, "total 1: not an object"),
        ([GOOD], {"totals": [{"what": "rent", "currency": "ILS", "amount": "1"}]}, "known total"),
        ([], {}, "no movements"),
        (["x"], {}, "row 1: not an object"),
        ([row("10/12/2024")], {}, "row 1: a date must be written YYYY-MM-DD"),
        ([row("20241210")], {}, "row 1: a date must be written YYYY-MM-DD"),
        ([row("2024-12-10", note="a\0b")], {}, "can't be kept"),
        ([row("2024-12-10", through="owner")], {}, "row 1: unknown field 'through'"),
        ([row("2024-12-10", quantity=10)], {}, "'quantity' must be text"),
        ([row("2024-12-10", unclear=["colour"])], {}, "must list fields of the row"),
        ([GOOD, row("2024-12-10", price="")], {}, "row 2: a buy needs a quantity and a price"),
        ([row("2024-12-10", action="conversion_in", security="X", currency="USD", amount="1")],
         {}, "a conversion has no security"),
    ],
)  # fmt: skip
def test_errors(rows: list[Any], top: dict[str, Any], message: str) -> None:
    with pytest.raises(ParseError, match=message):
        AddedRows().parse(_file(rows, top))


def _file(rows: list[Any], top: dict[str, Any]) -> ReportFile:
    data = json.loads(batch(7, *rows).data)
    return ReportFile("added.json", json.dumps({**data, **top}).encode())


@pytest.mark.parametrize(
    "file",
    [
        ReportFile("x.json", b"not json"),
        ReportFile("x.json", b"[" * 200_000),
        ReportFile("x.json", b'{"format": "another"}'),
        ReportFile("x.csv", batch(7, GOOD).data),
    ],
)
def test_other_files_are_not_taken_for_one(file: ReportFile) -> None:
    assert AddedRows().detect(file) == 0.0
    with pytest.raises(ParseError, match="not a file of added rows"):
        AddedRows().parse(file)


def test_an_upload_cannot_be_one(svc: ImportService) -> None:
    account = official_otsar(svc)
    with pytest.raises(UnrecognizedFormatError):
        svc.stage(batch(account.id, row("2025-01-10")))
    with pytest.raises(UnrecognizedFormatError):
        svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()), added=True)


# --- where a row may go: the plan's table ---

REPORTS = ((date(2024, 1, 1), date(2024, 6, 30)), (date(2025, 1, 1), date(2025, 6, 30)))
TYPED = ((date(2023, 6, 1), date(2023, 12, 31)),)


@pytest.mark.parametrize(
    ("day", "most", "pension", "a_property"),
    [
        (date(2024, 1, 1), Kind.CORRECTION, Refusal.IN_REPORT, Refusal.IN_REPORT),
        (date(2025, 6, 30), Kind.CORRECTION, Refusal.IN_REPORT, Refusal.IN_REPORT),
        (date(2024, 7, 1), Refusal.NEEDS_REPORT, Kind.CORRECTION, Kind.HISTORY),
        (date(2024, 12, 31), Refusal.NEEDS_REPORT, Kind.CORRECTION, Kind.HISTORY),
        (date(2025, 7, 1), Refusal.NEEDS_REPORT, Kind.CORRECTION, Kind.HISTORY),
        (date(2023, 12, 31), Kind.HISTORY, Kind.HISTORY, Kind.HISTORY),
        (date(2023, 5, 31), Refusal.NEEDS_COVERS, Refusal.NEEDS_COVERS, Kind.HISTORY),
    ],
)
def test_the_table_of_days(
    day: date, most: Kind | Refusal, pension: Kind | Refusal, a_property: Kind | Refusal
) -> None:
    assert Reports(REPORTS, TYPED).decide(day) is most
    assert Reports(REPORTS, TYPED, states_balances=True).decide(day) is pension
    assert Reports(REPORTS, TYPED, is_property=True).decide(day) is a_property


def test_with_no_reports_every_day_is_history() -> None:
    for states_balances in (False, True):
        reports = Reports((), TYPED, states_balances=states_balances)
        assert reports.decide(date(2023, 7, 1)) is Kind.HISTORY
        assert reports.decide(date(2024, 7, 1)) is Refusal.NEEDS_COVERS


def test_an_accounts_rows_by_day(svc: ImportService, session: Session) -> None:
    account = official_otsar(svc)  # reports from 01/01/2025 on
    last = session.scalars(select(Import.period_to).where(Import.period_to.is_not(None))).one()
    assert last is not None
    after = last.replace(year=last.year + 1).isoformat()
    assert codes(svc, batch(account.id, row("2025-01-10"))) == {}
    assert codes(svc, batch(account.id, row("2025-01-10"), row(after))) == {
        "added_rows_need_report": "2"
    }
    before = row("2024-12-10")
    assert codes(svc, batch(account.id, before)) == {"added_rows_need_covers": "1"}
    overlapping = batch(account.id, before, covers=["2024-12-01", "2025-01-01"])
    assert list(codes(svc, overlapping)) == ["added_covers_overlaps"]
    assert codes(svc, batch(account.id, deposit("2025-01-10"))) == {"cash_outside_account": "1"}
    blurred = row("2025-01-10", unclear=["price"])
    assert codes(svc, batch(account.id, GOOD | {"date": "2025-01-10"}, blurred)) == {
        "added_rows_unclear": "2"
    }


def test_a_correction_and_history_are_labelled_as_those_files_rows(
    svc: ImportService, session: Session
) -> None:
    account = official_otsar(svc)
    covered = account_health(session, account).coverage
    fixed = add(svc, batch(account.id, row("2025-01-10")))
    assert fixed.period_from is None and (fixed.summary_json or {})[ADDED] == {
        "kinds": {"1": "correction"}
    }
    assert account_health(session, account).coverage == covered  # it covers nothing
    add(svc, batch(account.id, row("2024-12-10"), covers=["2024-12-01", "2024-12-31"]))
    assert account_health(session, account).coverage.start == date(2024, 12, 1)
    # A day that is covered by now needs no `covers` again.
    add(svc, batch(account.id, row("2024-12-11")))
    assert sorted(added(session).values()) == ["correction: buy", "manual: buy", "manual: buy"]
    note = manual_history_note(session, account, date(2025, 6, 30))
    assert note is not None and "2 row(s)" in note and "1 manual correction" in note


def test_a_pensions_rows_by_day(svc: ImportService, session: Session, settings: Settings) -> None:
    first = svc.stage(yearly(2023))
    account = svc.create_account(first.id, ms.CLAL_FUND)
    svc.commit(first.id)
    closing = ms.clal_yearly_closing(year=2024, opening=CLOSING_2023)
    later = svc.stage(yearly(2025, closing))
    svc.update(later.id, account_id=account.id)
    svc.commit(later.id)

    def of(*days: str, **top: Any) -> ReportFile:
        return batch(account.id, *(deposit(d) for d in days), institution="clal", **top)

    assert codes(svc, of("2023-03-15", "2024-03-15")) == {"added_rows_in_report": "1"}
    assert codes(svc, of("2022-03-15")) == {"added_rows_need_covers": "1"}
    add(svc, of("2022-03-15", covers=["2022-01-01", "2022-12-31"]))
    add(svc, of("2024-03-15", "2026-03-15"))
    assert sorted(added(session).values()) == [
        "correction: deposit", "correction: deposit", "manual: deposit"
    ]  # fmt: skip
    # A corrections file is the whole set of the file's own corrections, not of these.
    typed = svc.stage(pension_correction("15/04/2024,deposit,,,,,ILS,50,,,"))
    svc.update(typed.id, account_id=account.id)
    preview = svc.preview(typed.id)
    assert preview.diff is not None and not preview.replaces_rows
    svc.commit(typed.id)
    assert len(added(session)) == 3
    # The report of the days between them states its own deposits, and says what it replaces.
    missing = svc.stage(yearly(2024, CLOSING_2023))
    svc.update(missing.id, account_id=account.id)
    (note,) = [
        w for w in svc.preview(missing.id).warnings if w.code == "corrections_replaced_by_report"
    ]
    assert note.params["count"] == 2
    svc.commit(missing.id)
    assert sorted(added(session).values()) == ["correction: deposit", "manual: deposit"]
    before = stored(session)
    rebuilt(session, settings)  # its day is inside a report by now: not asked again
    assert stored(session) == before


@pytest.mark.parametrize(
    "order", [("batch", 2021, 2025), ("batch", 2025, 2021), (2025, "batch", 2021)]
)
def test_a_batch_in_a_pensions_gaps_is_the_owners_deposits(
    svc: ImportService, session: Session, settings: Settings, order: tuple[str | int, ...]
) -> None:
    """One batch, a row before the 2023 report (history) and one after it (a correction): once the
    reports of 2021 and 2025 are there, the typed rows are their gaps' only deposits, and the
    return is the rest of each jump."""
    opening_2023 = raised(D(20000))  # 2021 closes as CLOSING_2023, and 2023 opens 20,000 above
    closing_2023 = ms.clal_yearly_closing(year=2023, opening=opening_2023)
    opening_2025 = (closing_2023[0] + D(40000), closing_2023[1], closing_2023[2])
    first = svc.stage(yearly(2023, opening_2023))
    account = svc.create_account(first.id, ms.CLAL_FUND)
    svc.commit(first.id)
    # 2022 is covered first: a batch with a row outside its own `covers` is refused.
    early = deposit("2022-02-15", "700")
    add(svc, batch(account.id, early, institution="clal", covers=["2022-01-01", "2022-12-31"]))
    reports = {2021: yearly(2021), 2025: yearly(2025, opening_2025)}
    for name in order:
        if isinstance(name, int):
            later = svc.stage(reports[name])
            svc.update(later.id, account_id=account.id)
            svc.commit(later.id)
        else:
            rows = deposit("2022-03-15", "300"), deposit("2024-03-15", "5000")
            add(svc, batch(account.id, *rows, institution="clal"))

    def check() -> None:
        # Nothing else is in the gaps: no estimated deposits beside the typed ones.
        assert [r for r in balance_rows(session) if r[0].year in (2022, 2024)] == [
            (date(2022, 2, 15), "manual: deposit", D(700)),
            (date(2022, 3, 15), "manual: deposit", D(300)),
            (date(2022, 12, 31), UNREPORTED_RETURN, D(19000)),
            (date(2024, 3, 15), "correction: deposit", D(5000)),
            (date(2024, 12, 31), UNREPORTED_RETURN, D(35000)),
        ]
        assert len(estimated(session)) == 2
        for year, opening in ((2023, opening_2023), (2025, opening_2025)):
            before = [a for day, _, a in balance_rows(session) if day < date(year, 1, 1)]
            assert sum(before, D(0)) == sum(opening, D(0))
        health = account_health(session, account)
        assert [m.code for m in health.messages] == ["unreported_period_gain_estimated"] * 2

    check()
    rebuilt(session, settings)
    check()


def test_a_conversion_keeps_both_its_rows(svc: ImportService) -> None:
    imp = svc.stage(manual(["01/01/2024,deposit,,,,,ILS,1000,,,"], "excellence", "1"))
    account = svc.create_account(imp.id, "Broker")
    svc.commit(imp.id)
    out = row("2024-02-01", action="conversion_out", currency="ILS", amount="370")
    into = row("2024-02-01", action="conversion_in", currency="USD", amount="100")
    file = batch(account.id, out, into, institution="excellence")
    assert codes(svc, file) == {}
    half = svc.stage(file, added=True)
    half.summary_json = {**(half.summary_json or {}), ADDED: {"left_out": [2]}}
    assert [c.code for c in svc.preview(half.id).conflicts] == ["added_conversion_unpaired"]


# --- adding only adds ---


def test_rows_left_out_stay_out_in_a_rebuild(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    account = official_otsar(svc)
    blurred = row("2025-01-12", price="", unclear=["price"])
    file = batch(account.id, row("2025-01-10"), row("2025-01-11"), blurred)
    imp = add(svc, file, left_out=(2, 3))
    assert [i.rsplit(":", 1)[1] for i in added(session)] == ["1"]
    before = stored(session)
    rebuilt(session, settings)
    assert stored(session) == before
    assert (imp.summary_json or {})[ADDED] == {"left_out": [2, 3], "kinds": {"1": "correction"}}


def test_a_rebuild_does_not_decide_again(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    """Each row stays what it was saved as, and is taken without asking where it may go, also when
    the report or the history that decided it isn't there as the batch is read again."""
    account = official_otsar(svc)
    typed = svc.stage(
        manual(["10/12/2024,buy,2222222,ETF,1,15,ILS,,,,"], covers="01/12/2024,31/12/2024")
    )
    svc.commit(typed.id)
    add(svc, batch(account.id, row("2024-12-20"), row("2025-01-20")))
    saved = added(session)
    assert sorted(saved.values()) == ["correction: buy", "manual: buy"]
    typed.status = ImportStatus.DISCARDED
    report = session.scalars(select(Import).where(Import.file_name == "o.xls")).one()
    report.summary_json = {**(report.summary_json or {}), COMMITTED_SEQ: 100}  # read last
    rebuilt(session, settings)
    assert added(session) == saved


def test_the_preview_of_a_second_copy_asks_for_no_period(
    svc: ImportService, session: Session
) -> None:
    account = official_otsar(svc)
    file = batch(account.id, row("2025-01-10"))
    one = svc.stage(file, added=True)
    one.status = ImportStatus.DISCARDED
    session.flush()
    add(svc, file)
    one.status = ImportStatus.STAGED
    assert previewed(svc, one).blockers == ["these rows were already added"]


def test_sent_twice_it_is_one_batch(svc: ImportService, session: Session) -> None:
    account = official_otsar(svc)
    covers = ["2024-12-01", "2024-12-31"]  # with a period, as a file that would be read again
    file = batch(account.id, row("2024-12-10"), row("2024-12-11"), covers=covers)
    waiting = svc.stage(file, added=True)
    with pytest.raises(AlreadyWaitingError) as again:
        svc.stage(file, added=True)
    assert again.value.import_id == waiting.id
    waiting.summary_json = {**(waiting.summary_json or {}), ADDED: {"left_out": [2]}}
    svc.commit(waiting.id)
    with pytest.raises(AlreadyImportedError):  # though it reads one row more than was saved
        svc.stage(file, added=True)


def test_a_second_copy_staged_at_once_is_refused(svc: ImportService, session: Session) -> None:
    account = official_otsar(svc)
    file = batch(account.id, row("2025-01-10"))
    one = svc.stage(file, added=True)
    one.status = ImportStatus.DISCARDED  # as if the other request hadn't seen it
    session.flush()
    two = svc.stage(file, added=True)
    one.status = ImportStatus.STAGED
    keep_all(svc, two)
    svc.commit(two.id)
    with pytest.raises(ImportError_, match="already added"):
        svc.commit(one.id)


def test_its_account_and_days_are_its_own(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    account = official_otsar(svc)
    imp = svc.stage(batch(account.id, row("2025-01-10")), added=True)
    with pytest.raises(ImportError_, match="its own account and days"):
        svc.update(imp.id, period=(date(2025, 1, 1), date(2025, 1, 31)))
    with pytest.raises(ImportError_, match="different institution"):
        svc.stage(batch(account.id, row("2025-01-10"), institution="spark"), added=True)
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    with pytest.raises(ImportError_, match="not found"):
        ImportService(session, settings, other.id).stage(
            batch(account.id, row("2025-01-10")), added=True
        )


def test_the_token_changes_with_what_a_row_becomes(svc: ImportService) -> None:
    typed = svc.stage(
        manual(["10/12/2024,buy,2222222,ETF,1,15,ILS,,,,"], covers="01/12/2024,31/12/2024")
    )
    account = svc.create_account(typed.id, "Otsar")
    svc.commit(typed.id)
    imp = svc.stage(batch(account.id, row("2024-12-20")), added=True)
    seen = svc.preview(imp.id)
    assert seen.still_as_seen(seen.token)
    report = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
    svc.update(report.id, account_id=account.id, period=(date(2024, 12, 15), date(2025, 12, 31)))
    svc.commit(report.id)
    assert not svc.preview(imp.id).still_as_seen(seen.token)  # a correction now


def test_a_report_over_added_history_replaces_it(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    typed = svc.stage(
        manual(["10/12/2024,buy,2222222,ETF,1,15,ILS,,,,"], covers="01/12/2024,31/12/2024")
    )
    account = svc.create_account(typed.id, "Otsar")
    svc.commit(typed.id)
    add(
        svc,
        batch(
            account.id, row("2024-11-10"), row("2025-01-20"), covers=["2024-11-01", "2025-01-31"]
        ),
    )
    report = svc.stage(ReportFile("o.xls", ms.otsar_transactions_xls()))
    preview = svc.preview(report.id)
    assert preview.diff is not None
    taken = [*preview.diff.removed, *(old for old, _ in preview.diff.changed)]
    assert [k.item.value_date for k in taken] == [date(2025, 1, 20)]
    # It says nothing of a manual file, which there is nothing to do about.
    assert {"manual_history_runs_past", "added_history_runs_past"} & {
        w.code for w in preview.warnings
    } == {"added_history_runs_past"}
    svc.commit(report.id)
    assert len(added(session)) == 1
    before = stored(session)
    rebuilt(session, settings)
    assert stored(session) == before


@pytest.mark.parametrize("seed", range(12))
def test_adding_never_removes(
    seed: int, svc: ImportService, session: Session, settings: Settings
) -> None:
    """Batches, history files and corrections in any order, with rebuilds: every added row stays as
    it was saved, beside whatever else is there, unless an official report took its days."""
    r = random.Random(seed)
    account = official_otsar(svc)  # 2025
    start = date(2025, 1, 1)
    expected: dict[str, str] = {}

    def day(before: bool) -> date:
        return date(2024, r.randrange(7, 13), r.randrange(1, 29)) if before else date(
            2025, r.randrange(1, 4), r.randrange(1, 29))  # fmt: skip

    # A few equal figures, so that rows look like each other and like the files' rows.
    def units() -> int:
        return r.randrange(1, 4)

    def typed(before: bool) -> str:
        return f"{day(before):%d/%m/%Y},buy,2222222,ETF,{units()},15,ILS,,,,"

    for step in range(14):
        others = stored(session)
        what = r.choice(["batch", "batch", "history", "corrections", "report", "rebuild"])
        if what == "batch":
            before = r.random() < 0.5
            rows = [
                row(day(before).isoformat(), quantity=str(units()), note=f"step {step}")
                for _ in range(r.randrange(1, 4))
            ]
            top = {"covers": ["2024-07-01", "2024-12-31"]} if before else {}
            out = (1,) if len(rows) > 1 and r.random() < 0.3 else ()
            imp = svc.stage(batch(account.id, *rows, **top), added=True)
            d = svc.preview(imp.id).diff
            assert d is not None
            assert not (d.removed or d.changed or d.refreshed or d.unchanged)
            svc.discard(imp.id)
            add(svc, batch(account.id, *rows, **top), left_out=out)
            assert others <= stored(session)  # nothing stored was touched
            kind = "manual: buy" if before else "correction: buy"
            new = {k: v for k, v in added(session).items() if k not in expected}
            assert list(new.values()) == [kind] * (len(rows) - len(out))
            expected |= new
        elif what in ("history", "corrections"):
            before = what == "history"
            lines = [typed(before) for _ in range(r.randrange(1, 4))]
            file = manual(lines, covers="01/07/2024,31/12/2024") if before else correction(lines)
            try:
                imp = svc.stage(file)
            except AlreadyImportedError:
                continue
            keep_all(svc, imp)
            svc.commit(imp.id)
        elif what == "report":  # one of days already reported: it replaces no correction
            txs = ms.OTSAR_TXS[: len(ms.OTSAR_TXS) - r.randrange(3)]
            try:
                imp = svc.stage(ReportFile(f"o{step}.xls", ms.otsar_transactions_xls(txs)))
            except AlreadyImportedError:
                continue
            svc.update(imp.id, account_id=account.id, period=(start, date(2025, 12, 31)))
            svc.commit(imp.id)
        else:
            rebuilt(session, settings)
            assert stored(session) == others
        assert added(session) == expected
    rebuilt(session, settings)
    assert added(session) == expected


def test_a_propertys_added_rows_count_beside_its_files(
    svc: ImportService, session: Session, settings: Settings
) -> None:
    from tik.db.enums import AccountKind, CashModel

    home = Account(
        portfolio_id=svc.portfolio_id, institution=Institution.MANUAL, display_name="Flat",
        account_kind=AccountKind.PROPERTY, cash_model=CashModel.INSIDE, base_currency="ILS",
    )  # fmt: skip
    session.add(home)
    session.flush()
    paid = row("2026-02-01", action="withdrawal", currency="ILS", amount="500")
    imp = svc.stage(batch(home.id, paid, institution="manual"), added=True)  # no `covers` needed
    preview = svc.preview(imp.id)
    assert preview.blockers == []
    assert [w.code for w in preview.warnings] == ["property_cash_negative"]
    svc.commit(imp.id)
    assert list(added(session).values()) == ["manual: withdrawal"]
    # A mortgage's statement of the year holds only the loan's payments, so a bill still fits.
    session.add(
        Import(
            portfolio_id=svc.portfolio_id, account_id=home.id, institution=Institution.OTSAR,
            report_kind=ReportKind.TRANSACTIONS, file_name="loan.pdf", file_sha256="1" * 64,
            raw_path="", parser_version=f"{MORTGAGE_PREFIX}1", status=ImportStatus.COMMITTED,
            period_from=date(2026, 1, 1), period_to=date(2026, 12, 31),
            imported_at=datetime.now(UTC),
        )
    )  # fmt: skip
    bill = row("2026-03-01", action="insurance", through="owner", currency="ILS", amount="900")
    assert codes(svc, batch(home.id, bill, institution="manual")) == {}
    session.execute(delete(Import).where(Import.file_name == "loan.pdf"))
    dollars = row("2026-02-01", action="rent", through="owner", currency="USD", amount="1")
    assert codes(svc, batch(home.id, dollars, institution="manual")) == {"property_currency": "1"}
    before = stored(session)
    rebuilt(session, settings)
    assert stored(session) == before
