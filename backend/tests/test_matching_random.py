"""Random sequences of imports, answers and rebuilds, checked against the rules that matching a
report's rows to securities keeps (#213; docs/plan/13, "Reports and shared securities").

Every report is about one fund, under the names that the importers write today, so clashes are far
more common than in real use. Each seed is one sequence: CI runs the first 200. Before merging a
change to the matching, run thousands by hand (one to two minutes per 1,000 on 8 workers):

    TIK_MATCHING_SEQUENCES=3000 uv run pytest -q -n auto tests/test_matching_random.py

A failing sequence is printed as steps that can be pasted into an ordinary test:
`assert run(desk, [...]).broken == {}`. Take steps out while it still fails; a step doesn't depend
on the ones before it, apart from which question, answer or file `which` counts to."""

from __future__ import annotations

import os
import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import date
from decimal import Decimal as D
from typing import Literal, NamedTuple

import pytest
from sqlalchemy import delete, select

from tik.db.enums import (
    ClaimField,
    ClaimStatus,
    Institution,
    PriceUnit,
    ReportKind,
    SecurityKind,
    TransactionType,
)
from tik.db.models import (
    HoldingsSnapshot,
    Import,
    ImportSecurity,
    Portfolio,
    Security,
    SecurityClaim,
    Transaction,
)
from tik.importers.base import (
    ParsedHolding,
    ParsedTransaction,
    ParseResult,
    ReportFile,
    SecurityRef,
)
from tik.importers.manual import VERSION as MANUAL_VERSION
from tik.ingest import claims
from tik.ingest.merge_securities import MergeConflictError
from tik.ingest.rebuild import RebuildFailed, rebuild
from tik.ingest.staging import FOR_ALL_NOTES, AlreadyImportedError, ImportError_, ReplacedError
from tik.ingest.stored_matches import Listing, listing_of, name_of
from tik.ingest.stored_matches import Name as StoredName
from tik.marketdata.kinds import DERIVED_KINDS

from .test_claims import BY_ISIN, BY_NUMBER, ISIN, Desk, desk

__all__ = ["desk"]  # the fixture

IN_CI = 200
SEQUENCES = int(os.environ.get("TIK_MATCHING_SEQUENCES", IN_CI))
STEPS = 14
DAYS = [date(2025, 6, 30), date(2025, 7, 31), date(2025, 8, 31)]

RULES = {
    1: "a rebuild changes nothing that its files don't say differently now",
    2: "a saved report never stops a rebuild",
    3: "an answer can be taken back, except a merge",
    4: "only a merge moves saved rows, or a dividend's currency that gets a listing of its own",
    5: "a name goes where the portfolio's last report with it went, also in the same file again",
    6: "two rows of one holdings report are never one security",
    7: "the preview says what saving does",
    8: "one portfolio never changes what another sees without an admin",
    # (not a rule of the matching: the plan's "Kind")
    9: "a waiting kind is a question where a row that says it doesn't state another currency",
}

# Sequences that break a rule today: which rules, and the issue that fixes it. One that breaks other
# rules, or none, fails, so fixing a sequence takes it off this list. Add none: a change to the
# matching that breaks another sequence isn't done. A change to what `sequence` draws makes
# every seed another sequence: then work the list out again on the code as it was.
KNOWN: dict[int, tuple[set[int], str]] = {}

Source = Literal["bank", "broker", "manual"]
What = Literal["transactions", "holdings", "both"]


class Printed:
    """Prints as the code that makes it, without what is left at its default."""

    def __repr__(self) -> str:
        assert is_dataclass(self)
        given = [(f, getattr(self, f.name)) for f in fields(self)]
        said = ", ".join(f"{f.name}={value!r}" for f, value in given if value != f.default)
        return f"{type(self).__name__}({said})"


@dataclass(frozen=True, repr=False)
class Name(Printed):
    """How a report names the fund. The source says the rest (`ref`)."""

    currency: str | None
    symbol: str | None = None
    isin: bool = False
    dividend: bool = False  # its transaction is a dividend, which only assumes the currency
    bond: bool = False  # its holdings row is under the bonds


