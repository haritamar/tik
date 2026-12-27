"""The whole demo, built once in a test run and copied into each test that reads it (#549): a build
takes many seconds, a copy a fraction of one. A test about building builds its own."""

import fcntl
import json
import shutil
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from tik.config import Settings, get_settings, sqlite_url
from tik.db.migrate import migrate
from tik.db.session import open_database
from tik.demo.build import build_demo


@dataclass(frozen=True)
class SharedDemo:
    """A finished build: its data directory, and its portfolio there."""

    folder: Path
    portfolio_id: int
    without_prices: int
    database: str  # a SQLite file's name in the folder, or a Postgres database's


def shared_demo(root: Path, day: date, postgres: Callable[[str], str] | None = None) -> SharedDemo:
    """The demo as of `day`. `root` is a folder that every process of the run sees: the first to
    ask builds it there, and the others wait. `postgres` makes an empty database and says its
    address; without it the database is a SQLite file."""
    root.mkdir(parents=True, exist_ok=True)
    folder, about = root / f"{day}", root / f"{day}.json"
    name = "tik.db" if postgres is None else database_name(root, day)
    with (root / f"{day}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # given up when the file closes
        if not about.exists():
            shutil.rmtree(folder, ignore_errors=True)  # of a build that failed
            url = sqlite_url(folder / name) if postgres is None else postgres(name)
            # Its files in the folder, also when the test that asks first keeps its own in a bucket.
            settings = replace(get_settings(), data_dir=folder, raw_store=folder / "raw",
                               raw_bucket=None, db_url=url)  # fmt: skip
            about.write_text(json.dumps(_build(settings, day)))
    portfolio_id, without_prices = json.loads(about.read_text())
    return SharedDemo(folder, portfolio_id, without_prices, name)


def database_name(root: Path, day: date) -> str:
    """On Postgres: this run's own."""
    return f"tik_demo_{root.stat().st_ino}_{day:%Y%m%d}"


def database_names(root: Path) -> list[str]:
    """The Postgres databases of the run's demos, for the end of the run to drop."""
    return [database_name(root, date.fromisoformat(p.stem)) for p in root.glob("*.lock")]


def _build(settings: Settings, day: date) -> tuple[int, int]:
    migrate(settings)
    db = open_database(settings)
    try:
        built = build_demo(db.sessions, settings, day)
        return built.portfolio_id, built.without_prices
    finally:
        db.close()
