"""Default tickers for foreign funds, read from the reports that bought them (Excellence,
Interactive Brokers).

Excellence names a foreign fund Bloomberg-style ("VUSD LN", "VGWL GY"), and when the name is a
long one ("VANGUARD ...") its FX fee instrument still carries the code ("ע.מטחVUSD LN"); the parser
folds that fee row into the buy's raw row. The exchange code maps to Yahoo's suffix. Like the
catalog's, such a default is checked against report prices on refresh, and a ticker set with
`tik ticker` overrides it. Read from stored rows, so securities imported earlier get one too.

Interactive Brokers' trades name the symbol and its listing exchange ("LSEETF"), which maps to
Yahoo's suffix the same way.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tik.access import is_invented
from tik.db.enums import PriceUnit, TransactionType
from tik.db.models import Account, Portfolio, Security, Transaction
from tik.marketdata import prices

# Bloomberg exchange code -> Yahoo suffix (the ones a foreign fund at an Israeli broker uses).
EXCHANGES = {
    "LN": ".L",  # London
    "GY": ".DE",  # Xetra
    "GR": ".DE",
    "NA": ".AS",  # Amsterdam
    "FP": ".PA",  # Paris
    "IM": ".MI",  # Milan
    "SW": ".SW",  # Swiss
    "US": "",
}
# Interactive Brokers listing exchange -> Yahoo suffix.
IBKR_EXCHANGES = {
    "LSEETF": ".L",
    "LSE": ".L",
    "NYSE": "",
    "NASDAQ": "",
    "ARCA": "",
    "BATS": "",
}
_CODE = r"([A-Z][A-Z0-9]{1,5}) ([A-Z]{2})"
_NAME = re.compile(rf"^{_CODE}$")
_FEE = re.compile(rf"^ע\.מטח{_CODE}$")
NAME_COLUMN = "שם נייר"


def _yahoo(symbol: str, exchange: str) -> str | None:
    suffix = EXCHANGES.get(exchange)
    return None if suffix is None else f"{symbol}{suffix}"


def from_name(name: str | None) -> str | None:
    match = _NAME.match((name or "").strip())
    return _yahoo(*match.groups()) if match else None


def _ibkr_ticker(trade: Transaction) -> str | None:
    raw = trade.raw_json or {}
    suffix = IBKR_EXCHANGES.get(str(raw.get("listingExchange")))
    return f"{raw['symbol']}{suffix}" if raw.get("symbol") and suffix is not None else None


def _fee_names(trade: Transaction) -> list[str]:
    """The security names on the FX fee rows folded into the trade."""
    return [
        str(v)
        for k, v in (trade.raw_json or {}).items()
        if k.startswith("commission") and k.endswith(f".{NAME_COLUMN}")
    ]


def report_ticker(session: Session, security: Security) -> str | None:
    """The fund's ticker from its name, else from the FX fee rows folded into its trades: only
    from a trade that was its account's only trade in that currency that day, so the fee can't
    be another fund's."""
    return report_tickers(session, [security])[security.id]


def report_tickers(session: Session, securities: Iterable[Security]) -> dict[int, str | None]:
    """`report_ticker` for many securities in a fixed number of queries, by security id. The demo's
    trades name a ticker only where no real portfolio's do."""
    found: dict[int, str | None] = {}
    rest: list[Security] = []
    for security in securities:
        if security.price_unit is PriceUnit.CRYPTO or security.currency == "ILS":
            found[security.id] = None
        elif (ticker := from_name(security.name)) is not None:
            found[security.id] = ticker
        else:
            rest.append(security)
    if not rest:
        return found
    trades = list(
        session.scalars(
            select(Transaction).where(Transaction.security_id.in_([s.id for s in rest]))
        )
    )
    # How many trades each (account, day, currency) has: a fee row is the fund's only when its
    # trade was the only one. Asked only for the trades whose fee row could name the fund.
    candidates = [t for t in trades if _ibkr_ticker(t) is None and len(_fee_names(t)) == 1]
    counts: dict[tuple[int, date, str], int] = {}
    if candidates:
        counts = {
            (account_id, day, currency): n
            for account_id, day, currency, n in session.execute(
                select(Transaction.account_id, Transaction.value_date, Transaction.currency,
                       func.count())
                .where(
                    Transaction.account_id.in_({t.account_id for t in candidates}),
                    Transaction.value_date.in_({t.value_date for t in candidates}),
                    Transaction.type.in_((TransactionType.BUY, TransactionType.SELL)),
                )
                .group_by(Transaction.account_id, Transaction.value_date, Transaction.currency)
            )
        }  # fmt: skip
    invented = set(session.scalars(select(Account.id).join(Portfolio).where(is_invented())))
    real: dict[int, Counter[str]] = {s.id: Counter() for s in rest}
    demo: dict[int, Counter[str]] = {s.id: Counter() for s in rest}
    for t in trades:
        assert t.security_id is not None
        seen = demo if t.account_id in invented else real
        if (ticker := _ibkr_ticker(t)) is not None:
            seen[t.security_id][ticker] += 1
            continue
        fees = _fee_names(t)
        alone = counts.get((t.account_id, t.value_date, t.currency), 0) == 1
        match = _FEE.match(fees[0].strip()) if len(fees) == 1 and alone else None
        if match and (ticker := _yahoo(*match.groups())) is not None:
            seen[t.security_id][ticker] += 1
    for security in rest:
        tickers = real[security.id] or demo[security.id]
        found[security.id] = next(iter(tickers)) if len(tickers) == 1 else None
    return found


def default_ticker(session: Session, security: Security) -> str | None:
    """The ticker a security is priced by when nothing is set against it: its own, the catalog's
    or the default (`prices.ticker_for`), else the one its reports name, else the one the refresh
    job found and checked (old#547)."""
    return default_tickers(session, [security])[security.id]


def default_tickers(session: Session, securities: Iterable[Security]) -> dict[int, str | None]:
    """`default_ticker` for many securities in a fixed number of queries, by security id. The one
    place that fixes the order."""
    known = {s: prices.ticker_for(s) for s in securities}
    reported = report_tickers(session, [s for s, ticker in known.items() if not ticker])
    return {s.id: ticker or reported[s.id] or s.found_ticker for s, ticker in known.items()}