@dataclass(frozen=True, repr=False)
class Load(Printed):
    owner: Literal["first", "second"]
    source: Source
    what: What
    names: tuple[Name, ...]
    day: int = 0
    admin: bool = False


@dataclass(frozen=True, repr=False)
class Answer(Printed):
    """An admin's answer to an open question."""

    accept: bool
    which: int = 0


@dataclass(frozen=True, repr=False)
class Undo(Printed):
    which: int = 0


@dataclass(frozen=True, repr=False)
class Again(Printed):
    """Upload a saved file again."""

    which: int = 0


@dataclass(frozen=True, repr=False)
class Fix(Printed):
    """A parser fix: a saved file gives its first row another name from now on."""

    which: int
    currency: str
    symbol: str


Step = Load | Answer | Undo | Again | Fix


def sequence(seed: int) -> list[Step]:
    r = random.Random(seed)
    if seed % 2:  # every second one is mostly about reports by ISIN, where most rules meet
        start = _dividend_steps(r) if seed % 8 == 3 else []
        return start + [_clashing_step(r, first=i < 3) for i in range(len(start), STEPS)]
    return [_step(r, first=i < 4) for i in range(STEPS)]


def _dividend_steps(r: random.Random) -> list[Step]:
    """A dividend that only assumes the fund's currency, before a report states another one and the
    dividend's portfolio holds both: what makes it move."""
    theirs, currency = r.choice([("ILS", "USD"), ("USD", "ILS")])
    dividend = Name(currency, r.choice(["FND", None]), True, dividend=True)
    held = (Name(theirs, "FND", True), Name(currency, r.choice(["FND", "FNDX"]), True))
    start: list[Step] = [
        Load("first", "bank", "holdings", (Name(None, isin=True),), r.randrange(len(DAYS))),
        Load("second", "broker", "transactions", (dividend,), r.randrange(len(DAYS))),
        Load("first", "broker", "holdings", (Name(theirs, "FND", True),), 1, r.random() < 0.8),
    ]
    both = Load("second", "broker", "holdings", held, r.randrange(len(DAYS)), r.random() < 0.2)
    between = [_clashing_step(r, first=False) for _ in range(r.randrange(3))]
    return [*start, *between, both]


def _clashing_step(r: random.Random, first: bool) -> Step:
    """More of what decides where a report by ISIN goes: brokers' reports in both currencies with
    dividends, a security whose currency isn't known, and answers about it."""
    kind, which = r.random(), r.randrange(12)
    if first or kind < 0.6:
        owner: Literal["first", "second"] = r.choice(["first", "second"])
        admin = r.random() < 0.15
        if r.random() < 0.2:
            named = Name(r.choice([None, None, "ILS", "USD"]), isin=True)
            return Load(owner, "bank", "holdings", (named,), r.randrange(len(DAYS)), admin)
        if r.random() < 0.15:
            named = _name(r, "manual", "transactions")
            return Load(owner, "manual", "transactions", (named,), r.randrange(len(DAYS)), admin)
        what: What = r.choice(["transactions", "holdings", "holdings", "both"])
        names = tuple(
            Name(
                r.choice(["ILS", "USD"]),
                r.choice(["FND", "FND", "FND", "FNDX", None]),
                True,
                what != "holdings" and r.random() < 0.4,
            )
            for _ in range(r.choice([1, 1, 2]))
        )
        return Load(owner, "broker", what, names, r.randrange(len(DAYS)), admin)
    if kind < 0.8:
        return Answer(accept=r.random() < 0.8, which=which)
    if kind < 0.93:
        return Undo(which)
    if kind < 0.97:
        return Again(which)
    return Fix(which, r.choice(["ILS", "USD"]), r.choice(["FND", "FNDX"]))


