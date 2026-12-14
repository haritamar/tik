"""Yahoo's HTTP status through the real `yfinance_history`, with the network replaced by a fake
at curl_cffi's `Session.request` (what yfinance's client sends is untouched): a refusal or an
outage is told from a changed page by the status, which yfinance hides. No network."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from curl_cffi.requests import Session
from curl_cffi.requests import exceptions as curl
from sqlalchemy.orm import Session as DbSession

from tik.marketdata import yahoo_http
from tik.marketdata.failure import reason_of
from tik.marketdata.refresh import RefreshReport, refresh_prices, yfinance_history

from .test_prices import TODAY

CHART = "https://query2.finance.yahoo.com/v8/finance/chart/"


class Reply:
    def __init__(self, status: int, text: str, url: str = "") -> None:
        self.status_code, self.text, self.url = status, text, url
        self.content = text.encode()
        self.headers: dict[str, str] = {}
        self.cookies: dict[str, str] = {}

    def json(self) -> Any:
        return json.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def good_chart(ranges: tuple[str, ...] = ("1d", "max"), **events: Any) -> str:
    stamps = [1_735_689_600, 1_735_776_000]
    return json.dumps({"chart": {"result": [{
        "meta": {"currency": "USD", "symbol": "X", "exchangeTimezoneName": "America/New_York",
                 "gmtoffset": -18000, "instrumentType": "ETF", "regularMarketTime": stamps[1],
                 "dataGranularity": "1d", "range": "", "validRanges": ranges},
        "timestamp": stamps,
        "indicators": {"quote": [{"open": [1, 1], "high": [1, 1], "low": [1, 1],
                                  "close": [10.5, 10.6], "volume": [1, 1]}],
                       "adjclose": [{"adjclose": [10.5, 10.6]}]},
        "events": events,
    }], "error": None}})  # fmt: skip


UNKNOWN = '{"chart": {"result": null, "error": {"code": "Not Found", "description": "No data"}}}'
STUB = '{"quoteSummary": {"result": [{"price": {}}], "error": null}}'


def outcomes(*steps: Any) -> list[Any]:
    return list(steps)


@pytest.fixture
def yfinance_files(tmp_path: Path) -> Iterator[None]:
    """yfinance keeps each ticker's timezone in a file in the user's cache folder: an empty one of
    this test's own, so that nothing depends on (or writes to) the real one."""
    from yfinance import cache

    def use(folder: str) -> None:
        cache.set_cache_location(folder)
        cache._TzCacheManager._tz_cache = None  # else it keeps the database it opened
        cache._CookieCacheManager._Cookie_cache = None
        cache._ISINCacheManager._isin_cache = None

    before = cache._TzDBManager.get_location()
    use(str(tmp_path / "py-yfinance"))
    yield
    cache._TzDBManager.close_db()
    use(before)


@pytest.fixture
def yahoo(monkeypatch: pytest.MonkeyPatch, yfinance_files: None) -> dict[str, Any]:
    """What Yahoo answers: `answer`, a list of outcomes for the chart requests (the last repeats),
    and `lookup` the same for the timezone and quote lookups. An outcome is (status, body) or an
    exception to raise. `asked` lists every request."""
    state: dict[str, Any] = {"answer": [(200, good_chart())], "lookup": [(200, STUB)], "asked": []}
    monkeypatch.setattr(yahoo_http, "_session", None)  # a fresh recording session
    yahoo_http.clear_cache()  # the lru_cache is process-wide

    def play(script: list[Any], url: str) -> Reply:
        step = script.pop(0) if len(script) > 1 else script[0]
        if isinstance(step, Exception):
            raise step
        return Reply(step[0], step[1], url)

    def request(self: Session, method: str, url: str, *args: Any, **kwargs: Any) -> Reply:
        state["asked"].append(url)
        if "/v8/finance/chart/" in url:
            return play(state["answer"], url)
        if "getcrumb" in url:
            return Reply(200, "crumb", url)
        if "quoteSummary" in url or "/v7/finance/quote" in url:
            return play(state["lookup"], url)
        return Reply(200, "{}", url)

    monkeypatch.setattr(Session, "request", request)
    return state


def run(symbol: str) -> Exception:
    with pytest.raises(Exception) as caught:
        yfinance_history(symbol, date(2025, 1, 1), date(2025, 1, 5))
    return caught.value


