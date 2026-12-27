"""Command line entry point: `tik <command>`."""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import shutil
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import uvicorn
from fastapi import FastAPI
from uvicorn.config import STARTUP_FAILURE
from uvicorn.supervisors import Multiprocess

from tik.api.main import create_app
from tik.config import (
    GOOGLE_ISSUER,
    REPO_ROOT,
    ConfigError,
    check_listen_address,
    connector_enabled,
    get_auth_config,
    get_hosting_note,
    get_settings,
    jobs_elsewhere,
    storage_backend,
    task_runner,
    tasks_in_process,
)
from tik.db.enums import PortfolioGroup, ReportCadence, Role, TransferOutcome
from tik.db.migrate import migrate

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from tik.db.models import Account, Security
    from tik.db.session import Database

DEFAULT_DIST = REPO_ROOT / "frontend" / "dist"


def cmd_openapi(args: argparse.Namespace) -> int:
    schema = create_app().openapi()
    text = json.dumps(schema, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    settings = get_settings()
    result = migrate(settings)
    seed = result.seed
    print(
        f"database at head; seed mappings: {seed.added} added, "
        f"{seed.updated} updated, {seed.removed} removed"
    )
    if result.kinds:
        changes = ", ".join(
            f"{n} {old.value} → {new.value}" for (old, new), n in sorted(result.kinds.items())
        )
        print(f"security kinds: {changes}")
    if args.grant_app_role:
        from tik.db.app_role import AppRoleError, grant_app_role, is_postgres

        if not is_postgres(settings.db_url):
            print("app role: skipped (the database is not Postgres)")
            return 0
        app_url = os.environ.get("TIK_APP_DB_URL")
        if not app_url:
            print("app role: TIK_APP_DB_URL is not set")
            return 1
        try:
            role = grant_app_role(settings.db_url, app_url)
        except AppRoleError as e:
            print(f"app role: {e}")
            return 1
        print(f"app role: {role} can read and write the tables, and nothing else")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    from tik.importers.base import ParseError, dmy_date
    from tik.ingest import cli_prices, cli_sales, cli_tracks
    from tik.ingest.cli_import import Options, run
    from tik.marketdata.pension_tracks import is_track_file

    paths = [Path(p) for p in args.files]
    # A price file (Maya, TASE) goes the same way, but its security must be one of the portfolio's.
    # A Pensia-net or Gemel-net track file is public data, shared by all portfolios. The Tax
    # Authority's deals export makes an estimate of a property (which `--account` can name).
    prices = [p for p in paths if cli_prices.is_price_file(p)]
    tracks = [p for p in paths if p not in prices and is_track_file(p)]
    sales = [p for p in paths if p not in prices and p not in tracks and cli_sales.is_sales_file(p)]
    reports = [p for p in paths if p not in prices and p not in tracks and p not in sales]
    if args.portfolio is None and (prices or sales or reports):
        print("--portfolio is required unless every file is a Pensia-net or Gemel-net track file")
        return 2
    period = None
    try:
        if args.period:
            start, end = dmy_date(args.period[0]), dmy_date(args.period[1])
            if start is None or end is None:
                raise ParseError("empty date")
            period = (start, end)
        as_of = dmy_date(args.as_of) if args.as_of else None
    except ParseError as e:
        print(f"bad date: {e}; use DD/MM/YYYY")
        return 2
    done = 0
    if prices:
        done += cli_prices.run(prices, args.portfolio, get_settings(), input, print, args.yes)
    if tracks:
        done += cli_tracks.run(tracks, get_settings(), input, print, args.yes)
    if sales:
        done += cli_sales.run(sales, args.portfolio, get_settings(), input, print, args.yes,
                              args.account)  # fmt: skip
    if reports:
        options = Options(
            portfolio=args.portfolio,
            assume_yes=args.yes,
            account_id=args.account,
            period=period,
            as_of=as_of,
        )
        done += run(reports, options, get_settings(), input, print)
    return 0 if done == len(paths) else 1


def cmd_fetch(args: argparse.Namespace) -> int:
    """Fetch an account's history through its API and import it like an export."""
    from tik.ingest.cli_import import Options, run
    from tik.ingest.fetch import FetchError, fetch_report

    settings = get_settings()
    try:
        name, data = fetch_report(args.source, print)
    except FetchError as e:  # never includes a key
        print(f"can't fetch: {e}")
        return 1
    from tik.storage import save_fetched, scratch_file

    path = save_fetched(settings, name, data)
    if path is None:  # hosted: kept in the bucket; the import reads a temporary copy
        print(f"saved as fetched/{name} in the bucket")
        path = scratch_file(name, data)
        scratch: Path | None = path.parent
    else:
        scratch = None
        print(f"saved as {path}")
    options = Options(portfolio=args.portfolio, assume_yes=args.yes, fetched=args.source)
    said: list[str] = []

    def out(line: str) -> None:
        said.append(line)
        print(line)

    try:
        committed = run([path], options, settings, input, out)
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
    nothing_new = any("already imported" in line for line in said)  # an unchanged report
    return 0 if committed == 1 or nothing_new else 1


def cmd_health(args: argparse.Namespace) -> int:
    from tik.reconcile.report import run as report

    return report(args.portfolio, get_settings(), print)


def cmd_transfers(args: argparse.Namespace) -> int:

    from tik.access import find_portfolio, local_user
    from tik.db.backup import backup_database
    from tik.db.migrate import ReadOnlyError
    from tik.db.session import open_database
    from tik.reconcile.followups import arrival_question, cash_pair_question, unmatched_question
    from tik.reconcile.transfers import (
        answers,
        confirm_arrival,
        confirm_pair,
        set_outcome,
        suggest_arrivals,
        transfer_questions,
        undo,
    )

    settings = get_settings()
    # Another machine may hold the lock: listing still works, confirming is refused below.
    with contextlib.suppress(ReadOnlyError):
        migrate(settings)
    db = open_database(settings)
    if db.read_only and (args.confirm or args.arrival or args.outcome or args.undo is not None):
        db.close()
        print("the data directory is locked by another machine; can't change transfers")
        return 1
    try:
        with db.sessions() as session:
            portfolio = find_portfolio(session, local_user(session), args.portfolio)
            if portfolio is None:
                print(f"no portfolio named {args.portfolio!r}")
                return 1

            def checked[T](action: Callable[[], T]) -> T:
                """Run an answer that checks itself (ValueError: refused, nothing backed up or
                kept), then undo it, back up the database as it was and run it for real."""
                action()
                session.rollback()
                backup_database(session, settings, "answer")
                result = action()
                session.commit()
                return result

            if args.confirm:
                try:
                    ref = checked(lambda: confirm_pair(session, portfolio.id, *args.confirm))
                except ValueError as e:
                    print(f"can't pair: {e}")
                    return 1
                print(f"paired as {ref}")
                return 0
            if args.arrival:
                # Only a current suggestion: an earlier arrival may have used the units an
                # account held, and another would leave its opening below zero.
                current = {
                    (a.out_id, a.account_id) for a in suggest_arrivals(session, portfolio.id)
                }
                if tuple(args.arrival) not in current:
                    print("can't add the arrival: it isn't one tik suggests now (see the list)")
                    return 1
                try:
                    ref = checked(lambda: confirm_arrival(session, portfolio.id, *args.arrival))
                except ValueError as e:  # pragma: no cover - a suggestion meets its checks
                    print(f"can't add the arrival: {e}")
                    return 1
                print(f"added the arrival, paired as {ref}")
                return 0
            if args.outcome:
                out_id, outcome = args.outcome
                try:
                    checked(
                        lambda: set_outcome(
                            session,
                            portfolio.id,
                            int(out_id),
                            TransferOutcome(outcome),
                            args.deposit,
                        )
                    )
                except ValueError as e:
                    print(f"can't record it: {e}")
                    return 1
                print(f"recorded transfer {out_id} as {outcome}")
                return 0
            if args.undo is not None:
                try:
                    kind = checked(lambda: undo(session, portfolio.id, args.undo))
                except ValueError as e:
                    print(f"can't undo: {e}")
                    return 1
                print(f"undid the {kind} of transfer {args.undo}; it is suggested again if it fits")
                return 0
            found = transfer_questions(session, portfolio.id)
            pairs, arrivals, unmatched = found.pairs, found.arrivals, found.unmatched
            for p in pairs:
                print(f"out {p.out_id} -> in {p.in_id}: security {p.security_id}, {p.quantity} "
                      f"units, {p.business_days} business day(s) apart")  # fmt: skip
            for c in found.cash_pairs:
                print(cash_pair_question(session, c))
                print(f"  if so: tik transfers --portfolio {args.portfolio} --confirm {c.out_id} "
                      f"{c.in_id}")  # fmt: skip
                print(f"  if not: tik transfers --portfolio {args.portfolio} --outcome {c.out_id} "
                      f"not_a_transfer --deposit {c.in_id}")  # fmt: skip
            for a in arrivals:
                if a.account_id == a.accounts[0]:  # once per transfer
                    print(arrival_question(session, a))
                which = "so" if len(a.accounts) == 1 else f"account {a.account_id}"
                print(f"  if {which}: tik transfers --portfolio {args.portfolio} --arrival "
                      f"{a.out_id} {a.account_id}")  # fmt: skip
            for u in unmatched:
                print(unmatched_question(session, u))
                print(f"  tik transfers --portfolio {args.portfolio} --outcome {u.out_id} "
                      "sold|given|elsewhere")  # fmt: skip
            if not pairs and not arrivals and not unmatched and not found.cash_pairs:
                print("no transfers to confirm")
            for answer in answers(session, portfolio.id):
                what = (
                    answer.outcome.value
                    if answer.outcome
                    else f"{answer.kind} with in {answer.in_id} (account {answer.account_id})"
                )
                print(f"answered: transfer {answer.out_id} on {answer.value_date:%d/%m/%Y}: "
                      f"{what}; to change: tik transfers --portfolio {args.portfolio} --undo "
                      f"{answer.out_id}")  # fmt: skip
            return 0
    finally:
        db.close()


def cmd_manual_template(args: argparse.Namespace) -> int:
    from tik.importers.manual import PROPERTY_TEMPLATE, TEMPLATE

    path = Path(args.file)
    if path.exists():
        print(f"{path} already exists; choose another name")
        return 1
    template = PROPERTY_TEMPLATE if args.property else TEMPLATE
    path.write_text(template, encoding="utf-8-sig")  # with a BOM, so Excel reads it as UTF-8
    print(f"wrote {path}: fill it in, then `tik import {path} --portfolio NAME`")
    return 0


def _account_settings(session: Session, account: Account) -> str:
    """Its group and expected report, each marked when it follows the default."""
    from tik.ingest.fetch import has_api
    from tik.reconcile.cadence import expected_cadence

    group = account.group.value + (" (default)" if account.portfolio_group is None else "")
    cadence = expected_cadence(session, account).value
    if account.report_cadence is None:
        cadence += " (detected)"
    if not has_api(account.institution):
        return f"{group}, report {cadence}"
    saving = "saved automatically" if account.auto_save_fetches else "confirmed by hand"
    return f"{group}, report {cadence}, fetched reports {saving}"


def cmd_accounts(args: argparse.Namespace) -> int:
    from sqlalchemy import select

    from tik.access import find_portfolio, local_user
    from tik.db.models import Account
    from tik.ingest.fetch import has_api
    from tik.reconcile.followups import account_label

    db = _writable_database("change accounts")
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            portfolio = find_portfolio(session, local_user(session), args.portfolio)
            if portfolio is None:
                print(f"no portfolio named {args.portfolio!r}")
                return 1
            if args.account is None:
                if args.name is not None or args.group or args.cadence or args.auto_save:
                    print("name the account to change (its id, from the list)")
                    return 1
                for a in session.scalars(
                    select(Account).where(Account.portfolio_id == portfolio.id).order_by(Account.id)
                ):
                    print(f"[{a.id}] {account_label(session, a)}: {_account_settings(session, a)}")
                return 0
            account = session.get(Account, args.account)
            if account is None or account.portfolio_id != portfolio.id:
                print(f"no account {args.account} for {args.portfolio}")
                return 1
            if args.name is not None:
                if not args.name.strip():
                    print("a name can't be empty")
                    return 1
                account.display_name = args.name.strip()
            if args.group:
                account.portfolio_group = (
                    None if args.group == "default" else PortfolioGroup(args.group)
                )
            if args.cadence:
                account.report_cadence = (
                    None if args.cadence == "default" else ReportCadence(args.cadence)
                )
            if args.auto_save:
                if not has_api(account.institution):
                    print("tik doesn't fetch this account's reports: --auto-save is for an account "
                          "fetched from its broker")  # fmt: skip
                    return 1
                account.auto_save_fetches = args.auto_save == "on"
            session.commit()
            settings = _account_settings(session, account)
            print(f"[{account.id}] {account_label(session, account)}: {settings}")
            return 0
    finally:
        db.close()


def cmd_property(args: argparse.Namespace) -> int:
    from sqlalchemy import String, cast, select

    from tik.access import find_portfolio, local_user
    from tik.analytics.property_value import PropertyEstimate, load_home
    from tik.analytics.report import KIND_SAID, mortgage_lines, property_line
    from tik.db.base import ValueTooLong
    from tik.db.enums import Occupancy, PropertyValueKind
    from tik.db.models import Account, Property, Transaction
    from tik.importers.base import ParseError, dmy_date, number
    from tik.properties import (
        PropertyError,
        Value,
        add_property,
        check_index,
        check_parcel,
        index_of,
        set_details,
        set_value,
        values_of,
    )
    from tik.reconcile.freshness import local_today

    db = _writable_database("change properties")
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            portfolio = find_portfolio(session, local_user(session), args.portfolio)
            if portfolio is None:
                print(f"no portfolio named {args.portfolio!r}")
                return 1
            today = local_today()

            def the_property() -> Property | None:
                found = session.scalar(
                    select(Property)
                    .join(Account, Account.id == Property.account_id)
                    .where(Account.portfolio_id == portfolio.id,
                           cast(Property.account_id, String) == args.target)
                )  # fmt: skip
                if found is None:
                    print(f"no property {args.target} for {args.portfolio}")
                return found

            def show(details: Property) -> None:
                account = session.get_one(Account, details.account_id)
                rows = session.scalars(
                    select(Transaction).where(Transaction.account_id == account.id)
                )
                home = load_home(session, account, rows)
                found = None if home is None else PropertyEstimate.of(account.id, home, today)
                place = ", ".join(p for p in (details.city, details.country) if p)
                used = "lived in" if details.occupancy is Occupancy.LIVED_IN else "rented"
                land = f", parcel {details.land_parcel}" if details.land_parcel else ""
                print(f"[{account.id}] {account.display_name}: {place}, {used}, "
                      f"index {details.index_series or 'none'}{land}")  # fmt: skip
                for v in values_of(session, account.id):
                    day = f"{v.date:%m/%Y}" if v.month_only else f"{v.date:%d/%m/%Y}"
                    print(f"  {day}  {v.amount:,.2f} {account.base_currency}  {KIND_SAID[v.kind]}")
                if found is not None:
                    print(f"  today: {found.estimate.value:,.0f} {account.base_currency}, "
                          f"{property_line(found.estimate, account.base_currency)}")  # fmt: skip
                    for said in mortgage_lines(found):
                        print(f"  {said}")

            if args.action == "list":
                for details in session.scalars(
                    select(Property)
                    .join(Account, Account.id == Property.account_id)
                    .where(Account.portfolio_id == portfolio.id)
                    .order_by(Property.account_id)
                ).all():
                    show(details)
                return 0
            if args.action == "parcel":
                if not args.target or args.parcel is None:
                    print("give the property's id (see the list) and --parcel, such as 10001-20-3")
                    return 1
                of = the_property()
                if of is None:
                    return 1
                try:
                    parcel = (
                        None if args.parcel == "none" else check_parcel(of.country, args.parcel)
                    )
                except PropertyError as e:
                    print(e)
                    return 1
                set_details(session, of, {"land_parcel": parcel})
                session.commit()
                show(of)
                return 0
            if not args.target or args.date is None or args.amount is None:
                what = "a name" if args.action == "add" else "the property's id (see the list)"
                print(f"give {what}, --date DD/MM/YYYY and --amount")
                return 1
            try:
                day, amount = dmy_date(args.date), number(args.amount)
            except (ParseError, ValueError) as e:
                print(e)
                return 1
            if day is None or amount is None:
                print("give a date and an amount")
                return 1
            first = args.action == "add"
            kind = PropertyValueKind(args.kind or ("purchase" if first else "appraisal"))
            value = Value(day, amount, kind, args.month_only)
            try:
                if first:
                    if args.country is None or args.use is None:
                        print("say where it is (--country) and whether it is rented or lived in "
                              "(--use)")  # fmt: skip
                        return 1
                    series = (
                        index_of(args.country, args.city) if args.index is None
                        else check_index(args.country, None if args.index == "none"
                                         else args.index)
                    )  # fmt: skip
                    details = add_property(
                        session, portfolio, name=args.target, country=args.country,
                        occupancy=Occupancy(args.use), first=value, today=today, city=args.city,
                        index_series=series,
                    )  # fmt: skip
                    if args.parcel not in (None, "none"):
                        details.land_parcel = check_parcel(args.country, args.parcel)
                else:
                    given = the_property()
                    if given is None:
                        return 1
                    details = given
                    set_value(session, details, value, today)
            except (PropertyError, ValueTooLong) as e:
                print(e)
                return 1
            session.commit()
            show(details)
            return 0
    finally:
        db.close()


def _unlink_members(args: argparse.Namespace) -> int:
    """`tik members unlink`: forget people's accounts at the sign-in provider, so that they can
    sign in at another one."""
    from tik import access
    from tik.db.models import LOCAL_USER_EMAIL

    if bool(args.email) == args.all:
        print("say whom to unlink: tik members unlink EMAIL, or tik members unlink --all")
        return 1
    if args.portfolio or args.role:
        print("unlink is about how a person signs in, in every portfolio: leave out "
              "--portfolio and --role")  # fmt: skip
        return 1
    email = args.email.strip().lower() if args.email else None
    if email == LOCAL_USER_EMAIL:
        print(f"{email} is the built-in local user, which never signs in")
        return 1
    db = _writable_database("unlink accounts")
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            found = access.linked_users(session, email)
            if not found:
                whom = "nobody" if email is None else f"nobody with the email {email}"
                print(f"{whom} has signed in; nothing to unlink")
                return 0 if email is None else 1
            print("this unlinks the sign-in account (at the provider shown) of:")
            for user in found:
                print(f"  {user.email} ({user.oidc_issuer or GOOGLE_ISSUER})")
            print(
                "They are signed out everywhere, and notifications on their devices stop. Their "
                "portfolios and settings stay.\n"
                "Whoever signs in next with the same verified email gets them, so change "
                "the provider (TIK_AUTH, TIK_OIDC_ISSUER) first, and only to one you trust to "
                "verify emails."
            )
            if not args.yes and not _agree("unlink? [y/N] "):
                print("nothing changed")
                return 1
            for user in found:
                access.unlink(session, user)
            session.commit()
            print(f"unlinked: {len(found)}")
            return 0
    finally:
        db.close()


def cmd_members(args: argparse.Namespace) -> int:
    from tik import access, notify, people

    if args.action == "unlink":
        return _unlink_members(args)
    if args.all or args.yes:
        print("--all and --yes are only for tik members unlink")
        return 1
    if not args.portfolio:
        print("name the portfolio: --portfolio NAME")
        return 1
    if args.action != "list" and not args.email:
        print(f"name the member's email: tik members {args.action} EMAIL --portfolio NAME")
        return 1
    if args.action == "add" and args.role is None:
        print("say what they may do: --role manage or --role view")
        return 1
    db = _writable_database("change members")
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            portfolio = access.find_portfolio(session, access.local_user(session), args.portfolio)
            if portfolio is None:
                print(f"no portfolio named {args.portfolio!r}")
                return 1
            if args.action == "list":
                for user, role in access.members(session, portfolio):
                    signed_in = "signed in" if user.has_signed_in else "not signed in yet"
                    print(f"{user.email}: {role.value} ({signed_in})")
                return 0
            access.lock_portfolio(session, portfolio)  # one member change at a time
            email = args.email.strip().lower()
            if "@" not in email:
                print(f"{args.email!r} is not an email address")
                return 1
            if args.action == "add":
                managed = (email, Role.MANAGE) in [
                    (u.email, role) for u, role in access.members(session, portfolio)
                ]
                try:
                    member = access.add_member(
                        session, email=email, portfolio=portfolio, role=Role(args.role)
                    )
                except access.LocalUserError:
                    print(f"{email} is the built-in local user, which can't be a member")
                    return 1
                except access.LastManagerError:
                    print(f"{email} is the only manager of {args.portfolio}; add another first")
                    return 1
                session.commit()
                if args.role == Role.MANAGE and not managed:
                    notify.became_manager(db, get_settings(), member.id, portfolio.id)
                auth = get_settings().auth
                listed = auth.allowed_emails or auth.admin_emails
                if listed and not people.is_allowed(session, auth, email):
                    print(f"warning: {email} can't sign in yet: add them in Settings, People")
                print(f"{email} can now {args.role} {args.portfolio}")
                return 0
            try:
                removed = access.remove_member(session, email=email, portfolio=portfolio)
            except access.LastManagerError:
                print(f"{email} is the only manager of {args.portfolio}; add another first")
                return 1
            if not removed:
                print(f"{email} is not a member of {args.portfolio}")
                return 1
            session.commit()
            print(f"{email} no longer has access to {args.portfolio}")
            return 0
    finally:
        db.close()


def cmd_shared_history(args: argparse.Namespace) -> int:
    """List what track-file commits replaced, or restore (or undo a restore of) one file's."""
    from tik.access import local_user
    from tik.db.migrate import ReadOnlyError
    from tik.db.session import open_database
    from tik.marketdata import shared_history
    from tik.reconcile.track_estimate import derive_all_track_estimates

    settings = get_settings()
    with contextlib.suppress(ReadOnlyError):
        migrate(settings)
    db = open_database(settings)
    try:
        with db.sessions() as session:
            if args.action == "list":
                found = shared_history.listing(session)
                for h in found:
                    who = "-" if h.user_id is None else f"user {h.user_id}"
                    print(
                        f"{h.sha256}  {h.action:<7}  {h.months} month(s)  "
                        f"{h.at:%d/%m/%Y %H:%M}  {who}"
                    )
                if not found:
                    print("no track month was ever replaced")
                return 0
            if db.read_only:
                print("the data directory is locked by another machine; can't restore")
                return 1
            if not args.file:
                print("restore needs --file SHA256 (see `tik shared-history list`)")
                return 2
            done = shared_history.restore(
                session, settings, args.file, local_user(session).id, undo=args.undo
            )
            if not done.found:
                print("nothing to restore for that file")
                return 1
            derive_all_track_estimates(session)
            session.commit()
            verb = "put back what the file wrote" if args.undo else "put back what it replaced"
            print(f"{done.changed} month(s) changed ({verb}), {done.already} already as wanted")
            if done.skipped:
                shown = ", ".join(f"{k} {t} {m:%m/%Y}" for k, t, m in done.skipped[:5])
                more = f" and {len(done.skipped) - 5} more" if len(done.skipped) > 5 else ""
                print(
                    f"{len(done.skipped)} month(s) skipped (changed since by another file): "
                    f"{shown}{more}"
                )
            return 0 if done.changed or done.already else 1
    finally:
        db.close()


def cmd_quiet(args: argparse.Namespace) -> int:

    from tik.access import find_portfolio, local_user
    from tik.db.migrate import ReadOnlyError
    from tik.db.session import open_database
    from tik.reconcile.followups import quiet_question
    from tik.reconcile.quiet import confirm_quiet, confirmed_quiet, suggest_quiet, undo_quiet

    settings = get_settings()
    # Another machine may hold the lock: listing still works, confirming is refused below.
    with contextlib.suppress(ReadOnlyError):
        migrate(settings)
    db = open_database(settings)
    if db.read_only and (args.confirm is not None or args.undo is not None):
        db.close()
        print("the data directory is locked by another machine; can't change quiet days")
        return 1
    try:
        with db.sessions() as session:
            portfolio = find_portfolio(session, local_user(session), args.portfolio)
            if portfolio is None:
                print(f"no portfolio named {args.portfolio!r}")
                return 1
            if args.undo is not None:
                try:
                    period = undo_quiet(session, portfolio.id, args.undo)
                except ValueError as e:
                    print(f"can't undo: {e}")
                    return 1
                session.commit()
                print(f"{period.start:%d/%m/%Y}-{period.end:%d/%m/%Y} is no longer quiet")
                return 0
            suggestions = suggest_quiet(session, settings, portfolio.id)
            if args.confirm is not None:
                mine = [q for q in suggestions if q.account_id == args.confirm]
                if not mine:
                    print(f"account {args.confirm} has no gap to confirm as quiet")
                    return 1
                for q in mine:
                    confirm_quiet(session, settings, portfolio.id, q.account_id, q.start, q.end)
                    print(f"recorded {q.start:%d/%m/%Y}-{q.end:%d/%m/%Y} as quiet")
                session.commit()
                return 0
            for q in suggestions:
                print(quiet_question(session, q))
                print(f"  if so: tik quiet --portfolio {args.portfolio} --confirm {q.account_id}")
            if not suggestions:
                print("no gaps to confirm")
            for c in confirmed_quiet(session, portfolio.id):
                print(f"confirmed: account {c.account_id}, {c.start:%d/%m/%Y}-{c.end:%d/%m/%Y}; "
                      f"to undo: tik quiet --portfolio {args.portfolio} --undo {c.id}")  # fmt: skip
            return 0
    finally:
        db.close()


def _writable_database(action: str) -> Database | None:
    """The migrated database, open for writing; None (after saying why) when another machine
    holds the lock."""
    from tik.db.migrate import ReadOnlyError, SchemaBehindError, require_head
    from tik.db.session import open_database

    settings = get_settings()
    if settings.db_read_only:  # `tik.hosted_read` (old#581): the commands that write are refused
        print(f"the database is open read-only (TIK_DB_READ_ONLY); can't {action}")
        return None
    if settings.auth.sign_in:
        # Hosted: the deploy migrates, and this database role can't change the schema.
        db = open_database(settings)
        try:
            require_head(db, settings)
        except SchemaBehindError as e:
            db.close()
            print(f"{e}")
            return None
        return db
    try:
        migrate(settings)
    except ReadOnlyError:
        print(f"the data directory is locked by another machine; can't {action}")
        return None
    db = open_database(settings)
    if db.read_only:  # another machine took the lock after migrating
        db.close()
        print(f"the data directory is locked by another machine; can't {action}")
        return None
    return db


def cmd_rebuild(args: argparse.Namespace) -> int:
    from sqlalchemy import func, select

    from tik.db.backup import takes_backups
    from tik.db.enums import ImportStatus
    from tik.db.models import Import, PriceFile
    from tik.ingest.rebuild import RebuildFailed, RebuildRefused, preflight, rebuild

    db = _writable_database("rebuild")
    if db is None:
        return 1
    settings = get_settings()
    try:
        with db.sessions() as session:
            try:
                preflight(session, settings)
            except RebuildRefused as e:
                print("can't rebuild:")
                for line in e.lines:
                    print(f"  {line}")
                return 1
            imports = session.scalar(
                select(func.count())
                .select_from(Import)
                .where(Import.status == ImportStatus.COMMITTED, Import.raw_path != "")
            )
            files = session.scalar(select(func.count(func.distinct(PriceFile.sha256))))
            backup = " after one backup" if takes_backups(settings) else ""
            print(
                f"this reads {imports} import(s) and {files} price file(s) again from the "
                f"raw files, for every portfolio, in place{backup}; your answers stay "
                "where their rows still match"
            )
            if not args.yes and not _agree("rebuild? [y/N] "):
                print("nothing changed")
                return 1
            try:
                found = rebuild(session, settings)
            except RebuildFailed as e:
                print(f"rebuild failed, nothing changed: {e}")
                return 1
            print(
                f"rebuilt: {found.imports_replayed} import(s) read again, "
                f"{found.answers_reapplied} answer(s) kept, "
                f"{found.answers_dropped} dropped (their questions return on Data), "
                f"{found.maya_files} price file(s)"
            )
            if found.securities_merged:
                print(
                    f"{found.securities_merged} security(ies) have no transactions or holdings "
                    "of their own now (usually merged into another with the same symbol)"
                )
            if found.corrections_left_out:
                print(
                    f"{found.corrections_left_out} row(s) entered by hand fall inside a report's "
                    "period and are left out: the report's own figures count instead"
                )
            if found.held_kept:
                print(
                    f"{found.held_kept} held file(s) could not be read again and stay as they were"
                )
            return 0
    finally:
        db.close()


def cmd_demo_build(_args: argparse.Namespace) -> int:
    return _build_demo(busy=1)


def cmd_job_demo_build(_args: argparse.Namespace) -> int:
    """The demo rebuilt to end today (a deployment's scheduler, say weekly and after a deploy).
    Another build or a rebuild at work is nothing to do then, not a failure. It has no job row:
    nobody waits for it in the app, and the old demo stays until the new one is ready. The build
    moves the data version, so everyone's stored figures are made again at the end, as after a
    refresh."""
    return _build_demo(busy=0, warm_after=True)


def _build_demo(busy: int, warm_after: bool = False) -> int:
    """Build the demo; `busy` is the exit code when something else is at work."""
    from tik.api.warming import warm
    from tik.demo.build import DemoBusyError, DemoLockLostError, build_demo
    from tik.reconcile.freshness import local_today

    db = _writable_database("build the demo")
    if db is None:
        return 1
    try:
        if _rebuild_running(db):
            print("tik is rebuilding from its files; build the demo when that is done")
            return busy
        print("building the demo portfolio (about a minute); the one there is stays until then")
        built = build_demo(db.sessions, get_settings(), local_today())
        if warm_after:
            warm(db, settings=get_settings())
    except DemoBusyError:
        print("another build of the demo is at work; nothing to do")
        return busy
    except DemoLockLostError as e:
        print(f"{e}. Run the command again")
        return 1
    finally:
        db.close()
    print(f"built: {built.files} invented report(s) imported")
    if built.without_prices:
        print(
            f"{built.without_prices} of its securities have no stored prices for some of the "
            "time: invented ones were used there. For real ones run `tik refresh-market-data`, "
            "then build again"
        )
    return 0


FUNDS_DATABASE_ERROR = (
    "couldn't use the database: check its address, the network, the certificates and the password"
)
FUNDS_CONNECTION_LOST = (
    "the connection to the database was lost: some funds may already be updated; it is safe to "
    "run this again"
)


def _funds_database() -> Database | None:
    """The database `--funds` writes to; None (after saying why) when it can't be used. A local
    SQLite file is opened as any command does. Any other database (the hosted one, from a
    computer that holds its address) is never migrated: the deploy does that. It is opened and
    its schema must be exactly this checkout's, else its newer or older rows may not be what this
    code writes. Nothing printed here names the database's address (it holds the password)."""
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import SQLAlchemyError

    from tik.db.migrate import SchemaAheadError, SchemaBehindError, require_head
    from tik.db.session import open_database

    settings = get_settings()
    try:
        local = make_url(settings.db_url).get_backend_name() == "sqlite"
    except Exception:  # an address that doesn't parse: its text isn't repeated
        print(FUNDS_DATABASE_ERROR)
        return None
    if local:
        return _writable_database("refresh")
    db = None
    try:
        db = open_database(settings)
        require_head(db, settings, allow_ahead=False)
        return db
    except SchemaBehindError:
        print("the database is behind this version of tik: wait for the deploy to finish, or use "
              "the checkout of the deployed version")  # fmt: skip
    except SchemaAheadError:
        print("the database is from a newer version of tik than this checkout: update the "
              "checkout (git pull) and try again")  # fmt: skip
    except (SQLAlchemyError, OSError):  # whatever it says may hold the address or the password
        print(FUNDS_DATABASE_ERROR)
    if db is not None:
        db.close()
    return None


def _rebuild_running(db: Database) -> bool:
    """A rebuild pending or running in this database: judged by the clock, as the hosted app
    does (the job runs in another process)."""
    from sqlalchemy import select

    from tik.api.routes.marketdata import is_live
    from tik.db.enums import JobKind, JobStatus
    from tik.db.models import Job

    with db.sessions() as session:
        jobs = session.scalars(select(Job).where(
            Job.kind == JobKind.REBUILD,
            Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING])))  # fmt: skip
        return any(is_live(job, by_clock=True) for job in jobs)