def _step(r: random.Random, first: bool) -> Step:
    kind, which = r.random(), r.randrange(12)
    if first or kind < 0.5:
        source: Source = r.choice(["bank", "bank", "broker", "broker", "manual"])
        what: What = "transactions"
        if source != "manual" and r.random() < 0.6:
            what = "both" if source == "broker" and r.random() < 0.3 else "holdings"
        return Load(
            owner=r.choice(["first", "second"]),
            source=source,
            what=what,
            names=tuple(_name(r, source, what) for _ in range(r.choice([1, 1, 2]))),
            day=r.randrange(len(DAYS)),
            admin=r.random() < 0.2,
        )
    if kind < 0.78:
        return Answer(accept=r.random() < 0.75, which=which)
    if kind < 0.9:
        return Undo(which)
    if kind < 0.95:
        return Again(which)
    return Fix(which, r.choice(["ILS", "USD"]), r.choice(["FND", "FNDX"]))


def _name(r: random.Random, source: Source, what: What) -> Name:
    currency, symbol = r.choice(["ILS", "USD"]), r.choice(["FND", "FND", "FNDX"])
    dividend = what != "holdings" and r.random() < 0.25
    if source == "manual":
        return Name(currency, symbol, dividend=dividend)
    if source == "broker":
        return Name(currency, r.choice([symbol, symbol, symbol, None]), True, dividend)
    if what == "holdings" and r.random() < 0.3:  # a holdings report that doesn't say the currency
        return Name(None)
    isin = what == "holdings" and r.random() < 0.5
    bond = what == "holdings" and r.random() < 0.3  # (only a bank's holdings say a kind)
    return Name(currency, r.choice([symbol, None]), isin, dividend, bond)


def ref(source: Source, name: Name) -> SecurityRef:
    if source == "bank":  # by the TASE number
        unit = PriceUnit.AGOROT if name.currency == "ILS" else PriceUnit.MAJOR
        return replace(BY_NUMBER, isin=ISIN if name.isin else None, symbol=name.symbol,
                       currency=name.currency, currency_stated=name.currency is not None,
                       price_unit=unit, kind=SecurityKind.BOND if name.bond else None)  # fmt: skip
    if source == "broker":
        return replace(BY_ISIN, symbol=name.symbol, currency=name.currency,
                       currency_stated=not name.dividend)  # fmt: skip
    return replace(BY_ISIN, key=name.symbol or "", isin=None, currency=name.currency,
                   currency_stated=False)  # fmt: skip


INSTITUTION = {
    "bank": Institution.OTSAR,
    "broker": Institution.IBKR,
    "manual": Institution.OTSAR,
}


@dataclass
class File:
    """A saved file: what it says now, and the imports made of it."""

    load: Load
    data: bytes
    imports: list[int] = field(default_factory=list)
    fixed: bool = False  # since it was last saved

    def read(self) -> ParseResult:
        load, day = self.load, DAYS[self.load.day]
        result = ParseResult(
            INSTITUTION[load.source],
            ReportKind.TRANSACTIONS,
            MANUAL_VERSION if load.source == "manual" else f"{load.source}-1",
            load.source,
        )
        named = [(name, ref(load.source, name)) for name in load.names]
        if load.what != "transactions":
            result.as_of = day
            result.holdings = [
                ParsedHolding(i, r, D(10 + i), {}, price=D(100))
                for i, (name, r) in enumerate(named)
                if not name.dividend
            ]
        if load.what == "holdings":
            result.report_kind = ReportKind.HOLDINGS
            return result
        result.period_from, result.period_to = date(day.year, 1, 1), day
        result.transactions = [
            ParsedTransaction(i, day, "dividend", r.currency or "ILS", D(50), {}, security=r,
                              type=TransactionType.DIVIDEND)
            if name.dividend else
            ParsedTransaction(i, day, "buy", r.currency or "ILS", D(-1000), {}, security=r,
                              quantity=D(10), price=D(100), price_unit=r.price_unit,
                              type=TransactionType.BUY)
            for i, (name, r) in enumerate(named)
        ]  # fmt: skip
        return result


class On(NamedTuple):
    """Where a saved row is."""

    import_id: int
    security: int