def test_a_good_answer_gives_the_closes(yahoo: dict[str, Any]) -> None:
    quotes = yfinance_history("GOOD", date(2025, 1, 1), date(2025, 1, 5))
    assert sorted(quotes.closes.values()) and quotes.currency == "USD"
    assert any(url.startswith(CHART) for url in yahoo["asked"])


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (403, "<html>Forbidden</html>", "refused"),
        (401, '{"finance": {"error": {"code": "Unauthorized"}}}', "refused"),
        (500, "<html>Server error</html>", "unavailable"),
        (502, "<html>Bad gateway</html>", "unavailable"),
        (503, "Will be right back", "unavailable"),
        (429, "Too Many Requests", "rate_limited"),
        (408, "<html>slow</html>", "timeout"),
    ],
)
def test_a_refusal_or_an_outage_is_told_by_the_status(
    yahoo: dict[str, Any], status: int, body: str, reason: str
) -> None:
    yahoo["answer"] = [(status, body)]
    error = run(f"T{status}")
    assert reason_of(error) == reason, repr(error)


def test_an_unknown_ticker_is_no_prices_not_a_failure(yahoo: dict[str, Any]) -> None:
    yahoo["answer"] = [(404, UNKNOWN)]
    quotes = yfinance_history("NOSUCH", date(2025, 1, 1), date(2025, 1, 5))
    assert quotes.closes == {}


def test_a_200_with_garbage_is_a_changed_answer(yahoo: dict[str, Any]) -> None:
    yahoo["answer"] = [(200, "<html>not json</html>")]
    assert reason_of(run("GARBAGE")) == "changed"


def test_the_status_of_the_cookie_requests_is_not_the_data_status() -> None:
    client = yahoo_http.session()
    yahoo_http.forget(client)
    assert yahoo_http.error_status(client) is None
    error = RuntimeError("x")
    assert yahoo_http.failure_status(client, error) is error  # no status: the error as it was
    client.statuses = {yahoo_http.CHART: 200}
    assert yahoo_http.failure_status(client, error) is error
    client.statuses = {yahoo_http.CHART: 403}
    wrapped = yahoo_http.failure_status(client, error)
    assert isinstance(wrapped, yahoo_http.HttpStatusError) and wrapped.__cause__ is error
    assert yahoo_http.failure_status(None, error) is error
    yahoo_http.forget(None)


# --- the answers Yahoo gives, from the real yfinance_history -------------------------------------


def chart_with(status: int, body: str) -> list[Any]:
    return [(status, body)]


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        ([(404, "<html>Not found</html>")], "changed"),  # a 404 that isn't Yahoo's "no such ticker"
        ([(404, "<html>x</html>"), curl.Timeout("slow")], "timeout"),  # the retry times out
        ([(404, "<html>x</html>"), curl.ConnectionError("down")], "unavailable"),
        ([(401, UNKNOWN)], "refused"),  # chart-shaped JSON, but not a 404: a refusal
        ([(500, UNKNOWN)], "unavailable"),
        ([(403, "<html>x</html>"), curl.Timeout("slow")], "timeout"),  # no stale 403
    ],
)
def test_a_404_without_chart_json_or_another_error_status_is_a_failure(
    yahoo: dict[str, Any], script: list[Any], reason: str
) -> None:
    yahoo["answer"] = script
    assert reason_of(run("FAILS")) == reason


def test_only_the_unknown_ticker_answer_is_nothing(yahoo: dict[str, Any]) -> None:
    yahoo["answer"] = [(404, UNKNOWN)]
    assert yfinance_history("NOSUCHEITHER", date(2025, 1, 1), date(2025, 1, 5)).closes == {}


def test_yfinances_cache_is_still_there_to_clear() -> None:
    from yfinance.data import YfData

    assert callable(YfData.cache_get.cache_clear)  # type: ignore[attr-defined]


def test_a_failure_is_forgotten_by_the_next_try_of_the_same_ticker(yahoo: dict[str, Any]) -> None:
    yahoo["lookup"] = [(503, "Will be right back")]
    yahoo["answer"] = [(503, "Will be right back")]
    assert reason_of(run("AGAIN")) == "unavailable"
    yahoo["lookup"], yahoo["answer"] = [(200, STUB)], [(200, good_chart())]  # Yahoo is back
    quotes = yfinance_history("AGAIN", date(2025, 1, 1), date(2025, 1, 5))
    assert quotes.closes


def test_a_refusal_is_a_refusal_every_time(yahoo: dict[str, Any]) -> None:
    yahoo["lookup"] = [(403, "<html>x</html>")]
    yahoo["answer"] = [(403, "<html>x</html>")]
    assert [reason_of(run("BLOCKED")) for _ in range(3)] == ["refused"] * 3


