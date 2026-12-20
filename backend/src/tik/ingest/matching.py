"""Matching a report's rows to securities: which security each name in a file goes to, and what
the file may then change about that security by itself or has to ask an administrator.

Read it from `Matching._decide`, which settles where every name of a file goes, once for the whole
file. `_find_security` then answers for one name, and `_security_id` is what saving a row calls: it
stores a new security, or takes what the file says about a known one (`_take_facts`). The rules it
keeps are in docs/plan/13-storage-backup-and-hosting-readiness.md, "Reports and shared securities".

`ImportService` (ingest/staging.py) builds on it: the import itself (staging, the preview and its
notes, saving the rows) is there. The matches saved with each import are in
ingest/stored_matches.py, and the administrators' questions in ingest/claims.py.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field, replace
from functools import partial

from sqlalchemy import exists, or_, select, update
from sqlalchemy.orm import Session

from tik.access import demo_ids, lock_portfolio
from tik.db.enums import (
    ClaimField,
    ClaimStatus,
    CurrencySource,
    ImportStatus,
    KindSource,
    PriceUnit,
    SecurityKind,
)
from tik.db.models import (
    HoldingsSnapshot,
    Import,
    Portfolio,
    Security,
    SecurityClaim,
    Transaction,
)
from tik.importers.base import ParsedTransaction, ParseResult, SecurityRef
from tik.ingest import claims, stored_matches
from tik.ingest.errors import ImportError_
from tik.ingest.merge_securities import (
    MergeConflictError,
    can_merge,
    held_together,
    merge_security,
    merged_symbol,
    real_symbol,
    same_listing,
    same_prices,
    symbol_is_anothers,
)
from tik.ingest.stored_matches import Listing, listing_of
from tik.ingest.window_replace import Diff
from tik.marketdata.kinds import DERIVED_KINDS, kind_from_catalog, reclassify
from tik.marketdata.tase import is_tase_number
from tik.notes import Note


@dataclass(frozen=True)
class Proposal:
    """What a report's reference says of a stored security that isn't stored: `other` is the
    security that already has the ISIN (the two are one), or for a currency, that same security
    when a report stated another currency for it. `merged`: for another fact than the ISIN, the
    security this import merges into the one the report names, whatever is known of it. `second`: a
    currency stated beside the one the same file settles (`_own_currencies`)."""

    field: ClaimField
    value: str
    other: Security | None = None
    merged: Security | None = None
    second: bool = False


@dataclass
class Move:
    """Rows that go from a security to the listing of its own that their name gets."""

    name: Listing
    names: set[Listing]  # the symbols it had
    old: int
    rows: list[int]


@dataclass
class Plan:
    """Where the names of one file go (`Matching._decide`)."""

    on: dict[Listing, int] = field(default_factory=dict)  # each name -> its security
    known: dict[Listing, int] = field(default_factory=dict)  # where the file was saved before
    # Those that can't be on the security of another row -> the securities they aren't on
    apart: dict[Listing, set[int]] = field(default_factory=dict)
    held: set[int] = field(default_factory=set)  # the securities its holdings are on
    refused: list[Note] = field(default_factory=list)
    moves: list[Move] = field(default_factory=list)
    uses: dict[Listing, int] | None = None  # where the portfolio's reports have each name

    def copy(self) -> Plan:
        return Plan(
            dict(self.on),
            dict(self.known),
            {name: set(ids) for name, ids in self.apart.items()},
            set(self.held),
            list(self.refused),
            [replace(move) for move in self.moves],
            self.uses,
        )

    def merged(self, old: int, new: int) -> None:
        """One security was merged into another on the way."""
        self.on = {name: new if on == old else on for name, on in self.on.items()}
        self.held = {new if on == old else on for on in self.held}
        for move in self.moves:
            move.old = new if move.old == old else move.old


def _default_kind(key: str, is_tase: bool, currency: str | None) -> SecurityKind:
    """The kind of a new security no report classified: crypto outside TASE; on TASE the fund
    catalog's (ETF when it isn't listed, or when the number is a broker's own for a foreign
    security; `reclassify` then looks at how it is priced)."""
    if not is_tase:
        return SecurityKind.CRYPTO
    return (kind_from_catalog(key) if is_tase_number(key, currency) else None) or SecurityKind.ETF


def _names(ref: SecurityRef, security: Security) -> bool:
    """Whether a reference gives the security's ISIN or its TASE number."""
    return (ref.isin is not None and ref.isin == security.isin) or (
        ref.key.isdigit() and ref.key == security.tase_number
    )