def cmd_refresh_funds() -> int:
    """`refresh-market-data --funds`: the Israeli funds' and bonds' prices, from Funder, written
    to the configured database (a hosted one, from a computer that Funder answers). Not a job:
    the hosted app's "last refresh" stays the hosted refresh's."""
    from datetime import date

    from sqlalchemy.exc import SQLAlchemyError

    from tik.marketdata.refresh import fund_outcomes, refresh_funds

    if not tasks_in_process():
        print("the hosted app doesn't ask Funder (it refuses the server); run this on your "
              "computer")  # fmt: skip
        return 1
    db = _funds_database()
    if db is None:
        return 1
    local = get_settings().db_url.startswith("sqlite")
    try:
        if _rebuild_running(db):
            print("a rebuild is running in this database; try again when it has finished")
            return 1
        with db.sessions() as session:
            report = refresh_funds(session, date.today())
            # A database other people's data is in: no line about one portfolio, no figure
            # derived from a report. Each fund's number and outcome instead.
            lines = report.lines if local else fund_outcomes(session, report)
    except SQLAlchemyError:
        if local:
            raise
        print(FUNDS_CONNECTION_LOST)  # not the error's text: it may hold the address
        return 1
    finally:
        db.close()
    for line in lines if report.lines or report.results else ["no fund or bond prices to refresh"]:
        print(line)
    return 1 if report.failed else 0


