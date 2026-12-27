"""A stored refresh after two securities it names are merged, and the jobs list's queries
(old#414)."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session

from tests.analytics.helpers import Book
from tests.api.test_routes import database
from tik.api.main import create_app
from tik.api.routes.marketdata import job_out
from tik.db.enums import JobKind, JobStatus, PriceUnit, SecurityKind
from tik.db.models import HoldingsSnapshot, Import, Job, Security
from tik.ingest.merge_securities import merge_security
from tik.marketdata.refresh import separate_note
from tik.notes import Note

from .test_merge_fees import pair

DAY = date(2025, 6, 10)


def line(security_id: int | None, note: Note, portfolio_id: int | None = None) -> dict[str, Any]:
    found = {"security_id": security_id, "level": "info", "code": note.code,
             "params": note.params, "text": str(note)}  # fmt: skip
    return found if portfolio_id is None else {**found, "portfolio_id": portfolio_id}


def stored(
    session: Session,
    results: list[dict[str, Any]],
    scoped: list[dict[str, Any]] | None = None,
    for_others: list[dict[str, Any]] | None = None,
) -> Job:
    """A refresh as `run_refresh` stores it (`for_others`: lines in `results` only)."""
    job = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.SUCCEEDED,
              created_at=datetime.now(UTC),
              result_json={"general": [], "results": results + (for_others or []),
                           "scoped": scoped or [],
                           "securities": [[r["security_id"], r["text"]] for r in results
                                          if r["security_id"] is not None]})  # fmt: skip
    session.add(job)
    session.flush()
    return job


def new_prices(count: int, ticker: str, provider: str = "yahoo") -> Note:
    return Note("prices_new", f"{count} new price(s) from {ticker}", count=count, provider=provider)


def test_a_merged_securitys_row_stays(session: Session) -> None:
    survivor, duplicate = pair(session)
    new, old = survivor.id, duplicate.id
    differs = Note("price_differs", "differs")
    job = stored(session, [line(None, Note("cpi_new", "CPI")), line(old, new_prices(3, "F2"))],
                 [line(old, differs, 1), line(old, differs, 2)])  # fmt: skip
    untouched = stored(session, [line(999, new_prices(1, "X"))])
    before = copy.deepcopy(untouched.result_json)
    merge_security(session, duplicate, survivor)
    session.expire_all()  # as stored
    out = job_out(session, job, {new}, 1)
    assert [(r.security_id, r.security_name, r.code) for r in out.results] == [
        (new, "Fund 1", "price_differs"), (None, None, "cpi_new"), (new, "Fund 1", "prices_new")
    ]  # fmt: skip
    assert out.lines == ["Fund 1 (F1): 3 new price(s) from F2", "Fund 1 (F1): differs"]
    assert [s["portfolio_id"] for s in (job.result_json or {})["scoped"]] == [1, 2]
    assert str(old) not in {str(i) for i, _ in (job.result_json or {})["securities"]}
    assert untouched.result_json == before


@pytest.mark.parametrize("survivor_first", [True, False])
def test_both_had_the_same_kind_of_line(session: Session, survivor_first: bool) -> None:
    """The survivor's is kept, in the results and the lines; what only the duplicate had moves."""
    survivor, duplicate = pair(session)
    new, old = survivor.id, duplicate.id
    differs = Note("price_differs", "differs")
    results = [line(new, new_prices(3, "F1")), line(old, new_prices(5, "F2")),
               line(old, new_prices(7, "F2F", "funder")),
               line(old, Note("split", "a split"))]  # fmt: skip
    scoped = [line(new, differs, 1), line(old, differs, 1), line(old, differs, 2)]
    if not survivor_first:
        results.reverse()
        scoped.reverse()
    job = stored(session, results, scoped)
    merge_security(session, duplicate, survivor)
    for portfolio_id in (1, 2):
        out = job_out(session, job, {new}, portfolio_id)
        assert sorted((r.code, r.text) for r in out.results) == [
            ("price_differs", "differs"),
            ("prices_new", "3 new price(s) from F1"),
            ("prices_new", "7 new price(s) from F2F"),
            ("split", "a split"),
        ]
        assert sorted(out.lines) == sorted(f"Fund 1 (F1): {r.text}" for r in out.results)


