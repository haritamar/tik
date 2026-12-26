"""A mortgage's document that an assistant read (#419): the file it waits in, its checks (those of
the bank's PDF), and what it does beside the bank's own files. Everything here is invented."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from tik.api.main import create_app
from tik.api.previews import build_preview, previewed, store_preview_on
from tik.cli import main
from tik.config import get_settings
from tik.db.enums import ImportStatus
from tik.db.models import Account, Import, LoanNotice, LoanYear, Transaction
from tik.demo.writers.mortgages import Loan, mortgage_notice_pdf, mortgage_yearly_pdf
from tik.importers.added_mortgage import (
    LOAN_FIGURES,
    AddedMortgage,
    is_added_mortgage,
    write_notice,
    write_statement,
)
from tik.importers.base import PREPARED_MORTGAGE, ParseError, ParseResult, ReportFile
from tik.importers.detect import detect, parse_file
from tik.ingest.staging import ImportError_, ImportService

from .api.test_imports import commit, staged, upload
from .api.test_properties import add, get
from .api.test_routes import database
from .api.uploads import previews_made
from .test_property_rows import BOUGHT, get_rows

NUMBER = "12-3456789-01"
Figure = dict[str, object]


def loan(owed: str = "588000", number: str = NUMBER, **over: D) -> Loan:
    """1,000 of principal and 500 of interest a month."""
    said: dict[str, Any] = {"principal": D(12000), "interest": D(6000), "owed_principal": D(owed)}
    return Loan(number, (D(1500),) * 12, **(said | over))


def figure(name: str, amount: D | str, **over: object) -> Figure:
    return {"name": name, "amount": f"{D(amount):f}", "source_text": f"the line of {name}", **over}


def figures(of: Loan, **changed: Figure | None) -> list[Figure]:
    """What an assistant reads on the loan's column. `changed`: a figure read otherwise, or None
    for one it left out."""
    values = {f"month_{n}": amount for n, amount in enumerate(of.months, 1)}
    values |= {"paid": sum(of.months, D(0)), "parts": sum(of.parts, D(0)),
               "owed": sum(of.owed, D(0))}  # fmt: skip
    for name in LOAN_FIGURES:
        if name not in values:
            values[name] = getattr(of, name)
    said: dict[str, Figure | None] = {n: figure(n, values[n]) for n in LOAN_FIGURES}
    return [f for f in (said | changed).values() if f is not None]


def statement(*loans: Loan, home: int = 1, year: int = 2023, **changed: Figure | None) -> bytes:
    return write_statement(
        account=home, source="Statement of the year", year=year, balance_date=f"{year}-12-31",
        loans=[(x.number, figures(x, **changed)) for x in loans or (loan(),)],
    )  # fmt: skip


def notice(
    month: int = 1, interest: str = "500", fees: str = "0", home: int = 1, account: str = "123456",
    more: tuple[Figure, ...] = (),
) -> bytes:  # fmt: skip
    return write_notice(
        account=home, source="Notice", bank_account=account, month=f"2023-{month:02}",
        figures=[*more, figure("fees", fees), figure("interest", interest)],
    )  # fmt: skip


def parsed(data: bytes) -> ParseResult:
    file = ReportFile("m.json", data)
    assert isinstance(detect(file), AddedMortgage)
    return parse_file(file, [])


def edited(data: bytes, *path: str | int, to: object) -> bytes:
    whole = json.loads(data)
    at = whole
    for key in path[:-1]:
        at = at[key]
    at[path[-1]] = to
    return json.dumps(whole).encode()


# --- the file --------------------------------------------------------------------------------


def test_a_statement_gives_what_the_banks_pdf_gives() -> None:
    loans = (
        loan(fees := "582000"),
        loan(fees, "12-3456789-02", principal=D(11000), principal_indexation=D("700.25"),
             interest=D(6000), interest_indexation=D("199.75"), other_payments=D(100),
             owed_indexation=D("8200.75"), owed_arrears=D(3), owed_late_interest=D(1)),
    )  # fmt: skip
    mine = parsed(statement(*loans))
    bank = parse_file(ReportFile("m.pdf", mortgage_yearly_pdf(loans, 2023)), [])
    assert mine.loans == bank.loans
    assert (mine.period_from, mine.period_to) == (bank.period_from, bank.period_to)

    def rows(of: ParseResult) -> list[tuple[object, ...]]:
        return [(t.file_row_index, t.value_date, t.type, t.property_item, t.currency, t.amount_ccy,
                 t.raw_description, t.raw["loan"]) for t in of.transactions]  # fmt: skip

    assert rows(mine) == rows(bank) and len(rows(mine)) == 24
    assert {t.raw_action for t in mine.transactions} == {"manual: mortgage_payment"}
    assert mine.prepared is not None and mine.prepared.year == 2023


def test_a_notice_gives_what_the_banks_pdf_gives() -> None:
    mine = parsed(notice(5, "1320.45", "3.10", more=(figure("interest_total", "1320.45"),)))
    pdf = mortgage_notice_pdf(5, 2023, D("1320.45"), D("3.10"), account="123456")
    bank = parse_file(ReportFile("n.pdf", pdf), [])
    assert mine.notice == bank.notice and mine.transactions == []
    assert (mine.period_from, mine.period_to) == (bank.period_from, bank.period_to)


def test_the_same_document_gives_the_same_bytes() -> None:
    [one] = [figures(loan())]
    again = [dict(reversed(f.items())) | {"unclear": False} for f in reversed(one)]
    said: dict[str, Any] = {"account": 1, "source": "s", "year": 2023, "balance_date": "2023-12-31"}
    assert write_statement(**said, loans=[("1-234", one)]) == write_statement(
        **said, loans=[("1-234", again)]
    )


LOANS = ("statement", "loans")


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (statement(month_1=figure("month_1", "1501")), "months don't add up"),
        (statement(principal=figure("principal", "1")), "parts don't add up"),
        (statement(loan(principal=D(12001))), "different totals"),
        (statement(owed=figure("owed", "1")), "balance isn't the sum"),
        (statement(month_1=figure("month_1", "-1500")), "loan 1"),
        (statement(owed_arrears=None, interest=None), "must state interest, owed_arrears"),
        (statement(owed=figure("owed", "588000", source_text="")), "'owed' needs the words"),
        (statement(owed={"name": "owed"}), "'owed' has no amount"),
        (statement(late_interest=figure("late_interest", "0.0000000000001")), "shekels and agorot"),
        (statement(late_interest=figure("late_interest", "9" * 20)), "shekels and agorot"),
        (statement(owed=figure("grants", "1")), "unknown figure 'grants'"),
        (statement(owed=figure("paid", "1")), "'paid' is there twice"),
        (statement(owed=figure("owed", "1", unclear="yes")), "'unclear' must be"),
        (statement(owed=figure("owed", "1", more=1) | {"unclear": True}), None),
        (statement(loan(), loan()), "listed twice"),
        (statement(loan(), loan(number="12 3456789 01")), "listed twice"),
        (statement(loan(number="****1234")), "loan 1: its number isn't whole"),
        (statement(loan(number="12")), "loan 1: its number isn't whole"),
        (edited(statement(), "statement", "balance_date", to="2023-12-30"), "end of the payments"),
        (edited(statement(), "statement", "balance_date", to=None), "YYYY-MM-DD"),
        (edited(statement(), "statement", "year", to="2023"), "year isn't there"),
        (edited(statement(), "statement", "year", to=0), "year isn't there"),
        (edited(statement(), *LOANS, to=[]), "no loans"),
        (edited(statement(), *LOANS, to=["x"]), "not an object"),
        (edited(statement(), *LOANS, 0, "figures", to=None), "no figures"),
        (edited(statement(), *LOANS, 0, "end", to="2030"), "unknown field 'end'"),
        (edited(statement(), "currency", to="USD"), "shekels"),
        (edited(statement(), "version", to=2), "version"),
        (edited(statement(), "account", to="1"), "'account'"),
        (edited(statement(), "source", to=""), "named"),
        (edited(statement(), "more", to=1), "unknown field 'more'"),
        (edited(statement(), "notice", to={}), "either a statement or a notice"),
        (edited(statement(), "statement", to=None), "either a statement or a notice"),
        (notice(more=(figure("interest_total", "501"),)), "differs from its own table"),
        (notice(interest="-500"), "negative"),
        (notice(interest="0"), "nothing to keep"),
        (notice(account="12-345-678901"), "4 to 12 digits"),
        (notice(13), "YYYY-MM-DD"),
        (edited(notice(), "notice", "month", to="2023-1"), "YYYY-MM"),
        (edited(notice(), "notice", "figures", to=[figure("fees", "1")]), "must state interest"),
    ],
)  # fmt: skip
def test_what_is_not_whole_or_does_not_add_up_is_refused(data: bytes, why: str | None) -> None:
    if why is None:  # a figure's unknown field never reaches the file
        assert parsed(data).prepared is not None
        return
    with pytest.raises(ParseError, match=why):
        AddedMortgage().parse(ReportFile("m.json", data))


def test_an_unclear_figure_keeps_the_rest_checked_and_gives_nothing() -> None:
    unclear = {"name": "month_2", "unclear": True, "source_text": "smudged"}
    found = parsed(statement(month_2=unclear))
    assert found.loans == found.transactions == [] and found.notice is None
    assert found.prepared is not None and found.prepared.unclear
    assert found.period_to == date(2023, 12, 31)
    with pytest.raises(ParseError, match="balance isn't the sum"):  # which it isn't a part of
        parsed(statement(month_2=unclear, owed=figure("owed", "1")))
    of_month = parsed(notice(more=(figure("interest_total", "1", unclear=True),)))
    assert of_month.notice is None and of_month.period_from == date(2023, 1, 1)


def test_only_its_own_parser_reads_it() -> None:
    assert not is_added_mortgage(ReportFile("m.csv", statement()))
    assert not is_added_mortgage(ReportFile("m.json", b"[1]"))
    assert not is_added_mortgage(ReportFile("m.json", b"{"))
    with pytest.raises(ParseError, match="not a file of an added mortgage"):
        AddedMortgage().parse(ReportFile("m.json", b"{}"))


# --- waiting, saved, and beside the bank's own files -------------------------------------------


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr("tik.api.routes.properties.kick_if_work", lambda *_args: None)
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def flat(client: TestClient, name: str = "Flat") -> int:
    return int(add(client, name=name, first_value=BOUGHT)["account_id"])


def prepare(client: TestClient, home: int, data: bytes) -> dict[str, Any]:
    """Staged for the property, as the connector does, with its preview."""
    with database(client).sessions() as session:
        portfolio = session.get_one(Account, home).portfolio_id
        service = ImportService(session, get_settings(), portfolio)
        imp = service.stage_mortgage(ReportFile("m.json", edited(data, "account", to=home)))
        store_preview_on(imp, build_preview(service, imp, previewed(service, imp)), by=None)
        session.commit()
        number = imp.id
    previews_made()
    return shown(client, number)


def shown(client: TestClient, number: int) -> dict[str, Any]:
    found: dict[str, Any] = client.get(f"/api/imports/{number}").json()
    return found


def codes(imp: dict[str, Any], what: str = "warnings") -> list[str]:
    return [n["code"] for n in imp["preview"][what]]


def save(client: TestClient, imp: dict[str, Any]) -> None:
    done = commit(client, imp["id"], seen=imp["preview"]["token"], confirm_removals=True)
    assert done.status_code == 200, done.text


def from_bank(client: TestClient, home: int, data: bytes) -> dict[str, Any]:
    imp = staged(upload(client, **{"m.pdf": data})["m.pdf"])
    if imp["account_id"] is None:
        done = client.patch(f"/api/imports/{imp['id']}", json={"account_id": home})
        assert done.status_code == 200, done.text
        imp = done.json()
    return imp


def pdf(*loans: Loan, year: int = 2023) -> bytes:
    return mortgage_yearly_pdf(loans or (loan(),), year)


def figures_now(client: TestClient) -> dict[str, Any]:
    """What the property's pages show of its mortgage."""
    [home] = client.get("/api/properties").json()
    costs = get(client, "costs", end="2024-12-31")["totals"]
    found = {"mortgage": home["mortgage"], "estimate": home["estimate"], "costs": costs,
            "owed": get(client, "allocation", day="2024-12-31")["mortgages"],
            "returns": get(client, "returns", end="2024-12-31")["properties"]}  # fmt: skip
    return dict(without(found, "mortgage_prepared", "prepared", "account_id"))