def cmd_refresh_market_data(args: argparse.Namespace) -> int:
    from datetime import date

    from tik.marketdata.refresh import refresh

    if args.funds:
        return cmd_refresh_funds()
    db = _writable_database("refresh")
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            report = refresh(session, date.today(), retry_failed=True)  # the user's own run
    finally:
        db.close()
    for line in report.lines or ["nothing to refresh"]:
        print(line)
    return 1 if report.failed else 0


def cmd_backup(_args: argparse.Namespace) -> int:
    """The nightly dump (a Cloud Run Job): non-zero on any failure, so the alert fires."""
    from tik.backup import BackupError, run_backup

    try:
        name = run_backup()
    except BackupError as e:  # never includes the database URL
        print(f"backup failed: {e}")
        return 1
    print(f"saved {name}")
    return 0


def cmd_copy_db(args: argparse.Namespace) -> int:
    """A one-off copy of a local database and its raw files into empty hosted ones (old#297):
    prints table names and counts only."""
    from tik.copy_db import CopyDbError, run_copy

    if args.from_bucket_prefix is None and not (args.source and args.raw_dir):
        print("give --source and --raw-dir, or --from-bucket-prefix")
        return 1
    try:
        report = run_copy(
            get_settings(),
            source=Path(args.source) if args.source else None,
            raw_dir=Path(args.raw_dir) if args.raw_dir else None,
            from_bucket_prefix=args.from_bucket_prefix,
            fetched_by=args.fetched_by,
        )
    except CopyDbError as e:
        print(f"copy-db failed: {e}")
        return 1
    if report.demos:
        print("the target's demo portfolio was deleted")
    for name, count in report.removed.items():
        print(f"{name}: {count} rows of the target replaced")
    for name, count in report.counts.items():
        print(f"{name}: {count}")
    print(f"database copied: {len(report.counts)} tables, {report.rows} rows, counts equal")
    if args.fetched_by:
        print(f"fetched imports given the hosted user: {report.stamped}")
    else:
        print(f"fetched imports left without an owner (no --fetched-by): {report.unowned}")
    print(f"raw files: {report.raw.copied} copied, {report.raw.skipped} already there")
    if report.raw_restored:
        print(f"raw files deleted during the copy and copied again: {report.raw_restored}")
    if report.error_files:
        print(f"files of the target's replaced errors deleted: {report.error_files}")
    if report.error_files_left:
        print(
            f"files of the target's replaced errors that couldn't be deleted: "
            f"{report.error_files_left}. They stay in the bucket, under unreadable/ or raw/"
        )
    if report.raw_lost:  # last, and an error: a copied row may name a file that isn't there
        print(
            f"raw files that couldn't be checked or copied again: {report.raw_lost}. The database "
            "is copied, so don't run this again: copy what is missing from the source's raw "
            "folder to raw/ in the bucket by hand"
        )
        return 1
    return 0


