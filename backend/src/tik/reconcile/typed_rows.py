"""The transactions of a property's typed rows (`PropertyRow`): the costs of buying it (#396) and
the payments of its price (#397), as typed in its form, one per payment (docs/plan/03-data-model.md,
"Properties").

What was typed is kept in `property_rows`, which nothing but the form changes. Each row counts
through a transaction tik derives from it, in an import of its own with no raw file
(`TYPED_PARSER`, one of `DERIVED_PARSERS`), so that Transactions lists it and every figure counts
it like a row of a file. Those transactions are made afresh whenever what they rest on changes:
the rows, the purchase day (where an undated cost counts), a file saved on the property, and a
rebuild, which deletes every derived import.

A file's rows of the costs of buying count instead of the typed ones: while the property has one,
the typed rows have no transaction, so nothing counts twice. Their own rows stay, and count again
once no file states the costs. The same goes for the payments of the price, apart from the costs.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tik.db.enums import (
    AccountKind,
    CostKind,
    ImportStatus,
    PaidBy,
    PropertyItem,
    PropertyValueKind,
    TransactionType,
)
from tik.db.models import Account, Import, Property, PropertyRow, PropertyValue, Transaction

TYPED_PARSER = "typed-property-1"
TYPED_ACTION = "tik: a cost of buying typed in the property's form"
TYPED_PAYMENT = "tik: a payment of the price typed in the property's form"
TYPED_ACTIONS = (TYPED_ACTION, TYPED_PAYMENT)
ZERO = Decimal(0)


@dataclass(frozen=True)
class Cost:
    """A cost of buying as the form gives it: `day` None counts on the purchase day."""

    amount: Decimal
    day: date | None = None
    kind: CostKind | None = None


@dataclass(frozen=True)
class Payment:
    """A payment of the price as the form gives it."""

    day: date
    amount: Decimal
    paid_by: PaidBy = PaidBy.OWNER


def is_typed(t: Transaction) -> bool:
    return t.raw_action in TYPED_ACTIONS


def costs_of(session: Session, account_id: int) -> list[PropertyRow]:
    """The property's typed costs of buying, in the order they were typed."""
    return list(
        session.scalars(
            select(PropertyRow)
            .where(
                PropertyRow.account_id == account_id,
                PropertyRow.item == PropertyItem.PURCHASE_COSTS,
            )
            .order_by(PropertyRow.id)
        )
    )


def replace_costs(session: Session, account_id: int, costs: list[Cost]) -> None:
    """The property's costs of buying are these now (checked by the caller). The old sum goes too,
    so that a release before the rows can't count it beside them after a rollback."""
    session.execute(
        delete(PropertyRow).where(
            PropertyRow.account_id == account_id,
            PropertyRow.item == PropertyItem.PURCHASE_COSTS,
        )
    )
    session.add_all(
        PropertyRow(account_id=account_id, item=PropertyItem.PURCHASE_COSTS, date=c.day,
                    amount=c.amount, kind=c.kind)
        for c in costs
    )  # fmt: skip
    details = session.get(Property, account_id)
    if details is not None:
        details.purchase_costs = None
    session.flush()


def payments_of(session: Session, account_id: int) -> list[PropertyRow]:
    """The property's typed payments of its price, by day, then in the order typed."""
    return list(
        session.scalars(
            select(PropertyRow)
            .where(
                PropertyRow.account_id == account_id,
                PropertyRow.item == PropertyItem.PURCHASE_PAYMENT,
            )
            .order_by(PropertyRow.date, PropertyRow.id)
        )
    )


def replace_payments(session: Session, account_id: int, payments: list[Payment]) -> None:
    """The property's payments of its price are these now (checked by the caller)."""
    session.execute(
        delete(PropertyRow).where(
            PropertyRow.account_id == account_id,
            PropertyRow.item == PropertyItem.PURCHASE_PAYMENT,
        )
    )
    session.add_all(
        PropertyRow(account_id=account_id, item=PropertyItem.PURCHASE_PAYMENT, date=p.day,
                    amount=p.amount, paid_by=p.paid_by)
        for p in payments
    )  # fmt: skip
    session.flush()


def purchase_day(session: Session, account_id: int) -> date | None:
    return session.scalar(
        select(PropertyValue.date).where(
            PropertyValue.account_id == account_id,
            PropertyValue.kind == PropertyValueKind.PURCHASE,
        )
    )


def stated_by_file(
    session: Session, account_id: int, item: PropertyItem = PropertyItem.PURCHASE_COSTS
) -> bool:
    """Whether a row of a file on the property states its costs of buying (or, with `item`, the
    payments of its price)."""
    found = session.scalar(
        select(Transaction.id)
        .where(
            Transaction.account_id == account_id,
            Transaction.property_item == item,
            Transaction.raw_action.not_in(TYPED_ACTIONS),
        )
        .limit(1)
    )
    return found is not None


def day_of(row: PropertyRow, bought: date | None) -> date | None:
    """The day a typed cost or payment counts on; None is the purchase day, wherever that is moved
    to. So is a day before the purchase, which was moved past it while a file stated the costs (or
    the payments; the form doesn't show the typed ones then): it would count in no figure. The day
    stays stored, and counts again if the purchase is moved back."""
    return None if row.date is None or (bought is not None and row.date < bought) else row.date


