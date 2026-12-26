"""A mortgage's monthly notices (#30): the file, each month's interest with no, one and several
notices missing, and importing a mortgage's files. Everything here is invented."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tik.analytics.loan_interest import (
    InterestBasis,
    LoanInterest,
    NoticeOfMonth,
    interest_of,
    last_due,
    notices_by_month,
)
from tik.api.main import create_app
from tik.cli import main
from tik.db.models import Import, ImportRun, LoanNotice, LoanYear
from tik.demo.writers.mortgages import Loan, mortgage_notice_pdf, mortgage_yearly_pdf
from tik.demo.writers.pdf import placed_pdf
from tik.importers.base import ParseError, ReportFile
from tik.importers.detect import detect
from tik.importers.otsar_mortgage_notice import OtsarMortgageNotice
from tik.ingest.staging import ImportService

from .api.test_import_queue import pending, work
from .api.test_import_runs import body
from .api.test_imports import commit, staged, upload
from .api.test_properties import add, get
from .api.test_routes import database
from .test_mortgage_figures import loan
from .test_property_rows import BOUGHT, get_rows, rows_file, save

HERE = Path(__file__).parent / "synthetic"
ZERO = D(0)
NOTICE, WORKED_OUT, UNKNOWN = InterestBasis.NOTICE, InterestBasis.WORKED_OUT, InterestBasis.UNKNOWN

# --- the file --------------------------------------------------------------------------------


def test_the_notice() -> None:
    file = ReportFile.from_path(HERE / "otsar_mortgage_notice.pdf")
    assert isinstance(detect(file), OtsarMortgageNotice)
    result = OtsarMortgageNotice().parse(file)
    said = result.notice
    assert said is not None
    # Not the bank account's own fees and interest, which the page has too.
    assert (said.month, said.bank_account, said.interest, said.fees) == (
        date(2031, 5, 1), "123456", D("1320.45"), D("3.10"))  # fmt: skip
    assert (result.period_from, result.period_to) == (date(2031, 5, 1), date(2031, 5, 31))
    assert result.transactions == []


def edited(old: str, *new: tuple[float, float, str]) -> ReportFile:
    [page] = ReportFile("n.pdf", mortgage_notice_pdf(5, 2031, D("1320.45"))).pdf_pieces
    assert old in {p.text for p in page}
    pieces = [(p.x, p.y, p.text) for p in page if p.text != old]
    return ReportFile("n.pdf", placed_pdf([[*pieces, *new]]))


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        ("05/2031", "13/2031", "month isn't there"),
        ("123456", "12", "bank account's number"),
        ("1,320.45", "", "amount isn't there"),
        ("1,320.45", "1,320.46", "differs from its own"),
    ],
)
def test_a_notice_that_is_not_whole_fails(old: str, new: str, said: str) -> None:
    at = {"05/2031": (425, 638), "123456": (314, 638), "1,320.45": (370, 598)}[old]
    changed = edited(old, *([(at[0], at[1], new)] if new else []), (288, 540, "1,320.45"))
    with pytest.raises(ParseError, match=said):
        OtsarMortgageNotice().parse(changed)


def test_two_notices_in_one_file_fail() -> None:
    [page] = ReportFile("n.pdf", mortgage_notice_pdf(5, 2031, D(1))).pdf_pieces
    pieces = [(p.x, p.y, p.text) for p in page]
    with pytest.raises(ParseError, match="more than one month"):
        OtsarMortgageNotice().parse(ReportFile("n.pdf", placed_pdf([pieces, pieces])))


# --- each month's interest -------------------------------------------------------------------


def notices(year: int, *amounts: int | None) -> Mapping[date, NoticeOfMonth]:
    return {date(year, n, 1): NoticeOfMonth(D(a), ZERO)
            for n, a in enumerate(amounts, 1) if a is not None}  # fmt: skip


def cost(*loans: Any, given: Mapping[date, NoticeOfMonth] | None = None) -> LoanInterest:
    found = interest_of(loans, given or {}, date(2020, 6, 1), True)
    assert found is not None
    return found


ALL = [*range(100, 112)]  # 1,266 a year
YEAR = loan(2023, "88000", "12000", interest="1266")


def days(found: LoanInterest, year: int = 2023) -> dict[date, D]:
    return {c.day: c.interest for c in found.costs(year)}


def test_with_every_notice_each_month_has_its_own() -> None:
    found = cost(YEAR, given=notices(2023, *ALL))
    y = found.year(2023, date(2024, 1, 1))
    assert [m.interest for m in y.months] == ALL
    assert {m.basis for m in y.months} == {NOTICE}
    assert (y.interest, y.rest, y.difference, y.missing) == (1266, 0, 0, [])
    assert days(found) == {date(2023, n, 15): 99 + n for n in range(1, 13)}
    assert found.missing(date(2024, 1, 31)) == []


def test_one_missing_month_is_what_is_left_of_the_year() -> None:
    found = cost(YEAR, given=notices(2023, *ALL[:4], None, *ALL[5:]))
    y = found.year(2023, date(2024, 1, 1))
    assert (y.months[4].interest, y.months[4].basis) == (104, WORKED_OUT)
    assert y.rest == 0 and days(found)[date(2023, 5, 15)] == 104
    assert found.missing(date(2024, 2, 29)) == []  # nothing to ask for


def test_several_missing_months_stay_one_amount() -> None:
    found = cost(YEAR, given=notices(2023, *ALL[:4], None, None, *ALL[6:]))
    y = found.year(2023, date(2024, 1, 1))
    assert [m.basis for m in y.months[4:6]] == [UNKNOWN, UNKNOWN]
    assert y.months[4].interest is None and y.rest == 104 + 105
    assert days(found)[date(2023, 12, 31)] == 209
    assert sum(days(found).values()) == 1266
    assert found.missing(date(2024, 2, 29)) == [date(2023, 5, 1), date(2023, 6, 1)]
    # Over a part of the year, that amount isn't in yet.
    assert found.partial(date(2023, 1, 1), date(2023, 6, 30))
    assert not found.partial(date(2023, 1, 1), date(2023, 12, 31))


def test_without_notices_the_year_is_one_amount() -> None:
    found = cost(YEAR)
    assert days(found) == {date(2023, 12, 31): 1266}
    assert len(found.missing(date(2024, 2, 29))) == 12


def test_the_statement_wins_over_notices_that_do_not_add_up() -> None:
    found = cost(YEAR, given=notices(2023, *ALL[:11], 121))
    y = found.year(2023, date(2024, 1, 1))
    assert (y.interest, y.difference) == (1266, 10)
    assert sum(days(found).values()) == 1266
    # Eleven that already are more than the year: no month is worked out below zero.
    over = cost(YEAR, given=notices(2023, 1300, *ALL[1:11])).year(2023, date(2024, 1, 1))
    assert over.months[11].basis is UNKNOWN and over.difference > 0
    # Each figure is rounded: some agorot are no difference, and the year still adds up.
    near = cost(loan(2023, "88000", "12000", interest="1266.12"), given=notices(2023, *ALL))
    assert near.year(2023, date(2024, 1, 1)).difference == 0
    assert sum(days(near).values()) == D("1266.12")


def test_a_year_with_no_statement_has_the_notices_there_are() -> None:
    found = cost(YEAR, given=notices(2024, 90, None, 92))
    y = found.year(2024, date(2024, 3, 1))
    assert (y.statement, y.interest, y.paid) == (False, 182, None)
    assert [m.basis for m in y.months] == [NOTICE, UNKNOWN, NOTICE]
    assert found.partial(date(2024, 1, 1), date(2024, 3, 31))
    assert not found.partial(date(2024, 1, 1), date(2024, 1, 31))
    # A notice comes in the month after, so March's is asked for from May on.
    assert last_due(date(2024, 5, 1)) == date(2024, 3, 1)
    waiting = cost(YEAR, given={**notices(2023, *ALL), **notices(2024, 90, None, 92)})
    assert waiting.missing(date(2024, 5, 1)) == [date(2024, 2, 1)]
    assert [y.year for y in waiting.years(date(2024, 3, 1))] == [2023, 2024]


def test_a_repaid_mortgage_asks_for_nothing_more() -> None:
    found = cost(loan(2023, "0", "5000", (1, 2), interest="30"))
    assert found.missing(date(2026, 1, 1)) == [date(2023, 1, 1), date(2023, 2, 1)]
    assert not found.partial(date(2024, 1, 1), date(2025, 12, 31))


def test_the_months_before_the_property_counts_are_left_out() -> None:
    """Known from 1 November: two of twelve payments, so a sixth of the year's one amount."""
    found = interest_of([YEAR], {}, date(2023, 11, 1), False)
    assert found is not None
    assert days(found) == {date(2023, 12, 31): 211}
    assert found.missing(date(2024, 2, 29)) == [date(2023, 11, 1), date(2023, 12, 1)]


