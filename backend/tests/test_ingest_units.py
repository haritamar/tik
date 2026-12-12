"""Fingerprints, window diff, raw store: pure units."""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from tik.ingest.fingerprint import RowIdentity, fingerprints
from tik.ingest.raw_store import LocalRawStore, sha256_hex
from tik.ingest.window_replace import Keyed, diff


def ident(day: int = 1, amount: str = "-10", qty: str | None = "1", **kw: object) -> RowIdentity:
    fields: dict[str, object] = {
        "value_date": date(2025, 1, day),
        "security_key": "123",
        "type": "BUY",
        "raw_action": "קניה",
        "quantity": None if qty is None else D(qty),
        "amount_ccy": D(amount),
    }
    fields.update(kw)
    return RowIdentity(**fields)  # type: ignore[arg-type]


def test_identical_rows_get_distinct_fingerprints() -> None:
    a, b = fingerprints(1, [ident(), ident()])
    assert a != b


def test_fingerprint_depends_on_account_and_rounds() -> None:
    assert fingerprints(1, [ident()]) != fingerprints(2, [ident()])
    assert fingerprints(1, [ident(amount="-10.001")]) == fingerprints(1, [ident(amount="-10.00")])
    assert fingerprints(1, [ident(qty="1.000000001")]) == fingerprints(1, [ident(qty="1")])
    assert fingerprints(1, [ident(qty=None)]) != fingerprints(1, [ident(qty="0")])


def test_external_id_is_the_fingerprint() -> None:
    assert fingerprints(1, [ident(external_id="TX1")]) == ["TX1"]


def keyed(rows: list[RowIdentity], account: int = 1) -> list[Keyed[RowIdentity]]:
    return [Keyed(fp, r, r) for fp, r in zip(fingerprints(account, rows), rows, strict=True)]


START, END = date(2025, 1, 1), date(2025, 1, 31)


def test_diff_categories() -> None:
    old = keyed([ident(1), ident(2, "-20"), ident(3), ident(4, type="FEE_OTHER", qty=None)])
    new = keyed([ident(1), ident(2, "-25"), ident(5)])
    d = diff(old, new, START, END)
    assert [k.identity.value_date.day for k, _ in d.unchanged] == [1]
    assert [(o.identity.amount_ccy, n.identity.amount_ccy) for o, n in d.changed] == [
        (D(-20), D(-25))
    ]
    assert [k.identity.value_date.day for k in d.added] == [5]
    assert sorted(k.identity.value_date.day for k in d.removed) == [3, 4]
    assert d.existing_in_window == 4
    assert d.warning  # 2 of 4 removed
    assert not d.is_noop


def test_diff_noop_and_no_warning_on_empty_window() -> None:
    rows = keyed([ident(1), ident(2)])
    d = diff(rows, rows, START, END)
    assert d.is_noop and not d.warning
    assert not diff([], rows, START, END).warning


def test_diff_same_txid_different_content_is_a_change() -> None:
    old = keyed([ident(1, external_id="TX1")])
    new = keyed([ident(1, "-11", external_id="TX1")])
    d = diff(old, new, START, END)
    assert len(d.changed) == 1 and not d.added and not d.removed


def test_raw_store(tmp_path: Path) -> None:
    store = LocalRawStore(tmp_path / "raw")
    assert store.list() == []
    key = store.put(b"hello", ".XLSX")
    assert key == f"{sha256_hex(b'hello')}.xlsx"
    assert store.put(b"hello", ".xlsx") == key  # idempotent
    assert store.get(key) == b"hello"
    assert store.list() == [key]
    for bad in ("../x", "a/b", ".hidden"):
        with pytest.raises(ValueError, match="invalid"):
            store.get(bad)


def test_reclassified_row_is_a_change_not_remove_and_add() -> None:
    old = keyed([ident(1), ident(2)])
    new = keyed([ident(1), ident(2, type="FEE_OTHER")])  # the same row, mapped differently
    d = diff(old, new, START, END)
    assert len(d.changed) == 1 and not d.added and not d.removed
    assert d.warning  # 1 of 2 rows rewritten: changed rows count toward the warning