# Job failures shown to the user on their page, not tik's own errors (`internal_error`).
USER_LEVEL_CODES = frozenset(
    {
        "keys_missing",
        "keys_unreadable",
        "fetch_failed",
        "fetch_refused",
        "token_expired",
        "token_invalid",
        "token_ip",
        "stage_failed",
        "rebuild_refused",
    }
)


def _job_outcome(db: Database, job_id: int) -> int:
    from tik.api.routes.marketdata import reported
    from tik.db.enums import JobKind, JobStatus
    from tik.db.models import Job

    with db.sessions() as session:
        job = session.get(Job, job_id)
        ok = job is not None and job.status is JobStatus.SUCCEEDED
        # A refresh where only some sources failed (a ticker Yahoo no longer knows) is on the
        # row and Data Health; it exits 0 so the job-failure alert doesn't mail every day.
        # The same for a failure that is the user's to fix and shows on their page (wrong or
        # missing keys, a broker's outage, a rebuild refused): only tik's own errors alert.
        code = (job.result_json or {}).get("code") if job is not None else None
        partial = job is not None and (
            (job.kind is JobKind.MARKETDATA_REFRESH and reported(job)) or code in USER_LEVEL_CODES
        )
    outcome = "succeeded" if ok else "failed, shown to the user" if partial else "failed"
    print(f"job {job_id}: {outcome}")
    return 0 if ok or partial else 1