def without(value: Any, *keys: str) -> Any:
    if isinstance(value, dict):
        return {k: without(v, *keys) for k, v in value.items() if k not in keys}
    return [without(v, *keys) for v in value] if isinstance(value, list) else value


def labels(client: TestClient) -> tuple[bool, dict[int, bool]]:
    [home] = client.get("/api/properties").json()
    years = {y["year"]: y["prepared"] for y in home["mortgage"]["years"]}
    return home["estimate"]["mortgage_prepared"], years


def of_mortgage(client: TestClient) -> list[tuple[str, int, str]]:
    """Each stored loan's year and notice's month, by the parser that read it."""
    with database(client).sessions() as session:
        years = session.execute(
            select(LoanYear, Import.parser_version).join(Import, Import.id == LoanYear.import_id)
        )
        months = session.execute(
            select(LoanNotice, Import.parser_version)
            .join(Import, Import.id == LoanNotice.import_id)
        )  # fmt: skip
        return sorted(
            [(y.number, y.year, v or "") for y, v in years]
            + [(n.bank_account, n.month.month, v or "") for n, v in months]
        )


YEARLY, NOTICE = "otsar-mortgage-yearly-1", "otsar-mortgage-notice-1"


@pytest.mark.postgres
def test_what_it_gives_equals_the_banks_and_is_labelled(client: TestClient) -> None:
    home = flat(client)
    imp = prepare(client, home, statement())
    assert imp["account_id"] == home and imp["institution"] == "manual"
    preview = imp["preview"]
    assert preview["ready"] and codes(imp) == ["mortgage_statement"]
    assert preview["diff"]["added"] == 12 and preview["added"] is None
    said = preview["mortgage"]
    assert (said["source"], said["year"], said["month"]) == ("Statement of the year", 2023, None)
    [one] = said["loans"]
    assert one["number"] == NUMBER and len(one["figures"]) == len(LOAN_FIGURES)
    assert one["figures"][0] == {"name": "month_1", "amount": "1500", "unclear": False,
                                 "source_text": "the line of month_1"}  # fmt: skip
    assert [i["preview"]["mortgage"]["year"]
            for i in client.get("/api/imports/pending").json()["imports"]] == [2023]  # fmt: skip
    # Until it is approved nothing of it counts.
    assert client.get("/api/properties").json()[0]["mortgage"] is None
    save(client, imp)
    month = prepare(client, home, notice(fees="4"))
    assert codes(month) == ["mortgage_notice"]
    assert month["preview"]["mortgage"]["bank_account"] == "123456"
    save(client, month)
    owed, years = labels(client)
    assert owed and {y for y, prepared in years.items() if prepared} == {2023}
    rows = get_rows(client, property_item="mortgage_payment")
    assert len(rows) == 12 and all(r["manual"] for r in rows)
    mine = figures_now(client)
    assert D(mine["owed"]) == -588000

    assert client.delete(f"/api/properties/{home}?rows=14").status_code == 204
    home = flat(client)
    for data in (pdf(), mortgage_notice_pdf(1, 2023, D(500), D(4), account="123456")):
        save(client, from_bank(client, home, data))
    assert figures_now(client) == mine
    assert labels(client)[0] is False and not any(labels(client)[1].values())


