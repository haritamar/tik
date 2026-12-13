"""The sign of life of a server's app that runs its long tasks itself (#139).

Other processes run jobs in the same database (the scheduled `tik job ...` commands, another
instance while a deploy overlaps two), so a job row alone doesn't say whether the process that ran
it still exists. While the app runs, a thread of it writes the time on the rows of the jobs this
process runs (`jobs.heartbeat_at`), and looks at those of other instances: one that stopped
saying so for `marketdata.LOST_AFTER` died with its process (a restart, a crash), so it is
ended and the files it held go back to the queue. A row with no heartbeat (a scheduled command's) is
left to the clock (`marketdata.is_live`)."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import timedelta

from tik.api import import_queue
from tik.api.routes import marketdata
from tik.config import Settings, jobs_elsewhere, tasks_in_process
from tik.db.session import Database

log = logging.getLogger(__name__)
BEAT_EVERY = timedelta(seconds=30)  # well under `marketdata.LOST_AFTER`: a few may fail


def needed(db: Database) -> bool:
    """Only where this process runs jobs and others may too. On one's own computer a job no
    process runs is known at once, and a Cloud Run Job has a timeout."""
    return tasks_in_process() and jobs_elsewhere() and not db.read_only


class Heartbeat:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db, self.settings = db, settings
        self._others: set[int] = set()  # jobs other instances were running at the last look
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="job-heartbeat", daemon=True)

    def start(self) -> None:
        """Say from now on which jobs are this process's, and end what is already lost, before the
        caller resumes the queue."""
        marketdata.set_beating(True)
        self._safely(self._look)
        self.thread.start()

    def stop(self, timeout: float) -> None:
        """Stop, and start no worker any more."""
        self._stop.set()
        marketdata.set_beating(False)
        self.thread.join(timeout=timeout)

    def _run(self) -> None:
        while not self._stop.wait(BEAT_EVERY.total_seconds()):
            self.tick()

    def tick(self) -> None:
        self._safely(lambda: marketdata.beat(self.db))
        if self._safely(self._look) and not self._stop.is_set():
            # Its files may wait: its process died, or it stopped before they were all read.
            import_queue.kick_if_work(None, self.db, self.settings)

    def _look(self) -> bool:
        """End the lost jobs. Whether a job another instance was running is over."""
        marketdata.end_lost(self.db)
        others = marketdata.beating_elsewhere(self.db)
        over = bool(self._others - others)
        self._others = others
        return over

    def _safely(self, step: Callable[[], bool | None]) -> bool:
        """A database that doesn't answer now is asked again at the next beat."""
        try:
            return bool(step())
        except Exception as e:  # type only
            log.warning("a job heartbeat failed (%s)", type(e).__name__)
            return False
