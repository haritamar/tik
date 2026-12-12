"""Yahoo's HTTP status, which yfinance hides.

yfinance doesn't raise on a 4xx or 5xx answer to a chart or quote request: it parses the body as
JSON, so a refusal reads as a `JSONDecodeError`, a `KeyError` or "CURRENTLY DOWN". The session
below is yfinance's own default one (curl_cffi, impersonating Chrome) that only remembers the
status of the last answer to such a request, so a failure can be classed by it (`reason_of`).
Nothing requested or sent changes. Passing a session to `yfinance.Ticker` is yfinance's
documented way to configure its HTTP client.
"""

from __future__ import annotations

from typing import Any

# The requests whose answer is the data (not the cookie and crumb ones, whose 4xx are routine).
CHART = "/v8/finance/chart/"
SUMMARY = "/v10/finance/quoteSummary/"
TIMESERIES = "/ws/fundamentals-timeseries/"
DATA_PATHS = (CHART, SUMMARY, TIMESERIES)

_session: Any = None


class HttpStatusError(RuntimeError):
    """Yahoo answered a data request with this HTTP status (what yfinance then failed to read)."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP Error {status}")
        self.status = status


def _recording(base: type) -> type:
    class Recording(base):  # type: ignore[misc]
        statuses: dict[str, int | None]

        def request(self, method: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
            path = next((p for p in DATA_PATHS if p in str(url)), None)
            if path is not None:
                # The last answer of each kind of request; one that fails to answer leaves none.
                self.statuses[path] = None
            response = super().request(method, url, *args, **kwargs)
            if path is not None:
                self.statuses[path] = int(response.status_code)
            return response

    return Recording


def session() -> Any:
    """The shared recording session, or None where yfinance can't use curl_cffi (then it keeps
    its own and the status stays unknown)."""
    global _session
    if _session is None:
        try:
            from curl_cffi.requests import Session
        except ImportError:  # pragma: no cover - installed with yfinance
            return None
        _session = _recording(Session)(impersonate="chrome")
        _session.statuses = {}
    return _session


def forget(client: Any) -> None:
    """Before a request: no status yet."""
    if client is not None:
        client.statuses = {}


def clear_cache() -> None:
    """Forget yfinance's cached answers. Its `cache_get` is an `lru_cache` that also keeps 4xx
    and 5xx answers (the timezone lookup), so after one failure a ticker would never be asked
    again in this process. Guarded: a yfinance without it must not break a refresh (a test
    fails when it is gone, so that this is noticed)."""
    try:
        from yfinance.data import YfData

        clear = YfData.cache_get.cache_clear
    except (ImportError, AttributeError):  # pragma: no cover - a yfinance without it
        return
    clear()


def error_status(client: Any, *paths: str) -> int | None:
    """The HTTP status of the last answer to a request of these kinds (any kind if none) when it
    was an error one, else None."""
    seen = getattr(client, "statuses", {})
    for path in paths or DATA_PATHS:
        status = seen.get(path)
        if isinstance(status, int) and status >= 400:
            return status
    return None


def failure_status(
    client: Any, error: Exception, *paths: str, unknown_ok: bool = True
) -> Exception:
    """The error to raise for a failed data request: Yahoo's HTTP status when it was an error one,
    else the error yfinance raised. `unknown_ok`: a 404 is an unknown ticker, which the caller
    handles (it keeps the error yfinance raised)."""
    status = error_status(client, *paths)
    if status is not None and not (unknown_ok and status == 404):
        wrapped = HttpStatusError(status)
        wrapped.__cause__ = error
        return wrapped
    return error
