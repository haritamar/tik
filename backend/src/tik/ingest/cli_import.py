"""`tik import FILES --portfolio NAME`: the import flow in the terminal, with approval before
writing.
Prompts go through `ask` so tests can script the answers. tik asks only what it can't know: a
file's account is found by its number or its rows, or created; a holdings date defaults to the
file's own date. With `assume_yes`, every confident or suggested default is accepted; anything
that needs a real decision (a file that could belong to several accounts, a new Spark account's
kind, an unknown action) stops that file instead of guessing.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from sqlalchemy.orm import Session

from tik.access import create_portfolio, find_portfolio, local_user
from tik.config import Settings
from tik.db import lock
from tik.db.base import ValueTooLong
from tik.db.enums import AccountKind, Institution, ReportKind, TransactionType
from tik.db.migrate import migrate
from tik.db.models import Account, Import, Portfolio
from tik.db.session import open_database
from tik.importers.base import ParseError, ReportFile, dmy_date
from tik.importers.detect import UnrecognizedFormatError
from tik.importers.kraken import LOCAL_TZ
from tik.ingest import added_answers
from tik.ingest.added_answers import Answer
from tik.ingest.added_checks import Alike, BatchCheck
from tik.ingest.assign import (
    CONFIRM_REASONS,
    MATCH_REASONS,
    Decision,
    decide,
    default_name,
    drop_created_account,
    may_create,
    needs_kind,
)
from tik.ingest.fetch import auto_saves, save_if_ready
from tik.ingest.runs import not_ready
from tik.ingest.staging import (
    AlreadyImportedError,
    ImportError_,
    ImportService,
    PeriodBasis,
    Preview,
)
from tik.reconcile.followups import account_label, ask_followups

Ask = Callable[[str], str]
Out = Callable[[str], None]
SHOWN_ROWS = 15


class Stop(Exception):
    """This file can't continue without a decision; it's discarded."""


@dataclass
class Options:
    portfolio: str
    assume_yes: bool = False
    account_id: int | None = None
    period: tuple[date, date] | None = None
    as_of: date | None = None
    fetched: str | None = None  # the API source of a report tik fetched


def run(paths: Sequence[Path], options: Options, settings: Settings, ask: Ask, out: Out) -> int:
    """Import each file; return the number of files committed."""
    held = lock.held_elsewhere(settings.lock_path)
    if held is not None:
        raise SystemExit(
            f"the data directory is in use on {held.hostname}; can't import "
            f"(if it isn't, delete {settings.lock_path})"
        )
    migrate(settings)  # before opening: migrate takes and releases the lock itself
    db = open_database(settings)
    if db.read_only:  # pragma: no cover - another machine took the lock in between
        db.close()
        raise SystemExit("the data directory is locked by another machine; can't import")
    committed = 0
    try:
        with db.sessions() as session:
            portfolio = _portfolio(session, options, ask, out)
            session.commit()
            for path in paths:
                out(f"\n== {path.name}")
                service = ImportService(session, settings, portfolio.id, admin=True)
                try:
                    if _one(service, ReportFile.from_path(path), options, ask, out):
                        committed += 1
                    session.commit()
                except Stop as e:
                    session.commit()  # keeps the import's DISCARDED status
                    out(f"skipped: {e}")
                except AlreadyImportedError as e:
                    session.rollback()
                    out(str(e))
                except (ImportError_, ParseError, UnrecognizedFormatError, ValueTooLong) as e:
                    session.rollback()
                    out(f"skipped: {e}")
                except Exception as e:  # one bad file must not stop the rest of the run
                    session.rollback()
                    out(f"skipped: unexpected {type(e).__name__}: {e}")
            if committed:
                ask_followups(session, settings, portfolio.id, ask, out, options.assume_yes)
    finally:
        db.close()
    out(f"\n{committed} of {len(paths)} file(s) imported")
    return committed


def _portfolio(session: Session, options: Options, ask: Ask, out: Out) -> Portfolio:
    user = local_user(session)  # the CLI acts as the local user
    portfolio = find_portfolio(session, user, options.portfolio)
    if portfolio is None:
        if options.assume_yes:  # a typo must not create a portfolio
            raise SystemExit(
                f"portfolio {options.portfolio!r} doesn't exist; run without --yes to create it"
            )
        if not _yes(ask(f"Portfolio {options.portfolio!r} doesn't exist. Create it? [y/N] ")):
            raise SystemExit("no portfolio; nothing imported")
        portfolio = create_portfolio(session, user, Portfolio(name=options.portfolio))
        out(f"created portfolio {portfolio.name!r}")
    return portfolio


def _yes(answer: str) -> bool:
    return answer.strip().lower() in ("y", "yes")


def _discard(service: ImportService, imp: Import) -> None:
    service.discard(imp.id)
    drop_created_account(service.session, imp)
    service.session.flush()


def _one(service: ImportService, file: ReportFile, options: Options, ask: Ask, out: Out) -> bool:
    imp = service.stage(file, options.fetched)
    preview = service.preview(imp.id)
    out(f"{preview.institution.value} {preview.report_kind.value}")
    try:
        if preview.unknown_actions:
            _map_actions(service, imp.id, preview, options, ask, out)
        if preview.account_id is None or options.account_id is not None:
            _assign_account(service, imp.id, service.preview(imp.id), options, ask, out)
        _set_dates(service, imp.id, service.preview(imp.id), options, ask, out, file)
        _ask_alike(service, imp, options, ask, out)
        preview = service.preview(imp.id)
        if preview.blockers:
            raise Stop("; ".join(preview.blockers))
        _show(preview, out)
        committed = None
        if auto_saves(service.session, imp) and not_ready(imp, preview) is None:
            service.session.commit()
            committed = _saving(service, imp, lambda: save_if_ready(service, imp.id))
            if committed is None:  # pragma: no cover - the app changed something just now
                service.session.rollback()
            else:
                out("only adds to what was there: saved automatically")
        if committed is None:
            committed = _approved(service, imp, preview, options, ask)
        out("committed")
        if committed.redated:
            out(
                f"{committed.redated} transfer date(s) re-dated: estimates replaced by a "
                "matching movement in another account, or put back (see `tik report`)"
            )
        return True
    except Stop:
        _discard(service, imp)
        raise


def _approved(
    service: ImportService, imp: Import, preview: Preview, options: Options, ask: Ask
) -> Preview:
    """Ask, then save."""
    if options.assume_yes and preview.diff is not None and preview.diff.warning:
        raise Stop("too many existing rows would be removed; review without --yes")
    if not (options.assume_yes or _yes(ask("Commit? [y/N] "))):
        raise Stop("not approved")
    # Persist the staged import first, so the pre-commit backup never waits on a large
    # pending write.
    service.session.commit()
    return _saving(service, imp, lambda: service.commit(imp.id))


def _saving[T](service: ImportService, imp: Import, save: Callable[[], T]) -> T:
    """Run the save; one that fails is rolled back and its file discarded."""
    try:
        return save()
    except Exception:
        service.session.rollback()  # nothing of the commit is written
        try:
            _discard(service, imp)
            service.session.commit()
        except Exception:  # pragma: no cover - don't let cleanup hide the real error
            service.session.rollback()
        raise


def _map_actions(
    service: ImportService, imp_id: int, preview: Preview, options: Options, ask: Ask, out: Out
) -> None:
    listed = ", ".join(f"'{a}'" + (f" / '{d}'" if d else "") for a, d in preview.unknown_actions)
    if options.assume_yes:
        raise Stop(f"unknown actions need a type: {listed}")
    types = [t for t in TransactionType if t is not TransactionType.UNKNOWN]
    out("Unknown actions. Types: " + ", ".join(t.value for t in types))
    mappings = []
    for action, description in preview.unknown_actions:
        label = f"'{action}'" + (f" ('{description}')" if description else "")
        answer = ask(f"Type for {label} (blank to stop): ").strip().upper()
        if not answer:
            raise Stop("an action was left unmapped")
        try:
            ttype = TransactionType(answer)
        except ValueError as e:
            raise Stop(f"unknown type {answer!r}") from e
        mappings.append((action, description, ttype))
    service.update(imp_id, mappings=mappings)


# Accounts created from a file are named after the institution; rename them later.
KIND_CHOICES = {
    "1": (AccountKind.GEMEL, "gemel (קופת גמל, also one managed as an IRA)"),
    "2": (AccountKind.GEMEL_LEHASHKAA, "gemel lehashkaa (קופת גמל להשקעה)"),
    "3": (AccountKind.HISHTALMUT, "hishtalmut (קרן השתלמות)"),
    "4": (AccountKind.BROKERAGE, "brokerage (taxable)"),
}


def _kind(institution: Institution, options: Options, ask: Ask) -> AccountKind | None:
    if not needs_kind(institution):
        return None
    if options.assume_yes:
        raise Stop("a new Spark account needs its kind; run without --yes")
    listed = " ".join(f"[{k}] {label}" for k, (_, label) in KIND_CHOICES.items())
    answer = ask(f"What kind of Spark account is this? {listed}: ").strip()
    if answer not in KIND_CHOICES:
        raise Stop("no account kind chosen")
    return KIND_CHOICES[answer][0]


def _new_account(
    service: ImportService,
    imp_id: int,
    preview: Preview,
    options: Options,
    ask: Ask,
    out: Out,
) -> None:
    kind = _kind(preview.institution, options, ask)
    name = default_name(preview.institution, kind, preview.account_name)
    account = service.create_account(imp_id, name, kind)
    out(f"new account: {account_label(service.session, account)} (rename it any time)")


def _assign_account(
    service: ImportService, imp_id: int, preview: Preview, options: Options, ask: Ask, out: Out
) -> None:
    """Ask only when tik can't know (`tik.ingest.assign`); the summary before `Commit?` names
    the account either way."""
    session = service.session
    if options.account_id is not None:
        service.update(imp_id, account_id=options.account_id)
        return
    plan = decide(service, imp_id, preview)
    if plan.decision is Decision.CREATE:
        _new_account(service, imp_id, preview, options, ask, out)
        return
    if plan.decision is Decision.ASSIGN:
        assert plan.match is not None
        matched = session.get(Account, plan.match.account_id)
        assert matched is not None
        service.update(imp_id, account_id=matched.id)
        out(f"account: {account_label(session, matched)} ({MATCH_REASONS[plan.match.method]})")
        return
    if plan.decision is Decision.CONFIRM:
        assert plan.match is not None
        matched = session.get(Account, plan.match.account_id)
        assert matched is not None
        if options.assume_yes:
            raise Stop("this file only looks like an existing account; pass --account")
        question = (
            f"Is this file from {account_label(session, matched)}? "
            f"{CONFIRM_REASONS[plan.match.method]} [y/N] "
        )
        if _yes(ask(question)):
            service.update(imp_id, account_id=matched.id)
            return
    if options.assume_yes:
        raise Stop(
            "no confident account match; pass --account, or run without --yes for a new account"
        )
    accounts = plan.candidates
    new = may_create(service._import(imp_id))
    kind = f"{preview.institution.value} account is this file from" if new else (
        "property is this file of")  # fmt: skip
    out(f"Which {kind}?")
    for i, a in enumerate(accounts, 1):
        score = f", {plan.scores[a.id]:.0%} of the overlapping rows" if a.id in plan.scores else ""
        out(f"  [{i}] {account_label(session, a)}{score}")
    or_new = ", or 'n' for a new account" if new else ""
    answer = ask(f"Its number in the list above{or_new}: ").strip().lower()
    if answer == "n" and new:
        _new_account(service, imp_id, preview, options, ask, out)
    elif answer.isdigit() and 1 <= int(answer) <= len(accounts):
        service.update(imp_id, account_id=accounts[int(answer) - 1].id)
    else:
        by_number = [a for a in accounts if answer and a.external_account_no == answer]
        if len(by_number) != 1:
            raise Stop("no account chosen")
        service.update(imp_id, account_id=by_number[0].id)


PERIOD_BASES: dict[str | None, str] = {
    PeriodBasis.ROWS: ": this is its first transaction to its last",
    PeriodBasis.UPLOAD: ": this is its first transaction to the day it was added",
    PeriodBasis.CONTINUES: ": this continues from what tik already has for the account",
}


def _set_dates(
    service: ImportService,
    imp_id: int,
    preview: Preview,
    options: Options,
    ask: Ask,
    out: Out,
    file: ReportFile,
) -> None:
    if preview.report_kind is ReportKind.TRANSACTIONS:
        if options.period is not None:
            service.update(imp_id, period=options.period)
            return
        if preview.period is None:
            raise Stop("the file has no rows and no period")
        imp = service._import(imp_id)
        summary = imp.summary_json or {}
        source = summary.get("period_source")
        out(f"period: {preview.period[0]:%d/%m/%Y} - {preview.period[1]:%d/%m/%Y} ({source})")
        if source == "suggested":
            how = PERIOD_BASES.get(summary.get("period_basis"), "")
            out(f"  the file doesn't state it{how}; check it against the dates you exported")
        if source == "suggested" and not options.assume_yes:
            answer = ask("Enter to accept, or 'DD/MM/YYYY DD/MM/YYYY': ").strip()
            if answer:
                parts = answer.split()
                start, end = dmy_date(parts[0]), dmy_date(parts[-1])
                if len(parts) != 2 or start is None or end is None:
                    raise Stop("couldn't read the period")
                service.update(imp_id, period=(start, end))
    elif preview.as_of is None or options.as_of is not None:
        if options.as_of is not None:
            service.update(imp_id, as_of=options.as_of)
            return
        # The file's own date: when it was made, or downloaded. Enter accepts it.
        today = datetime.now(LOCAL_TZ).date()
        default = file.own_date(LOCAL_TZ) or today
        if options.assume_yes:
            if default > today:
                raise Stop("the file's own date is in the future; pass --as-of")
            as_of: date | None = default
        else:
            answer = ask(f"Holdings date [{default:%d/%m/%Y}], Enter to accept: ").strip()
            as_of = dmy_date(answer) if answer else default
        if as_of is None:
            raise Stop("no holdings date")
        out(f"holdings date: {as_of:%d/%m/%Y}")
        service.update(imp_id, as_of=as_of)


def _ask_alike(service: ImportService, imp: Import, options: Options, ask: Ask, out: Out) -> None:
    """Whether each row of a manual file that looks like one an assistant's batch added is the same
    movement, a pair at a time: an answer can settle or change the next. One left out before (the
    file is imported again) as the same as a row that is gone since is kept: nothing else has it."""
    while True:
        check = service.preview(imp.id).check or BatchCheck()
        if gone := [number for number, row in check.rows.items() if row.same_gone]:
            added_answers.answer(service, imp, gone, Answer.RESET)
            rows = ", ".join(map(str, gone))
            out(f"row(s) {rows}: left out before as the same as a row that is gone, now kept")
            continue
        asked = [(number, row.alike[0]) for number, row in check.rows.items() if row.alike]
        if not asked:
            return
        number, other = asked[0]
        if options.assume_yes:
            raise Stop("rows look like ones already added; run without --yes to say of each")
        said = ask(
            f"Row {number} ({_movement(check.of_file[number])}) looks like one that was added "
            f'from "{other.source}" ({_movement(other)}). Is it the same one, so that this row is '
            "left out? [y/n] "
        ).strip().lower()  # fmt: skip
        if said not in ("y", "yes", "n", "no"):
            raise Stop("a row that looks like one already added was left unanswered")
        how = Answer.SAME if _yes(said) else Answer.DIFFERENT
        added_answers.answer(service, imp, [number], how, other.key)


def _movement(of: Alike) -> str:
    units = None if of.quantity is None else f"{of.quantity:f} units"
    said = [f"{of.day:%d/%m/%Y}", of.raw_action, of.security, units, f"{of.amount} {of.currency}"]
    return " ".join(s for s in said if s)


BASIS = {
    "first deposit": "with the fund's first deposit (it opened the period empty)",
    "mid-period": "the middle of the period",
}


def _show(preview: Preview, out: Out) -> None:
    for w in preview.warnings:
        out(f"warning: {w}")
    for e in preview.estimated:
        out(
            f"estimated date: '{e.raw_action}' ₪{e.amount} on {e.day:%d/%m/%Y}, "
            f"{BASIS.get(e.basis, e.basis)}; the report gives only {e.within[0]:%d/%m/%Y}-"
            f"{e.within[1]:%d/%m/%Y} (a matching movement in another account replaces it)"
        )
    if preview.diff is not None:
        d = preview.diff
        out(
            f"added {len(d.added)}, removed {len(d.removed)}, changed {len(d.changed)}, "
            f"refreshed {len(d.refreshed)}, unchanged {len(d.unchanged)}"
        )
        if d.warning:
            out(
                f"WARNING: {len(d.removed) + len(d.changed)} of {d.existing_in_window} existing "
                "rows in this period would be removed or rewritten. Is this a partial file or the "
                "wrong account?"
            )
        for label, rows in (("+", [k.item for k in d.added]), ("-", [k.item for k in d.removed])):
            for r in rows[:SHOWN_ROWS]:
                out(f"  {label} {r.value_date} {r.type.value:<22} {r.raw_action} {r.amount_ccy}")
        for old, new in d.changed[:SHOWN_ROWS]:
            out(
                f"  ~ {new.item.value_date} {new.item.type.value:<22} {new.item.raw_action} "
                f"{old.item.amount_ccy} -> {new.item.amount_ccy}"
            )
        if d.is_noop:
            out("no changes")
    if (
        preview.report_kind is ReportKind.HOLDINGS
        or preview.holdings_new
        or preview.holdings_replaced
    ):
        out(
            f"holdings at {preview.as_of}: {preview.holdings_new} position(s), "
            f"replacing {preview.holdings_replaced}"
        )
