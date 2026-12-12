"""A linked pension balance looked through by its track's asset mix (invented mixes): the split by
class, the guaranteed part, the stock figure, which month is used, a mix that is not used, and the
Data suggestion to add the track files."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics import classification as cl
from tik.analytics import pension_mix
from tik.analytics.allocation import Allocation, Holding, classify_holdings, stock_figures
from tik.analytics.classification import Classifier, ManagerKind, Source
from tik.db.enums import AccountKind, AssetClass, Institution, Region, Style, TrackDataset
from tik.db.models import Account, PensionTrack, PensionTrackMix, Portfolio
from tik.marketdata.pension_tracks import parse_mix
from tik.reconcile.track_data import track_file_suggestions

from ..synthetic import make_synthetic as ms
from ..test_track_estimate import pension_account
from ..test_track_link import account as reported_account
from ..test_track_link import seed_tracks
from ..test_track_link import session as session
from ..test_track_link import settings as settings

__all__ = ["session", "settings"]

DAY = date(2024, 3, 15)
MAIN = {code: D(pct) for code, _, pct in ms.MIX_MAIN}
CLASSES = {  # the synthetic mix by class, in percent
    AssetClass.BONDS: D("55.75"), AssetClass.STOCKS: D("30.75"),
    AssetClass.CASH: D("6.5"), AssetClass.UNCLASSIFIED: D("7"),
}  # fmt: skip


@pytest.fixture
def portfolio(session: Session) -> Portfolio:
    p = Portfolio(name="Mine")
    session.add(p)
    session.flush()
    return p


def add_mix(
    session: Session, track_id: int, month: date, lines: pension_mix.Lines | None = None
) -> None:
    if session.get(PensionTrack, track_id) is None:
        session.add(PensionTrack(track_id=track_id, dataset=TrackDataset.PENSIA, name="Track"))
        session.flush()
    for code, pct in (lines or MAIN).items():
        amount = None if pct is None else pct * 1000
        session.add(PensionTrackMix(track_id=track_id, month=month, group_code=2, code=code,
                                    pct=pct, amount_k=amount))  # fmt: skip
    session.flush()


def add_exposure(session: Session, track_id: int, month: date, pct: D | None) -> None:
    session.add(PensionTrackMix(track_id=track_id, month=month, group_code=1000, code=4751,
                                pct=pct))  # fmt: skip
    session.add(PensionTrackMix(track_id=track_id, month=month, group_code=1000, code=4752,
                                pct=D(500)))  # fmt: skip
    session.flush()


def pension(
    session: Session, track_id: int | None, value: str = "100000", day: date = DAY
) -> cl.HoldingClass:
    held = Classifier(session).of(
        None, D(value), AccountKind.PENSION, day, Institution.PHOENIX, track_id
    )
    assert held is not None
    return held


# --- the mapping ---


def test_every_main_class_the_files_carry_is_mapped() -> None:
    """A code the Pensia-net reader accepts that the mapping lacks would be silently unclassified:
    fail here until it is added (the ten main classes of the synthetic file are the real ones)."""
    assert set(pension_mix.MAIN_CLASSES) == set(MAIN)
    parsed = parse_mix(ms.pensia_mix_xml())
    codes = {code for lines in parsed.mixes.values() for (g, code) in lines if g == 2}
    assert codes == set(pension_mix.MAIN_CLASSES)
    assert {c: k[0] for c, k in pension_mix.MAIN_CLASSES.items()} == {
        4701: AssetClass.BONDS, 4703: AssetClass.BONDS, 4704: AssetClass.BONDS,
        4712: AssetClass.BONDS, 4705: AssetClass.STOCKS, 4708: AssetClass.CASH,
        4706: AssetClass.CASH, 4707: AssetClass.BONDS, 4709: AssetClass.UNCLASSIFIED,
        4710: AssetClass.UNCLASSIFIED,
    }  # fmt: skip


def test_an_unknown_code_is_unclassified_not_guessed() -> None:
    lines: pension_mix.Lines = {4701: D(90), 9999: D(10)}
    mix = pension_mix.build(date(2024, 1, 1), lines)
    assert mix is not None
    assert mix.classes == {AssetClass.BONDS: D(90), AssetClass.UNCLASSIFIED: D(10)}


# --- the split ---


def test_a_linked_pension_is_split_by_its_tracks_classes(session: Session) -> None:
    add_mix(session, 1001, date(2023, 12, 1))
    h = pension(session, 1001)
    assert h.parts == {c: D(100000) * p / 100 for c, p in CLASSES.items()}
    assert h.parts == {AssetClass.BONDS: D(55750), AssetClass.STOCKS: D(30750),
                       AssetClass.CASH: D(6500), AssetClass.UNCLASSIFIED: D(7000)}  # fmt: skip
    assert sum(h.parts.values()) == h.value
    assert h.guaranteed_value == D(17000)  # the designated bonds, a part of the bonds
    assert h.guaranteed_value < h.parts[AssetClass.BONDS]
    assert (h.class_source, h.estimated, h.as_of) == (Source.LOOK_THROUGH, True, date(2023, 12, 1))
    assert (h.region, h.style) == (Region.UNCLASSIFIED, Style.UNCLASSIFIED)
    assert h.manager == cl.ManagerKey(ManagerKind.INSTITUTION, None, Institution.PHOENIX)
    assert h.balance and h.kind is None and not h.manual
    assert cl.concentration_key(h).key == "diversified"  # a pension stays diversified


def test_a_value_that_does_not_divide_evenly_still_adds_up(session: Session) -> None:
    add_mix(session, 1001, date(2023, 12, 1))
    h = pension(session, 1001, "33333.33")
    assert sum(h.parts.values()) == D("33333.33")
    assert h.parts[AssetClass.STOCKS] == D("33333.33") * D("30.75") / 100


def test_a_shortfall_goes_to_unclassified_and_an_excess_to_leverage(session: Session) -> None:
    short = {**MAIN, 4705: D("30.35")}  # adds up to 99.6
    add_mix(session, 1001, date(2023, 12, 1), short)
    h = pension(session, 1001)
    assert h.parts[AssetClass.UNCLASSIFIED] == D(7400)  # 7% and the missing 0.4%
    assert h.parts[AssetClass.STOCKS] == D(30350) and sum(h.parts.values()) == h.value
    over = {**MAIN, 4705: D("31.05")}  # adds up to 100.3
    add_mix(session, 1002, date(2023, 12, 1), over)
    h = pension(session, 1002)
    assert h.parts["leverage"] == D(-300) and sum(h.parts.values()) == h.value
    assert h.parts[AssetClass.UNCLASSIFIED] == D(7000)


def test_a_mix_not_adding_up_to_100_is_not_used(session: Session) -> None:
    add_mix(session, 1001, date(2023, 12, 1), {**MAIN, 4705: D("29.75")})  # 99.0
    h = pension(session, 1001)
    assert h.parts == {AssetClass.UNCLASSIFIED: D(100000)} and h.class_source is Source.NONE
    assert h.manager.institution is Institution.PHOENIX
    found = Allocation(DAY, "ILS", [Holding(1, None, "ILS", D(100000))])
    assert stock_figures(found, session, {1: AccountKind.PENSION}, tracks={1: 1001}) == [None]
    add_mix(session, 1002, date(2023, 12, 1), {4701: D(50), 4705: None})  # a line with no share
    assert pension(session, 1002).class_source is Source.NONE


def test_no_link_and_no_mix_stay_unclassified(session: Session) -> None:
    for track in (None, 777):  # not linked; linked to a track with no mix
        h = pension(session, track)
        assert h.parts == {AssetClass.UNCLASSIFIED: D(100000)}
        assert (h.class_source, h.estimated, h.as_of) == (Source.NONE, False, None)
        assert h.manager.institution is Institution.PHOENIX
        assert h.guaranteed_value == 0


def test_a_loan_in_a_linked_account_is_not_exposure(session: Session) -> None:
    add_mix(session, 1001, date(2023, 12, 1))
    assert Classifier(session).of(None, D(-5), AccountKind.PENSION, DAY, None, 1001) is None


def test_a_gemel_balance_linked_to_a_track_is_looked_through_too(session: Session) -> None:
    add_mix(session, 1001, date(2023, 12, 1))
    got = Classifier(session).of(None, D(1000), AccountKind.GEMEL, DAY, Institution.CLAL, 1001)
    assert got is not None and got.parts[AssetClass.STOCKS] == D("307.5")
    unlinked = Classifier(session).of(None, D(1000), AccountKind.GEMEL, DAY, Institution.CLAL)
    assert unlinked is not None and unlinked.parts == {AssetClass.UNCLASSIFIED: D(1000)}


# --- which month ---


def test_the_latest_month_on_or_before_the_day_else_the_earliest_after(session: Session) -> None:
    add_mix(session, 1001, date(2023, 12, 1))
    add_mix(session, 1001, date(2024, 6, 1), {**MAIN, 4705: D("40.75"), 4701: D("10.5")})
    add_mix(session, 1001, date(2024, 9, 1), {**MAIN, 4705: D("20.75"), 4701: D("30.5")})

    def month(day: date) -> date | None:
        return pension(session, 1001, day=day).as_of

    assert month(date(2024, 3, 15)) == date(2023, 12, 1)
    assert month(date(2024, 6, 1)) == date(2024, 6, 1)  # the month's first day counts
    assert month(date(2024, 8, 31)) == date(2024, 6, 1)
    assert month(date(2030, 1, 1)) == date(2024, 9, 1)
    assert month(date(2022, 1, 1)) == date(2023, 12, 1)  # before them all: the earliest after
    assert pension(session, 1001, day=date(2024, 7, 1)).parts[AssetClass.STOCKS] == D(40750)
    assert pension_mix.mix_on(session, 1001, date(2024, 7, 1)) is not None
    assert pension_mix.mix_on(session, 555, DAY) is None


def test_an_unusable_month_is_skipped_when_picking(session: Session) -> None:
    add_mix(session, 1001, date(2023, 12, 1))
    add_mix(session, 1001, date(2024, 2, 1), {**MAIN, 4705: D("10")})  # adds up to 79.25
    assert pension(session, 1001, day=date(2024, 3, 15)).as_of == date(2023, 12, 1)
    add_mix(session, 1002, date(2023, 6, 1), {**MAIN, 4705: D("10")})  # the only earlier: bad
    add_mix(session, 1002, date(2024, 5, 1))
    assert pension(session, 1002, day=date(2024, 3, 15)).as_of == date(2024, 5, 1)


# --- the stock share ---


def test_the_stock_figure_is_the_mixs_stocks_line_and_the_invariants_hold(
    session: Session,
) -> None:
    add_mix(session, 1001, date(2023, 12, 1))
    found = Allocation(DAY, "ILS", [
        Holding(1, None, "ILS", D(100000)),  # a linked pension
        Holding(2, None, "ILS", D(5000)),  # a pension with no link: unknown
        Holding(3, None, "ILS", D(2000)),  # cash at a broker: 0%
        Holding(1, None, "ILS", D(-100)),  # a loan
    ])  # fmt: skip
    kinds = {1: AccountKind.PENSION, 2: AccountKind.PENSION, 3: AccountKind.BROKERAGE}
    tracks = {1: 1001, 2: None, 3: None}
    classifier = Classifier(session)
    figures = stock_figures(found, session, kinds, classifier=classifier, tracks=tracks)
    assert [None if f is None else (f.pct, f.basis, f.estimated) for f in figures] == [
        (D("30.75"), "track_mix", True), None, (D(0), "kind", False), None,
    ]  # fmt: skip
    inst = {1: Institution.PHOENIX, 2: Institution.PHOENIX, 3: Institution.EXCELLENCE}
    classified = classify_holdings(
        found, session, kinds, inst, classifier=classifier, tracks=tracks
    )
    assert classified[3] is None
    for h, f, c in zip(found.holdings, figures, classified, strict=True):
        if c is None:
            continue
        assert sum(c.parts.values()) == c.value
        if f is not None:  # the stocks part is exactly value x stock figure
            assert c.parts.get(AssetClass.STOCKS, D(0)) == h.value * f.pct / 100
    held = [c for c in classified if c is not None]
    agg = cl.aggregate(held)
    assert agg.exposure == found.exposure
    for total in (agg.by_class, agg.by_region, agg.by_style, agg.by_manager):
        assert sum((x.value for x in total), D(0)) == found.exposure
    bonds = next(x for x in agg.by_class if x.key == "bonds")
    assert bonds.guaranteed_value == D(17000)


def test_a_linked_pension_without_a_usable_mix_has_no_stock_figure(session: Session) -> None:
    found = Allocation(DAY, "ILS", [Holding(1, None, "ILS", D(100))])
    assert stock_figures(found, session, {1: AccountKind.PENSION}, tracks={1: 1001}) == [None]
    assert stock_figures(found, session, {1: AccountKind.PENSION}) == [None]  # no tracks given


# --- Data's suggestion to add the track files ---


def codes(session: Session, portfolio: Portfolio) -> list[tuple[int, str]]:
    return [(s.account_id, s.note.code) for s in track_file_suggestions(session, portfolio.id, DAY)]


def link(session: Session, a: Account, track_id: int) -> None:
    a.pension_track_id = track_id
    a.pension_track_answered_at = datetime.now(UTC)
    session.flush()


def test_a_pension_with_no_track_data_gets_the_suggestion(
    session: Session, portfolio: Portfolio
) -> None:
    a = reported_account(session, portfolio)
    (found,) = track_file_suggestions(session, portfolio.id, DAY)
    assert found.account_id == a.id and found.note.code == "pension_no_track_data"
    assert found.note.params["account"] in found.note
    assert found.note.params["account"] == "Fund"  # its name: no institution code or dates


def test_with_tracks_to_choose_from_only_the_mix_is_missing(
    session: Session, portfolio: Portfolio
) -> None:
    a = reported_account(session, portfolio)
    seed_tracks(session)  # the company's tracks are there: Data asks which one
    assert codes(session, portfolio) == [(a.id, "pension_no_track_mix")]
    add_mix(session, 12, date(2023, 12, 1))  # the suggested track's
    assert codes(session, portfolio) == []  # the question is all that is left


def test_none_of_these_asks_for_a_newer_file(session: Session, portfolio: Portfolio) -> None:
    seed_tracks(session)
    a = reported_account(session, portfolio)
    a.pension_track_answered_at = datetime.now(UTC)  # answered, linked to none
    a.pension_track_basis = "מנייתי"  # the report's track at the time
    session.flush()
    assert codes(session, portfolio) == [(a.id, "pension_track_missing")]
    a.pension_track_basis = "אחר"  # a newer report names a track in the list: asked again
    session.flush()
    (found,) = track_file_suggestions(session, portfolio.id, DAY)
    assert (found.note.code, found.steps) == ("pension_no_track_mix", ["answer", "mix"])


def test_an_account_with_no_money_is_left_out(session: Session, portfolio: Portfolio) -> None:
    pension_account(session, portfolio)  # no report: nothing in it
    assert codes(session, portfolio) == []


def test_a_linked_track_without_a_mix_gets_the_suggestion_until_it_has_one(
    session: Session, portfolio: Portfolio
) -> None:
    seed_tracks(session)
    a = reported_account(session, portfolio)
    link(session, a, 12)
    assert codes(session, portfolio) == [(a.id, "pension_no_track_mix")]
    add_mix(session, 12, date(2023, 12, 1), {**MAIN, 4705: D("20")})  # not 100%: still no mix
    assert codes(session, portfolio) == [(a.id, "pension_no_track_mix")]
    add_mix(session, 12, date(2024, 1, 1))
    assert codes(session, portfolio) == []


def test_the_suggestion_is_for_pension_accounts_with_money_of_this_portfolio_only(
    session: Session, portfolio: Portfolio
) -> None:
    other = Portfolio(name="Other")
    session.add(other)
    session.flush()
    reported_account(session, other)
    assert codes(session, portfolio) == []  # another portfolio's account
    own = reported_account(session, portfolio)
    own.account_kind = AccountKind.GEMEL  # not a pension: no Pensia-net asset mix exists for it
    session.flush()
    assert codes(session, portfolio) == []
    own.account_kind = AccountKind.PENSION
    assert [a for a, _ in codes(session, portfolio)] == [own.id]
    assert [a for a, _ in codes(session, other)] != [own.id]  # the other portfolio's own


# --- the stock exposure (old#418) ---

MONTH = date(2024, 1, 1)
INDEX = {  # an index track: few stocks held, cash and short bonds as collateral
    4701: D(30), 4703: D(5), 4704: D(0), 4705: D(10), 4706: D(5), 4707: D(0),
    4708: D(40), 4709: D(0), 4710: D(2), 4712: D(8),
}  # fmt: skip


def built(lines: pension_mix.Lines) -> pension_mix.TrackMix:
    mix = pension_mix.build(MONTH, lines)
    assert mix is not None
    assert sum(mix.classes.values(), D(0)) + mix.leverage == 100
    assert mix.classes.get(AssetClass.STOCKS, D(0)) == mix.stocks  # one number everywhere
    return mix


def test_an_index_track_takes_its_extra_from_cash_first() -> None:
    mix = built({**INDEX, 4751: D(60)})  # 50 more than the 10 held: cash 40, then deposits 5, bonds
    assert mix.stocks == 60
    assert mix.classes == {
        AssetClass.STOCKS: D(60), AssetClass.BONDS: D(38), AssetClass.UNCLASSIFIED: D(2),
    }  # fmt: skip
    assert mix.leverage == 0 and mix.designated == 8


def test_mutual_funds_are_used_before_cash() -> None:
    lines = {**INDEX, 4709: D(7), 4708: D(33), 4751: D(30)}  # extra 20: funds 7, cash 13
    mix = built(lines)
    assert mix.stocks == 30
    assert mix.classes[AssetClass.CASH] == D(20 + 5)  # 33 - 13 = 20, deposits untouched at 5
    assert AssetClass.UNCLASSIFIED in mix.classes and mix.classes[AssetClass.UNCLASSIFIED] == 2


def test_a_comprehensive_fund_keeps_its_designated_bonds_and_corporate_bonds() -> None:
    lines = {
        4701: D(5), 4703: D(20), 4704: D(5), 4705: D(20), 4706: D(0), 4707: D(5),
        4708: D(3), 4709: D(0), 4710: D(2), 4712: D(40), 4751: D(35),
    }  # fmt: skip
    mix = built(lines)  # extra 15: cash 3, bonds 5, other 2, then 5 is leverage
    assert mix.stocks == 35 and mix.designated == 40
    assert mix.leverage == -5
    assert mix.classes == {AssetClass.STOCKS: D(35), AssetClass.BONDS: D(70)}


def test_an_extra_larger_than_every_source_is_leverage() -> None:
    mix = built({**INDEX, 4751: D(150)})  # exposure above 100
    assert mix.stocks == 150
    assert mix.leverage == -(150 - 10 - (40 + 5 + 30 + 2))  # -63
    assert mix.designated == 8
    assert mix.classes == {AssetClass.STOCKS: D(150), AssetClass.BONDS: D(13)}


def test_an_exposure_below_the_stocks_line_is_a_hedge_and_is_ignored() -> None:
    mix = built({**INDEX, 4751: D(4)})
    assert mix == built(INDEX)
    assert mix.stocks == 10


@pytest.mark.parametrize("exposure", [None, D(-3), D(0)])
def test_a_missing_blank_or_negative_exposure_keeps_the_stocks_line(exposure: D | None) -> None:
    assert built({**INDEX, 4751: exposure}) == built(INDEX)
    assert built(INDEX).stocks == 10


def test_a_negative_source_is_never_drawn_from() -> None:
    lines = {
        **INDEX,
        4708: D(-5),
        4701: D(75),
        4751: D(30),
    }  # cash -5 cancels the deposits' 5: the class has nothing to give, so bonds give all 20
    mix = built(lines)
    assert mix.stocks == 30
    assert AssetClass.CASH not in mix.classes
    assert mix.classes[AssetClass.BONDS] == D(55 + 5 + 8)


def test_a_class_is_never_drawn_below_zero() -> None:
    # Cash 10 beside deposits of -4: the cash class has 6 to give, then bonds 14.
    lines = {
        4701: D(70), 4703: D(4), 4705: D(10), 4706: D(-4), 4708: D(10), 4710: D(2), 4712: D(8),
        4751: D(30),
    }  # fmt: skip
    mix = built(lines)
    assert mix.classes == {
        AssetClass.STOCKS: D(30), AssetClass.BONDS: D(68), AssetClass.UNCLASSIFIED: D(2),
    }  # fmt: skip
    assert mix.leverage == 0


@pytest.mark.parametrize(
    ("other", "exposure", "unclassified", "leverage"),
    [("1.6", "97", "0", "-10"), ("2.4", "20", "2.4", "-0.4"), ("1.6", "20", "2.0", "0")],
)
def test_the_files_tolerance_with_an_extra(
    other: str, exposure: str, unclassified: str, leverage: str
) -> None:
    mix = built({**INDEX, 4710: D(other), 4751: D(exposure)})
    assert mix.stocks == D(exposure) and mix.leverage == D(leverage)
    assert mix.classes.get(AssetClass.UNCLASSIFIED, D(0)) == D(unclassified)
    assert sum(mix.classes.values()) + mix.leverage == 100


def test_an_exposure_alone_gives_no_mix() -> None:
    assert pension_mix.build(MONTH, {4751: D(60)}) is None
    assert pension_mix.build(MONTH, {4751: D(60), 4705: None}) is None


def test_the_exposure_is_not_part_of_the_100_percent_check() -> None:
    assert pension_mix.build(MONTH, {**INDEX, 4751: D(300)}) is not None
    assert pension_mix.build(MONTH, {**INDEX, 4705: D(30), 4751: D(30)}) is None  # main sums to 120


def test_two_months_only_the_one_with_the_exposure_uses_it(session: Session) -> None:
    add_mix(session, 1001, date(2024, 1, 1), INDEX)
    add_exposure(session, 1001, date(2024, 1, 1), D(60))
    add_mix(session, 1001, date(2024, 2, 1), INDEX)  # no exposure this month
    mixes = pension_mix.load_mixes(session, 1001)
    assert set(mixes[date(2024, 1, 1)]) == {*INDEX, 4751}  # 4752 is not loaded
    jan = pension_mix.usable_on(mixes, date(2024, 1, 20))
    feb = pension_mix.usable_on(mixes, date(2024, 2, 20))
    assert jan is not None and feb is not None
    assert (jan.month, jan.stocks) == (date(2024, 1, 1), D(60))
    assert (feb.month, feb.stocks) == (date(2024, 2, 1), D(10))  # never another month's exposure


def test_the_class_view_and_the_stock_share_agree_on_the_exposure(session: Session) -> None:
    add_mix(session, 1001, date(2023, 12, 1), INDEX)
    add_exposure(session, 1001, date(2023, 12, 1), D(60))
    held = pension(session, 1001)
    assert held.estimated and held.as_of == date(2023, 12, 1)
    assert held.parts[AssetClass.STOCKS] == D(60000)
    assert held.guaranteed_value == D(8000)
    found = Allocation(DAY, "ILS", [Holding(1, None, "ILS", D(100000))])
    (figure,) = stock_figures(found, session, {1: AccountKind.PENSION}, tracks={1: 1001})
    assert figure is not None and (figure.pct, figure.basis, figure.estimated) == (
        D(60), "track_mix", True,
    )  # fmt: skip
