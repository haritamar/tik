"""What a TASE security is, when no list has its number and no source prices it (#36): when Data
asks, who is asked, and what the answer does to the kind for good. Reports are built in the test
(invented values), read through the real import flow."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from tik.db.enums import (
    ClaimField,
    CurrencySource,
    KindSource,
    PriceSource,
    PriceUnit,
    SecurityKind,
)
from tik.db.models import Price, Security
from tik.ingest import claims
from tik.ingest.rebuild import rebuild
from tik.marketdata import catalog, fund_catalog
from tik.marketdata.kinds import reclassify, reclassify_all
from tik.marketdata.prices import ticker_for
from tik.reconcile.kind_questions import (
    KindClosedError,
    KindNotAManagerError,
    answer_kind,
    kind_questions,
    listed,
    shared_open,
    undo_kind,
)

from .test_claims import BOND, BY_NUMBER, DAY, LAST, Desk, codes, desk  # noqa: F401

K = SecurityKind
JULY = date(2025, 7, 31)


def asked(desk: Desk, second: bool = False, admin: bool = False) -> list[tuple[K | None, bool]]:  # noqa: F811
    portfolio = desk.second if second else desk.first
    found = kind_questions(desk.session, portfolio.id, admin)
    return [(q.answer, q.shared) for q in found]


def say(desk: Desk, kind: K, admin: bool = False, manage: bool = True) -> None:  # noqa: F811
    answer_kind(desk.session, desk.first.id, admin, manage, desk.number().id, kind)
    desk.session.commit()


def take_back(desk: Desk, admin: bool = False, manage: bool = True) -> None:  # noqa: F811
    undo_kind(desk.session, desk.first.id, admin, manage, desk.number().id)
    desk.session.commit()


def test_a_number_no_list_has_is_asked_about_by_name(desk: Desk) -> None:  # noqa: F811
    desk.load(desk.first, BY_NUMBER)
    [question] = kind_questions(desk.session, desk.first.id, False)
    assert (question.answer, question.shared) == (None, False)
    assert question.note.code == "what_kind"
    assert question.note.params == {
        "security_id": desk.number().id, "security_name": "Fund", "number": "1111111"
    }  # fmt: skip
    assert kind_questions(desk.session, desk.second.id, True) == []  # it doesn't hold it
    # So is one only in transactions (sold since).
    desk.load(desk.second, replace(BY_NUMBER, key="2222222"), trades=True)
    assert asked(desk, second=True) == [(None, False)]


def price(desk: Desk, source: PriceSource) -> None:  # noqa: F811
    desk.session.add(Price(security_id=desk.number().id, date=DAY, source=source, close=D(100),
                           currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip


def test_what_something_says_is_not_asked(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    desk.load(desk.first, BY_NUMBER)
    security = desk.number()
    for source in PriceSource:
        price(desk, source)
        desk.session.flush()
        # A price from a report, a trade or a person's hand says nothing of what it is.
        own = source not in (PriceSource.YFINANCE, PriceSource.FUNDER, PriceSource.GSHEET,
                             PriceSource.OTHER_LISTING, PriceSource.MAYA_FILE)  # fmt: skip
        assert bool(asked(desk)) is own, source
        desk.session.rollback()
    for fact, value in (("ticker", "FUNDER"), ("kind", K.STOCK), ("kind", K.MONEY_MARKET),
                        ("kind", K.BOND), ("currency", "USD")):  # fmt: skip
        setattr(security, fact, value)  # (dollars: the number is a broker's own)
        desk.session.flush()
        assert asked(desk) == [], (fact, value)
        desk.session.rollback()
    assert asked(desk) == [(None, False)]
    with monkeypatch.context() as m:
        m.setattr(catalog, "_lists", lambda: {"1111111": "bond"})
        assert listed("01111111") and asked(desk) == []
    with monkeypatch.context() as m:
        m.setattr(fund_catalog, "lookup", lambda number: object())
        assert asked(desk) == []


def test_a_security_only_in_reports_before_the_transactions_is_not_asked(desk: Desk) -> None:  # noqa: F811
    desk.load(desk.first, BY_NUMBER, day=date(2023, 6, 30))
    assert asked(desk) == [(None, False)]
    other = replace(BY_NUMBER, key="2222222")
    desk.load(desk.first, other, day=date(2023, 9, 30))  # the books open with this one
    desk.load(desk.first, other, day=LAST, trades=True)
    assert [q.tase_number for q in kind_questions(desk.session, desk.first.id, False)] == [
        "2222222"
    ]


@pytest.mark.parametrize("kind", [K.BOND, K.MUTUAL_FUND, K.STOCK, K.ETF])
def test_the_answer_survives_the_rule_a_later_report_and_a_rebuild(desk: Desk, kind: K) -> None:  # noqa: F811
    desk.load(desk.first, BY_NUMBER)
    say(desk, kind)
    price(desk, PriceSource.FUNDER)  # evidence the rule would follow otherwise
    desk.session.commit()

    def kept() -> bool:
        security = desk.number()
        return (security.kind, security.kind_source) == (kind, KindSource.MANUAL)

    assert kept() and asked(desk) == [(kind, False)]
    assert reclassify_all(desk.session) == {}  # what the refresh runs
    desk.load(desk.first, BY_NUMBER, day=JULY)
    rebuild(desk.session, desk.settings)
    desk.session.expire_all()
    assert kept() and asked(desk) == [(kind, False)]
    # Only a fund gets Funder's price page by default.
    assert ticker_for(desk.number()) == ("FUNDER" if kind is K.MUTUAL_FUND else None)


def test_an_answer_can_be_taken_back(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    desk.load(desk.first, BY_NUMBER)
    with pytest.raises(KindClosedError):
        take_back(desk)  # nothing was answered
    say(desk, K.STOCK)
    with pytest.raises(KindClosedError):
        say(desk, K.BOND)  # answered: changed by taking it back first
    take_back(desk)
    assert (desk.number().kind, desk.number().kind_source) == (K.ETF, None)
    assert asked(desk) == [(None, False)]
    say(desk, K.STOCK)
    # A list has it by now: taken back, it is what the list says, and isn't asked again.
    monkeypatch.setattr(catalog, "_lists", lambda: {"1111111": "bond"})
    assert asked(desk) == [(K.STOCK, False)]
    take_back(desk)
    assert (desk.number().kind, desk.number().kind_source) == (K.BOND, KindSource.CATALOG)
    assert asked(desk) == []


def test_only_the_kinds_offered_are_answers(desk: Desk) -> None:  # noqa: F811
    desk.load(desk.first, BY_NUMBER)
    with pytest.raises(ValueError, match="not an answer"):
        say(desk, K.MONEY_MARKET)


def test_one_that_others_hold_is_an_admins_and_neither_hears_of_the_other(desk: Desk) -> None:  # noqa: F811
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BY_NUMBER)
    for second in (False, True):
        assert asked(desk, second) == [] and asked(desk, second, admin=True) == [(None, True)]
    assert shared_open(desk.session, [desk.first.id, desk.second.id]) == [desk.number().id]
    with pytest.raises(KindClosedError):
        say(desk, K.BOND)
    say(desk, K.BOND, admin=True, manage=False)  # an admin, whatever their role there
    assert desk.number().kind is K.BOND
    assert asked(desk) == asked(desk, second=True) == []
    assert shared_open(desk.session, [desk.first.id]) == []
    with pytest.raises(KindClosedError):
        take_back(desk)
    take_back(desk, admin=True, manage=False)
    assert desk.number().kind is K.ETF


def test_a_portfolios_own_is_for_its_managers(desk: Desk) -> None:  # noqa: F811
    desk.load(desk.first, BY_NUMBER)
    assert shared_open(desk.session, [desk.first.id]) == []
    with pytest.raises(KindNotAManagerError):
        say(desk, K.BOND, admin=True, manage=False)
    say(desk, K.BOND)
    with pytest.raises(KindNotAManagerError):
        take_back(desk, manage=False)


def test_the_demo_shares_nothing_and_is_asked_nothing(desk: Desk) -> None:  # noqa: F811
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BY_NUMBER)
    desk.second.is_demo = True
    desk.session.commit()
    assert asked(desk) == [(None, False)]
    assert asked(desk, second=True, admin=True) == []


def test_a_bond_report_replaces_an_answer_and_says_so(desk: Desk) -> None:  # noqa: F811
    desk.load(desk.first, BY_NUMBER)
    say(desk, K.MUTUAL_FUND)
    service, imp_id = desk.stage(desk.first, BOND, day=JULY)
    preview = service.preview(imp_id)
    assert codes(preview) == ["kind_replaced"] and preview.replaces_rows
    assert preview.warnings[0].params == {
        "security_id": desk.number().id, "security_name": "Fund",
        "stored": "mutual_fund", "reported": "bond",
    }  # fmt: skip
    service.commit(imp_id, seen=preview.token)
    desk.session.commit()
    assert (desk.number().kind, desk.number().kind_source) == (K.BOND, KindSource.REPORT)
    assert asked(desk) == []


def test_a_bond_report_agrees_with_an_answer(desk: Desk) -> None:  # noqa: F811
    desk.load(desk.first, BY_NUMBER)
    say(desk, K.BOND)
    assert codes(desk.load(desk.first, BOND, day=JULY)) == []
    assert desk.number().kind_source is KindSource.REPORT


def test_a_new_bond_is_the_reports(desk: Desk) -> None:  # noqa: F811
    desk.load(desk.first, BOND)
    assert desk.number().kind_source is KindSource.REPORT and asked(desk) == []


def test_a_shared_answer_waits_for_the_admin_when_a_report_says_bond(desk: Desk) -> None:  # noqa: F811
    desk.load(desk.first, BY_NUMBER)
    say(desk, K.MUTUAL_FUND)
    desk.load(desk.second, BY_NUMBER)
    assert codes(desk.load(desk.second, BOND, day=JULY)) == ["security_checked"]
    assert (desk.number().kind, desk.number().kind_source) == (K.MUTUAL_FUND, KindSource.MANUAL)
    claim_id = desk.answer()
    assert (desk.number().kind, desk.number().kind_source) == (K.BOND, KindSource.REPORT)
    assert desk.session.get_one(claims.SecurityClaim, claim_id).replaced_source is (
        CurrencySource.MANUAL
    )
    claims.undo(desk.session, claim_id)
    desk.session.commit()
    assert (desk.number().kind, desk.number().kind_source) == (K.MUTUAL_FUND, KindSource.MANUAL)


def test_one_a_report_calls_a_bond_is_only_the_admins_other_question(desk: Desk) -> None:  # noqa: F811
    desk.load(desk.first, BY_NUMBER)
    desk.load(desk.second, BOND)
    assert desk.open() == [(ClaimField.KIND, "bond")]
    assert asked(desk, admin=True) == asked(desk, second=True, admin=True) == []
    desk.answer(accept=False)  # not a bond: what it is stays unknown
    assert asked(desk, admin=True) == [(None, True)]


def test_a_catalog_bond_goes_back_when_the_number_is_a_brokers_own(
    desk: Desk,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desk.load(desk.first, BY_NUMBER)
    security = desk.number()
    monkeypatch.setattr(catalog, "_lists", lambda: {"1111111": "bond"})
    assert reclassify(desk.session, security) == (K.ETF, K.BOND)
    assert security.kind_source is KindSource.CATALOG
    monkeypatch.setattr(catalog, "_lists", lambda: {})
    assert reclassify(desk.session, security) is None  # matured: still a bond
    for said, after in ((KindSource.REPORT, K.BOND), (None, K.BOND), (KindSource.CATALOG, K.ETF)):
        security.kind, security.kind_source, security.currency = K.BOND, said, "USD"
        reclassify(desk.session, security)
        assert security.kind is after
    assert desk.session.get_one(Security, security.id).kind_source is None