def test_clearing_the_cache_costs_no_request_a_refresh_would_not_make(
    yahoo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = yahoo_http.clear_cache
    yfinance_history("WARM", date(2025, 1, 1), date(2025, 1, 5))  # the cookie and crumb, once

    def asked_for(symbols: tuple[str, ...]) -> int:
        real()
        yahoo["asked"].clear()
        for symbol in symbols:
            yfinance_history(symbol, date(2025, 1, 1), date(2025, 1, 5))
        return len([u for u in yahoo["asked"] if "/chart/" in u])  # not the crumb's

    with_clearing = asked_for(("A1", "B2", "C3", "D4", "E5"))
    monkeypatch.setattr(yahoo_http, "clear_cache", lambda: None)
    without = asked_for(("F6", "G7", "H8", "I9", "J0"))
    assert with_clearing == without == 15  # a new ticker: its timezone, prices and splits
    again = asked_for(("F6", "G7", "H8", "I9", "J0"))
    assert again <= 10  # the timezones are kept in yfinance's file, which clearing doesn't touch


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (403, "<html>x</html>", "refused"),
        (500, "<html>x</html>", "unavailable"),
        (500, UNKNOWN, "unavailable"),
        (404, "<html>x</html>", "changed"),
    ],
)
def test_a_failed_splits_request_says_why(
    yahoo: dict[str, Any], status: int, body: str, reason: str
) -> None:
    good = (200, good_chart())
    yahoo["answer"] = [good, good, (status, body)]  # the timezone, the prices, then the splits
    assert reason_of(run("SPLITS")) == reason


def test_a_bond_has_prices_though_yahoo_has_no_history_to_list_its_splits_from(
    yahoo: dict[str, Any],
) -> None:
    """Yahoo has only a Tel Aviv bond's latest day, and refuses the whole history ("max")."""
    yahoo["answer"] = [(200, good_chart(("1d", "5d")))]
    quotes = yfinance_history("BOND", date(2025, 1, 1), date(2025, 1, 5))
    assert len(quotes.closes) == 2
    assert quotes.splits == {} and not quotes.splits_known
    yahoo["answer"] = [(200, good_chart())]
    assert yfinance_history("SHARE", date(2025, 1, 1), date(2025, 1, 5)).splits_known


@pytest.mark.parametrize(
    ("now", "unfinished"),
    [  # the chart's newest day starts at midnight UTC on 02/01/2025: 01/01, 19:00 in New York
        (datetime(2025, 1, 1, 22, 59, tzinfo=UTC), date(2025, 1, 1)),  # 17:59 there
        (datetime(2025, 1, 1, 23, 0, tzinfo=UTC), None),  # 18:00: the day is over
        (datetime(2025, 1, 2, 15, 0, tzinfo=UTC), None),  # the next day, before its first trade
    ],
)
def test_the_only_day_yahoo_has_may_still_be_trading(
    yahoo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, now: datetime, unfinished: date | None
) -> None:
    monkeypatch.setattr("tik.marketdata.refresh._now", lambda: now)
    yahoo["answer"] = [(200, good_chart(("1d", "5d")))]
    assert yfinance_history("BOND", date(2025, 1, 1), date(2025, 1, 5)).unfinished == unfinished
    yahoo["answer"] = [(200, good_chart())]  # asked again next time, so it is stored
    assert yfinance_history("SHARE", date(2025, 1, 1), date(2025, 1, 5)).unfinished is None


def test_a_split_in_the_only_days_yahoo_has_fails(yahoo: dict[str, Any]) -> None:
    split = {"date": 1_735_776_000, "numerator": 2, "denominator": 1, "splitRatio": "2:1"}
    yahoo["answer"] = [(200, good_chart(("1d", "5d"), splits={"1735776000": split}))]
    assert "Period 'max' is invalid" in str(run("NEWSPLIT"))