@pytest.mark.postgres
def test_the_banks_own_file_replaces_it_and_says_so(client: TestClient) -> None:
    home = flat(client)
    for data in (statement(loan("590000")), statement(loan("578000"), year=2024), notice()):
        save(client, prepare(client, home, data))
    # The same loan, though the assistant wrote its number as the bank does.
    imp = from_bank(client, home, pdf())
    assert imp["account_id"] == home and not imp["preview"]["ready"]
    assert "prepared_loan_replaced" in codes(imp)
    save(client, imp)
    month = from_bank(client, home, mortgage_notice_pdf(1, 2023, D(510), D(0), account="123456"))
    assert month["account_id"] == home and "prepared_notice_replaced" in codes(month)
    save(client, month)
    assert of_mortgage(client) == [
        (NUMBER, 2023, YEARLY), (NUMBER, 2024, PREPARED_MORTGAGE), ("123456", 1, NOTICE)
    ]  # fmt: skip
    assert len(get_rows(client, property_item="mortgage_payment", limit="100")) == 24
    assert labels(client)[1][2023] is False and labels(client)[1][2024] is True
    before = figures_now(client)
    assert main(["rebuild", "--yes"]) == 0
    assert figures_now(client) == before


def test_it_never_replaces_the_banks_own_file(client: TestClient) -> None:
    home = flat(client)
    waits = [prepare(client, home, data) for data in (statement(loan("1")), notice())]
    save(client, from_bank(client, home, pdf()))
    save(client, from_bank(client, home, mortgage_notice_pdf(1, 2023, D(510), account="123456")))
    previews_made()
    before = figures_now(client)
    for imp, code in zip(
        waits, ("prepared_loan_in_bank_file", "prepared_notice_in_bank_file"), strict=True
    ):
        now = shown(client, imp["id"])
        assert codes(now, "conflicts") == [code] and not now["preview"]["ready"]
        refused = commit(client, imp["id"], seen=now["preview"]["token"], confirm_removals=True)
        assert refused.status_code == 409
    # Another loan, year or bank account is no such thing.
    for data in (statement(loan(number="12-3456789-02")), statement(year=2024),
                 notice(account="777777")):  # fmt: skip
        assert codes(prepare(client, home, data), "conflicts") == []
    assert figures_now(client) == before
    # One of its two loans is the bank's already: all of it waits.
    both = prepare(client, home, statement(loan(), loan(number="12-3456789-02")))
    assert codes(both, "conflicts") == ["prepared_loan_in_bank_file"]


