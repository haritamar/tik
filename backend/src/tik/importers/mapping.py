"""Resolve raw actions to transaction types through action mappings (seed + user rows)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from tik.db.enums import Institution, MappingCondition, TransactionType
from tik.importers.base import ParsedTransaction, ParseResult
from tik.text import normalize_text


@dataclass(frozen=True)
class MappingRule:
    institution: Institution
    raw_action: str
    normalized_type: TransactionType
    condition: MappingCondition = MappingCondition.ANY
    description_regex: str = ""
    priority: int = 0

    @property
    def specificity(self) -> int:
        return (self.condition is not MappingCondition.ANY) + bool(self.description_regex)


def _condition_holds(
    condition: MappingCondition, row: ParsedTransaction, amounts_unsigned: bool = False
) -> bool:
    if amounts_unsigned and condition in (
        MappingCondition.AMOUNT_POSITIVE,
        MappingCondition.AMOUNT_NEGATIVE,
    ):
        return False
    match condition:
        case MappingCondition.ANY:
            return True
        case MappingCondition.AMOUNT_POSITIVE:
            return row.amount_ccy > 0
        case MappingCondition.AMOUNT_NEGATIVE:
            return row.amount_ccy < 0
        case MappingCondition.HAS_SECURITY:
            return row.security is not None
        case MappingCondition.NO_SECURITY:
            return row.security is None


def matches(
    rule: MappingRule,
    institution: Institution,
    row: ParsedTransaction,
    amounts_unsigned: bool = False,
) -> bool:
    if rule.institution is not institution or normalize_text(rule.raw_action) != row.raw_action:
        return False
    if rule.description_regex and not re.search(
        rule.description_regex, normalize_text(row.raw_description or "")
    ):
        return False
    return _condition_holds(rule.condition, row, amounts_unsigned)


def classify_row(
    rules: Iterable[MappingRule],
    institution: Institution,
    row: ParsedTransaction,
    amounts_unsigned: bool = False,
) -> TransactionType:
    """The best matching rule's type: highest priority, then the most specific (a description
    before a condition when they tie). UNKNOWN if none."""
    candidates = [r for r in rules if matches(r, institution, row, amounts_unsigned)]
    if not candidates:
        return TransactionType.UNKNOWN
    best = max(candidates, key=lambda r: (r.priority, r.specificity, bool(r.description_regex)))
    return best.normalized_type


def classify(result: ParseResult, rules: Iterable[MappingRule]) -> None:
    if result.preclassified:
        return
    rule_list = list(rules)
    for row in result.transactions:
        row.type = classify_row(rule_list, result.institution, row, result.amounts_unsigned)


def unknown_actions(result: ParseResult) -> list[tuple[str, str | None]]:
    """Distinct (raw_action, raw_description) pairs still UNKNOWN, for the mapping step."""
    seen: dict[tuple[str, str | None], None] = {}
    for row in result.transactions:
        if row.type is TransactionType.UNKNOWN:
            seen[(row.raw_action, row.raw_description)] = None
    return list(seen)
