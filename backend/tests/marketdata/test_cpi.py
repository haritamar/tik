"""CPI: parsing the CBS series, chaining bases, conventions, and the official calculator."""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from tik.marketdata.cpi import (
    Convention,
    CpiError,
    CpiPoint,
    CpiSeries,
    known_period,
    parse_page,
    period_for,
    series_url,
    shift,
)

# The public CBS series for general CPI (code 120010), 1985-01 to 2026-09, as the API returned it.
RECORDED = Path(__file__).parent / "cbs_cpi_120010.json"
# What CBS sends for a range with nothing published yet.
EMPTY = (Path(__file__).parent / "cbs_cpi_empty.json").read_text()


@pytest.fixture(scope="module")
def series() -> CpiSeries:
    points, last_page = parse_page(RECORDED.read_text())
    assert last_page == 1 and len(points) == 501
    return CpiSeries(points)


# The official calculator (api.cbs.gov.il/index/data/calculator/120010), 100 shekels from the
# first date to the second, across zero to sixteen base changes.
CALCULATOR = [
    (date(2018, 1, 1), date(2019, 1, 1), "101.20"),
    (date(2019, 1, 3), date(2025, 1, 3), "114.89"),
    (date(2015, 6, 1), date(2026, 8, 20), "120.49"),
    (date(2008, 12, 10), date(2024, 12, 10), "129.33"),
    (date(2019, 2, 14), date(2021, 2, 14), "99.90"),
    (date(2023, 1, 16), date(2023, 2, 14), "100.00"),
    (date(2003, 3, 31), date(2026, 10, 1), "146.95"),
    (date(2022, 7, 15), date(2025, 7, 14), "110.83"),
    # Across the 2002 base, whose year average (106.85) is a tie at one decimal.
    (date(2002, 5, 16), date(2005, 8, 15), "102.25"),
    (date(2001, 1, 20), date(2026, 10, 20), "158.87"),
    # From each base before 2000 (recorded 19/12/2026): 1980, whose 1985 months come divided by
    # 100, then 1985, 1987, 1993 and 1998.
    (date(1986, 1, 1), date(1986, 12, 31), "119.41"),
    (date(1986, 1, 10), date(1986, 6, 20), "108.26"),
    (date(1986, 1, 15), date(1999, 11, 1), "535.63"),
    (date(1986, 1, 20), date(2026, 10, 20), "844.08"),
    (date(1986, 2, 10), date(1988, 3, 20), "142.33"),
    (date(1986, 3, 20), date(2003, 3, 20), "575.50"),
    (date(1986, 7, 1), date(1994, 5, 20), "321.78"),
    (date(1987, 6, 15), date(1990, 6, 15), "161.10"),
    (date(1988, 1, 10), date(1988, 2, 20), "102.89"),
    (date(1989, 9, 9), date(2012, 9, 20), "382.17"),
    (date(1990, 3, 20), date(2026, 10, 20), "425.62"),
    (date(1990, 6, 1), date(1999, 6, 1), "251.78"),
    (date(1991, 11, 30), date(1994, 2, 16), "123.10"),
    (date(1993, 12, 20), date(1999, 3, 1), "159.47"),
    (date(1995, 5, 5), date(2005, 5, 5), "149.71"),
    (date(1996, 8, 16), date(2001, 8, 16), "123.17"),
    (date(1998, 12, 31), date(1999, 12, 31), "101.40"),
    (date(1999, 1, 1), date(2020, 1, 1), "135.18"),
    (date(1999, 7, 7), date(2026, 10, 1), "162.83"),
]


@pytest.mark.parametrize(("start", "end", "expected"), CALCULATOR)
def test_matches_the_official_calculator(
    series: CpiSeries, start: date, end: date, expected: str
) -> None:
    assert (100 * series.ratio(start, end)).quantize(D("0.01")) == D(expected)


def test_known_index_follows_the_calculator_cutoff() -> None:
    # Observed on the calculator: the previous month's index counts from the 16th, whatever
    # the weekday.
    assert known_period(date(2024, 3, 15)) == "2024-01"
    assert known_period(date(2024, 3, 16)) == "2024-02"
    assert known_period(date(2025, 1, 3)) == "2024-11"  # across a year
    assert period_for(date(2024, 3, 15), Convention.PERIOD) == "2024-03"


