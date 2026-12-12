"""Why a source failed, as a code the UI words (never an exception's name or text).

One function decides it from the exception (`reason_of`), looking through the exceptions it
wraps; `reason_of_text` does the same from the English text an older refresh stored. The codes:

- `refused`: the source answered "no" (401, 403 and the like): trying again doesn't help.
- `rate_limited`: it says tik asked too often (429): later does help.
- `timeout`: it didn't answer in time.
- `unavailable`: a server error (5xx), no connection, a name that doesn't resolve.
- `changed`: its page or answer isn't what tik reads (a parse error, a page that moved).
- `mismatch`: the prices don't match the portfolio's own reports (decided by the caller).
- `no_prices`: it has no prices under the ticker tik uses (or the fund isn't on Funder).
- `wrong_quote`: its prices are in another currency or unit than tik holds for the security.
- `other`: anything else.
"""

from __future__ import annotations

import csv
import http.client
import re
import urllib.error
from collections.abc import Iterator
from xml.etree.ElementTree import ParseError

from tik.marketdata import cpi, funder, fx, prices
from tik.marketdata.yahoo_http import HttpStatusError

REFUSED, RATE_LIMITED, TIMEOUT, UNAVAILABLE = "refused", "rate_limited", "timeout", "unavailable"
CHANGED, MISMATCH, NO_PRICES, OTHER = "changed", "mismatch", "no_prices", "other"
WRONG_QUOTE = "wrong_quote"
REASONS = (REFUSED, RATE_LIMITED, TIMEOUT, UNAVAILABLE, CHANGED, MISMATCH, NO_PRICES,
           WRONG_QUOTE, OTHER)  # fmt: skip

_PARSE_ERRORS = (
    funder.FunderError,
    cpi.CpiError,
    fx.FxError,
    ValueError,  # also json.JSONDecodeError and UnicodeDecodeError
    KeyError,
    IndexError,
    TypeError,
    AttributeError,
    ArithmeticError,  # decimal.InvalidOperation
    csv.Error,
    ParseError,
)


def reason_of_status(status: int) -> str:
    """The reason an HTTP status stands for."""
    if status == 429:
        return RATE_LIMITED
    if status == 408:
        return TIMEOUT
    if status in (401, 403, 407, 451):
        return REFUSED
    if status in (404, 410) or 300 <= status < 400:
        return CHANGED  # a moved or missing page (tik reads no redirect: it is an HTTPError)
    if status >= 500:
        return UNAVAILABLE
    return OTHER


def _chain(error: BaseException) -> Iterator[BaseException]:
    """The exception, then what it wraps (`__cause__`, else `__context__`), without loops."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(seen) < 8:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _status_of(e: BaseException) -> int | None:
    for holder in (e, getattr(e, "response", None)):
        for name in ("status_code", "code", "status"):
            value = getattr(holder, name, None)
            if isinstance(value, int) and not isinstance(value, bool) and 100 <= value < 600:
                return value
    return None


def _curl_reason(e: BaseException) -> str | None:
    """yfinance's HTTP client (curl_cffi) raises its own timeouts and connection errors."""
    try:
        from curl_cffi.requests import exceptions as curl
    except ImportError:  # pragma: no cover - installed with yfinance
        return None
    if isinstance(e, curl.Timeout):
        return TIMEOUT
    if isinstance(e, curl.JSONDecodeError):
        return CHANGED
    if isinstance(e, curl.HTTPError):
        status = _status_of(e)
        return OTHER if status is None else reason_of_status(status)
    if isinstance(e, curl.ConnectionError | curl.ProxyError | curl.TooManyRedirects):
        return UNAVAILABLE
    return None


def _direct(e: BaseException) -> str | None:
    """The reason this very exception stands for, or None when it says nothing."""
    from yfinance import exceptions as yfe

    if isinstance(e, HttpStatusError):  # Yahoo's status, which yfinance hides
        return reason_of_status(e.status)
    if isinstance(e, urllib.error.HTTPError):
        return reason_of_status(e.code)
    if isinstance(e, urllib.error.URLError):
        return TIMEOUT if isinstance(e.reason, TimeoutError) else UNAVAILABLE
    if isinstance(e, TimeoutError):
        return TIMEOUT
    if isinstance(e, yfe.YFRateLimitError):
        return RATE_LIMITED
    if isinstance(e, yfe.YFTickerMissingError | prices.NoPrices | funder.NotOnFunder):
        return NO_PRICES
    if isinstance(e, prices.QuoteMismatch):
        return WRONG_QUOTE
    if isinstance(e, yfe.YFDataException):  # Yahoo's "currently down" page, a missing timezone
        return UNAVAILABLE
    if isinstance(e, yfe.YFInvalidPeriodError):
        return CHANGED
    if isinstance(e, http.client.HTTPException):  # IncompleteRead, BadStatusLine, ...
        return UNAVAILABLE
    found = _curl_reason(e)
    if found is not None:
        return found
    if isinstance(e, _PARSE_ERRORS):
        return CHANGED
    if isinstance(e, OSError):  # a refused or dropped connection, DNS, TLS
        return UNAVAILABLE
    status = _status_of(e)
    if status is not None:  # an HTTP-shaped error of a client library tik doesn't know by name
        return reason_of_status(status)
    return None


def reason_of(error: BaseException) -> str:
    """The reason code for a failed request or an answer tik couldn't read. The first
    exception of the chain that says something decides; anything else is `other`."""
    for e in _chain(error):
        found = _direct(e)
        if found is not None:
            return found
    return OTHER


_HTTP = re.compile(r"HTTP Error (\d{3})")
_TEXT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"its prices don't match|don't match your own|off the holdings report"), MISMATCH),
    (re.compile(r"too many requests|rate limit|YFRateLimitError", re.I), RATE_LIMITED),
    (re.compile(r"timed out|TimeoutError|Timeout\b", re.I), TIMEOUT),
    (re.compile(r"returned no prices|YF\w*MissingError|NotOnFunder|Funder has no fund"),
     NO_PRICES),
    (re.compile(r"is quoted in|unit changed to|currency isn't known|QuoteMismatch"), WRONG_QUOTE),
    (re.compile(r"YFDataException|IncompleteRead|BadStatusLine|RemoteDisconnected|HTTPException|"
                r"URLError|Connection\w*Error|BrokenPipe|DNSError|Name or service not known|"
                r"nodename nor servname|"
                r"Connection (refused|reset)|Network is unreachable|SSLError|gaierror"),
     UNAVAILABLE),
    (re.compile(r"FunderError|CpiError|FxError|JSONDecodeError|UnicodeDecodeError|ValueError|KeyError|IndexError|"
                r"TypeError|AttributeError|InvalidOperation|YFInvalidPeriodError|ParseError|unexpected"),
     CHANGED),
)  # fmt: skip


def reason_of_text(text: str) -> str:
    """The reason for the English text of a failure an older refresh stored (it kept no
    reason): the same codes, read from the exception's name and message."""
    status = _HTTP.search(text)
    if status:
        return reason_of_status(int(status.group(1)))
    for pattern, reason in _TEXT_RULES:
        if pattern.search(text):
            return reason
    return OTHER
