"""Why a source failed, as a code: from each exception a source can raise (and the ones that
wrap them) to the wording in both languages. No network; invented values."""

from __future__ import annotations

import csv
import decimal
import json
import socket
import ssl
import urllib.error
from datetime import date
from decimal import Decimal as D
from email.message import Message
from http.client import BadStatusLine, IncompleteRead, RemoteDisconnected
from pathlib import Path

import pytest
from curl_cffi.requests import exceptions as curl
from sqlalchemy.orm import Session
from yfinance import exceptions as yfe

from tik.db.enums import TransactionType
from tik.marketdata import cpi, funder, fx, prices
from tik.marketdata.failure import REASONS, reason_of, reason_of_status, reason_of_text
from tik.marketdata.refresh import (
    RefreshReport,
    refresh,
    refresh_cpi,
    refresh_funds,
    refresh_prices,
)
from tik.marketdata.yahoo_http import HttpStatusError

from .test_funds_only import fund
from .test_prices import TODAY


def http(code: int) -> urllib.error.HTTPError:
    error = urllib.error.HTTPError("https://example.invalid", code, "x", Message(), None)
    error.close()  # a temp file wrapper: warns when left open
    return error


def curl_http(status: int) -> curl.HTTPError:
    error = curl.HTTPError(f"HTTP Error {status}: x")
    error.response = type("Response", (), {"status_code": status})()  # type: ignore[assignment]
    return error


def wrapped(inner: BaseException) -> Exception:
    try:
        try:
            raise inner
        except BaseException as e:
            raise RuntimeError("a wrapper that says nothing") from e
    except RuntimeError as outer:
        return outer