def test_a_mortgage_known_only_from_notices() -> None:
    assert interest_of([], {}, date(2020, 6, 1), True) is None
    found = interest_of([], notices(2023, None, 90), date(2020, 6, 1), True)
    assert found is not None and found.missing(date(2023, 6, 1)) == [
        date(2023, 3, 1), date(2023, 4, 1)]  # fmt: skip
    # One already running when its first statement begins cost something before it too.
    ran = interest_of([YEAR], {}, date(2022, 11, 1), False)
    assert ran is not None and ran.partial(date(2022, 1, 1), date(2022, 12, 31))


# --- importing -------------------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    # A change of a property starts a worker no one waits for: it could still run when `work` starts
    # its own.
    monkeypatch.setattr("tik.api.routes.properties.kick_if_work", lambda *_args: None)
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def statement(year: int = 2023, owed: str = "588000", number: str = "12-3456789-01") -> bytes:
    """1,000 of principal and 500 of interest a month."""
    return mortgage_yearly_pdf(
        [Loan(number, (D(1500),) * 12, principal=D(12000), interest=D(6000),
              owed_principal=D(owed))], year)  # fmt: skip


def notice(month: int, year: int = 2023, interest: str = "500", account: str = "123456",
           fees: str = "0") -> bytes:  # fmt: skip
    return mortgage_notice_pdf(month, year, D(interest), D(fees), account=account)