def failed(text: str, reason: str) -> Note:
    return Note("prices_failed", text, provider="yahoo", reason=reason)


@pytest.mark.parametrize("rejected_is_duplicate", [True, False])
@pytest.mark.parametrize("outcome", [new_prices(3, "OK"), failed("OK failed (timeout)", "timeout")])
def test_a_failure_from_one_portfolios_rows_stays_theirs(
    session: Session, rejected_is_duplicate: bool, outcome: Note
) -> None:
    """Portfolio 1's reports rejected one security's prices; portfolio 2 holds the other, which
    had an outcome of its own. After the merge 2 sees that outcome only, and 1 its own reason."""
    survivor, duplicate = pair(session)
    new = survivor.id
    rejected, fine = (duplicate.id, new) if rejected_is_duplicate else (new, duplicate.id)
    own = failed("BAD failed (own figures)", "mismatch")
    others = failed("BAD failed (its prices don't match the reports)", "mismatch")
    job = stored(session, [line(fine, outcome)], [line(rejected, own, 1)], [line(rejected, others)])
    merge_security(session, duplicate, survivor)
    theirs = job_out(session, job, {new}, 2)
    assert [(r.security_id, r.text) for r in theirs.results] == [(new, str(outcome))]
    assert theirs.lines == [f"Fund 1 (F1): {outcome}"]
    mine = job_out(session, job, {new}, 1)
    assert [r.text for r in mine.results if r.code == "prices_failed"] == [str(own)]


@pytest.mark.parametrize("rejected_is_duplicate", [True, False])
def test_a_rejection_isnt_told_to_the_holders_of_the_one_with_new_prices(
    session: Session, rejected_is_duplicate: bool
) -> None:
    """Portfolio 1's reports rejected one security's prices; 2 holds the other, with new prices;
    3 imported it later. Only 1 is told of the rejection."""
    survivor, duplicate = pair(session)
    new = survivor.id
    rejected, fine = (duplicate.id, new) if rejected_is_duplicate else (new, duplicate.id)
    others = failed("BAD failed (its prices don't match the reports)", "mismatch")
    uncounted = Note("prices_new", "new price(s) from OK", provider="yahoo")
    job = stored(session, [], [line(rejected, failed("BAD (own figures)", "mismatch"), 1),
                               line(fine, new_prices(3, "OK"), 2)],
                 [line(rejected, others), line(fine, uncounted)])  # fmt: skip
    merge_security(session, duplicate, survivor)
    outs = {p: job_out(session, job, {new}, p) for p in (1, 2, 3)}
    assert [r.text for r in outs[2].results] == ["3 new price(s) from OK"]
    assert [r.text for r in outs[3].results] == [str(uncounted)]
    assert [r.text for r in outs[1].results if r.code == "prices_failed"] == ["BAD (own figures)"]
    assert not any("BAD" in x for p in (2, 3) for x in outs[p].lines)


def test_a_first_fetchs_own_counts_move_with_the_security(session: Session) -> None:
    """The whole range of one security was fetched (each holder has its own count, the shared line
    none), while the other's fetch failed: a source answered, whichever line stays."""
    survivor, duplicate = pair(session)
    new, old = survivor.id, duplicate.id
    timeout = failed("F1 failed (timeout)", "timeout")
    others = Note("prices_new", "new price(s) from F2", provider="yahoo")
    job = stored(session, [line(new, timeout)], [line(old, new_prices(7, "F2"), 1)],
                 [line(old, others)])  # fmt: skip
    job.status = JobStatus.FAILED
    merge_security(session, duplicate, survivor)
    mine, theirs = (job_out(session, job, {new}, p) for p in (1, 2))
    assert [(r.code, r.params.get("count")) for r in mine.results] == [
        ("prices_new", 7), ("prices_failed", None)
    ]  # fmt: skip
    assert [r.code for r in theirs.results] == ["prices_failed"]
    assert mine.error_code == theirs.error_code == "refresh_partial"