Facts = dict[int, tuple[object, ...]]
Questions = set[tuple[int, str, str]]


@dataclass
class State:
    rows: dict[tuple[object, ...], On]
    facts: Facts
    questions: Questions
    owners: dict[int, str]  # of the imports

    def held_by(self, owner: str) -> set[int]:
        return {on.security for on in self.rows.values() if self.owners[on.import_id] == owner}


Matches = set[tuple[int, StoredName, int]]  # an import, a name in its file, and the security


class Run:
    """One sequence: what it did, and the rules it broke, each with the first case."""

    def __init__(self, desk: Desk) -> None:
        self.desk, self.session = desk, desk.session
        self.files: list[File] = []
        self.log: list[str] = []
        self.broken: dict[int, str] = {}
        self.dividends: set[tuple[object, ...]] = set()
        self.moves: dict[int, int] = {}  # what the last preview said moves: from where, how many
        self.unrecorded = ""  # the first case of stored matches that aren't what the rows say

    def break_rule(self, rule: int, how: str) -> None:
        self.broken.setdefault(rule, how)

    def state(self) -> State:
        s = self.session
        s.expire_all()
        rows: dict[tuple[object, ...], On] = {}
        for t in s.scalars(select(Transaction)):
            assert t.security_id is not None
            if t.type is TransactionType.DIVIDEND:
                self.dividends.add(("trade", t.account_id, t.fingerprint))
            rows["trade", t.account_id, t.fingerprint] = On(t.import_id, t.security_id)
        for h in s.scalars(select(HoldingsSnapshot)):  # (a file's rows differ in quantity)
            rows["holding", h.account_id, h.as_of, h.quantity] = On(h.import_id, h.security_id)
        return State(
            rows,
            {
                x.id: (x.isin, x.symbol, x.currency, x.tase_number, x.price_unit, x.kind)
                for x in s.scalars(select(Security))
            },
            {(c.security_id, c.field.value, c.value) for c in claims.open_claims(s)},
            {i.id: s.get_one(Portfolio, i.portfolio_id).name for i in s.scalars(select(Import))},
        )

    # --- steps ----------------------------------------------------------------------------------

    def do(self, step: Step) -> None:
        before, broken, self.moves = self.state(), set(self.broken), {}
        match step:
            case Load():
                said = self.load(step, before)
            case Answer():
                said = self.answer(step, before)
            case Undo():
                said = self.undo(step)
            case Again():
                said = self.again(step, before)
            case Fix():
                said = self.fix(step)
        after = self.state()
        self.check_moves(before, after)
        self.check_matches()
        self.check_kinds(after)
        new = [f"rule {n}" for n in self.broken if n not in broken]
        self.log.append(f"{step!r},  # {said}" + (f" (breaks {', '.join(new)})" if new else ""))

    def load(self, step: Load, before: State) -> str:
        file = File(step, f"report {next(self.desk.numbers)}".encode())
        self.desk.reports[file.data] = file.read
        said = self.save(file, before)
        if file.imports:
            self.files.append(file)
        return said

    def save(self, file: File, before: State) -> str:
        load, session = file.load, self.session
        portfolio = self.desk.first if load.owner == "first" else self.desk.second
        service = self.desk.service(portfolio, load.admin)
        blockers: list[str] = []
        used = self.used(load.owner)
        try:
            imp = service.stage(ReportFile("r.xlsx", file.data))
            if imp.account_id is None:
                service.create_account(imp.id, load.source)
            shown = service.preview(imp.id)
            blockers = shown.blockers
            saved = service.commit(imp.id)
            session.commit()
        except (AlreadyImportedError, ReplacedError) as e:
            session.rollback()
            return f"refused: {type(e).__name__}"
        except ImportError_ as e:
            session.rollback()
            if not blockers:
                self.break_rule(7, f"refused only when saved: {e}")
            return f"refused: {e}"
        file.imports.append(imp.id)
        file.fixed = False
        after = self.state()
        rows = len(file.read().holdings)
        on = [
            o.security for k, o in after.rows.items() if k[0] == "holding" and o.import_id == imp.id
        ]
        if len(set(on)) != rows:
            self.break_rule(6, f"{rows} rows on securities {on}")
        said = [w.code for w in shown.warnings]
        if said != [w.code for w in saved.warnings]:
            self.break_rule(7, f"{said}, then {[w.code for w in saved.warnings]}")
        self.moves = {
            w.params["security_id"]: w.params["rows"]
            for w in shown.warnings
            if w.code == "dividends_move"
        }
        other = "Second" if load.owner == "first" else "First"
        for i in sorted(before.held_by(other)):
            if before.facts[i] != after.facts.get(i):
                change = f"security {i}: {before.facts[i]} -> {after.facts.get(i)}"
                if not load.admin:
                    self.break_rule(8, change)
                elif not FOR_ALL_NOTES & set(said):
                    self.break_rule(7, f"{change}, with only {said}")
        self.check_names(used, self.used(load.owner, imp.id), set(on), after)
        return f"saved as import {imp.id}"

    def used(self, owner: str, import_id: int | None = None) -> dict[object, int]:
        """The security of each name in the portfolio's latest report that has it (or in one)."""
        found: dict[object, int] = {}
        portfolio = self.desk.first if owner == "first" else self.desk.second
        for row in self.session.scalars(
            select(ImportSecurity)
            .join(Import, Import.id == ImportSecurity.import_id)
            .where(Import.portfolio_id == portfolio.id)
            .order_by(ImportSecurity.import_id.desc())
        ):
            if import_id in (None, row.import_id):
                name = row.key if row.key.isdigit() else listing_of(row)
                found.setdefault(name, row.security_id)
        return found

    def check_names(
        self, used: dict[object, int], now: dict[object, int], held: set[int], after: State
    ) -> None:
        """Unless its security was merged into another, or has another row of the same holdings
        report, or only dividends had it there: those go along from another currency's security,
        and the preview says so."""
        for name, on in now.items():
            was = used.get(name, on)
            if was == on or was not in after.facts or was in self.moves:
                continue
            dividends, left = self.only_dividends(name, was)
            assert isinstance(name, Listing)  # (a TASE number has one security)
            behind = left and after.facts[was][2] != name.currency
            if behind if dividends else was not in held:
                self.break_rule(5, f"{name}: security {was} -> {on}")

    def only_dividends(self, name: object, on: int) -> tuple[bool, bool]:
        """Whether the earlier files that have the name there, under any symbol, only assumed its
        currency, and whether any of their rows of it is left there: those go along with it."""

        def same(other: Listing) -> bool:
            return other == name or (isinstance(name, Listing) and other.same_but_symbol(name))

        there = select(ImportSecurity).where(ImportSecurity.security_id == on)
        imports = {row.import_id for row in self.session.scalars(there) if same(listing_of(row))}
        said = [
            (i, nth, n)
            for f in self.files
            for i in imports & set(f.imports)
            for nth, n in enumerate(f.load.names)
            if same(listing_of(ref(f.load.source, n)))
        ]
        left = {
            (t.import_id, t.file_row_index)
            for t in self.session.scalars(select(Transaction).where(Transaction.security_id == on))
        }
        return (
            all(n.dividend for *_, n in said),
            any((i, nth) in left for i, nth, _ in said),
        )

    def answer(self, step: Answer, before: State) -> str:
        session = self.session
        asked = claims.open_claims(session)
        if not asked:
            return "no question"
        claim_id = asked[step.which % len(asked)].id

        def answer() -> SecurityClaim:
            claim = session.get_one(SecurityClaim, claim_id)
            security = session.get_one(Security, claim.security_id)
            other = claims.merges_with(session, security, claim)
            shown = (session, claim.id, claims.stored_value(security, claim.field),
                     other.id if other else None)  # fmt: skip
            if step.accept:
                also = claims.settles_kind(session, claim)
                claims.accept(*shown, also.value if also else None,
                              merges_as=claims.merged_kind(security, other))  # fmt: skip
            else:
                claims.keep(*shown)
            return session.get_one(SecurityClaim, claim_id)

        try:
            claim = answer()
        except MergeConflictError:
            session.rollback()
            return "refused: an account holds both on one day"
        said = f"{claim.field.value} {claim.value} of security {claim.security_id}"
        if claim.final:
            session.commit()
            return f"{said}, a merge"
        # Taken back at once, it leaves what there was. Then it is given again.
        claims.undo(session, claim_id)
        back = self.state()
        if (back.facts, back.questions) != (before.facts, before.questions):
            self.break_rule(3, f"{said}: {_difference(before, back)}")
        session.rollback()
        answer()
        session.commit()
        return said

    def undo(self, step: Undo) -> str:
        answered = sorted(claims.answered(self.session), key=lambda c: c.id)
        if not answered:
            return "no answer"
        claim = answered[step.which % len(answered)]
        said = f"{claim.field.value} {claim.value} of security {claim.security_id}"
        claims.undo(self.session, claim.id)
        self.session.commit()
        if claim.status is not ClaimStatus.PENDING:
            self.break_rule(3, f"{said} is still answered")
        return said

    def again(self, step: Again, before: State) -> str:
        if not self.files:
            return "no file"
        file = self.files[step.which % len(self.files)]
        fixed = file.fixed
        said = self.save(file, before)
        if not fixed:
            after = self.state()
            moved = [
                f"{key}: security {on.security} -> {after.rows[key].security}"
                for key, on in before.rows.items()
                if key in after.rows
                and after.rows[key].security != on.security
                # (another file's holdings of the day are replaced by this one's)
                and (key[0] != "holding" or on.import_id in file.imports)
            ]
            if moved:
                self.break_rule(5, "; ".join(moved))
        return f"file of import {file.imports[0]}: {said}"

    def fix(self, step: Fix) -> str:
        # Not one that makes two rows of a holdings report one listing (a bank's number always is).
        files = [
            f
            for f in self.files
            if f.load.what == "transactions"
            or len(f.load.names) == 1
            or (
                f.load.source == "broker"
                and (f.load.names[1].currency, f.load.names[1].symbol)
                != (step.currency, step.symbol)
            )
        ]
        if not files:
            return "no file"
        file = files[step.which % len(files)]
        old = file.load.names[0]
        new = replace(old, currency=step.currency, symbol=step.symbol)
        if new != old:
            file.load = replace(file.load, names=(new, *file.load.names[1:]))
            file.fixed = True
        return f"file of import {file.imports[0]}: was {old}"

    def rebuild(self) -> None:
        self.check_filled()
        for nth in ("first", "second"):
            before = self.state()
            changed = (
                {i for f in self.files if f.fixed for i in f.imports} if nth == "first" else set()
            )
            try:
                rebuild(self.session, self.desk.settings)
            except RebuildFailed as e:
                self.session.rollback()
                self.break_rule(2, f"the {nth} rebuild: {e}")
                return
            after = self.state()
            if nth == "first":
                for file in self.files:
                    file.fixed = False  # read again: what is stored is what it says now
            self.check_matches()
            self.check_kinds(after)
            self.check_filled()
            if not changed:
                if before != after:
                    self.break_rule(1, f"the {nth} rebuild: {_difference(before, after)}")
                continue
            # A file reads differently: the others' rows stay, and no new security is left empty.
            others = {k: on for k, on in before.rows.items() if on.import_id not in changed}
            used = {on.security for on in after.rows.values()}
            if any(after.rows.get(k) != on for k, on in others.items()) or (
                after.facts.keys() - before.facts.keys() - used
            ):
                self.break_rule(1, f"the {nth} rebuild: {_difference(before, after)}")

    def check_moves(self, before: State, after: State) -> None:
        moved: Counter[int] = Counter()
        for key, on in before.rows.items():
            now = after.rows.get(key)
            # (a merge removes the security)
            if now is None or now.security == on.security or on.security not in after.facts:
                continue
            if on.security in self.moves and key in self.dividends:
                moved[on.security] += 1
            elif now.import_id == on.import_id:
                self.break_rule(4, f"{key}: security {on.security} -> {now.security}")
        if moved != self.moves:
            self.break_rule(7, f"rows said to move {self.moves}, moved {dict(moved)}")

    def check_kinds(self, state: State) -> None:
        """By what was said when the files were saved, of the imports that still have rows."""
        said: dict[tuple[int, int], set[StoredName]] = {}
        live = set(state.rows.values())
        for import_id, name, security_id in self.matches():
            if On(import_id, security_id) in live:
                said.setdefault((import_id, security_id), set()).add(name)
        may, must = set(), set()  # be asked about: the imports' bonds, and those with only bonds
        for (import_id, security_id), names in said.items():
            stored = self.session.get_one(Security, security_id).currency
            fits = {n.kind is SecurityKind.BOND and n.currency in (stored, None) for n in names}
            if True in fits:
                may.add(security_id)
            if fits == {True}:
                must.add((import_id, security_id))
        asked = {i for i, what, _ in state.questions if what == "kind"}
        if wrong := asked - may:
            self.break_rule(9, f"asked about securities {sorted(wrong)}")
        for claim in self.session.scalars(
            select(SecurityClaim).where(
                SecurityClaim.field == ClaimField.KIND, SecurityClaim.status == ClaimStatus.PENDING
            )
        ):
            kind = self.session.get_one(Security, claim.security_id).kind
            if kind in DERIVED_KINDS and claim.security_id not in asked:
                for import_id, security_id in must:
                    if security_id == claim.security_id and claims.says(
                        self.session, claim, import_id
                    ):
                        self.break_rule(
                            9, f"import {import_id}: security {security_id} isn't asked"
                        )

    def matches(self) -> Matches:
        rows = self.session.scalars(select(ImportSecurity)).all()
        found = {(row.import_id, name_of(row), row.security_id) for row in rows}
        if len({(i, name) for i, name, _ in found}) != len(rows):
            self.unrecorded = self.unrecorded or "a name is stored twice"
        return found

    def said(self) -> Matches:
        """What the saved rows of each file that still reads the same say."""
        s, found = self.session, set()
        rows = [
            *((t.import_id, t.file_row_index, t.security_id)
              for t in s.scalars(select(Transaction))),
            # (a file's holdings differ in quantity: `File.read`)
            *((h.import_id, int(h.quantity) - 10, h.security_id)
              for h in s.scalars(select(HoldingsSnapshot))),
        ]  # fmt: skip
        unfixed = {i: f.load for f in self.files if not f.fixed for i in f.imports}
        for import_id, nth, security_id in rows:
            if import_id in unfixed:
                load = unfixed[import_id]
                assert nth is not None and security_id is not None
                found.add((import_id, name_of(ref(load.source, load.names[nth])), security_id))
        return found

    def unfixed(self, matches: Matches) -> Matches:
        fixed = {i for f in self.files if f.fixed for i in f.imports}
        return {m for m in matches if m[0] not in fixed}

    def check_matches(self) -> None:
        """What is stored is what the saved rows say. A name without rows (a later file replaced
        them) keeps what it had."""
        said, stored = self.said(), self.unfixed(self.matches())
        names = {m[:2] for m in said}
        if wrong := said ^ {m for m in stored if m[:2] in names}:
            self.unrecorded = self.unrecorded or f"not as the rows say: {sorted(wrong, key=str)}"

    def check_filled(self) -> None:
        """Worked out again from the rows, the stored matches are the same, and no row moves."""
        before, stored, said = self.state(), self.matches(), self.said()

        def fill() -> Matches:
            for portfolio in (self.desk.first, self.desk.second):
                self.desk.service(portfolio).fill_matches()
            if self.state() != before:
                self.unrecorded = self.unrecorded or "working them out moved rows"
            return self.matches()

        if (again := fill()) != stored:
            self.unrecorded = self.unrecorded or f"filled in: {sorted(again ^ stored, key=str)}"
        self.session.execute(delete(ImportSecurity))
        again = self.unfixed(fill())
        now = {s.id: s for s in self.session.scalars(select(Security))}
        # (one in another currency or unit than its security's may read differently since)
        lacking = {
            (i, name, on)
            for i, name, on in said - again
            if (name.key.isdigit() and name.currency in (None, now[on].currency))
            or (name.currency, name.price_unit) == (now[on].currency, now[on].price_unit)
        }
        if wrong := (again - said) | lacking:
            self.unrecorded = self.unrecorded or f"worked out: {sorted(wrong, key=str)}"
        self.session.rollback()

    def __str__(self) -> str:
        steps = "\n".join(f"    {line}" for line in self.log)
        rules = "\n".join(f"Rule {n}, {RULES[n]}:\n  {how}" for n, how in self.broken.items())
        if self.unrecorded:
            rules = "\n".join(filter(None, [rules, f"Stored matches: {self.unrecorded}"]))
        return f"[\n{steps}\n]\n{rules or 'No rule is broken.'}"


