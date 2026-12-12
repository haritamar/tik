"""Linking a pension account to its investment track (the regulator's public monthly returns).

A pension account is invested in one track (a `PensionTrack` of the Pensia-net dataset), which
its yearly reports name on a `מסלול ההשקעה` line. The name never equals the dataset's exactly
(spacing, dashes, `S&P` written `S1;P`), so tik suggests the track whose words overlap the
report's most, within the same managing company and fund type, and the user confirms it or picks
another; it is never linked silently. See `reconcile/track_estimate.py` for what a link is for.

- **One track per account.** Accounts may change tracks, but only the stretch after the latest
  report is estimated, so only the track the latest yearly report names matters.
- **Candidates**: the Pensia-net tracks of the account's company (a whole word of the managing
  corporation: `Institution.track_company`) and fund type (the classification: `חדשות` is a
  comprehensive pension fund, `כלליות` a supplementary one; the type comes from the latest
  report's fund name).
- **The suggestion** (`best_track`): the unique candidate with the most words in common with the
  report's name (then the fewest words the report doesn't have), or none when tied or nothing is
  shared.
- **The question** is open when never answered, or when a newer yearly report names a track whose
  best match is another than the linked one (the words of the name at answer time are kept as the
  basis; the old link stays in force until answered). "None of these" is an answer too.
- An account whose latest report closes at zero gets no estimate and no question.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.config import Settings
from tik.db.backup import backup_database
from tik.db.enums import TrackDataset
from tik.db.models import Account, Import, PensionTrack, PensionTrackMonth
from tik.importers.phoenix import TRACK_REPORTS
from tik.reconcile.track_estimate import TrackEstimate, derive_track_estimates, track_estimate
from tik.reconcile.unreported import _live_reports
from tik.text import normalize_text, track_label

FundType = Literal["comprehensive", "supplementary"]
CENT = Decimal("0.01")
# The words of a fund type in a report's fund name, and of its classification in the dataset.
REPORT_TYPES: dict[str, FundType] = {"מקיפה": "comprehensive", "משלימה": "supplementary"}
CLASSIFICATION_TYPES: dict[str, FundType] = {"חדשות": "comprehensive", "כלליות": "supplementary"}
STOP_WORDS = frozenset(
    {"מסלול", "מסלולי", "השקעה", "ההשקעה", "קרן", "פנסיה", "מקיפה", "משלימה", "חדשה"}
)
_SPLIT = re.compile("[\\s\\-\u2013\u2014\u05be/(),.:\"']+")  # spaces, dashes and punctuation


class TrackLinkError(ValueError):
    """An answer that can't be recorded; `code` says why (`not_a_pension`, `track_not_candidate`,
    `no_track_data`, `not_answered`)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Candidate:
    track_id: int
    name: str | None
    last_month: date | None  # the last month with a return


@dataclass
class TrackLink:
    account_id: int
    fund_type: FundType
    report_name: str | None
    report_year: int | None
    suggested_id: int | None
    linked_id: int | None
    answered: bool
    open: bool
    candidates: list[Candidate] = field(default_factory=list)  # suggested first, then by name
    estimate: TrackEstimate | None = None


def track_words(name: str, company: str | None = None) -> set[str]:
    """A track name's words, for comparing a report's wording with the dataset's: lower-case,
    `1;` between letters read as `&` (the dataset writes `S&P` as `S1;P`), split at spaces,
    dashes and punctuation, without one-letter words and the words every track has."""
    text = normalize_text(name).replace('בע"מ', " ")
    text = track_label(text).lower()
    stop = STOP_WORDS | ({company} if company else set())
    return {w for w in _SPLIT.split(text) if len(w) > 1 and w not in stop}


def best_track(
    name: str | None, tracks: list[tuple[int, str | None]], company: str | None = None
) -> int | None:
    """The one track whose words overlap `name`'s the most (ties on the overlap are broken by
    the fewest words the report's name lacks); None when two tie or nothing is shared."""
    if not name:
        return None
    words = track_words(name, company)
    scored = []
    for track_id, track_name in tracks:
        own = track_words(track_name or "", company)
        scored.append(((len(words & own), -len(own - words)), track_id))
    if not scored:
        return None
    top = max(score for score, _ in scored)
    winners = [track_id for score, track_id in scored if score == top]
    return winners[0] if top[0] > 0 and len(winners) == 1 else None


def _basis(name: str | None, company: str | None) -> str:
    return " ".join(sorted(track_words(name, company))) if name else ""


def fund_type(session: Session, account: Account) -> FundType | None:
    """The account's fund type, from the fund name its latest report states."""
    for imp in sorted(
        _live_reports(session, account.id), key=lambda i: (i.period_to, i.id), reverse=True
    ):
        name = (imp.summary_json or {}).get("account_name") or ""
        for word, kind in REPORT_TYPES.items():
            if word in name.split():
                return kind
    return None