def test_an_error_status_yfinance_read_as_no_prices_is_a_failure(
    yahoo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import pandas
    import yfinance

    def history(self: yfinance.Ticker, **_kwargs: Any) -> pandas.DataFrame:
        yahoo_http.session().request("GET", CHART + "EMPTY")
        return pandas.DataFrame({"Close": []})  # an empty answer, not an exception

    monkeypatch.setattr(yfinance.Ticker, "history", history)
    yahoo["answer"] = [(500, "{}")]
    assert reason_of(run("EMPTY")) == "unavailable"


def test_a_failed_price_request_fails_a_security_that_has_prices(
    yahoo: dict[str, Any], session: DbSession
) -> None:
    from sqlalchemy import select

    from tik.db.enums import PriceSource, PriceUnit
    from tik.db.models import Price

    from .test_prices import holding, security

    sec = security()
    holding(session, sec, date(2025, 3, 8), "37900")
    session.add(Price(security_id=sec.id, date=date(2025, 3, 6), source=PriceSource.YFINANCE,
                      close=D("37800"), currency="ILS", unit=PriceUnit.AGOROT))  # fmt: skip
    session.flush()
    yahoo["answer"] = [(404, "<html>Not found</html>")]
    report = RefreshReport()
    refresh_prices(session, yfinance_history, TODAY, report)
    assert report.failed
    notes = [n for _s, _l, n in report.results]
    assert [n.code for n in notes] == ["prices_failed"]  # not "0 new price(s)"
    assert session.scalars(select(Price)).all()[0].close == D("37800")


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (404, "<html>Not found</html>", "changed"),  # a fee has no "unknown ticker" to fall back on
        (404, UNKNOWN, "changed"),
        (403, "<html>x</html>", "refused"),
        (503, "Will be right back", "unavailable"),
        (429, "Too Many Requests", "rate_limited"),
    ],
)
def test_the_expense_ratio_request_is_told_by_its_status_too(
    yahoo: dict[str, Any], status: int, body: str, reason: str
) -> None:
    from tik.marketdata.yahoo_ter import yahoo_expense_ratio

    yahoo["lookup"] = [(status, body)]
    with pytest.raises(Exception) as caught:
        yahoo_expense_ratio(f"FEE{status}")
    assert reason_of(caught.value) == reason, repr(caught.value)


# --- the asset mix request (old#261): the raw answer, whatever modules are there ---

TOP = {"cashPosition": 0.01, "stockPosition": 0.99, "bondPosition": 0, "otherPosition": 0}


def summary(**modules: Any) -> str:
    return json.dumps({"quoteSummary": {"result": [{"quoteType": {"quoteType": "ETF"}, **modules}],
                                        "error": None}})  # fmt: skip


@pytest.mark.parametrize(
    ("modules", "category"),
    [
        ({"topHoldings": TOP}, None),  # no fundProfile, no summaryProfile
        ({"topHoldings": TOP, "summaryProfile": {}}, None),
        ({"topHoldings": TOP, "fundProfile": {"categoryName": "Large Blend"}}, "Large Blend"),
        ({"topHoldings": {k: {"raw": v, "fmt": "x"} for k, v in TOP.items()}}, None),
    ],
)
def test_the_mix_is_read_when_only_other_modules_are_missing(
    yahoo: dict[str, Any], modules: dict[str, Any], category: str | None
) -> None:
    from tik.marketdata.yahoo_mix import CATEGORY, Mix, parse_mix, yahoo_asset_classes

    yahoo["lookup"] = [(200, summary(**modules))]
    got = yahoo_asset_classes("MIXOK")
    assert isinstance(got, dict) and got.get(CATEGORY) == category
    assert parse_mix(got) == Mix(D("99"), D("0"), D("1"))


@pytest.mark.parametrize(
    "body",
    [
        summary(summaryProfile={}, fundProfile={}),  # no topHoldings: no mix, not a failure
        summary(topHoldings={}),
        json.dumps({"quoteSummary": {"result": None, "error": None}}),
        json.dumps({"quoteSummary": {"result": [], "error": None}}),
        "{}",
    ],
)
def test_no_top_holdings_is_no_mix_not_a_failure(yahoo: dict[str, Any], body: str) -> None:
    from tik.marketdata.yahoo_mix import MISSING, parse_mix, yahoo_asset_classes

    yahoo["lookup"] = [(200, body)]
    assert yahoo_asset_classes("NOMIX") is None
    assert parse_mix(None) == MISSING


@pytest.mark.parametrize(
    ("status", "reason"),
    [(403, "refused"), (503, "unavailable"), (429, "rate_limited"), (404, "changed")],
)
def test_the_mix_request_is_told_by_its_status_too(
    yahoo: dict[str, Any], status: int, reason: str
) -> None:
    from tik.marketdata.yahoo_mix import yahoo_asset_classes

    yahoo["lookup"] = [(status, "<html>x</html>")]
    with pytest.raises(Exception) as caught:
        yahoo_asset_classes(f"MIX{status}")
    assert reason_of(caught.value) == reason, repr(caught.value)
