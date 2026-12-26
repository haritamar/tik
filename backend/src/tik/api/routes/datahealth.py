"""Data Health: coverage and completeness per account, and the questions only the user can
answer (days with no transactions, transfers one side reported). Suggestions come from tik;
confirming one records it.

Every check but the rebuild notes is served from the stored figures while they are current
(`figures_cache`, old#557), through its `*_check` function, which the open-counts endpoint and the
warmer (`warming`) call too. The rebuild notes read the raw file store, which the data version
doesn't follow, so they are always computed (their own cost is old#556)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from urllib.parse import quote

from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.orm import Session

from tik import proposals
from tik.access import lock_portfolio, role_in
from tik.analytics.early import answer_split, answered_splits, split_questions, undo_split
from tik.analytics.fund_metadata import FundFacts
from tik.analytics.missing import missing_data
from tik.api.analytics_schemas import (
    AccountHealthOut,
    AnswerOut,
    ArrivalIn,
    ArrivalOut,
    CashPairOut,
    ClosedIn,
    ClosedOut,
    EstimateOut,
    FundFeeQuestionOut,
    FundHoldingsOut,
    HistoryCutOut,
    KindIn,
    KindQuestionOut,
    MessageOut,
    MissingOut,
    OpenCountsOut,
    OutcomeIn,
    PairIn,
    PairOut,
    PriceGapOut,
    QuietIn,
    QuietOut,
    QuietPeriodOut,
    RebuildNoteOut,
    SameFundIn,
    SameFundOut,
    SplitAnswerIn,
    SplitAnswerOut,
    SplitQuestionOut,
    SplitsOut,
    TrackCandidateOut,
    TrackFileSuggestionOut,
    TrackLinkIn,
    TrackLinkOut,
    TransfersOut,
    UnmatchedOut,
    WindowOut,
)
from tik.api.deps import (
    MemberPortfolioWritableDep,
    PortfolioDep,
    SessionDep,
    SettingsDep,
    UserDep,
    WritablePortfolioDep,
    WritableSessionDep,
    WritableUserDep,
)
from tik.api.errors import ApiError, not_found
from tik.api.figures_cache import cached
from tik.api.guard import NoRebuild
from tik.api.schemas import Id, figure_out, note_out
from tik.config import Settings
from tik.db.backup import backup_database
from tik.db.enums import Role, SecurityKind
from tik.db.models import Account, Portfolio, Security, SecurityClassification, Transaction
from tik.ingest import same_fund
from tik.ingest.staging import waiting_imports
from tik.marketdata.maya import maya_url
from tik.marketdata.report_tickers import default_ticker
from tik.reconcile.closed import ClosedError, answer_closed, closed_questions, undo_closed
from tik.reconcile.followups import (
    account_label,
    arrival_question,
    quiet_question,
    unmatched_question,
)
from tik.reconcile.freshness import account_freshness, local_today
from tik.reconcile.fund_questions import (
    fee_questions,
    listed_on_tase,
    ticker_questions,
    yahoo_ticker,
)
from tik.reconcile.health import AccountHealth, account_health, portfolio_health
from tik.reconcile.kind_questions import (
    KindClosedError,
    KindNotAManagerError,
    answer_kind,
    kind_questions,
)
from tik.reconcile.price_gaps import file_page, price_gaps
from tik.reconcile.quiet import confirm_quiet, confirmed_quiet, suggest_quiet, undo_quiet
from tik.reconcile.rebuild_notes import file_notes, manual_coin_notes, same_symbol_notes
from tik.reconcile.track_data import PENSIA_NET_URL, TRACKS_URL, track_file_suggestions
from tik.reconcile.track_link import TrackLinkError, answer_track, track_links, undo_track_answer
from tik.reconcile.transfers import (
    DepositError,
    answers,
    confirm_arrival,
    confirm_pair,
    set_outcome,
    suggest_arrivals,
    suggest_cash_pairs,
    suggest_pairs,
    transfer_questions,
    undo,
)

router = APIRouter(prefix="/health", tags=["data health"])


def _own_account(session: Session, portfolio: Portfolio, account_id: int) -> None:
    account = session.get(Account, account_id)
    if account is None or account.portfolio_id != portfolio.id:
        raise not_found("account", account_id)


def _own_transaction(session: Session, portfolio: Portfolio, transaction_id: int) -> None:
    t = session.get(Transaction, transaction_id)
    account = session.get(Account, t.account_id) if t is not None else None
    if account is None or account.portfolio_id != portfolio.id:
        raise not_found("transaction", transaction_id)


def _own_out(session: Session, portfolio: Portfolio, out_id: int) -> str:
    """What is proposed for a transfer out of the portfolio's: read before the answer."""
    _own_transaction(session, portfolio, out_id)
    return proposals.transfer_subject(session.get_one(Transaction, out_id))


def _hold(session: Session, portfolio: Portfolio) -> None:
    """One answer at a time, the person's own or one an assistant proposed (`approve_proposals`):
    what is checked below is what the one before it left."""
    lock_portfolio(session, portfolio)
    session.expire_all()


def _today() -> date:
    return local_today()