def cmd_job_run(args: argparse.Namespace) -> int:
    """Run a pending job row (a long task the API started as a Cloud Run Job) with the code the
    API's background tasks run locally; its outcome is on the row. Non-zero when it failed."""
    from tik.api.import_queue import run_queue
    from tik.api.routes.admin import run_rebuild
    from tik.api.routes.fetches import run_fetch
    from tik.api.routes.marketdata import run_refresh
    from tik.db.enums import JobKind, JobStatus
    from tik.db.models import Job

    db = _writable_database("run a job")
    if db is None:
        return 1
    settings = get_settings()
    try:
        with db.sessions() as session:
            job = session.get(Job, args.job_id)
            if job is None or job.status is not JobStatus.PENDING:
                print(f"job {args.job_id}: not a pending job; nothing run")
                return 1
            kind = job.kind
        if kind is JobKind.MARKETDATA_REFRESH:
            run_refresh(db, args.job_id, retry_failed=True)  # started from Data
        elif kind is JobKind.REBUILD:
            run_rebuild(db, settings, args.job_id)
        elif kind in (JobKind.FETCH_KRAKEN, JobKind.FETCH_IBKR):
            run_fetch(db, settings, args.job_id, kind.value.removeprefix("fetch_"))
        elif kind is JobKind.IMPORT_QUEUE:
            run_queue(db, settings, args.job_id)
        else:  # a kind added without a runner
            print(f"job {args.job_id}: no runner for {kind.value}")
            return 1
        return _job_outcome(db, args.job_id)
    finally:
        db.close()


def cmd_job_scheduled_refresh(_args: argparse.Namespace) -> int:
    """The daily refresh (Cloud Scheduler): runs one unless a refresh is pending or running or a
    rebuild runs (nothing to do then, not a failure)."""
    from tik.api.errors import ApiError
    from tik.api.routes.marketdata import claim_job, run_refresh
    from tik.db.enums import JobKind

    db = _writable_database("refresh")
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            try:
                job, created = claim_job(session, JobKind.MARKETDATA_REFRESH)
            except ApiError:
                print("a rebuild or fetch is running; no refresh now")
                return 0
            job_id = job.id
        if not created:
            print("a refresh is already running; no second one")
            return 0
        run_refresh(db, job_id)
        return _job_outcome(db, job_id)
    finally:
        db.close()


def cmd_job_scheduled_imports(_args: argparse.Namespace) -> int:
    """The import queue's sweep (Cloud Scheduler, every few minutes): when a file waits, a worker
    that died left one, or a preview is due, and no worker is running, run one here (this is its
    execution). Nothing to do is not a failure, and says nothing."""
    from tik.api.errors import ApiError
    from tik.api.import_queue import run_queue
    from tik.api.routes.marketdata import claim_job
    from tik.db.enums import JobKind
    from tik.ingest.queue import has_work

    db = _writable_database("process the import queue")
    if db is None:
        return 1
    settings = get_settings()
    try:
        with db.sessions() as session:
            if not has_work(session):
                return 0
            try:
                job, created = claim_job(session, JobKind.IMPORT_QUEUE)
            except ApiError:
                print("a rebuild is running; the import queue waits")
                return 0
            job_id = job.id
        if not created:
            print("the import queue is already being worked on")
            return 0
        run_queue(db, settings, job_id)
        return _job_outcome(db, job_id)
    finally:
        db.close()


def cmd_job_scheduled_fetches(_args: argparse.Namespace) -> int:
    """The weekly fetches (Cloud Scheduler, hosted): for every user with saved keys and every
    portfolio they manage with an account fetched from the source (people who may no longer sign
    in are left out), one fetch job as the app would start it, run here one after another. A
    report that only adds rows is saved; any other waits on Data for the user to confirm. A fetch
    that is busy, or any while a rebuild runs, is skipped. Exits non-zero only when tik itself
    failed (not for keys or a broker's outage: those are on the job rows)."""
    from tik.api import import_queue
    from tik.api.errors import ApiError
    from tik.api.routes.fetches import claim_fetch, run_fetch, scheduled_targets
    from tik.db.models import User

    if not jobs_elsewhere():
        print("scheduled fetches run only hosted; locally use `tik fetch`")
        return 1
    settings = get_settings()
    if not settings.auth.sign_in:  # else everyone would be left out, and the run look fine
        print("scheduled fetches need the app's sign-in settings (TIK_AUTH and its email lists)")
        return 1
    db = _writable_database("fetch")
    if db is None:
        return 1
    failed = 0
    try:
        with db.sessions() as session:
            found = scheduled_targets(session, settings.auth)
            targets = [(u.id, pid, source) for u, pid, source in found]
        for user_id, portfolio_id, source in targets:
            with db.sessions() as session:
                user = session.get_one(User, user_id)
                try:
                    job, created = claim_fetch(session, source, user, portfolio_id)
                except ApiError as e:  # busy, a rebuild, or no longer fetchable: not now
                    print(f"{source} for portfolio {portfolio_id}: skipped ({e.code})")
                    continue
                job_id = job.id
            if not created:
                print(f"{source} for portfolio {portfolio_id}: already running; skipped")
                continue
            run_fetch(db, settings, job_id, source)
            failed += _job_outcome(db, job_id)
        print(f"{len(targets)} scheduled fetch(es) considered")
        return 1 if failed else 0
    finally:
        for thread in import_queue.running_threads():  # the previews a save left due, if read here
            thread.join()
        db.close()