@pytest.mark.parametrize("bank_first", [False, True])
def test_a_number_written_otherwise_is_the_same_loan(client: TestClient, bank_first: bool) -> None:
    home = flat(client)
    other = statement(loan(number="12 3456789/01"))
    if bank_first:
        save(client, from_bank(client, home, pdf(loan("576000"), year=2024)))
        save(client, prepare(client, home, other))
    else:
        save(client, prepare(client, home, other))
        imp = from_bank(client, home, pdf(loan("576000"), year=2024))
        assert imp["account_id"] == home
        save(client, imp)
    stored = [(NUMBER, 2023, PREPARED_MORTGAGE), (NUMBER, 2024, YEARLY)]
    assert of_mortgage(client) == stored
    with database(client).sessions() as session:
        rows = session.scalars(select(Transaction)).all()
        assert len(rows) == 24
        assert {(t.raw_description, t.raw_json["loan"]) for t in rows} == {(NUMBER, NUMBER)}
    before = figures_now(client)
    assert main(["rebuild", "--yes"]) == 0
    assert of_mortgage(client) == stored and figures_now(client) == before
    # And the bank's statement of that year replaces it.
    save(client, from_bank(client, home, pdf()))
    assert of_mortgage(client) == [(NUMBER, 2023, YEARLY), (NUMBER, 2024, YEARLY)]
    assert len(get_rows(client, property_item="mortgage_payment", limit="100")) == 24


def counted(client: TestClient) -> D:
    """What 2023 cost by the notices saved, with no statement of the year."""
    [home] = client.get("/api/properties").json()
    [year] = [y for y in home["mortgage"]["years"] if y["year"] == 2023]
    return D(year["interest"])


@pytest.mark.parametrize("bank_first", [False, True])
@pytest.mark.parametrize(("mine", "banks"), [("0123456", "123456"), ("123456", "00123456")])
def test_an_account_with_or_without_its_leading_zeros_is_one(
    client: TestClient, mine: str, banks: str, bank_first: bool
) -> None:
    home = flat(client)
    official = mortgage_notice_pdf(1, 2023, D(510), D(0), account=banks)
    early = prepare(client, home, notice(account=mine))
    if bank_first:
        save(client, from_bank(client, home, official))
        previews_made()
        now = shown(client, early["id"])
        assert codes(now, "conflicts") == ["prepared_notice_in_bank_file"]
        assert "mortgage_notice_added" not in codes(now)
        refused = commit(client, early["id"], seen=now["preview"]["token"], confirm_removals=True)
        assert refused.status_code == 409
    else:
        save(client, early)
        imp = staged(upload(client, **{"m.pdf": official})["m.pdf"])
        assert imp["account_id"] == home  # the prepared one says whose it is
        assert {"prepared_notice_replaced", "mortgage_notice_replaced"} <= set(codes(imp))
        assert "mortgage_notice_added" not in codes(imp)
        save(client, imp)
    # Another month of the account, read by the assistant, and a month between that has none.
    save(client, prepare(client, home, notice(3, account=mine)))
    stored = sorted([(banks, 1, NOTICE), (mine, 3, PREPARED_MORTGAGE)])
    assert of_mortgage(client) == stored and counted(client) == 1010
    before = figures_now(client)
    assert main(["rebuild", "--yes"]) == 0
    assert of_mortgage(client) == stored and figures_now(client) == before


def as_saved_before(client: TestClient, imp: dict[str, Any], account: str) -> None:
    """Rewrite a saved notice's account, as if saved when its spellings were two accounts."""
    with database(client).sessions() as session:
        row = session.get_one(Import, imp["id"])
        service = ImportService(session, get_settings(), row.portfolio_id)
        data = edited(service.raw.get(row.raw_path), "notice", "bank_account", to=account)
        row.raw_path = service.raw.put(data, ".json")
        saved = session.scalars(select(LoanNotice).where(LoanNotice.import_id == row.id)).one()
        saved.bank_account = account
        session.commit()


@pytest.mark.postgres
def test_two_notices_of_one_account_saved_before_count_once(client: TestClient) -> None:
    """The bank's, then the prepared one, each of its own account as it was then."""
    home = flat(client)
    bank = mortgage_notice_pdf(1, 2023, D(510), D(0), account="123456")
    save(client, from_bank(client, home, bank))
    mine = prepare(client, home, notice(account="0777777"))
    save(client, mine)
    assert counted(client) == 1010  # two accounts add up
    as_saved_before(client, mine, "0123456")
    assert counted(client) == 510  # the bank's own, already before a rebuild
    # Previews name the one that counts: beside another account's, and in place of the same one's.
    other = prepare(client, home, notice(interest="7", account="888888"))
    [added] = [n for n in other["preview"]["warnings"] if n["code"] == "mortgage_notice_added"]
    assert D(added["params"]["amount"]) == 510
    again = mortgage_notice_pdf(1, 2023, D(520), D(0), account="00123456")
    imp = from_bank(client, home, again)
    [old] = [n for n in imp["preview"]["warnings"] if n["code"] == "mortgage_notice_replaced"]
    assert D(old["params"]["amount"]) == 510
    assert main(["rebuild", "--yes"]) == 0
    assert of_mortgage(client) == [("123456", 1, NOTICE)] and counted(client) == 510