def _stored[M](
    session: Session,
    portfolio: Portfolio,
    name: str,
    model: type[M],
    compute: Callable[[], M],
    params: dict[str, object] | None = None,
) -> M:
    """A check's response, served from the stored figures while current (`figures_cache`): the
    same key, stamps and invalidation as the analytics (the day covers `_today`)."""
    return cached(session, portfolio.id, f"health/{name}", params or {}, model, compute)


@router.get("/accounts", operation_id="getAccountsHealth")
def accounts_health(session: SessionDep, portfolio: PortfolioDep) -> list[AccountHealthOut]:
    """Each account's coverage and checks, and whether its data is up to date by its expected
    report (see "Staying up to date")."""
    return accounts_check(session, portfolio)


def accounts_check(session: Session, portfolio: Portfolio) -> list[AccountHealthOut]:
    return _stored(
        session, portfolio, "accounts", list[AccountHealthOut],
        lambda: _accounts(session, portfolio),
    )  # fmt: skip


def _accounts(session: Session, portfolio: Portfolio) -> list[AccountHealthOut]:
    today = _today()
    held = waiting_imports(session, portfolio.id)
    out = []
    for h in portfolio_health(session, portfolio.id):
        c, f = h.coverage, account_freshness(h, today)
        out.append(AccountHealthOut(
            account_id=h.account.id, label=account_label(session, h.account), status=h.status,
            segments=[WindowOut(start=w.start, end=w.end) for w in c.segments], start=c.start,
            anchor=h.anchor, missing=[WindowOut(start=w.start, end=w.end) for w in c.missing],
            notes=c.notes,
            messages=[
                MessageOut(level=m.level, text=m.text, code=m.code, params=m.params)
                for m in h.messages
            ],
            data_as_of=f.data_as_of, cadence=f.cadence,
            cadence_is_default=h.account.report_cadence is None, due_through=f.due_through,
            due_by=f.due_by, stale=f.stale, closed=f.closed, held_imports=held.get(h.account.id, 0),
            estimate=(EstimateOut.of(h.account.id, h.estimate) if h.estimate else None),
        ))  # fmt: skip
    return out


@router.get("/rebuild", operation_id="listRebuildNotes")
def rebuild_notes(
    session: SessionDep, portfolio: PortfolioDep, settings: SettingsDep
) -> list[RebuildNoteOut]:
    """What a rebuild needs or would change, for this portfolio: report and price files missing
    from the raw store (a rebuild can't run until they are back) and securities it would merge
    because they share a symbol."""
    files = [RebuildNoteOut(level="warning", code=n.code, params=n.params, text=str(n))
             for n in file_notes(session, settings, portfolio.id)]  # fmt: skip
    merges = [RebuildNoteOut(level="info", code=n.code, params=n.params, text=str(n))
              for n in [*same_symbol_notes(session, portfolio.id),
                        *manual_coin_notes(session, portfolio.id)]]  # fmt: skip
    return files + merges


@router.get("/prices", operation_id="listPriceGaps")
def price_gap_suggestions(session: SessionDep, portfolio: PortfolioDep) -> list[PriceGapOut]:
    """Funds and bonds held on days whose price is estimated between known prices, or missing. Each
    can be made exact with its price history from Maya or TASE's site (a file to add in the Data
    page's upload), which also brings back the history a missing price cut."""
    return prices_check(session, portfolio)


def prices_check(session: Session, portfolio: Portfolio) -> list[PriceGapOut]:
    return _stored(
        session, portfolio, "prices", list[PriceGapOut], lambda: _prices(session, portfolio)
    )


def _prices(session: Session, portfolio: Portfolio) -> list[PriceGapOut]:
    accounts = list(session.scalars(select(Account).where(Account.portfolio_id == portfolio.id)))
    today = _today()
    out = []
    gaps = price_gaps(session, portfolio.id, accounts, today)
    cuts: dict[object, list[HistoryCutOut]] = {}
    # Only a missing price cuts a history, so nothing is worked out for estimates alone.
    for m in missing_check(session, portfolio) if any(g.missing for g in gaps) else []:
        if m.note.code == "history_from_price":
            params = m.note.params
            cuts.setdefault(params["security_id"], []).append(HistoryCutOut(
                account_id=m.account_id, account=str(params["account"]),
                history_from=date.fromisoformat(str(params["date"])),
                restores_from=m.restores_from,
            ))  # fmt: skip
    for g in gaps:
        page = file_page(g.site, g.tase_number, g.first, g.last, today)
        out.append(PriceGapOut(
            security_id=g.security_id, name=g.name, tase_number=g.tase_number, days=g.days,
            first=g.first, last=g.last, range_start=page.start, range_end=page.end,
            site=g.site, url=page.url, money_market=g.money_market,
            missing=g.missing, missing_first=g.missing_first, missing_last=g.missing_last,
            cuts=cuts.get(g.security_id, []),
        ))  # fmt: skip
    return out