CASES: list[tuple[BaseException, str]] = [
    (http(401), "refused"),
    (http(403), "refused"),
    (http(451), "refused"),
    (http(429), "rate_limited"),
    (http(408), "timeout"),
    (http(404), "changed"),
    (http(302), "changed"),  # tik reads no redirect: a moved page is an HTTPError
    (http(500), "unavailable"),
    (http(503), "unavailable"),
    (http(418), "other"),
    (urllib.error.URLError(socket.gaierror(8, "no such name")), "unavailable"),
    (urllib.error.URLError(TimeoutError("timed out")), "timeout"),
    (urllib.error.URLError("no route"), "unavailable"),
    (TimeoutError("timed out"), "timeout"),
    (ConnectionResetError("reset"), "unavailable"),
    (ssl.SSLError("handshake"), "unavailable"),
    (socket.gaierror(8, "no such name"), "unavailable"),
    (yfe.YFRateLimitError(), "rate_limited"),
    (yfe.YFPricesMissingError("X", ""), "no_prices"),
    (yfe.YFTickerMissingError("X", ""), "no_prices"),
    (yfe.YFDataException("garbled"), "unavailable"),
    (yfe.YFInvalidPeriodError("X", "max", "1d"), "changed"),
    (IncompleteRead(b"ab"), "unavailable"),
    (BadStatusLine("x"), "unavailable"),
    (RemoteDisconnected("x"), "unavailable"),
    (HttpStatusError(403), "refused"),
    (HttpStatusError(503), "unavailable"),
    (prices.QuoteMismatch("X is quoted in USD, the security in ILS"), "wrong_quote"),
    (curl.Timeout("slow"), "timeout"),
    (curl.ConnectTimeout("slow"), "timeout"),
    (curl.DNSError("no such name"), "unavailable"),
    (curl.ConnectionError("down"), "unavailable"),
    (curl.SSLError("tls"), "unavailable"),
    (curl_http(403), "refused"),
    (curl_http(429), "rate_limited"),
    (curl_http(502), "unavailable"),
    (curl.HTTPError("no response"), "other"),
    (curl.JSONDecodeError("bad json"), "changed"),
    (funder.FunderError("the page has no price history"), "changed"),
    (funder.NotOnFunder("Funder has no fund"), "no_prices"),
    (cpi.CpiError("unexpected CBS response"), "changed"),
    (fx.FxError("unexpected Bank of Israel response"), "changed"),
    (json.JSONDecodeError("bad", "{", 0), "changed"),
    (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"), "changed"),
    (KeyError("a column"), "changed"),
    (IndexError("a row"), "changed"),
    (decimal.InvalidOperation("a number"), "changed"),
    (csv.Error("a row"), "changed"),
    (prices.NoPrices("X returned no prices: check the ticker"), "no_prices"),
    (prices.PriceError("X's unit changed"), "other"),
    (AssertionError("something else"), "other"),
    (RuntimeError("something else"), "other"),
    # Wrapped: the cause decides when the wrapper says nothing.
    (wrapped(http(403)), "refused"),
    (wrapped(TimeoutError()), "timeout"),
    (wrapped(funder.FunderError("x")), "changed"),
    (wrapped(RuntimeError("deep")), "other"),
]


@pytest.mark.parametrize(("error", "reason"), CASES, ids=lambda v: type(v).__name__)
def test_each_exception_has_its_reason(error: BaseException, reason: str) -> None:
    assert reason_of(error) == reason


def test_a_context_decides_too_and_a_loop_ends() -> None:
    try:
        try:
            raise http(429)
        except urllib.error.HTTPError:
            raise RuntimeError("raised while handling it") from None
    except RuntimeError as e:
        assert reason_of(e) == "rate_limited"  # `__context__`, though `from None` hid the cause
    a, b = RuntimeError("a"), RuntimeError("b")
    a.__cause__, b.__cause__ = b, a
    assert reason_of(a) == "other"


def test_an_http_shaped_error_of_an_unknown_client_is_read_by_its_status() -> None:
    class Odd(Exception):
        status = 403

    class Bool(Exception):
        status = True

    assert reason_of(Odd()) == "refused"
    assert reason_of(Bool()) == "other"
    assert reason_of_status(399) == "changed" and reason_of_status(200) == "other"


TEXTS = [
    ("X failed (HTTPError: HTTP Error 403: Forbidden)", "refused"),
    ("X failed (HTTPError: HTTP Error 429: Too Many Requests)", "rate_limited"),
    ("X failed (HTTPError: HTTP Error 503: Service Unavailable)", "unavailable"),
    ("X failed (YFRateLimitError: Too Many Requests. Rate limited)", "rate_limited"),
    ("X failed (TimeoutError: timed out)", "timeout"),
    (
        "X failed (URLError: <urlopen error [Errno 8] nodename nor servname provided>)",
        "unavailable",
    ),
    ("X failed (FunderError: the page has no price history)", "changed"),
    ("X failed (JSONDecodeError: Expecting value)", "changed"),
    ("X failed (NoPrices: X returned no prices: check the ticker)", "no_prices"),
    ("X failed (its prices don't match the reports)", "mismatch"),
    ("X failed (PriceError: a thing nobody foresaw)", "other"),
]


@pytest.mark.parametrize(("text", "reason"), TEXTS)
def test_an_older_refresh_stored_only_the_text(text: str, reason: str) -> None:
    assert reason_of_text(text) == reason


def test_the_text_of_a_failure_gives_the_reason_the_exception_would() -> None:
    for error, reason in CASES:
        if (
            isinstance(error, Exception)
            and error.__cause__ is None
            and reason != "other"
            and not isinstance(error, csv.Error)
        ):  # csv.Error's name is just "Error"
            described = f"{type(error).__name__}: {error}"
            assert reason_of_text(described) == reason, described


@pytest.mark.parametrize("language", ["en", "he"])
def test_every_reason_has_wording_in_both_languages(language: str) -> None:
    root = Path(__file__).resolve().parents[3] / "frontend" / "src" / "i18n"
    refresh_words = json.loads((root / f"{language}.json").read_text())["data"]["refresh"]
    assert set(REASONS) == set(refresh_words["reason"])
    assert all(refresh_words["reason"].values())


# --- from the exception to the note a refresh reports -------------------------------------------


def test_seven_funds_refused_by_funder_each_say_so(session: Session) -> None:
    for i in range(7):
        fund(session, f"510000{i}")

    def refused(url: str) -> str:
        raise http(403)

    report = refresh_funds(session, TODAY, refused)
    assert report.failed
    notes = [n for sid, _lvl, n in report.results if sid is not None]
    assert [n.code for n in notes] == ["prices_failed"] * 7
    assert {(n.params["provider"], n.params["reason"]) for n in notes} == {("funder", "refused")}
    assert all("HTTP Error 403" in str(n) for n in notes)  # the English text stays for the CLI


def test_a_page_that_changed_and_a_timeout_have_their_own_reasons(session: Session) -> None:
    fund(session, "5100000")
    fund(session, "5100001")

    def get(url: str) -> str:
        if url.endswith("5100000"):
            return "<html>redesigned</html>"
        raise TimeoutError("timed out")

    report = refresh_funds(session, TODAY, get)
    reasons = {n.params["reason"] for _sid, _lvl, n in report.results}
    assert reasons == {"changed", "timeout"}


def test_cpi_and_rates_fail_with_their_reason(session: Session) -> None:
    report = RefreshReport()

    def get(url: str) -> str:
        raise http(500)

    refresh_cpi(session, get, date(2026, 1, 15), report)
    (_sid, level, note) = report.results[0]
    assert (note.code, level, note.params["reason"]) == ("cpi_failed", "failure", "unavailable")
    assert report.failed


def test_a_refresh_of_everything_failing_reports_each_reason(session: Session) -> None:
    """Rates fall back to yfinance after the Bank of Israel: each failure has its own reason."""
    from ..analytics.helpers import Book

    book = Book(session)
    sec = book.security("1111111", {})
    sec.currency = "USD"
    book.add(book.account, sec, date(2025, 1, 2), TransactionType.BUY, "1", "-1")
    session.commit()

    def get(url: str) -> str:
        raise http(403)

    def history(symbol: str, start: date, end: date) -> object:
        raise yfe.YFRateLimitError()

    report = refresh(session, TODAY, get, history)  # type: ignore[arg-type]
    codes = {(n.code, n.params.get("reason")) for _s, _l, n in report.results}
    assert ("cpi_failed", "refused") in codes
    assert ("fx_boi_failed", "refused") in codes
    assert ("fx_failed", "rate_limited") in codes
    assert report.failed


def test_a_source_quoting_another_currency_has_its_own_reason(session: Session) -> None:
    from .test_prices import History, holding, security

    sec = security()  # an ETF the catalog prices from Yahoo, in shekels
    holding(session, sec, date(2025, 3, 8), "37900")
    report = RefreshReport()
    refresh_prices(session, History({date(2025, 3, 6): D("1")}, currency="USD"), TODAY, report)
    notes = [n for _s, _l, n in report.results if n.code == "prices_failed"]
    assert [n.params["reason"] for n in notes] == ["wrong_quote"]
