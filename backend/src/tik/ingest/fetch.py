"""Fetching an account's history through its broker's API: what `tik fetch` and the app's
"Fetch now" button share. Locally the keys come from the environment, else the repo's gitignored
`.env`; hosted, the signed-in user's own keys (`tik.user_keys`) are passed in. Nothing here (nor
any message) ever includes one."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.access import lock_portfolio, role_in
from tik.config import REPO_ROOT
from tik.db.enums import ImportStatus, Institution, Role
from tik.db.models import Account, Import, Portfolio, User
from tik.ingest.added_rows import is_sent
from tik.ingest.kraken_api import read_env
from tik.ingest.runs import not_ready
from tik.ingest.staging import FETCHED, FETCHED_BY, ImportService, Preview
from tik.user_keys import stored, uses_stored_keys

SOURCES = ("kraken", "ibkr")
# The environment variables each source needs: names only, safe to show.
KEY_NAMES = {
    "kraken": ("KRAKEN_API_KEY", "KRAKEN_PRIVATE_KEY"),
    "ibkr": ("IBKR_FLEX_TOKEN", "IBKR_FLEX_QUERY_ID"),
}


ENV_FILE = REPO_ROOT / ".env"  # the keys' fallback when the environment lacks them

# Imports from before the flag (`summary_json["fetched"]`, set by every fetch since) are
# recognised by the names tik gave them (`kraken_api.to_export`, `ibkr_api.file_name`). Only a
# fallback for an import without the key: Kraken's own CSV export shares the name's pattern, which
# is why the flag exists. The keys belong to no portfolio, so only an account that a fetched report
# was imported into (by `tik fetch` or the app) may fetch again.
FETCHED_NAMES = {
    Institution.KRAKEN: re.compile(r"kraken-spot-ledgers-\d{4}-\d\d-\d\d-\d{4}-\d\d-\d\d\.csv"),
    Institution.IBKR: re.compile(r"ibkr-flex-.+\.xml"),
}


def was_fetched(name: str, summary: dict[str, Any] | None, institution: Institution) -> bool:
    """Whether the import is a report tik fetched: by its flag, else (no flag: before it
    existed) by its file name."""
    if summary is not None and FETCHED in summary:  # None: an upload, never fetched
        return bool(summary[FETCHED] == institution.value)
    pattern = FETCHED_NAMES.get(institution)
    return pattern is not None and pattern.fullmatch(name) is not None


def fetchable(
    session: Session, account_id: int, institution: Institution, user_id: int | None = None
) -> bool:
    """Whether a report tik fetched is committed in the account. Hosted (`user_id`): one that
    this user's keys fetched (`fetched_by`), so another manager's keys never pull their ledger
    into an account the first one connected; an import without `fetched_by` is nobody's."""
    rows = session.execute(
        select(Import.file_name, Import.summary_json).where(
            Import.account_id == account_id, Import.status == ImportStatus.COMMITTED
        )
    )
    return any(
        was_fetched(name, summary, institution)
        and (user_id is None or (summary or {}).get(FETCHED_BY) == user_id)
        for name, summary in rows
    )


def has_api(institution: Institution) -> bool:
    """Whether tik fetches the institution's reports itself, through its API."""
    return institution.value in SOURCES


def auto_saves(session: Session, imp: Import, user_id: int | None = None) -> bool:
    """Whether a staged file may be saved without a click: a report tik fetched (with this user's
    keys, hosted), for an account whose switch is on and that such a report was saved into
    before. So never an upload, nor an account's first connection, which picks the account, nor
    one that an assistant asked for, whoever fetches the same report again."""
    summary = imp.summary_json or {}
    if is_sent(imp):
        return False
    if imp.institution is None or summary.get(FETCHED) != imp.institution.value:
        return False
    if summary.get(FETCHED_BY) != user_id or imp.account_id is None:
        return False
    account = session.get(Account, imp.account_id)
    return (
        account is not None
        and account.auto_save_fetches
        and fetchable(session, account.id, imp.institution, user_id)
    )


def save_if_ready(
    service: ImportService, import_id: int, user_id: int | None = None
) -> Preview | None:
    """Save a fetched report that only adds to what is stored, as an approved one is saved: under
    the portfolio's lock, previewed live, after a backup. None, with nothing written, when it
    isn't one to save alone (`auto_saves`) or isn't ready (`not_ready`): it stays staged.
    The caller has committed the staged file, and commits this or rolls it back."""
    session = service.session
    session.flush()
    lock_portfolio(session, session.get_one(Portfolio, service.portfolio_id))
    session.expire_all()  # what was read before the lock may have changed since
    imp = session.get(Import, import_id)
    if imp is None or imp.status is not ImportStatus.STAGED or imp.commit_run_id is not None:
        return None  # saved, discarded or approved meanwhile
    if not auto_saves(session, imp, user_id):
        return None
    preview = service.preview(import_id)
    if not_ready(imp, preview) is not None:
        return None
    return service.commit(import_id, seen=preview.token)