def test_removing_one_of_two_saved_before_leaves_the_other(client: TestClient) -> None:
    home = flat(client)
    first = prepare(client, home, notice(interest="1", account="0777777"))
    second = prepare(client, home, notice(interest="2"))
    save(client, first)
    save(client, second)
    as_saved_before(client, first, "0123456")
    remove(client, second["id"])
    left = [("0123456", 1, PREPARED_MORTGAGE)]
    assert of_mortgage(client) == left and counted(client) == 1
    assert main(["rebuild", "--yes"]) == 0
    assert of_mortgage(client) == left and counted(client) == 1


def test_an_answer_settles_the_accounts_other_spelling(client: TestClient) -> None:
    home = flat(client)
    flat(client, "Other")
    files = {
        f"n{n}.pdf": mortgage_notice_pdf(n, 2023, D(500), D(0), account=account)
        for n, account in ((1, "0123456"), (2, "123456"))
    }
    one, two = (staged(x) for x in upload(client, **files).values())
    assert one["account_id"] is None and two["account_id"] is None
    done = client.patch(f"/api/imports/{one['id']}", json={"account_id": home})
    assert done.status_code == 200, done.text
    assert shown(client, two["id"])["account_id"] == home


def test_removing_a_notice_brings_back_none_of_another_spelling(client: TestClient) -> None:
    home = flat(client)
    first = prepare(client, home, notice(interest="1", account="0123456"))
    save(client, first)
    second = prepare(client, home, notice(interest="2"))
    assert "mortgage_notice_replaced" in codes(second)
    save(client, second)
    assert of_mortgage(client) == [("123456", 1, PREPARED_MORTGAGE)]
    remove(client, second["id"])
    assert main(["rebuild", "--yes"]) == 0
    assert of_mortgage(client) == []
    # Also when what was removed was kept with the zeros, as it was at first.
    with database(client).sessions() as session:
        imp = session.get_one(Import, first["id"])
        assert (imp.summary_json or {})["mortgage_dropped"] == ["account 123456 2023-01-01"]
        kept = {"mortgage_dropped": ["account 0123456 2023-01-01"]}
        imp.summary_json = {**(imp.summary_json or {}), **kept}
        session.commit()
    assert main(["rebuild", "--yes"]) == 0
    assert of_mortgage(client) == []


def test_a_corrected_document_replaces_the_first(client: TestClient) -> None:
    home = flat(client)
    save(client, prepare(client, home, statement(loan("1000"))))
    again = prepare(client, home, statement(loan()))
    assert codes(again) == ["mortgage_statement", "prepared_loan_replaced"]
    save(client, again)
    assert of_mortgage(client) == [(NUMBER, 2023, PREPARED_MORTGAGE)]
    assert D(get(client, "allocation", day="2024-12-31")["mortgages"]) == -588000
    assert len(get_rows(client, property_item="mortgage_payment")) == 12


def test_a_document_with_an_unclear_figure_cannot_be_saved(client: TestClient) -> None:
    home = flat(client)
    imp = prepare(client, home, statement(month_2={"name": "month_2", "unclear": True}))
    assert codes(imp, "conflicts") == ["prepared_mortgage_unclear"] and codes(imp) == []
    [one] = imp["preview"]["mortgage"]["loans"]
    assert {f["name"]: f["amount"] for f in one["figures"] if f["unclear"]} == {"month_2": None}
    assert commit(client, imp["id"], seen=imp["preview"]["token"]).status_code == 409
    # Its answers aren't those of rows, and it names its own property.
    path = f"/api/imports/{imp['id']}"
    said = {"answers": [{"rows": [1], "answer": "leave_out"}]}
    assert client.patch(f"{path}/added", json=said).status_code == 422
    assert client.patch(path, json={"account_id": home}).status_code == 422
    assert client.delete(path).status_code == 204


def test_a_loan_of_another_property_is_warned_about(client: TestClient) -> None:
    first, second = flat(client), flat(client, "Other")
    save(client, prepare(client, first, statement()))
    other = prepare(client, second, statement(loan(number="12-34567-8901"), year=2024))
    [note] = [n for n in other["preview"]["warnings"] if n["code"] == "mortgage_loan_elsewhere"]
    assert note["params"]["property_name"] == "Flat"


def test_a_waiting_document_does_not_say_whose_a_banks_file_is(client: TestClient) -> None:
    home = flat(client)
    flat(client, "Other")
    waits = prepare(client, home, statement(year=2024))
    first = staged(upload(client, **{"m.pdf": pdf()})["m.pdf"])
    assert first["account_id"] is None  # nobody has approved the assistant's pick
    assert client.delete(f"/api/imports/{first['id']}").status_code == 204
    save(client, waits)
    assert staged(upload(client, **{"m2.pdf": pdf(loan("588001"))})["m2.pdf"])["account_id"] == home