@router.get("/missing", operation_id="listMissingData")
def missing(session: SessionDep, portfolio: PortfolioDep) -> list[MissingOut]:
    """What cuts the accounts' history short, or leaves days uncounted: a security with no price at
    all while it was held, an exchange rate, a monthly statement; each with what would bring the
    days back. Not an open question: nothing waits on it."""
    return missing_check(session, portfolio)


def missing_check(session: Session, portfolio: Portfolio) -> list[MissingOut]:
    return _stored(
        session, portfolio, "missing", list[MissingOut], lambda: _missing(session, portfolio)
    )


def _missing(session: Session, portfolio: Portfolio) -> list[MissingOut]:
    return [
        MissingOut(
            account_id=m.account_id, note=note_out(m.note), fix=m.fix, restores_from=m.restores_from
        )
        for m in missing_data(session, portfolio.id, _today())
    ]


# An ETF's page on the TASE site (mutual funds moved to Maya, so they get Maya's link instead).
TASE_URL = "https://market.tase.co.il/he/market_data/security/{number}/major_data"
# A foreign security's page on Yahoo Finance, by its ticker.
YAHOO_URL = "https://finance.yahoo.com/quote/{ticker}/"


@router.get("/funds", operation_id="listFundFeeQuestions")
def fund_fee_questions(session: SessionDep, portfolio: PortfolioDep) -> list[FundFeeQuestionOut]:
    """Funds held now with no fee figure from any source (a manual entry, Funder, the Maya fee
    history or the TASE list): each is answered by entering the fee in the security's drawer. A
    foreign-currency fund with no ticker is asked its ticker instead (old#547): that is what is
    missing, and with it the fee comes from Yahoo; the answer "it has no Yahoo ticker", or a fee
    entered by hand for one no longer held, settles that (old#565). The links are for the user to
    open; tik never fetches them. Nothing waits on these."""
    return funds_check(session, portfolio)


def funds_check(session: Session, portfolio: Portfolio) -> list[FundFeeQuestionOut]:
    return _stored(
        session, portfolio, "funds", list[FundFeeQuestionOut], lambda: _funds(session, portfolio)
    )


def _funds(session: Session, portfolio: Portfolio) -> list[FundFeeQuestionOut]:
    tickers = {q.security_id: q for q in ticker_questions(session, portfolio.id, _today())}
    asked = {q.security_id: q for q in fee_questions(session, portfolio.id, _today())}
    out = []
    for q in sorted((asked | tickers).values(), key=lambda q: (q.name, q.security_id)):
        number = q.tase_number if (q.tase_number or "").isdigit() else None
        mutual = q.kind in (SecurityKind.MUTUAL_FUND, SecurityKind.MONEY_MARKET)
        security = session.get(Security, q.security_id)
        # A foreign security's number is the bank's own, not TASE's (old#573): a TASE (or Maya) link
        # only for a number TASE lists; a foreign one links to its Yahoo page when it has a ticker.
        ticker = default_ticker(session, security) if security is not None else None
        listed = security is not None and listed_on_tase(security, ticker)
        yahoo = yahoo_ticker(security, ticker) if security is not None else None
        out.append(FundFeeQuestionOut(
            security_id=q.security_id, name=q.name, tase_number=q.tase_number,
            note=note_out(q.note), ask_ticker=q.security_id in tickers,
            tase_url=TASE_URL.format(number=number.zfill(8)) if number and listed and not mutual
            else None,
            maya_url=maya_url(number) if number and listed and mutual else None,
            yahoo_ticker=yahoo,
            yahoo_url=YAHOO_URL.format(ticker=quote(yahoo, safe="")) if yahoo else None,
        ))  # fmt: skip
    return out


@router.get("/same-funds", operation_id="listSameFundQuestions")
def same_fund_questions(
    session: SessionDep, portfolio: PortfolioDep, user: UserDep
) -> list[SameFundOut]:
    """Pairs of entries that look like one fund bought abroad (one with no ISIN, one with it, the
    same ticker): the portfolio's own questions, and for an admin also those others hold too. Yes
    joins them for good; nothing is joined without an answer."""
    return same_funds_check(session, portfolio, user.is_admin)


def same_funds_check(session: Session, portfolio: Portfolio, is_admin: bool) -> list[SameFundOut]:
    """Stored per portfolio and whether the user is an admin (the only thing about the user the
    answer depends on). In the demo an admin isn't asked about other portfolios' pairs: nothing
    can be answered there."""
    is_admin = is_admin and not portfolio.is_demo

    def compute() -> list[SameFundOut]:
        return [
            SameFundOut(survivor_id=c.survivor_id, duplicate_id=c.duplicate_id, shared=c.shared,
                        note=note_out(same_fund.note(session, c, portfolio.id)))
            for c in same_fund.asked(session, portfolio.id, is_admin)
        ]  # fmt: skip

    return _stored(
        session, portfolio, "same-funds", list[SameFundOut], compute, {"is_admin": is_admin}
    )