def cmd_job_scheduled_notifications(_args: argparse.Namespace) -> int:
    """The morning's notifications (Cloud Scheduler, hosted; `tik.notify`). Apart from the refresh,
    so a refresh that failed or still runs doesn't stop them. A push service that refuses one is
    not a failure; non-zero only when tik itself failed."""
    from tik import notify, push

    settings = get_settings()
    if push.private_key(settings) is None:
        print("this tik sends no notifications")
        return 0
    db = _writable_database("send notifications")
    if db is None:
        return 1
    try:
        sent, ok = notify.morning(db, settings)
    finally:
        db.close()
    print(f"{sent} notification(s) sent" + ("" if ok else "; something failed"))
    return 0 if ok else 1


def _find_security(session: Session, key: str) -> Security | None:
    """By TASE number, ISIN or symbol; a symbol several securities share (a coin and a fund
    both called BTC) names none of them, and says to use the ISIN."""
    from sqlalchemy import or_, select

    from tik.db.models import Security

    exact = session.scalars(
        select(Security).where(or_(Security.tase_number == key, Security.isin == key))
    ).first()
    if exact is not None:
        return exact
    named = session.scalars(select(Security).where(Security.symbol == key)).all()
    if len(named) > 1:
        print(f"several securities are called {key!r}: use the ISIN or TASE number")
    return named[0] if len(named) == 1 else None


def cmd_ticker(args: argparse.Namespace) -> int:
    from tik.marketdata.edit import set_ticker, ticker_origin
    from tik.marketdata.prices import PriceError
    from tik.marketdata.refresh import held_securities, label

    db = _writable_database("set tickers")
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            if args.key is None:
                notes = {"reports": " (from reports)", "catalog": " (catalog)",
                         "default": " (default)", "found": " (found and checked)"}  # fmt: skip
                for held in held_securities(session):
                    ticker, origin = ticker_origin(session, held)
                    print(f"{label(held)}: {ticker or '(none)'}{notes.get(origin or '', '')}")
                return 0
            security = _find_security(session, args.key)
            if security is None:
                print(f"no security {args.key!r}")
                return 1
            given = (args.ticker or "").strip()
            if args.clear and given:
                print("give a ticker or --clear, not both")
                return 1
            if not args.clear and not given:
                print("give a ticker, or --clear to remove it")
                return 1
            try:
                ticker = set_ticker(session, security, None if args.clear else given)
            except PriceError as e:
                print(e)
                return 1
            session.commit()
            note = f" (from {given})" if ticker and ticker != given.upper() else ""
            print(f"{label(security)}: {ticker or 'ticker cleared'}{note}; "
                  "run `tik refresh-market-data` to fetch its prices")  # fmt: skip
            return 0
    finally:
        db.close()


def _agree(prompt: str) -> bool:
    """A yes/no question on the terminal; no answer (no terminal) is a no."""
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def cmd_price(args: argparse.Namespace) -> int:
    from tik.db.enums import PriceUnit
    from tik.importers.base import ParseError, dmy_date, number
    from tik.marketdata.edit import UnitMismatchError, set_manual_price
    from tik.marketdata.prices import PriceError
    from tik.marketdata.refresh import label

    db = _writable_database("set prices")
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            security = _find_security(session, args.key)
            if security is None:
                print(f"no security {args.key!r}")
                return 1
            if security.currency is None:
                print(f"{label(security)} has no currency yet")
                return 1
            try:
                day = dmy_date(args.date)
                close = number(args.price)
            except (ParseError, ValueError) as e:
                print(e)
                return 1
            if day is None or close is None or close <= 0:
                print("give a date and a positive price")
                return 1
            unit = PriceUnit(args.unit) if args.unit else None
            try:
                try:
                    price = set_manual_price(session, security, day, close, unit, args.yes)
                except UnitMismatchError as e:
                    # Most likely shekels typed as agorot or the reverse: ask, as the drawer does.
                    print(f"{label(security)}: {close} is {e}")
                    if not _agree("store it anyway? [y/N] "):
                        print("not stored")
                        return 1
                    price = set_manual_price(session, security, day, close, unit, confirm=True)
            except PriceError as e:
                print(e)
                return 1
            session.commit()
            print(f"{label(security)}: {close} ({price.unit}) on {day:%d/%m/%Y}, manual")
            return 0
    finally:
        db.close()


def cmd_split(args: argparse.Namespace) -> int:
    from tik.importers.base import ParseError, dmy_date, number
    from tik.marketdata.edit import remove_manual_split, set_manual_split
    from tik.marketdata.prices import PriceError
    from tik.marketdata.refresh import label

    db = _writable_database("record splits")
    if db is None:
        return 1
    try:
        with db.sessions() as session:
            security = _find_security(session, args.key)
            if security is None:
                print(f"no security {args.key!r}")
                return 1
            try:
                day = dmy_date(args.date)
                ratio = number(args.ratio)
            except (ParseError, ValueError) as e:
                print(e)
                return 1
            if day is None or ratio is None:
                print("give a date and a ratio")
                return 1
            try:
                if args.undo:
                    remove_manual_split(session, security, day)
                else:
                    set_manual_split(session, security, day, ratio)
            except PriceError as e:
                print(e)
                return 1
            session.commit()
            if args.undo:
                print(f"{label(security)}: the split on {day:%d/%m/%Y} removed")
            else:
                print(
                    f"{label(security)}: split of {ratio} from {day:%d/%m/%Y}, manual; run "
                    "`tik refresh-market-data` to check Yahoo's prices against yours"
                )
            return 0
    finally:
        db.close()


def cmd_report(args: argparse.Namespace) -> int:
    from datetime import date

    from tik.access import find_portfolio, local_user
    from tik.analytics.flows import View
    from tik.analytics.market import Market
    from tik.analytics.report import (
        allocation_lines,
        checked_accounts,
        costs_lines,
        format_report,
        last_known_values,
        portfolio_report,
        returns_by_security,
        returns_by_year,
        risk_lines,
        settled_daily,
    )
    from tik.db.session import open_database
    from tik.importers.base import ParseError, dmy_date

    try:
        end = dmy_date(args.end) if args.end else date.today()
    except ParseError as e:
        print(f"bad date: {e}; use DD/MM/YYYY")
        return 1
    assert end is not None
    db = open_database(get_settings())
    try:
        with db.sessions() as session:
            portfolio = find_portfolio(session, local_user(session), args.portfolio)
            if portfolio is None:
                print(f"no portfolio named {args.portfolio!r}")
                return 1
            market = Market(session, portfolio.id)
            view = View(args.view)
            group = PortfolioGroup(args.group) if args.group else None
            report = portfolio_report(session, market, portfolio, end, args.currency, view, group)
            loaded, others = checked_accounts(session, portfolio, group)
            daily = settled_daily(report, market)
            risk = risk_lines(report, daily, market)
            lines = ["", *risk] if risk else []
            if args.by == "year":
                lines += ["", *returns_by_year(daily, market, end, args.currency, view)]
            elif args.by == "security":
                lines += ["", *returns_by_security(session, loaded, market, end, args.currency,
                                                   view)]  # fmt: skip
            if args.costs:
                lines += ["", *costs_lines(loaded, market, end, args.currency, others)]
            if args.allocation:
                lines += [
                    "",
                    *allocation_lines(session, report.settled, market, end, args.currency),
                ]
            report.approximate = set(market.approximate)  # the sections' too
            report.last_known = last_known_values(market, report)
            for line in [*format_report(report), *lines]:
                print(line)
            outdated = any(line.outdated for line in report.lines)
            skipped = any(x.startswith("skipped") for x in lines)
            return 1 if report.problems or outdated or skipped else 0
    finally:
        db.close()


SERVE_DIST_ENV = "TIK_SERVE_DIST"  # `tik serve` hands its --dist to its worker processes


def serve_app() -> FastAPI:
    """The app in each process of `tik serve --workers N` (uvicorn starts them and imports this by
    name): the CLI's log formatter, and the frontend build `tik serve` was given. An app that
    can't be made (a configuration error) ends the process as a failed start, its error by type
    only: uvicorn then stops every process instead of starting this one again and again."""
    from tik.logsafe import configure_logging

    configure_logging()
    try:
        return create_app(static_dir=Path(os.environ[SERVE_DIST_ENV]))
    except Exception as e:
        logging.getLogger(__name__).error("the app couldn't start (%s)", type(e).__name__)
        raise SystemExit(STARTUP_FAILURE) from None


def _workers(value: str) -> int:
    try:
        workers = int(value)
    except ValueError:
        workers = 0
    if not 1 <= workers <= 8:
        raise argparse.ArgumentTypeError(f"workers (or TIK_WORKERS) must be 1 to 8, not {value!r}")
    return workers


