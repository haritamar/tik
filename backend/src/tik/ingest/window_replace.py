"""Window replacement: an import is the source of truth for its account and period.

Rows are matched by fingerprint. A matched pair whose content differs (possible for Kraken,
where the fingerprint is the txid) is a change; so is a leftover removed + added pair with the
same value_date, security_key and type. See docs/plan/06-import-pipeline.md, "Window replacement".
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

from tik.ingest.fingerprint import RowIdentity

REMOVAL_WARNING_SHARE = 0.2


@dataclass(frozen=True)
class Keyed[Old]:
    fingerprint: str
    identity: RowIdentity
    item: Old


@dataclass
class Diff[Old, New]:
    added: list[Keyed[New]] = field(default_factory=list)
    removed: list[Keyed[Old]] = field(default_factory=list)
    changed: list[tuple[Keyed[Old], Keyed[New]]] = field(default_factory=list)
    unchanged: list[tuple[Keyed[Old], Keyed[New]]] = field(default_factory=list)
    # Same row (same identity), but other stored fields differ: updated in place on commit.
    refreshed: list[tuple[Keyed[Old], Keyed[New]]] = field(default_factory=list)
    existing_in_window: int = 0

    @property
    def warning(self) -> bool:
        """Many existing rows would disappear or be rewritten: likely a partial file or the wrong
        account. Changed rows count too, so loose pairing can't hide removals."""
        if not self.existing_in_window:
            return False
        gone = len(self.removed) + len(self.changed)
        return gone / self.existing_in_window > REMOVAL_WARNING_SHARE

    @property
    def is_noop(self) -> bool:
        return not (self.added or self.removed or self.changed or self.refreshed)


def _content(identity: RowIdentity) -> tuple[object, ...]:
    return (
        identity.value_date,
        identity.security_key,
        identity.type,
        identity.raw_action,
        identity.quantity,
        identity.amount_ccy,
        identity.currency,
        identity.outside_cash,
    )


def _same_event(i: RowIdentity) -> tuple[object, ...]:
    return (i.value_date, i.security_key, i.type)


def _reclassified(i: RowIdentity) -> tuple[object, ...]:
    return (i.value_date, i.security_key, i.raw_action)


def in_window(d: date, start: date, end: date) -> bool:
    return start <= d <= end


def diff[Old, New](
    existing: Sequence[Keyed[Old]],
    incoming: Sequence[Keyed[New]],
    start: date,
    end: date,
) -> Diff[Old, New]:
    """`existing`: the account's rows in [start, end], plus (Kraken) any row sharing a txid with
    the file. `incoming`: the file's rows, all inside the window."""
    result: Diff[Old, New] = Diff(
        existing_in_window=sum(in_window(k.identity.value_date, start, end) for k in existing)
    )
    # Two stored rows can share a fingerprint: equal payments of two loans, from a file of each.
    by_fp: dict[str, list[Keyed[Old]]] = defaultdict(list)
    for old in existing:
        by_fp[old.fingerprint].append(old)
    leftover_new: list[Keyed[New]] = []
    for new in incoming:
        same = by_fp.get(new.fingerprint)
        if not same:
            leftover_new.append(new)
            continue
        old = same.pop(0)
        if _content(old.identity) == _content(new.identity):
            result.unchanged.append((old, new))
        else:
            result.changed.append((old, new))
    left = {id(k) for olds in by_fp.values() for k in olds}
    leftover_old = [k for k in existing if id(k) in left]

    # The same content counted at another place among equal rows (a file that lists the loan of
    # equal payments second): the same row, which only gets its new fingerprint.
    twins: dict[tuple[object, ...], list[Keyed[Old]]] = defaultdict(list)
    for old in leftover_old:
        if old.identity.external_id is None:
            twins[_content(old.identity)].append(old)
    unmatched: list[Keyed[New]] = []
    for new in leftover_new:
        same = None if new.identity.external_id else twins.get(_content(new.identity))
        if same:
            old = same.pop(0)
            left.discard(id(old))
            result.unchanged.append((old, new))
        else:
            unmatched.append(new)
    leftover_new = unmatched
    leftover_old = [k for k in leftover_old if id(k) in left]

    # Pair what's left as changes: first the same event with different numbers (same date,
    # security and type), then the same row re-classified (same date, security and raw action).
    for key_of in (_same_event, _reclassified):
        pool: dict[tuple[object, ...], list[Keyed[Old]]] = defaultdict(list)
        for old in leftover_old:
            pool[key_of(old.identity)].append(old)
        unpaired: list[Keyed[New]] = []
        for new in leftover_new:
            candidates = pool.get(key_of(new.identity))
            if candidates:
                result.changed.append((candidates.pop(0), new))
            else:
                unpaired.append(new)
        leftover_old = [old for olds in pool.values() for old in olds]
        leftover_new = unpaired
    result.added = leftover_new
    result.removed = leftover_old
    return result