def _wanted(session: Session, account: Account) -> list[dict[str, Any]]:
    """The transactions the property's typed rows count through, as their fields."""
    bought = purchase_day(session, account.id)
    if bought is None:
        return []
    costs = [] if stated_by_file(session, account.id) else costs_of(session, account.id)
    paid = PropertyItem.PURCHASE_PAYMENT
    payments = [] if stated_by_file(session, account.id, paid) else payments_of(session, account.id)
    return _costs(account, costs, bought) + [
        {
            "fingerprint": hashlib.sha256(f"typed-property-row-{r.id}".encode()).hexdigest(),
            "value_date": day_of(r, bought) or bought,
            "type": TransactionType.CASH_DEPOSIT,
            "raw_action": TYPED_PAYMENT,
            "currency": account.base_currency,
            "amount_ccy": r.amount,
            "amount_ils": r.amount if account.base_currency == "ILS" else None,
            "property_item": paid,
            "raw_json": {
                "row": r.id,
                "paid_by": (r.paid_by or PaidBy.OWNER).value,
            },
        }
        for r in payments
    ]


def _costs(account: Account, rows: list[PropertyRow], bought: date) -> list[dict[str, Any]]:
    return [
        {
            "fingerprint": hashlib.sha256(f"typed-property-row-{r.id}".encode()).hexdigest(),
            "value_date": day_of(r, bought) or bought,
            "type": TransactionType.CASH_DEPOSIT,
            "raw_action": TYPED_ACTION,
            "currency": account.base_currency,
            "amount_ccy": r.amount,
            "amount_ils": r.amount if account.base_currency == "ILS" else None,
            "property_item": PropertyItem.PURCHASE_COSTS,
            "raw_json": {
                "row": r.id,
                "kind": None if r.kind is None else r.kind.value,
                "undated": day_of(r, bought) is None,
            },
        }
        for r in rows
    ]


def _fields(t: Transaction) -> dict[str, Any]:
    return {
        "fingerprint": t.fingerprint, "value_date": t.value_date, "type": t.type,
        "raw_action": t.raw_action, "currency": t.currency, "amount_ccy": t.amount_ccy,
        "amount_ils": t.amount_ils, "property_item": t.property_item, "raw_json": t.raw_json,
    }  # fmt: skip


def sync_property(session: Session, account: Account) -> bool:
    """Make the property's derived transactions match its typed rows; whether anything changed.
    Nothing is written when they already do, so a read of the same figures stays cached."""
    wanted = _wanted(session, account)
    imports = list(
        session.scalars(
            select(Import)
            .where(Import.account_id == account.id, Import.parser_version == TYPED_PARSER)
            .order_by(Import.id)
        )
    )
    held = list(
        session.scalars(
            select(Transaction)
            .where(Transaction.import_id.in_([i.id for i in imports]))
            .order_by(Transaction.id)
        )
    )
    if len(imports) == (1 if wanted else 0) and [_fields(t) for t in held] == wanted:
        return False
    session.execute(delete(Transaction).where(Transaction.import_id.in_([i.id for i in imports])))
    session.execute(delete(Import).where(Import.id.in_([i.id for i in imports])))
    session.flush()
    if not wanted:
        return True
    key = f"typed-property-{account.id}"
    imp = Import(
        portfolio_id=account.portfolio_id,
        account_id=account.id,
        institution=account.institution,
        report_kind=None,
        file_name="typed: the property's costs of buying and payments of its price",
        file_sha256=hashlib.sha256(key.encode()).hexdigest(),
        raw_path="",
        imported_at=datetime.now(UTC),
        parser_version=TYPED_PARSER,
        status=ImportStatus.COMMITTED,
    )
    session.add(imp)
    session.flush()
    session.add_all(
        Transaction(account_id=account.id, import_id=imp.id, commission=ZERO, custody_fee=ZERO,
                    tax_il=ZERO, tax_foreign=ZERO, **fields)
        for fields in wanted
    )  # fmt: skip
    session.flush()
    return True


def derive_typed_rows(session: Session, portfolio_id: int) -> int:
    """Bring every property of the portfolio in line (`sync_property`); how many changed."""
    accounts = session.scalars(
        select(Account)
        .where(Account.portfolio_id == portfolio_id, Account.account_kind == AccountKind.PROPERTY)
        .order_by(Account.id)
    ).all()
    return sum(sync_property(session, a) for a in accounts)


def adopt_old_costs(session: Session) -> int:
    """Move each property's costs of buying typed as one sum, before they were rows, into one
    undated row, and clear the sum; then derive every property's transactions. A sum is there only
    from a release before the rows (a rollback's included), so it replaces the rows. Without a
    purchase it counted in nothing, and goes. Idempotent (`tik migrate`, on every deploy); returns
    the sums moved."""
    moved = 0
    for details in session.scalars(
        select(Property).where(Property.purchase_costs.is_not(None)).order_by(Property.account_id)
    ):
        amount = details.purchase_costs
        assert amount is not None
        if purchase_day(session, details.account_id) is None:
            details.purchase_costs = None
            session.flush()
            continue
        replace_costs(session, details.account_id, [Cost(amount)])
        moved += 1
    portfolios = session.scalars(
        select(Account.portfolio_id)
        .where(Account.account_kind == AccountKind.PROPERTY)
        .distinct()
        .order_by(Account.portfolio_id)
    ).all()
    for portfolio_id in portfolios:
        derive_typed_rows(session, portfolio_id)
    return moved
