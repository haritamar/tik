"""Which foreign securities are bonds (#38). A bank's report can hold one with a number of the
bank's own, in no TASE list, and unless the report has a bond header nothing says that it is a bond:
it keeps the default kind (ETF). See docs/plan/08-market-data.md, "Foreign bonds".

The refresh job looks at each security in a foreign currency that has the default kind and no ticker
by any means, in this order, and only a source that confirms it makes it a bond:

1. **A US Treasury security by its ISIN**, with no request: `US` and one of the CUSIP prefixes that
   the Treasury's auctions use. Not `US912` alone: other issuers have CUSIPs that start with 912.
2. **Any other ISIN**, by OpenFIGI's mapping: a bond when every listing of it is in the corporate or
   the government sector.
3. **A US Treasury bill with no ISIN**, written `B MM/DD/YY` in dollars: a bond when the Treasury's
   auction records (Fiscal Data) have exactly one bill that matures that day and the reports price
   it below its face value. Its CUSIP is kept (`securities.cusip`).
4. **Another symbol written like a bond** (an issuer, a coupon or FLOAT, a date) with no ISIN, by
   OpenFIGI's filter: a bond when there are results and every one is in those two sectors.

What is found is kept as `securities.found_bond`, which the kind rule reads (`kinds.py`). An answer
doesn't change, so one that settles it either way is never asked again; no answer is asked again
after a month, and a failure the next day. The rest is asked on Data, in the ticker question.
Nothing here gives a price, and no failure fails the refresh.
"""

from __future__ import annotations

import hashlib
import json
import re
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import certifi
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import FetchStatus, PriceUnit, SecurityKind
from tik.db.models import MarketdataFetch, Security
from tik.marketdata.found_tickers import report_prices
from tik.marketdata.kinds import reclassify
from tik.marketdata.report_tickers import default_ticker
from tik.marketdata.stated_isin import AN_ISIN, holders_of, isin_of
from tik.notes import Note
from tik.text import normalize_text

if TYPE_CHECKING:
    from tik.marketdata.refresh import RefreshReport

Get = Callable[[str], str]
# (a path of OpenFIGI's API, the request) -> the answer, both as JSON values.
Post = Callable[[str, Any], Any]

SOURCE = "bond_lookup"
OPENFIGI_URL = "https://api.openfigi.com/v3"
AUCTIONS_URL = (
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service"
    "/v1/accounting/od/auctions_query"
)
TIMEOUT_SECONDS = 30
RETRY_DAYS = 30  # an answer that settles nothing: the source may learn of the security later

# Without an API key OpenFIGI takes 10 ISINs a request, 25 mapping requests a minute and 5 of the
# filter's. What is over a refresh's share waits for the next one.
ISINS_PER_REQUEST = 10
MAX_MAPPINGS = 20
MAX_FILTERS = 5
FILTERS_PER_SYMBOL = 3  # everything, the corporate ones, the government ones

DEFAULT_KINDS = (SecurityKind.ETF, SecurityKind.MUTUAL_FUND)
BOND_SECTORS = ("Corp", "Govt")
# The first six characters of every CUSIP in the Treasury's auction records (1979 on): bills, notes
# and bonds. Stripped and older ones aren't here, so they are asked like any other ISIN.
TREASURY_ISIN = re.compile(r"US(?:91279[3-7]|912810|91282[78C])")
A_BILL = re.compile(r"B (\d{2})/(\d{2})/(\d{2})")
# Issuer, coupon (4.25, 4 1/4, FLOAT), maturity.
LIKE_A_BOND = re.compile(
    r"\S.* (?:FLOAT|FRN|VAR|\d{1,2}(?:\.\d+)?%?|(?:\d{1,2} )?\d/\d{1,2})"
    r" \d{1,2}/\d{1,2}/(?:\d{2}|\d{4})"
)
A_CUSIP = re.compile(r"[0-9A-Z]{9}")


class BondLookupError(RuntimeError):
    """An answer that can't be read."""


class _TooManyRequests(Exception):
    """OpenFIGI's limit is reached: the rest waits for the next refresh."""


def http_post(path: str, body: Any) -> Any:  # pragma: no cover - network
    context = ssl.create_default_context(cafile=certifi.where())
    request = urllib.request.Request(
        f"{OPENFIGI_URL}/{path}",
        json.dumps(body).encode(),
        {"Content-Type": "application/json", "User-Agent": "tik"},
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS, context=context) as response:
        return json.load(response)


