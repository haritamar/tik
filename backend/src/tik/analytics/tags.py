"""A portfolio's tags as groups of securities, for the by-tag returns."""

from __future__ import annotations

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.periods import TagGroup
from tik.db.models import Portfolio, PortfolioTag, SecurityTag


def tag_groups(session: Session, portfolio: Portfolio) -> list[TagGroup]:
    """The portfolio's tags by name, each with the securities it labels."""
    links: dict[int, set[int]] = defaultdict(set)
    for tag_id, security_id in session.execute(
        select(SecurityTag.portfolio_tag_id, SecurityTag.security_id)
        .join(PortfolioTag, PortfolioTag.id == SecurityTag.portfolio_tag_id)
        .where(PortfolioTag.portfolio_id == portfolio.id)
    ):
        links[tag_id].add(security_id)
    tags = session.scalars(
        select(PortfolioTag)
        .where(PortfolioTag.portfolio_id == portfolio.id)
        .order_by(PortfolioTag.name_key, PortfolioTag.id)
    )
    return [TagGroup(t.id, t.name, frozenset(links[t.id])) for t in tags]
