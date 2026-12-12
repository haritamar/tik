"""Compute the home page's figures, the Data checks and the drill-downs ahead of time (old#528,
old#557, old#559).

After anything that moves the data version (a job: refresh, rebuild, fetch, the import queue; or a
change made in the app), the requests the home page sends by default are computed and stored
(`figures_cache`), so the first visit after a change is served from the table. They run through the
routes' own `*_figures` functions with the parameters the home page sends
(`frontend/src/analytics/queries.ts`: ILS, the net view, returns by year, monthly points, no
dates), so what is stored is what a request finds. The value chart of a history of up to about 5
years is drawn from a second, weekly or daily series, stored with the monthly one (#92,
`_chart_figures`). Then the Data badge's counts (every page asks for them), for an admin and for
anyone else, which store the checks they count, and the Data page's other checks, through
`datahealth`'s `*_check` functions; all but the rebuild notes, which are never stored. Then, once
every portfolio asked for has those, the drill-downs a user is most likely to open next (old#559),
with the parameters their pages send by default (ILS, the net view, the whole period): the costs
page; when the portfolio has tags, its returns by tag (the returns page); each group's summary,
returns by year, growth chart (the same series as the home page's) and, when the portfolio has
tags, returns by tag (the returns page on a group); and for each open account (not answered closed)
its securities' returns and their years (an account's row opened on the home page or the returns
page). Not each security's own page: their number grows with the holdings. A failure is logged (its
type only) and never raised: it never fails the job or the change. A stored figure also carries the
code version, so a deploy makes every one stale: the app also warms every portfolio when it starts
(`to_warm_at_start`). The command line's own commands (`tik import`, `tik refresh-market-data`,
`tik rebuild`) don't warm: the next request computes.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from datetime import date
from functools import partial

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.analytics.flows import View
from tik.analytics.series import Freq
from tik.api import figures_cache
from tik.api.analytics_schemas import SeriesOut
from tik.api.routes import analytics, datahealth
from tik.config import Settings, get_settings
from tik.db.enums import PortfolioGroup
from tik.db.models import Account, Portfolio, PortfolioTag
from tik.db.session import Database

log = logging.getLogger(__name__)

HOME_CURRENCY = "ILS"
# How finely the value chart is drawn: the same limits as `frontend/src/analytics/range.ts`.
CHART_DAILY_MAX_DAYS = 366
CHART_WEEKLY_MAX_DAYS = 5 * 366


type Figures = list[tuple[str, Callable[[], object]]]


def _chart_request(first: date, end: date) -> tuple[date | None, Freq]:
    """The start and frequency the value chart asks for by default ("All"), for a history whose
    monthly series has its first point on `first` and its last on `end`: as `WealthCard` picks
    them (`frontend/src/pages/home/WealthCard.tsx`), counting from the first of that month."""
    start = first.replace(day=1)
    days = (end - start).days
    if days <= CHART_DAILY_MAX_DAYS:
        return start, Freq.DAY
    return None, Freq.WEEK if days <= CHART_WEEKLY_MAX_DAYS else Freq.MONTH


def _chart_figures(session: Session, portfolio: Portfolio, group: PortfolioGroup | None) -> None:
    """The value chart of the whole portfolio or of a group: the monthly series it asks for
    first, then the one it draws, when the history is short enough for a finer one (#92)."""

    def series(start: date | None, freq: Freq) -> SeriesOut:
        return analytics.value_series_figures(
            session, portfolio, start, None, freq, HOME_CURRENCY, group, None, None
        )

    points = series(None, Freq.MONTH).points
    if not points:
        return  # no history: the chart asks for nothing more
    start, freq = _chart_request(points[0].day, points[-1].day)
    if freq is not Freq.MONTH:
        series(start, freq)


def _to_warm(session: Session, portfolio: Portfolio, settings: Settings) -> Figures:
    """The home page's requests, by the routes' own functions and the parameters the page
    sends, then the Data checks."""
    c = HOME_CURRENCY
    p = (session, portfolio)
    net = View.NET
    return [
        ("summary", lambda: analytics.summary_figures(*p, None, c, net, None)),
        ("allocation", lambda: analytics.allocation_figures(*p, None, c, None, None)),
        ("returns", lambda: analytics.returns_figures(
            *p, "year", None, c, net, None, None, None, False
        )),
        ("value-series", lambda: _chart_figures(*p, None)),
        ("health/open-counts", lambda: datahealth.open_counts_check(*p, settings, False)),
        ("health/open-counts", lambda: datahealth.open_counts_check(*p, settings, True)),
        ("health/quiet-confirmed", lambda: datahealth.confirmed_quiet_check(*p)),
        ("health/prices", lambda: datahealth.prices_check(*p)),
        ("health/missing", lambda: datahealth.missing_check(*p)),
        ("health/funds", lambda: datahealth.funds_check(*p)),
        ("health/track-files", lambda: datahealth.track_files_check(*p)),
    ]  # fmt: skip


def _drill_downs(session: Session, portfolio: Portfolio, settings: Settings) -> Figures:
    """The pages a user is most likely to open from the home page, with the parameters they send by
    default: the costs page, the whole portfolio's returns by tag, each group the portfolio's
    accounts are in, and each open account's securities."""
    c = HOME_CURRENCY
    p = (session, portfolio)
    net = View.NET
    accounts = list(
        session.scalars(
            select(Account).where(Account.portfolio_id == portfolio.id).order_by(Account.id)
        )
    )
    groups = sorted({a.group for a in accounts})
    open_ids = [a.id for a in accounts if a.closed_through is None]
    # The returns page asks for the returns by tag only when the portfolio has a tag (`TagTable`).
    tagged = session.scalar(
        select(PortfolioTag.id).where(PortfolioTag.portfolio_id == portfolio.id).limit(1)
    )

    def by_tag(g: PortfolioGroup | None) -> tuple[str, Callable[[], object]]:
        return "returns", partial(
            analytics.returns_figures, *p, "tag", None, c, net, g, None, None, False
        )

    figures: Figures = [("costs", lambda: analytics.costs_figures(*p, None, c, None, None))]
    if tagged is not None:
        figures.append(by_tag(None))
    for g in groups:
        figures += [
            ("summary", partial(analytics.summary_figures, *p, None, c, net, g)),
            ("returns", partial(
                analytics.returns_figures, *p, "year", None, c, net, g, None, None, False
            )),
            ("value-series", partial(_chart_figures, *p, g)),
        ]  # fmt: skip
        if tagged is not None:
            figures.append(by_tag(g))
    for a in open_ids:
        for yearly in (False, True):
            figures.append(("returns", partial(
                analytics.returns_figures, *p, "security", None, c, net, None, a, None, yearly
            )))  # fmt: skip
    return figures


def warm(
    db: Database, portfolio_ids: Iterable[int] | None = None, settings: Settings | None = None
) -> None:
    """The home page's default figures and the Data checks, stored, for these portfolios (None:
    all of them); then, for the same portfolios, the drill-downs, so a home page never waits
    behind another portfolio's drill-downs. `settings` (the app's; by default the environment's)
    name the raw file store the quiet periods' hint reads. Does nothing while the cache is off.
    Never raises."""
    ids = warm_homes(db, portfolio_ids, settings)
    warm_drill_downs(db, ids, settings)


def warm_homes(
    db: Database, portfolio_ids: Iterable[int] | None = None, settings: Settings | None = None
) -> list[int]:
    """`warm`'s first pass: the home pages and the Data checks. Returns the portfolios it
    warmed (none while the cache is off). Never raises."""
    return _warm_pass(db, portfolio_ids, settings, _to_warm)


def warm_drill_downs(
    db: Database, portfolio_ids: Iterable[int] | None = None, settings: Settings | None = None
) -> list[int]:
    """`warm`'s second pass: the drill-downs (old#559). Never raises."""
    return _warm_pass(db, portfolio_ids, settings, _drill_downs)


def _shown(session: Session) -> list[int]:
    """Every portfolio someone can open: not a demo being built, or a replaced one."""
    return list(
        session.scalars(
            select(Portfolio.id).where(Portfolio.hidden_since.is_(None)).order_by(Portfolio.id)
        )
    )


def _warm_pass(
    db: Database,
    portfolio_ids: Iterable[int] | None,
    settings: Settings | None,
    which: Callable[[Session, Portfolio, Settings], Figures],
) -> list[int]:
    try:
        ids = None if portfolio_ids is None else list(portfolio_ids)
        if ids == []:
            return []
        with db.sessions() as session:
            if figures_cache.token(session) is None:
                return []
            if ids is None:
                ids = _shown(session)
        configured = settings or get_settings()
        for portfolio_id in ids:
            try:
                _warm_one(db, configured, portfolio_id, which)
            except Exception as e:  # type only: one portfolio failing leaves the others
                log.warning("couldn't warm a portfolio's figures (%s)", type(e).__name__)
        return ids
    except Exception as e:  # type only
        log.warning("couldn't warm the figures (%s)", type(e).__name__)
        return []


def to_warm_at_start(db: Database) -> list[int]:
    """The portfolios to warm when the app starts (old#549): every one while the cache is on. Most
    starts find the home page's figures current and only look them up (`warm` computes only what
    is stale); after a deploy every one is stale by its code version. Asking for all of them, not
    only where no figure carries the running code version, also finishes a warm an earlier start
    left halfway and covers a rollback. Empty while the cache is off. Never raises."""
    try:
        with db.sessions() as session:
            if figures_cache.token(session) is None:
                return []
            return _shown(session)
    except Exception as e:  # type only
        log.warning("couldn't list the portfolios to warm at start (%s)", type(e).__name__)
        return []


def _warm_one(
    db: Database,
    settings: Settings,
    portfolio_id: int,
    which: Callable[[Session, Portfolio, Settings], Figures],
) -> None:
    with db.sessions() as session:
        portfolio = session.get(Portfolio, portfolio_id)
        if portfolio is None or portfolio.hidden_since is not None:
            return
        for name, compute in which(session, portfolio, settings):
            try:
                compute()
            except Exception as e:  # type only: one figure failing leaves the others
                log.warning("couldn't warm the %s figures (%s)", name, type(e).__name__)
                session.rollback()


class Warmer:
    """The app's background thread that warms after a change made in the app: portfolio ids go
    in a set (asking twice before it gets to one is one run) and one daemon thread, started on
    the first ask, works until `stop`: every portfolio asked for so far gets its home page and
    Data checks in one pass, then their drill-downs one portfolio at a time, and a new ask goes
    before the drill-downs still due (old#559), so a home page waits behind at most one
    portfolio's drill-downs (the start asks for each portfolio in turn)."""

    def __init__(self, db: Database, settings: Settings | None = None) -> None:
        self._db = db
        self._settings = settings
        self._wanted: set[int] = set()
        self._drill: list[int] = []  # home pages warmed, drill-downs still due, in order
        self._wake = threading.Condition()
        self._stopping = False
        self._busy = False
        self._thread: threading.Thread | None = None

    @property
    def thread(self) -> threading.Thread | None:
        return self._thread

    def ask(self, portfolio_id: int) -> None:
        with self._wake:
            if self._stopping:
                return
            self._wanted.add(portfolio_id)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="warmer", daemon=True)
                self._thread.start()
            self._wake.notify_all()

    def _next(self) -> tuple[list[int], int | None] | None:
        """What to do next: every portfolio asked for (their home pages), or else one whose
        drill-downs are still due; None once stopping. New asks go first, so a home page never
        waits behind more than one portfolio's drill-downs."""
        with self._wake:
            while not self._wanted and not self._drill and not self._stopping:
                self._wake.wait()
            if self._stopping:
                return None
            self._busy = True
            if self._wanted:
                homes = sorted(self._wanted)
                self._wanted.clear()
                return homes, None
            return [], self._drill.pop(0)

    def _run(self) -> None:
        try:
            while (step := self._next()) is not None:
                homes, drill = step
                try:  # (neither pass raises)
                    if homes:
                        warmed = warm_homes(self._db, homes, self._settings)
                        with self._wake:
                            self._drill += [i for i in warmed if i not in self._drill]
                    if drill is not None:
                        warm_drill_downs(self._db, [drill], self._settings)
                except Exception as e:  # nothing here may end as an unhandled thread exception
                    log.warning("the warmer failed (%s)", type(e).__name__)
                finally:
                    with self._wake:
                        self._busy = False
                        self._wake.notify_all()
        except Exception as e:
            log.warning("the warmer stopped (%s)", type(e).__name__)

    def wait_idle(self, timeout: float = 60.0) -> bool:
        """Wait until nothing is asked for and nothing is being computed (tests, shutdown)."""
        with self._wake:
            return self._wake.wait_for(
                lambda: not self._wanted and not self._drill and not self._busy, timeout
            )

    def stop(self, timeout: float = 5.0) -> None:
        with self._wake:
            self._stopping = True
            self._wanted.clear()
            self._drill.clear()
            self._wake.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