@router.post(
    "/same-funds", dependencies=[NoRebuild], operation_id="answerSameFund", status_code=204
)
def answer_same_fund(
    body: SameFundIn,
    session: WritableSessionDep,
    portfolio: MemberPortfolioWritableDep,
    user: WritableUserDep,
    settings: SettingsDep,
) -> None:
    """Join the two entries (yes: the entry with no ISIN takes the other's, and everything of the
    other moves to it) or never ask about the pair again (no). The portfolio's own pair is for its
    managers; one others hold too is for an admin, whatever their role here. A pair that isn't
    asked any more answers `question_closed`: nothing is written."""
    _hold(session, portfolio)
    can_manage = role_in(session, user, portfolio.id) is Role.MANAGE

    def backup() -> None:
        backup_database(session, settings, "answer")

    try:
        same_fund.answer(
            session, portfolio.id, user.is_admin, can_manage, body.survivor_id, body.duplicate_id,
            body.same, before_merge=backup,
        )  # fmt: skip
    except same_fund.QuestionClosedError:
        raise ApiError(409, "question_closed", "this isn't asked any more") from None
    except same_fund.NotAManagerError:
        raise ApiError(403, "forbidden", "you can view this portfolio but not change it") from None
    proposals.answered(
        session, portfolio.id, proposals.fund_subject(body.survivor_id, body.duplicate_id)
    )
    session.commit()


@router.get("/kinds", operation_id="listKindQuestions")
def kind_question_list(
    session: SessionDep, portfolio: PortfolioDep, user: UserDep
) -> list[KindQuestionOut]:
    """The portfolio's securities with a TASE number that is in none of TASE's lists and that no
    source prices (a bond that matured, say): what is each? Then the answers given, which can be
    changed. One that several portfolios hold is listed for an admin only, in any portfolio, by its
    name and number. An admin also gets the foreign bonds that the refresh found (`found`), which
    count as answered."""
    return kinds_check(session, portfolio, user.is_admin)


def kinds_check(session: Session, portfolio: Portfolio, is_admin: bool) -> list[KindQuestionOut]:
    """Stored per portfolio and whether the user is an admin, as the same-fund pairs."""

    def compute() -> list[KindQuestionOut]:
        facts, day = FundFacts(session, portfolio.id), _today()
        return [
            KindQuestionOut(security_id=q.security_id, shared=q.shared, answer=q.answer,
                            note=note_out(q.note), found=q.found,
                            holdings=_holdings(session, facts, q.security_id, day)
                            if q.here and q.answer is SecurityKind.MUTUAL_FUND else None)
            for q in kind_questions(session, portfolio.id, is_admin)
        ]  # fmt: skip

    return _stored(
        session, portfolio, "kinds", list[KindQuestionOut], compute, {"is_admin": is_admin}
    )


def _holdings(session: Session, facts: FundFacts, security_id: int, day: date) -> FundHoldingsOut:
    """What a fund answered "mutual fund" holds, as far as tik knows (#280): its card says so, or
    that nothing is known. The figures are the drawer's (`FundFacts`), the class the user's tag."""
    tag = session.get(SecurityClassification, security_id)
    return FundHoldingsOut(
        asset_class=tag.asset_class if tag is not None else None,
        stocks=figure_out(facts.equity(security_id, day)),
        bonds=figure_out(facts.bonds(security_id, day)),
    )


@router.post("/kinds", dependencies=[NoRebuild], operation_id="answerKindQuestion", status_code=204)
def answer_kind_question(
    body: KindIn,
    session: WritableSessionDep,
    portfolio: MemberPortfolioWritableDep,
    user: WritableUserDep,
    settings: SettingsDep,
) -> None:
    """Say what the security is, or change that answer (`replaces`: the one shown). The portfolio's
    own is for its managers; one that several hold is for an admin, whatever their role here and
    whether or not this portfolio has it, and so is a bond that the refresh found. One
    that isn't asked any more, or was answered otherwise meanwhile, answers `question_closed`:
    nothing is written."""
    _hold(session, portfolio)
    can_manage = role_in(session, user, portfolio.id) is Role.MANAGE
    try:
        answer_kind(
            session, portfolio.id, user.is_admin, can_manage, body.security_id,
            SecurityKind(body.kind), SecurityKind(body.replaces) if body.replaces else None,
            before=lambda: backup_database(session, settings, "answer"),
        )  # fmt: skip
    except KindClosedError:
        raise ApiError(409, "question_closed", "this isn't asked any more") from None
    except KindNotAManagerError:
        raise ApiError(403, "forbidden", "you can view this portfolio but not change it") from None
    proposals.answered(session, portfolio.id, proposals.security_subject(body.security_id))
    session.commit()


@router.get("/track-files", operation_id="listTrackFileSuggestions")
def track_file_suggestions_route(
    session: SessionDep, portfolio: PortfolioDep
) -> list[TrackFileSuggestionOut]:
    """Pension accounts with no track data to look their balance through by (no list of tracks,
    their track isn't in it, or no asset mix), each with the steps left for it: the suggestion is
    to add the Pensia-net files. Nothing waits on it, and it is not an open question."""
    return track_files_check(session, portfolio)


def track_files_check(session: Session, portfolio: Portfolio) -> list[TrackFileSuggestionOut]:
    return _stored(
        session, portfolio, "track-files", list[TrackFileSuggestionOut],
        lambda: _track_files(session, portfolio),
    )  # fmt: skip