def configured(source: str, env_file: Path | None = None) -> bool:
    """Whether the source's keys are set on this server (never the keys themselves)."""
    names = KEY_NAMES[source]
    return all(read_env(env_file or ENV_FILE, names).values())


def may_fetch_hosted(session: Session, user: User, portfolio_id: int, source: str) -> bool:
    """Hosted: whether the signed-in user may fetch into the portfolio with their own keys: they
    have saved keys for the source and manage the portfolio (a viewer, or someone who doesn't
    see it, never pulls a ledger into it)."""
    return role_in(session, user, portfolio_id) is Role.MANAGE and source in stored(
        session, user.id
    )


def can_fetch(session: Session, account: Account, user: User | None) -> bool:
    """Whether the user may fetch the account's report again. Hosted: only with their own keys, into
    a portfolio they manage, and an account their keys fetched (another manager's fetch is theirs
    to repeat)."""
    if user is not None and uses_stored_keys(user):
        return fetchable(session, account.id, account.institution, user.id) and may_fetch_hosted(
            session, user, account.portfolio_id, account.institution.value
        )
    return fetchable(session, account.id, account.institution)


# Failures the UI words itself, by the broker's code. IBKR's own reason comes before
# the HTTP status it came with. The first three are about the saved token.
TOKEN_REASONS = {
    "ibkr:1012": "token_expired",
    "ibkr:1013": "token_ip",
    "ibkr:1015": "token_invalid",
}
REASONS = {**TOKEN_REASONS, "http:403": "fetch_refused"}  # a 403 only without an IBKR code


class FetchError(RuntimeError):
    """The fetch failed; the message is safe to show. `codes` are the broker's own error codes
    (or the type of what failed), all the error log keeps of it."""

    def __init__(self, message: str, codes: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.codes = codes

    @property
    def reason(self) -> str:
        """The job's error code: why it failed where tik knows, else `fetch_failed`."""
        ibkr = [c for c in self.codes if c.startswith("ibkr:")]
        known = ibkr or self.codes
        return next((REASONS[c] for c in known if c in REASONS), "fetch_failed")


def _failed(e: Exception) -> FetchError:
    codes = tuple(getattr(e, "codes", ())) or (f"type:{type(e).__name__}",)
    return FetchError(str(e), codes)


class MissingKeysError(FetchError):
    """The source's keys aren't set; `names` are the variables to set (none hosted, where the
    user adds them in Settings)."""

    def __init__(self, source: str, message: str, *, hosted: bool = False) -> None:
        super().__init__(message)
        self.names: tuple[str, ...] = () if hosted else KEY_NAMES[source]


def fetch_report(
    source: str,
    say: Callable[[str], None] = lambda _line: None,
    env_file: Path | None = None,
    keys: dict[str, str] | None = None,
) -> tuple[str, bytes]:
    """The source's full report as (file name, bytes), ready to import like an export. `keys`
    (the user's stored fields, hosted) are used instead of the environment and `.env`."""
    env = env_file or ENV_FILE
    if source == "kraken":
        return _kraken(env, say, keys)
    if source == "ibkr":
        return _ibkr(env, say, keys)
    raise FetchError(f"unknown source {source!r}")


def _kraken(
    env: Path, say: Callable[[str], None], keys: dict[str, str] | None
) -> tuple[str, bytes]:
    from datetime import datetime

    from tik.importers.kraken import LOCAL_TZ
    from tik.ingest.kraken_api import (
        KrakenApiError,
        fetch_ledger,
        read_keys,
        signed_post,
        to_export,
    )

    try:
        key, secret = (keys["api_key"], keys["private_key"]) if keys else read_keys(env)
    except (KrakenApiError, OSError, ValueError) as e:
        raise MissingKeysError("kraken", str(e)) from None
    try:
        say("fetching the Kraken ledger (a few seconds per 50 entries)...")
        entries = fetch_ledger(signed_post(key, secret))
        name, text = to_export(entries, datetime.now(LOCAL_TZ).date())
    except (KrakenApiError, OSError, KeyError, ValueError) as e:  # never includes the key
        raise _failed(e) from None
    say(f"{len(entries)} entries")
    return name, text.encode()


def _ibkr(env: Path, say: Callable[[str], None], keys: dict[str, str] | None) -> tuple[str, bytes]:
    from tik.ingest.ibkr_api import IbkrApiError, fetch_statement, file_name, read_keys

    try:
        token, query_id = (keys["flex_token"], keys["query_id"]) if keys else read_keys(env)
    except (IbkrApiError, OSError, ValueError) as e:
        raise MissingKeysError("ibkr", str(e)) from None
    try:
        say("fetching the Interactive Brokers Flex report (up to a minute)...")
        report = fetch_statement(token, query_id)
        return file_name(report), report
    except (IbkrApiError, OSError, ValueError) as e:  # never includes the token
        raise _failed(e) from None
