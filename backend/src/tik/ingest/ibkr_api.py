"""`tik fetch ibkr`: the Flex Query report from Interactive Brokers' Flex Web Service.

The portfolio saves an Activity Flex Query in the portal (the sections in importers/ibkr.py, XML,
"Last 365 Calendar Days") and generates a Flex Web Service token, which can only read reports.
Both go in the repo's gitignored `.env` (IBKR_FLEX_TOKEN, IBKR_FLEX_QUERY_ID) or the
environment. The service works in two calls: SendRequest runs the query and returns a reference
code, GetStatement returns the report once it's generated (until then, a "try again" code). The
report is the same XML as the portal's download; it is saved under the data directory and
imported like any file. Errors never include the token: requests are rebuilt, never echoed.
"""

from __future__ import annotations

import http.client
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

from defusedxml import ElementTree as DET
from defusedxml.common import DefusedXmlException

from tik.ingest.kraken_api import read_env

SERVICE = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService/"
VERSION = "3"
NOT_READY = {"1019"}  # "statement generation in progress": ask again
THROTTLED = {"1018"}  # "too many requests": wait longer
TRIES, WAIT = 10, 5.0  # GetStatement attempts and seconds between them
REFUSED = "http:403"  # often a network block in front of IBKR, which may pass: ask once more
# IBKR's guide asks for the technology and version used, like "Python/3.4.1".
USER_AGENT = f"Python/{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
ERROR_BODY = 20_000  # bytes of a refusal's page read to find its code
_FLEX_CODE = re.compile(rb"<ErrorCode>\s*(\d{1,6})\s*</ErrorCode>")
_CLOUDFLARE_CODE = re.compile(rb"error code:?\s*(\d{3,4})\b", re.IGNORECASE)
KEYS = ("IBKR_FLEX_TOKEN", "IBKR_FLEX_QUERY_ID")

Get = Callable[[str, dict[str, str]], bytes]


class IbkrApiError(RuntimeError):
    """`codes` (`ibkr:1018`, `http:503`) are all the error log keeps of a failed call."""

    def __init__(self, message: str, codes: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.codes = codes


def read_keys(env_file: Path) -> tuple[str, str]:
    """The Flex Web Service token and the query id: from the environment, else from `.env`."""
    values = read_env(env_file, KEYS)
    if not all(values.values()):
        raise IbkrApiError(
            f"set IBKR_FLEX_TOKEN and IBKR_FLEX_QUERY_ID (in {env_file} or the environment): "
            "a Flex Web Service token and the id of an Activity Flex Query in XML"
        )
    return values["IBKR_FLEX_TOKEN"], values["IBKR_FLEX_QUERY_ID"]


def http_get(endpoint: str, params: dict[str, str]) -> bytes:
    url = SERVICE + endpoint + "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body: bytes = response.read()
            return body
    except urllib.error.HTTPError as e:  # its message never includes the URL
        codes = (f"http:{e.code}", *_refusal_codes(e))
        e.close()
        message = f"IBKR answered HTTP {e.code}"
        own = next((c for c in codes if c.startswith("ibkr:")), None)
        if own:
            message += f" (code {own.removeprefix('ibkr:')})"
        elif codes[0] == REFUSED:
            message += " (it refused the connection; the token hasn't necessarily expired)"
        raise IbkrApiError(message, codes) from None
    except urllib.error.URLError as e:
        raise IbkrApiError(f"can't reach IBKR ({type(e.reason).__name__})") from None
    except http.client.HTTPException as e:  # cut off midway; its text may hold the answer
        raise IbkrApiError(f"IBKR's answer was cut off ({type(e).__name__})") from None


def _refusal_codes(e: urllib.error.HTTPError) -> tuple[str, ...]:
    """What an HTTP error's page says about who refused, as codes only: IBKR's own error code,
    else Cloudflare's, else which network answered. Its text is never kept."""
    try:
        body = e.read(ERROR_BODY)
    except (OSError, http.client.HTTPException):
        body = b""
    if found := _FLEX_CODE.search(body):
        return (f"ibkr:{found[1].decode()}",)
    server = (e.headers.get("Server") or "").lower()
    if "cloudflare" in server or e.headers.get("CF-RAY"):
        found = _CLOUDFLARE_CODE.search(body)
        return (f"cloudflare:{found[1].decode()}" if found else "server:cloudflare",)
    return ("server:akamai",) if "akamai" in server else ()


def _patient(get: Get, wait: float) -> Get:
    """`get`, asking once more after a pause when the connection was refused without a reason
    from IBKR itself (a rejected token won't change in a few seconds)."""

    def ask(endpoint: str, params: dict[str, str]) -> bytes:
        try:
            return get(endpoint, params)
        except IbkrApiError as e:
            if REFUSED not in e.codes or any(c.startswith("ibkr:") for c in e.codes):
                raise
        time.sleep(wait)
        return get(endpoint, params)

    return ask


def _answer(body: bytes) -> ET.Element:
    try:
        return DET.fromstring(body, forbid_dtd=True)
    except (ET.ParseError, DefusedXmlException):  # an outage page; never echoed
        raise IbkrApiError("IBKR's answer wasn't XML") from None


def fetch_statement(
    token: str, query_id: str, get: Get = http_get, wait: float = WAIT, tries: int = TRIES
) -> bytes:
    """Run the saved query and return its report (the XML bytes)."""
    get = _patient(get, wait)
    sent = _answer(get("SendRequest", {"t": token, "q": query_id, "v": VERSION}))
    if sent.findtext("Status") != "Success":
        raise IbkrApiError(_failure(sent), _codes(sent))
    reference = sent.findtext("ReferenceCode") or ""
    if not reference:
        raise IbkrApiError("IBKR gave no reference code")
    for attempt in range(tries):
        body = get("GetStatement", {"t": token, "q": reference, "v": VERSION})
        answer = _answer(body)
        if answer.tag == "FlexQueryResponse":
            return body
        code = answer.findtext("ErrorCode") or ""
        if code not in NOT_READY | THROTTLED or attempt == tries - 1:
            raise IbkrApiError(_failure(answer), _codes(answer))
        time.sleep(wait * (3 if code in THROTTLED else 1))
    raise AssertionError("unreachable")  # pragma: no cover


def _codes(answer: ET.Element) -> tuple[str, ...]:
    code = answer.findtext("ErrorCode") or ""
    return (f"ibkr:{code}",) if code.isascii() and code.isdigit() and len(code) <= 6 else ()


def _failure(answer: ET.Element) -> str:
    message = answer.findtext("ErrorMessage") or "unknown error"
    return f"IBKR: {message} (code {answer.findtext('ErrorCode') or '?'})"


def file_name(report: bytes) -> str:
    """`ibkr-flex-<from>-<to>.xml`, from the statement's own period."""
    statement = _answer(report).find("./FlexStatements/FlexStatement")
    if statement is None:
        raise IbkrApiError("the report has no statement")
    return f"ibkr-flex-{statement.get('fromDate')}-{statement.get('toDate')}.xml"
