"""`tik fetch kraken`: the API ledger written as an export, with no network (a fake API)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import urllib.error
import urllib.parse
from datetime import date
from decimal import Decimal as D
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from tik.cli import main
from tik.config import get_settings
from tik.db.models import Transaction
from tik.db.session import open_database
from tik.importers.base import ReportFile
from tik.importers.detect import parse_file
from tik.ingest import kraken_api
from tik.ingest.kraken_api import KrakenApiError, fetch_ledger, read_keys, signed_post, to_export

# Invented entries in the API's own names: a card deposit and a BTC buy on 10/05 late in UTC
# (already the 11th in Israel), ETH moved to and from staking, a reward, and a fee credit.
ENTRIES: dict[str, dict[str, Any]] = {
    "L1": {"refid": "R1", "time": 1683758400.1, "type": "deposit", "subtype": "",
           "aclass": "currency", "asset": "USD.HOLD", "amount": "100.0000", "fee": "4.0000",
           "balance": "96.0000"},
    "L2": {"refid": "R2", "time": 1683758460.2, "type": "spend", "subtype": "",
           "aclass": "currency", "asset": "USD.HOLD", "amount": "-96.0000", "fee": "0.0000",
           "balance": "0.0000"},
    "L3": {"refid": "R2", "time": 1683758460.2, "type": "receive", "subtype": "",
           "aclass": "currency", "asset": "XXBT", "amount": "0.0050000000", "fee": "0.0000000000",
           "balance": "0.0050000000"},
    "L4": {"refid": "R3", "time": 1683790400.0, "type": "deposit", "subtype": "",
           "aclass": "currency", "asset": "USD.HOLD", "amount": "50.0000", "fee": "0.0000",
           "balance": "50.0000"},
    "L5": {"refid": "R4", "time": 1683790460.0, "type": "spend", "subtype": "",
           "aclass": "currency", "asset": "USD.HOLD", "amount": "-50.0000", "fee": "0.0000",
           "balance": "0.0000"},
    "L6": {"refid": "R4", "time": 1683790460.0, "type": "receive", "subtype": "",
           "aclass": "currency", "asset": "XETH", "amount": "0.0400000000", "fee": "0.0000000000",
           "balance": "0.0400000000"},
    "L7": {"refid": "R5", "time": 1683890400.0, "type": "transfer", "subtype": "autoallocation",
           "aclass": "currency", "asset": "XETH", "amount": "-0.0400000000",
           "fee": "0.0000000000", "balance": "0.0000000000"},
    "L8": {"refid": "R5", "time": 1683890400.0, "type": "transfer", "subtype": "autoallocation",
           "aclass": "currency", "asset": "XETH.F", "amount": "0.0400000000",
           "fee": "0.0000000000", "balance": "0.0400000000"},
    "L9": {"refid": "R6", "time": 1684390400.0, "type": "staking", "subtype": "",
           "aclass": "currency", "asset": "XETH.F", "amount": "0.0001000000",
           "fee": "0.0000000000", "balance": "0.0401000000"},
    "L10": {"refid": "R7", "time": 1683758400.0, "type": "deposit", "subtype": "",
            "aclass": "currency", "asset": "KFEE", "amount": "500.00", "fee": "0.00",
            "balance": "500.00"},
}  # fmt: skip


def test_to_export_is_a_ledgers_export_the_parser_reads() -> None:
    name, text = to_export(ENTRIES, date(2026, 11, 7))
    assert name == "kraken-spot-ledgers-2023-05-11-2026-11-07.csv"  # Israel's day of the first
    result = parse_file(ReportFile(name, text.encode()), [])
    assert (result.period_from, result.period_to) == (date(2023, 5, 11), date(2026, 11, 7))
    assert result.warnings == ["1 FEE-credit row(s) skipped (no value)"]
    by_id = {t.external_id: t for t in result.transactions}
    assert by_id["L1"].amount_ccy == D(96)  # the deposit net of its card fee
    buy = by_id["L3"]
    assert (buy.raw_action, buy.quantity, buy.amount_ccy) == ("receive", D("0.005"), D(-96))
    reward = by_id["L9"]
    assert (reward.raw_action, reward.raw_description) == ("earn", "reward")
    assert reward.raw["wallet"] == "earn / liquid" and reward.raw["asset"] == "ETH"
    moves = [by_id["L7"], by_id["L8"]]
    assert [(t.raw_description, t.raw["wallet"]) for t in moves] == [
        ("autoallocation", "spot / main"),
        ("autoallocation", "earn / liquid"),
    ]


@pytest.mark.parametrize(
    ("change", "message"),
    [({"asset": "SOL"}, "asset 'SOL' isn't mapped"),
     ({"asset": "ZUSD"}, "asset 'ZUSD' isn't mapped"),
     ({"type": "margin"}, "entry type \\('margin', ''\\) isn't mapped")],
)  # fmt: skip
def test_unknown_entries_fail_loudly(change: dict[str, str], message: str) -> None:
    with pytest.raises(KrakenApiError, match=message):
        to_export({"L1": {**ENTRIES["L1"], **change}}, date(2026, 11, 7))


def test_fetch_ledger_pages() -> None:
    items = list(ENTRIES.items())
    calls: list[dict[str, str]] = []

    def post(path: str, data: dict[str, str]) -> dict[str, Any]:
        calls.append(data)
        ofs = int(data["ofs"])
        return {"result": {"count": len(items), "ledger": dict(items[ofs : ofs + 4])}}

    assert fetch_ledger(post, pause=0) == ENTRIES
    assert [c["ofs"] for c in calls] == ["0", "4", "8"]


def test_read_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KRAKEN_API_KEY", raising=False)
    monkeypatch.delenv("KRAKEN_PRIVATE_KEY", raising=False)
    env = tmp_path / ".env"
    with pytest.raises(KrakenApiError, match="Query ledger entries"):
        read_keys(env)
    env.write_text("# keys\nKRAKEN_API_KEY='k1'\nKRAKEN_PRIVATE_KEY=\"s1\"\nOTHER=x\n")
    assert read_keys(env) == ("k1", "s1")
    monkeypatch.setenv("KRAKEN_API_KEY", "k2")
    monkeypatch.setenv("KRAKEN_PRIVATE_KEY", "s2")
    assert read_keys(env) == ("k2", "s2")  # the environment wins


class Response(io.BytesIO):
    def __enter__(self) -> Response:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def test_signed_post(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = base64.b64encode(b"invented secret").decode()
    seen: dict[str, Any] = {}

    def urlopen(request: Any, timeout: float) -> Response:
        seen["request"] = request
        return Response(json.dumps(seen.pop("reply")).encode())

    monkeypatch.setattr(kraken_api.urllib.request, "urlopen", urlopen)
    seen["reply"] = {"error": [], "result": {"count": 0, "ledger": {}}}
    post = signed_post("key", secret)
    assert post("/0/private/Ledgers", {"ofs": "0"})["result"]["count"] == 0
    request = seen["request"]
    body = request.data.decode()
    nonce = urllib.parse.parse_qs(body)["nonce"][0]
    digest = hashlib.sha256((nonce + body).encode()).digest()
    expected = hmac.new(base64.b64decode(secret), b"/0/private/Ledgers" + digest, hashlib.sha512)
    assert request.get_header("Api-sign") == base64.b64encode(expected.digest()).decode()
    assert request.get_header("Api-key") == "key"
    seen["reply"] = {"error": ["EAPI:Invalid key"]}
    with pytest.raises(KrakenApiError, match="EAPI:Invalid key"):
        post("/0/private/Ledgers", {"ofs": "0"})


def test_fetch_command(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(kraken_api, "read_keys", lambda env: ("k", "s"))
    monkeypatch.setattr(
        kraken_api, "signed_post",
        lambda key, secret: lambda path, data: {"result": {"count": len(ENTRIES),
                                                           "ledger": ENTRIES}},
    )  # fmt: skip
    monkeypatch.setattr("builtins.input", lambda q: "y")  # create the portfolio, commit
    assert main(["fetch", "kraken", "--portfolio", "Portfolio"]) == 0
    out = capsys.readouterr().out
    assert "10 entries" in out and "saved as" in out and "committed" in out
    db = open_database(get_settings())
    with db.sessions() as s:
        # 2 deposits, 2 buys (one per pair), 2 moves to staking, 1 reward; the fee credit skipped
        assert s.scalar(select(func.count()).select_from(Transaction)) == 7
    db.close()
    assert main(["fetch", "kraken", "--portfolio", "Portfolio", "--yes"]) == 0  # nothing new: no-op
    assert "already imported" in capsys.readouterr().out

    # A new entry: only adds rows to the account connected above, so nothing is asked.
    def no_question(question: str) -> str:
        raise AssertionError(f"asked: {question}")

    monkeypatch.setattr("builtins.input", no_question)
    newest = max(float(e["time"]) for e in ENTRIES.values())
    reward = {**ENTRIES["L4"], "refid": "R90", "time": newest + 60, "amount": "7.0000",
              "balance": "7.0000"}  # fmt: skip
    grown = {**ENTRIES, "L90": reward}
    monkeypatch.setattr(
        kraken_api, "signed_post",
        lambda key, secret: lambda path, data: {"result": {"count": len(grown), "ledger": grown}},
    )  # fmt: skip
    assert main(["fetch", "kraken", "--portfolio", "Portfolio"]) == 0
    assert "saved automatically" in capsys.readouterr().out

    # With the switch off it asks, and a refusal saves nothing.
    assert main(["accounts", "--portfolio", "Portfolio", "1", "--auto-save", "off"]) == 0
    grown["L91"] = {**reward, "refid": "R91", "time": newest + 120, "balance": "14.0000"}
    asked: list[str] = []
    monkeypatch.setattr("builtins.input", lambda q: asked.append(q) or "n")
    assert main(["fetch", "kraken", "--portfolio", "Portfolio"]) == 1
    assert asked == ["Commit? [y/N] "]
    db = open_database(get_settings())
    with db.sessions() as s:
        assert s.scalar(select(func.count()).select_from(Transaction)) == 8
    db.close()

    def failing(env: Path) -> tuple[str, str]:
        raise KrakenApiError("set KRAKEN_API_KEY")

    monkeypatch.setattr(kraken_api, "read_keys", failing)
    assert main(["fetch", "kraken", "--portfolio", "Portfolio"]) == 1
    assert "can't fetch: set KRAKEN_API_KEY" in capsys.readouterr().out


def test_an_entry_posted_while_paging_neither_loops_nor_shifts() -> None:
    """Newest first: a reward posted after the first page would shift every later offset.
    Every call asks for the window up to when the fetch began, so the new one stays out."""
    items = sorted(ENTRIES.items(), key=lambda kv: -float(kv[1]["time"]))
    late = ("L99", {**ENTRIES["L9"], "time": 1700000000.0})
    calls: list[dict[str, str]] = []

    def post(path: str, data: dict[str, str]) -> dict[str, Any]:
        calls.append(data)
        ledger = items if len(calls) == 1 else [late, *items]
        ledger = [(k, e) for k, e in ledger if float(e["time"]) < float(data["end"])]
        ofs = int(data["ofs"])
        return {"result": {"count": len(ledger), "ledger": dict(ledger[ofs : ofs + 4])}}

    assert fetch_ledger(post, pause=0, now=lambda: 1690000000.0) == ENTRIES
    assert len(calls) == 3 and {c["end"] for c in calls} == {"1690000000.0000"}

    def stuck(path: str, data: dict[str, str]) -> dict[str, Any]:  # a count that never fits
        return {"result": {"count": 99, "ledger": dict(items[:2])}}

    assert len(fetch_ledger(stuck, pause=0)) == 2  # a page with nothing new ends it
    assert fetch_ledger(lambda path, data: {"result": {"count": 0, "ledger": {}}}, pause=0) == {}


def test_rate_limits_are_waited_out() -> None:
    answers: list[Any] = [KrakenApiError("Kraken: EAPI:Rate limit exceeded"),
                          {"result": {"count": 1, "ledger": {"L1": ENTRIES["L1"]}}}]  # fmt: skip

    def post(path: str, data: dict[str, str]) -> dict[str, Any]:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer  # type: ignore[no-any-return]

    assert list(fetch_ledger(post, pause=0, backoff=0)) == ["L1"]

    def denied(path: str, data: dict[str, str]) -> dict[str, Any]:
        raise KrakenApiError("Kraken: EGeneral:Permission denied")

    with pytest.raises(KrakenApiError, match="Permission denied"):
        fetch_ledger(denied, pause=0, backoff=0)


def test_bad_answers_and_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with pytest.raises(KrakenApiError, match="isn't valid base64"):
        signed_post("key", "not base64!")
    replies = [b"<html>down</html>", json.dumps({"error": []}).encode()]
    monkeypatch.setattr(kraken_api.urllib.request, "urlopen",
                        lambda request, timeout: Response(replies.pop(0)))  # fmt: skip
    post = signed_post("key", base64.b64encode(b"s").decode())
    with pytest.raises(KrakenApiError, match="wasn't JSON"):
        post("/0/private/Ledgers", {})
    with pytest.raises(KrakenApiError, match="no result"):
        post("/0/private/Ledgers", {})
    monkeypatch.delenv("KRAKEN_API_KEY", raising=False)
    monkeypatch.delenv("KRAKEN_PRIVATE_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text("export KRAKEN_API_KEY=k3 # the read-only key\nKRAKEN_PRIVATE_KEY=s3\n")
    assert read_keys(env) == ("k3", "s3")


@pytest.mark.parametrize("code", [403, 503])
def test_an_http_error_is_closed_and_named(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    closed: list[bool] = []

    class Answer(urllib.error.HTTPError):
        def close(self) -> None:
            closed.append(True)
            super().close()

    def urlopen(request: Any, timeout: float) -> Response:
        raise Answer(request.full_url, code, "refused", Message(), io.BytesIO(b"secret page"))

    monkeypatch.setattr(kraken_api.urllib.request, "urlopen", urlopen)
    post = signed_post("key", base64.b64encode(b"s").decode())
    with pytest.raises(KrakenApiError, match=f"^Kraken answered HTTP {code}$") as raised:
        post("/0/private/Ledgers", {})
    assert raised.value.codes == (f"http:{code}",)
    assert closed == [True]
    assert raised.value.__cause__ is None and raised.value.__suppress_context__


def test_an_unreachable_kraken_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    def urlopen(request: Any, timeout: float) -> Response:
        raise urllib.error.URLError(TimeoutError("timed out"))

    monkeypatch.setattr(kraken_api.urllib.request, "urlopen", urlopen)
    post = signed_post("key", base64.b64encode(b"s").decode())
    with pytest.raises(KrakenApiError, match=r"^can't reach Kraken \(TimeoutError\)$"):
        post("/0/private/Ledgers", {})