def test_links_round_the_base_year_average(series: CpiSeries) -> None:
    assert series.links["2022"] == D("1.059") and series.links["2018"] == D("1.010")
    assert series.links["2002"] == D("1.068")  # 106.85, half to even
    assert series.value("2026-09") == series.points["2026-09"].value  # latest base: as published
    assert series.latest() == "2026-09"


def test_the_days_the_index_covers(series: CpiSeries) -> None:
    for convention, days in (
        (Convention.KNOWN, (date(1985, 2, 16), date(2026, 11, 15))),
        (Convention.PERIOD, (date(1985, 1, 1), date(2026, 9, 30))),
    ):
        assert series.covered(convention) == days
        series.ratio(*days, convention)  # both ends have an index, and no day past them does
        with pytest.raises(CpiError, match="no CPI stored for 1984-12"):
            series.ratio(days[0] - timedelta(days=1), days[1], convention)
        with pytest.raises(CpiError, match="no CPI stored for 2026-10"):
            series.ratio(days[0], days[1] + timedelta(days=1), convention)
    assert CpiSeries([]).covered() is None


def test_period_convention(series: CpiSeries) -> None:
    ratio = series.ratio(date(2024, 1, 20), date(2024, 6, 20), Convention.PERIOD)
    assert ratio == series.value("2024-06") / series.value("2024-01")


def test_missing_values_and_bases_fail() -> None:
    partial = CpiSeries([CpiPoint("2022-12", D("108.0"), "2020"), CpiPoint("2023-01", D("102.3"),
                         "2022")])  # fmt: skip
    assert partial.links == {"2022": None}
    with pytest.raises(CpiError, match="2022 isn't stored"):
        partial.value("2022-12")
    with pytest.raises(CpiError, match="no CPI stored for 2021-01"):
        partial.value("2021-01")
    assert CpiSeries([]).latest() is None
    with pytest.raises(CpiError, match="two different values"):
        CpiSeries([CpiPoint("2023-01", D(1), "2022"), CpiPoint("2023-01", D(2), "2022")])


def page(rows: list[dict[str, object]], code: int = 120010) -> str:
    return json.dumps({"month": [{"code": code, "date": rows}], "paging": {"last_page": 1}})


def row(value: object = 102.3, base: str = "2022 ממוצע", month: int = 1) -> dict[str, object]:
    return {"year": 2023, "month": month, "currBase": {"baseDesc": base, "value": value}}


def test_nothing_published_yet() -> None:
    assert parse_page(EMPTY) == ([], 0)


def test_parse_rejects_unexpected_responses() -> None:
    (point,), _ = parse_page(page([row()]))
    assert point == CpiPoint("2023-01", D("102.3"), "2022")  # exact, not via float
    for text, message in (
        (page([row()], code=1), "expected CPI code"),
        (page([row(base="בסיס אחר")]), "unexpected CPI row"),
        (page([row(value="102.3")]), "unexpected CPI row"),
        (page([row(value=-1.0)]), "unexpected CPI row"),
        (page([row(month=13)]), "unexpected CPI month"),
        ("not json", "unexpected CBS response"),
        (json.dumps({"month": []}), "unexpected CBS response"),
    ):
        with pytest.raises(CpiError, match=message):
            parse_page(text)


def test_urls_and_shift() -> None:
    assert "startPeriod=01-2023&endPeriod=12-2023&PageSize=1000&Page=2" in series_url(
        "2023-01", "2023-12", 2
    )
    assert shift("2023-01", -1) == "2022-12" and shift("2023-12", 1) == "2024-01"


@pytest.mark.live
def test_live_calculator_agrees(series: CpiSeries) -> None:  # pragma: no cover - network
    from tik.marketdata.refresh import http_get

    for start, end, _ in (*CALCULATOR[:3], *CALCULATOR[10:14]):
        url = (
            "https://api.cbs.gov.il/index/data/calculator/120010?value=100"
            f"&date={start:%m-%d-%Y}&toDate={end:%m-%d-%Y}&format=json&download=false"
        )
        answer = json.loads(http_get(url))["answer"]
        assert D(str(answer["to_value"])) == (100 * series.ratio(start, end)).quantize(D("0.01"))