def _serve_address(host: str) -> tuple[str | None, str | None]:
    """(the address to open in the browser, a hint to print) for `tik serve --host HOST`. The local
    app answers only loopback names and the ones in TIK_ALLOWED_HOSTS (old#633): a wildcard bind
    is opened on loopback (`::` may listen on IPv6 only, so on [::1]), and a bind to another
    address is not opened, with a hint."""
    from tik.config import get_allowed_hosts

    name = host.strip().strip("[]").lower()
    if name in {"0.0.0.0", ""}:
        return "127.0.0.1", None
    if name in {"::", "::1"}:
        return "[::1]", None
    if name in {"127.0.0.1", "localhost"}:
        return name, None
    if get_auth_config().sign_in or name in get_allowed_hosts():
        return (f"[{name}]" if ":" in name else name), None
    if ":" in name:  # TIK_ALLOWED_HOSTS takes host names and IPv4 addresses only
        return None, (
            f"the app refuses requests addressed to {host}; give this computer a name and list "
            "it in TIK_ALLOWED_HOSTS (comma-separated host names)"
        )
    return None, (
        f"the app answers to {host} only if it is listed in TIK_ALLOWED_HOSTS "
        f"(comma-separated host names); otherwise it refuses requests addressed to {host}"
    )


def cmd_serve(args: argparse.Namespace) -> int:
    dist = Path(args.dist)
    if not dist.is_dir():
        print(f"frontend build not found at {dist}; run `just build` first")
        return 1
    try:  # the app checks its settings too, but its log shows an error by type only
        task_runner()
        storage_backend()
        if args.workers > 1 and tasks_in_process():
            print(
                "more than one worker only hosted, where jobs run apart from the app (TIK_TASK_JOB)"
            )
            return 1
        auth = get_auth_config()
        get_hosting_note(auth)
        connector_enabled(auth)
        check_listen_address(args.host)
    except ConfigError as e:
        print(e)
        return 1
    shown, hint = _serve_address(args.host)
    if hint:
        print(hint)
    if args.open and shown is not None:
        webbrowser.open(f"http://{shown}:{args.port}/")
    if args.workers == 1:
        uvicorn.run(
            create_app(static_dir=dist), host=args.host, port=args.port, log_config=None
        )  # logs: tik.logsafe
        return 0
    # Several processes (hosted, old#558): Python runs one thread's code at a time, so a page's
    # requests computing at once share one CPU unless they are in separate processes.
    os.environ[SERVE_DIST_ENV] = str(dist.resolve())
    # What `uvicorn.run` does for workers, kept here to learn how they ended: the port opens before
    # any process has started the app, and a start that failed (`serve_app`, the lifespan's
    # checks) stops them all; then `tik serve` fails too, rather than ending as if stopped.
    # `Multiprocess` and its `processes` aren't a documented API:
    # test_serve_fails_with_uvicorns_own_supervisor runs the real ones.
    config = uvicorn.Config(
        "tik.cli:serve_app",
        factory=True,
        workers=args.workers,
        host=args.host,
        port=args.port,
        log_config=None,
    )
    supervisor = Multiprocess(config, sockets=[config.bind_socket()])
    supervisor.run()
    if any(p.exitcode == STARTUP_FAILURE for p in supervisor.processes):
        print("the app couldn't start")
        return STARTUP_FAILURE
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tik")
    sub = parser.add_subparsers(dest="command", required=True)

    p_openapi = sub.add_parser("openapi", help="print the OpenAPI schema as JSON")
    p_openapi.add_argument("-o", "--output", help="write to file instead of stdout")
    p_openapi.set_defaults(func=cmd_openapi)

    p_migrate = sub.add_parser("migrate", help="upgrade the DB schema and sync seed data")
    p_migrate.add_argument(
        "--grant-app-role",
        action="store_true",
        help="on Postgres, also create or update the app's role from TIK_APP_DB_URL "
        "(data access only, no schema changes)",
    )
    p_migrate.set_defaults(func=cmd_migrate)

    p_fetch = sub.add_parser(
        "fetch", help="fetch an account's full history through its API, then import it"
    )
    p_fetch.add_argument("source", choices=["kraken", "ibkr"], help="where from")
    p_fetch.add_argument("--portfolio", required=True, help="portfolio name")
    p_fetch.add_argument("-y", "--yes", action="store_true", help="accept defaults, no prompts")
    p_fetch.set_defaults(func=cmd_fetch)

    p_import = sub.add_parser(
        "import", help="import broker reports (or a price file from Maya or TASE), with approval"
    )
    p_import.add_argument("files", nargs="+", help="report files")
    p_import.add_argument(
        "--portfolio", help="portfolio name (not needed when every file is a track file)"
    )
    p_import.add_argument("--account", type=int, help="assign every file to this account id")
    p_import.add_argument("--period", nargs=2, metavar=("FROM", "TO"), help="DD/MM/YYYY DD/MM/YYYY")
    p_import.add_argument("--as-of", help="holdings date when the report has none (DD/MM/YYYY)")
    p_import.add_argument("-y", "--yes", action="store_true", help="accept defaults, no prompts")
    p_import.set_defaults(func=cmd_import)

    p_health = sub.add_parser("health", help="coverage, start dates and completeness per account")
    p_health.add_argument("--portfolio", required=True, help="portfolio name")
    p_health.set_defaults(func=cmd_health)

    p_transfers = sub.add_parser("transfers", help="suggest or confirm transfers between accounts")
    p_transfers.add_argument("--portfolio", required=True, help="portfolio name")
    p_transfers.add_argument("--confirm", nargs=2, type=int, metavar=("OUT_ID", "IN_ID"))
    p_transfers.add_argument(
        "--arrival",
        nargs=2,
        type=int,
        metavar=("OUT_ID", "ACCOUNT_ID"),
        help="add the arrival of a transfer that only its sender reported",
    )
    p_transfers.add_argument(
        "--outcome",
        nargs=2,
        metavar=("OUT_ID", "OUTCOME"),
        help="what happened to a transfer's units no account received (not_a_transfer: a cash "
        "withdrawal that wasn't a move between your accounts): "
        + "|".join(o.value for o in TransferOutcome),
    )
    p_transfers.add_argument(
        "--deposit",
        type=int,
        metavar="IN_ID",
        help="with --outcome not_a_transfer: the deposit it is answered for (without it, the "
        "answer covers every deposit)",
    )
    p_transfers.add_argument(
        "--undo", type=int, metavar="OUT_ID", help="undo the pair, arrival or outcome of a transfer"
    )

    p_transfers.set_defaults(func=cmd_transfers)

    p_manual = sub.add_parser(
        "manual-template", help="write an example manual history file (CSV) to fill in"
    )
    p_manual.add_argument("file", help="where to write it, e.g. otsar_before_2024.csv")
    p_manual.add_argument("--property", action="store_true", help="for a property's rent and costs")
    p_manual.set_defaults(func=cmd_manual_template)

    p_quiet = sub.add_parser(
        "quiet", help="list or confirm days with no transactions before a holdings report"
    )
    p_quiet.add_argument("--portfolio", required=True, help="portfolio name")
    p_quiet.add_argument("--confirm", type=int, metavar="ACCOUNT_ID")
    p_quiet.add_argument("--undo", type=int, metavar="QUIET_ID", help="undo a confirmed period")
    p_quiet.set_defaults(func=cmd_quiet)

    p_shared = sub.add_parser(
        "shared-history", help="list or restore the track months a track file replaced"
    )
    p_shared.add_argument("action", choices=["list", "restore"])
    p_shared.add_argument("--file", help="the file's sha256, as list shows it (restore)")
    p_shared.add_argument("--undo", action="store_true", help="put back what a restore displaced")
    p_shared.set_defaults(func=cmd_shared_history)

    p_refresh = sub.add_parser("refresh-market-data", help="fetch new FX rates and CPI values")
    p_refresh.add_argument("--funds", action="store_true",
                           help="only the Israeli funds' and bonds' prices, from Funder, into the "
                                "configured "
                                "database (never migrates it; not when hosted)")  # fmt: skip
    p_refresh.set_defaults(func=cmd_refresh_market_data)

    p_ticker = sub.add_parser("ticker", help="list or set the price ticker of each security")
    p_ticker.add_argument("key", nargs="?", help="security number (or crypto symbol)")
    p_ticker.add_argument("ticker", nargs="?", help='Yahoo or Google Finance ticker, or "funder"')
    p_ticker.add_argument("--clear", action="store_true", help="remove the ticker")
    p_ticker.set_defaults(func=cmd_ticker)

    p_price = sub.add_parser("price", help="enter a manual price for a security")
    p_price.add_argument("key", help="security number (or crypto symbol)")
    p_price.add_argument("date", help="DD/MM/YYYY")
    p_price.add_argument("price")
    p_price.add_argument("--unit", choices=["agorot", "major", "crypto"],
                         help="default: the unit the security's reports use")  # fmt: skip
    p_price.add_argument("-y", "--yes", action="store_true",
                         help="store it even if over 20x off the nearest stored price")  # fmt: skip
    p_price.set_defaults(func=cmd_price)

    p_split = sub.add_parser(
        "split", help="record (or --undo) a stock split Yahoo doesn't list, by hand"
    )
    p_split.add_argument("key", help="TASE number, ISIN or symbol")
    p_split.add_argument("date", help="DD/MM/YYYY, the first day trading at the new terms")
    p_split.add_argument("ratio", help="new units per old one: 100 for 1:100, 0.1 for 10:1 reverse")
    p_split.add_argument("--undo", action="store_true", help="remove the split recorded by hand")
    p_split.set_defaults(func=cmd_split)

    p_report = sub.add_parser("report", help="value and returns per account and in total")
    p_report.add_argument("--portfolio", required=True, help="portfolio name")
    p_report.add_argument("--end", help="as of this date (DD/MM/YYYY); default today")
    p_report.add_argument("--currency", choices=["ILS", "USD"], default="ILS")
    p_report.add_argument("--view", choices=["net", "pre_tax", "gross_of_fees"], default="net")
    p_report.add_argument("--by", choices=["year", "security"],
                          help="also MWR and TWR per calendar year, or per security")  # fmt: skip
    p_report.add_argument("--costs", action="store_true", help="also costs per account and year")
    p_report.add_argument("--allocation", action="store_true",
                          help="also value by account, currency and security")  # fmt: skip
    p_report.add_argument("--group", choices=[g.value for g in PortfolioGroup],
                          help="only one portfolio group's accounts")  # fmt: skip
    p_report.set_defaults(func=cmd_report)

    p_accounts = sub.add_parser(
        "accounts", help="list accounts, rename one, or change its settings"
    )
    p_accounts.add_argument("--portfolio", required=True, help="portfolio name")
    p_accounts.add_argument("account", nargs="?", type=int, help="the account's id (see the list)")
    p_accounts.add_argument("--name", help="a new name")
    p_accounts.add_argument("--group", choices=[*(g.value for g in PortfolioGroup), "default"],
                            help="the total it counts in; 'default' follows its kind")  # fmt: skip
    p_accounts.add_argument("--cadence", choices=[*(c.value for c in ReportCadence), "default"],
                            help="the report expected; 'default' follows its source")  # fmt: skip
    p_accounts.add_argument("--auto-save", choices=["on", "off"],
                            help="for an account tik fetches: save a fetched report that only "
                            "adds rows without asking (on unless set to off)")  # fmt: skip
    p_accounts.set_defaults(func=cmd_accounts)

    p_property = sub.add_parser(
        "property",
        help="list properties, add one, enter what one was worth on a day, or its block and parcel",
    )
    p_property.add_argument("action", nargs="?", choices=["list", "add", "value", "parcel"],
                            default="list")  # fmt: skip
    p_property.add_argument("target", nargs="?",
                            help="add: its name; value, parcel: its id (see the list)")  # fmt: skip
    p_property.add_argument("--portfolio", required=True, help="portfolio name")
    p_property.add_argument("--date", help="DD/MM/YYYY: the day of the purchase or the value")
    p_property.add_argument("--month-only", action="store_true",
                            help="only the month is known: kept as its first day")  # fmt: skip
    p_property.add_argument("--amount", help="in the country's currency")
    p_property.add_argument("--kind", choices=["purchase", "known_value", "appraisal",
                                               "comparable_sales", "tax_assessment"],
                            help="default: purchase to add, appraisal for a value")  # fmt: skip
    p_property.add_argument("--country", choices=["IL", "US"], help="add: where it is")
    p_property.add_argument("--city", help="add: in Israel it chooses the index")
    p_property.add_argument("--use", choices=["rented", "lived_in"], help="add: how it is used")
    p_property.add_argument("--index", help="add: the index that carries its value, such as "
                            "cbs:60400 or fhfa:19100, or none (default: the city's)")  # fmt: skip
    p_property.add_argument("--parcel", help="add, parcel: in Israel, its block, parcel and "
                            "sub-parcel (gush, helka, tat helka), such as 10001-20-3, from the "
                            "purchase contract or a land-registry extract; the sub-parcel may be "
                            "left out; none: remove them")  # fmt: skip
    p_property.set_defaults(func=cmd_property)

    p_members = sub.add_parser(
        "members",
        help="who may open a portfolio: add, list or remove a member by email; or unlink a "
        "person's sign-in account, to move them to another provider",
    )
    p_members.add_argument("action", choices=["add", "list", "remove", "unlink"])
    p_members.add_argument("email", nargs="?", help="the person's email (add, remove, unlink)")
    p_members.add_argument("--portfolio", help="portfolio name (add, list, remove)")
    p_members.add_argument("--role", choices=[r.value for r in Role], default=None,
                           help="manage (import, change) or view (add)")  # fmt: skip
    p_members.add_argument(
        "--all", action="store_true", help="everyone who signed in, at any provider (unlink)"
    )
    p_members.add_argument("-y", "--yes", action="store_true", help="don't ask first (unlink)")
    p_members.set_defaults(func=cmd_members)

    p_rebuild = sub.add_parser(
        "rebuild", help="read every import and price file again from the raw files"
    )
    p_rebuild.add_argument("-y", "--yes", action="store_true", help="don't ask first")
    p_rebuild.set_defaults(func=cmd_rebuild)

    p_demo = sub.add_parser("demo", help="the demo portfolio: invented data to show tik with")
    demo_sub = p_demo.add_subparsers(dest="demo_command", required=True)
    p_demo_build = demo_sub.add_parser(
        "build", help="build it, or replace it with a new one that ends today"
    )
    p_demo_build.set_defaults(func=cmd_demo_build)

    p_copy = sub.add_parser(
        "copy-db",
        help="one-off launch: copy the local database and raw files into an empty hosted one",
    )
    p_copy.add_argument("--source", help="the local tik.db (at this version's schema)")
    p_copy.add_argument("--raw-dir", help="the local raw/ folder")
    p_copy.add_argument(
        "--from-bucket-prefix",
        help="read tik.db and raw/ from this prefix of TIK_RAW_BUCKET (the Cloud Run Job)",
    )
    p_copy.add_argument(
        "--fetched-by",
        metavar="EMAIL",
        help="a hosted user who has already signed in: the owner of the fetched imports "
        "(their accounts stay fetchable by that user's keys)",
    )
    p_copy.set_defaults(func=cmd_copy_db)

    p_backup = sub.add_parser(
        "backup", help="dump the hosted database to the backups bucket (a Cloud Run Job)"
    )
    p_backup.set_defaults(func=cmd_backup)

    p_job = sub.add_parser("job", help="run a long task as a job (hosted: a Cloud Run Job)")
    job_sub = p_job.add_subparsers(dest="job_command", required=True)
    p_job_run = job_sub.add_parser("run", help="run the pending job with this id")
    p_job_run.add_argument("job_id", type=int)
    p_job_run.set_defaults(func=cmd_job_run)
    p_job_sched = job_sub.add_parser("scheduled-refresh", help="the daily market data refresh")
    p_job_sched.set_defaults(func=cmd_job_scheduled_refresh)
    p_job_imports = job_sub.add_parser(
        "scheduled-imports", help="the sweep of the import queue (files waiting, previews due)"
    )
    p_job_imports.set_defaults(func=cmd_job_scheduled_imports)
    p_job_fetches = job_sub.add_parser("scheduled-fetches", help="the weekly Kraken/IBKR fetches")
    p_job_fetches.set_defaults(func=cmd_job_scheduled_fetches)
    p_job_notify = job_sub.add_parser(
        "scheduled-notifications", help="the morning's notifications to people's devices"
    )
    p_job_notify.set_defaults(func=cmd_job_scheduled_notifications)

    p_job_demo = job_sub.add_parser(
        "demo-build", help="the demo portfolio, rebuilt to end today (weekly, or after a deploy)"
    )
    p_job_demo.set_defaults(func=cmd_job_demo_build)

    from tik.cli_feedback import register as register_feedback

    register_feedback(sub)

    p_serve = sub.add_parser("serve", help="serve the API and the built frontend")
    p_serve.add_argument(
        "--host",
        default="127.0.0.1",
        help="the address to listen on; the app answers only 127.0.0.1, localhost and [::1], "
        "plus the host names listed in TIK_ALLOWED_HOSTS. An address other computers can reach "
        "is refused unless TIK_MODE=server, or TIK_ALLOW_NETWORK=1 (there is no sign-in locally)",
    )
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--dist", default=str(DEFAULT_DIST))
    p_serve.add_argument("--open", action=argparse.BooleanOptionalAction, default=True)
    p_serve.add_argument(
        "--workers",
        type=_workers,
        default=os.environ.get("TIK_WORKERS", "1"),
        help="processes serving requests (default: TIK_WORKERS, else 1); more than one only "
        "where long tasks run apart from the app (TIK_TASK_JOB set): otherwise the import queue, "
        "the refresh and the jobs run in its one process",
    )
    p_serve.set_defaults(func=cmd_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    from tik.access import AmbiguousPortfolioError
    from tik.logsafe import configure_logging

    configure_logging()
    args = build_parser().parse_args(argv)
    try:
        result: int = args.func(args)
    except AmbiguousPortfolioError as e:
        print(f"{e}; rename one first")
        return 1
    return result