def test_a_rebuild_never_lets_it_replace_the_banks_file(client: TestClient) -> None:
    """The bank's file reads differently since (a loan it didn't name before, say), and the
    assistant's was saved after it."""
    home = flat(client)
    save(client, from_bank(client, home, pdf(loan(number="12-3456789-02"))))
    save(client, prepare(client, home, statement(loan("1"), loan("7", "12-3456789-03"))))
    save(client, prepare(client, home, notice()))
    bank = mortgage_notice_pdf(1, 2023, D(510), account="123456")
    save(client, from_bank(client, home, bank))
    with database(client).sessions() as session:
        imp = session.scalars(select(Import).where(Import.parser_version == YEARLY)).one()
        service = ImportService(session, get_settings(), imp.portfolio_id)
        imp.raw_path = service.raw.put(pdf(loan(), loan(number="12-3456789-02")), ".pdf")
        # As if the notices had been saved the other way round.
        of = {i.parser_version: i for i in session.scalars(select(Import)) if i.period_to
              and i.period_to.month == 1}  # fmt: skip
        mine, theirs = of[PREPARED_MORTGAGE], of[NOTICE]
        a, b = dict(mine.summary_json or {}), dict(theirs.summary_json or {})
        a["committed_seq"], b["committed_seq"] = b["committed_seq"], a["committed_seq"]
        mine.summary_json, theirs.summary_json = a, b
        session.commit()
    assert main(["rebuild", "--yes"]) == 0
    assert of_mortgage(client) == [
        (NUMBER, 2023, YEARLY), ("12-3456789-02", 2023, YEARLY),
        ("12-3456789-03", 2023, PREPARED_MORTGAGE), ("123456", 1, NOTICE),
    ]  # fmt: skip
    assert len(get_rows(client, property_item="mortgage_payment", limit="100")) == 36


def test_a_rebuild_keeps_one_that_waits(client: TestClient) -> None:
    home = flat(client)
    save(client, from_bank(client, home, pdf()))
    waits = prepare(client, home, statement(loan("5")))
    assert main(["rebuild", "--yes"]) == 0
    previews_made()
    now = shown(client, waits["id"])
    assert now["status"] == "staged"
    assert codes(now, "conflicts") == ["prepared_loan_in_bank_file"]


def test_an_upload_is_never_one(client: TestClient) -> None:
    home = flat(client)
    for data in (statement(home=home), notice(home=home)):
        out = upload(client, **{"m.json": data})["m.json"]
        assert out["error"]["code"] == "unrecognized_file", out


@pytest.mark.postgres
def test_it_is_only_for_a_property_of_the_portfolio(client: TestClient) -> None:
    home = flat(client)
    save(client, prepare(client, home, statement()))
    dollars = add(client, name="Abroad", country="US", first_value=BOUGHT)["account_id"]
    assert codes(prepare(client, dollars, notice()), "conflicts") == ["mortgage_currency"]
    [first] = [p["id"] for p in client.get("/api/portfolios").json()]
    other = client.post("/api/portfolios", json={"name": "Noa"}).json()["id"]
    with database(client).sessions() as session:
        service = ImportService(session, get_settings(), other)
        file = ReportFile("m.json", statement(home=home))
        with pytest.raises(ImportError_, match="not found"):
            service.stage_mortgage(file)
        session.get_one(Account, home).account_kind = "brokerage"  # type: ignore[assignment]
        mine = ImportService(session, get_settings(), session.get_one(Account, home).portfolio_id)
        with pytest.raises(ImportError_, match="only a property"):
            mine.stage_mortgage(file)
        session.rollback()
    client.headers["X-Tik-Portfolio"] = str(other)
    theirs = flat(client, "Theirs")
    imp = prepare(client, theirs, statement(loan("9")))  # the same loan, and no word of it
    assert codes(imp) == ["mortgage_statement"]
    save(client, imp)
    client.headers["X-Tik-Portfolio"] = str(first)
    assert D(get(client, "allocation", day="2024-12-31")["mortgages"]) == -588000


def test_a_property_is_deleted_with_what_waits_for_it(client: TestClient) -> None:
    home = flat(client)
    save(client, prepare(client, home, notice()))
    prepare(client, home, statement())
    assert client.delete(f"/api/properties/{home}?rows=1").status_code == 204
    with database(client).sessions() as session:
        assert session.scalars(select(Import)).all() == []
        assert session.scalars(select(LoanNotice)).all() == []


def test_it_waits_as_long_as_other_prepared_data(client: TestClient) -> None:
    from datetime import UTC, datetime, timedelta

    home = flat(client)
    imp = prepare(client, home, statement())
    with database(client).sessions() as session:
        row = session.get_one(Import, imp["id"])
        service = ImportService(session, get_settings(), row.portfolio_id)
        assert service.discard_stale(datetime.now(UTC) + timedelta(days=20)) == []
        assert service.discard_stale(datetime.now(UTC) + timedelta(days=31)) == [row.id]
        assert row.status is ImportStatus.DISCARDED


def owed(client: TestClient) -> D:
    return D(get(client, "allocation", day="2024-12-31")["mortgages"])


def remove(client: TestClient, number: int) -> None:
    shown = client.get(f"/api/imports/{number}/removal")
    assert shown.status_code == 200, shown.text
    done = client.post(f"/api/imports/{number}/remove-rows", json={"seen": shown.json()["token"]})
    assert done.status_code == 204, done.text
    previews_made()


def listed(client: TestClient) -> list[int]:
    found = client.get("/api/imports/added").json()
    assert all(b["mortgage"] for b in found)
    return [b["id"] for b in found]


MISREAD = "12-3456780-01"


@pytest.mark.postgres
def test_a_misread_loan_number_is_warned_about_and_can_be_removed(client: TestClient) -> None:
    home = flat(client)
    wrong = prepare(client, home, statement(loan(number=MISREAD)))
    save(client, wrong)
    right = prepare(client, home, statement())
    [note] = [n for n in right["preview"]["warnings"] if n["code"] == "mortgage_loan_beside"]
    assert note["params"] == {"loan": MISREAD, "year": "2023"}
    save(client, right)
    assert owed(client) == -588000 * 2
    # The bank's own file says it too, as it replaces only the loan it lists.
    imp = from_bank(client, home, pdf())
    assert {"mortgage_loan_beside", "prepared_loan_replaced"} <= set(codes(imp))
    save(client, imp)
    assert listed(client) == [wrong["id"]]
    remove(client, wrong["id"])
    assert owed(client) == -588000 and listed(client) == []
    assert len(get_rows(client, property_item="mortgage_payment", limit="100")) == 12
    assert client.get(f"/api/imports/{wrong['id']}/removal").status_code == 409
    before = figures_now(client)
    assert main(["rebuild", "--yes"]) == 0
    assert figures_now(client) == before
    # A misread number beside the bank's own file is said as well; the bank's two loans aren't.
    assert "mortgage_loan_beside_banks" in codes(
        prepare(client, home, statement(loan(number=MISREAD), loan(number="98-1"))))  # fmt: skip
    assert "mortgage_loan_beside_banks" not in codes(
        from_bank(client, home, pdf(loan(number="98-7654321-09")))
    )