def _ask(post: Post, path: str, body: Any) -> Any:
    try:
        return post(path, body)
    except urllib.error.HTTPError as e:
        e.close()  # a temp file wrapper: warns when left open
        if e.code == 429:
            raise _TooManyRequests from None
        raise


def _all_bonds(listings: list[Any]) -> bool:
    return all(listing["marketSector"] in BOND_SECTORS for listing in listings)


def by_isin(post: Post, isins: list[str]) -> list[bool | BondLookupError | None]:
    """Whether each ISIN is a bond's: None for one OpenFIGI doesn't know (a warning), an error for
    one whose answer is an error."""
    answers = _ask(post, "mapping", [{"idType": "ID_ISIN", "idValue": i} for i in isins])
    try:
        if len(answers) != len(isins):
            raise BondLookupError("another number of answers than of ISINs")
        return [
            BondLookupError("an error for this ISIN")
            if "error" in a
            else (_all_bonds(a["data"]) if a.get("data") else None)
            for a in answers
        ]
    except (AttributeError, KeyError, TypeError) as e:
        raise BondLookupError(f"unexpected answer: {type(e).__name__}") from None


def by_symbol(post: Post, symbol: str) -> bool | None:
    """Whether everything OpenFIGI finds for the symbol is a bond; None when it finds nothing. The
    filter counts all the results, of which an answer lists only the first hundred: with more than
    that, the bonds are counted apart."""

    def ask(**more: str) -> tuple[int, list[Any]]:
        answer = _ask(post, "filter", {"query": symbol, **more})
        return int(answer["total"]), answer["data"]

    try:
        total, listed = ask()
        if total == 0:
            return None
        if not listed or not _all_bonds(listed):
            return False
        if len(listed) >= total:
            return True
        return sum(ask(marketSecDes=sector)[0] for sector in BOND_SECTORS) == total
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        raise BondLookupError(f"unexpected answer: {type(e).__name__}") from None


def bill_maturing(get: Get, day: date) -> str | None:
    """The CUSIP of the one Treasury bill that matures on `day`; None without one, or with two. A
    bill sold in several auctions is in the records once for each."""
    query = {
        "fields": "cusip,security_type,maturity_date",
        "filter": f"security_type:eq:Bill,maturity_date:eq:{day.isoformat()}",
        "page[size]": "100",
    }
    try:
        rows = json.loads(get(f"{AUCTIONS_URL}?{urlencode(query)}"))["data"]
        found = {
            str(row["cusip"])
            for row in rows
            if row["security_type"] == "Bill" and row["maturity_date"] == day.isoformat()
        }
    except (KeyError, TypeError, ValueError) as e:
        raise BondLookupError(f"unexpected answer: {type(e).__name__}") from None
    if not all(A_CUSIP.fullmatch(cusip) for cusip in found):
        raise BondLookupError("not a CUSIP")
    return found.pop() if len(found) == 1 else None


def _symbol(security: Security) -> str:
    return normalize_text(security.symbol or "").upper()


def _bill_day(security: Security) -> date | None:
    """The maturity in a symbol written as a Treasury bill's."""
    match = A_BILL.fullmatch(_symbol(security))
    if match is None or security.currency != "USD":
        return None
    month, day, year = map(int, match.groups())
    try:
        return date(2000 + year, month, day)
    except ValueError:
        return None


def _below_face(session: Session, security: Security, maturity: date) -> bool:
    """Whether the latest reports before the maturity price it below its face value: a bill is
    sold at a discount. A price quoted per 100 is stored per unit of face value, so below 1."""
    prices = [p for day, p in report_prices(session, security) if day < maturity]
    return bool(prices) and max(prices) < 1


def _undecided(session: Session, security: Security) -> bool:
    """A foreign security with the default kind, no ticker by any means, and a real holder."""
    return (
        security.kind in DEFAULT_KINDS
        and security.kind_source is None
        and security.price_unit is not PriceUnit.CRYPTO
        and security.currency not in (None, "ILS")
        and default_ticker(session, security) is None
        and bool(holders_of(session, security))
    )


def _key(security: Security, asked: str) -> str:
    """The fetch-log key of a question: a new ISIN or symbol is a new one. Hashed, as the log says
    nothing of what is held."""
    return f"{security.id}|{hashlib.sha256(asked.encode()).hexdigest()[:16]}"