def _track_files(session: Session, portfolio: Portfolio) -> list[TrackFileSuggestionOut]:
    return [
        TrackFileSuggestionOut(account_id=s.account_id, note=note_out(s.note), steps=s.steps,
                               track_id=s.track_id, track_name=s.track_name,
                               report_track=s.report_track, tracks_url=TRACKS_URL,
                               pensia_url=PENSIA_NET_URL)
        for s in track_file_suggestions(session, portfolio.id, _today())
    ]  # fmt: skip


@router.get("/quiet", operation_id="listQuietSuggestions")
def quiet_suggestions(
    session: SessionDep, portfolio: PortfolioDep, settings: SettingsDep
) -> list[QuietOut]:
    """Gaps in an account's coverage that look like days with no transactions at all."""
    return quiet_check(session, portfolio, settings)


def quiet_check(session: Session, portfolio: Portfolio, settings: Settings) -> list[QuietOut]:
    """The last-trade hint is read from a committed import's raw file, which never changes; a
    file lost from the store keeps its hint until the data next changes (it is only a hint)."""
    return _stored(
        session, portfolio, "quiet", list[QuietOut],
        lambda: _quiet(session, portfolio, settings),
    )  # fmt: skip


def _quiet(session: Session, portfolio: Portfolio, settings: Settings) -> list[QuietOut]:
    return [
        QuietOut(
            account_id=q.account_id,
            start=q.start,
            end=q.end,
            last_trade=q.last_trade,
            question=quiet_question(session, q),
        )
        for q in suggest_quiet(session, settings, portfolio.id)
    ]


@router.post("/quiet", dependencies=[NoRebuild], operation_id="confirmQuiet", status_code=204)
def confirm_quiet_period(
    body: QuietIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
) -> None:
    """Record a suggested gap as quiet: it then counts as covered."""
    _hold(session, portfolio)
    _own_account(session, portfolio, body.account_id)
    try:
        confirm_quiet(session, settings, portfolio.id, body.account_id, body.start, body.end)
    except ValueError as e:
        raise ApiError(409, "not_suggested", str(e)) from None
    proposals.answered(session, portfolio.id, proposals.quiet_subject(body.account_id, body.start))
    session.commit()


@router.get("/quiet/confirmed", operation_id="listConfirmedQuiet")
def confirmed_quiet_periods(session: SessionDep, portfolio: PortfolioDep) -> list[QuietPeriodOut]:
    """The quiet periods the user confirmed, to change an answer."""
    return confirmed_quiet_check(session, portfolio)


def confirmed_quiet_check(session: Session, portfolio: Portfolio) -> list[QuietPeriodOut]:
    return _stored(
        session, portfolio, "quiet-confirmed", list[QuietPeriodOut],
        lambda: [QuietPeriodOut(id=q.id, account_id=q.account_id, start=q.start, end=q.end,
                                confirmed_at=q.confirmed_at)
                 for q in confirmed_quiet(session, portfolio.id)],
    )  # fmt: skip


@router.delete(
    "/quiet/{quiet_id}", dependencies=[NoRebuild], operation_id="undoQuiet", status_code=204
)
def undo_quiet_period(
    quiet_id: Id, session: WritableSessionDep, portfolio: WritablePortfolioDep
) -> None:
    """Undo a confirmed quiet period: its days are a gap again, and suggested again."""
    _hold(session, portfolio)
    try:
        undo_quiet(session, portfolio.id, quiet_id)
    except ValueError:
        raise not_found("quiet_period", quiet_id) from None
    session.commit()


def _security_name(session: Session, security_id: int) -> str:
    security = session.get(Security, security_id)
    return security.name if security else str(security_id)


@router.get("/splits", operation_id="listSplitQuestions")
def splits(session: SessionDep, portfolio: PortfolioDep) -> SplitsOut:
    """Changes in a security's units between two old statements that look like a split or bonus,
    and the answers given (to change one). The history before a change counts once it is
    answered."""
    return splits_check(session, portfolio)


def splits_check(session: Session, portfolio: Portfolio) -> SplitsOut:
    return _stored(session, portfolio, "splits", SplitsOut, lambda: _splits(session, portfolio))


def _splits(session: Session, portfolio: Portfolio) -> SplitsOut:
    return SplitsOut(
        questions=[
            SplitQuestionOut(
                account_id=q.account_id, security_id=q.security_id,
                security_name=_security_name(session, q.security_id), start=q.start, end=q.end,
                units_before=format(q.units_before.normalize(), "f"),
                units_after=format(q.units_after.normalize(), "f"),
            )
            for q in split_questions(session, portfolio.id)
        ],
        answered=[
            SplitAnswerOut(id=c.id, account_id=c.account_id, security_id=c.security_id,
                           security_name=_security_name(session, c.security_id),
                           start=c.start, end=c.end, split=c.split)
            for c in answered_splits(session, portfolio.id)
        ],
    )  # fmt: skip