def test_removing_a_document_brings_back_none_that_it_replaced(client: TestClient) -> None:
    home = flat(client)
    other = "12-3456789-02"
    save(client, prepare(client, home, statement(loan("1"), loan("7", other))))
    second = prepare(client, home, statement(loan("2")))
    save(client, second)
    save(client, prepare(client, home, notice(interest="1")))
    month = prepare(client, home, notice(interest="2"))
    save(client, month)
    assert owed(client) == -9
    remove(client, second["id"])
    remove(client, month["id"])
    left = [(other, 2023, PREPARED_MORTGAGE)]
    assert of_mortgage(client) == left and owed(client) == -7
    assert main(["rebuild", "--yes"]) == 0
    assert of_mortgage(client) == left and owed(client) == -7
    # Sent and approved again, it counts, also after a rebuild.
    save(client, prepare(client, home, statement(loan("3"))))
    assert main(["rebuild", "--yes"]) == 0
    assert owed(client) == -10


def test_removing_leaves_what_a_later_document_replaced(client: TestClient) -> None:
    home = flat(client)
    first = prepare(client, home, statement(loan("1"), loan("7", "12-3456789-02")))
    save(client, first)
    save(client, prepare(client, home, statement(loan("2"))))
    remove(client, first["id"])
    assert owed(client) == -2
    assert main(["rebuild", "--yes"]) == 0
    assert owed(client) == -2


def respell_saved_loan(client: TestClient, imp: dict[str, Any], number: str) -> None:
    """Rewrite the number of a saved statement's one loan. tik itself doesn't save a year's loan in
    two spellings with the rows of both: this makes that state by hand."""
    with database(client).sessions() as session:
        row = session.get_one(Import, imp["id"])
        service = ImportService(session, get_settings(), row.portfolio_id)
        data = edited(service.raw.get(row.raw_path), *LOANS, 0, "number", to=number)
        row.raw_path = service.raw.put(data, ".json")
        session.scalars(select(LoanYear).where(LoanYear.import_id == row.id)).one().number = number
        for paid in session.scalars(select(Transaction).where(Transaction.import_id == row.id)):
            paid.raw_description = number
            paid.raw_json = {**(paid.raw_json or {}), "loan": number}
        session.commit()


def test_removing_one_of_two_spellings_of_a_loan_leaves_the_other(client: TestClient) -> None:
    home = flat(client)
    first = prepare(client, home, statement(loan("1", MISREAD)))
    save(client, first)
    second = prepare(client, home, statement(loan("2")))
    save(client, second)
    otherwise = OTHERWISE
    respell_saved_loan(client, first, otherwise)
    both = [(otherwise, 2023, PREPARED_MORTGAGE), (NUMBER, 2023, PREPARED_MORTGAGE)]
    assert of_mortgage(client) == sorted(both)

    def payments() -> list[str]:
        rows = get_rows(client, property_item="mortgage_payment", limit="100")
        return [r["raw_description"] for r in rows]

    assert Counter(payments()) == {otherwise: 12, NUMBER: 12}
    remove(client, second["id"])
    assert of_mortgage(client) == both[:1] and owed(client) == -1
    assert payments() == [otherwise] * 12
    assert main(["rebuild", "--yes"]) == 0
    assert of_mortgage(client) == both[:1] and owed(client) == -1
    assert payments() == [otherwise] * 12


@pytest.mark.parametrize("year", [2032, 9999])
def test_days_that_have_not_come_cannot_be_saved(client: TestClient, year: int) -> None:
    home = flat(client)
    imp = prepare(client, home, statement(year=year))
    assert codes(imp, "conflicts") == ["prepared_mortgage_future"]
    assert commit(client, imp["id"], seen=imp["preview"]["token"]).status_code == 409
    late = edited(notice(), "notice", "month", to=f"{year}-12")
    assert codes(prepare(client, home, late), "conflicts") == ["prepared_mortgage_future"]


def test_the_bank_may_spell_one_loan_in_two_ways(client: TestClient) -> None:
    home = flat(client)
    save(client, from_bank(client, home, pdf(year=2022)))
    with database(client).sessions() as session:
        session.scalars(select(LoanYear)).one().number = "123456789-01"
        session.commit()
    save(client, from_bank(client, home, pdf()))
    imp = prepare(client, home, statement(loan(number="1234567 8901")))
    assert codes(imp, "conflicts") == ["prepared_loan_in_bank_file"]


OTHERWISE = "12-345678901"  # NUMBER without its last dash


def bank_spells_it_in_two_ways(client: TestClient, home: int) -> None:
    """The bank's own files of 2021 and 2022, which write the end of one loan's number otherwise."""
    save(client, from_bank(client, home, pdf(loan("612000"), year=2021)))
    second = from_bank(client, home, pdf(loan("600000"), year=2022))
    save(client, second)
    with database(client).sessions() as session:
        of_2022 = LoanYear.import_id == second["id"]
        session.scalars(select(LoanYear).where(of_2022)).one().number = OTHERWISE
        for paid in session.scalars(
            select(Transaction).where(Transaction.import_id == second["id"])
        ):
            paid.raw_description = OTHERWISE
            paid.raw_json = {**(paid.raw_json or {}), "loan": OTHERWISE}
        session.commit()