class Matching(ABC):
    """Matches the names of one portfolio's files to securities."""

    def __init__(
        self,
        session: Session,
        portfolio_id: int,
        *,
        admin: bool = False,
        holders: dict[int, set[int]] | None = None,
        were_on: dict[int, set[claims.RowOn]] | None = None,
    ):
        """`admin`: whoever imports may change shared facts of a security for everyone, and the
        preview says what committing changes. `holders` (a rebuild's, which deletes every row
        first): the portfolios that held each security before; `were_on`: the securities each
        import had rows of, with their currency."""
        self.session = session
        self.portfolio_id = portfolio_id
        self.admin = admin
        self.holders = holders
        self.were_on = were_on
        self._held: dict[int, bool] = {}  # whether others hold a security, per preview
        self._backed: dict[int, bool] = {}  # whether a report states its currency, per preview
        # What `_record_agreed` has looked at in this import: a file repeats it on every row.
        self._agreed: set[tuple[object, ...]] = set()
        # TASE numbers the file states in several currencies -> the one it settles, per preview
        self._settles: dict[str, str] = {}
        self._plan = Plan()  # where the import being read goes
        # During a rebuild: the security of each name in that import's file (`stored_matches`)
        self._recorded: dict[stored_matches.Name, int] = {}
        # The committed files read again. Never cleared: files don't change.
        self._read: dict[int, ParseResult | None] = {}

    @abstractmethod
    def _parse(self, imp: Import) -> ParseResult:
        """What an import's raw file says."""

    # --- where the file's names go ---------------------------------------------------------------

    def _decide(self, imp: Import, result: ParseResult, *, before: int | None = None) -> None:
        """Settle where each name of the file goes, once for the whole import (a commit replaces
        rows, and merges securities, on the way): where the import's own stored matches have it,
        when it was saved before (`before`: as this import), else where the portfolio's
        latest report that uses the name does (`_followed`), else by the rules. A TASE number is
        one security whatever else is said, so it is looked up each time. Nothing is written,
        except for the matches of imports from before they were stored."""
        self._recorded = {}
        if self.were_on is None:
            self.fill_matches()
            before = imp.id or before
            known = stored_matches.recorded(self.session, before) if before else {}
            known = known or stored_matches.recorded(
                self.session, (imp.summary_json or {}).get("refreshes") or 0
            )
        else:
            self._recorded = known = stored_matches.recorded(self.session, imp.id)
        plan = self._plan = Plan()
        refs = [r for r in self._refs(result) if not r.key.isdigit()]
        plan.known = {listing_of(n): on for n, on in known.items() if not n.key.isdigit()}
        plan.on = {listing_of(r): plan.known[listing_of(r)] for r in refs
                   if listing_of(r) in plan.known}  # fmt: skip
        for ref in refs:
            name = listing_of(ref)
            if name not in plan.on:
                found = self._followed(ref, refs) or self._by_rules(ref)
                if found is not None:
                    plan.on[name] = found.id
        self._part_holdings(result)
        self._plan_moves(refs)

    def _uses(self) -> dict[Listing, int]:
        """The security that each name is on in the portfolio's latest report that has it, as the
        import being read found it."""
        if self._plan.uses is None:
            self._plan.uses = stored_matches.latest(self.session, self.portfolio_id)
        return self._plan.uses

    def _followed(self, ref: SecurityRef, refs: list[SecurityRef]) -> Security | None:
        """The security that the portfolio's latest report which uses the name has it on. Where
        none does: a symbol is a renamed one if the portfolio has that ISIN in that currency on one
        security and the file has no other symbol for it; a symbol alone goes with the latest
        report that gives it in no other currency. Coins are found by their symbol."""
        if ref.price_unit is PriceUnit.CRYPTO:
            return None
        name, uses = listing_of(ref), self._uses()
        on = uses.get(name)
        if on is None and name.isin:
            others = {i for n, i in uses.items() if n.same_but_symbol(name)}
            if len(others) == 1 and not self._other_symbol(name, min(others), refs):
                [on] = others
        elif on is None:
            on = next((i for n, i in uses.items() if n.same_symbol_alone(name)), None)
        if on is None:
            return None
        security = self.session.get_one(Security, on)
        if security.price_unit is PriceUnit.CRYPTO:  # (an older version's: only Kraken names one)
            return None
        return None if self._is_another(security, ref, refs) else security

    def _other_symbol(self, name: Listing, on: int, refs: list[SecurityRef]) -> bool:
        """Whether the file names the listing by another symbol too, with the ISIN or alone."""
        for other in refs:
            n = listing_of(other)
            if n.symbol == name.symbol:
                continue
            if n.same_but_symbol(name):
                return True
            if n.isin is None:
                found = self._followed(other, refs) or self._by_rules(other)
                if found is not None and found.id == on:
                    return True
        return False

    def _is_another(self, security: Security, ref: SecurityRef, refs: list[SecurityRef]) -> bool:
        """Whether a file states a currency by which the ISIN is another listing than the one the
        portfolio's reports have it on: until now they only assumed that currency (a
        dividend's), and the file names the security in its own currency too, or no report states
        that one, or one of the portfolio does, so saving would be refused."""
        name = listing_of(ref)
        stated = next((r for r in refs if r.currency_stated and listing_of(r) == name), None)
        if stated is None or not name.isin or self.were_on is not None:
            return False
        if not self._states_currency(security, stated) or self._was_stated(security, name):
            return False
        if not self._report_stated(security):
            return True
        own = replace(name, currency=security.currency, price_unit=security.price_unit)
        return any(listing_of(r).same_but_symbol(own) for r in refs) or any(
            self._conflicts(security, p) and not self._waits(security, p)
            for p in self._proposals(security, stated)
        )

    def _was_stated(self, security: Security, name: Listing) -> bool:
        """Whether a report of the portfolio that has this listing on the security states its
        currency. One that can't be read may."""
        return any(
            (result := self._read_before(imp)) is None
            or any(
                r.currency_stated and listing_of(r).same_but_symbol(name)
                for r in self._refs(result)
            )
            for imp in self._reports_of(security, name)
        )

    def _reports_of(self, security: Security, name: Listing) -> list[Import]:
        """The portfolio's imports that have the name, under any symbol, matched to the security."""
        ids = stored_matches.of_listing(self.session, self.portfolio_id, security.id, name)
        return [self.session.get_one(Import, i) for i in ids]

    def _part_holdings(self, result: ParseResult) -> None:
        """A day holds one row of a security, so two holdings of the report that would go to one
        are parted: one stays, and the others are listings of their own when they have another
        currency. Those with the same one go by the rules alone, and the file is refused if that
        is the same security too. Also refused: a currency that an administrator's answer
        replaced, where the portfolio has rows in it on the security (#204)."""
        plan = self._plan
        held: dict[object, SecurityRef] = {}
        for h in result.holdings:
            numbered = h.security.key.isdigit()
            held.setdefault(h.security.key if numbered else listing_of(h.security), h.security)
        parted: set[object] = set()

        def on(ref: SecurityRef) -> int | None:
            found = self._find_security(ref)
            return found.id if found else None

        def stays(ref: SecurityRef, security: Security) -> tuple[bool, ...]:
            """The least of these stays: what was saved so, a TASE number, the currency that a
            report states of the security, what the portfolio's reports have there, the
            security's currency, a name with the ISIN, the security's symbol; else the first."""
            fits = ref.currency == security.currency
            return (
                not ref.key.isdigit() and listing_of(ref) not in plan.known,
                not ref.key.isdigit(),
                not (fits and self._report_stated(security)),
                self._uses().get(listing_of(ref)) != security.id,
                not fits,
                ref.isin is None,
                (ref.symbol or ref.key) != security.symbol,
            )

        while True:
            groups: dict[int, list[object]] = {}
            for name, ref in held.items():
                found = on(ref)
                if found is not None:
                    groups.setdefault(found, []).append(name)
            move = next(
                (
                    (security_id, names, name)
                    for security_id, names in groups.items()
                    if len(names) > 1
                    for name in sorted(
                        names,
                        key=lambda n: stays(held[n], self.session.get_one(Security, security_id)),
                    )[1:]
                    if isinstance(name, Listing) and name not in parted and name not in plan.known
                ),
                None,
            )
            if move is None:
                plan.held = set(groups)
                return
            security_id, names, name = move
            assert isinstance(name, Listing)
            parted.add(name)
            security = self.session.get_one(Security, security_id)
            ref = held[name]
            other = (
                any(
                    listing_of(held[n]).currency not in (None, name.currency)
                    for n in names
                    if n != name
                )
                and name.currency is not None
            )
            if (
                other
                and self.were_on is None
                and claims.replaced_currency(self.session, security, ref.price_unit, ref.currency)
                and self._has_rows(security, name.currency)
            ):
                plan.refused.append(self._replaced_note(security, ref))
            plan.on.pop(name, None)
            if other or self.were_on is not None:
                plan.apart[name] = {security_id} | plan.apart.get(name, set())
            found_now = self._by_rules(ref)
            if found_now is not None:
                plan.on[name] = found_now.id

    def _has_rows(self, security: Security, currency: str | None) -> bool:
        """Whether the portfolio has rows on the security from reports that name it in the currency,
        also by its TASE number."""
        return any(
            on == security.id and name.currency == currency
            for imp in claims.imports_on(self.session, security.id, self.portfolio_id)
            for name, on in stored_matches.recorded(self.session, imp.id).items()
        )

    @staticmethod
    def _replaced_note(security: Security, ref: SecurityRef) -> Note:
        return Note(
            "currencies_joined",
            f"{security.name}: this report has it in {security.currency} and in {ref.currency}, "
            "each on its own row. An administrator decided that the two are one security, and "
            f"earlier reports in {ref.currency} are on it, so saving the file would split the "
            "holding in two",
            security_id=security.id,
            security_name=security.name,
            stored=security.currency,
            reported=ref.currency,
        )

    def _plan_moves(self, refs: list[SecurityRef]) -> None:
        """The dividends that go along when a currency gets a listing of its own: the rows of the
        portfolio's earlier reports that have the name on another security, where no report of
        it stated that currency."""
        if self.were_on is not None:
            return
        plan = self._plan
        for name in {listing_of(r): None for r in refs if r.currency_stated and r.isin}:
            if name in plan.known:
                continue
            one = not any(n != name and n.same_but_symbol(name) for n in map(listing_of, refs))
            uses = self._uses()
            names = [n for n in uses if n == name or (one and n.same_but_symbol(name))]
            for old in {uses[n] for n in names} - {plan.on.get(name)}:
                security = self.session.get_one(Security, old)
                if security.currency == name.currency or self._was_stated(security, name):
                    continue
                theirs = {n for n in names if uses[n] == old}
                rows: list[int] = []
                for imp in self._reports_of(security, name):
                    said = self._read_before(imp)
                    assert said is not None  # `_was_stated` read it
                    rows += [
                        t.id
                        for t, ref in stored_matches.rows_of(self.session, imp, said)
                        if listing_of(ref) in theirs and t.security_id == old
                    ]
                if rows:
                    plan.moves.append(Move(name, theirs, old, rows))

    @staticmethod
    def _moving(move: Move, d: Diff[Transaction, ParsedTransaction] | None) -> set[int]:
        """The rows that move: not those that the file replaces, or has under another name now."""
        if d is None:
            return set(move.rows)
        own = {old.item.id for old in d.removed} | {
            old.item.id
            for old, new in (*d.changed, *d.refreshed, *d.unchanged)
            if new.item.security is None or listing_of(new.item.security) != move.name
        }
        return set(move.rows) - own

    def _move_notes(self, d: Diff[Transaction, ParsedTransaction] | None) -> list[Note]:
        """That the dividends move."""
        out = []
        for move in self._plan.moves:
            security = self.session.get_one(Security, move.old)
            count = len(self._moving(move, d))
            if count:
                out.append(
                    Note(
                        "dividends_move",
                        f"{security.name}: this report has it in {move.name.currency} too, as a "
                        f"security of its own. {count} earlier row(s) in {move.name.currency} "
                        "move there",
                        security_id=security.id,
                        security_name=security.name,
                        currency=move.name.currency,
                        rows=count,
                    )
                )
        return out

    def _move_dividends(self, d: Diff[Transaction, ParsedTransaction] | None) -> None:
        self.session.flush()
        for move in self._plan.moves:
            new = self._plan.on[move.name]  # (its row, which states the currency, stored it)
            self.session.execute(
                update(Transaction)
                .where(
                    Transaction.id.in_(self._moving(move, d)), Transaction.security_id == move.old
                )
                .values(security_id=new)
            )
            stored_matches.move(self.session, self.portfolio_id, move.old, new, move.names)

    # --- the security of one name ----------------------------------------------------------------

    def _lookup_security_id(self, ref: SecurityRef | None) -> int | None:
        """The existing security's id, without creating one (for comparisons)."""
        security = None if ref is None else self._find_security(ref)
        return None if security is None else security.id

    def _find_security(self, ref: SecurityRef) -> Security | None:
        """The security a report's reference names. In a rebuild, the one that the import's stored
        matches say. A name without a TASE number goes where the file's plan has it (`_decide`):
        where the portfolio's reports that use it are. Otherwise by the rules for a first time."""
        on = self._matched_to(ref)
        if on is None and not ref.key.isdigit():
            on = self._plan.on.get(listing_of(ref))
        return self._by_rules(ref) if on is None else self.session.get_one(Security, on)

    def _matched_to(self, ref: SecurityRef) -> int | None:
        """During a rebuild: the security that the import's stored matches have for the name. One
        that only says another kind now (a parser fix) is still about the same security."""
        name = stored_matches.name_of(ref)
        if name in self._recorded:
            return self._recorded[name]
        same = {on for n, on in self._recorded.items() if n._replace(kind=name.kind) == name}
        return same.pop() if len(same) == 1 else None

    def _by_rules(self, ref: SecurityRef) -> Security | None:
        """The security of a name that the portfolio's reports haven't used: by TASE number, else by
        ISIN (a foreign security, or one another broker stored by its ISIN first) when it's the
        same listing, else by symbol among those with neither (crypto), so a stock's ticker never
        takes a coin's place. Another listing of an ISIN another security holds (IBKR's dollar
        shares of a company stored in shekels by its TASE number) is its own security, without
        the ISIN, found again by its symbol and price unit. One stored by its ISIN that others
        hold doesn't get its TASE number from this report: the number is its own security
        meanwhile, so all the portfolio's rows with that number stay together, and an admin is
        asked whether the two are one."""
        if ref.key.isdigit():
            found = self.session.scalar(select(Security).where(Security.tase_number == ref.key))
            if found is None and ref.isin:
                found = self.session.scalar(select(Security).where(Security.isin == ref.isin))
                if found is not None and not (
                    same_listing(found, ref.price_unit, ref.currency) and self._may_change(found)
                ):
                    found = None
            return found
        apart = self._plan.apart.get(listing_of(ref))
        if not ref.isin:
            return self._by_symbol(ref, False, but=apart or ())
        found = self.session.scalar(select(Security).where(Security.isin == ref.isin))
        if found is None:
            return None
        if apart is None and (
            same_prices(found, ref.price_unit, ref.currency)
            or claims.replaced_currency(self.session, found, ref.price_unit, ref.currency)
        ):
            return found
        return self._by_symbol(ref, True, but=apart or ())

    def _by_symbol(
        self, ref: SecurityRef, other_listing: bool, *, but: Collection[int] = ()
    ) -> Security | None:
        """Among securities with neither a TASE number nor an ISIN: the same symbol and a
        compatible currency; a coin only a coin; IBKR's other listing only its own (same unit
        and currency). Several: the same unit first, then the oldest."""
        named = self.session.scalars(
            select(Security)
            .where(
                Security.tase_number.is_(None),
                Security.isin.is_(None),
                Security.symbol == (ref.symbol or ref.key),
            )
            .order_by(Security.id)
        ).all()
        crypto = ref.price_unit is PriceUnit.CRYPTO
        fits = [
            s
            for s in named
            # A coin is priced in dollars whatever bought it; a listing has its own currency.
            if (
                s.price_unit is PriceUnit.CRYPTO
                or len({s.currency, ref.currency} - {None}) <= 1
                # A currency the user picked, or tik assumed, isn't ruled out by a file that
                # states none (the file's rows say what tik assumed, not what the user chose).
                or (
                    not ref.currency_stated
                    and not other_listing
                    and s.currency_source is not CurrencySource.REPORT
                )
            )
            and (s.price_unit is PriceUnit.CRYPTO) == crypto  # a coin only a coin
            and (s.price_unit == ref.price_unit or not other_listing)
            and s.id not in but
        ]
        fits.sort(key=lambda s: s.price_unit != ref.price_unit)  # stable: oldest first
        return fits[0] if fits else None

    def _isin_free(self, isin: str) -> bool:
        return self.session.scalar(select(Security.id).where(Security.isin == isin)) is None

    def _shared_isin(self, ref: SecurityRef) -> Security | None:
        """The security that has the ISIN of a TASE number not stored yet, when only an admin may
        say that they are one."""
        if not (ref.isin and ref.key.isdigit()):
            return None
        other = self.session.scalar(select(Security).where(Security.isin == ref.isin))
        same = other is not None and same_listing(other, ref.price_unit, ref.currency)
        return other if same else None

    # --- what the portfolio's earlier files said -------------------------------------------------

    def _read_before(self, imp: Import) -> ParseResult | None:
        """What a committed import's file says; None when it can't be read."""
        if imp.id not in self._read:
            try:
                self._read[imp.id] = self._parse(imp)
            except Exception:  # missing, or no parser reads it any more
                self._read[imp.id] = None
        return self._read[imp.id]

    def fill_matches(self, *, every: bool = False) -> None:
        """Work out, for the portfolio's imports that lack it (or for `every` one: a rebuild reads
        them all anyway), which security each name in their files was matched to
        (`stored_matches`), before the first use of it. No row moves. A file that can't be read
        now is left as it is."""
        of = stored_matches.with_rows if every else stored_matches.incomplete
        if not of(self.session, self.portfolio_id):
            return  # (a preview holds no lock for nothing)
        # As a commit does: two at once would store a name twice.
        lock_portfolio(self.session, self.session.get_one(Portfolio, self.portfolio_id))
        for imp in of(self.session, self.portfolio_id):
            result = self._read_before(imp)
            if result is not None:
                stored_matches.fill(self.session, imp, result, partial(self._as_saved, result))

    def _as_saved(self, result: ParseResult, name: stored_matches.Name, security_id: int) -> bool:
        """Whether a file that names the security so can have been saved on it: it names that one,
        and each fact it gives is stored or was asked about. Otherwise it reads differently since
        (a parser fix), and its rows may be on the security that it named before."""
        security = self.session.get_one(Security, security_id)
        numbered = name.key.isdigit()
        bare = security.isin is None and security.tase_number is None  # a listing of its own
        if numbered:
            named = security.tase_number == name.key
        elif name.isin:
            named = security.isin == name.isin or (bare and self._isin_known(name.isin))
        else:  # (a merge may have left another symbol, and an answer taken back an older one)
            symbol = name.symbol or name.key
            named = (
                not bare
                or security.symbol == symbol
                or self._asked(security, ClaimField.SYMBOL, symbol)
            )
        if not named:
            return False
        # Another unit is another listing, unless an admin replaced a currency with its unit.
        if not numbered and name.isin and security.price_unit is not name.price_unit:
            return self._asked(security, ClaimField.CURRENCY, name.currency or "")
        refs = [r for r in self._refs(result) if stored_matches.name_of(r) == name]
        return not any(
            self._unsettled(security, field, value, numbered)
            for field, value in {item for r in refs for item in self._said_by(r).items()}
        )

    def _isin_known(self, isin: str) -> bool:
        """Whether a security has the ISIN, or had it until an admin took an answer back: only then
        can a report have been saved on a listing of its own, which has none."""
        claimed = select(SecurityClaim.id).where(
            SecurityClaim.field == ClaimField.ISIN, SecurityClaim.value == isin
        )
        return not self._isin_free(isin) or self.session.scalar(claimed.limit(1)) is not None

    def _asked(self, security: Security, field: ClaimField, value: str) -> bool:
        return claims.find(self.session, security.id, field, value) is not None

    def _unsettled(self, security: Security, field: ClaimField, value: str, numbered: bool) -> bool:
        """Whether a report that says this of the security would have changed it, or asked an admin
        (`_proposals`), and neither has happened."""
        stored = claims.stored_value(security, field)
        if stored == value or self._asked(security, field, value):
            return False
        if field is ClaimField.CURRENCY:
            # A pick by hand may be newer than the file, which agreed with an earlier one (#384): by
            # its ISIN it would be another listing now. A TASE number finds it all the same.
            picked = security.currency_source is CurrencySource.MANUAL
            return (numbered or not picked) and security.price_unit is not PriceUnit.CRYPTO
        if field is ClaimField.KIND:
            return security.kind in DERIVED_KINDS
        # (a missing symbol says nothing: taking an answer back leaves none and asks no one else)
        if stored is not None or field is ClaimField.SYMBOL:
            return False
        # (whether one that has the ISIN could be merged may have changed with a later answer)
        return numbered and self._isin_free(value)

    # --- what a file says about a security: taken, or an administrator's question ----------------

    def _refs(self, result: ParseResult) -> list[SecurityRef]:
        """Each distinct thing the file says about a security."""
        found = [*(t.security for t in result.transactions), *(h.security for h in result.holdings)]
        seen = {
            (r.key, r.isin, r.symbol, r.currency, r.currency_stated, r.price_unit, r.kind): r
            for r in found
            if r is not None
        }
        return list(seen.values())

    @staticmethod
    def _said_by(ref: SecurityRef) -> dict[ClaimField, str]:
        """The facts a report gives of a security that an admin may be asked about."""
        said = {
            ClaimField.ISIN: ref.isin,
            ClaimField.SYMBOL: ref.symbol,
            ClaimField.CURRENCY: ref.currency if ref.currency_stated else None,
            # the only kind a report is asked about
            ClaimField.KIND: ref.kind.value if ref.kind is SecurityKind.BOND else None,
        }
        return {field: value for field, value in said.items() if value}

    def _still_said(self, result: ParseResult) -> set[tuple[int, ClaimField, str]]:
        """What the import said of the securities it is matched to and still says: a rebuild asks
        about it, or not, as before (nothing is recorded outside one)."""
        return {
            (on, field, value)
            for ref in self._refs(result)
            if (on := self._recorded.get(stored_matches.name_of(ref))) is not None
            for field, value in self._said_by(ref).items()
        }

    def _others_hold(self, security: Security) -> bool:
        """Whether another portfolio has rows of the security (now, or before a rebuild)."""
        if security.id not in self._held:
            before = (self.holders or {}).get(security.id, set())
            self._held[security.id] = bool(before - {self.portfolio_id}) or claims.others_hold(
                self.session, security.id, self.portfolio_id
            )
        return self._held[security.id]

    def _may_change(self, security: Security) -> bool:
        """Whether a report may change the security by itself (its TASE number, its kind): only
        an admin's when another portfolio holds it."""
        return self.admin or not self._others_hold(security)

    @staticmethod
    def _only_assumed(security: Security) -> bool:
        """Whether anyone's report that states the stored currency may become its source, also
        when others hold the security: the currency stays as it is. From then on it can't be
        picked by hand, and a refresh can drop another fund's prices (#85). Not a pick by hand:
        it counts as a source already, and an admin may still correct it. Nor a security found
        by its symbol alone: there the source decides which files' rows are its own
        (`_by_symbol`), so others' rows could move."""
        return security.currency_source is None and bool(security.tase_number or security.isin)

    @staticmethod
    def _report_stated(security: Security) -> bool:
        return security.currency is not None and security.currency_source is CurrencySource.REPORT

    def _currency_backed(self, security: Security) -> bool:
        """Whether one of the portfolio's reports that still has rows of the security states its
        stored currency. `currency_source` outlives the rows of the report that set it (a later
        report replaced them, or they were another portfolio's), so the files are read again;
        one that can't be read counts as stating it, and so does any in a rebuild, which deleted
        the rows. Kept from the preview to the end of its commit, which changes the rows; a
        currency that the file being saved gives first is backed by it (`_security_id`)."""
        if self.holders is not None:
            return True
        if security.id not in self._backed:
            rows = [
                exists().where(model.import_id == Import.id, model.security_id == security.id)
                for model in (Transaction, HoldingsSnapshot)
            ]
            live = self.session.scalars(
                select(Import)
                .where(
                    Import.portfolio_id == self.portfolio_id,
                    Import.status == ImportStatus.COMMITTED,
                    Import.raw_path != "",  # what tik derives itself states nothing
                    or_(*rows),
                )
                .order_by(Import.id.desc())
            ).all()
            self._backed[security.id] = any(self._says_currency(imp, security) for imp in live)
        return self._backed[security.id]

    def _says_currency(self, imp: Import, security: Security) -> bool:
        result = self._read_before(imp)
        if result is None:  # not known, so it may
            return True
        matched = stored_matches.recorded(self.session, imp.id)
        return any(
            ref.currency_stated
            and ref.currency == security.currency
            # (a name that only a parser fix reads isn't matched yet)
            and matched.get(
                stored_matches.name_of(ref), security.id if _names(ref, security) else 0
            )
            == security.id
            for ref in self._refs(result)
        )

    def _states_currency(self, security: Security, ref: SecurityRef) -> bool:
        """Whether the report states another currency than is stored. Only a stated one (the
        security's own quote currency) may replace it, and never a crypto asset's."""
        return bool(
            ref.currency
            and ref.currency_stated
            and security.currency not in (None, ref.currency)
            and security.price_unit is not PriceUnit.CRYPTO
        )

    def _proposals(self, security: Security, ref: SecurityRef) -> list[Proposal]:
        """The facts of a stored security this reference would fill or replace. A currency that
        contradicts the one a report stated for the security merged into it names that one. One
        the report only assumes doesn't replace the one the merge fills in, nor does any symbol
        (an ISIN in its place isn't one, stored or in the report)."""
        out = []
        if ref.isin and security.isin is None:
            other = self.session.scalar(select(Security).where(Security.isin == ref.isin))
            # An ISIN another listing has (another currency, another number) stays where it is.
            if other is None or can_merge(other, security):
                out.append(Proposal(ClaimField.ISIN, ref.isin, other))
        merged = self._merging(security, out)
        symbol = real_symbol(security) if merged is None else merged_symbol(merged, security)
        if (
            ref.symbol
            and symbol is None
            and ref.symbol not in (ref.isin, security.isin)
            and not (merged is None and symbol_is_anothers(self.session, security, ref.symbol))
        ):
            out.append(Proposal(ClaimField.SYMBOL, ref.symbol, merged=merged))
        unknown = security.currency is None and (
            ref.currency_stated or merged is None or merged.currency is None
        )
        if ref.currency and (unknown or self._states_currency(security, ref)):
            contradicted = (
                merged
                if merged is not None
                and merged.currency_source is CurrencySource.REPORT
                and self._states_currency(merged, ref)
                else None
            )
            second = self._is_second(ref)
            out.append(Proposal(ClaimField.CURRENCY, ref.currency, contradicted, merged, second))
        return out

    def _merging(self, security: Security, proposals: list[Proposal]) -> Security | None:
        """The security this import merges into the one the report names: it has the ISIN, and
        that isn't left to an admin."""
        for p in proposals:
            if p.field is ClaimField.ISIN and p.other and not self._waits(security, p):
                return p.other
        return None

    def _claim(self, security: Security, p: Proposal) -> SecurityClaim | None:
        """What an admin was asked, or answered, about the fact. A question about the duplicate
        counts too: the merge this import does first moves it to the security that stays, and of
        a question both have, "keep" for either one stands (`_merge_claims`). None about a
        symbol or currency the duplicate has: the merge brings it, whatever was answered."""
        claim = claims.find(self.session, security.id, p.field, p.value)
        if p.merged is None:
            return claim
        if claims.stored_value(p.merged, p.field) == p.value:
            return claim if p.field is ClaimField.KIND else None  # (a kind isn't brought)
        moved = claims.find(self.session, p.merged.id, p.field, p.value)
        if claim is None or (
            moved is not None
            and claim.status is ClaimStatus.PENDING
            and moved.status is ClaimStatus.KEPT
        ):
            return moved
        return claim

    def _waits(self, security: Security, p: Proposal) -> bool:
        """Whether the fact is left to an admin: another portfolio holds a security it changes
        and whoever imports isn't one (a currency another report stated has two answers, and
        securities an account holds together can't be merged, so then even an admin is asked, and
        for a listing of its own whoever holds it), or an admin was asked and something else is
        stored, or the currency stored is one that only a report with no rows left stated: the
        only holder has no such file to check, or the same file settles another currency: there
        is no other report to check either. A rebuild never merges two securities, and no
        contradiction stops it: the file was saved, and only reads differently now (#241)."""
        if p.second:
            return True
        claim = self._claim(security, p)
        if claim is not None and claim.status is not ClaimStatus.PENDING:
            return True
        conflict = self._conflicts(security, p)
        if self.were_on is not None and (conflict or p.other is not None):
            return True
        if conflict and claim is not None:
            return True
        shared = self._others_hold(security) or (p.other is not None and self._others_hold(p.other))
        if conflict and not shared:
            stated = [s for s in (security, p.other) if s and self._report_stated(s)]
            return not any(self._currency_backed(s) for s in stated)
        apart = p.other is not None and held_together(self.session, p.other.id, security.id)
        if security.tase_number is None and (
            apart or (p.other is not None and {security.id, p.other.id} <= self._plan.held)
        ):  # its reports stay on it
            return True
        return shared and (conflict or apart or not self.admin)

    @classmethod
    def _conflicts(cls, security: Security, p: Proposal) -> bool:
        """Two reports state two currencies: never settled by importing one of them. The earlier
        one may be about the security this import merges into this one (`p.other`)."""
        return p.field is ClaimField.CURRENCY and (
            p.other is not None or cls._report_stated(security)
        )

    def _own_currencies(self, result: ParseResult) -> dict[str, str]:
        """The securities the file itself states in two currencies (priced trades in both), by
        TASE number, and the one currency it settles; the others wait for an admin (#122). That
        is the stored one if the file states it, so reading the file again changes nothing, else
        the first it states. Only a TASE number names one security whatever the currency: another
        currency of an ISIN or a symbol is another listing (`_find_security`). Not one that a
        holdings report has on two rows: a day holds one per security, so it can't be saved."""
        self._settles = {}
        stated: dict[str, dict[str, SecurityRef]] = {}
        rows = Counter(h.security.key for h in result.holdings)
        for ref in self._refs(result):
            if ref.key.isdigit() and ref.currency and ref.currency_stated and rows[ref.key] < 2:
                stated.setdefault(ref.key, {}).setdefault(ref.currency, ref)
        out = {}
        for key, refs in stated.items():
            if len(refs) < 2:
                continue
            known: list[Security] = []
            for ref in refs.values():
                security = self._find_security(ref)
                if security is not None:
                    merged = [p.merged for p in self._proposals(security, ref) if p.merged]
                    known += [security, *merged]
            known.sort(key=lambda s: not self._report_stated(s))  # stable: a report's first
            stored = (s.currency for s in known if s.currency in refs)
            out[key] = next(stored, None) or next(iter(refs))
        return out

    def _is_second(self, ref: SecurityRef) -> bool:
        return ref.currency_stated and self._settles.get(ref.key, ref.currency) != ref.currency

    @staticmethod
    def _says_bond(security: Security, ref: SecurityRef) -> bool:
        """Whether the report calls a security stored with a default kind a bond."""
        return ref.kind is SecurityKind.BOND and security.kind in DERIVED_KINDS

    def _becomes_bond(self, security: Security, ref: SecurityRef) -> bool:
        """Whether the report says that a security stored with a default kind is a bond (old#586): a
        file that doesn't say so (transactions, statements) may have stored it first. Not when
        the report's currency isn't taken: a broker's own number for a foreign bond may be some
        fund's TASE number, and then the row isn't about what is stored. Nor when an admin kept
        the stored kind, also of a security this import merges into it."""
        if not self._says_bond(security, ref):
            return False
        proposals = self._proposals(security, ref)
        asked = self._kind_claim(security, proposals)
        if asked is not None and asked.status is ClaimStatus.KEPT:
            return False
        return not self._currency_waits(security, proposals)

    def _kind_claim(self, security: Security, proposals: list[Proposal]) -> SecurityClaim | None:
        """What an admin was asked, or answered, about the security being a bond, or about the one
        this import merges into it."""
        merged = self._merging(security, proposals)
        return self._claim(
            security, Proposal(ClaimField.KIND, SecurityKind.BOND.value, merged=merged)
        )

    def _currency_waits(self, security: Security, proposals: list[Proposal]) -> bool:
        """Whether the report's currency isn't taken: the row may be about another security."""
        return any(
            p.field is ClaimField.CURRENCY
            and (self._conflicts(security, p) or self._waits(security, p))
            for p in proposals
        )

    # --- saving it -------------------------------------------------------------------------------

    def _settle_currencies(self, result: ParseResult, import_id: int) -> None:
        """Before the file's rows are written, in whatever order: the currency it settles for a
        security it states in two goes first, so the others are the ones that wait."""
        for ref in self._refs(result):
            if ref.currency_stated and self._settles.get(ref.key) == ref.currency:
                self._security_id(ref, import_id)

    def _security_id(self, ref: SecurityRef | None, import_id: int | None = None) -> int | None:
        if ref is None:
            return None
        is_tase = ref.key.isdigit()
        security = self._find_security(ref)
        if security is not None and stored_matches.name_of(ref) in self._recorded:
            if import_id:  # a rebuild: what the file says was taken, or asked about, already
                self._record_agreed(security, ref, import_id)
            return security.id
        if security is None:
            security = Security(
                tase_number=ref.key if is_tase else None,
                symbol=ref.symbol or (None if is_tase else ref.key),
                # The ISIN may be another listing's already (see _find_security).
                isin=ref.isin if ref.isin and self._isin_free(ref.isin) else None,
                name=ref.name or ref.key,
                currency=ref.currency,
                currency_source=(
                    CurrencySource.REPORT if ref.currency and ref.currency_stated else None
                ),
                price_unit=ref.price_unit,
                kind=ref.kind or _default_kind(ref.key, is_tase, ref.currency),
                kind_source=KindSource.REPORT if ref.kind is SecurityKind.BOND else None,
            )
            self.session.add(security)
            self.session.flush()
            if is_tase:  # the rule `tik migrate` applies, so they agree
                reclassify(self.session, security)
        elif is_tase and security.tase_number is None:  # `_find_security` checked it may be given
            security.tase_number = ref.key
            reclassify(self.session, security)
        elif (
            not is_tase
            and ref.isin
            and security.isin == ref.isin
            and self.portfolio_id not in demo_ids(self.session)  # its reports rely on no answer
        ):
            for claim in claims.relied_on(
                self.session, security, ref.isin, ref.price_unit, ref.currency
            ):
                claim.final = True
        if not is_tase:  # the file's other rows with the name too
            self._plan.on.setdefault(listing_of(ref), security.id)
        self._take_facts(security, ref, import_id)  # fill what earlier reports didn't say
        if ref.currency_stated and ref.currency == security.currency:
            # unless the preview decided: another row of this file may state another currency
            self._backed.setdefault(security.id, True)
        return security.id

    def _claim_isin(self, security: Security, p: Proposal) -> None:
        """Give a security the ISIN a report names for it. If another security holds it (IBKR's,
        stored by ISIN before this TASE number was linked to it), they are one: merged."""
        if p.other is not None:
            old = p.other.id
            try:
                merge_security(self.session, p.other, security)
            except MergeConflictError as e:
                raise ImportError_(str(e)) from e
            self._held.clear()
            self._agreed.clear()  # the duplicate's claims are this one's now
            if old in self._backed:  # what the preview decided holds for the one that stays
                self._backed[security.id] = self._backed.pop(old)
            self._plan.merged(old, security.id)
        security.isin = p.value

    def _take_facts(self, security: Security, ref: SecurityRef, import_id: int | None) -> None:
        """What a report says about a stored security: what nobody else is affected by is filled
        in (a currency the user picked, or tik assumed, yields to a stated one: the preview said
        so), the rest is kept as a claim for an admin. Only a stated currency is worth asking
        about: an assumed one leaves the question of an unknown currency as it is."""
        says_bond = self._says_bond(security, ref)
        bond = self._becomes_bond(security, ref) and self._may_change(security)
        agrees = (  # what another source said is now a report's: the kind rule leaves it alone
            ref.kind is SecurityKind.BOND
            and security.kind is SecurityKind.BOND
            and not self._currency_waits(security, self._proposals(security, ref))
            and (security.kind_source is not KindSource.MANUAL or self._may_change(security))
        )
        for p in self._proposals(security, ref):
            if self._waits(security, p):
                if import_id and (p.field is not ClaimField.CURRENCY or ref.currency_stated):
                    claims.record(
                        self.session, security.id, p.field, p.value, import_id, ref.price_unit
                    )
            elif p.field is ClaimField.ISIN:
                self._claim_isin(security, p)
            elif p.field is ClaimField.SYMBOL:
                security.symbol = p.value
            elif not self._conflicts(security, p):  # the preview refuses a conflict
                security.currency = p.value
                security.currency_source = CurrencySource.REPORT if ref.currency_stated else None
                if ref.currency_stated:  # the two go together (agorot, dollars)
                    security.price_unit = ref.price_unit
        if (
            ref.currency_stated
            and security.currency == ref.currency
            and security.currency_source is not CurrencySource.REPORT
            and security.price_unit is not PriceUnit.CRYPTO
            and (self._may_change(security) or self._only_assumed(security))
        ):  # the same currency, now stated by a report: it can't be picked by hand any more
            security.currency_source = CurrencySource.REPORT
        if bond or agrees:
            security.kind, security.kind_source = SecurityKind.BOND, KindSource.REPORT
        elif says_bond and import_id:
            # Also while the currency waits: accepting that one settles both (#61).
            claims.record(
                self.session, security.id, ClaimField.KIND, SecurityKind.BOND.value, import_id
            )
        if import_id:
            self._record_agreed(security, ref, import_id)

    def _record_agreed(self, security: Security, ref: SecurityRef, import_id: int) -> None:
        """What the report says and tik has by now, where it was a question once: the import says
        it as much as one that waits, so taking the answer back asks again (#167). A currency
        stated with a kind that was a question is kept even where it never was one itself: once
        another currency is accepted, the kind isn't a question (#257)."""
        said = self._said_by(ref)
        agreed = {f: v for f, v in said.items() if v == claims.stored_value(security, f)}
        key = (import_id, security.id, frozenset(said.items()), frozenset(agreed.items()))
        if key in self._agreed:
            return
        self._agreed.add(key)
        for claim in claims.about(self.session, security.id, agreed):
            claims.record(
                self.session, security.id, claim.field, claim.value, import_id, ref.price_unit
            )
        kind, currency = said.get(ClaimField.KIND), said.get(ClaimField.CURRENCY)
        if kind and currency and security.price_unit is not PriceUnit.CRYPTO:
            asked = claims.find(self.session, security.id, ClaimField.KIND, kind)
            if asked is not None and claims.says(self.session, asked, import_id):
                claims.record(
                    self.session, security.id, ClaimField.CURRENCY, currency, import_id,
                    ref.price_unit,
                )  # fmt: skip