@router.post("/splits", dependencies=[NoRebuild], operation_id="answerSplit", status_code=204)
def answer_split_question(
    body: SplitAnswerIn, session: WritableSessionDep, portfolio: WritablePortfolioDep
) -> None:
    """Say whether the change was a split or bonus (no money moved) or a trade."""
    _hold(session, portfolio)
    _own_account(session, portfolio, body.account_id)
    try:
        answer_split(session, portfolio.id, body.account_id, body.security_id, body.start,
                     body.end, body.split)  # fmt: skip
    except ValueError as e:
        raise ApiError(409, "not_suggested", str(e)) from None
    subject = proposals.split_subject(body.account_id, body.security_id, body.start, body.end)
    proposals.answered(session, portfolio.id, subject)
    session.commit()


@router.delete(
    "/splits/{change_id}", dependencies=[NoRebuild], operation_id="undoSplit", status_code=204
)
def undo_split_answer(
    change_id: Id, session: WritableSessionDep, portfolio: WritablePortfolioDep
) -> None:
    """Take an answer back: the change is asked about again."""
    _hold(session, portfolio)
    try:
        undo_split(session, portfolio.id, change_id)
    except ValueError:
        raise not_found("split_answer", change_id) from None
    session.commit()


@router.get("/transfers", operation_id="listTransferSuggestions")
def transfer_suggestions(session: SessionDep, portfolio: PortfolioDep) -> TransfersOut:
    return transfers_check(session, portfolio)


def transfers_check(session: Session, portfolio: Portfolio) -> TransfersOut:
    return _stored(
        session, portfolio, "transfers", TransfersOut, lambda: _transfers(session, portfolio)
    )


def transfers_open(
    session: Session, portfolio: Portfolio, healths: dict[int, AccountHealth] | None = None
) -> TransfersOut:
    """The open questions alone (`answered` is empty). `healths`: the accounts' health now, when
    the caller has it."""
    found = transfer_questions(session, portfolio.id, healths)  # each suggestion computed once
    pairs = [PairOut(out_id=p.out_id, in_id=p.in_id, security_id=p.security_id,
                     quantity=p.quantity, business_days=p.business_days)
             for p in found.pairs]  # fmt: skip
    cash_pairs = [CashPairOut(**vars(p)) for p in found.cash_pairs]
    arrivals = [ArrivalOut(out_id=a.out_id, sender_id=a.sender_id, account_id=a.account_id,
                           accounts=list(a.accounts), security_id=a.security_id,
                           quantity=a.quantity, value_date=a.value_date,
                           question=arrival_question(session, a))
                for a in found.arrivals]  # fmt: skip
    unmatched = [UnmatchedOut(out_id=u.out_id, sender_id=u.sender_id, security_id=u.security_id,
                              quantity=u.quantity, value_date=u.value_date,
                              question=unmatched_question(session, u))
                 for u in found.unmatched]  # fmt: skip
    return TransfersOut(
        pairs=pairs, cash_pairs=cash_pairs, arrivals=arrivals, unmatched=unmatched, answered=[]
    )


def _transfers(session: Session, portfolio: Portfolio) -> TransfersOut:
    answered = [AnswerOut(out_id=a.out_id, kind=a.kind, in_id=a.in_id,
                          account_id=a.account_id, outcome=a.outcome, security_id=a.security_id,
                          quantity=a.quantity, value_date=a.value_date, amount=a.amount,
                          currency=a.currency, deposit_account_id=a.deposit_account_id,
                          deposit_date=a.deposit_date, deposit_amount=a.deposit_amount)
                for a in answers(session, portfolio.id)]  # fmt: skip
    return transfers_open(session, portfolio).model_copy(update={"answered": answered})


@router.post(
    "/transfers/pairs",
    dependencies=[NoRebuild],
    operation_id="confirmTransferPair",
    status_code=204,
)
def confirm_transfer_pair(
    body: PairIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
) -> None:
    """Link a transfer's two sides (units, or cash moved between accounts), so its value
    cancels between the accounts."""
    _hold(session, portfolio)
    subject = _own_out(session, portfolio, body.out_id)
    _own_transaction(session, portfolio, body.in_id)
    link_pair(
        session, portfolio.id, body.out_id, body.in_id,
        before=lambda: backup_database(session, settings, "answer"),
    )  # fmt: skip
    proposals.answered(session, portfolio.id, subject)
    session.commit()


def link_pair(
    session: Session, portfolio_id: int, out_id: int, in_id: int,
    before: Callable[[], object] = lambda: None,
) -> None:  # fmt: skip
    """Record a pair tik suggests; `before` runs once it is known to be one (the backup)."""
    suggested = {(p.out_id, p.in_id) for p in suggest_pairs(session, portfolio_id)}
    suggested |= {(p.out_id, p.in_id) for p in suggest_cash_pairs(session, portfolio_id)}
    if (out_id, in_id) not in suggested:
        raise ApiError(409, "not_suggested", "not a pair tik suggests (see GET /health/transfers)")
    before()
    confirm_pair(session, portfolio_id, out_id, in_id)  # a suggestion meets its checks