def _settled(session: Session, key: str, today: date) -> bool:
    """Whether the question has its answer, or was asked too lately to ask again."""
    logged = session.execute(
        select(MarketdataFetch.status, MarketdataFetch.range_to)
        .where(MarketdataFetch.source == SOURCE, MarketdataFetch.key == key)
        .order_by(MarketdataFetch.id.desc())
        .limit(1)
    ).first()
    if logged is None:
        return False
    status, day = logged
    if status is FetchStatus.OK:
        return True
    wait = RETRY_DAYS if status is FetchStatus.EMPTY else 1
    return day is not None and day > today - timedelta(days=wait)


def _keep(
    session: Session, security_id: int, report: RefreshReport, cusip: str | None = None
) -> None:
    """Record that it is a bond. Held and read again first: a person may have answered during the
    request, and the kind rule never changes that."""
    from tik.ingest.claims import lock_securities  # it imports the refresh job

    lock_securities(session, security_id)
    # (populated again: one deleted meanwhile may still be in memory)
    security = session.get(Security, security_id, populate_existing=True)
    if security is None:
        return  # joined with another security meanwhile
    security.found_bond = True
    security.cusip = cusip or security.cusip
    if reclassify(session, security):
        report.about(security, Note("bond_found", "Found that it is a bond"))


def find_bonds(session: Session, today: date, report: RefreshReport, get: Get, post: Post) -> None:
    """Find the bonds among the foreign securities nothing says the kind of (see the module's
    docstring). Commits before each request, so no write lock is held over the network."""
    from tik.marketdata.refresh import _commit, _describe, _log

    def note(key: str, answer: bool | None) -> None:
        """An answer that settles it is kept (OK, with one row for a bond); None isn't one."""
        status = FetchStatus.EMPTY if answer is None else FetchStatus.OK
        _log(session, SOURCE, key, (today, today), int(answer is True), status)

    def failed(keys: list[str], e: Exception) -> None:
        for key in keys:
            _log(session, SOURCE, key, (today, today), 0, FetchStatus.ERROR, _describe(e))

    isins: list[tuple[int, str, str]] = []
    bills: list[tuple[int, str, date]] = []
    symbols: list[tuple[int, str, str]] = []
    waiting = select(Security).where(
        Security.kind.in_(DEFAULT_KINDS),
        Security.kind_source.is_(None),
        Security.currency != "ILS",
    )
    for security in session.scalars(waiting.order_by(Security.id)).all():
        if not _undecided(session, security):
            continue
        isin = (isin_of(session, security, holders_of(session, security)) or "").strip().upper()
        known = AN_ISIN.fullmatch(isin) is not None
        if security.found_bond or (known and TREASURY_ISIN.match(isin)):
            _keep(session, security.id, report)
            continue
        asked = isin if known else _symbol(security)
        key = _key(security, asked)
        if _settled(session, key, today):
            continue
        if known:
            isins.append((security.id, key, isin))
        elif (day := _bill_day(security)) is not None:
            if _below_face(session, security, day):
                bills.append((security.id, key, day))
        elif LIKE_A_BOND.fullmatch(asked):
            symbols.append((security.id, key, asked))
    _commit(session, report)

    for start in range(0, min(len(isins), MAX_MAPPINGS * ISINS_PER_REQUEST), ISINS_PER_REQUEST):
        batch = isins[start : start + ISINS_PER_REQUEST]
        try:
            answers = by_isin(post, [isin for _, _, isin in batch])
        except _TooManyRequests:
            break
        except Exception as e:  # never fails the refresh; asked again the next day
            failed([key for _, key, _ in batch], e)
        else:
            for (security_id, key, _), is_bond in zip(batch, answers, strict=True):
                if isinstance(is_bond, BondLookupError):
                    failed([key], is_bond)
                    continue
                note(key, is_bond)
                if is_bond:
                    _keep(session, security_id, report)
        _commit(session, report)

    for security_id, key, day in bills:
        try:
            cusip = bill_maturing(get, day)
        except Exception as e:
            failed([key], e)
            if isinstance(e, urllib.error.HTTPError):
                e.close()  # a temp file wrapper: warns when left open
        else:
            note(key, True if cusip else None)
            if cusip:
                _keep(session, security_id, report, cusip)
        _commit(session, report)

    sent = 0

    def counted(path: str, body: Any) -> Any:
        nonlocal sent
        sent += 1
        return post(path, body)

    for security_id, key, symbol in symbols:
        if sent + FILTERS_PER_SYMBOL > MAX_FILTERS:
            break
        try:
            is_bond = by_symbol(counted, symbol)
        except _TooManyRequests:
            break
        except Exception as e:
            failed([key], e)
        else:
            note(key, is_bond)
            if is_bond:
                _keep(session, security_id, report)
        _commit(session, report)
