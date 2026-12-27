"""The connector's tools that read full details (docs/plan/21, "Tools"): each figure, its notes and
its view equal the page's route. Read from the demo's files and from accounts with problems; all of
it is invented."""

# ruff: noqa: F811  (fixtures imported from test_connector and test_auth)
from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.flows import View, incomplete
from tik.analytics.series import month_end
from tik.api.analytics_schemas import (
    ApproximateOut,
    ChangeOut,
    ClassSliceOut,
    HoldingOut,
    MovesOut,
    OutdatedOut,
    PropertyEstimateOut,
    YearCostsOut,
)
from tik.api.routes import analytics
from tik.api.schemas import TransactionTotals
from tik.connector import allocation, costs, returns, server, summary, tools, transactions
from tik.connector.figures import (
    APPROXIMATE,
    Said,
    _outdated,
    _property,
    approximate_notes,
    gain_text,
    money,
    percent,
    plain,
)
from tik.connector.names import AccountRef, Names
from tik.connector.oauth import Caller
from tik.connector.permissions import Permission
from tik.db.enums import FxSource, PortfolioGroup, PriceUnit, Role, SecurityKind, TransactionType
from tik.db.models import (
    Account,
    FxRate,
    Membership,
    Portfolio,
    PortfolioTag,
    RiskFreeRate,
    Security,
    SecurityTag,
    User,
)

from ..analytics.helpers import flat_cpi
from ..analytics.test_known import World
from ..demo.shared import SharedDemo
from ..test_property_rows import rows_file
from .connector import Assistant, challenge
from .connector_portfolio import brokerage
from .test_auth import db, fake, hosted  # noqa: F401 (fixtures)
from .test_connector import OTHER, a, b, documents, pid, share  # noqa: F401 (fixtures)
from .test_connector_reading import made, result
from .test_imports import commit, staged, upload
from .test_people import MANAGER

# Access control; on Postgres the figures are stored, and checked against fresh ones.
pytestmark = [pytest.mark.postgres, pytest.mark.stored_figures]

NAMES = ["get_summary", "get_returns", "get_costs", "get_allocation", "list_transactions"]
GROUPS = [None, *PortfolioGroup]


@pytest.fixture(autouse=True)
def _many_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "CALLS_A_MINUTE", 10_000)


