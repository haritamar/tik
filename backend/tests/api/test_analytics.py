"""Analytics and Data Health over the API, on synthetic accounts."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from tik.analytics.allocation import Holding
from tik.analytics.flows import AccountData
from tik.analytics.market import Market
from tik.analytics.periods import period_return
from tik.api import figures_cache
from tik.api.main import create_app
from tik.api.routes import analytics
from tik.config import get_settings
from tik.db.enums import (
    AccountKind,
    CashModel,
    FxSource,
    ImportStatus,
    Institution,
    PriceSource,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.models import (
    Account,
    AnalyticsCache,
    FundMetadata,
    FxRate,
    HoldingsSnapshot,
    Import,
    Price,
    Security,
    Transaction,
)
from tik.ingest.staging import ImportService
from tik.reconcile.transfers import confirm_pair

from ..analytics.helpers import PRICES, Book, flat_cpi
from ..test_followups import two_accounts
from .test_routes import database, error

# On Postgres the stored figures stay on here, each response checked against a fresh computation
# (old#541; conftest's `no_stored_figures`): a write the data version misses would fail a test.
pytestmark = pytest.mark.stored_figures

END = {"end": "2025-06-30"}


def build(client: TestClient, eod_as_of: str) -> tuple[Account, Account]:
    portfolio = client.post("/api/portfolios", json={"name": "Dana"}).json()
    with database(client).sessions() as session:
        svc = ImportService(session, get_settings(), portfolio["id"], today=date(2026, 11, 1))
        otsar, exc = two_accounts(svc, eod_as_of)
        day = date(2024, 12, 1)
        securities = list(session.scalars(select(Security)))
        for sec in securities:  # what a report didn't say: the market data job would know
            sec.currency = sec.currency or "USD"
        while day <= date(2025, 7, 31):  # flat prices and rates, every day
            session.add(FxRate(currency="USD", date=day, source=FxSource.BOI, rate_to_ils=D(4)))
            for sec in securities:
                if sec.kind is not SecurityKind.CASH:
                    session.add(Price(security_id=sec.id, date=day, source=PriceSource.MANUAL,
                                      close=D(100), currency=sec.currency,
                                      unit=sec.price_unit))  # fmt: skip
            day += timedelta(days=1)
        session.commit()
    return otsar, exc


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        with database(c).sessions() as session:
            flat_cpi(session)
            session.commit()
        yield c


@pytest.fixture
def accounts(client: TestClient) -> tuple[Account, Account]:
    return build(client, "30/06/2025")


@pytest.mark.postgres
def test_summary(client: TestClient, accounts: tuple[Account, Account]) -> None:
    otsar, exc = accounts
    out = client.get("/api/analytics/summary", params=END).json()
    assert (out["end"], out["currency"], out["view"]) == ("2025-06-30", "ILS", "net")
    assert [line["account_id"] for line in out["lines"]] == [otsar.id, exc.id]
    line = out["lines"][0]
    assert isinstance(line["value"], str) and line["nominal"]["days"] > 0
    assert out["total"]["account_id"] is None and out["total"]["name"].startswith("Total")
    assert out["group_totals"] == [] and out["problems"] == []
    assert [x["group"] for x in out["lines"]] == ["investments", "investments"]
    assert out["total"]["group"] is None and line["this_year"] is not None
    assert out["total"]["share"] == 1 and abs(sum(x["share"] for x in out["lines"]) - 1) < 1e-9
    assert all(x["valued_to"] is None for x in out["lines"])
    year = out["total"]["this_year"]
    assert (year["start"], year["end"]) == ("2025-01-01", "2025-06-30")
    assert D(year["opening"]) + D(year["deposits"]) + D(year["gain"]) == D(year["closing"])
    assert D(year["closing"]) == D(out["total"]["value"])
    assert D(year["change"]) == D(year["deposits"]) + D(year["gain"])
    retired = client.patch(f"/api/accounts/{exc.id}", json={"portfolio_group": "retirement"})
    assert retired.status_code == 200
    both = client.get("/api/analytics/summary", params=END).json()
    assert [g["name"].split(",")[0] for g in both["group_totals"]] == [
        "Investments total", "Retirement total"
    ]  # fmt: skip
    assert [g["group"] for g in both["group_totals"]] == ["investments", "retirement"]
    assert all(g["this_year"] is not None for g in both["group_totals"])
    one = client.get("/api/analytics/summary", params=END | {"group": "retirement"}).json()
    assert [line["account_id"] for line in one["lines"]] == [exc.id]
    error(client.get("/api/analytics/summary", params={"currency": "usd"}), 422,
          "invalid_request")  # fmt: skip


@pytest.mark.postgres
def test_returns_costs_and_allocation(
    client: TestClient, accounts: tuple[Account, Account]
) -> None:
    otsar, exc = accounts
    years = client.get("/api/analytics/returns", params=END).json()
    assert years["by"] == "year"
    scopes = {row["account_id"] for row in years["rows"]}
    assert scopes == {otsar.id, exc.id, None} and years["problems"] == []
    assert years["end"] == "2025-06-30"
    assert [row["account_id"] for row in years["all_time"]] == [otsar.id, exc.id, None]
    assert all(
        set(row["twr"]) == {"rate", "annualized", "days", "cumulative"} for row in years["all_time"]
    )
    for row in years["rows"]:
        assert row["start"].startswith("2025") and set(row["mwr"]) == {
            "rate",
            "annualized",
            "days",
            "cumulative",
        }
    only = client.get("/api/analytics/returns", params=END | {"account_id": otsar.id}).json()
    assert {row["account_id"] for row in only["rows"]} == {otsar.id}
    security_id = held_security(client)
    yearly = {"by": "security", "yearly": "true"}
    one = client.get("/api/analytics/returns", params=END | yearly).json()
    assert (security_id, None) in [(r["security_id"], r["account_id"]) for r in one["rows"]]
    assert security_id in [r["security_id"] for r in one["all_time"]]  # the whole history
    inside = client.get("/api/analytics/returns", params=END | yearly | {"account_id": exc.id})
    assert {r["account_id"] for r in inside.json()["rows"]} <= {exc.id}
    by_security = client.get("/api/analytics/returns", params=END | {"by": "security"}).json()
    assert by_security["by"] == "security" and by_security["all_time"] == []
    assert all(row["security_id"] is not None for row in by_security["rows"])
    assert by_security["rows"] or by_security["problems"]

    costs = client.get("/api/analytics/costs", params=END).json()
    assert costs["currency"] == "ILS" and costs["rows"]
    row = costs["rows"][0]
    assert row["year"] == 2025 and isinstance(row["total"], str)
    assert [t["account_id"] for t in costs["totals"]] == [None] and costs["to_date"]

    held = client.get("/api/analytics/allocation", params={"day": "2025-06-30"}).json()
    assert held["day"] == "2025-06-30" and isinstance(held["total"], str)
    assert {h["account_id"] for h in held["holdings"]} <= {otsar.id, exc.id}
    assert D(held["exposure"]) + D(held["margin"]) == D(held["total"])
    assert sum(D(x["value"]) for x in held["by_currency"]) == D(held["exposure"])
    fx = held["by_currency_exposure"]  # the slices add up to the exposure, exactly
    assert sum(D(x["value"]) for x in fx) == D(held["exposure"])
    assert all(isinstance(x["estimated"], bool) for x in fx)
    assert all(x["key"] != "foreign" or D(x["value"]) > 0 for x in fx)
    assert all(abs(x["share"] - float(D(x["value"]) / D(held["exposure"]))) < 1e-9 for x in fx)
    assert {x["key"] for x in held["by_account"]} <= {str(otsar.id), str(exc.id)}
    for h in held["holdings"]:  # units and price: exact strings for securities, None for cash
        if h["security_id"] is None:
            assert h["quantity"] is None and h["price"] is None
        else:
            assert isinstance(h["quantity"], str) and isinstance(h["price"], str)
    weights = [h["weight"] for h in held["holdings"] if h["weight"] is not None]
    assert weights == [] or abs(sum(weights) - 1) < 1e-9
    eur = client.get("/api/analytics/allocation", params={"day": "2025-06-30", "currency": "EUR"})
    assert eur.json()["holdings"] == [] and eur.json()["problems"]  # no euro rates stored
    assert eur.json()["by_currency"] == [] and eur.json()["exposure"] == "0"
    assert eur.json()["by_currency_exposure"] == []


def test_stock_share_and_fund_fees(client: TestClient, accounts: tuple[Account, Account]) -> None:
    held = client.get("/api/analytics/allocation", params={"day": "2025-06-30"}).json()
    assert set(held["stocks"]) == {"share", "coverage"}
    assert all(
        {"stock_share", "stock_basis", "stock_estimated"} <= set(h) for h in held["holdings"]
    )
    costs = client.get("/api/analytics/costs", params=END).json()
    assert isinstance(costs["all_time"]["funds_without_fee"], list)
    assert {"fund_fees", "fund_fees_state", "total_is_minimum"} <= set(costs["rows"][0])
    # Give every held security a manual stock share of 50% and a 1% fee: the share is 50% of
    # what has a figure, and the fees are positive and part of the total.
    ids = {h["security_id"] for h in held["holdings"] if h["security_id"] is not None}
    with database(client).sessions() as session:
        for sid in ids:
            sec = session.get(Security, sid)
            assert sec is not None
            sec.kind = SecurityKind.ETF
            session.add(FundMetadata(security_id=sid, equity_exposure_pct=D(50), ter_pct=D(1)))
        session.commit()
    held = client.get("/api/analytics/allocation", params={"day": "2025-06-30"}).json()
    for h in held["holdings"]:
        if h["security_id"] is not None:
            assert (h["stock_share"], h["stock_basis"], h["stock_estimated"]) == (
                0.5,
                "manual",
                False,
            )
    by_account = {x["key"]: x for x in held["by_account"]}
    assert all(x["stock_coverage"] is not None for x in by_account.values())
    after = client.get("/api/analytics/costs", params=END).json()
    every = after["all_time"]
    assert every["funds_without_fee"] == []
    assert D(every["fund_fees"]) > 0
    assert D(every["total"]) == (
        D(costs["all_time"]["total"]) + D(every["fund_fees"])
    )  # the paid costs are unchanged; the fund fees are added
    assert after["to_date"]["pace"] is not None


@pytest.mark.postgres
def test_allocation_classes_regions_styles_managers_and_concentration(
    client: TestClient, accounts: tuple[Account, Account], monkeypatch: pytest.MonkeyPatch
) -> None:
    held = client.get("/api/analytics/allocation", params={"day": "2025-06-30"}).json()
    exposure = D(held["exposure"])
    assert exposure > 0
    for key in ("by_class", "by_region", "by_style", "by_manager"):
        assert sum(D(x["value"]) for x in held[key]) == exposure, key
    assert [x["key"] for x in held["by_class"]] == sorted(
        (x["key"] for x in held["by_class"]),
        key=[
            "stocks",
            "bonds",
            "money_market",
            "cash",
            "crypto",
            "commodities",
            "real_estate",
            "unclassified",
            "leverage",
        ].index,
    )  # the fixed order
    for h in held["holdings"]:
        assert sum(D(c["value"]) for c in h["classes"]) == D(h["value"])
        assert {"region", "style", "manager", "class_source", "class_estimated", "class_as_of",
                "manual"} <= set(h)  # fmt: skip
    conc = held["concentration"]
    assert set(conc) == {"lines", "diversified", "cash", "top5_share", "top10_share", "over"}
    assert len(conc["lines"]) <= 10
    # Tagging a held security changes its classes for the whole scope.
    sid = held_security(client)
    body = {"asset_class": "real_estate", "region": "europe"}
    assert client.put(f"/api/securities/{sid}/classification", json=body).status_code == 200
    after = client.get("/api/analytics/allocation", params={"day": "2025-06-30"}).json()
    mine = next(h for h in after["holdings"] if h["security_id"] == sid)
    assert [c["asset_class"] for c in mine["classes"]] == ["real_estate"]
    assert (mine["region"], mine["manual"], mine["class_source"]) == ("europe", True, "manual")
    assert "real_estate" in [x["key"] for x in after["by_class"]]
    assert (mine["stock_share"], mine["stock_basis"]) == (0.0, "manual")
    real = analytics.allocation  # add a loan: negative cash in an account

    def with_loan(*args: Any, **kw: Any) -> Any:
        found = real(*args, **kw)
        if found.holdings:
            found.holdings.append(Holding(found.holdings[0].account_id, None, "ILS", D(-5000)))
        return found

    monkeypatch.setattr(analytics, "allocation", with_loan)
    # A replaced computation isn't a write: the stored figures (Postgres) would still be served.
    monkeypatch.setattr("tik.api.figures_cache.token", lambda session: None)
    loan = client.get("/api/analytics/allocation", params={"day": "2025-06-30"}).json()
    assert D(loan["margin"]) < 0  # a real loan
    for key in ("by_class", "by_region", "by_style", "by_manager"):
        assert sum(D(x["value"]) for x in loan[key]) == D(loan["exposure"]), key
    eur = client.get("/api/analytics/allocation", params={"day": "2025-06-30", "currency": "EUR"})
    assert eur.json()["by_class"] == [] and eur.json()["concentration"]["lines"] == []


def held_security(client: TestClient) -> int:
    """A security the portfolio holds (not cash)."""
    held = client.get("/api/analytics/allocation", params={"day": "2025-06-30"}).json()
    return next(h["security_id"] for h in held["holdings"] if h["security_id"] is not None)


@pytest.mark.postgres
def test_value_series(client: TestClient, accounts: tuple[Account, Account]) -> None:
    otsar, _ = accounts
    monthly = client.get("/api/analytics/value-series", params=END).json()
    days = [p["day"] for p in monthly["points"]]
    assert days == sorted(days) and days[-1] == "2025-06-30"
    assert all(isinstance(p["contributions"], str) for p in monthly["points"])
    assert all(D(p["value"]) - D(p["contributions"]) == D(p["gain"]) for p in monthly["points"])
    daily = client.get("/api/analytics/value-series",
                       params=END | {"freq": "day", "start": "2025-06-01"}).json()  # fmt: skip
    assert len(daily["points"]) == 30
    weekly = client.get("/api/analytics/value-series",
                        params=END | {"freq": "week", "start": "2025-06-01"}).json()  # fmt: skip
    # Sundays 1, 8, 15, 22 and 29 June, then the last day.
    assert [p["day"] for p in weekly["points"]] == [
        "2025-06-01", "2025-06-08", "2025-06-15", "2025-06-22",
        "2025-06-29", "2025-06-30"]  # fmt: skip
    assert weekly["points"][-1] == daily["points"][-1]
    # No start: weeks from the first day, with no five-year limit as for days.
    assert (
        client.get("/api/analytics/value-series", params=END | {"freq": "week"}).status_code == 200
    )
    error(client.get("/api/analytics/value-series", params={"freq": "day"}), 422,
          "range_too_long")  # fmt: skip
    error(client.get("/api/analytics/value-series", params={"start": "2025-07-01", **END}), 422,
          "bad_range")  # fmt: skip
    eur = client.get("/api/analytics/value-series", params=END | {"currency": "EUR"}).json()
    assert eur["points"] == [] and eur["problems"]
    noa = client.post("/api/portfolios", json={"name": "Noa"}).json()
    resp = client.get("/api/analytics/value-series", params={"account_id": otsar.id},
                      headers={"X-Tik-Portfolio": str(noa["id"])})  # fmt: skip
    error(resp, 404, "account_not_found")


def test_a_securitys_return_inside_each_account(client: TestClient) -> None:
    """Hand-checked: 10 X bought in one account at 100 (10/06/2024), moved to the other on
    01/03/2025 at 130 (a confirmed pair), worth 117 on 30/06/2025. Inside the first account the
    transfer is money out (1,300): +30% over 264 days (XIRR, not annualized; TWR runs to the
    period's end, 385 days, so it is annualized); inside the second, money in:
    1,300 -> 1,170 = -10%. Across both the pair cancels: 1,000 -> 1,170 over 385 days."""
    with database(client).sessions() as session:
        b = Book(session)
        other = b.add_account("Other")
        x = b.security("1100004", PRICES)
        b.add(b.account, x, date(2024, 6, 10), TransactionType.BUY, "10", "-1000")
        b.add(b.account, x, date(2025, 3, 1), TransactionType.SECURITY_TRANSFER_OUT, "-10", "0")
        b.add(other, x, date(2025, 3, 1), TransactionType.SECURITY_TRANSFER_IN, "10", "0")
        out, inn = session.scalars(select(Transaction.id).where(Transaction.type.in_([
            TransactionType.SECURITY_TRANSFER_OUT, TransactionType.SECURITY_TRANSFER_IN,
        ])).order_by(Transaction.id)).all()  # fmt: skip
        confirm_pair(session, b.portfolio.id, out, inn)
        session.commit()
        bank, moved, sec = b.account.id, other.id, x.id

    def rows(**params: object) -> list[dict[str, object]]:
        q = {"by": "security", "end": "2025-06-30"} | params
        out = client.get("/api/analytics/returns", params=q).json()
        assert out["problems"] == []
        return out["rows"]  # type: ignore[no-any-return]

    def rates(row: dict[str, object]) -> tuple[object, ...]:
        mwr, twr = row["mwr"], row["twr"]
        return (row["account_id"], row["security_id"], row["start"], row["end"],
                mwr["rate"], mwr["annualized"], twr["rate"], twr["annualized"])  # type: ignore[index]  # fmt: skip

    (first,) = rows(account_id=bank)
    # TWR runs to the period's end (nothing held after the transfer), so it is annualized.
    first_twr = 1.3 ** (365 / 385) - 1
    assert rates(first) == (bank, sec, "2024-06-10", "2025-06-30", pytest.approx(0.3), False,
                            pytest.approx(first_twr), True)  # fmt: skip
    (second,) = rows(account_id=moved)
    assert rates(second) == (moved, sec, "2025-03-01", "2025-06-30", pytest.approx(-0.1), False,
                             pytest.approx(-0.1), False)  # fmt: skip
    (both,) = rows()
    across = 1.17 ** (365 / 385) - 1
    assert rates(both) == (None, sec, "2024-06-10", "2025-06-30", pytest.approx(across), True,
                           pytest.approx(across), True)  # fmt: skip
    # The second account only from 2025: no row for 2024, when it never held them.
    (moved_year,) = rows(account_id=moved, yearly="true")
    assert (moved_year["name"], moved_year["start"], moved_year["partial"]) == (
        "S1100004 2025", "2025-03-01", True)  # fmt: skip
    assert moved_year["mwr"]["rate"] == pytest.approx(-0.1)
    # Held at the end: gone from the account it left, held where it arrived and across both.
    assert (first["held_at_end"], second["held_at_end"], both["held_at_end"]) == (False, True, True)
    assert moved_year["held_at_end"] is True
    assert all(r["held_at_end"] is False for r in rows(account_id=bank, yearly="true"))
    # Each calendar year inside the first account: 1,000 -> 1,200; then 1,200 -> 1,300 out.
    years = rows(account_id=bank, yearly="true")
    assert [(r["name"], r["mwr"]["rate"], r["twr"]["rate"]) for r in years] == [  # type: ignore[index]
        ("S1100004 2024", pytest.approx(0.2), pytest.approx(0.2)),
        ("S1100004 2025", pytest.approx(1300 / 1200 - 1), pytest.approx(1300 / 1200 - 1)),
    ]


def test_incomplete_accounts_are_left_out(client: TestClient) -> None:
    _, exc = build(client, "10/07/2025")  # a gap before the holdings report
    out = client.get("/api/analytics/returns", params=END | {"account_id": exc.id}).json()
    assert out["rows"] == [] and len(out["problems"]) == 1


def test_an_incomplete_account_is_left_out_of_the_total(client: TestClient) -> None:
    otsar, exc = build(client, "10/07/2025")  # Excellence has a gap: it can't be computed
    out = client.get("/api/analytics/returns", params=END).json()
    assert out["left_out"] == [exc.id] and len(out["problems"]) == 1
    # The total is still there, over the one account that loads: never that account's row alone.
    assert {row["account_id"] for row in out["rows"]} == {otsar.id, None}
    assert [row["account_id"] for row in out["all_time"]] == [otsar.id, None]
    # Asking for the incomplete account alone is not a missing total.
    one = client.get("/api/analytics/returns", params=END | {"account_id": otsar.id}).json()
    assert one["left_out"] == [] and {r["account_id"] for r in one["rows"]} == {otsar.id}


def test_data_health_questions(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    otsar, exc = build(client, "10/07/2025")
    monkeypatch.setattr("tik.api.routes.datahealth._today", lambda: date(2025, 8, 11))
    health = {h["account_id"]: h for h in client.get("/api/health/accounts").json()}
    assert health[exc.id]["status"] == "fail" and health[otsar.id]["status"] in ("ok", "warning")
    assert health[exc.id]["missing"] == [{"start": "2025-07-01", "end": "2025-07-10"}]
    # Monthly, detected: data through 30/06 misses July's, due by 10/08.
    fresh = {
        k: health[exc.id][k]
        for k in (
            "data_as_of",
            "cadence",
            "cadence_is_default",
            "due_through",
            "due_by",
            "stale",
            "held_imports",
        )
    }
    assert fresh == {"data_as_of": "2025-06-30", "cadence": "monthly", "cadence_is_default": True,
                     "due_through": "2025-07-31", "due_by": "2025-08-10", "stale": True,
                     "held_imports": 0}  # fmt: skip
    client.patch(f"/api/accounts/{exc.id}", json={"report_cadence": "quarterly"})
    (exc_health,) = [h for h in client.get("/api/health/accounts").json()
                     if h["account_id"] == exc.id]  # fmt: skip
    assert (exc_health["cadence"], exc_health["cadence_is_default"]) == ("quarterly", False)
    assert (exc_health["due_through"], exc_health["due_by"], exc_health["stale"]) == (
        "2025-09-30", "2025-10-15", False
    )  # fmt: skip
    assert "Excellence" in health[exc.id]["label"] or health[exc.id]["label"]
    # Excellence's gap hides its opening: no arrival yet, nor "what happened?" (it may hold them).
    assert client.get("/api/health/transfers").json() == {
        "pairs": [], "cash_pairs": [], "arrivals": [], "unmatched": [], "answered": []}  # fmt: skip

    (quiet,) = client.get("/api/health/quiet").json()
    assert (quiet["start"], quiet["end"], quiet["last_trade"]) == (
        "2025-07-01", "2025-07-10", "2025-06-30"
    )  # fmt: skip
    assert "no transactions at all" in quiet["question"]
    body = {"account_id": exc.id, "start": "2025-07-02", "end": "2025-07-10"}
    error(client.post("/api/health/quiet", json=body), 409, "not_suggested")
    resp = client.post("/api/health/quiet", json=body | {"start": "2025-07-01"})
    assert resp.status_code == 204
    assert client.get("/api/health/quiet").json() == []
    (period,) = client.get("/api/health/quiet/confirmed").json()
    assert (period["account_id"], period["start"], period["end"]) == (
        exc.id, "2025-07-01", "2025-07-10")  # fmt: skip
    # Change the answer, then give it again.
    assert client.delete(f"/api/health/quiet/{period['id']}").status_code == 204
    assert len(client.get("/api/health/quiet").json()) == 1
    error(client.delete(f"/api/health/quiet/{period['id']}"), 404, "quiet_period_not_found")
    assert client.post("/api/health/quiet", json=body | {"start": "2025-07-01"}).status_code == 204

    (arrival,) = client.get("/api/health/transfers").json()["arrivals"]
    assert (arrival["sender_id"], arrival["account_id"], arrival["quantity"]) == (
        otsar.id, exc.id, "40"
    )  # fmt: skip
    assert "Did they move there?" in arrival["question"]
    bad = {"out_id": arrival["out_id"], "account_id": 999}
    error(client.post("/api/health/transfers/arrivals", json=bad), 404, "account_not_found")
    elsewhere = {"out_id": arrival["out_id"], "account_id": otsar.id}
    error(client.post("/api/health/transfers/arrivals", json=elsewhere), 409, "not_suggested")
    good = {"out_id": arrival["out_id"], "account_id": exc.id}
    assert client.post("/api/health/transfers/arrivals", json=good).status_code == 204
    assert client.get("/api/health/transfers").json()["arrivals"] == []
    transfers = client.get("/api/health/transfers").json()
    assert transfers["unmatched"] == []
    (answer,) = transfers["answered"]
    assert (answer["out_id"], answer["kind"], answer["account_id"], answer["quantity"]) == (
        arrival["out_id"], "arrival", exc.id, "40")  # fmt: skip
    # "Change answer": undo the arrival; the question returns; this time they were given away.
    undo_url = f"/api/health/transfers/answers/{arrival['out_id']}"
    assert client.delete(undo_url).status_code == 204
    (again,) = client.get("/api/health/transfers").json()["arrivals"]
    assert again == arrival | {"accounts": [exc.id]}
    given = {"out_id": arrival["out_id"], "outcome": "given"}
    assert client.post("/api/health/transfers/outcomes", json=given).status_code == 204
    transfers = client.get("/api/health/transfers").json()
    assert (transfers["arrivals"], transfers["unmatched"]) == ([], [])
    assert [(a["kind"], a["outcome"]) for a in transfers["answered"]] == [("outcome", "given")]
    error(client.post("/api/health/transfers/outcomes", json=given | {"outcome": "lost"}), 422,
          "invalid_request")  # fmt: skip
    error(client.post("/api/health/transfers/outcomes", json=given | {"out_id": 999}), 404,
          "transaction_not_found")  # fmt: skip
    assert client.delete(undo_url).status_code == 204
    error(client.delete(undo_url), 409, "not_answered")
    error(client.delete("/api/health/transfers/answers/999"), 404, "transaction_not_found")
    assert client.post("/api/health/transfers/arrivals", json=good).status_code == 204
    error(client.post("/api/health/transfers/outcomes", json=given), 409, "not_an_open_transfer")
    pair = {"out_id": arrival["out_id"], "in_id": 999}
    error(client.post("/api/health/transfers/pairs", json=pair), 404, "transaction_not_found")
    pair = {"out_id": arrival["out_id"], "in_id": arrival["out_id"]}
    error(client.post("/api/health/transfers/pairs", json=pair), 409, "not_suggested")
    # Another portfolio can't reach any of it.
    noa = {
        "X-Tik-Portfolio": str(client.post("/api/portfolios", json={"name": "Noa"}).json()["id"])
    }
    resp = client.post("/api/health/transfers/arrivals", json=elsewhere, headers=noa)
    error(resp, 404, "transaction_not_found")
    resp = client.post(
        "/api/health/quiet",
        headers=noa,
        json={"account_id": exc.id, "start": "2025-07-01", "end": "2025-07-10"},
    )
    error(resp, 404, "account_not_found")


def test_what_cannot_be_computed_is_a_problem(
    client: TestClient, accounts: tuple[Account, Account]
) -> None:
    eur = END | {"currency": "EUR"}  # no euro rates stored
    for by in ("year", "security"):
        out = client.get("/api/analytics/returns", params=eur | {"by": by}).json()
        assert out["rows"] == [] and out["problems"], by
    costs = client.get("/api/analytics/costs", params=eur).json()
    assert costs["rows"] == [] and len(costs["problems"]) == 2
    nobody = client.get("/api/analytics/summary", params=END | {"group": "retirement"}).json()
    assert nobody["lines"] == [] and nobody["total"] is None


def strip_prices(session: Session, security_ids: set[int]) -> None:
    """No price of any kind (stored, report or trade) for these securities: nothing to estimate
    from either."""
    session.execute(delete(Price).where(Price.security_id.in_(security_ids)))
    session.execute(update(HoldingsSnapshot).where(
        HoldingsSnapshot.security_id.in_(security_ids)).values(price=None))  # fmt: skip
    session.execute(update(Transaction).where(
        Transaction.security_id.in_(security_ids)).values(price=None))  # fmt: skip
    session.commit()


LAST_VALUE = D("31402.63")  # Excellence on 02/04/2025, before it bought what has no price


def strip_excellence(client: TestClient, otsar: Account, exc: Account) -> int:
    """No price for the one security only Excellence traded, bought on 03/04/2025; its id."""
    with database(client).sessions() as session:
        [held] = {t.security_id for t in session.scalars(select(Transaction).where(
            Transaction.account_id == exc.id))} - {t.security_id for t in session.scalars(
            select(Transaction).where(Transaction.account_id == otsar.id))}  # fmt: skip
        assert held is not None
        strip_prices(session, {held})
        return held


def test_an_account_without_a_price_counts_at_its_last_value(
    client: TestClient, accounts: tuple[Account, Account], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the end-of-day report's prices, which would value them anyway: the account is in
    every page's total at its value on 02/04/2025 (10,000 came in that day; the interest of
    31/05 isn't money moved in or out), labelled alike. What its purchase paid would stand in
    for the price (old#444): taken away too, so nothing at all values it."""
    from tik.marketdata import prices

    monkeypatch.setattr(prices, "BUY_TYPES", ())
    otsar, exc = accounts
    security_id = strip_excellence(client, otsar, exc)
    end = "2025-05-31"
    summary = client.get("/api/analytics/summary", params={"end": end}).json()
    allocation = client.get("/api/analytics/allocation", params={"day": end}).json()
    series = client.get("/api/analytics/value-series", params={"end": end}).json()
    returns = client.get("/api/analytics/returns", params={"end": end}).json()
    for out in (summary, allocation, series, returns):
        assert out["left_out"] == [] and out["problems"] == []
        [old] = out["outdated"]
        assert (old["account_id"], old["as_of"]) == (exc.id, "2025-04-02")
        assert D(old["value"]) == LAST_VALUE and old["without_report"] is False
        assert old["reason"]["code"] == "no_price"
        assert old["reason"]["params"]["security_id"] == security_id
    total = D(summary["total"]["value"])
    mine = next(x for x in summary["lines"] if x["account_id"] == exc.id)
    assert D(mine["value"]) == LAST_VALUE and mine["valued_to"] == "2025-04-02"
    assert D(summary["total"]["this_year"]["closing"]) == total
    assert D(allocation["total"]) == D(series["points"][-1]["value"]) == total
    parts = [D(h["value"]) for h in allocation["holdings"] if h["account_id"] == exc.id]
    assert sum(parts) == LAST_VALUE
    last = [r for r in returns["rows"] if r["account_id"] == exc.id][-1]
    assert (last["end"], last["valued_to"]) == ("2025-04-02", "2025-04-02")
    assert None in {r["account_id"] for r in returns["rows"]}  # the total has both
    # Its costs are all known: each row has its own amount. It is named all the same (#129).
    costs = client.get("/api/analytics/costs", params={"end": end}).json()
    assert costs["outdated"] == summary["outdated"] and costs["left_out"] == []
    assert all(t["accounts_left_out"] == [] for t in costs["totals"])


def test_allocation_names_the_accounts_left_out(client: TestClient) -> None:
    otsar, exc = build(client, "10/07/2025")  # Excellence has a gap: incomplete data
    out = client.get("/api/analytics/allocation", params={"day": "2025-05-31"}).json()
    assert out["left_out"] == [exc.id] and len(out["problems"]) == 1
    assert {h["account_id"] for h in out["holdings"]} == {otsar.id}
    one = client.get(
        "/api/analytics/allocation", params={"day": "2025-05-31", "account_id": otsar.id}
    )
    assert one.json()["left_out"] == []


def test_a_failed_check_is_outdated_on_every_page(client: TestClient) -> None:
    """The same gap, once its holdings report (10/07/2025) is there to state a value."""
    _, exc = build(client, "10/07/2025")
    end = "2025-07-31"
    summary = client.get("/api/analytics/summary", params={"end": end}).json()
    allocation = client.get("/api/analytics/allocation", params={"day": end}).json()
    series = client.get("/api/analytics/value-series", params={"end": end}).json()
    assert summary["left_out"] == [] and summary["problems"] == []
    [old] = summary["outdated"]
    assert (old["account_id"], old["as_of"]) == (exc.id, "2025-07-10")
    assert old["reason"]["code"] == "transactions_missing"
    assert allocation["outdated"] == series["outdated"] == [old]
    total = D(summary["total"]["value"])
    assert D(allocation["total"]) == D(series["points"][-1]["value"]) == total
    # Only its value is known: no returns and no costs, and each page names it.
    returns = client.get("/api/analytics/returns", params={"end": end}).json()
    assert returns["left_out"] == [exc.id] and returns["outdated"] == [old]
    assert returns["problems"] == []  # `outdated` says why
    assert exc.id not in {r["account_id"] for r in returns["rows"]}
    costs = client.get("/api/analytics/costs", params={"end": end}).json()
    assert costs["left_out"] == [exc.id]
    assert all(t["accounts_left_out"] == [exc.id] for t in costs["totals"])


def _known_to_march(client: TestClient, prices: dict[date, D]) -> tuple[int, int]:
    """An account with 10 X that a holdings report of 31/03/2025 says are 12, so it is known only
    to the day before; its id and X's."""
    with database(client).sessions() as session:
        b = Book(session)
        x = b.security("1100004", prices)
        b.add(b.account, x, date(2024, 6, 10), TransactionType.BUY, "10", "-1006", "6")
        for day, units in [(date(2024, 12, 31), 10), (date(2025, 3, 31), 12)]:
            file = Import(portfolio_id=b.portfolio.id, account_id=b.account.id, file_name="h",
                          file_sha256=f"{units:064}", raw_path="x", imported_at=datetime.now(UTC),
                          status=ImportStatus.COMMITTED,
                          report_kind=ReportKind.HOLDINGS)  # fmt: skip
            session.add(file)
            session.flush()
            session.add(HoldingsSnapshot(account_id=b.account.id, import_id=file.id, as_of=day,
                                         security_id=x.id, quantity=D(units)))  # fmt: skip
        session.commit()
        return b.account.id, x.id


@pytest.mark.parametrize(
    ("route", "params"),
    [("costs", {}), ("returns", {"by": "security"}), ("returns", {"by": "tag"})],
)
def test_the_rows_of_an_account_known_to_an_earlier_day_say_what_its_value_rests_on(
    client: TestClient, route: str, params: dict[str, str]
) -> None:
    """X, never priced, counts at its cost on 30/03/2025, the day the account is counted at."""
    _, x_id = _known_to_march(client, {})
    out = client.get(f"/api/analytics/{route}", params=params | END).json()
    assert [o["as_of"] for o in out["outdated"]] == ["2025-03-30"]
    found = [(a["security_id"], a["in_value"]) for a in out["approximate"] if a["kind"] == "cost"]
    assert found == [(x_id, True)]


def test_costs_name_an_account_known_only_to_an_earlier_day(client: TestClient) -> None:
    """Its costs up to that day count; the periods after it say they are missing."""
    bank, _ = _known_to_march(client, PRICES)
    costs = client.get("/api/analytics/costs", params=END).json()
    assert [o["as_of"] for o in costs["outdated"]] == ["2025-03-30"]
    assert costs["left_out"] == [] and costs["problems"] == []
    years = {t["year"]: t for t in costs["totals"]}
    assert years[2024]["accounts_left_out"] == [] and D(years[2024]["trading"]) == 6
    assert years[2025]["accounts_left_out"] == [bank] and years[2025]["end"] == "2025-03-30"
    assert years[2025]["total_is_minimum"] and years[2025]["share"] is None
    assert costs["to_date"]["accounts_left_out"] == costs["all_time"]["accounts_left_out"] == [bank]
    assert (
        costs["same_period_last_year"] is None
        or not costs["same_period_last_year"]["accounts_left_out"]
    )
    assert bank in {r["account_id"] for r in costs["rows"]}


def test_an_account_that_never_had_a_value_is_left_out(
    client: TestClient, accounts: tuple[Account, Account]
) -> None:
    otsar, _ = accounts
    with database(client).sessions() as session:
        new = Account(portfolio_id=otsar.portfolio_id, institution=Institution.OTSAR,
                      display_name="New", account_kind=AccountKind.BANK_SECURITIES,
                      cash_model=CashModel.OUTSIDE, base_currency="ILS")  # fmt: skip
        session.add(new)
        session.commit()
        new_id = new.id
    for path, day in [("summary", "end"), ("allocation", "day"), ("returns", "end"),
                      ("value-series", "end"), ("costs", "end")]:  # fmt: skip
        out = client.get(f"/api/analytics/{path}", params={day: "2025-06-30"}).json()
        assert out["left_out"] == [new_id] and out["outdated"] == [], path
        assert [p["code"] for p in out["problems"]] == ["account_incomplete"], path
    alone = {"day": "2025-06-30", "account_id": new_id}
    out = client.get("/api/analytics/allocation", params=alone).json()
    assert out["holdings"] == [] and out["left_out"] == [new_id] and D(out["total"]) == 0


def test_prices_from_a_listing_abroad_raise_no_caveat(
    client: TestClient, accounts: tuple[Account, Account]
) -> None:
    """The same fund's listing abroad is a verified source: replacing the stored prices with
    its days leaves every route's approximate lists empty."""
    with database(client).sessions() as session:
        for price in session.scalars(select(Price)):
            price.source = PriceSource.OTHER_LISTING
        session.commit()
    for route, extra in [("returns", {}), ("costs", {}), ("value-series", {}), ("summary", {})]:
        answer = client.get(f"/api/analytics/{route}", params=END | extra).json()
        assert answer["approximate"] == [], route
        assert answer.get("approximate_values", []) == [], route


def test_estimated_prices_are_grouped_by_security(
    client: TestClient, accounts: tuple[Account, Account]
) -> None:
    with database(client).sessions() as session:  # a gap of months in the stored prices
        session.execute(delete(Price).where(Price.date >= date(2025, 2, 1),
                                            Price.date <= date(2025, 4, 30)))  # fmt: skip
        session.commit()
    out = client.get("/api/analytics/returns", params=END).json()
    found = out["approximate"]
    assert found and out["problems"] == []
    # How much of each account rests on them is said apart from the problems, here the same note as
    # on its summary line; only by year, the figures it is about.
    warned = out["estimated_prices"]
    assert warned and {n["code"] for n in warned} == {"estimated_prices_large"}
    assert [(a["name"], a["kind"]) for a in found] == sorted((a["name"], a["kind"]) for a in found)
    assert len({(a["name"], a["kind"]) for a in found}) == len(found)  # one entry each
    for a in found:
        assert a["what"] in ("price", "rate") and a["days"] >= 1 and a["first"] <= a["last"]
    # The other routes say so too, grouped.
    answers = {
        "costs": client.get("/api/analytics/costs", params=END).json(),
        "allocation": client.get("/api/analytics/allocation", params={"day": "2025-03-15"}).json(),
        "value-series": client.get("/api/analytics/value-series", params=END).json(),
        "summary": client.get("/api/analytics/summary", params=END).json(),
    }
    for route, answer in answers.items():
        key = "approximate_values" if route == "summary" else "approximate"
        assert answer[key], route
        assert all(
            set(a)
            == {"what", "name", "kind", "days", "first", "last", "security_id", "as_of", "in_value"}
            for a in answer[key]
        )  # `security_id` and `as_of` are filled for a last known price or rate only
    assert answers["summary"]["approximate"]  # the per-day strings stay
    notes = [n for line in answers["summary"]["lines"] for n in line["notes"]]
    assert [n for n in notes if n["code"] == "estimated_prices_large"] == warned
    by_security = client.get("/api/analytics/returns", params=END | {"by": "security"}).json()
    assert by_security["estimated_prices"] == []
    one = client.get("/api/analytics/returns", params=END | {"account_id": accounts[0].id}).json()
    name = accounts[0].display_name
    assert one["estimated_prices"] == [n for n in warned if n["params"]["account"] == name]


def test_an_old_price_and_rate_keep_the_accounts_in_the_total(
    client: TestClient, accounts: tuple[Account, Account]
) -> None:
    """Prices and rates stop on 31/07/2025. Three months later every account is still in the
    total, at the last known price and rate, and the summary says from which day (old#393)."""
    fresh = client.get("/api/analytics/summary", params={"end": "2025-07-31"}).json()
    assert fresh["left_out"] == [] and fresh["problems"] == []
    assert not [a for a in fresh["approximate_values"] if a["kind"].startswith("last_")]
    for end in ("2025-08-11", "2025-10-31"):  # 11 and 92 days after the last price
        out = client.get("/api/analytics/summary", params={"end": end}).json()
        assert out["left_out"] == [] and out["problems"] == [], end
        assert out["total"]["value"] == fresh["total"]["value"], end  # flat prices: the same value
        kept = [a for a in out["approximate_values"] if a["kind"].startswith("last_")]
        assert {a["kind"] for a in kept} == {"last_price", "last_rate"}, end
        assert all(a["as_of"] == "2025-07-31" for a in kept), end
        prices = [a for a in kept if a["kind"] == "last_price"]
        assert all(isinstance(a["security_id"], int) for a in prices), end
        assert all(a["security_id"] is None for a in kept if a["kind"] == "last_rate"), end


def test_a_short_money_market_gap_raises_no_caveat_through_a_route(
    client: TestClient, accounts: tuple[Account, Account]
) -> None:
    """Prices missing for under two months are estimated; for a money-market fund that is no
    caveat on the route's approximate list, while another kind keeps it."""
    with database(client).sessions() as session:
        session.execute(delete(Price).where(Price.date >= date(2025, 2, 1),
                                            Price.date <= date(2025, 3, 30)))  # fmt: skip
        session.commit()
    before = client.get("/api/analytics/returns", params=END).json()
    assert before["approximate"]  # a control: the gap is estimated and flagged for these kinds
    with database(client).sessions() as session:
        session.execute(update(Security).where(Security.kind != SecurityKind.CASH).values(
            kind=SecurityKind.MONEY_MARKET))  # fmt: skip
        session.commit()
    out = client.get("/api/analytics/returns", params=END).json()
    assert out["problems"] == [] and out["approximate"] == []


def test_scopes_views_and_dates(client: TestClient, accounts: tuple[Account, Account]) -> None:
    otsar, exc = accounts
    for route in ("costs", "allocation", "value-series"):
        url = f"/api/analytics/{route}"
        params = {"day": "2025-06-30"} if route == "allocation" else END
        one = client.get(url, params=params | {"account_id": exc.id}).json()
        rows = one.get("rows", one.get("holdings", []))
        assert all(r["account_id"] == exc.id for r in rows), route
        none = client.get(url, params=params | {"group": "retirement"}).json()
        assert none.get("rows", none.get("holdings", none.get("points"))) == [], route
        future = (date.today() + timedelta(days=1)).isoformat()
        key = "day" if route == "allocation" else "end"
        error(client.get(url, params={key: future}), 422, "bad_range")
    gross = client.get("/api/analytics/summary", params=END | {"view": "gross_of_fees"}).json()
    assert gross["view"] == "gross_of_fees"
    with database(client).sessions() as session:
        mine = (Transaction.account_id == otsar.id) & Transaction.security_id.is_not(None)
        security_id = session.scalars(select(Transaction.security_id).where(mine)).first()
    one = client.get("/api/analytics/value-series", params=END | {"security_id": security_id})
    whole = client.get("/api/analytics/value-series", params=END)
    assert one.json()["points"] and one.json()["points"] != whole.json()["points"]


@pytest.mark.postgres
def test_confirming_a_suggested_pair(
    client: TestClient, accounts: tuple[Account, Account], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tik.reconcile.transfers import PairSuggestion

    otsar, exc = accounts
    with database(client).sessions() as session:
        out_id = session.scalars(
            select(Transaction.id).where(Transaction.account_id == otsar.id)
        ).first()
        in_id = session.scalars(
            select(Transaction.id).where(Transaction.account_id == exc.id)
        ).first()
    assert out_id is not None and in_id is not None
    calls = []
    for where in ("tik.api.routes.datahealth", "tik.reconcile.transfers"):
        monkeypatch.setattr(f"{where}.suggest_pairs",
                            lambda *_: [PairSuggestion(out_id, in_id, 1, "40", 1)])  # fmt: skip
    monkeypatch.setattr("tik.api.routes.datahealth.confirm_pair",
                        lambda _s, portfolio_id, o, i: calls.append((portfolio_id, o, i)),
                        )  # fmt: skip
    (pair,) = client.get("/api/health/transfers").json()["pairs"]
    assert (pair["out_id"], pair["in_id"], pair["quantity"]) == (out_id, in_id, "40")
    body = {"out_id": out_id, "in_id": in_id}
    assert client.post("/api/health/transfers/pairs", json=body).status_code == 204
    assert calls == [(otsar.portfolio_id, out_id, in_id)]
    eur = {"day": "2025-06-30", "currency": "EUR", "account_id": otsar.id}
    one = client.get("/api/analytics/allocation", params=eur)
    assert one.json()["holdings"] == [] and len(one.json()["problems"]) == 1


def test_a_security_sold_to_zero_is_not_held_at_the_end(client: TestClient) -> None:
    with database(client).sessions() as session:
        b = Book(session)
        kept, sold = b.security("1100004", PRICES), b.security("1100005", PRICES)
        b.add(b.account, kept, date(2024, 6, 10), TransactionType.BUY, "10", "-1000")
        b.add(b.account, sold, date(2024, 6, 10), TransactionType.BUY, "5", "-500")
        b.add(b.account, sold, date(2025, 3, 1), TransactionType.SELL, "-5", "600")
        session.commit()
        ids = (kept.id, sold.id)
    q = {"by": "security", "end": "2025-06-30"}
    out = client.get("/api/analytics/returns", params=q).json()
    assert {r["security_id"]: r["held_at_end"] for r in out["rows"]} == {
        ids[0]: True,
        ids[1]: False,
    }
    yearly = client.get("/api/analytics/returns", params=q | {"yearly": "true"}).json()
    assert {r["security_id"]: r["held_at_end"] for r in yearly["all_time"]} == {
        ids[0]: True,
        ids[1]: False,
    }
    assert {r["held_at_end"] for r in yearly["rows"] if r["security_id"] == ids[1]} == {False}
    by_year = client.get("/api/analytics/returns", params={"end": "2025-06-30"}).json()
    assert {r["held_at_end"] for r in by_year["rows"] + by_year["all_time"]} == {None}


def test_summary_lists_an_approximate_price_used_only_by_this_year(
    client: TestClient, accounts: tuple[Account, Account], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report's own values don't touch the gap, but this year's changes do (stubbed to
    value one security in it): the list is read after them, so it names that day."""
    from tik.api.routes import analytics as routes

    gap = date(2025, 2, 15)  # far enough from a stored price to be estimated
    with database(client).sessions() as session:
        session.execute(delete(Price).where(Price.date >= gap - timedelta(days=10),
                                            Price.date <= gap + timedelta(days=10)))  # fmt: skip
        session.commit()
        sec = session.scalars(select(Security).where(Security.kind != SecurityKind.CASH)).first()
        assert sec is not None
        security_id = sec.id
    real = routes._this_year

    def valued_in_the_gap(loaded, market, end, currency, view):  # type: ignore[no-untyped-def]
        market.quote(security_id, gap)
        return real(loaded, market, end, currency, view)

    monkeypatch.setattr(routes, "_this_year", valued_in_the_gap)
    out = client.get("/api/analytics/summary", params=END).json()
    assert any("15/02/2025" in text for text in out["approximate"])
    assert [v["kind"] for v in out["approximate_values"]] == ["estimated"]


def test_returns_from_a_chosen_start(client: TestClient, accounts: tuple[Account, Account]) -> None:
    """`start` moves the whole-period figures; each account joins at max(its T, start)."""
    otsar, exc = accounts  # T: 01/01/2025 and 01/04/2025
    get = client.get
    whole = get("/api/analytics/returns", params=END).json()
    first = get("/api/analytics/returns", params=END | {"start": "2000-01-01"}).json()
    assert first == whole  # a start before every T is all-time
    on_t = get("/api/analytics/returns", params=END | {"start": "2025-01-01"}).json()
    assert on_t["all_time"] == whole["all_time"]
    assert on_t["rows"] == whole["rows"]  # calendar years are unchanged

    later = get("/api/analytics/returns", params=END | {"start": "2025-03-01"}).json()
    by_scope = {r["account_id"]: r for r in later["all_time"]}
    base = {r["account_id"]: r for r in whole["all_time"]}
    assert by_scope[exc.id] == base[exc.id]  # its T (01/04) is after the start: joins at T
    assert by_scope[otsar.id]["start"] == "2025-03-01"  # joins at the chosen start
    assert by_scope[otsar.id]["mwr"]["rate"] != base[otsar.id]["mwr"]["rate"]
    assert by_scope[otsar.id]["twr"]["days"] == 121 and not by_scope[otsar.id]["twr"]["annualized"]
    assert by_scope[None]["start"] == "2025-03-01"
    assert later["rows"] == whole["rows"]

    with database(client).sessions() as session:  # the engine's numbers from that day
        loaded = [AccountData.load(session, a) for a in session.scalars(select(Account))]
        found = period_return(
            loaded, Market(session, otsar.portfolio_id), date(2025, 3, 1), date(2025, 6, 30)
        )
    assert found is not None
    assert by_scope[None]["mwr"]["rate"] == found.mwr.rate
    assert by_scope[None]["twr"]["rate"] == found.twr.rate

    one = get("/api/analytics/returns", params=END | {"start": "2025-03-01", "account_id": exc.id})
    assert [r["start"] for r in one.json()["all_time"]] == ["2025-04-01"]
    usd = get("/api/analytics/returns", params=END | {"start": "2025-03-01", "currency": "USD"})
    assert usd.json()["all_time"][0]["start"] == "2025-03-01"

    securities = get(
        "/api/analytics/returns", params=END | {"by": "security", "start": "2025-05-01"}
    )
    assert all(r["start"] >= "2025-05-01" for r in securities.json()["rows"])
    tags = get("/api/analytics/returns", params=END | {"by": "tag", "start": "2025-05-01"})
    assert tags.status_code == 200

    after = get("/api/analytics/returns", params=END | {"start": "2025-07-01"})
    error(after, 422, "bad_range")
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    error(get("/api/analytics/returns", params={"start": tomorrow}), 422, "bad_range")


def test_an_account_valued_before_the_start_is_left_out_not_dropped(
    client: TestClient, accounts: tuple[Account, Account], monkeypatch: pytest.MonkeyPatch
) -> None:
    otsar, exc = accounts
    last_day = AccountData.last_day

    def valued_to_april(self: AccountData, end: date) -> date:
        found = last_day(self, end)
        return min(found, date(2025, 4, 30)) if self.account.id == otsar.id else found

    monkeypatch.setattr(AccountData, "last_day", valued_to_april)
    out = client.get("/api/analytics/returns", params=END | {"start": "2025-05-01"}).json()
    assert [r["account_id"] for r in out["all_time"]] == [exc.id, None]
    assert out["left_out"] == []  # the calendar-year Total still has it: a period note, not this
    # named in a note, never kept at its April value
    (note,) = [p for p in out["problems"] if p["code"] == "valued_before_period"]
    assert note["params"]["valued_to"] == "2025-04-30" and note["params"]["start"] == "2025-05-01"
    total = next(r for r in out["all_time"] if r["account_id"] is None)
    other = next(r for r in out["all_time"] if r["account_id"] == exc.id)
    assert total["start"] == other["start"] == "2025-05-01"
    assert otsar.id in {r["account_id"] for r in out["rows"]}  # calendar years unchanged
    early = client.get("/api/analytics/returns", params=END | {"start": "2025-04-30"}).json()
    assert early["left_out"] == []  # valued through the start day: still in the period


def _old_price_ids(answer: dict[str, Any]) -> set[int]:
    return {a["security_id"] for a in answer["approximate"] if a["kind"] == "last_price"}


def _costs_that_fail(session: Session, book: Book) -> None:
    """ "Bank" paid a commission in dollars, at an old rate, then one in euros, which has no rate:
    its costs fail after using the dollar's last known rate, which nothing else uses."""
    session.add(
        FxRate(currency="USD", date=date(2025, 1, 2), source=FxSource.BOI, rate_to_ils=D(4))
    )
    s = book.security("1100005", {date(2025, 3, 3): D(100)})
    for day, currency in ((date(2025, 3, 3), "USD"), (date(2025, 3, 4), "EUR")):
        book.add(book.account, s, day, TransactionType.BUY, "1", "-100", "1")
        session.scalars(
            select(Transaction).where(
                Transaction.security_id == s.id, Transaction.value_date == day
            )
        ).one().currency = currency
    session.flush()


@pytest.mark.parametrize("route", ["costs", "tag"])
def test_a_failed_account_leaves_no_old_price_on_the_routes(client: TestClient, route: str) -> None:
    """ "Bank" fails after using Z's and the shared W's old prices; "Other" is counted with X's
    and W's. Z must not be named; W stays (except when the whole scope fails, as by tag)."""
    from ..analytics.test_last_known import _two_accounts

    with database(client).sessions() as session:
        book, _x, z, w = _two_accounts(session)
        if route == "costs":
            _costs_that_fail(session, book)
        session.commit()
        z_id, w_id = z.id, w.id
    params = {"end": "2025-10-08"}
    if route == "tag":
        params["by"] = "tag"
    out = client.get(
        f"/api/analytics/{'returns' if route == 'tag' else route}", params=params
    ).json()
    assert out["problems"], out  # Bank is left out
    old = _old_price_ids(out)
    assert z_id not in old
    if route != "tag":
        assert w_id in old
        assert not any(a["kind"] == "last_rate" for a in out["approximate"])


@pytest.mark.parametrize("route", ["summary", "allocation", "returns", "value-series"])
def test_the_cost_an_outdated_account_rests_on_is_in_the_value(
    client: TestClient, route: str
) -> None:
    """Bank is counted at its value of 02/03/2025, which rests on X's cost, used on 10/04 too
    (#89): every route that counts it there says so."""
    from ..analytics.test_last_known import _outdated_with_a_later_use

    with database(client).sessions() as session:
        _, x = _outdated_with_a_later_use(session)
        session.commit()
        x_id = x.id
    day = {"day" if route == "allocation" else "end": "2025-10-08"}
    out = client.get(f"/api/analytics/{route}", params=day).json()
    assert [o["as_of"] for o in out["outdated"]] == ["2025-03-02"]
    entries = out["approximate_values" if route == "summary" else "approximate"]
    found = [(a["security_id"], a["in_value"]) for a in entries if a["kind"] == "cost"]
    assert found == [(x_id, True)]


def test_an_old_price_only_a_missing_average_used_isnt_named(client: TestClient) -> None:
    """10 X at an old price and 1 Y with no price: the year has costs but no average value, so
    no figure rests on X's price (old#406)."""
    from tik.analytics.report import costs_lines

    end = date(2025, 10, 8)
    with database(client).sessions() as session:
        book = Book(session)
        x = book.security("1100001", {date(2025, 3, 1): D(100), date(2025, 6, 30): D(117)})
        y = book.security("1100002", {})
        book.add(book.account, x, date(2025, 3, 1), TransactionType.BUY, "10", "-1000", "5")
        # Y arrives with no cost either, so nothing estimates it (old#444).
        book.add(book.account, y, end, TransactionType.SECURITY_TRANSFER_IN, "1", "0")
        market = Market(session, book.portfolio.id)
        lines = costs_lines(book.loaded(), market, end, "ILS")
        assert any("trading 5.00" in line for line in lines)
        assert market.approximate_values() == [] and market.approximate == set()
        session.commit()
    out = client.get("/api/analytics/costs", params={"end": end.isoformat()}).json()
    row = next(r for r in out["rows"] if r["year"] == 2025)
    assert D(row["total"]) == 5 and row["average_value"] is None and out["problems"] == []
    assert out["approximate"] == []

    # With a fee figure the fund fees in the total do rest on X's old price: it is named, though
    # there is still no average. The fees of Z, priced in a currency with no rate, count nothing.
    with database(client).sessions() as session:
        x = session.scalars(select(Security).where(Security.tase_number == "1100001")).one()
        account = session.scalars(select(Account)).one()
        z = Security(tase_number="1100003", name="Z", currency="EUR", kind=SecurityKind.ETF,
                     price_unit=x.price_unit)  # fmt: skip
        session.add(z)
        session.flush()
        session.add(Price(security_id=z.id, date=date(2025, 3, 1), source=PriceSource.MANUAL,
                          close=D(100), currency="EUR", unit=x.price_unit))  # fmt: skip
        session.add_all(FundMetadata(security_id=s.id, ter_pct=D(1)) for s in (x, z))
        session.add(Transaction(
            account_id=account.id, import_id=session.scalars(select(Import.id)).one(),
            security_id=z.id, fingerprint="z", value_date=date(2025, 3, 1),
            type=TransactionType.BUY, raw_action="x", quantity=D(1), currency="ILS",
            amount_ccy=D(-100), commission=D(0), raw_json={},
        ))  # fmt: skip
        session.commit()
        x_id, z_id = x.id, z.id
    out = client.get("/api/analytics/costs", params={"end": end.isoformat()}).json()
    row = next(r for r in out["rows"] if r["year"] == 2025)
    assert D(row["fund_fees"]) > 0 and row["average_value"] is None
    assert row["funds_unvalued"] == [z_id]
    assert _old_price_ids(out) == {x_id}
    [old] = [a for a in out["approximate"] if a["kind"] == "last_price"]
    # July, August and September's ends, and the last day: as the average counts them.
    assert (old["days"], old["as_of"], old["last"]) == (4, "2025-06-30", "2025-10-08")


@pytest.mark.parametrize("yearly", [False, True])
def test_a_security_that_fails_leaves_no_old_price(client: TestClient, yearly: bool) -> None:
    """Z's old price is in euros, which have no rate: its returns fail after the price was used,
    so only X's is named, by the route and by the report's section."""
    from tik.analytics.flows import View
    from tik.analytics.report import returns_by_security

    from ..analytics.test_last_known import held

    end = date(2025, 10, 8)
    with database(client).sessions() as session:
        book, x = held(session)
        z = book.security("1100002", {date(2025, 3, 1): D(100), date(2025, 6, 30): D(117)})
        for p in session.scalars(select(Price).where(Price.security_id == z.id)):
            p.currency = "EUR"
        book.add(book.account, z, date(2025, 3, 1), TransactionType.BUY, "1", "-100")
        market = Market(session, book.portfolio.id)
        lines = returns_by_security(session, book.loaded(), market, end, "ILS", View.NET)
        assert any(line.startswith("skipped S1100002") for line in lines)
        assert {v.security_id for v in market.approximate_values()} == {x.id}
        session.commit()
        x_id = x.id
    params = {"by": "security", "end": end.isoformat(), "yearly": yearly}
    out = client.get("/api/analytics/returns", params=params).json()
    assert [p["code"] for p in out["problems"]] == ["no_rate_at_all"]
    assert {r["security_id"] for r in out["rows"]} == {x_id}
    assert _old_price_ids(out) == {x_id}


def test_the_report_sections_forget_a_failed_accounts_old_prices(session: Session) -> None:
    from tik.analytics.flows import View
    from tik.analytics.market import Market
    from tik.analytics.report import allocation_lines, costs_lines, returns_by_year

    from ..analytics.test_last_known import OLD_ENDS, _two_accounts

    book, x, _z, w = _two_accounts(session)
    end = OLD_ENDS[1]
    loaded = book.loaded()

    def old(market: Market) -> set[int | None]:
        return {v.security_id for v in market.approximate_values() if v.kind == "last_price"}

    market = Market(session, book.portfolio.id)
    text = returns_by_year(loaded, market, end, "ILS", View.NET)
    assert any(t.startswith("skipped Bank") for t in text)
    assert old(market) == {x.id, w.id}  # not Z, which only the failed Bank used
    market = Market(session, book.portfolio.id)
    assert "skipped allocation" in allocation_lines(session, loaded, market, end, "ILS")[0]
    assert old(market) == set()  # the whole valuation failed: nothing it used is named
    _costs_that_fail(session, book)
    market = Market(session, book.portfolio.id)
    text = costs_lines(book.loaded(), market, end, "ILS")
    assert any(t.startswith("skipped Bank") for t in text)
    assert old(market) == {x.id, w.id}
    assert not any(v.kind == "last_rate" for v in market.approximate_values())


@pytest.mark.postgres_only
def test_the_marked_tests_go_through_the_stored_figures(
    client: TestClient, accounts: tuple[Account, Account]
) -> None:
    """The check in conftest isn't vacuous: on Postgres these tests store and serve rows
    (old#541)."""
    first = client.get("/api/analytics/summary", params=END).json()
    with database(client).sessions() as session:
        rows = session.scalars(
            select(AnalyticsCache).where(AnalyticsCache.endpoint == "summary")
        ).all()
        mine = [r for r in rows if '"end": "2025-06-30"' in r.params]
        assert len(mine) == 1 and mine[0].data_version == figures_cache.token(session)
    assert client.get("/api/analytics/summary", params=END).json() == first


def test_accounts_say_which_is_an_ira(
    client: TestClient, accounts: tuple[Account, Account]
) -> None:
    """A hishtalmut that held a security is one; a managed gemel with none and a brokerage that
    holds some are not."""
    with database(client).sessions() as session:
        for a, kind in zip(accounts, (AccountKind.HISHTALMUT, AccountKind.BROKERAGE), strict=True):
            session.execute(update(Account).where(Account.id == a.id).values(account_kind=kind))
        session.commit()
    body = {"institution": "spark", "display_name": "Managed", "account_kind": "gemel"}
    managed = client.post("/api/accounts", json=body).json()
    assert managed["is_ira"] is False
    listed = {a["id"]: a["is_ira"] for a in client.get("/api/accounts").json()}
    assert listed == {accounts[0].id: True, accounts[1].id: False, managed["id"]: False}
    renamed = client.patch(f"/api/accounts/{accounts[0].id}", json={"display_name": "Mine"})
    assert renamed.json()["is_ira"] is True


def test_allocation_says_which_cash_is_a_funds_balance(
    client: TestClient, accounts: tuple[Account, Account], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retirement-kind account that holds securities is self-directed: its cash is cash. One
    that never held a security has a fund's balance, not cash."""
    with database(client).sessions() as session:
        session.execute(update(Account).values(account_kind=AccountKind.HISHTALMUT))
        session.commit()
    params = {"day": "2025-06-30"}
    held = client.get("/api/analytics/allocation", params=params).json()
    cash = [h for h in held["holdings"] if h["security_id"] is None]
    assert cash and not any(h["fund_balance"] for h in held["holdings"])
    for h in cash:
        assert [c["asset_class"] for c in h["classes"]] == ["cash"]
        assert (h["stock_share"], h["stock_basis"]) == (0.0, "kind")
    # The same cash in accounts that never held a security.
    monkeypatch.setattr(
        "tik.api.routes.analytics.cls.fund_balance_accounts",
        lambda session, accounts: {a.id for a in accounts},
    )
    monkeypatch.setattr("tik.api.figures_cache.token", lambda session: None)
    managed = client.get("/api/analytics/allocation", params=params).json()
    for h in managed["holdings"]:
        assert h["fund_balance"] == (h["security_id"] is None)
    for h in (x for x in managed["holdings"] if x["security_id"] is None):
        assert [c["asset_class"] for c in h["classes"]] == ["unclassified"]
        assert h["stock_share"] is None


@pytest.mark.parametrize(
    ("route", "params"),
    [
        ("summary", {}),
        ("allocation", {}),
        ("returns", {}),
        ("returns", {"by": "tag"}),
        ("value-series", {}),
        ("costs", {}),
    ],
)
def test_the_old_rate_a_pensions_latest_report_rests_on_is_in_the_value(
    client: TestClient, route: str, params: dict[str, str]
) -> None:
    """A pension valued only to its latest report, of 30/06, isn't outdated, but its dollars rest
    on the rate of 01/06 (#104): every route says so at a later end."""
    from ..analytics.test_known import old_rate_pension

    with database(client).sessions() as session:
        old_rate_pension(session)
        session.commit()
    day = {"day" if route == "allocation" else "end": "2025-10-31", "currency": "USD"}
    out = client.get(f"/api/analytics/{route}", params=day | params).json()
    assert out["outdated"] == []
    entries = out["approximate_values" if route == "summary" else "approximate"]
    found = [(a["kind"], a["name"], a["as_of"]) for a in entries if a["in_value"]]
    assert found == [("last_rate", "USD", "2025-06-01")]


def test_a_securitys_series_doesnt_rest_on_what_other_accounts_do(client: TestClient) -> None:
    """Another account sold all its X on 15/09 at the same old dollar rate the pension's value rests
    on: X's own series rests on nothing at the end."""
    from ..analytics.test_known import old_rate_pension

    with database(client).sessions() as session:
        w = old_rate_pension(session)
        x = w.security("1100001", {date(2025, 1, 1): "100", date(2025, 9, 15): "100"})
        rows = w.file(w.account("Bank"), period=(date(2025, 1, 1), date(2025, 12, 31)))
        w.row(rows, date(2025, 2, 2), TransactionType.BUY, "-1000", x, "10")
        w.row(rows, date(2025, 9, 15), TransactionType.SELL, "1000", x, "-10")
        session.commit()
        x_id = x.id
    params = {"end": "2025-10-31", "currency": "USD", "security_id": x_id}
    out = client.get("/api/analytics/value-series", params=params).json()
    rates = {a["as_of"]: a["in_value"] for a in out["approximate"] if a["kind"] == "last_rate"}
    assert D(out["points"][-1]["value"]) == 0
    assert rates["2025-06-01"] is False


@pytest.mark.parametrize("route", ["allocation", "returns", "value-series", "costs"])
def test_an_account_counted_without_a_report_up_to_the_end_is_named(
    client: TestClient, route: str
) -> None:
    """Its last day is the end, but a holdings report doesn't fit: still among the outdated."""
    from ..analytics.test_known import World

    with database(client).sessions() as session:
        w = World(session)
        prices = {date(2025, 1, 1): "100", date(2025, 3, 30): "100", date(2025, 6, 30): "110"}
        x = w.security("1100001", prices)
        a = w.account("A", cash=CashModel.OUTSIDE)
        w.file(a, period=(date(2025, 1, 1), date(2025, 6, 30)))
        w.holdings(a, date(2025, 6, 30), {x: "10"})
        w.holdings(a, date(2025, 3, 31), {x: "7"})
        session.commit()
    day = {"day" if route == "allocation" else "end": "2025-06-30"}
    [old] = client.get(f"/api/analytics/{route}", params=day).json()["outdated"]
    assert old["without_report"] and old["as_of"] == "2025-06-30"


def test_an_account_outdated_for_want_of_a_price_is_named_on_every_route(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bank passes its checks and holds 10 X, last priced on 01/06, and dollars at a rate of that
    day; on 01/08 Y arrives, which nothing can price (#129). Every route names Bank, valued to
    31/07; those that show that value also name the old price and rate it rests on. Costs and
    figures by security or tag settle only Bank for it, not the account that can be priced up to
    the end."""
    from ..analytics.test_known import World

    with database(client).sessions() as session:
        w = World(session)
        opening, old = date(2024, 12, 31), date(2025, 6, 1)
        x = w.security("1100001", {opening: "100", old: "110"})
        y = w.security("1100002", {})
        z = w.security("1100003", {opening: "10", date(2025, 10, 30): "11"})
        for day in (opening, old):
            w.rate("USD", day, "4")
        bank, other = w.account("Bank"), w.account("Other")
        rows = w.file(bank, period=(date(2025, 1, 1), date(2025, 12, 31)))
        w.row(rows, date(2025, 1, 5), TransactionType.CASH_DEPOSIT, "1000")
        w.row(rows, date(2025, 1, 5), TransactionType.CASH_DEPOSIT, "50", currency="USD")
        w.row(rows, date(2025, 2, 2), TransactionType.BUY, "-1000", x, "10")
        w.row(rows, date(2025, 8, 1), TransactionType.SECURITY_TRANSFER_IN, "0", y, "5")
        rows = w.file(other, period=(date(2025, 1, 1), date(2025, 12, 31)))
        w.row(rows, date(2025, 1, 5), TransactionType.CASH_DEPOSIT, "100")
        w.row(rows, date(2025, 2, 2), TransactionType.BUY, "-100", z, "10")
        session.commit()
        bank_id, x_id, y_id = bank.id, x.id, y.id

    def get(route: str, end: str, **params: object) -> dict[str, Any]:
        day = {"day" if route == "allocation" else "end": end}
        response = client.get(f"/api/analytics/{route}", params=day | params)
        assert response.status_code == 200
        out: dict[str, Any] = response.json()
        return out

    def rests_on(route: str, out: dict[str, Any]) -> set[tuple[str, str]]:
        entries = out["approximate_values" if route == "summary" else "approximate"]
        return {(a["kind"], a["as_of"]) for a in entries if a["in_value"]}

    whole: list[tuple[str, dict[str, object]]] = [
        ("summary", {}),
        ("allocation", {}),
        ("returns", {}),
        ("value-series", {}),
    ]
    [expected] = get("summary", "2025-10-31")["outdated"]
    assert (expected["account_id"], expected["as_of"]) == (bank_id, "2025-07-31")
    assert D(expected["value"]) == 1300  # 10 x 110 + 50 x 4
    assert expected["reason"]["code"] == "no_price"
    assert expected["reason"]["params"]["security_id"] == y_id
    for route, params in whole:
        out = get(route, "2025-10-31", **params)
        assert out["outdated"] == [expected]
        assert rests_on(route, out) == {("last_price", "2025-06-01"), ("last_rate", "2025-06-01")}

    settled: list[int] = []
    settle = analytics.settle

    def spy(session: Session, account: Account, *args: Any) -> Any:
        settled.append(account.id)
        return settle(session, account, *args)

    monkeypatch.setattr(analytics, "settle", spy)
    by_row: list[tuple[str, dict[str, object]]] = [
        ("costs", {}),
        ("returns", {"by": "security"}),
        ("returns", {"by": "tag"}),
        ("value-series", {"security_id": x_id}),
    ]
    for route, params in by_row:
        settled.clear()
        out = get(route, "2025-10-31", **params)
        assert out["outdated"] == [expected], (route, params)
        assert set(settled) == {bank_id}
        # The day before Y arrives everything can be priced.
        settled.clear()
        assert get(route, "2025-07-31", **params)["outdated"] == []
        assert settled == []


def test_an_old_price_an_outdated_account_rests_on_is_in_the_value_by_security(
    client: TestClient,
) -> None:
    """X, last priced on 01/06, is all sold on 01/08, the day Y arrives without a price: the
    account counts at its value of 31/07, which rests on X's old price (#129)."""
    from ..analytics.test_known import World

    with database(client).sessions() as session:
        w = World(session)
        x = w.security("1100001", {date(2025, 2, 2): "100", date(2025, 6, 1): "110"})
        y = w.security("1100002", {})
        rows = w.file(w.account("Bank"), period=(date(2025, 1, 1), date(2025, 12, 31)))
        w.row(rows, date(2025, 1, 5), TransactionType.CASH_DEPOSIT, "1000")
        w.row(rows, date(2025, 2, 2), TransactionType.BUY, "-1000", x, "10")
        w.row(rows, date(2025, 8, 1), TransactionType.SELL, "1100", x, "-10")
        w.row(rows, date(2025, 8, 1), TransactionType.SECURITY_TRANSFER_IN, "0", y, "5")
        session.commit()
    # The returns start on 01/08, so X's opening is valued on 31/07, at the old price.
    params = {"by": "security", "start": "2025-08-01", "end": "2025-10-31"}
    out = client.get("/api/analytics/returns", params=params).json()
    assert [o["as_of"] for o in out["outdated"]] == ["2025-07-31"]
    found = [(a["kind"], a["last"], a["in_value"]) for a in out["approximate"]]
    assert found == [("last_price", "2025-07-31", True)]
