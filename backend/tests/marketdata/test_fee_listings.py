"""The committed mapping from a Tel Aviv foreign ETF to its listing abroad: a fee belongs to a share
class, so every entry's ISIN must be the catalog's, and a changed catalog can't hand a fund another
class's fee."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal as D
from importlib import resources

import pytest

from tik.marketdata import fee_listings, fund_catalog
from tik.marketdata.fund_catalog import FundEntry


def test_every_entry_has_the_isin_of_its_catalog_fund() -> None:
    entries = fee_listings.listings()
    assert entries
    for number, entry in entries.items():
        catalog = fund_catalog.lookup(number)
        assert catalog is not None, number
        assert catalog.kind == fund_catalog.FOREIGN_ETF, number
        assert catalog.isin == entry.isin, number
        assert fee_listings.listing_for(number) == entry


def test_tickers_are_abroad_and_belong_to_one_fund_each() -> None:
    tickers = [e.ticker for e in fee_listings.listings().values() if e.ticker]
    assert not [t for t in tickers if t.endswith((".TA", ".SG", "=X", "-USD"))]
    assert len(tickers) == len(set(tickers))  # one ticker is one share class
    for e in fee_listings.listings().values():
        assert e.ticker is not None or e.note, e.number  # a withheld entry says why
        assert e.found


def test_the_file_says_how_each_entry_was_found() -> None:
    raw = json.loads(resources.files("tik.marketdata").joinpath("fee_listings.json").read_text())
    for number, e in raw["funds"].items():
        assert {"isin", "found"} <= e.keys() and ("ticker" in e or "note" in e), number


def test_the_issuer_figure_is_read_with_its_source_and_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issuer = {"pct": "0.12", "source": "factsheet", "date": "2026-12-01"}
    data = {"funds": {"9": {"isin": "IE0000000009", "ticker": "X.L", "found": "t",
                            "issuer": issuer}}}  # fmt: skip
    monkeypatch.setattr(fee_listings, "_load", lambda: data)
    fee_listings.listings.cache_clear()
    try:
        [e] = fee_listings.listings().values()
        assert e.issuer == fee_listings.IssuerFee(D("0.12"), "factsheet", date(2026, 12, 1))
    finally:
        fee_listings.listings.cache_clear()


def test_listing_for_needs_the_same_isin_and_a_foreign_etf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = fee_listings.FeeListing("9", "IE0000000009", "X.L", "t")
    monkeypatch.setattr(fee_listings, "listings", lambda: {"9": entry})

    def catalog(kind: str, isin: str | None) -> None:
        monkeypatch.setattr(
            fund_catalog, "lookup", lambda n: FundEntry(number=n, kind=kind, isin=isin)
        )

    catalog("foreign_etf", "IE0000000009")
    assert fee_listings.listing_for("0009") == entry  # leading zeros as TASE writes them
    catalog("foreign_etf", "IE0000000010")  # the catalog's ISIN moved: another class
    assert fee_listings.listing_for("9") is None
    catalog("etf", "IE0000000009")
    assert fee_listings.listing_for("9") is None
    assert fee_listings.listing_for(None) is None and fee_listings.listing_for("") is None


def _raw() -> dict[str, object]:
    text = resources.files("tik.marketdata").joinpath("fee_listings.json").read_text()
    data: dict[str, object] = json.loads(text)
    return data


def test_each_ticker_is_one_of_the_symbols_the_search_recorded() -> None:
    for e in fee_listings.listings().values():
        if e.ticker is not None:
            symbols = e.found.split(": ", 1)[1].split("; ")[0].split(", ")
            assert e.ticker in symbols, e.number


def test_a_recorded_name_is_never_a_distributing_class_and_the_funds_accumulate() -> None:
    """The funds TASE lists are accumulating (the catalog has no class, so this is what the names
    Yahoo gave can say): a name that says Dist or Inc, or both, is another share class's."""
    funds = _raw()["funds"]
    assert isinstance(funds, dict)
    for number, e in funds.items():
        words = str(e.get("name") or "").lower().replace("(", " ").replace(")", " ").split()
        assert "dist" not in words and "inc" not in words and "distributing" not in words, number


def test_withheld_entries_have_no_ticker_and_say_why() -> None:
    withheld = {n for n, e in fee_listings.listings().items() if e.withheld}
    assert {"1183490", "1206895"} <= withheld
    for n in withheld:
        e = fee_listings.listings()[n]
        assert e.ticker is None and e.note and "doubtful" in e.note


def test_a_withheld_fund_with_the_issuers_figure_uses_it() -> None:
    entries = fee_listings.listings().items()
    number = next(n for n, e in entries if e.withheld and e.issuer is not None)
    stored = _raw()["funds"][number]["issuer"]  # type: ignore[index]
    e = fee_listings.listing_for(number)
    assert e is not None and e.withheld and e.issuer is not None
    assert e.issuer.pct == D(stored["pct"]) and e.issuer.date.isoformat() == stored["date"]


def test_the_committed_file_is_what_the_script_writes() -> None:
    raw = _raw()
    text = resources.files("tik.marketdata").joinpath("fee_listings.json").read_text()
    funds = raw["funds"]
    assert isinstance(funds, dict)
    assert text == fee_listings.render(funds, str(raw["_comment"]))


def ratios(table: dict[str, object]) -> fee_listings.Ratio:
    return lambda s: (table[s], f"Fund {s}") if s in table else None


TODAY = date(2026, 12, 7)


def test_plan_entry_takes_the_first_usable_listing_with_a_fee() -> None:
    e = fee_listings.plan_entry(None, "IE1", ["X.TA", "X.SG", "A.L", "B.DE"],
                                ratios({"A.L": None, "B.DE": 0.2}), TODAY)  # fmt: skip
    assert (e["ticker"], e["name"]) == ("B.DE", "Fund B.DE")
    assert e["found"] == "Yahoo ISIN search 2026-12-07: X.TA, X.SG, A.L, B.DE"


def test_plan_entry_keeps_the_issuer_only_for_an_unchanged_isin_and_looks_again() -> None:
    issuer = {"pct": "0.12", "source": "s", "date": "2026-12-01"}
    old = {"isin": "IE1", "ticker": None, "found": "x", "note": fee_listings.NO_FEE,
           "issuer": issuer}  # fmt: skip
    same = fee_listings.plan_entry(old, "IE1", ["A.L"], ratios({"A.L": 0.2}), TODAY)
    assert same["ticker"] == "A.L" and same["issuer"] == issuer and "note" not in same
    moved = fee_listings.plan_entry(old, "IE2", ["A.L"], ratios({}), TODAY)
    assert moved["ticker"] is None and "issuer" not in moved
    assert moved["note"] == fee_listings.NO_FEE and moved["found"].endswith(
        "none with an expense ratio"
    )


def test_plan_entry_never_unwithholds_and_forgets_it_for_another_isin() -> None:
    old = {"isin": "IE1", "ticker": None, "found": "x", "withheld": True,
           "note": fee_listings.DOUBT}  # fmt: skip
    asked: list[str] = []

    def ratio(symbol: str) -> tuple[object, str | None]:
        asked.append(symbol)
        return 0.2, "n"

    assert fee_listings.plan_entry(old, "IE1", ["A.L"], ratio, TODAY) == old
    assert asked == []
    other = fee_listings.plan_entry(old, "IE2", ["A.L"], ratio, TODAY)
    assert other["ticker"] == "A.L" and "withheld" not in other