@router.post(
    "/transfers/arrivals",
    dependencies=[NoRebuild],
    operation_id="confirmTransferArrival",
    status_code=204,
)
def confirm_transfer_arrival(
    body: ArrivalIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
) -> None:
    """Add the arrival of a transfer only its sender reported, paired with it."""
    _hold(session, portfolio)
    subject = _own_out(session, portfolio, body.out_id)
    _own_account(session, portfolio, body.account_id)
    add_arrival(
        session, portfolio.id, body.out_id, body.account_id,
        before=lambda: backup_database(session, settings, "answer"),
    )  # fmt: skip
    proposals.answered(session, portfolio.id, subject)
    session.commit()


def add_arrival(
    session: Session, portfolio_id: int, out_id: int, account_id: int,
    before: Callable[[], object] = lambda: None,
    healths: dict[int, AccountHealth] | None = None,
) -> None:  # fmt: skip
    """Record an arrival tik suggests, as `link_pair`. `healths`: the accounts' health now, when
    the caller has it."""
    found = suggest_arrivals(session, portfolio_id, healths=healths)
    suggested = {(a.out_id, a.account_id) for a in found}
    if (out_id, account_id) not in suggested:
        raise ApiError(
            409, "not_suggested", "not an arrival tik suggests (see GET /health/transfers)"
        )
    before()
    health = None if healths is None else healths[account_id]
    confirm_arrival(session, portfolio_id, out_id, account_id, health)  # likewise


@router.post(
    "/transfers/outcomes",
    dependencies=[NoRebuild],
    operation_id="setTransferOutcome",
    status_code=204,
)
def set_transfer_outcome(
    body: OutcomeIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
) -> None:
    """Record what happened to a transfer's units that no account received (or not the one
    suggested). It stays money out at market value; the answer only stops the question."""
    _hold(session, portfolio)
    subject = _own_out(session, portfolio, body.out_id)
    if body.in_id is not None:
        _own_transaction(session, portfolio, body.in_id)
    backup_database(session, settings, "answer")
    try:
        set_outcome(session, portfolio.id, body.out_id, body.outcome, body.in_id)
    except DepositError as e:
        raise ApiError(409, e.code, str(e)) from None
    except ValueError as e:
        raise ApiError(409, "not_an_open_transfer", str(e)) from None
    proposals.answered(session, portfolio.id, subject)
    session.commit()


@router.delete(
    "/transfers/answers/{out_id}",
    dependencies=[NoRebuild],
    operation_id="undoTransferAnswer",
    status_code=204,
)
def undo_transfer_answer(
    out_id: Id,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
) -> None:
    """Undo the answer about a transfer out (its pair, its derived arrival or its outcome); the
    suggestion returns."""
    _hold(session, portfolio)
    _own_transaction(session, portfolio, out_id)
    backup_database(session, settings, "answer")
    try:
        undo(session, portfolio.id, out_id)
    except ValueError as e:
        raise ApiError(409, "not_answered", str(e)) from None
    session.commit()


@router.get("/tracks", operation_id="listTrackLinks")
def track_link_questions(session: SessionDep, portfolio: PortfolioDep) -> list[TrackLinkOut]:
    """Each pension account's investment track: the suggestion from its latest yearly report, the
    candidates to pick from and the answer so far. `open` ones are questions to ask."""
    return tracks_check(session, portfolio)


def tracks_check(session: Session, portfolio: Portfolio) -> list[TrackLinkOut]:
    return _stored(
        session, portfolio, "tracks", list[TrackLinkOut], lambda: _tracks(session, portfolio)
    )


def _tracks(session: Session, portfolio: Portfolio) -> list[TrackLinkOut]:
    return [
        TrackLinkOut(
            account_id=k.account_id, fund_type=k.fund_type, report_name=k.report_name,
            report_year=k.report_year, suggested_id=k.suggested_id, linked_id=k.linked_id,
            answered=k.answered, open=k.open,
            candidates=[TrackCandidateOut(track_id=c.track_id, name=c.name,
                                          last_month=c.last_month) for c in k.candidates],
            estimate=EstimateOut.of(k.account_id, k.estimate) if k.estimate else None,
        )
        for k in track_links(session, portfolio.id)
    ]  # fmt: skip


@router.put(
    "/tracks/{account_id}",
    dependencies=[NoRebuild],
    operation_id="answerTrackLink",
    status_code=204,
)
def answer_track_link(
    account_id: Id,
    body: TrackLinkIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
) -> None:
    """Link a pension account to one of its candidate tracks, or to none (`track_id` null). The
    months after its latest report are then estimated from the track's returns."""
    _hold(session, portfolio)
    _own_account(session, portfolio, account_id)
    try:
        answer_track(session, settings, portfolio.id, account_id, body.track_id)
    except TrackLinkError as e:
        raise ApiError(409, e.code, str(e)) from None
    proposals.answered(session, portfolio.id, proposals.track_subject(account_id))
    session.commit()


@router.delete(
    "/tracks/{account_id}",
    dependencies=[NoRebuild],
    operation_id="undoTrackLink",
    status_code=204,
)
def undo_track_link(
    account_id: Id,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
) -> None:
    """Take back the answer: the estimate goes, and the question returns."""
    _hold(session, portfolio)
    _own_account(session, portfolio, account_id)
    try:
        undo_track_answer(session, settings, portfolio.id, account_id)
    except TrackLinkError as e:
        raise ApiError(409, e.code, str(e)) from None
    session.commit()


