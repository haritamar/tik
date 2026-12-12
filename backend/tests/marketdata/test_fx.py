"""FX: parsing Bank of Israel rates and looking rates up by day."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest

from tik.db.enums import FxSource
from tik.marketdata.fx import FxError, FxTable, boi_url, parse_boi, yahoo_symbol

HEADER = (
    "SERIES_CODE,FREQ,BASE_CURRENCY,COUNTER_CURRENCY,UNIT_MEASURE,DATA_TYPE,DATA_SOURCE,"
    "TIME_COLLECT,CONF_STATUS,PUB_WEBSITE,UNIT_MULT,COMMENTS,TIME_PERIOD,OBS_VALUE,RELEASE_STATUS"
)


def boi(*rows: tuple[str, str], series: str = "RER_USD_ILS", mult: str = "0") -> str:
    lines = [f"{series},D,USD,ILS,ILS,OF00,BOI_MRKT,V,F,Y,{mult},,{d},{v},YP" for d, v in rows]
    return "\n".join([HEADER, *lines]) + "\n"


def test_parse_boi() -> None:
    rates = parse_boi(boi(("2025-01-02", "3.65"), ("2025-01-03", "3.656")), "USD")
    assert rates == {date(2025, 1, 2): D("3.65"), date(2025, 1, 3): D("3.656")}
    assert parse_boi(HEADER + "\n", "USD") == {}


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("A,B\n1,2\n", "missing columns"),
        ("", "missing columns"),
        (boi(("2025-01-02", "3.65"), series="RER_EUR_ILS"), "unexpected Bank of Israel series"),
        (boi(("2025-01-02", "3.65"), mult="2"), "quoted per 10"),
        (boi(("02/01/2025", "3.65")), "unexpected Bank of Israel row"),
        (boi(("2025-01-02", "x")), "unexpected Bank of Israel row"),
        (boi(("2025-01-02", "0")), "unexpected USD rate"),
        (boi(("2025-01-02", "NaN")), "unexpected USD rate"),
        (boi(("2025-01-02", "3.65"), ("2025-01-02", "3.66")), "two USD rates"),
    ],
)
def test_parse_boi_rejects(text: str, message: str) -> None:
    with pytest.raises(FxError, match=message):
        parse_boi(text, "USD")


def test_urls() -> None:
    assert boi_url("USD", date(2025, 1, 1), date(2025, 1, 31)).endswith(
        "RER_USD_ILS?startperiod=2025-01-01&endperiod=2025-01-31&format=csv"
    )
    assert (yahoo_symbol("USD"), yahoo_symbol("EUR")) == ("ILS=X", "EURILS=X")


def test_table_lookup() -> None:
    table = FxTable("USD", [
        (date(2025, 1, 2), FxSource.YFINANCE, D("3.70")),
        (date(2025, 1, 2), FxSource.BOI, D("3.65")),
        (date(2025, 1, 3), FxSource.YFINANCE, D("3.66")),
        (date(2025, 1, 6), FxSource.BOI, D("3.636")),
        (date(2025, 1, 6), FxSource.MANUAL, D("3.6")),
    ])  # fmt: skip
    best = table.quote(date(2025, 1, 2))
    assert (best.rate, best.source, best.approximate) == (D("3.65"), FxSource.BOI, False)
    weekend = table.quote(date(2025, 1, 5))  # Sunday: Friday's rate
    assert (weekend.rate, weekend.day, weekend.approximate) == (D("3.66"), date(2025, 1, 3), True)
    assert table.quote(date(2025, 1, 6)).source is FxSource.MANUAL
    with pytest.raises(FxError, match="on or before"):
        table.quote(date(2025, 1, 1))
    old = table.quote(date(2025, 2, 1))  # over 10 days: the last known rate, labelled
    assert (old.rate, old.day, old.last_known, old.approximate) == (
        D("3.6"),
        date(2025, 1, 6),
        True,
        True,
    )
    assert table.quote(date(2025, 1, 16)).last_known is False  # 10 days: as before
    assert FxTable("ILS", []).quote(date(2025, 1, 1)).rate == 1


def test_the_last_known_rate_stands_in_however_old() -> None:
    table = FxTable("USD", [(date(2025, 1, 6), FxSource.BOI, D("4.00"))])
    assert table.quote(date(2025, 1, 16)).approximate is False
    for day in (date(2025, 1, 17), date(2025, 4, 16)):
        q = table.quote(day)
        assert (q.rate, q.day, q.last_known) == (D("4.00"), date(2025, 1, 6), True)
    with pytest.raises(FxError, match="on or before"):
        table.quote(date(2025, 1, 5))
    hole = FxTable("USD", [(date(2025, 1, 6), FxSource.BOI, D("4.00")),
                           (date(2025, 3, 3), FxSource.BOI, D("4.20"))])  # fmt: skip
    assert hole.quote(date(2025, 2, 10)).last_known  # a hole in the middle carries too
    assert hole.quote(date(2025, 3, 3)).last_known is False
    zero = FxTable("USD", [(date(2025, 1, 6), FxSource.MANUAL, D("0"))])
    with pytest.raises(FxError):
        zero.quote(date(2025, 4, 16))  # never carry a rate that isn't positive


@pytest.mark.live
def test_live_sources_agree() -> None:  # pragma: no cover - network
    from tik.marketdata.refresh import http_get, yfinance_history

    start, end = date(2025, 1, 1), date(2025, 1, 10)
    official = parse_boi(http_get(boi_url("USD", start, end)), "USD")
    assert official[date(2025, 1, 2)] == D("3.65")
    yahoo = yfinance_history("ILS=X", start, end).closes
    for day, rate in official.items():
        assert abs(yahoo[day] / rate - 1) < D("0.01")