def test_a_line_for_later_holders_stays_when_nothing_else_is_known(session: Session) -> None:
    """Both were rejected by their holders' rows, and each had another line (a fee's failure)."""
    survivor, duplicate = pair(session)
    new, old = survivor.id, duplicate.id
    others = failed("failed (its prices don't match the reports)", "mismatch")
    ter = Note("ter_failed", "fee failed", reason="timeout")
    job = stored(session, [line(new, ter), line(old, ter)],
                 [line(new, others, 1), line(old, others, 2)],
                 [line(new, others), line(old, others)])  # fmt: skip
    merge_security(session, duplicate, survivor)
    for portfolio_id in (1, 2, 3):  # 3 imported it later
        out = job_out(session, job, {new}, portfolio_id)
        assert sorted(r.code for r in out.results) == ["prices_failed", "ter_failed"]
        assert len(out.lines) == 2


def test_splits_of_different_days_both_stay(session: Session) -> None:
    survivor, duplicate = pair(session)
    new, old = survivor.id, duplicate.id
    notes = [Note("split_changed", f"split {d}", date=date(2025, 6, d)) for d in (1, 2)]
    job = stored(session, [line(new, notes[0]), line(old, notes[0]), line(old, notes[1])])
    merge_security(session, duplicate, survivor)
    out = job_out(session, job, {new}, 1)
    assert [r.params["date"] for r in out.results] == ["2025-06-01", "2025-06-02"]


def test_funds_priced_separately_say_it_once(session: Session) -> None:
    """One had prices at the refresh and the other none: two codes, one thing to say."""
    survivor, duplicate = pair(session)
    new = survivor.id
    job = stored(session, [line(duplicate.id, separate_note(DAY)), line(new, separate_note(None))])
    merge_security(session, duplicate, survivor)
    out = job_out(session, job, {new}, 1)
    assert [r.security_id for r in out.results] == [new]
    assert len(out.lines) == 1


def test_a_refresh_stored_before_the_results(session: Session) -> None:
    survivor, duplicate = pair(session)
    new, old = survivor.id, duplicate.id
    job = Job(kind=JobKind.MARKETDATA_REFRESH, status=JobStatus.SUCCEEDED,
              created_at=datetime.now(UTC),
              result_json={"securities": [[old, "no ticker"], [new, "no ticker"],
                                          [old, "x"]]})  # fmt: skip
    session.add(job)
    merge_security(session, duplicate, survivor)
    assert job.result_json == {"securities": [[new, "no ticker"], [new, "x"]]}


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c


def test_the_jobs_list_loads_the_securities_once(client: TestClient) -> None:
    """The queries don't grow with the jobs or their lines (it was two per fund and job)."""
    db = database(client)
    with db.sessions() as session:
        book = Book(session)
        import_id = session.query(Import.id).filter(Import.account_id == book.account.id).scalar()
        funds = [Security(name=f"Fund {i}", tase_number=f"510{i:04}", currency="ILS",
                          price_unit=PriceUnit.AGOROT, kind=SecurityKind.MUTUAL_FUND)
                 for i in range(30)]  # fmt: skip
        session.add_all(funds)
        session.flush()
        for f in funds:
            session.add(HoldingsSnapshot(account_id=book.account.id, import_id=import_id,
                                         security_id=f.id, as_of=DAY, quantity=D(1)))  # fmt: skip
        for _ in range(20):
            stored(session, [line(f.id, separate_note(DAY)) for f in funds],
                   [line(f.id, Note("price_differs", "differs"), book.portfolio.id)
                    for f in funds])  # fmt: skip
        session.commit()
    statements: list[str] = []

    def count(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        statements.append(statement)

    event.listen(db.engine, "before_cursor_execute", count)
    try:
        jobs = client.get("/api/marketdata/jobs").json()
    finally:
        event.remove(db.engine, "before_cursor_execute", count)
    assert [len(j["results"]) for j in jobs] == [60] * 20
    assert len(statements) <= 12, len(statements)