@router.get("/closed", operation_id="listClosedQuestions")
def closed_account_questions(session: SessionDep, portfolio: PortfolioDep) -> list[ClosedOut]:
    """Accounts whose data ends with nothing in it and whose next report is overdue (`open`: ask
    whether the account is closed), and those answered for their current data."""
    return closed_check(session, portfolio)


def closed_check(session: Session, portfolio: Portfolio) -> list[ClosedOut]:
    return _stored(
        session, portfolio, "closed", list[ClosedOut], lambda: _closed(session, portfolio)
    )


def _closed(session: Session, portfolio: Portfolio) -> list[ClosedOut]:
    return [
        ClosedOut(account_id=q.account_id, data_as_of=q.data_as_of, answer=q.answer, open=q.open)
        for q in closed_questions(session, portfolio.id, _today())
    ]


@router.put(
    "/closed/{account_id}", dependencies=[NoRebuild], operation_id="answerClosed", status_code=204
)
def answer_closed_account(
    account_id: Id,
    body: ClosedIn,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
) -> None:
    """Say whether an emptied account is closed (no report expected) or keeps expecting reports,
    for the data it has now (`data_as_of`): refused when it no longer ends empty
    or the data moved."""
    _hold(session, portfolio)
    _own_account(session, portfolio, account_id)
    account = session.get_one(Account, account_id)
    backup_database(session, settings, "answer")
    try:
        answer_closed(
            session, account, account_health(session, account), _today(), body.closed,
            body.data_as_of,
        )  # fmt: skip
    except ClosedError as e:
        raise ApiError(409, e.code, str(e)) from None
    proposals.answered(session, portfolio.id, proposals.closed_subject(account_id))
    session.commit()


@router.delete(
    "/closed/{account_id}", dependencies=[NoRebuild], operation_id="undoClosed", status_code=204
)
def undo_closed_account(
    account_id: Id,
    session: WritableSessionDep,
    portfolio: WritablePortfolioDep,
    settings: SettingsDep,
) -> None:
    """Take the answer back: the question returns while the account still ends empty and overdue."""
    _hold(session, portfolio)
    _own_account(session, portfolio, account_id)
    backup_database(session, settings, "answer")
    try:
        undo_closed(session, session.get_one(Account, account_id))
    except ClosedError as e:
        raise ApiError(409, e.code, str(e)) from None
    session.commit()


@router.get("/open-counts", operation_id="getOpenCounts")
def open_counts(
    session: SessionDep, portfolio: PortfolioDep, settings: SettingsDep, user: UserDep
) -> OpenCountsOut:
    """What Data's badge counts, for every page (old#557): the open questions, the files held for an
    answer and the accounts whose report is overdue, counted from the same checks the Data page
    lists (so the two always agree), and stored like them."""
    return open_counts_check(session, portfolio, settings, user.is_admin)


def open_counts_check(
    session: Session, portfolio: Portfolio, settings: Settings, is_admin: bool
) -> OpenCountsOut:
    return _stored(
        session, portfolio, "open-counts", OpenCountsOut,
        lambda: count_open(
            quiet_check(session, portfolio, settings), transfers_check(session, portfolio),
            accounts_check(session, portfolio), tracks_check(session, portfolio),
            closed_check(session, portfolio), splits_check(session, portfolio),
            same_funds_check(session, portfolio, is_admin),
            kinds_check(session, portfolio, is_admin),
        ),
        {"is_admin": is_admin},
    )  # fmt: skip


def waiting_outflows(transfers: TransfersOut) -> set[int]:
    """The transfers out waiting for an answer, however many candidates each has."""
    return {
        *(p.out_id for p in transfers.pairs), *(p.out_id for p in transfers.cash_pairs),
        *(a.out_id for a in transfers.arrivals), *(u.out_id for u in transfers.unmatched),
    }  # fmt: skip


def count_open(
    quiet: list[QuietOut],
    transfers: TransfersOut,
    health: list[AccountHealthOut],
    tracks: list[TrackLinkOut],
    closed: list[ClosedOut],
    splits: SplitsOut,
    same_funds: list[SameFundOut],
    kinds: list[KindQuestionOut],
) -> OpenCountsOut:
    """One question per suggested quiet period, per change in units asked about as a split, per
    transfer out waiting for an answer (however many candidates it has), per open track and closed
    question, per pair asked about as the same fund and per security of unknown kind; held files per
    account; overdue accounts that hold no file (a held file is counted once, as held)."""
    return OpenCountsOut(
        questions=len(quiet) + len(splits.questions) + len(waiting_outflows(transfers))
        + sum(t.open for t in tracks) + sum(c.open for c in closed) + len(same_funds)
        + sum(k.answer is None for k in kinds),
        held_files=sum(h.held_imports for h in health),
        stale=sum(h.stale and h.held_imports == 0 for h in health),
    )  # fmt: skip