def _difference(before: State, after: State) -> str:
    said = []
    for what in ("rows", "facts", "questions"):
        b, a = getattr(before, what), getattr(after, what)
        b, a = (set(x.items()) if isinstance(x, dict) else x for x in (b, a))
        if a != b:
            said.append(f"{what}: {sorted(b - a, key=str)} -> {sorted(a - b, key=str)}")
    return "; ".join(said)


def run(desk: Desk, steps: Sequence[Step]) -> Run:
    """Do the steps, then rebuild twice."""
    done = Run(desk)
    for step in steps:
        done.do(step)
    done.rebuild()
    return done


@pytest.mark.parametrize("seed", range(SEQUENCES))
def test_a_random_sequence_keeps_the_rules(desk: Desk, seed: int) -> None:
    done = run(desk, sequence(seed))
    known, issue = KNOWN.get(seed, (set(), ""))
    if set(done.broken) != known or done.unrecorded:
        expected = f"Known to break {sorted(known)} ({issue}).\n" if known else ""
        pytest.fail(f"sequence {seed}:\n{expected}{done}", pytrace=False)


def test_matches_by_a_symbol_taken_back_are_worked_out_again(desk: Desk) -> None:
    """A manual file was saved on a listing by the symbol an admin had accepted for it, and the
    answer was taken back since (seed 2208 in short)."""
    done = run(desk, [
        Load("first", "bank", "holdings", (Name("ILS", "FNDX", isin=True),), day=1),
        Load("first", "broker", "both",
             (Name("USD", "FNDX", isin=True), Name("ILS", isin=True, dividend=True))),
        Load("first", "broker", "holdings", (Name("USD", "FND", isin=True),)),
        Load("second", "broker", "holdings",
             (Name("ILS", isin=True), Name("USD", isin=True)), day=1),
        Load("first", "broker", "holdings", (Name("ILS", "FND", isin=True),), day=1),
        Answer(accept=True, which=1),
        Load("first", "manual", "transactions", (Name("ILS", "FND"),), day=2),
        Undo(which=3),
    ])  # fmt: skip
    assert not done.broken and not done.unrecorded, str(done)


def test_a_sequence_prints_as_steps_to_paste(desk: Desk) -> None:
    steps = [
        Load("first", "bank", "holdings", (Name("ILS", isin=True), Name("USD")), day=2),
        Load("second", "broker", "both", (Name("USD", "FND", isin=True, dividend=True),)),
        Answer(accept=False, which=3),
        Undo(),
        Again(1),
        Fix(0, "USD", "FNDX"),
    ]
    done = Run(desk)
    for step in steps:
        done.do(step)
    done.break_rule(2, "the first rebuild: why")
    printed, rules = str(done).split("\n]\n")
    assert eval(printed + "\n]") == steps
    assert rules == "Rule 2, a saved report never stops a rebuild:\n  the first rebuild: why"
