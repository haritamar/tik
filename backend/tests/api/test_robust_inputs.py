"""What Postgres refuses and SQLite takes (old#299): ids past a 4-byte integer, NUL characters and
over-long strings never reach the database as a 500. Invented data; runs on both dialects."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import DataError

from tik.api.main import create_app
from tik.db.enums import Institution, PriceUnit, SecurityKind, TransactionType
from tik.db.models import Account, Import, Portfolio, Security, Transaction
from tik.text import clean_file_name, normalize_text

from .test_fund_details import book_of
from .test_routes import database, error
from .uploads import settle_one

pytestmark = [
    pytest.mark.postgres,  # ids out of range, NUL characters, text limits
    pytest.mark.stored_figures,  # checked against fresh figures on Postgres (old#541)
]

BIG = 3_000_000_000
SYNTHETIC = Path(__file__).parents[1] / "synthetic"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        c.post("/api/portfolios", json={"name": "Dana"})
        yield c


def test_an_id_past_the_database_range_is_a_422_everywhere(client: TestClient) -> None:
    error(client.get("/api/tags", headers={"X-Tik-Portfolio": str(BIG)}), 422, "invalid_request")
    error(client.get(f"/api/imports/{BIG}"), 422, "invalid_request")
    error(client.get(f"/api/securities/{BIG}/splits"), 422, "invalid_request")
    error(client.get(f"/api/marketdata/jobs/{BIG}"), 422, "invalid_request")
    error(client.get(f"/api/portfolios/{BIG}/members"), 422, "invalid_request")
    error(client.get("/api/transactions", params={"account_id": BIG}), 422, "invalid_request")
    error(client.get("/api/analytics/returns", params={"account_id": BIG}), 422, "invalid_request")
    for body in (
        {"out_id": BIG, "in_id": 1},
        {"out_id": 1, "in_id": BIG},
        {"out_id": 0, "in_id": 1},
    ):
        error(client.post("/api/health/transfers/pairs", json=body), 422, "invalid_request")
    error(
        client.post("/api/health/transfers/arrivals", json={"out_id": 1, "account_id": BIG}),
        422,
        "invalid_request",
    )
    error(client.put("/api/securities/1/tags", json={"tag_ids": [BIG]}), 422, "invalid_request")
    error(client.patch("/api/imports/1", json={"account_id": BIG}), 422, "invalid_request")


def test_an_id_that_fits_but_is_missing_is_still_a_404(client: TestClient) -> None:
    error(client.get("/api/imports/2000000000"), 404, "import_not_found")


def test_the_database_refusing_a_value_is_a_422_not_a_500(client: TestClient) -> None:
    @client.app.get("/api/_refuse")  # type: ignore[untyped-decorator,attr-defined]
    def refuse() -> None:
        raise DataError("insert", {}, Exception("value 'Dana Example' out of range"))

    resp = client.get("/api/_refuse")
    error(resp, 422, "invalid_request")
    assert "Dana" not in resp.text


def test_nul_is_stripped_from_request_text(client: TestClient) -> None:
    made = client.post("/api/portfolios", json={"name": "A\u0000B"})
    assert made.status_code == 201 and made.json()["name"] == "AB"
    note = client.post("/api/feedback", json={"note": "a\u0000b"})
    assert note.status_code == 201, note.text
    assert note.json()["note"] == "ab"
    tag = client.post("/api/tags", json={"name": "T\u0000ag"}, headers={"X-Tik-Portfolio": "1"})
    assert tag.json()["name"] == "Tag"


def test_a_long_upload_name_is_stored_cut_with_its_extension(client: TestClient) -> None:
    name = "r" * 700 + ".xls"
    data = (SYNTHETIC / "otsar_transactions.xls").read_bytes()
    resp = client.post("/api/imports", files=[("files", (name, data))])
    assert resp.status_code == 201, resp.text
    out = settle_one(client, resp.json()[0])
    assert out["error"] is None, out
    assert len(out["file_name"]) == 500 and out["file_name"].endswith(".xls")
    with database(client).sessions() as session:
        stored = session.scalars(select(Import.file_name)).all()
    assert stored and all(len(n) <= 500 for n in stored)


def test_file_name_and_text_helpers() -> None:
    assert clean_file_name("a\u0000b.xls") == "ab.xls"
    cut = clean_file_name("x" * 600 + ".xlsx")
    assert len(cut) == 500 and cut.endswith(".xlsx")
    assert len(clean_file_name("y" * 600)) == 500
    assert normalize_text(" a\u0000 b ") == "a b"


def test_report_text_with_nul_or_too_long_is_stored() -> None:
    with TestClient(create_app()) as client:
        _report_text(client)


def _report_text(client: TestClient) -> None:
    with database(client).sessions() as session:
        book = book_of(session)
        sec = Security(tase_number="1234567", name="Fund\u0000 " + "n" * 400, currency="ILS",
                       price_unit=PriceUnit.MAJOR, kind=SecurityKind.ETF)  # fmt: skip
        session.add(sec)
        session.flush()
        book.add(book.account, sec, date(2025, 1, 10), TransactionType.BUY, "10", "-1000")
        tx = session.scalars(select(Transaction)).first()
        assert tx is not None
        tx.raw_action = "Buy\u0000 " + "z" * 600  # a Text column: kept whole, minus the NUL
        session.get_one(Account, book.account.id).display_name = "Acc\u0000" + "a" * 300
        session.commit()
        session.expire_all()
        assert sec.name.startswith("Fund ") and "\u0000" not in sec.name and len(sec.name) == 300
        assert session.get_one(Transaction, tx.id).raw_action == "Buy " + "z" * 600
        assert len(session.get_one(Account, book.account.id).display_name) == 200
        assert session.scalar(select(Portfolio.id)) is not None


def test_a_value_no_column_may_cut_is_refused_with_its_field_named() -> None:
    from tik.db.base import ValueTooLong

    with TestClient(create_app()) as client, database(client).sessions() as session:
        book = book_of(session)
        sec = Security(
            symbol="S" * 65, name="n", currency="ILS", price_unit=PriceUnit.MAJOR,
            kind=SecurityKind.ETF,
        )  # fmt: skip
        session.add(sec)
        with pytest.raises(ValueTooLong) as caught:
            session.flush()
        assert caught.value.column == "securities.symbol" and "SSSS" not in str(caught.value)
        session.rollback()
        assert book is not None


def test_value_too_long_answers_422_with_the_field(client: TestClient) -> None:
    from tik.db.base import ValueTooLong

    @client.app.get("/api/_too_long")  # type: ignore[untyped-decorator,attr-defined]
    def too_long() -> None:
        raise ValueTooLong("securities.symbol")

    resp = client.get("/api/_too_long")
    error(resp, 422, "value_too_long")
    assert resp.json()["details"] == {"field": "securities.symbol"}


def test_a_long_action_is_stored_whole_and_a_folded_tag_key_is_checked(client: TestClient) -> None:
    from tik.db.models import ActionMapping

    with database(client).sessions() as session:
        session.add(ActionMapping(portfolio_id=1, institution=Institution.OTSAR,
                                  raw_action="a" * 900, description_regex="^" + "b" * 700 + "$",
                                  normalized_type=TransactionType.UNKNOWN))  # fmt: skip
        session.commit()
        stored = session.scalars(
            select(ActionMapping.raw_action).where(ActionMapping.portfolio_id == 1)
        ).all()
        assert [len(a) for a in stored] == [900]
    headers = {"X-Tik-Portfolio": "1"}
    error(
        client.post("/api/tags", json={"name": "\u00df" * 50}, headers=headers), 422, "bad_tag_name"
    )
    assert (
        client.post("/api/tags", json={"name": "\u00df" * 25}, headers=headers).status_code == 201
    )


def test_a_database_refusal_is_kept_in_the_error_log(client: TestClient) -> None:
    from tik.db.models import ErrorLog

    @client.app.get("/api/_refuse2")  # type: ignore[untyped-decorator,attr-defined]
    def refuse() -> None:
        raise DataError("insert", {}, Exception("Dana Example"))

    error(client.get("/api/_refuse2"), 422, "invalid_request")
    with database(client).sessions() as session:
        assert session.scalar(select(ErrorLog.id)) is not None


def test_an_upload_with_a_value_too_long_is_that_files_failure(client: TestClient) -> None:
    rows = [
        "tik manual history,1", "institution,excellence", "account number,999-1",
        "covers,01/01/2024,31/12/2024", "",
        "date,action,security,name,quantity,price,currency,amount,fee,tax,note",
        f"02/01/2024,buy,{'K' * 71},A fund abroad,10,40,USD,,5,,",
        "01/01/2024,deposit,,,,,USD,1000,,,",
    ]  # fmt: skip
    data = ("\n".join(rows) + "\n").encode("utf-8-sig")
    resp = client.post("/api/imports", files=[("files", ("m.csv", data))])
    assert resp.status_code == 201, resp.text
    done = client.get(f"/api/imports/{resp.json()[0]['staged']['id']}")
    err = done.json()["error"]
    assert err["code"] == "value_too_long" and err["details"]["field"].endswith(".security_key")
    assert "KKKK" not in done.text


def test_an_update_checks_only_what_changed(client: TestClient) -> None:
    from sqlalchemy.orm.attributes import set_committed_value

    with database(client).sessions() as session:
        sec = Security(symbol="S", name="n", currency="ILS", price_unit=PriceUnit.MAJOR,
                       kind=SecurityKind.ETF)  # fmt: skip
        session.add(sec)
        session.flush()
        set_committed_value(sec, "symbol", "S" * 70)  # a row that already holds a long value
        sec.name = "renamed"
        session.flush()  # only the name is written, and nothing is refused
        sec.symbol = "T" * 70
        from tik.db.base import ValueTooLong

        with pytest.raises(ValueTooLong):
            session.flush()
        session.rollback()


def test_the_longest_mapping_the_index_takes_is_stored_and_longer_is_refused(
    client: TestClient,
) -> None:
    import random

    from tik.db.models import ActionMapping
    from tik.ingest.staging import MAPPING_KEY_BYTES

    rng = random.Random(7)
    hebrew = "".join(chr(rng.randint(0x5D0, 0x5EA)) for _ in range(MAPPING_KEY_BYTES // 2))
    other = "".join(chr(rng.randint(0x5D0, 0x5EA)) for _ in range(MAPPING_KEY_BYTES // 2))
    with database(client).sessions() as session:
        session.add(ActionMapping(portfolio_id=1, institution=Institution.OTSAR, raw_action=hebrew,
                                  description_regex=other,
                                  normalized_type=TransactionType.UNKNOWN))  # fmt: skip
        session.commit()  # a Postgres index row stays under its 2704-byte limit
    body = {"mappings": [{"raw_action": "a" * 501, "type": "FEE"}]}
    error(client.patch("/api/imports/1", json=body), 422, "invalid_request")
    body = {"mappings": [{"raw_action": "a", "description": "d" * 501, "type": "FEE"}]}
    error(client.patch("/api/imports/1", json=body), 422, "invalid_request")