def candidates(session: Session, account: Account, kind: FundType | None = None) -> list[Candidate]:
    """The tracks the account may be linked to: its company's and fund type's, by name."""
    company = account.institution.track_company
    kind = kind or fund_type(session, account)
    if company is None or kind is None:
        return []
    found = []
    for track in session.scalars(
        select(PensionTrack).where(PensionTrack.dataset == TrackDataset.PENSIA)
    ):
        classes = {CLASSIFICATION_TYPES.get(w) for w in (track.classification or "").split()}
        if company in (track.managing_corporation or "").split() and kind in classes:
            found.append(track)
    out = []
    for track in found:
        months = [
            m.month
            for m in session.scalars(
                select(PensionTrackMonth).where(
                    PensionTrackMonth.track_id == track.track_id,
                    PensionTrackMonth.monthly_return_pct.is_not(None),
                )
            )
        ]
        out.append(Candidate(track.track_id, track.label, max(months) if months else None))
    return sorted(out, key=lambda c: (c.name is None, c.name or "", c.track_id))


def latest_yearly(session: Session, account: Account) -> Import | None:
    """The committed yearly report with the latest period that still holds rows."""
    yearly = [
        i
        for i in _live_reports(session, account.id)
        if (i.parser_version or "").startswith(TRACK_REPORTS)
    ]
    return max(yearly, key=lambda i: (i.period_to, i.id), default=None)


def closes_empty(session: Session, account: Account) -> bool:
    reports = _live_reports(session, account.id)
    if not reports:
        return True
    latest = max(reports, key=lambda i: (i.period_to, i.period_from, i.id))
    statement = (latest.summary_json or {})["statement"]
    slack = Decimal(1) if statement.get("rounded") else CENT
    return abs(Decimal(statement["closing"])) <= slack


def track_links(session: Session, portfolio_id: int) -> list[TrackLink]:
    """A link (answered or not) for each pension account with candidates and a fund that isn't
    empty; `open` ones are the questions to ask."""
    out = []
    for account in session.scalars(
        select(Account).where(Account.portfolio_id == portfolio_id).order_by(Account.id)
    ):
        if not account.institution.is_pension or closes_empty(session, account):
            continue
        kind = fund_type(session, account)
        found = candidates(session, account, kind)
        if kind is None or not found:
            continue
        company = account.institution.track_company
        yearly = latest_yearly(session, account)
        name = (yearly.summary_json or {}).get("track_name") if yearly else None
        suggested = best_track(name, [(c.track_id, c.name) for c in found], company)
        answered = account.pension_track_answered_at is not None
        linked = account.pension_track_id
        reask = (
            answered
            and _basis(name, company) != (account.pension_track_basis or "")
            and suggested is not None
            and suggested != linked
        )
        found.sort(key=lambda c: c.track_id != suggested)  # stable: suggested first
        out.append(
            TrackLink(
                account_id=account.id,
                fund_type=kind,
                report_name=name,
                report_year=yearly.period_to.year if yearly and yearly.period_to else None,
                suggested_id=suggested,
                linked_id=linked,
                answered=answered,
                open=not answered or reask,
                candidates=found,
                estimate=track_estimate(session, account.id),
            )
        )
    return out


def answer_track(
    session: Session,
    settings: Settings,
    portfolio_id: int,
    account_id: int,
    track_id: int | None,
) -> None:
    """Record the answer for an account (`track_id` None is "none of these"), then derive the
    estimates. Raises TrackLinkError."""
    account = session.get(Account, account_id)
    if account is None or account.portfolio_id != portfolio_id:
        raise ValueError("account not found")
    if not account.institution.is_pension:
        raise TrackLinkError("not_a_pension", "only a pension account has an investment track")
    if track_id is not None:
        if track_id not in {c.track_id for c in candidates(session, account)}:
            raise TrackLinkError(
                "track_not_candidate", "that track isn't one of the account's candidates"
            )
        if not session.scalars(
            select(PensionTrackMonth).where(
                PensionTrackMonth.track_id == track_id,
                PensionTrackMonth.monthly_return_pct.is_not(None),
            )
        ).first():
            raise TrackLinkError("no_track_data", "that track has no monthly returns stored")
    backup_database(session, settings, "answer")
    yearly = latest_yearly(session, account)
    name = (yearly.summary_json or {}).get("track_name") if yearly else None
    account.pension_track_id = track_id
    account.pension_track_answered_at = datetime.now(UTC)
    account.pension_track_basis = _basis(name, account.institution.track_company)
    session.flush()
    derive_track_estimates(session, portfolio_id)


def undo_track_answer(
    session: Session, settings: Settings, portfolio_id: int, account_id: int
) -> None:
    """Take the answer back (the question returns), and the estimates with it."""
    account = session.get(Account, account_id)
    if account is None or account.portfolio_id != portfolio_id:
        raise ValueError("account not found")
    if account.pension_track_answered_at is None:
        raise TrackLinkError("not_answered", "the account's track hasn't been answered")
    backup_database(session, settings, "answer")
    account.pension_track_id = None
    account.pension_track_answered_at = None
    account.pension_track_basis = None
    session.flush()
    derive_track_estimates(session, portfolio_id)
