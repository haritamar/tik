"""A security's ISIN: its own, or else the one that import records state (#244).

An ISIN is unique among securities, so of one fund held in two currencies only one security has
it. The other's is still in `import_securities`, beside the name its reports give. It is read from
there for what tik looks up by ISIN (the region, TASE's Foreign ETFs, a Yahoo ticker); it is never
stored on the security, nor used to match a report's rows.

Securities are shared and what a portfolio's reports say is not: the caller names the portfolios
whose records may be read. A portfolio's figures read its own; the refresh job, whose ticker every
holder sees, reads those of all who hold the security, and each of them must state the ISIN.
See docs/plan/08-market-data.md, "Found tickers", and docs/plan/10-analytics.md, "Classification".
"""

from __future__ import annotations

import re
from collections.abc import Collection

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.access import demo_ids
from tik.db.enums import ClaimField, ClaimStatus
from tik.db.models import (
    Account,
    HoldingsSnapshot,
    Import,
    ImportSecurity,
    Security,
    SecurityClaim,
    Transaction,
)

AN_ISIN = re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]")


def _clean(isin: str) -> str:
    return isin.strip().upper()


def isin_of(session: Session, security: Security, portfolio_ids: Collection[int]) -> str | None:
    """The security's own ISIN, else the one that the records of every one of these portfolios
    state. None when one of them states none, when two differ, or when an admin answered that it
    isn't this security's."""
    if security.isin:
        return security.isin
    if not portfolio_ids:
        return None
    stated: dict[int, set[str]] = {i: set() for i in portfolio_ids}
    for portfolio_id, said in session.execute(
        select(Import.portfolio_id, ImportSecurity.isin)
        .join(Import, Import.id == ImportSecurity.import_id)
        .where(
            ImportSecurity.security_id == security.id,
            ImportSecurity.isin.is_not(None),
            Import.portfolio_id.in_(portfolio_ids),
        )
        .distinct()
    ):
        isin = _clean(said or "")
        if AN_ISIN.fullmatch(isin):  # a cell may hold anything
            stated[portfolio_id].add(isin)
    found = set().union(*stated.values())
    if len(found) != 1 or not all(stated.values()):
        return None
    [isin] = found
    refused = session.scalars(
        select(SecurityClaim.value).where(
            SecurityClaim.security_id == security.id,
            SecurityClaim.field == ClaimField.ISIN,
            SecurityClaim.status == ClaimStatus.KEPT,
        )
    )
    return None if isin in map(_clean, refused) else isin


def holders_of(session: Session, security: Security) -> set[int]:
    """The portfolios with rows of the security (the demo isn't one, as in `claims.holders`)."""
    found: set[int] = set()
    for model in (Transaction, HoldingsSnapshot):
        found |= set(
            session.scalars(
                select(Account.portfolio_id)
                .join(model, model.account_id == Account.id)
                .where(model.security_id == security.id)
                .distinct()
            )
        )
    return found - demo_ids(session)
