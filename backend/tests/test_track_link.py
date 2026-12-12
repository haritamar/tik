"""Linking a pension account to its investment track (reconcile/track_link.py): the matching of a
report's wording, the question and when it is asked again, the answer and its errors; the parsers'
track names and the backfill of imports made before them. Tracks and names are invented."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date

import pytest
from sqlalchemy.orm import Session

from tik.config import Settings, get_settings
from tik.db.enums import AccountKind, CashModel, Institution, TrackDataset
from tik.db.migrate import backfill_track_names, migrate
from tik.db.models import Account, Import, PensionTrack, Portfolio
from tik.db.session import open_database
from tik.importers.base import ReportFile
from tik.importers.clal import ClalYearly
from tik.importers.detect import detect
from tik.importers.phoenix import TRACK_MARKER, PhoenixYearly, track_name
from tik.ingest.raw_store import LocalRawStore
from tik.ingest.staging import ImportService
from tik.reconcile.track_link import (
    TrackLinkError,
    answer_track,
    best_track,
    candidates,
    fund_type,
    latest_yearly,
    track_links,
    track_words,
    undo_track_answer,
)

from .synthetic import make_synthetic as ms
from .test_track_estimate import add_track, pension_account, report

T0 = date(2026, 6, 1)
PHX = 'הפניקס פנסיה וגמל בע"מ'
CLAL = 'כלל פנסיה וגמל בע"מ'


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
    p = Portfolio(name="Test Portfolio")
    session.add(p)
    session.flush()
    return p


# --- the words and the best match ---------------------------------------------------------------


def test_a_tracks_shown_name_has_its_ampersand_back_and_keeps_the_stored_one() -> None:
    track = PensionTrack(track_id=1, dataset=TrackDataset.PENSIA, name="עוקב מדד S1;P500")
    assert track.label == "עוקב מדד S&P500" and track.name == "עוקב מדד S1;P500"
    track.name = "לבני 51; ומטה"  # a number before a semicolon is not an ampersand
    assert track.label == "לבני 51; ומטה"
    track.name = None
    assert track.label is None


def test_words_read_the_datasets_spelling_and_drop_what_every_track_has() -> None:
    assert track_words("S1;P 500 \u2013 מסלול מנייתי") == {"s&p", "500", "מנייתי"}
    assert track_words('הפניקס פנסיה מקיפה - מסלול לבני 50 ומטה בע"מ', "הפניקס") == {
        "לבני",
        "50",
        "ומטה",
    }
    assert track_words("") == set()


TRACKS = [
    (1, "מסלול כללי"),
    (2, "מסלול מנייתי"),
    (3, 'מסלול מניות חו"ל S1;P 500'),
    (4, None),
]


def test_best_track_is_the_unique_one_with_most_words_in_common() -> None:
    assert best_track("מסלול מנייתי - לדוגמה", TRACKS) == 2
    assert best_track('S&P 500 מניות חו"ל', TRACKS) == 3
    assert best_track("מסלול לבני 50", TRACKS) is None  # nothing in common
    assert best_track(None, TRACKS) is None and best_track("כללי", []) is None


def test_a_tie_on_the_overlap_is_broken_by_the_words_the_report_lacks() -> None:
    both = [(1, "כללי"), (2, "כללי מנייתי")]
    assert best_track("כללי", both) == 1  # equal overlap; the other has a word more
    assert best_track("מסלול כללי", [(1, "כללי א"), (2, "כללי ב")]) is None  # a true tie


# --- candidates and the question ---------------------------------------------------------------


def seed_tracks(session: Session) -> None:
    add_track(session, {"2026-01": "1.0", "2026-02": "0.5"}, 11, PHX, "מסלול כללי")
    add_track(session, {"2026-01": "2.0"}, 12, PHX, "מסלול מנייתי")
    add_track(session, {"2026-01": "0.1"}, 13, CLAL, "מסלול כללי")  # another company
    other = PensionTrack(
        track_id=14, dataset=TrackDataset.PENSIA, name="מסלול כללי משלימה",
        classification="קרנות כלליות", managing_corporation=PHX,
    )  # fmt: skip
    gemel = PensionTrack(
        track_id=15, dataset=TrackDataset.GEMEL, name="מסלול כללי",
        classification="קרנות חדשות", managing_corporation=PHX,
    )  # fmt: skip
    session.add_all([other, gemel])
    session.flush()


def account(session: Session, portfolio: Portfolio, track: str | None = "מסלול מנייתי") -> Account:
    a = pension_account(session, portfolio)
    report(
        session, a, date(2025, 1, 1), date(2025, 12, 31), "100000.00",
        parser="phoenix-yearly-1", track_name=track,
    )  # fmt: skip
    return a


def test_candidates_are_the_companys_tracks_of_the_funds_type(
    session: Session, portfolio: Portfolio
) -> None:
    seed_tracks(session)
    a = account(session, portfolio)
    assert fund_type(session, a) == "comprehensive"
    assert [(c.track_id, c.name) for c in candidates(session, a)] == [
        (11, "מסלול כללי"),
        (12, "מסלול מנייתי"),
    ]  # not Clal's, not the supplementary or the gemel track
    assert [c.last_month for c in candidates(session, a)] == [date(2026, 2, 1), date(2026, 1, 1)]
    assert [c.track_id for c in candidates(session, a, "supplementary")] == [14]


def test_the_question_suggests_the_best_match_and_lists_it_first(
    session: Session, portfolio: Portfolio
) -> None:
    seed_tracks(session)
    a = account(session, portfolio)
    (link,) = track_links(session, portfolio.id)
    assert (link.account_id, link.fund_type, link.report_name, link.report_year) == (
        a.id, "comprehensive", "מסלול מנייתי", 2025,
    )  # fmt: skip
    assert (link.suggested_id, link.linked_id, link.answered, link.open) == (12, None, False, True)
    assert [c.track_id for c in link.candidates] == [12, 11]  # the suggested first


def test_no_question_without_candidates_or_with_an_empty_fund(
    session: Session, portfolio: Portfolio
) -> None:
    account(session, portfolio)
    assert track_links(session, portfolio.id) == []  # no tracks stored
    seed_tracks(session)
    assert len(track_links(session, portfolio.id)) == 1
    empty = pension_account(session, portfolio, "Empty")
    report(session, empty, date(2025, 1, 1), date(2025, 12, 31), "0.00")
    assert len(track_links(session, portfolio.id)) == 1  # nor for a fund closing at zero
    rounded = pension_account(session, portfolio, "Rounded")
    report(session, rounded, date(2025, 1, 1), date(2025, 12, 31), "1", rounded=True)
    assert len(track_links(session, portfolio.id)) == 1  # a shekel of rounding is zero too


def test_a_report_without_a_name_asks_without_a_suggestion(
    session: Session, portfolio: Portfolio
) -> None:
    seed_tracks(session)
    account(session, portfolio, None)
    (link,) = track_links(session, portfolio.id)
    assert link.suggested_id is None and link.report_name is None and link.open


# --- the answer ---------------------------------------------------------------------------------


def test_answering_records_the_link_and_closes_the_question(
    session: Session, portfolio: Portfolio, settings: Settings
) -> None:
    seed_tracks(session)
    a = account(session, portfolio)
    answer_track(session, settings, portfolio.id, a.id, 12)
    assert (a.pension_track_id, a.pension_track_basis) == (12, "מנייתי")
    assert a.pension_track_answered_at is not None
    (link,) = track_links(session, portfolio.id)
    assert (link.linked_id, link.answered, link.open) == (12, True, False)
    assert link.estimate is not None and link.estimate.track_id == 12
    undo_track_answer(session, settings, portfolio.id, a.id)
    assert (a.pension_track_id, a.pension_track_answered_at, a.pension_track_basis) == (
        None, None, None,
    )  # fmt: skip
    assert track_links(session, portfolio.id)[0].open


def test_the_errors_have_codes(session: Session, portfolio: Portfolio, settings: Settings) -> None:
    seed_tracks(session)
    a = account(session, portfolio)
    for track, code in (
        (13, "track_not_candidate"),
        (14, "track_not_candidate"),
        (999, "track_not_candidate"),
    ):
        with pytest.raises(TrackLinkError) as e:
            answer_track(session, settings, portfolio.id, a.id, track)
        assert e.value.code == code
    add_track(session, {}, 16, PHX, "מסלול ריק")  # a candidate with no returns stored
    with pytest.raises(TrackLinkError) as e:
        answer_track(session, settings, portfolio.id, a.id, 16)
    assert e.value.code == "no_track_data"
    with pytest.raises(TrackLinkError) as e:
        undo_track_answer(session, settings, portfolio.id, a.id)
    assert e.value.code == "not_answered"
    bank = Account(
        portfolio_id=portfolio.id, institution=Institution.OTSAR, display_name="Bank",
        account_kind=AccountKind.BANK_SECURITIES, cash_model=CashModel.OUTSIDE,
        base_currency="ILS",
    )  # fmt: skip
    session.add(bank)
    session.flush()
    with pytest.raises(TrackLinkError) as e:
        answer_track(session, settings, portfolio.id, bank.id, 11)
    assert e.value.code == "not_a_pension"
    with pytest.raises(ValueError, match="not found"):
        answer_track(session, settings, portfolio.id + 1, a.id, 11)
    with pytest.raises(ValueError, match="not found"):
        undo_track_answer(session, settings, portfolio.id, 9999)
    assert a.pension_track_answered_at is None  # nothing was recorded


# --- asking again -------------------------------------------------------------------------------


def newer_report(session: Session, a: Account, name: str | None) -> None:
    report(
        session, a, date(2026, 1, 1), date(2026, 12, 31), "110000.00", opening="100000.00",
        parser="phoenix-yearly-1", track_name=name,
    )  # fmt: skip


def test_a_newer_report_naming_another_track_asks_again_and_keeps_the_link(
    session: Session, portfolio: Portfolio, settings: Settings
) -> None:
    seed_tracks(session)
    a = account(session, portfolio)
    answer_track(session, settings, portfolio.id, a.id, 12)
    newer_report(session, a, "מסלול מנייתי - לדוגמה")  # the same words: nothing to ask
    (same,) = track_links(session, portfolio.id)
    assert not same.open and same.report_year == 2026
    newer_report(session, a, "מסלול כללי")  # another track's words
    (again,) = track_links(session, portfolio.id)
    assert again.open and again.suggested_id == 11 and again.linked_id == 12  # the old link holds
    assert a.pension_track_id == 12
    answer_track(session, settings, portfolio.id, a.id, 11)
    assert not track_links(session, portfolio.id)[0].open


def test_none_of_these_asks_again_only_on_a_newer_best_match(
    session: Session, portfolio: Portfolio, settings: Settings
) -> None:
    seed_tracks(session)
    a = account(session, portfolio, "משהו אחר לגמרי")
    answer_track(session, settings, portfolio.id, a.id, None)
    (link,) = track_links(session, portfolio.id)
    assert link.answered and link.linked_id is None and not link.open
    assert a.pension_track_answered_at is not None
    newer_report(session, a, "עוד שם בלי מקבילה")  # another name, still no match
    assert not track_links(session, portfolio.id)[0].open
    newer_report(session, a, "מסלול כללי")  # now it matches a track
    assert track_links(session, portfolio.id)[0].open


def test_the_latest_yearly_report_is_the_one_that_counts(
    session: Session, portfolio: Portfolio
) -> None:
    seed_tracks(session)
    a = account(session, portfolio)
    quarterly = report(
        session, a, date(2026, 1, 1), date(2026, 3, 31), "101000.00", opening="100000.00",
        parser="phoenix-quarterly-1",
    )  # fmt: skip
    yearly = latest_yearly(session, a)
    assert (
        yearly is not None and yearly.id != quarterly.id and yearly.period_to == date(2025, 12, 31)
    )
    assert latest_yearly(session, pension_account(session, portfolio, "None")) is None


# --- the parsers' track names and the backfill -----------------------------------------------


def test_the_marker_line_gives_the_name_with_or_without_a_continuation() -> None:
    marker = TRACK_MARKER
    assert track_name([f"{marker}מסלול כללי", "הפקדות 12/2024"]) == "מסלול כללי"
    assert track_name([f"{marker}: מסלול כללי  ", "המשך השם"]) == "מסלול כללי המשך השם"
    assert track_name([f"{marker}מסלול כללי", "יש 1 ספרה"]) == "מסלול כללי"
    assert track_name([f"{marker}מסלול כללי", "כותרת: ערך"]) == "מסלול כללי"
    assert track_name([f"{marker}מסלול כללי", "ב. כותרת ממוספרת"]) == "מסלול כללי"
    assert track_name([f"שם הקרן {marker} מסלול כללי"]) == "מסלול כללי"  # the value after
    assert track_name([f"מסלול כללי {marker}"]) == "מסלול כללי"  # or before
    assert track_name([marker]) is None and track_name(["אין כאן שום דבר"]) is None
    assert track_name(["x"] * 90 + [f"{marker}מסלול"]) is None  # only in the first lines


def parse_yearly(data: bytes) -> str | None:
    file = ReportFile("y.pdf", data)
    return detect(file).parse(file).track_name


def test_the_yearly_parsers_name_the_track() -> None:
    assert parse_yearly(ms.phoenix_yearly_pdf()) == ms.PHX_TRACK
    assert parse_yearly(ms.phoenix_yearly_pdf(track=None)) is None
    assert (
        parse_yearly(ms.phoenix_yearly_pdf(track_more="ממשיך כאן")) == f"{ms.PHX_TRACK} ממשיך כאן"
    )
    assert parse_yearly(ms.clal_yearly_pdf()) == ms.CLAL_TRACK
    assert parse_yearly(ms.clal_yearly_pdf(track=None)) is None
    assert isinstance(detect(ReportFile("y.pdf", ms.phoenix_yearly_pdf())), PhoenixYearly)
    assert isinstance(detect(ReportFile("y.pdf", ms.clal_yearly_pdf())), ClalYearly)
    # the other reports name none
    for data in (ms.phoenix_quarterly_pdf(), ms.phoenix_current_pdf(), ms.clal_quarterly_pdf()):
        assert parse_yearly(data) is None


def test_staging_keeps_the_name_in_the_summary(
    session: Session, portfolio: Portfolio, settings: Settings
) -> None:
    svc = ImportService(session, settings, portfolio.id, today=T0)
    imp = svc.stage(ReportFile("y.pdf", ms.phoenix_yearly_pdf()))
    assert (imp.summary_json or {})["track_name"] == ms.PHX_TRACK
    other = svc.stage(ReportFile("q.pdf", ms.phoenix_quarterly_pdf()))
    assert "track_name" not in (other.summary_json or {})


def test_the_backfill_fills_what_lacks_the_key_and_is_idempotent(
    session: Session, portfolio: Portfolio, settings: Settings
) -> None:
    svc = ImportService(session, settings, portfolio.id, today=T0)
    file = ReportFile("y.pdf", ms.phoenix_yearly_pdf())
    imp = svc.stage(file)
    svc.create_account(imp.id, ms.PHX_FUND)
    svc.commit(imp.id)
    missing = svc.stage(ReportFile("n.pdf", ms.phoenix_yearly_pdf(track=None, year=2023)))
    svc.update(missing.id, account_id=imp.account_id)
    svc.commit(missing.id)
    unreadable = Import(
        portfolio_id=portfolio.id, account_id=imp.account_id, file_name="gone.pdf",
        file_sha256="9" * 64, raw_path="not-in-the-store.pdf", imported_at=imp.imported_at,
        parser_version="phoenix-yearly-1", status=imp.status, summary_json={},
    )  # fmt: skip
    broken = Import(
        portfolio_id=portfolio.id, account_id=imp.account_id, file_name="bad.pdf",
        file_sha256="8" * 64, raw_path=LocalRawStore(settings.raw_store).put(b"not a pdf", ".pdf"),
        imported_at=imp.imported_at, parser_version="clal-yearly-1", status=imp.status,
        summary_json={},
    )  # fmt: skip
    session.add_all([unreadable, broken])
    for done in (imp, missing):  # as imported before this change: no key
        done.summary_json = {
            k: v for k, v in (done.summary_json or {}).items() if k != "track_name"
        }
    session.flush()
    assert backfill_track_names(session, settings) == 2
    assert (imp.summary_json or {})["track_name"] == ms.PHX_TRACK
    assert (missing.summary_json or {})["track_name"] is None
    assert "track_name" not in (unreadable.summary_json or {})
    assert "track_name" not in (broken.summary_json or {})
    assert backfill_track_names(session, settings) == 0


def test_an_account_without_reports_or_a_fund_type_has_no_question(
    session: Session, portfolio: Portfolio
) -> None:
    seed_tracks(session)
    bare = pension_account(session, portfolio, "Bare")  # no report at all
    assert fund_type(session, bare) is None and candidates(session, bare) == []
    assert track_links(session, portfolio.id) == []
    nameless = pension_account(session, portfolio, "Nameless")
    imp = report(session, nameless, date(2025, 1, 1), date(2025, 12, 31), "1000.00")
    imp.summary_json = {**(imp.summary_json or {}), "account_name": "קרן ללא סוג"}
    session.flush()
    assert fund_type(session, nameless) is None
    assert track_links(session, portfolio.id) == []
