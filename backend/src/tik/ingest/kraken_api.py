"""`tik fetch kraken`: the full ledger from Kraken's API, written as a normal Ledgers export.

Kraken's export UI can't start before the account's first day as it shows it in local time, so
rows of the day before in UTC fall outside every export. The API's Ledgers endpoint has the
whole history. A read-only key ("Query ledger entries" only) is read from the environment or
the repo's gitignored `.env` (KRAKEN_API_KEY, KRAKEN_PRIVATE_KEY). The entries are written in the
export's own CSV format, under the data directory, and imported like any export: same txids (so
rows already imported are recognised), the same asset and wallet names the export uses, and
every parser and balance-chain check. The API names differ, so they are mapped:
`XXBT`/`XETH` -> `BTC`/`ETH`; `XETH.F` -> `ETH` in the `earn / liquid` wallet; `staking` ->
`earn`/`reward`; `transfer`/`autoallocation` -> `earn`/`autoallocation`; `KFEE` -> `FEE`.
An entry this mapping doesn't know fails loudly rather than being guessed.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from tik.importers.kraken import HEADER, LOCAL_TZ

API = "https://api.kraken.com"
LEDGERS = "/0/private/Ledgers"
PAGE_PAUSE = 2.0  # seconds between pages: the private API's call counter decays slowly
RATE_LIMITED = "EAPI:Rate limit exceeded"
RETRIES, BACKOFF = 5, 15.0  # on a rate limit: wait and ask for the same page again
SPOT, EARN = "spot / main", "earn / liquid"
ASSETS = {  # API asset -> (export asset, wallet)
    "XXBT": ("BTC", SPOT),
    "XETH": ("ETH", SPOT),
    "XETH.F": ("ETH", EARN),
    "USD.HOLD": ("USD.HOLD", SPOT),
    "KFEE": ("FEE", SPOT),
    # Only names whose meaning is known; anything else (e.g. ZUSD, a separate balance from
    # USD.HOLD, or XBT.M, an earn balance) fails loudly until checked.
}
TYPES = {  # (API type, subtype) -> (export type, subtype)
    ("deposit", ""): ("deposit", ""),
    ("withdrawal", ""): ("withdrawal", ""),
    ("spend", ""): ("spend", ""),
    ("receive", ""): ("receive", ""),
    ("staking", ""): ("earn", "reward"),
    ("transfer", "autoallocation"): ("earn", "autoallocation"),
}

Post = Callable[[str, dict[str, str]], dict[str, Any]]


class KrakenApiError(RuntimeError):
    """`codes` are Kraken's own error codes (`EAPI:Invalid key`), the only part of its answer
    the error log keeps."""

    def __init__(self, message: str, codes: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.codes = codes


def read_env(env_file: Path, names: tuple[str, ...]) -> dict[str, str]:
    """Secrets by name: from the environment, else from `.env` ("" when neither has one)."""
    values = {k: os.environ.get(k, "") for k in names}
    if not all(values.values()) and env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            name, sep, value = line.strip().removeprefix("export ").partition("=")
            value = value.split(" #", 1)[0].strip().strip("'\"")  # an inline comment
            if sep and name.strip() in values and not values[name.strip()]:
                values[name.strip()] = value
    return values


def read_keys(env_file: Path) -> tuple[str, str]:
    """The API key and private key: from the environment, else from `.env`."""
    values = read_env(env_file, ("KRAKEN_API_KEY", "KRAKEN_PRIVATE_KEY"))
    if not all(values.values()):
        raise KrakenApiError(
            f"set KRAKEN_API_KEY and KRAKEN_PRIVATE_KEY (in {env_file} or the environment): "
            "a read-only Kraken API key with only 'Query ledger entries'"
        )
    return values["KRAKEN_API_KEY"], values["KRAKEN_PRIVATE_KEY"]


def signed_post(key: str, secret: str) -> Post:
    """Kraken's private API call: HMAC-SHA512 of the path and SHA256(nonce + body)."""

    try:
        signing_key = base64.b64decode(secret, validate=True)
    except ValueError as e:
        raise KrakenApiError("KRAKEN_PRIVATE_KEY isn't valid base64: check the copied key") from e

    def post(path: str, data: dict[str, str]) -> dict[str, Any]:
        data = {**data, "nonce": str(time.time_ns() // 1000)}
        body = urllib.parse.urlencode(data)
        digest = hashlib.sha256((data["nonce"] + body).encode()).digest()
        mac = hmac.new(signing_key, path.encode() + digest, hashlib.sha512)
        request = urllib.request.Request(
            API + path,
            body.encode(),
            {
                "API-Key": key,
                "API-Sign": base64.b64encode(mac.digest()).decode(),
                "User-Agent": "tik",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                parsed: dict[str, Any] = json.load(response)
        except urllib.error.HTTPError as e:  # its message never includes the request
            e.close()  # an unclosed HTTPError warns (ResourceWarning) when collected
            raise KrakenApiError(f"Kraken answered HTTP {e.code}", (f"http:{e.code}",)) from None
        except urllib.error.URLError as e:
            raise KrakenApiError(f"can't reach Kraken ({type(e.reason).__name__})") from None
        except ValueError as e:  # not JSON (an outage page); never echoes the request
            raise KrakenApiError(f"Kraken's answer wasn't JSON ({type(e).__name__})") from e
        if parsed.get("error"):
            raise KrakenApiError(
                "Kraken: " + "; ".join(parsed["error"]),
                tuple(str(c) for c in parsed["error"]),
            )
        if "result" not in parsed:
            raise KrakenApiError("Kraken's answer has no result")
        return parsed

    return post


def fetch_ledger(
    post: Post,
    pause: float = PAGE_PAUSE,
    backoff: float = BACKOFF,
    now: Callable[[], float] = time.time,
) -> dict[str, dict[str, Any]]:
    """Every ledger entry, by its id (the export's txid), page by page, newest first. Every call
    asks for the same window, up to the moment the fetch began, so an entry posted meanwhile (a
    staking reward) can't shift the offsets; and a page that adds nothing new ends it either
    way."""
    entries: dict[str, dict[str, Any]] = {}
    end = f"{now():.4f}"
    while True:
        result = _page(post, {"ofs": str(len(entries)), "end": end}, backoff)
        page = result["ledger"]
        before = len(entries)
        entries.update(page)
        if not page or len(entries) == before or len(entries) >= int(result["count"]):
            return entries
        time.sleep(pause)


def _page(post: Post, data: dict[str, str], backoff: float) -> dict[str, Any]:
    for attempt in range(RETRIES + 1):
        try:
            result: dict[str, Any] = post(LEDGERS, data)["result"]
            return result
        except KrakenApiError as e:
            if RATE_LIMITED not in str(e) or attempt == RETRIES:
                raise
            time.sleep(backoff * (attempt + 1))
    raise AssertionError("unreachable")  # pragma: no cover


def _time(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-2]


def to_export(entries: dict[str, dict[str, Any]], today: date) -> tuple[str, str]:
    """(file name, CSV text) in the Ledgers export's format; the name carries the period, from
    the first entry's day in Israel to `today`, as the export's own name does."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(HEADER)
    ordered = sorted(entries.items(), key=lambda item: (float(item[1]["time"]), item[0]))
    for txid, e in ordered:
        if e["asset"] not in ASSETS:
            raise KrakenApiError(f"{txid}: asset {e['asset']!r} isn't mapped yet")
        kind = (e["type"], e.get("subtype") or "")
        if kind not in TYPES:
            raise KrakenApiError(f"{txid}: entry type {kind} isn't mapped yet")
        asset, wallet = ASSETS[e["asset"]]
        export_type, subtype = TYPES[kind]
        writer.writerow([
            txid, e["refid"], _time(float(e["time"])), export_type, subtype,
            e.get("aclass", "currency"), "", asset, wallet, e["amount"], e["fee"], e["balance"],
            "", "", "", asset if Decimal(e["fee"]) else "",
        ])  # fmt: skip
    first = min(
        (datetime.fromtimestamp(float(e["time"]), UTC).astimezone(LOCAL_TZ).date()
         for e in entries.values()),
        default=today,
    )  # fmt: skip
    return f"kraken-spot-ledgers-{first.isoformat()}-{today.isoformat()}.csv", out.getvalue()