@pytest.fixture
def once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each figure computed once for its parameters: the demo's take seconds, and a tool that asked
    for others than the page would still get others."""
    kept: dict[tuple[Any, ...], Any] = {}

    def keeping(name: str) -> None:
        real = getattr(analytics, name)

        def compute(session: Any, portfolio: Any, *asked: Any) -> Any:
            key = (name, portfolio.id, *asked)
            if key not in kept:
                kept[key] = real(session, portfolio, *asked)
            return kept[key]

        monkeypatch.setattr(analytics, name, compute)

    for name in ("_compute_summary", "_compute_returns", "_compute_costs", "_compute_allocation"):
        keeping(name)


def index_and_rates(s: Session) -> None:
    """So that there are real returns and dollars."""
    flat_cpi(s)
    dollars(s)


def dollars(s: Session) -> None:
    s.add_all(
        FxRate(currency="USD", date=date.today() - timedelta(days=i), source=FxSource.BOI,
               rate_to_ils=D("3.7"))
        for i in range(6 * 366)
    )  # fmt: skip


@pytest.fixture(autouse=True)
def _demo_first(request: pytest.FixtureRequest, lay_demo: Callable[[date], SharedDemo]) -> int:
    """The shared demo is laid before the app opens the database; its portfolio (0: not asked)."""
    return lay_demo(date.today()).portfolio_id if "demo" in request.fixturenames else 0


@pytest.fixture
def demo(_demo_first: int, a: Assistant, once: None) -> int:
    """The demo's portfolio as one of the person's own, with the assistant connected to it."""
    portfolio_id = _demo_first
    with db(a.browser.client).sessions.begin() as s:
        s.get_one(Portfolio, portfolio_id).is_demo = False
        me = s.scalars(select(User).where(User.email == MANAGER)).one()
        s.add(Membership(user_id=me.id, portfolio_id=portfolio_id, role=Role.MANAGE))
        index_and_rates(s)
    a.connect(portfolio_id, "details")
    return portfolio_id


@pytest.fixture
def small(a: Assistant) -> int:
    """A few accounts in every group, some with problems, with a property and tags."""
    found, portfolio_id = made(a), pid(a.browser)
    home = a.browser.client.post("/api/properties", json={
        "name": "Flat", "country": "IL", "occupancy": "rented", "city": "Haifa",
        "first_value": {"date": "2023-05-01", "amount": "1234567", "kind": "purchase"},
    })  # fmt: skip
    assert home.status_code == 201, home.text
    with db(a.browser.client).sessions.begin() as s:
        index_and_rates(s)
        for name in ("First", "Second"):
            tag = PortfolioTag(portfolio_id=portfolio_id, name=name, name_key=name.lower(),
                               created_at=datetime.now(UTC))  # fmt: skip
            s.add(tag)
            s.flush()
            s.add(SecurityTag(portfolio_tag_id=tag.id, security_id=found.securities["split"]))
    a.connect(portfolio_id, "details")
    return portfolio_id


def get(a: Assistant, portfolio_id: int, page: str, /, **params: Any) -> Any:
    resp = a.browser.client.get(
        f"/api/{page}", params=given(**params), headers={"X-Tik-Portfolio": str(portfolio_id)}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def given(**params: Any) -> dict[str, Any]:
    return {k: v for k, v in params.items() if v is not None}


def refusal(a: Assistant, tool: str, **arguments: Any) -> str:
    resp = a.call(tool, **arguments)
    assert resp.status_code == 200, resp.text
    found = resp.json()["result"]
    assert found["isError"] is True
    return str(found["content"][0]["text"]).removeprefix(f"Error executing tool {tool}: ")


def same(mine: dict[str, Any], page: dict[str, Any], *fields: str) -> None:
    """The tool's values are the page's, exactly."""
    assert {f: mine[f] for f in fields} == {f: page[f] for f in fields}


def every_note(data: dict[str, Any], text: str, *pages: dict[str, Any]) -> None:
    """Each thing the page says beside its figures is in the answer's notes, and all the notes are
    in its text."""
    notes = data["notes"]
    assert all(f"- {n['text']}" in text for n in notes)

    def about(code: str, account: int) -> bool:
        return any(n["code"] == code and f"(account {account})" in n["text"] for n in notes)

    for page in pages:
        for field in ("problems", "year_end_transfers", "estimated_prices"):
            for n in page.get(field, []):
                assert {"code": n["code"], "text": plain(n["text"])} in notes
        for i in page.get("left_out", []):
            assert about("left_out", i)
        for field, code in (("outdated", "outdated"), ("estimates", "estimated_months"),
                            ("estimated_history", "estimated_history"),
                            ("properties", "estimated_property")):  # fmt: skip
            for x in page.get(field, []):
                assert about(code, x["account_id"]), (field, x)
        for x in page.get("approximate_values") or page.get("approximate", []):
            assert any(
                n["code"] == "approximate" and APPROXIMATE[x["kind"]] in n["text"]
                and re.search(rf"(For:|;) {re.escape(x['name'])}[,;.]", n["text"])
                and ("rests on it" in n["text"] or not x["in_value"]) for n in notes
            ), x  # fmt: skip
    # Each security is named once for each way, and no command of the command line is repeated.
    assert len({n["text"].split(": ")[1] for n in notes if n["code"] == "approximate"}) <= 8
    assert "`tik" not in text


def says(text: str, *values: str) -> None:
    for value in values:
        assert value in text, value


def test_the_summary_is_the_home_pages(a: Assistant, small: int) -> None:
    for view in View:
        for group in GROUPS:
            check_summary(a, small, **given(view=view, group=group))
    check_summary(a, small, currency="USD")
    check_summary(a, small, currency="USD", group="investments", view="pre_tax", end="2025-12-31")
    data, text = result(a, "get_summary")
    assert {h["what"] for h in data["holdings"]} >= {"security", "cash", "property"}
    assert len(data["groups"]) == 3 and "view: net (after costs and tax)" in text
    assert "Never compute a total" in text


def check_summary(a: Assistant, demo: int, **asked: Any) -> None:
    currency = asked.get("currency", "ILS")
    page = get(a, demo, "analytics/summary", **asked)
    held = get(
        a,
        demo,
        "analytics/allocation",
        **{"day" if k == "end" else k: v for k, v in asked.items() if k != "view"},
    )
    data, text = result(a, "get_summary", **asked)
    same(data["stated"], page, "currency", "view", "end")
    assert data["stated"]["group"] == asked.get("group")
    assert (data["stated"]["returns"] == "nominal") == (currency == "USD")
    pairs = list(zip([data["total"], *data["groups"], *data["accounts"]],
                     [page["total"], *page["group_totals"], *page["lines"]],
                     strict=True))  # fmt: skip
    for mine, line in pairs:
        same(mine, line, "value", "share", "group", "since", "nominal", "real",
             "this_year", "valued_to", "exact_from")  # fmt: skip
        assert (mine["account"] or {}).get("id") == line["account_id"]
        says(text, money(D(line["value"]), currency))
        if line["nominal"]["rate"] is not None:
            says(text, percent(line["nominal"]["rate"]))
        if line["real"] and line["real"]["rate"] is not None:
            says(text, f"real {percent(line['real']['rate'])}")
        if line["this_year"]:
            says(text, f"gained {money(D(line['this_year']['gain']), currency)}")
            assert ("less the tax added back" in text) is (page["view"] == "pre_tax")
        for n in line["notes"]:
            assert any(x["code"] == n["code"] and x["text"].endswith(plain(n["text"]))
                       for x in data["notes"])  # fmt: skip
        for w in line["warnings"]:
            assert any(x["text"].endswith(plain(w)) for x in data["notes"])
    for mine, h in zip(data["holdings"], held["holdings"], strict=True):
        same(mine, h, "account_id", "currency", "value", "quantity", "price", "weight")
        assert (mine["security"] or {}).get("id") == h["security_id"]
        says(text, money(D(h["value"]), currency))
    assert (
        D(data["total"]["cash"])
        == sum((D(h["value"]) for h in data["holdings"] if h["what"] == "cash"), D())
        == sum((D(x["cash"]) for x in data["accounts"]), D())
    )
    every_note(data, text, page, held)


@pytest.mark.parametrize("by", ["year", "security"])
def test_the_returns_are_the_returns_pages(a: Assistant, small: int, by: str) -> None:
    for view in View:
        for group in GROUPS:
            check_returns(a, small, by=by, **given(view=view, group=group))
    check_returns(a, small, by=by, currency="USD")
    one = result(a, "list_accounts")[0]["accounts"][0]["id"]
    check_returns(a, small, by=by, account_id=one, start="2024-03-01", end="2025-06-30")
    if by == "security":
        check_returns(a, small, by=by, yearly=True)


def check_returns(a: Assistant, demo: int, **asked: Any) -> None:
    page = get(a, demo, "analytics/returns", **asked)
    data, text = result(a, "get_returns", **asked)
    stated, currency = data["stated"], asked.get("currency", "ILS")
    assert (stated["currency"], stated["view"], stated["end"], stated["start"]) == (
        currency, asked.get("view", "net"), page["end"], asked.get("start"))  # fmt: skip
    assert (stated["account"] or {}).get("id") == asked.get("account_id")
    rows, n = [(text, r) for r in data["returns"]], 1
    while data["page"]["more"]:
        n += 1
        data, text = result(a, "get_returns", **asked, page=n)
        rows += [(text, r) for r in data["returns"]]
    whole = page["all_time"] if asked["by"] == "year" or asked.get("yearly") else page["rows"]
    years = page["rows"] if whole is not page["rows"] else []
    assert len(rows) == data["page"]["matching"] == len(whole) + len(years)

    def key(of: str, r: dict[str, Any], account: Any, security: Any) -> tuple[Any, ...]:
        return of, account, security, r["start"]

    expected = {
        key(of, r, r["account_id"], r["security_id"]): r
        for of, some in (("whole_period", whole), ("year", years))
        for r in some
    }
    assert len(expected) == len(rows)
    for said, r in rows:
        theirs = expected[key(r["of"], r, (r["account"] or {}).get("id"),
                              (r["security"] or {}).get("id"))]  # fmt: skip
        same(r, theirs, "start", "end", "partial", "mwr", "twr", "real_mwr", "real_twr",
             "inflation", "valued_to", "exact_from", "held_at_end")  # fmt: skip
        check_risk(r, theirs["risk"], said)
        for rate in (r["mwr"], r["twr"], r["real_mwr"], r["real_twr"]):
            if rate and rate["rate"] is not None:
                says(said, percent(rate["rate"]))
    every_note(data, text, page)
    if asked["by"] == "security":
        assert data["gains"] == [] and "before the accounts' own fees" in text
        return
    if rows[0][1]["account"] is None:  # the total comes first, then the latest year
        assert [r["of"] for _, r in rows[:2]] == ["whole_period", "year"]
        assert rows[1][1]["start"] > rows[2][1]["start"]
    home = get(a, demo, "analytics/summary", **given(
        view=asked.get("view"), group=asked.get("group"), currency=asked.get("currency"),
        end=asked.get("end"),
    ))  # fmt: skip
    lines = [x for x in [home["total"], *home["group_totals"], *home["lines"]]
             if asked.get("account_id") in (None, x["account_id"])]  # fmt: skip
    assert [g["change"] for g in data["gains"]] == [x["this_year"] for x in lines]
    assert [(g["account"] or {}).get("id") for g in data["gains"]] == [
        x["account_id"] for x in lines
    ]
    assert f"Gained in {page['end'][:4]}" in text


def check_risk(r: dict[str, Any], page: dict[str, Any] | None, text: str) -> None:
    """The period's risk figures are the route's, and its line says each, or why there is none."""
    mine = r["risk"]
    if page is None:
        assert mine is None
        return
    assert r["of"] == "whole_period"
    same(mine, page, "start", "months", "nominal", "real", "sharpe")

    def reason(n: dict[str, Any] | None) -> dict[str, Any] | None:
        return n and {"code": n["code"], "text": plain(n["text"])}

    reasons = ("why", "no_real", "no_sharpe")
    assert {k: mine[k] for k in reasons} == {k: reason(page[k]) for k in reasons}
    assert [(x["account"]["id"], x["why"]) for x in mine["left_out"]] == [
        (x["account_id"], reason(x["why"])) for x in page["left_out"]
    ]
    of = r["security"] or r["account"]
    start = f"- {of['name']} (" if of else "- Total, "
    (line,) = [x for x in text.split("\n") if x.startswith(start) and "whole period: " in x
               and (not of or f" {of['id']}" in x.split("whole period: ")[0])]  # fmt: skip
    says(line, *(mine[k]["text"] for k in reasons if mine[k]))
    says(line, *(x["why"]["text"] for x in mine["left_out"]))
    for moves in (mine["nominal"], mine["real"]):
        if moves:
            says(line, f"volatility {percent(moves['volatility'])}", percent(moves["fall"]))
    if mine["sharpe"] is not None:
        says(line, f"Sharpe ratio {mine['sharpe']:.2f}")
    assert ("; no risk figures" in line) is (mine["nominal"] is None)


def test_the_risk_figures_are_the_returns_pages(a: Assistant) -> None:
    """Two whole years of an account (+3% and -1% in turn), beside one whose reports give a whole
    period's gain in one sum and one with a few days."""
    portfolio_id = pid(a.browser)
    with db(a.browser.client).sessions.begin() as s:
        flat_cpi(s)
        w = World(s)
        s.delete(w.portfolio)
        w.portfolio = s.get_one(Portfolio, portfolio_id)
        level, prices = D(100), {date(2024, 1, 1): "100"}
        for i in range(24):
            level *= D("0.99") if i % 2 else D("1.03")
            day = month_end(date(2024 + i // 12, i % 12 + 1, 1))
            prices[day] = str(level.quantize(D("1e-12")))
            s.add(RiskFreeRate(currency="ILS", month=f"{day:%Y-%m}", rate=D("2.4")))
        x = w.security("7400001", prices)
        ids = {}
        for name, start, type_ in (("Bumpy", date(2024, 1, 1), None),
                                   ("Yearly", date(2024, 1, 1), TransactionType.FUND_RETURN),
                                   ("New", date(2025, 12, 1), None)):  # fmt: skip
            account = brokerage(s, w.portfolio, name)
            ids[name] = account.id
            file = w.file(account, period=(start, date(2025, 12, 31)))
            price = D(prices[max(d for d in prices if d <= start)])
            w.row(file, start, TransactionType.CASH_DEPOSIT, str(price * 10))
            w.row(file, start, TransactionType.BUY, str(-price * 10), x, "10")
            if type_:
                w.row(file, date(2025, 6, 30), type_, "1")
    a.connect(portfolio_id, "details")
    asked = {"end": "2025-12-31"}
    check_returns(a, portfolio_id, by="year", **asked)
    data, text = result(a, "get_returns", **asked)
    risks = {(r["account"] or {}).get("id"): r["risk"] for r in data["returns"]
             if r["of"] == "whole_period"}  # fmt: skip
    bumpy = risks[ids["Bumpy"]]
    assert bumpy["months"] == 24 and bumpy["left_out"] == []
    assert bumpy["nominal"]["volatility"] == pytest.approx(0.0707713, abs=1e-6)
    assert bumpy["sharpe"] == pytest.approx(1.356466, abs=1e-5)
    says(text, "risk, from 24 whole months since 01/01/2024: nominal volatility 7.08% a year, "
         "worst fall -1.00% from 31/01/2024 to 29/02/2024; real volatility 7.08% a year",
         "Sharpe ratio 1.36",
         "no risk figures: needs at least 24 whole months of returns, and there are")  # fmt: skip
    assert risks[ids["Yearly"]]["why"]["code"] == "risk_gain_in_one_sum"
    assert [x["account"]["name"] for x in risks[None]["left_out"]] == ["Yearly"]
    assert f"; without Yearly (account {ids['Yearly']}) (its reports give" in text
    check_returns(a, portfolio_id, by="security", **asked)
    check_returns(a, portfolio_id, by="security", yearly=True, **asked)
    data, text = result(a, "get_returns", by="security", yearly=True, **asked)
    assert all(r["risk"] is None for r in data["returns"])
    assert "For their risk figures, ask without `yearly`." in text
    # Dollars have no rates here: the Sharpe ratio alone is missing, and says why.
    with db(a.browser.client).sessions.begin() as s:
        dollars(s)
    check_returns(a, portfolio_id, by="year", currency="USD", **asked)
    data, text = result(a, "get_returns", currency="USD", **asked)
    risk = next(r["risk"] for r in data["returns"]
                if (r["account"] or {}).get("id") == ids["Bumpy"] and r["risk"])  # fmt: skip
    assert risk["nominal"] and risk["real"] is None
    assert risk["no_sharpe"]["code"] == "risk_no_rate"
    assert "Sharpe ratio not available (the USD risk-free rate for 01/2024 isn't stored)" in text


def test_the_words_of_risk_figures_that_are_missing() -> None:
    first, second = (AccountRef(id=i, name=n) for i, n in ((1, "Flat"), (2, "Pension")))
    one, two = (Said(code=c, text=c) for c in ("one", "two"))
    left = [returns.LeftOut(account=first, why=one), returns.LeftOut(account=second, why=two)]
    none = returns.Risk(start=None, months=0, nominal=None, real=None, sharpe=None, why=one,
                        no_real=None, no_sharpe=None, left_out=left[:1])  # fmt: skip
    assert returns._risk_text(none, first) == "no risk figures: one"
    # A total of nothing but accounts left out: each with its own reason, the first's not twice.
    assert returns._risk_text(none.model_copy(update={"left_out": left}), None) == (
        "no risk figures; they can't count Flat (account 1) (one), Pension (account 2) (two)"
    )
    short = none.model_copy(update={"why": Said(code="short", text="too short")})
    assert returns._risk_text(short, None) == (
        "no risk figures: too short; they can't count Flat (account 1) (one)"
    )
    moves = MovesOut(volatility=0.1, fall=0.0, peak=None, trough=None)
    found = none.model_copy(update={"start": date(2024, 1, 1), "months": 24, "nominal": moves,
                                    "why": None, "left_out": [], "no_real": one,
                                    "sharpe": -0.001})  # fmt: skip
    assert returns._risk_text(found, None) == (
        "risk, from 24 whole months since 01/01/2024: nominal volatility 10.00% a year, worst "
        "fall 0.00%; real not available (one); Sharpe ratio 0.00"
    )
    real = MovesOut(volatility=0.2, fall=-0.3, peak=date(2024, 2, 29), trough=date(2024, 5, 31))
    moved = moves.model_copy(update={"fall": -0.25, "peak": date(2024, 3, 31),
                                     "trough": date(2024, 4, 30)})  # fmt: skip
    both = found.model_copy(update={"nominal": moved, "real": real, "no_real": None,
                                    "sharpe": 1.5})  # fmt: skip
    assert returns._risk_text(both, None) == (
        "risk, from 24 whole months since 01/01/2024: nominal volatility 10.00% a year, worst "
        "fall -25.00% from 31/03/2024 to 30/04/2024; real volatility 20.00% a year, worst fall "
        "-30.00% from 29/02/2024 to 31/05/2024; Sharpe ratio 1.50"
    )


def test_the_costs_are_the_costs_pages(
    a: Assistant, small: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(costs, "ROWS", 7)
    one = result(a, "list_accounts")[0]["accounts"][0]["id"]
    asks = [given(group=g, currency=c) for g in GROUPS for c in ("ILS", "USD")]
    for asked in [*asks, {"account_id": one, "end": "2025-06-30"}]:
        check_costs(a, small, **asked)


def counted(figure: dict[str, Any] | None) -> dict[str, Any] | None:
    """The page's figure as the tool gives it: how many funds aren't counted, not which."""
    return figure and {**figure, **{k: len(figure[k]) for k in ("funds_without_fee",
                                                                "funds_unvalued")}}  # fmt: skip


def check_costs(a: Assistant, demo: int, **asked: Any) -> None:
    page = get(a, demo, "analytics/costs", **asked)
    data, text = result(a, "get_costs", **asked)
    same(data["stated"], page, "currency", "end")
    assert data["stated"]["view"] is None and "view: none" in text
    assert data["this_year"] == counted(page["to_date"])
    assert data["all_time"] == counted(page["all_time"])
    assert data["same_days_last_year"] == counted(page["same_period_last_year"])
    assert data["years"] == [counted(y) for y in page["totals"]]
    # Each fund once, with the years whose figures it isn't counted in, and in the text too.
    for field, years in (("funds_without_fee", "no_fee_in"), ("funds_unvalued", "unvalued_in")):
        assert {f["id"]: g[years] for g in data["funds_not_counted"] if g[years]
                for f in g["funds"]} == {
            i: costs._years(y["year"] for y in page["totals"] if i in y[field])
            for c in [*page["totals"], *page["rows"], page["to_date"], page["all_time"],
                      page["same_period_last_year"]] if c for i in c[field]
        }  # fmt: skip
    for f in (f for g in data["funds_not_counted"] for f in g["funds"]):
        assert len(re.findall(rf"\(security {f['id']}[,)]", text)) == 1
    rows, part, n = data["by_account"], data["page"], 1
    while part["more"]:
        n += 1
        more, _ = result(a, "get_costs", **asked, page=n)
        rows, part = rows + more["by_account"], more["page"]
    assert len(rows) == part["matching"] and [r["year"] for r in rows] == sorted(
        (r["year"] for r in rows), reverse=True)  # fmt: skip
    assert sorted(rows, key=repr) == sorted(map(counted, page["rows"]), key=repr)
    currency = page["currency"]
    for c in [data["this_year"], data["all_time"], *data["years"], *data["by_account"]]:
        least = "at least " if c["total_is_minimum"] else ""
        says(text, f": {least}{money(D(c['total']), currency)}")
        says(text, *(money(D(c[k]), currency) for k in (
            "trading", "account_fees", "crypto", "property_costs", "mortgage_interest",
            "mortgage_fees", "fund_fees") if D(c[k] or 0)))  # fmt: skip
    every_note(data, text, page)


def test_the_allocation_is_the_allocation_pages(a: Assistant, small: int) -> None:
    one = result(a, "list_accounts")[0]["accounts"][0]["id"]
    asks = [given(group=g, currency=c) for g in GROUPS for c in ("ILS", "USD")]
    for asked in [*asks, {"account_id": one, "day": "2025-06-30"}]:
        check_allocation(a, small, **asked)
    with db(a.browser.client).sessions.begin() as s:
        s.query(SecurityTag).delete()
        s.query(PortfolioTag).delete()
    data, text = result(a, "get_allocation")
    assert data["by_tag"] == [] and "the portfolio has no tags" in text


def check_allocation(a: Assistant, demo: int, **asked: Any) -> None:
    page = get(a, demo, "analytics/allocation", **asked)
    data, text = result(a, "get_allocation", **asked)
    slices = ("by_class", "by_region", "by_style", "by_manager", "by_currency",
              "by_currency_exposure", "by_account")  # fmt: skip
    same(data, page, "total", "exposure", "margin", "mortgages", "stocks", "concentration",
         *slices)  # fmt: skip
    day = page["day"]
    assert (data["stated"]["start"], data["stated"]["end"]) == (day, day)
    assert f"days: {date.fromisoformat(day):%d/%m/%Y};" in text
    currency = page["currency"]
    for s in [x for name in slices for x in page[name]]:
        says(text, money(D(s["value"]), currency))
    tags = get(a, demo, "analytics/returns", by="tag", **{
        "end" if k == "day" else k: v for k, v in asked.items()
    })  # fmt: skip
    assert [(t["kind"], t["name"], t["value"]) for t in data["by_tag"]] == [
        (t["kind"], t["name"], t["value"]) for t in tags["tags"]
    ]
    assert data["tags_overlap"] is tags["overlap"]
    assert all(f'Tag "{t["name"]}"' in text for t in data["by_tag"] if t["kind"] == "tag")
    every_note(data, text, page)
    named = {s["id"] for s in data["securities"]}
    assert {i for t in data["by_tag"] for i in t["security_ids"]} <= named


def test_the_demos_figures_are_the_pages(a: Assistant, demo: int) -> None:
    """A portfolio with everything pages show: tracks, history typed by hand, tags, homes."""
    check_summary(a, demo)
    check_returns(a, demo, by="year")
    check_returns(a, demo, by="security")
    check_costs(a, demo)
    check_allocation(a, demo)
    data, text = result(a, "get_summary")
    assert "fund_balance" in {h["what"] for h in data["holdings"]}
    assert "includes manual history" in text


def test_the_transactions_are_the_transactions_pages(
    a: Assistant, demo: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    everything = get(a, demo, "transactions", page_size=500)
    accounts = {t["account_id"] for t in everything["items"]}
    security = next(t["security_id"] for t in everything["items"] if t["security_id"])
    data, text = result(a, "list_transactions")
    assert data["page"] == {"page": 1, "page_size": 50, "matching": everything["total"],
                            "more": True}  # fmt: skip
    assert len(data["transactions"]) == 50 and "There are more: ask for page 2" in text
    asks: list[tuple[dict[str, Any], dict[str, Any]]] = [
        ({}, {}),
        ({"page": 3, "order": "asc"}, {"page": 3, "order": "asc"}),
        *(({"account_id": i}, {"account_id": i}) for i in accounts),
        ({"security_id": security}, {"security_id": security}),
        ({"types": ["BUY", "DIVIDEND"]}, {"type": ["BUY", "DIVIDEND"]}),
        ({"property_items": ["rent"]}, {"property_item": ["rent"]}),
        ({"date_from": "2024-01-01", "date_to": "2024-06-30"},
         {"from": "2024-01-01", "to": "2024-06-30"}),
        ({"search": "ishares\x00"}, {"q": "ishares"}),
        ({"external": True}, {"external": True}),
        ({"external": False}, {"external": False}),
        ({"page": 10_000}, {"page": 10_000}),
    ]  # fmt: skip
    kinds = set()
    for mine, theirs in asks:
        page = get(a, demo, "transactions", page_size=50, **theirs)
        data, text = result(a, "list_transactions", **mine)
        assert data["totals"] == page["totals"] and data["page"]["matching"] == page["total"]
        assert data["page"]["more"] is (data["page"]["page"] * 50 < page["total"])
        assert len(data["transactions"]) == len(page["items"])
        for row, t in zip(data["transactions"], page["items"], strict=True):
            left = {"import_id", "transfer_ref", "account_id", "security_id", "amount_ccy",
                    "amount_ils", "amount_in_ils"}  # fmt: skip
            same(row, t, *(t.keys() - left))
            assert row["account"]["id"] == t["account_id"]
            assert (row["security"] or {}).get("id") == t["security_id"]
            assert (row["amount"], row["amount_ils"]) == (t["amount_ccy"], t["amount_in_ils"])
            line = next(x for x in text.split("\n") if x.endswith(f"(transaction {t['id']})"))
            says(line, f"{t['amount_ccy']} {t['currency']}", t["raw_action"])
            says(line, *(str(t[k]) for k in ("quantity", "price", "raw_description", "notes",
                                             "file_name") if t[k]))  # fmt: skip
            says(line, *(t[k] for k in ("commission", "custody_fee", "tax_il", "tax_foreign")
                         if D(t[k])))  # fmt: skip
            assert ("by hand" in line) is t["manual"]
            kinds.add(t["type"])
        totals = page["totals"]
        says(text, *(money(D(totals[k]), "ILS") for k in ("into", "out_of", "costs")))
        assert [n["code"] for n in data["notes"]] == [
            k for k in ("unvalued", "approximate") if totals[k]
        ]
    assert len(kinds) > 8


def test_the_text_of_a_row_says_what_it_is() -> None:
    row = transactions.Row(
        id=1, account={"id": 2, "name": "Broker"}, security=None, value_date=date(2025, 3, 4),
        trade_date=date(2025, 3, 2), type=TransactionType.CASH_WITHDRAWAL, property_item=None,
        raw_action="Moved", raw_description=None, quantity=None, price=None, price_unit=None,
        currency="USD", amount=D("-10.5"), amount_ils=D("-38.85"), fx_rate=D("3.7"),
        commission=D(0), custody_fee=D("0.25"), tax_il=D(0), tax_foreign=D(0), external=True,
        direction="out", flow_ils=D("38.85"), paired=True,
        crosses_groups={"from_group": "investments", "to_group": "retirement"}, manual=True,
        corrected=True, estimate="unreported", file_name=None, notes="a note",
    )  # fmt: skip
    text = transactions._row_text(row)
    says(text, "04/03/2025, Broker (account 2): cash withdrawal, -10.5 USD", "traded on 02/03/2025",
         "-38.85 ILS", "a rate of 3.7", "custody fee 0.25 USD", "out of the portfolio, 38.85 ILS",
         "one side of a transfer", "from group investments to group retirement",
         "a correction typed by hand", "no report covers", "notes: a note")  # fmt: skip
    row = row.model_copy(update={"corrected": False, "estimate": "track", "price": D(120),
                                 "quantity": D(3), "price_unit": PriceUnit.AGOROT,
                                 "direction": None, "flow_ils": None})  # fmt: skip
    says(transactions._row_text(row), "in no official report", "the pension's track",
         "3 units at 120 agorot", "across the portfolio")  # fmt: skip
    row = row.model_copy(update={"typed": True, "cost_kind": "purchase_tax"})
    says(
        transactions._row_text(row), "a cost of buying typed in the property's form (purchase tax)"
    )
    assert "before the purchase" not in transactions._row_text(row)
    row = row.model_copy(update={"counts_on": date(2025, 4, 1)})
    says(transactions._row_text(row), "04/03/2025",
         "paid before the purchase, and counts on its day, 01/04/2025")  # fmt: skip


# --- accounts with problems ----------------------------------------------------------------------


def test_outdated_and_left_out_accounts_are_said_with_every_figure(a: Assistant) -> None:
    """Accounts whose data fails a check, has a gap, or has no price."""
    portfolio_id = pid(a.browser)
    made(a)
    a.connect(portfolio_id, "details")
    seen = set()
    for tool, page in (("get_summary", "summary"), ("get_returns", "returns"),
                       ("get_costs", "costs"), ("get_allocation", "allocation")):  # fmt: skip
        found = get(a, portfolio_id, f"analytics/{page}")
        data, text = result(a, tool)
        every_note(data, text, found)
        seen |= {n["code"] for n in data["notes"]}
        if tool == "get_summary":
            assert found["outdated"] and found["problems"] and found["left_out"]
    assert {"outdated", "left_out", "approximate"} <= seen


def test_an_empty_portfolio_has_answers(a: Assistant) -> None:
    a.connect(pid(a.browser), "details")
    data, text = result(a, "get_summary")
    assert data["total"] is None and data["holdings"] == []
    assert "no account has a value yet" in text and "Notes:\nnone." in text
    assert result(a, "get_returns")[0]["returns"] == []
    assert result(a, "get_costs")[0]["years"] == []
    assert result(a, "get_allocation")[0]["total"] == "0"
    data, text = result(a, "list_transactions")
    assert data["page"]["matching"] == 0 and data["page"]["more"] is False


# --- what is refused -----------------------------------------------------------------------------


def test_without_the_permission_none_of_them_runs(
    a: Assistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert [t.name for t in tools.TOOLS if t.needs is Permission.DETAILS] == NAMES
    ran: list[str] = []
    monkeypatch.setattr(tools.calling, "caller", lambda: ran.append("ran"))
    b = a.browser
    a.connect(pid(b))
    listed = {t["name"]: t for t in a.rpc("tools/list").json()["result"]["tools"]}
    for name in NAMES:
        resp = a.call(name)
        assert (resp.status_code, resp.json()["error"]) == (403, "insufficient_scope")
        assert challenge(resp)["scope"] == "read details"
        assert "when they connect this assistant" in listed[name]["description"]
    assert ran == []


def test_turned_off_in_settings_they_stop_at_the_next_call(a: Assistant) -> None:
    b = a.browser
    a.connect(pid(b), "details")
    assert all(a.call(name).status_code == 200 for name in NAMES)
    [connection] = b.client.get("/api/connector/connections").json()
    url = f"/api/connector/connections/{connection['id']}"
    assert b.client.patch(url, json={"turn_off": "details"}).status_code == 204
    assert {a.call(name).status_code for name in NAMES} == {403}
    assert a.renew(scope="read details").status_code == 200
    assert {a.call(name).status_code for name in NAMES} == {403}
    assert a.call("list_accounts").status_code == 200


def test_a_viewer_reads_what_the_app_gives_them(a: Assistant) -> None:
    b, family = a.browser, pid(a.browser)
    made(a)
    share(b, OTHER, Role.VIEW)
    b.enter(OTHER)
    a.connect(family, "details")
    page = get(a, family, "analytics/summary")
    assert result(a, "get_summary")[0]["total"]["value"] == page["total"]["value"]


def test_another_portfolio_is_as_if_it_isnt_there(a: Assistant) -> None:
    b = a.browser
    mine, second = pid(b), b.portfolio("Second")
    theirs = made(a, second)
    with db(b.client).sessions.begin() as s:
        brokerage(s, s.get_one(Portfolio, mine), "My own")
    a.connect(mine, "details")
    account = theirs.accounts["Quiet"]
    for tool in NAMES[1:]:
        said = refusal(a, tool, account_id=account)
        assert said == refusal(a, tool, account_id=999_999).replace("999999", str(account))
        assert said == f"No account {account}."
    asked = result(a, "list_transactions", security_id=theirs.securities["old"])
    nothing = result(a, "list_transactions", security_id=999_999)
    assert asked == nothing and asked[0]["transactions"] == []
    for tool in NAMES:
        data, text = result(a, tool)
        assert not any(name in text for name in theirs.accounts if name != "Broker")
        assert "S73000" not in text and "Example Index ETF" not in str(data)


def test_what_the_page_refuses_is_said(a: Assistant) -> None:
    a.connect(pid(a.browser), "details")
    later = str(date.today() + timedelta(days=5))
    for tool, argument in (("get_summary", "end"), ("get_returns", "end"), ("get_costs", "end"),
                           ("get_allocation", "day")):  # fmt: skip
        assert refusal(a, tool, **{argument: later}) == "The end date is in the future."
    days = {"start": "2025-02-01", "end": "2025-01-01"}
    assert refusal(a, "get_returns", **days) == "Start is after end."
    days = {"date_from": "2025-02-01", "date_to": "2025-01-01"}
    assert refusal(a, "list_transactions", **days) == "From is after to."
    for tool, wrong in (("get_summary", {"currency": "usd"}), ("get_returns", {"view": "best"}),
                        ("get_costs", {"account_id": 0}), ("get_allocation", {"group": "x"}),
                        ("list_transactions", {"page": 0})):  # fmt: skip
        assert a.call(tool, **wrong).json()["result"]["isError"] is True


# --- the words -----------------------------------------------------------------------------------


def test_amounts_and_rates_in_words() -> None:
    assert money(D("1234567.005"), "ILS") == "1,234,567.01 ILS"
    assert money(D("-0.001"), "USD") == "0.00 USD" and money(D("-12.3"), "USD") == "-12.30 USD"
    assert percent(0.0512) == "5.12%" and percent(-0.000001) == "0.00%"


def home(**changes: Any) -> PropertyEstimateOut:
    return PropertyEstimateOut.model_validate({
        "account_id": 1, "currency": "ILS", "value": "1000000", "low": "900000",
        "high": "1100000", "basis": "district_index", "index_day": "2025-04-30",
        "checked_day": "2023-05-01", "checked_kind": "purchase", "checked_month_only": True,
        "has_purchase": True, "lived_in": False, "owed": "0", "equity": "1000000",
        "mortgage_as_of": None, "mortgage_known_from": None, "mortgage_missing_years": [],
        "before_mortgage": False, **changes,
    })  # fmt: skip


def test_a_propertys_note_says_what_its_value_rests_on() -> None:
    said = _property(home(), "Flat")
    says(said, "1,000,000.00 ILS, likely between 900,000.00 ILS and 1,100,000.00 ILS")
    says(said, "district's house-price index up to 30/04/2025.", "the purchase price, 05/2023.")
    assert "mortgage" not in said
    said = _property(home(index_day=None, has_purchase=False, checked_month_only=False), "Flat")
    says(said, "house-price index. ", "01/05/2023.", "no purchase history")
    owing = home(owed="400000", equity="600000", mortgage_as_of="2024-12-31",
                 mortgage_known_from="2024-01-01", mortgage_missing_years=[2022, 2023])  # fmt: skip
    says(_property(owing, "Flat"), "Owed on its mortgage: 400,000.00 ILS", "31/12/2024",
         "leaves 600,000.00 ILS", "figures start on 01/01/2024",
         "of 2022, 2023 are missing, so what it owed before then doesn't count")  # fmt: skip
    assert "no rate" not in _property(owing, "Flat")
    for owed, equity, why in (("1000000", "0", "fully financed by its mortgage"),
                              ("1050000", "-50000", "worth less than its mortgage")):  # fmt: skip
        loan = {"owed": owed, "equity": equity, "mortgage_as_of": "2024-12-31"}
        says(_property(home(**loan), "Flat"), "no rate of return", why)
        assert "no rate" not in _property(home(**loan, lived_in=True), "Flat")
    unknown = home(owed=None, equity=None)
    says(_property(unknown, "Flat"), "isn't known on this day")
    says(_property(home(before_mortgage=True, lived_in=True), "Flat"), "as if without it",
         "in no return")  # fmt: skip


def test_a_years_gain_in_words() -> None:
    changed = ChangeOut(start=date(2026, 1, 1), end=date(2026, 6, 30), opening=D(100),
                        deposits=D(50), gain=D(10), change=D(60), closing=D(160))  # fmt: skip
    end = date(2026, 6, 30)
    endings = {View.NET: "50.00 ILS is net money put in",
               View.PRE_TAX: "net money put in, less the tax added back",
               View.GROSS_OF_FEES: "net money put in, less the fees added back"}  # fmt: skip
    for view, ending in endings.items():
        text = gain_text(changed, None, end, "ILS", view)
        assert "it gained 10.00 ILS" in text and text.endswith(ending)
    assert gain_text(None, date(2025, 12, 31), end, "ILS", View.NET) == (
        "no gain or loss in 2026, as it is valued only to 31/12/2025")  # fmt: skip
    assert "can't be computed" in gain_text(None, None, end, "ILS", View.NET)


def test_no_command_is_passed_on() -> None:
    split = "Yahoo doesn't list this split: record it with `tik split 1 02/03/2025 2`, or set"
    assert (
        plain(split)
        == "Yahoo doesn't list this split: tik's admin can record it in the security's "
        "details in tik, or set"
    )
    assert plain(str(incomplete(Account(display_name="Broker")))) == (
        "Broker: its data isn't complete (tik's Data page says what is missing)")  # fmt: skip
    assert plain("see `tik anything --new`") == "see tik's Data page"


def test_approximate_prices_are_merged_into_a_note_for_each_way() -> None:
    def price(last: date, as_of: date | None, in_value: bool, kind: str = "last_price") -> Any:
        return ApproximateOut.model_validate({
            "what": "price", "name": "A fund (1)", "kind": kind, "days": 1, "first": last,
            "last": last, "security_id": 1, "as_of": as_of, "in_value": in_value,
        })  # fmt: skip

    early, late = date(2025, 1, 2), date(2025, 3, 4)
    [note] = approximate_notes([price(late, early, True)], [price(early, early, False)])
    assert note.text == (
        "Approximate prices (on days from 02/01/2025 to 04/03/2025, and the value at the end "
        "rests on it): the last known price. For: A fund (1), of 02/01/2025."
    )
    [note] = approximate_notes([price(late, early, True), price(late, late, True)])
    assert "A fund (1), of 02/01/2025; A fund (1), of 04/03/2025." in note.text
    assert (
        len(approximate_notes([price(late, early, True), price(late, None, False, "trade")])) == 2
    )


def test_the_less_usual_lines() -> None:
    reason = {"code": "x", "params": {}, "text": "Why."}
    late = OutdatedOut.model_validate({"account_id": 1, "as_of": "2025-01-02", "value": "5",
                                       "reason": reason, "without_report": True})  # fmt: skip
    says(_outdated(late, "Broker", "ILS"), "5.00 ILS, without a holdings report", "Why.")
    both = TransactionTotals(into=D(1), out_of=D(2), costs=D(0), unvalued=3, approximate=4)
    assert [n.code for n in transactions._notes(both)] == ["unvalued", "approximate"]
    held = {"account_id": 1, "security_id": None, "is_property": False, "is_mortgage": True}
    assert summary._what(HoldingOut.model_construct(**held)) == "mortgage"
    assert costs._years([2021, 2019, 2022, 2023, 2026]) == "2019, 2021-2023, 2026"
    assert costs._years([]) is None
    some = [costs.FundRef(id=4, name="A fund", known_by="number 77"),
            costs.FundRef(id=5, name="Other", known_by=None)]  # fmt: skip
    group = costs.FundsNotCounted(no_fee_in="2025", unvalued_in="2024-2026", funds=some)
    assert costs._group_text(group) == (
        "no fee known on some days of 2025 and not valued on some days of 2024-2026: "
        "A fund (security 4, number 77); Other (security 5)"
    )
    partly = costs.PeriodCosts(
        start=date(2026, 1, 1), end=date(2026, 6, 30), trading=D(0), account_fees=D(0),
        crypto=D(0), property_costs=D(0), property_costs_by_item=[], mortgage_interest=D(7),
        mortgage_fees=D(0), mortgage_partial=True, fund_fees=D(0), fund_fees_state="minimum",
        fund_fees_share=None, total=D(7), total_is_minimum=True, share=None, pace=None,
        pace_share=None, funds_without_fee=2, funds_unvalued=1,
        accounts_left_out=[],
    )  # fmt: skip
    text = costs._text(partly, "This year", "ILS", {})
    says(text, "at least 7.00 ILS", "mortgage interest 7.00 ILS", "so it is at least this much",
         "no fee is known for 2 funds; 1 fund couldn't be valued on some days")  # fmt: skip
    unknown = partly.model_copy(update={"mortgage_interest": D(0)})
    says(costs._text(unknown, "This year", "ILS", {}), "interest of these days isn't known yet")
    bonds = ClassSliceOut(key="bonds", value=D(9), share=0.5, estimated=False,
                          guaranteed_value=D(3), guaranteed_share=0.25)  # fmt: skip
    assert allocation._guaranteed(bonds, "ILS") == (
        ", of which designated (guaranteed) bonds 3.00 ILS, 25.00%")  # fmt: skip


def test_the_funds_not_counted_are_grouped_by_their_years(a: Assistant) -> None:
    def year(n: int, no_fee: list[int], unvalued: list[int]) -> YearCostsOut:
        return YearCostsOut.model_construct(year=n, funds_without_fee=no_fee,
                                            funds_unvalued=unvalued)  # fmt: skip

    with db(a.browser.client).sessions() as s:
        found = [Security(name=f"Fund {n}", currency="ILS", price_unit=PriceUnit.AGOROT,
                          kind=SecurityKind.ETF, **known)
                 for n, known in enumerate([{"tase_number": "7500001", "isin": "IE00INVENTED"},
                                            {"tase_number": "7500002"}, {"ticker": "INV"}, {}])
                 ]  # fmt: skip
        s.add_all(found)
        s.flush()
        one, two, both, late = (x.id for x in found)
        who = Caller(connection_id=0, user_id=0, portfolio_id=pid(a.browser), role=Role.MANAGE,
                     allowed=frozenset({Permission.DETAILS}), client="", demo=False)  # fmt: skip
        groups = costs._not_counted(s, Names(s, who), [
            year(2023, [one], []), year(2024, [one, both], [two, both]),
            year(2026, [one], [two, late]),
        ])  # fmt: skip
    assert [(g.no_fee_in, g.unvalued_in, [(f.id, f.known_by) for f in g.funds])
            for g in groups] == [
        ("2023-2024, 2026", None, [(one, "ISIN IE00INVENTED")]),
        (None, "2024, 2026", [(two, "number 7500002")]),
        ("2024", "2024", [(both, "ticker INV")]),
        (None, "2026", [(late, None)]),
    ]  # fmt: skip


def many_funds(a: Assistant, count: int, years: int) -> int:
    """Funds with long names, a fee known of none, all in each of two accounts, bought in the
    January that many calendar years back."""
    portfolio_id, today = pid(a.browser), date.today()
    with db(a.browser.client).sessions.begin() as s:
        w = World(s)
        s.delete(w.portfolio)
        w.portfolio = s.get_one(Portfolio, portfolio_id)
        w.count = 5000
        begun = date(today.year - years + 1, 1, 5)
        held = [w.security(str(7400000 + i), {begun: "100", today - timedelta(days=9): "120"})
                for i in range(count)]  # fmt: skip
        tag = PortfolioTag(portfolio_id=portfolio_id, name="All", name_key="all",
                           created_at=datetime.now(UTC))  # fmt: skip
        s.add(tag)
        s.flush()
        for x in held:
            x.kind, x.name = (
                SecurityKind.MUTUAL_FUND,
                f"An invented fund of bonds and stocks {x.id}",
            )
            s.add(SecurityTag(portfolio_tag_id=tag.id, security_id=x.id))
        for name in ("One", "Two"):
            account = brokerage(s, w.portfolio, name)
            file = w.file(account, period=(begun, today))
            w.row(file, begun, TransactionType.CASH_DEPOSIT, str(count * 1000))
            for x in held:
                w.row(file, begun, TransactionType.BUY, "-1000", x, "10")
            w.holdings(account, today, dict.fromkeys(held, "10"), cash="0")
    return portfolio_id


@pytest.mark.sqlite_only  # how long an answer is doesn't depend on the database
def test_a_large_portfolios_answers_stay_below_what_an_assistant_takes(a: Assistant) -> None:
    """150 funds with long names, a fee known of none, in two accounts, over four years."""
    count = 150
    portfolio_id = many_funds(a, count, years=4)
    a.connect(portfolio_id, "details")
    asks: list[tuple[str, dict[str, Any]]] = [
        *((name, {}) for name in NAMES),
        ("get_returns", {"by": "security", "yearly": True}),
    ]
    for tool, asked in asks:
        resp = a.call(tool, **asked)
        assert resp.json()["result"]["isError"] is False
        assert 5_000 < len(resp.text) < 120_000, (tool, asked, len(resp.text))
    data, text = result(a, "get_summary", page=2)
    assert data["page"] == {"page": 2, "page_size": 50, "matching": 2 * count, "more": True}
    assert len(data["holdings"]) == 50 and "ask for page 3" in text
    data, text = result(a, "get_costs")
    (group,) = data["funds_not_counted"]
    assert data["this_year"]["funds_without_fee"] == len(group["funds"]) == count
    fund = group["funds"][0]["id"]
    assert text.count(f"stocks {fund} (security {fund}, number 7400000)") == 1


@pytest.mark.sqlite_only  # how long an answer is doesn't depend on the database
def test_the_costs_of_hundreds_of_funds_stay_below_what_an_assistant_takes(a: Assistant) -> None:
    """300 funds, a fee known of none, in two accounts, over ten years."""
    portfolio_id = many_funds(a, 300, years=10)
    a.connect(portfolio_id, "details")
    resp = a.call("get_costs")
    data = resp.json()["result"]["structuredContent"]
    assert len(data["years"]) == 10 and data["page"]["matching"] == 20
    assert len(resp.text) < 120_000, len(resp.text)
    (group,) = data["funds_not_counted"]
    last = date.today().year
    assert len(group["funds"]) == 300 and group["no_fee_in"] == f"{last - 9}-{last}"


def test_by_security_an_account_left_out_is_left_out_of_every_return(a: Assistant) -> None:
    made(a)
    a.connect(pid(a.browser), "details")
    for by, missing in (("year", "the total return"), ("security", "every return here")):
        data, _ = result(a, "get_returns", by=by)
        left = [n["text"] for n in data["notes"] if n["code"] == "left_out"]
        assert left
        assert any(f"left out of {missing}" in x for x in left)
        assert by == "year" or not any("total return" in x for x in left)


def test_the_instructions_say_to_repeat_tiks_figures() -> None:
    says(server.INSTRUCTIONS, "never compute one yourself", "repeat tik's notes",
         "nominal or real")  # fmt: skip


def test_income_tax_on_rent_is_tax_in_every_view(a: Assistant) -> None:
    """As the pages count it (#465): in net, and added back before tax and not before fees."""
    portfolio, client = pid(a.browser), a.browser.client
    made = client.post("/api/properties", headers={"X-Tik-Portfolio": str(portfolio)}, json={
        "name": "Flat", "country": "IL", "occupancy": "rented",
        "first_value": {"date": "2023-01-01", "amount": "1000000", "kind": "purchase"},
    })  # fmt: skip
    assert made.status_code == 201, made.text
    home = made.json()["account_id"]
    a.connect(portfolio, "details")

    def rates() -> list[float]:
        out = []
        for view in View:
            asked = {"by": "year", "end": "2024-12-31", "view": view.value, "account_id": home}
            check_returns(a, portfolio, **asked)
            data, _ = result(a, "get_returns", **asked)
            [whole] = [r for r in data["returns"] if r["of"] == "whole_period"]
            out.append(whole["mwr"]["rate"])
        return out

    def enter(*rows: str) -> None:
        file = rows_file(*rows, home="Flat")
        imp = staged(upload(client, **{"flat.csv": file})["flat.csv"])
        assert commit(client, imp["id"]).status_code == 200

    assert rates() == pytest.approx([0, 0, 0], abs=1e-9)
    tax = "01/01/2024,income_tax,owner,ILS,40000,,"
    enter(tax)
    net, pre_tax, before_fees = rates()
    assert net < -0.01 and before_fees == pytest.approx(net)
    assert pre_tax == pytest.approx(0, abs=1e-9)
    enter(tax, "01/01/2024,income_tax_refund,owner,ILS,40000,,")
    assert rates() == pytest.approx([0, 0, 0], abs=1e-9)
    data, _ = result(a, "list_transactions", account_id=home, property_items=["income_tax"])
    assert [r["property_item"] for r in data["transactions"]] == ["income_tax"]