def prepared_loans(client: TestClient) -> tuple[list[tuple[str, int]], Counter[str | None]]:
    """The prepared loans' years, and how many prepared payments each number has."""
    with database(client).sessions() as session:
        paid = session.scalars(
            select(Transaction.raw_description)
            .join(Import, Import.id == Transaction.import_id)
            .where(Import.parser_version == PREPARED_MORTGAGE)
        ).all()
    years = [(n, y) for n, y, version in of_mortgage(client) if version == PREPARED_MORTGAGE]
    return years, Counter(paid)


@pytest.mark.parametrize("third", [NUMBER, "1234567 8901"])
def test_a_second_statement_replaces_the_first_in_any_spelling(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, third: str
) -> None:
    home = flat(client)
    bank_spells_it_in_two_ways(client, home)
    save(client, prepare(client, home, statement(loan("1", OTHERWISE))))
    again = prepare(client, home, statement(loan(number=third)))
    assert "prepared_loan_replaced" in codes(again)
    assert "mortgage_loan_beside" not in codes(again)
    save(client, again)
    replaced = ([(third, 2023)], {third: 12})
    assert prepared_loans(client) == replaced and owed(client) == -588000
    remove(client, again["id"])
    assert prepared_loans(client) == ([], {})
    assert owed(client) == -600000  # as the bank's last statement says
    # The replaced one doesn't come back, and the bank's years stay.
    respelled_when_read(monkeypatch)
    before = figures_now(client)
    assert main(["rebuild", "--yes"]) == 0
    assert prepared_loans(client) == ([], {}) and figures_now(client) == before


def test_a_rebuild_replaces_it_in_any_spelling_too(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = flat(client)
    bank_spells_it_in_two_ways(client, home)
    for one in (loan("1", OTHERWISE), loan("2"), loan("7", "12-3456789-02")):
        save(client, prepare(client, home, statement(one)))
    # Another number is another loan.
    two = ([(NUMBER, 2023), ("12-3456789-02", 2023)], {NUMBER: 12, "12-3456789-02": 12})
    assert prepared_loans(client) == two and owed(client) == -9
    respelled_when_read(monkeypatch)
    before = (of_mortgage(client), figures_now(client))
    assert main(["rebuild", "--yes"]) == 0
    assert prepared_loans(client) == two
    assert (of_mortgage(client), figures_now(client)) == before


def respelled_when_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bank's file of 2022 gives its number as `bank_spells_it_in_two_ways` saved it."""
    read = ImportService._parse

    def parse(self: ImportService, imp: Import, *, dated: bool = True) -> ParseResult:
        result = read(self, imp, dated=dated)
        if result.parser_version == YEARLY and result.loans[0].year == 2022:
            result.loans = [replace(x, number=OTHERWISE) for x in result.loans]
            for row in result.transactions:
                row.raw_description = row.raw["loan"] = OTHERWISE
        return result

    monkeypatch.setattr(ImportService, "_parse", parse)


def test_two_of_one_year_saved_before_do_not_stop_the_banks_file(client: TestClient) -> None:
    """Both years were kept, the first without its payments, before the second replaced the first in
    any spelling."""
    home = flat(client)
    first = prepare(client, home, statement(loan("1", MISREAD)))
    save(client, first)
    save(client, prepare(client, home, statement(loan("2"))))
    respell_saved_loan(client, first, OTHERWISE)
    with database(client).sessions() as session:
        session.execute(delete(Transaction).where(Transaction.import_id == first["id"]))
        session.commit()
    save(client, from_bank(client, home, pdf(loan("576000"), year=2024)))
    both = sorted([(OTHERWISE, 2023), (NUMBER, 2023)])
    assert prepared_loans(client) == (both, {NUMBER: 12})
    # The bank's statement of that year replaces the two.
    save(client, from_bank(client, home, pdf()))
    assert of_mortgage(client) == [(NUMBER, 2023, YEARLY), (NUMBER, 2024, YEARLY)]
    assert len(get_rows(client, property_item="mortgage_payment", limit="100")) == 24


def test_only_a_manager_of_the_portfolio_removes_one(client: TestClient) -> None:
    home = flat(client)
    imp = prepare(client, home, statement())
    save(client, imp)
    other = client.post("/api/portfolios", json={"name": "Noa"}).json()["id"]
    client.headers["X-Tik-Portfolio"] = str(other)
    assert listed(client) == []
    assert client.get(f"/api/imports/{imp['id']}/removal").status_code == 404
    body = {"seen": "x"}
    assert client.post(f"/api/imports/{imp['id']}/remove-rows", json=body).status_code == 404


@pytest.mark.parametrize("banks", [False, True])
def test_equal_payments_of_two_loans_count_once(client: TestClient, banks: bool) -> None:
    """A document of each loan, then one of both: the payments' rows differ only in their loan."""
    home = flat(client)
    first, second = loan(), loan(number="12-3456789-02")

    def add_(*loans: Loan) -> None:
        if banks:
            save(client, from_bank(client, home, pdf(*loans)))
        else:
            save(client, prepare(client, home, statement(*loans)))

    def by_loan() -> dict[str, int]:
        with database(client).sessions() as session:
            return dict(
                Counter(t.raw_description or "" for t in session.scalars(select(Transaction)))
            )

    add_(first)
    add_(second)
    both = (from_bank(client, home, pdf(first, second)) if banks
            else prepare(client, home, statement(first, second)))  # fmt: skip
    # Nothing of them goes, so nothing is asked: they are the same payments.
    assert commit(client, both["id"], seen=both["preview"]["token"]).status_code == 200
    previews_made()
    each_once = {first.number: 12, second.number: 12}
    assert by_loan() == each_once
    add_(loan("1"))  # one of them alone again leaves the other's
    assert by_loan() == each_once
    assert main(["rebuild", "--yes"]) == 0
    assert by_loan() == each_once
