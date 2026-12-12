"""Questions tik asks after an import, so the portfolio never has to know a flag or a command:
days with no transactions between the last export and the holdings report, and transfers whose
arrival the receiving broker's export leaves out. `tik health` lists the same suggestions."""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.enums import ImportStatus, ReportKind
from tik.db.models import Account, Import, Security
from tik.reconcile.quiet import QuietSuggestion, confirm_quiet, suggest_quiet
from tik.reconcile.transfers import (
    ArrivalSuggestion,
    CashPairSuggestion,
    Unmatched,
    confirm_arrival,
    suggest_arrivals,
)

Ask = Callable[[str], str]
Out = Callable[[str], None]


def account_label(session: Session, account: Account) -> str:
    """How an account is shown in questions: its name, institution, kind, the last digits of
    its number and the dates its transactions cover. Never just an id."""
    parts = [account.institution.value, account.account_kind.value.replace("_", " ")]
    if account.external_account_no:
        parts.append(f"no. ...{account.external_account_no[-4:]}")
    span = session.execute(
        select(func.min(Import.period_from), func.max(Import.period_to)).where(
            Import.account_id == account.id,
            Import.report_kind == ReportKind.TRANSACTIONS,
            Import.status == ImportStatus.COMMITTED,
        )
    ).one()
    if span[0] and span[1]:
        parts.append(f"transactions {span[0]:%d/%m/%Y}-{span[1]:%d/%m/%Y}")
    return f"{account.display_name} ({', '.join(parts)})"


def _account(session: Session, account_id: int) -> str:
    a = session.get(Account, account_id)
    return account_label(session, a) if a else f"account {account_id}"


def _security(session: Session, security_id: int) -> str:
    s = session.get(Security, security_id)
    return (s.tase_number or s.symbol or str(security_id)) if s else str(security_id)


def quiet_question(session: Session, s: QuietSuggestion) -> str:
    hint = (
        f" (its holdings report shows no trade after {s.last_trade:%d/%m/%Y})"
        if s.last_trade is not None and s.last_trade < s.start
        else ""
    )
    return (
        f"{_account(session, s.account_id)}: no transactions at all between "
        f"{s.start:%d/%m/%Y} and {s.end:%d/%m/%Y}{hint}?"
    )


def arrival_question(session: Session, s: ArrivalSuggestion) -> str:
    """The same question for every account that fits a transfer: with one, whether it moved
    there; with several, which one received it."""
    left = (
        f"{s.quantity} units of {_security(session, s.security_id)} left "
        f"{_account(session, s.sender_id)} on {s.value_date:%d/%m/%Y}"
    )
    if len(s.accounts) > 1:
        names = " and ".join(_account(session, a) for a in s.accounts)
        return (
            f"{left}; {names} each hold them with no record of them arriving. Which one "
            "received them?"
        )
    return (
        f"{left}, and {_account(session, s.account_id)} holds them with no record of them "
        "arriving. Did they move there?"
    )


def cash_pair_question(session: Session, p: CashPairSuggestion) -> str:
    amount = (
        p.out_amount if p.out_amount == p.in_amount else f"{p.out_amount} (arrived: {p.in_amount})"
    )
    return (
        f"{p.currency} {amount} left {_account(session, p.sender_id)} on {p.out_date:%d/%m/%Y} "
        f"and arrived in {_account(session, p.account_id)} on {p.in_date:%d/%m/%Y}. "
        "Was it one move between your accounts?"
    )


def unmatched_question(session: Session, u: Unmatched) -> str:
    return (
        f"{u.quantity} units of {_security(session, u.security_id)} left "
        f"{_account(session, u.sender_id)} on {u.value_date:%d/%m/%Y}, and none of your "
        "accounts shows them arriving. What happened to them: sold, given to someone else, or "
        "moved to an account that isn't in tik?"
    )


def ask_followups(
    session: Session, settings: Settings, portfolio_id: int, ask: Ask, out: Out, assume_yes: bool
) -> None:
    """Ask about each suggestion (quiet days first: a gap hides the positions transfers are
    matched against). With `assume_yes` nothing is confirmed: these are the portfolio's to
    answer."""
    for q in suggest_quiet(session, settings, portfolio_id):
        question = quiet_question(session, q)
        if assume_yes:
            out(f"to confirm: {question} (run without --yes, or `tik quiet`)")
        elif ask(f"{question} [y/N] ").strip().lower() in ("y", "yes"):
            try:
                confirm_quiet(session, settings, portfolio_id, q.account_id, q.start, q.end)
            except ValueError as e:  # pragma: no cover - suggestions are distinct and current
                out(f"not recorded: {e}")
                continue
            session.commit()
            out("recorded as quiet")
    asked: set[int] = set()
    while True:
        # Afresh after each answer: an arrival changes the receiving account's opening, so an
        # account that fitted two transfers may now fit only one.
        fresh = [s for s in suggest_arrivals(session, portfolio_id) if s.out_id not in asked]
        if not fresh:
            break
        a = fresh[0]  # one question per transfer, however many accounts fit
        asked.add(a.out_id)
        question = arrival_question(session, a)
        if assume_yes:
            out(f"to confirm: {question} (run without --yes, or `tik transfers`)")
            continue
        if len(a.accounts) > 1:
            choices = ", ".join(f"{i} = {_account(session, acc)}"
                                for i, acc in enumerate(a.accounts, 1))  # fmt: skip
            answer = ask(f"{question} [{choices}; Enter: none of them] ").strip()
            if not answer.isdigit() or not 1 <= int(answer) <= len(a.accounts):
                continue
            receiver = a.accounts[int(answer) - 1]
        elif ask(f"{question} [y/N] ").strip().lower() in ("y", "yes"):
            receiver = a.account_id
        else:
            continue
        confirm_arrival(session, portfolio_id, a.out_id, receiver)
        session.commit()
        out("recorded the arrival")