def staged_all(client: TestClient, files: dict[str, bytes]) -> dict[str, dict[str, Any]]:
    return {name: staged(out) for name, out in upload(client, **files).items()}


def assign(client: TestClient, imp: dict[str, Any], home: int) -> dict[str, Any]:
    done = client.patch(f"/api/imports/{imp['id']}", json={"account_id": home})
    assert done.status_code == 200, done.text
    found: dict[str, Any] = done.json()
    return found


def test_a_mortgages_files_need_a_property(client: TestClient) -> None:
    for data in (statement(), notice(1)):
        refused = upload(client, **{"m.pdf": data})["m.pdf"]
        assert refused["error"]["code"] == "property_not_added"


@pytest.mark.postgres
def test_the_property_is_asked_once(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    add(client, name="Other", first_value=BOUGHT)
    files = {f"n{m}.pdf": notice(m) for m in (1, 2, 3)} | {
        "s23.pdf": statement(), "s24.pdf": statement(2024, "576000")}  # fmt: skip
    imps = staged_all(client, files)
    asked = imps["s23.pdf"]["preview"]["account_question"]
    assert asked["decision"] == "choose" and asked["may_create"] is False
    assert len(asked["candidates"]) == 2

    seen = assign(client, imps["s23.pdf"], home)
    assert seen["preview"]["ready"]
    assert [w["code"] for w in seen["preview"]["warnings"]] == ["mortgage_statement"]
    assert seen["preview"]["diff"]["added"] == 12

    def waiting() -> dict[str, int | None]:
        return {i["file_name"]: i["account_id"] for i in client.get("/api/imports").json()}

    assert waiting()["s24.pdf"] == home and waiting()["n1.pdf"] is None  # names no loan
    said = assign(client, imps["n1.pdf"], home)["preview"]
    assert said["ready"] and [w["code"] for w in said["warnings"]] == ["mortgage_notice"]
    assert waiting()["n3.pdf"] == home

    for imp in imps.values():
        assert commit(client, imp["id"]).status_code == 200
    # Later ones are known by what was saved.
    later = staged_all(client, {"n4.pdf": notice(4), "other.pdf": notice(4, account="999999")})
    assert later["n4.pdf"]["account_id"] == home and later["other.pdf"]["account_id"] is None

    rows = get_rows(client, property_item="mortgage_payment")
    assert len(rows) == 24 and {D(r["amount_ccy"]) for r in rows} == {1500}
    found = get(client, "allocation", day="2024-12-31")
    assert D(found["mortgages"]) == -576000
    costs = {t["year"]: t for t in get(client, "costs", end="2024-12-31")["totals"]}
    assert D(costs[2023]["mortgage_interest"]) == D(costs[2024]["mortgage_interest"]) == 6000


def imported(client: TestClient, home: int, **files: bytes) -> None:
    """Saved one after the other; the property answered where it is asked."""
    for name, data in files.items():
        imp = staged(upload(client, **{f"{name}.pdf": data})[f"{name}.pdf"])
        if imp["account_id"] is None:
            imp = assign(client, imp, home)
        done = commit(client, imp["id"], confirm_removals=True)
        assert done.status_code == 200, done.text


def home_now(client: TestClient) -> dict[str, Any]:
    [found] = client.get("/api/properties").json()
    return dict(found)


def test_missing_notices_are_suggested_until_dismissed(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    assert home_now(client)["mortgage"] is None
    imported(client, home, s=statement(owed="0"),
             **{f"n{m}": notice(m) for m in range(1, 13) if m not in (5, 8)})  # fmt: skip
    mortgage = home_now(client)["mortgage"]
    assert mortgage["missing_notices"] == ["2023-05-01", "2023-08-01"]
    [year] = mortgage["years"]
    assert (year["year"], D(year["interest"]), D(year["rest"]), year["rest_months"]) == (
        2023, 6000, 1000, 2)  # fmt: skip
    assert [m["basis"] for m in year["months"]].count("unknown") == 2

    out = client.post(f"/api/properties/{home}/notices/dismiss")
    assert out.status_code == 200 and out.json()["mortgage"]["missing_notices"] == []
    assert home_now(client)["mortgage"]["missing_notices"] == []

    imported(client, home, n5=notice(5))  # the other one is then what is left
    [year] = home_now(client)["mortgage"]["years"]
    assert [m["basis"] for m in year["months"]].count("worked_out") == 1
    assert D(year["rest"]) == 0


@pytest.mark.postgres
def test_a_property_is_deleted_with_its_notices(client: TestClient) -> None:
    """A notice has no row among the transactions, and is still said to go."""
    home = add(client, first_value=BOUGHT)["account_id"]
    imported(client, home, n1=notice(1), n2=notice(2))
    waits = staged(upload(client, **{"n3.pdf": notice(3)})["n3.pdf"])
    assert waits["account_id"] == home and home_now(client)["rows"] == 2
    refused = client.delete(f"/api/properties/{home}")
    assert refused.status_code == 409 and refused.json()["code"] == "has_rows"
    other = add(client, name="Other", first_value=BOUGHT)["account_id"]
    assert client.delete(f"/api/properties/{home}?rows=2").status_code == 204
    with database(client).sessions() as session:
        assert session.scalars(select(LoanNotice)).all() == []
        assert session.scalars(select(Import.id)).all() == [waits["id"]]
    assert client.get(f"/api/imports/{waits['id']}").json()["account_id"] is None
    assert assign(client, waits, other)["preview"]["ready"]
    assert commit(client, waits["id"]).status_code == 200
    assert home_now(client)["rows"] == 1


def test_typed_rows_and_the_statement_leave_each_other_alone(client: TestClient) -> None:
    """A property's own file covers the same days as a statement, in either order."""
    home = add(client, first_value=BOUGHT)["account_id"]
    imported(client, home, s=statement(), n=notice(1))
    save(client, "01/03/2023,rent,owner,ILS,4000,,")
    imported(client, home, again=statement(owed="587000"))  # a corrected one
    assert len(get_rows(client)) == 13
    with database(client).sessions() as session:
        assert session.scalars(select(LoanYear.owed_principal)).all() == [587000]

    imported(client, home, second=statement(number="12-3456789-02", owed="100"))
    assert len(get_rows(client)) == 25  # another loan's payments, beside the first's
    data = rows_file("01/03/2023,rent,owner,ILS,4100,,")
    again = staged(upload(client, **{"h.csv": data})["h.csv"])
    assert again["preview"]["conflicts"] == [] and again["preview"]["diff"]["changed"] == 1
    assert commit(client, again["id"], confirm_removals=True).status_code == 200
    assert len(get_rows(client)) == 25


def test_a_statement_is_in_shekels(client: TestClient) -> None:
    home = add(client, country="US", first_value=BOUGHT)["account_id"]
    imp = staged(upload(client, **{"s.pdf": statement()})["s.pdf"])
    preview = assign(client, imp, home)["preview"]
    assert not preview["ready"]
    assert [c["code"] for c in preview["conflicts"]] == ["mortgage_currency"]


def test_only_a_property_takes_a_mortgages_file(client: TestClient) -> None:
    add(client, first_value=BOUGHT)
    broker = staged(upload(client, **{"o.xls": (HERE / "otsar_transactions.xls").read_bytes()})
                    ["o.xls"])["account_id"]  # fmt: skip
    imp = staged(upload(client, **{"s.pdf": statement()})["s.pdf"])
    refused = client.patch(f"/api/imports/{imp['id']}", json={"account_id": broker})
    assert refused.status_code >= 400


def test_the_same_file_again_changes_nothing(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    imported(client, home, s=statement(), n=notice(1))
    for data in (statement(), notice(1)):
        out = upload(client, **{"x.pdf": data})["x.pdf"]
        assert out["staged"] is None, out


def test_a_rebuild_reads_them_again(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    imported(client, home, s=statement(), n=notice(1))
    before = (home_now(client), [r["amount_ccy"] for r in get_rows(client)])
    assert main(["rebuild", "--yes"]) == 0
    assert (home_now(client), [r["amount_ccy"] for r in get_rows(client)]) == before
    with database(client).sessions() as session:
        assert len(session.scalars(select(LoanNotice)).all()) == 1
        assert {i.account_id for i in session.scalars(select(Import))} == {home}


def test_another_portfolio_neither_matches_nor_dismisses(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    imported(client, home, s=statement(), n=notice(1))
    other = client.post("/api/portfolios", json={"name": "Noa"}).json()["id"]
    client.headers["X-Tik-Portfolio"] = str(other)
    assert client.post(f"/api/properties/{home}/notices/dismiss").status_code == 404
    add(client, name="Theirs", first_value=BOUGHT)
    imp = staged(upload(client, **{"n2.pdf": notice(2)})["n2.pdf"])
    assert imp["account_id"] is None
    candidates = imp["preview"]["account_question"]["candidates"]
    assert home not in [c["account_id"] for c in candidates] and len(candidates) == 1


def test_notices_of_two_bank_accounts_add_up(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    imported(client, home, a=notice(1))
    other = staged(
        upload(client, **{"b.pdf": notice(1, interest="300", account="777777")})["b.pdf"]
    )
    said = assign(client, other, home)["preview"]["warnings"]
    assert [w["code"] for w in said] == ["mortgage_notice", "mortgage_notice_added"]
    assert D(said[1]["params"]["amount"]) == 500
    assert commit(client, other["id"]).status_code == 200
    year = home_now(client)["mortgage"]["years"][-1]
    assert D(year["interest"]) == 800

    fixed = staged(upload(client, **{"c.pdf": notice(1, interest="510")})["c.pdf"])
    codes = {w["code"] for w in fixed["preview"]["warnings"]}
    assert codes == {"mortgage_notice", "mortgage_notice_replaced", "mortgage_notice_added"}
    assert commit(client, fixed["id"]).status_code == 200
    year = home_now(client)["mortgage"]["years"][-1]
    assert D(year["interest"]) == 810


def said(client: TestClient, imp: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """A waiting file's stored preview, as the Data page has it: its warnings by code."""
    work(client)
    now = client.get(f"/api/imports/{imp['id']}").json()
    return {w["code"]: w["params"] for w in now["preview"]["warnings"]}


def test_two_accounts_waiting_notices_are_approved_at_once(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    imps = staged_all(client, {
        "a.pdf": notice(1), "b.pdf": notice(1, interest="300", account="777777"),
        "later.pdf": notice(2, interest="290", account="777777")})  # fmt: skip
    assign(client, imps["a.pdf"], home)
    assert "mortgage_notice_added" not in said(client, imps["a.pdf"])
    assign(client, imps["b.pdf"], home)
    # Each says the other waits, also the one answered first; another month's says neither.
    assert D(said(client, imps["a.pdf"])["mortgage_notice_added"]["amount"]) == 300
    assert D(said(client, imps["b.pdf"])["mortgage_notice_added"]["amount"]) == 500
    assert set(said(client, imps["later.pdf"])) == {"mortgage_notice"}

    files = [client.get(f"/api/imports/{i['id']}").json() for i in imps.values()]
    assert client.post("/api/imports/approve", json=body(*files)).status_code == 201
    work(client)
    run = pending(client)["run"]
    assert (run["saved"], run["not_saved"]) == (3, [])


def stop_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """From here on only `work` runs one, so that something can happen before it does."""
    for name in ("kick", "kick_if_work"):
        monkeypatch.setattr(f"tik.api.routes.imports.{name}", lambda *_args: None)


def test_a_notice_that_arrives_meanwhile_does_not_stop_an_approved_one(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    imps = staged_all(client, {
        "a.pdf": notice(1), "b.pdf": notice(1, interest="300", account="777777")})  # fmt: skip
    approved = assign(client, imps["a.pdf"], home)
    stop_worker(monkeypatch)
    assert client.post("/api/imports/approve", json=body(approved)).status_code == 201
    assign(client, imps["b.pdf"], home)
    work(client)
    run = pending(client)["run"]
    assert (run["saved"], run["not_saved"]) == (1, [])


def test_a_waiting_correction_is_said_instead_of_the_saved_notice(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    imported(client, home, a=notice(1))
    staged(upload(client, **{"fixed.pdf": notice(1, interest="510")})["fixed.pdf"])
    other = staged(upload(client, **{"b.pdf": notice(1, account="777777")})["b.pdf"])
    assign(client, other, home)
    work(client)
    warnings = client.get(f"/api/imports/{other['id']}").json()["preview"]["warnings"]
    amounts = [D(w["params"]["amount"]) for w in warnings if w["code"] == "mortgage_notice_added"]
    assert amounts == [510]


def test_a_discarded_notice_is_no_longer_said_to_wait(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    imps = staged_all(client, {
        "a.pdf": notice(1), "b.pdf": notice(1, account="777777")})  # fmt: skip
    for imp in imps.values():
        assign(client, imp, home)
    assert "mortgage_notice_added" in said(client, imps["a.pdf"])
    assert client.delete(f"/api/imports/{imps['b.pdf']['id']}").status_code == 204
    assert "mortgage_notice_added" not in said(client, imps["a.pdf"])


def test_a_replaced_notice_names_what_changed(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    imported(client, home, a=notice(1, fees="3"))

    def replaced(**changed: str) -> dict[str, dict[str, Any]]:
        imp = staged(upload(client, **{"b.pdf": notice(1, **changed)})["b.pdf"])  # type: ignore[arg-type]
        found = said(client, imp)
        assert client.delete(f"/api/imports/{imp['id']}").status_code == 204
        assert found.pop("mortgage_notice")
        return found

    fees = replaced(fees="4")
    assert set(fees) == {"mortgage_notice_fees_replaced"}
    of = fees["mortgage_notice_fees_replaced"]
    assert (D(of["old_amount"]), D(of["amount"])) == (3, 4)
    interest = replaced(fees="3", interest="510")
    assert set(interest) == {"mortgage_notice_replaced"}
    assert D(interest["mortgage_notice_replaced"]["amount"]) == 500
    assert set(replaced(interest="510")) == {
        "mortgage_notice_replaced", "mortgage_notice_fees_replaced"}  # fmt: skip


@pytest.mark.parametrize("saved", [True, False])
def test_a_loan_of_two_properties_is_warned_about(client: TestClient, saved: bool) -> None:
    """One year's statement is the first property's, another's is answered as the second's."""
    first = add(client, first_value=BOUGHT)["account_id"]
    second = add(client, name="Other", first_value=BOUGHT)["account_id"]
    a = staged(upload(client, **{"a.pdf": statement()})["a.pdf"])
    assign(client, a, first)
    if saved:
        assert commit(client, a["id"]).status_code == 200
    b = staged(upload(client, **{"b.pdf": statement(2024, "576000")})["b.pdf"])
    assert b["account_id"] == first and "mortgage_loan_elsewhere" not in said(client, b)
    if not saved:  # being saved: the second answer no longer moves it
        with database(client).sessions() as session:
            run = ImportRun(portfolio_id=1, count=1, created_at=datetime.now(UTC),
                            finished_at=datetime.now(UTC))  # fmt: skip
            session.add(run)
            session.flush()
            session.get_one(Import, a["id"]).commit_run_id = run.id
            session.commit()
    assign(client, b, second)
    found = said(client, b)["mortgage_loan_elsewhere"]
    assert found["loan"] == "12-3456789-01" and found["property_name"] == home_name(client, first)
    if not saved:
        assert said(client, a)["mortgage_loan_elsewhere"]["property_name"] == "Other"
        # Seen on both, they can be approved together: saving one changes nothing the other says.
        with database(client).sessions() as session:
            session.get_one(Import, a["id"]).commit_run_id = None
            session.commit()
        files = [client.get(f"/api/imports/{i['id']}").json() for i in (a, b)]
        assert client.post("/api/imports/approve", json=body(*files)).status_code == 201
        work(client)
        assert pending(client)["run"]["not_saved"] == []
        return

    # It says the property's name as it is now, and nothing once that one is deleted.
    renamed = client.patch(f"/api/properties/{first}", json={"name": "Renamed"})
    assert renamed.status_code == 200
    assert said(client, b)["mortgage_loan_elsewhere"]["property_name"] == "Renamed"
    rows = next(p["rows"] for p in client.get("/api/properties").json()
                if p["account_id"] == first)  # fmt: skip
    assert client.delete(f"/api/properties/{first}?rows={rows}").status_code == 204
    assert "mortgage_loan_elsewhere" not in said(client, b)


def home_name(client: TestClient, home: int) -> str:
    return next(str(p["name"]) for p in client.get("/api/properties").json()
                if p["account_id"] == home)  # fmt: skip


def test_another_portfolios_loan_is_not_mentioned(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    imported(client, home, s=statement())
    other = client.post("/api/portfolios", json={"name": "Noa"}).json()["id"]
    client.headers["X-Tik-Portfolio"] = str(other)
    theirs = add(client, name="Theirs", first_value=BOUGHT)["account_id"]
    imp = staged(upload(client, **{"b.pdf": statement(2024)})["b.pdf"])
    assign(client, imp, theirs)
    assert set(said(client, imp)) == {"mortgage_statement"}


def test_a_notice_with_no_mortgage_is_refused(client: TestClient) -> None:
    add(client, first_value=BOUGHT)
    out = upload(client, **{"n.pdf": notice(1, interest="0")})["n.pdf"]
    assert out["error"]["code"] == "notice_without_mortgage"


def test_a_first_notice_long_after_the_purchase_is_partial() -> None:
    def known(first: date, bought: bool) -> LoanInterest:
        found = interest_of([], notices(2023, None, None, 90), first, bought)
        assert found is not None
        return found

    year = date(2023, 1, 1), date(2023, 12, 31)
    march = date(2023, 1, 1), date(2023, 3, 31)
    assert known(date(2023, 1, 5), True).partial(*march)
    assert not known(date(2023, 2, 5), True).partial(*march)  # first paid the month after
    assert known(date(2023, 2, 5), False).partial(*march)
    assert known(date(2022, 1, 5), True).partial(*year)


def test_a_changed_answer_moves_the_files_it_settled(client: TestClient) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    right = add(client, name="Other", first_value=BOUGHT)["account_id"]
    imps = staged_all(client, {f"n{m}.pdf": notice(m) for m in (1, 2, 3)})
    assign(client, imps["n1.pdf"], home)
    assign(client, imps["n1.pdf"], right)
    assert {i["account_id"] for i in client.get("/api/imports").json()} == {right}


def test_a_lost_copy_of_one_file_does_not_stop_the_answer(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = add(client, first_value=BOUGHT)["account_id"]
    imps = staged_all(client, {f"n{m}.pdf": notice(m) for m in (1, 2)})
    parse = ImportService._parse

    def lost(self: ImportService, imp: Import, *, dated: bool = True) -> Any:
        if imp.file_name == "n2.pdf":
            raise FileNotFoundError(imp.file_name)
        return parse(self, imp, dated=dated)

    monkeypatch.setattr(ImportService, "_parse", lost)
    assert assign(client, imps["n1.pdf"], home)["account_id"] == home


def paid_from_two(first: range, second: range, gap: int | None = None) -> dict[date, NoticeOfMonth]:
    """Two bank accounts' notices of 2023, by month: 70 and 30 of interest."""
    return notices_by_month(
        [("x", date(2023, n, 1), D(70), ZERO) for n in first]
        + [("y", date(2023, n, 1), D(30), D(1)) for n in second if n != gap])  # fmt: skip


def test_a_month_with_one_of_two_accounts_notices_is_missing() -> None:
    year = date(2023, 1, 1), date(2023, 12, 31)
    given = paid_from_two(range(1, 13), range(1, 13), gap=5)
    found = interest_of([], given, date(2023, 1, 5), True)
    assert found is not None
    may = found.year(2023, year[1]).months[4]
    assert (may.interest, may.basis) == (70, UNKNOWN)  # at least
    assert found.partial(*year) and found.missing(date(2024, 2, 29)) == [date(2023, 5, 1)]
    assert sum(c.interest for c in found.costs(2023)) == 1170

    # The statement says what it was, and the year's total.
    whole = cost(loan(2023, "88000", "12000", interest="1200"), given=given)
    y = whole.year(2023, year[1])
    assert (y.months[4].interest, y.months[4].basis, y.difference) == (100, WORKED_OUT, 0)
    assert sum(days(whole).values()) == 1200
    given = {m: n for m, n in given.items() if m.month != 8}  # and one with no notice at all
    y = cost(loan(2023, "88000", "12000", interest="1200"), given=given).year(2023, year[1])
    assert y.rest == 200 and [m.month.month for m in y.months if m.interest is None] == [5, 8]


def test_a_mortgage_that_moved_to_another_account_misses_nothing() -> None:
    found = interest_of([], paid_from_two(range(1, 7), range(7, 13)), date(2023, 1, 5), True)
    assert found is not None
    assert not found.partial(date(2023, 1, 1), date(2023, 12, 31))
    assert found.missing(date(2024, 2, 29)) == []


def test_a_mortgage_that_moved_away_and_back_misses_nothing_once_it_adds_up() -> None:
    """From January to April and again from September it was paid from one account, from May to
    August from another."""

    def given(*left_out: int) -> Mapping[date, NoticeOfMonth]:
        return notices_by_month([
            ("y" if 5 <= n <= 8 else "x", date(2023, n, 1), D(100), ZERO)
            for n in range(1, 13) if n not in left_out])  # fmt: skip

    end = date(2023, 12, 31)
    found = cost(loan(2023, "88000", "12000", interest="1200.3"), given=given())
    y = found.year(2023, end)
    assert {m.basis for m in y.months} == {NOTICE} and {m.interest for m in y.months} == {100}
    assert (y.missing, y.difference, y.rest) == ([], 0, D("0.3"))
    assert found.missing(date(2024, 2, 29)) == []
    assert not found.partial(date(2023, 1, 1), end)
    assert sum(days(found).values()) == D("1200.3")

    # More than rounding away: one of those months may lack the first account's notice.
    short = cost(loan(2023, "88000", "12000", interest="1300"), given=given())
    assert [m.month.month for m in short.year(2023, end).months if m.interest is None] == [
        5, 6, 7, 8]  # fmt: skip
    # A month with no notice at all is missing, whatever the others come to.
    gap = cost(loan(2023, "88000", "12000", interest="1100"), given=given(11)).year(2023, end)
    assert 11 in [m.month.month for m in gap.months if m.basis is not NOTICE]
    # Without a statement nothing says whether they are all there.
    alone = interest_of([], given(), date(2023, 1, 5), True)
    assert alone is not None and alone.partial(date(2023, 1, 1), end)


def test_an_accounts_number_with_and_without_its_leading_zeros_is_one_account() -> None:
    found = notices_by_month([
        (account, date(2023, n, 1), D(amount), ZERO)
        for account, n, amount in [("0123", 1, 1), ("123", 2, 2), ("0123", 3, 3), ("123", 3, 4)]
    ])  # fmt: skip
    # No month misses the account's notice, and of March's two the later one counts.
    assert [(m.interest, m.whole) for m in found.values()] == [(1, True), (2, True), (4, True)]
