"""The name shown for a security: TASE's where its lists have one, else the report's."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tik.db.enums import PriceUnit, SecurityKind
from tik.db.models import Security
from tik.marketdata import catalog, fund_catalog
from tik.marketdata.names import DisplayNames, display_names, shown_as
from tik.text import hebrew_list_name, plain_name

FUNDS = {
    "101": {"kind": "etf", "name_he": 'סל ת"א 125', "name_en": "SAL TA-125"},
    "102": {"kind": "etf"},
    "103": {"kind": "mutual_fund", "name_he": "‏MTF‏ מחקה"},  # 9 characters to see
    "104": {"kind": "foreign_etf", "name_he": "איישרס.חוץ עולם"},
}
SHARES = {"201": "גמא", "101": "לא זה"}


@pytest.fixture(autouse=True)
def lists(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(fund_catalog, "_body", lambda: {"funds": FUNDS})
    monkeypatch.setattr(catalog, "_share_names", lambda: SHARES)
    yield


def security(number: str | None, name: str, currency: str | None = "ILS", id: int = 1) -> Security:
    return Security(id=id, tase_number=number, name=name, currency=currency,
                    price_unit=PriceUnit.AGOROT, kind=SecurityKind.ETF)  # fmt: skip


@pytest.mark.parametrize(
    ("number", "reported", "he", "en"),
    [
        ("101", "a report's long name of it", 'סל ת"א 125', "SAL TA-125"),  # an ETF: always
        ("0101", "x", 'סל ת"א 125', "SAL TA-125"),
        ("102", "סל", "סל", "סל"),  # an ETF the lists don't name
        ("201", "gamma ltd", "גמא", "gamma ltd"),  # a share: Hebrew only
        ("999", "אחר", "אחר", "אחר"),  # in no list
        (None, "VT", "VT", "VT"),
        # A mutual fund or a foreign ETF: the longer name, without the marks and extra spaces.
        ("103", "MTF מחק", "‏MTF‏ מחקה", "MTF מחק"),
        ("103", "MTF  מחק ", "‏MTF‏ מחקה", "MTF  מחק "),
        ("103", "MTF מחקת", "MTF מחקת", "MTF מחקת"),  # the same length: the report's
        ("103", "MTF מחקה תל בונד", "MTF מחקה תל בונד", "MTF מחקה תל בונד"),
        ("104", "איישרס", "איישרס.חוץ עולם", "איישרס"),
    ],
)
def test_display_names(number: str | None, reported: str, he: str, en: str) -> None:
    assert display_names(security(number, reported)) == DisplayNames(he, en)


def test_a_brokers_own_number_is_not_looked_up() -> None:
    assert display_names(security("101", "FOREIGN", "USD")) == DisplayNames("FOREIGN", "FOREIGN")
    # An unknown currency: a broker's own number can't be told from TASE's.
    assert display_names(security("101", "VUSA LN", None)) == DisplayNames("VUSA LN", "VUSA LN")


def test_shown_as() -> None:
    found = [security("101", "a", id=1), security("103", "b", id=2), security(None, "c", id=3)]
    assert shown_as(found, 'ת"א') == {1}
    assert shown_as(found, "sal ta") == {1}
    assert shown_as(found, "mtf מחקה") == {2}  # the marks are not typed
    assert shown_as(found, "c") == {3}


def test_list_names() -> None:
    assert hebrew_list_name(" סל  (4A) ת''א 35 ") == 'סל (4A) ת"א 35'
    assert hebrew_list_name("MTF סל (S&P 500 (4D") == "‏MTF סל (S&P 500 (4D"
    assert hebrew_list_name("MTF סל ‏‏‏MSCI") == "‏MTF סל ‏MSCI"
    assert hebrew_list_name("‏MTF סל") == "‏MTF סל"
    assert hebrew_list_name("ICL ‏") == "ICL"  # nothing in it to read right-to-left
    assert hebrew_list_name("  ") == ""
    assert plain_name("‏MTF‏  סל ת''א") == 'MTF סל ת"א'
