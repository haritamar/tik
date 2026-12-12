"""Data's suggestion to add the pension track files: what each pension account misses to be looked
through by its track's asset mix, and the steps that are left for it. Reads the DB only; never
blocks anything and is not an open question (see docs/plan/18-pension-and-gemel-tracks.md)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics import pension_mix
from tik.db.enums import AccountKind, TrackDataset
from tik.db.models import Account, PensionTrack, PensionTrackMix
from tik.notes import Note
from tik.reconcile.track_link import TrackLink, closes_empty, fund_type, latest_yearly, track_links

# Where the files are downloaded by hand; tik never fetches them (old#239). The list of tracks with
# their returns (the CSV for 2024 to today), and the asset mix (XML).
TRACKS_URL = "https://data.gov.il/he/datasets/cma/pensia-net"
PENSIA_NET_URL = "https://pensyanet.cma.gov.il/"

# In the order they are done: add the CSV; answer which track the account is in (again, after
# "none of these"); add the asset mix.
TrackStep = Literal["tracks_csv", "answer", "answer_again", "mix"]


@dataclass(frozen=True)
class TrackFileSuggestion:
    account_id: int
    note: Note  # what the account misses
    steps: list[TrackStep]  # what is left to do for it, in order
    track_id: int | None = None  # the linked track
    track_name: str | None = None
    report_track: str | None = None  # not linked: the track its latest yearly report names


def _company_has_tracks(session: Session, account: Account) -> bool:
    """Any Pensia-net track of the account's company is stored (whatever its fund type). Only the
    CSV names the company: a track known from the asset mix alone doesn't count."""
    company = account.institution.track_company
    return company is not None and any(
        company in (name or "").split()
        for name in session.scalars(
            select(PensionTrack.managing_corporation).where(
                PensionTrack.dataset == TrackDataset.PENSIA
            )
        )
    )


def _mix_awaits(session: Session, link: TrackLink, today: date) -> bool:
    """The asset mix is already there for the track the open question suggests (for any candidate
    when it suggests none), so answering is all that is left."""
    ids = [link.suggested_id] if link.suggested_id else [c.track_id for c in link.candidates]
    return any(pension_mix.mix_on(session, i, today) is not None for i in ids)


def _suggestion(
    session: Session, account: Account, link: TrackLink | None, today: date
) -> TrackFileSuggestion | None:
    name = account.display_name
    no_mix = Note("pension_no_track_mix", f"{name}: no asset mix for its track", account=name)
    if account.pension_track_id is not None:
        if pension_mix.mix_on(session, account.pension_track_id, today) is not None:
            return None
        track = session.get(PensionTrack, account.pension_track_id)
        return TrackFileSuggestion(
            account.id,
            no_mix,
            ["mix"],
            track_id=account.pension_track_id,
            track_name=track.label if track else None,
        )
    if fund_type(session, account) is None:
        return None  # not a fund Pensia-net lists (a managers' insurance policy): no file helps
    yearly = latest_yearly(session, account)
    report_track = (yearly.summary_json or {}).get("track_name") if yearly else None
    if link is not None and link.open:
        if _mix_awaits(session, link, today):
            return None
        return TrackFileSuggestion(account.id, no_mix, ["answer", "mix"], report_track=report_track)
    steps: list[TrackStep]
    if not _company_has_tracks(session, account):
        note = Note("pension_no_track_data", f"{name}: no list of tracks", account=name)
        steps = ["tracks_csv", "answer"]
    elif account.pension_track_answered_at is not None:
        note = Note(
            "pension_track_missing", f"{name}: its track isn't in the stored list", account=name
        )
        steps = ["tracks_csv", "answer_again"]
    else:
        return None
    # One asset-mix file covers every fund, so any stored mix means it was added already. Once
    # the account is linked its own track is checked.
    if session.scalars(select(PensionTrackMix.track_id).limit(1)).first() is None:
        steps.append("mix")
    return TrackFileSuggestion(account.id, note, steps, report_track=report_track)


def track_file_suggestions(
    session: Session, portfolio_id: int, today: date
) -> list[TrackFileSuggestion]:
    """A pension account (of this portfolio) with money in it and: no Pensia-net track of its
    company stored at all; or answered "none of these" (its track isn't in the stored files, so a
    newer file is the way); or no usable asset mix, as of `today`, for its track (linked, or still
    to be chosen). When only the choice of the track is left, that is Data's link question alone."""
    links = {k.account_id: k for k in track_links(session, portfolio_id)}
    out = []
    for account in session.scalars(
        select(Account)
        .where(Account.portfolio_id == portfolio_id, Account.account_kind == AccountKind.PENSION)
        .order_by(Account.id)
    ):
        if closes_empty(session, account):
            continue
        found = _suggestion(session, account, links.get(account.id), today)
        if found is not None:
            out.append(found)
    return out
