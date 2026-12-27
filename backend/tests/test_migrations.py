import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik import access
from tik.config import GOOGLE_ISSUER, Settings, get_settings
from tik.db import lock
from tik.db.base import RETIRED_COLUMNS, RETIRED_TABLES
from tik.db.enums import (
    AccountKind,
    CashModel,
    CostKind,
    Institution,
    MappingCondition,
    TransactionType,
)
from tik.db.migrate import (
    ReadOnlyError,
    SchemaBehindError,
    alembic_config,
    migrate,
    require_head,
)
from tik.db.models import Account, ActionMapping, Base, Import, Portfolio, PropertyRow, Transaction
from tik.db.seed import SEED_MAPPINGS
from tik.db.session import Database, make_engine, open_database, sqlite_path
from tik.text import normalize_text

pytestmark = pytest.mark.real_migrations


def test_there_is_one_head() -> None:
    """Two branches that each add a migration on the same parent merge without a conflict."""
    heads = ScriptDirectory.from_config(alembic_config(get_settings().db_url)).get_heads()
    assert len(heads) == 1, (
        f"the migrations have {len(heads)} heads ({', '.join(sorted(heads))}): re-point the"
        " down_revision of the one merged last at the other"
    )


def test_upgrade_head_matches_models() -> None:
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "head")
    command.check(cfg)  # autogenerate finds no difference from the models
    engine = make_engine(settings.db_url)
    tables = set(inspect(engine).get_table_names()) - {"alembic_version"}
    # A retired table has left the model and is still in the database.
    assert tables == set(Base.metadata.tables) | RETIRED_TABLES
    assert not RETIRED_TABLES & set(Base.metadata.tables)
    # The same for a retired column, which rows of this release don't name.
    mapped = {f"{t.name}.{c.name}" for t in Base.metadata.tables.values() for c in t.columns}
    assert not RETIRED_COLUMNS & mapped
    stored = {
        f"{table}.{c['name']}": c for table in tables for c in inspect(engine).get_columns(table)
    }
    assert set(stored) == mapped | RETIRED_COLUMNS | {
        f"{table}.{c['name']}"
        for table in RETIRED_TABLES
        for c in inspect(engine).get_columns(table)
    }
    for name in RETIRED_COLUMNS:
        assert stored[name]["nullable"] or stored[name]["default"] is not None, name
    engine.dispose()


def test_downgrade_to_base_and_back() -> None:
    cfg = alembic_config(get_settings().db_url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


def test_migrate_creates_data_dir_and_seeds(isolated_env: Path) -> None:
    assert not isolated_env.exists()
    result = migrate(get_settings())
    assert result.seed.added == len(SEED_MAPPINGS)
    if sqlite_path(get_settings().db_url) is not None:
        assert (isolated_env / "tik.db").is_file()
    assert not (isolated_env / ".lock").exists()  # released
    again = migrate(get_settings())
    assert (again.seed.added, again.seed.updated, again.seed.removed) == (0, 0, 0)
    engine = make_engine(get_settings().db_url)
    with engine.connect() as conn:
        assert len(conn.execute(select(ActionMapping.id)).all()) == len(SEED_MAPPINGS)
    engine.dispose()


@pytest.mark.sqlite_only
def test_migrate_refuses_read_only(isolated_env: Path) -> None:
    settings: Settings = get_settings()
    migrate(settings)
    lock.acquire(settings.lock_path, lock.LockInfo(hostname="elsewhere", pid=1))
    with pytest.raises(ReadOnlyError):
        migrate(settings)


@pytest.mark.sqlite_only
def test_internal_transfer_migration_round_trip() -> None:
    """The INTERNAL_TRANSFER migration widens the CHECK constraint and keeps the others."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    insert = text(
        "INSERT INTO action_mappings (institution, raw_action, description_regex, condition,"
        " normalized_type, priority, is_seed) VALUES ('kraken', 'x', '', 'any', :t, 0, 1)"
    )
    command.upgrade(cfg, "6b21c1482590")
    engine = make_engine(settings.db_url)
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(insert, {"t": "INTERNAL_TRANSFER"})
    engine.dispose()

    command.upgrade(cfg, "head")
    engine = make_engine(settings.db_url)
    with engine.begin() as conn:
        conn.execute(insert, {"t": "INTERNAL_TRANSFER"})
        schema = conn.execute(
            text(
                "SELECT group_concat(sql, ' ') FROM sqlite_master"
                " WHERE tbl_name = 'action_mappings'"
            )
        ).scalar_one()
    for check in ("ck_action_mappings_institution", "ck_action_mappings_mapping_condition"):
        assert check in schema  # other enums' constraints survived the table rebuild
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(insert, {"t": "NOT_A_TYPE"})
    engine.dispose()

    command.downgrade(cfg, "6b21c1482590")  # removes INTERNAL_TRANSFER rows first
    command.upgrade(cfg, "head")


@pytest.mark.sqlite_only
def test_phoenix_migration_round_trip() -> None:
    """The Phoenix migration widens four constraints; going back removes Phoenix's data and the
    new types, which the old constraints can't hold, and keeps everything else."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    migrate(settings)
    engine = make_engine(settings.db_url)
    with Session(engine) as session:
        portfolio = Portfolio(name="o")
        session.add(portfolio)
        session.flush()
        ids = {}
        for institution, kind in (
            (Institution.PHOENIX, AccountKind.PENSION),
            (Institution.SPARK, AccountKind.GEMEL),
        ):
            account = Account(
                portfolio_id=portfolio.id,
                institution=institution,
                display_name="a",
                account_kind=kind,
                cash_model=CashModel.INSIDE,
                base_currency="ILS",
            )
            session.add(account)
            session.flush()
            imp = Import(
                portfolio_id=portfolio.id,
                account_id=account.id,
                institution=institution,
                file_name="f",
                file_sha256=institution.value,
                raw_path="r",
                imported_at=datetime.now(UTC),
            )
            session.add(imp)
            session.flush()
            for ttype in (TransactionType.CASH_DEPOSIT, TransactionType.INSURANCE):
                session.add(
                    Transaction(
                        account_id=account.id,
                        import_id=imp.id,
                        fingerprint=ttype.value,
                        value_date=date(2025, 1, 1),
                        type=ttype,
                        raw_action="x",
                        currency="ILS",
                        amount_ccy=Decimal(1),
                        raw_json={},
                    )
                )
            ids[institution] = account.id
        session.commit()
    engine.dispose()

    command.downgrade(cfg, "a2b98923d226")
    engine = make_engine(settings.db_url)
    with engine.begin() as conn:
        left = conn.execute(text("SELECT account_id, type FROM transactions ORDER BY id")).all()
        institutions = conn.execute(text("SELECT institution FROM accounts")).scalars().all()
        phoenix_maps = conn.execute(
            text("SELECT count(*) FROM action_mappings WHERE institution = 'phoenix'")
        ).scalar_one()
    engine.dispose()
    spark = ids[Institution.SPARK]
    assert [tuple(r) for r in left] == [(spark, "CASH_DEPOSIT"), (spark, "UNKNOWN")]
    assert institutions == ["spark"] and phoenix_maps == 0
    command.upgrade(cfg, "head")


@pytest.mark.sqlite_only
def test_clal_migration_round_trip() -> None:
    """The Clal migration widens the institution constraints; going back removes Clal's data
    (its accounts, rows, imports and mappings), which the old constraints can't hold, and keeps
    everything else."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    migrate(settings)
    engine = make_engine(settings.db_url)
    with Session(engine) as session:
        portfolio = Portfolio(name="o")
        session.add(portfolio)
        session.flush()
        ids = {}
        for institution, kind in (
            (Institution.CLAL, AccountKind.PENSION),
            (Institution.PHOENIX, AccountKind.PENSION),
        ):
            account = Account(
                portfolio_id=portfolio.id,
                institution=institution,
                display_name="a",
                account_kind=kind,
                cash_model=CashModel.INSIDE,
                base_currency="ILS",
            )
            session.add(account)
            session.flush()
            imp = Import(
                portfolio_id=portfolio.id,
                account_id=account.id,
                institution=institution,
                file_name="f",
                file_sha256=institution.value,
                raw_path="r",
                imported_at=datetime.now(UTC),
            )
            session.add(imp)
            session.flush()
            session.add(
                Transaction(
                    account_id=account.id,
                    import_id=imp.id,
                    fingerprint=institution.value,
                    value_date=date(2025, 1, 1),
                    type=TransactionType.CASH_DEPOSIT,
                    raw_action="x",
                    currency="ILS",
                    amount_ccy=Decimal(1),
                    raw_json={},
                )
            )
            ids[institution] = account.id
        session.commit()
    engine.dispose()

    command.downgrade(cfg, "cd5cb6c5ab6e")
    engine = make_engine(settings.db_url)
    with engine.begin() as conn:
        left = conn.execute(text("SELECT account_id FROM transactions")).scalars().all()
        institutions = conn.execute(text("SELECT institution FROM accounts")).scalars().all()
        imports = conn.execute(text("SELECT institution FROM imports")).scalars().all()
        clal_maps = conn.execute(
            text("SELECT count(*) FROM action_mappings WHERE institution = 'clal'")
        ).scalar_one()
    engine.dispose()
    assert left == [ids[Institution.PHOENIX]]
    assert institutions == imports == ["phoenix"] and clal_maps == 0
    command.upgrade(cfg, "head")


@pytest.mark.sqlite_only
def test_report_cadence_migration() -> None:
    """The cadence column takes the cadences or NULL, and keeps the accounts' other
    constraints through the table rebuild."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "head")
    engine = make_engine(settings.db_url)
    insert = text(
        "INSERT INTO accounts (portfolio_id, institution, display_name, account_kind, cash_model,"
        " base_currency, report_cadence) VALUES (:o, 'otsar', 'a', 'bank_securities', 'outside',"
        " 'ILS', :c)"
    )
    with engine.begin() as conn:
        portfolio_id = conn.execute(
            text("INSERT INTO portfolios (name, locale) VALUES ('o', 'he')")
        ).lastrowid
        for cadence in ("monthly", "quarterly", "yearly", "on_fetch", None):
            conn.execute(insert, {"o": portfolio_id, "c": cadence})
        schema = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE name = 'accounts'")
        ).scalar_one()
    for check in ("ck_accounts_institution", "ck_accounts_portfolio_group"):
        assert check in schema
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(insert, {"o": portfolio_id, "c": "weekly"})
    engine.dispose()
    command.downgrade(cfg, "885a7434ec26")
    command.upgrade(cfg, "head")


def test_yearly_cadence_migration() -> None:
    """Accounts keep their cadence, "yearly" is taken after it only, and going back returns an
    account set to it to its source's (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "4318dcbf6885")
    engine = make_engine(settings.db_url)
    insert = text(
        "INSERT INTO accounts (portfolio_id, institution, display_name, account_kind, cash_model,"
        " base_currency, report_cadence) VALUES (:o, 'clal', :n, 'pension', 'inside', 'ILS', :c)"
    )
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO portfolios (name, locale) VALUES ('o', 'he')"))
        portfolio_id = conn.execute(text("SELECT id FROM portfolios")).scalar_one()
        for name, cadence in (("set", "monthly"), ("default", None)):
            conn.execute(insert, {"o": portfolio_id, "n": name, "c": cadence})
        # A row that goes with its account: rebuilding the table on SQLite must keep it.
        conn.execute(
            text(
                "INSERT INTO notifications (user_id, code, key, account_id, created_at) "
                "SELECT (SELECT min(id) FROM users), 'report_due', 'k', id, '2026-01-01 00:00:00' "
                "FROM accounts WHERE display_name = 'set'"
            )
        )

    def refused(cadence: str) -> None:
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(insert, {"o": portfolio_id, "n": "refused", "c": cadence})

    def stored() -> dict[str, str | None]:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT display_name, report_cadence FROM accounts"))
            return {r.display_name: r.report_cadence for r in rows}

    refused("yearly")
    command.upgrade(cfg, "d8a3f6c1e475")
    assert stored() == {"set": "monthly", "default": None}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM notifications")).scalar_one() == 1
    refused("weekly")
    with engine.begin() as conn:
        conn.execute(insert, {"o": portfolio_id, "n": "policy", "c": "yearly"})
    command.downgrade(cfg, "4318dcbf6885")
    assert stored() == {"set": "monthly", "default": None, "policy": None}
    refused("yearly")
    engine.dispose()
    command.upgrade(cfg, "head")


@pytest.mark.sqlite_only
def test_transfer_outcome_migration() -> None:
    """The outcome takes sold, given, elsewhere or NULL, and the transactions keep their other
    constraints through the table rebuild."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "head")
    engine = make_engine(settings.db_url)
    with engine.begin() as conn:
        schema = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE name = 'transactions'")
        ).scalar_one()
    for check in ("ck_transactions_transaction_type", "ck_transactions_transfer_outcome"):
        assert check in schema
    for value in ("sold", "given", "elsewhere"):
        assert f"'{value}'" in schema
    assert "transfer_outcome_at" in schema
    engine.dispose()
    command.downgrade(cfg, "b7e4d2c19a05")
    engine = make_engine(settings.db_url)
    with engine.begin() as conn:
        columns = {c["name"] for c in inspect(conn).get_columns("transactions")}
    assert not {"transfer_outcome", "transfer_outcome_at"} & columns
    engine.dispose()
    command.upgrade(cfg, "head")


def _portfolio_scoped_rows(conn, column: str, table: str) -> dict[str, list[tuple]]:  # type: ignore[no-untyped-def]
    """Every row of the tables that carry the portfolio id, keyed by table, ids included."""
    return {
        "owners": [
            tuple(r)
            for r in conn.execute(text(f"SELECT id, name, locale FROM {table} ORDER BY id"))
        ],
        "accounts": [
            tuple(r) for r in conn.execute(text(f"SELECT id, {column} FROM accounts ORDER BY id"))
        ],
        "imports": [
            tuple(r) for r in conn.execute(text(f"SELECT id, {column} FROM imports ORDER BY id"))
        ],
        "memberships": [
            tuple(r)
            for r in conn.execute(
                text(f"SELECT id, user_id, {column}, role FROM memberships ORDER BY id")
            )
        ],
    }


@pytest.mark.sqlite_only
def test_owner_to_portfolio_rename_keeps_every_row() -> None:
    """The rename keeps rows and ids, points every foreign key at the portfolio, leaves nothing
    named after the owner behind (indexes and constraints included), and going back restores
    the old names."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "a9d4e6b1c730")  # the last revision with the old names
    engine = make_engine(settings.db_url)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO owners (id, name, locale) VALUES (7, 'a', 'he')"))
        conn.execute(text("INSERT INTO owners (id, name, locale) VALUES (9, 'b', 'en')"))
        conn.execute(
            text(
                "INSERT INTO users (id, google_sub, email, name, locale, is_local)"
                " VALUES (3, 'sub-3', 'u@example.com', 'u', 'he', 0)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO memberships (id, user_id, owner_id, role) VALUES (1, 3, 7, 'manage'),"
                " (2, 3, 9, 'view')"
            )
        )
        for account_id, owner_id in ((11, 7), (12, 7), (13, 9)):
            conn.execute(
                text(
                    "INSERT INTO accounts (id, owner_id, institution, display_name, account_kind,"
                    " cash_model, base_currency) VALUES (:i, :o, 'otsar', 'a', 'bank_securities',"
                    " 'outside', 'ILS')"
                ),
                {"i": account_id, "o": owner_id},
            )
        for import_id, owner_id, account_id in ((21, 7, 11), (22, 9, 13)):
            conn.execute(
                text(
                    "INSERT INTO imports (id, owner_id, account_id, file_name, file_sha256,"
                    " raw_path, imported_at, status) VALUES (:i, :o, :a, 'f', :h, 'r',"
                    " '2025-01-01 00:00:00', 'committed')"
                ),
                {"i": import_id, "o": owner_id, "a": account_id, "h": str(import_id)},
            )
        conn.execute(
            text(
                "INSERT INTO transactions (id, account_id, import_id, fingerprint, value_date,"
                " type, raw_action, currency, amount_ccy, commission, custody_fee, tax_il,"
                " tax_foreign, raw_json) VALUES (31, 11, 21, 'x', '2025-01-01', 'CASH_DEPOSIT',"
                " 'x', 'ILS', '1', '0', '0', '0', '0', '{}')"
            )
        )
        before = _portfolio_scoped_rows(conn, "owner_id", "owners")
    engine.dispose()

    command.upgrade(cfg, "head")
    engine = make_engine(settings.db_url)
    with engine.begin() as conn:
        after = _portfolio_scoped_rows(conn, "portfolio_id", "portfolios")
        assert after == before  # same rows, same ids, same links
        assert conn.execute(text("SELECT count(*) FROM transactions")).scalar_one() == 1
        assert conn.execute(text("PRAGMA foreign_key_check")).all() == []
        names = conn.execute(
            text("SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")
        ).all()
        # 'owner' as a value (who paid a property's price, #397) names no owner of a portfolio.
        leftovers = [
            name for name, sql in names
            if "owner" in name or "owner" in (sql or "").replace("'owner'", "")
        ]  # fmt: skip
        assert leftovers == []
        index_names = {n for n, _ in names}
        assert {
            "ix_accounts_portfolio_id",
            "ix_imports_portfolio_id",
            "ix_memberships_portfolio_id",
        } <= index_names
        memberships = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE name = 'memberships'")
        ).scalar_one()
        assert "uq_memberships_user_id_portfolio_id" in memberships
        assert "fk_memberships_portfolio_id_portfolios" in memberships
        with pytest.raises(IntegrityError):  # the unique pair still holds
            conn.execute(
                text("INSERT INTO memberships (user_id, portfolio_id, role) VALUES (3, 7, 'view')")
            )
    engine.dispose()

    command.downgrade(cfg, "a9d4e6b1c730")
    engine = make_engine(settings.db_url)
    with engine.begin() as conn:
        assert _portfolio_scoped_rows(conn, "owner_id", "owners") == before
        assert conn.execute(text("PRAGMA foreign_key_check")).all() == []
        names = {n for (n,) in conn.execute(text("SELECT name FROM sqlite_master"))}
        assert "owners" in names and "portfolios" not in names
        assert "ix_accounts_owner_id" in names and "ix_accounts_portfolio_id" not in names
    engine.dispose()
    command.upgrade(cfg, "head")
    command.check(cfg)


@pytest.mark.sqlite_only
def test_security_classifications_migration() -> None:
    """The table takes a class, region and style from their lists or NULL, and goes with a
    downgrade."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "head")
    engine = make_engine(settings.db_url)
    insert = text(
        "INSERT INTO security_classifications (security_id, asset_class, region, style,"
        " guaranteed, manager, updated_at) VALUES (:s, :c, :r, :y, 0, NULL, '2026-11-28 00:00:00')"
    )
    with engine.begin() as conn:
        for i, row in enumerate([("bonds", "israel", "government"), (None, None, None)], start=1):
            conn.execute(
                text(
                    "INSERT INTO securities (id, name, currency, price_unit, kind)"
                    " VALUES (:i, 's', 'ILS', 'major', 'etf')"
                ),
                {"i": i},
            )
            conn.execute(insert, {"s": i, "c": row[0], "r": row[1], "y": row[2]})
        schema = conn.execute(
            text("SELECT sql FROM sqlite_master WHERE name = 'security_classifications'")
        ).scalar_one()
    for check in (
        "ck_security_classifications_asset_class",
        "ck_security_classifications_region",
        "ck_security_classifications_style",
    ):
        assert check in schema
    for bad in (
        {"c": "gold", "r": None, "y": None},
        {"c": None, "r": "mars", "y": None},
        {"c": None, "r": None, "y": "flashy"},
    ):
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO securities (id, name, currency, price_unit, kind)"
                    " VALUES (9, 's', 'ILS', 'major', 'etf')"
                )
            )
            conn.execute(insert, {"s": 9, **bad})
    engine.dispose()
    command.downgrade(cfg, "ae04eae1c6a8")
    engine = make_engine(settings.db_url)
    assert "security_classifications" not in inspect(engine).get_table_names()
    engine.dispose()
    command.upgrade(cfg, "head")


def test_only_revisions_up_to_the_postgres_baseline_are_single_dialect() -> None:
    """A revision after the baseline must run on SQLite and Postgres alike: none may be
    marked `sqlite_only` or `postgres_only`, or it would silently do nothing on one of them."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    script = ScriptDirectory.from_config(cfg)
    baseline = "c9f2b6a8d4e1"
    before = {r.revision for r in script.iterate_revisions(baseline, "base")}
    for rev in script.walk_revisions():
        source = Path(rev.path).read_text(encoding="utf-8")
        marked = "sqlite_only" in source or "postgres_only" in source
        if rev.revision not in before:
            assert not marked, f"{rev.revision} is single-dialect after the baseline"
        else:
            assert marked, f"{rev.revision} before the baseline isn't marked"


def _database_at(revision: str | None) -> Database:
    db = open_database(get_settings())
    with db.engine.begin() as conn:
        conn.execute(text("DELETE FROM alembic_version"))
        if revision is not None:
            conn.execute(text("INSERT INTO alembic_version VALUES (:r)"), {"r": revision})
    return db


def test_require_head_serves_head_and_newer_but_not_behind() -> None:
    from tik.db import migrate as migrate_module

    settings = get_settings()
    migrate(settings)
    script = ScriptDirectory.from_config(alembic_config(settings.db_url))
    head = script.get_current_head()
    assert head is not None
    older = script.get_revision(head).down_revision
    assert isinstance(older, str)

    db = _database_at(head)
    require_head(db, settings)  # at head: serve
    db.close()

    db = _database_at("ffffffffffff")  # a revision this code doesn't know: a newer release
    # alembic's logging setup (run by migrate) disables the logger and drops root's handlers
    migrate_module.log.disabled = False
    seen: list[str] = []

    class Catch(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.getMessage())

    handler = Catch(level=logging.WARNING)
    migrate_module.log.addHandler(handler)
    try:
        require_head(db, settings)
    finally:
        migrate_module.log.removeHandler(handler)
    assert seen == ["the database schema is newer than this version of tik; serving it"]
    db.close()

    for behind in (older, None):  # an earlier revision, or an empty database
        db = _database_at(behind)
        with pytest.raises(SchemaBehindError):
            require_head(db, settings)
        db.close()


def test_action_mappings_per_portfolio_migration_keeps_every_portfolios_classification() -> None:
    """Before the migration every non-seed row applied to all portfolios; afterwards each
    portfolio has its own copy and classifies exactly as before, and a later seed sync recreates
    the seed that a user's override had mutated."""
    from tik.importers.base import ReportFile
    from tik.importers.detect import parse_file
    from tik.importers.mapping import MappingRule
    from tik.ingest.staging import mapping_rules

    from .synthetic import make_synthetic as ms

    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "f2a427a4b509")
    overridden = (normalize_text("קניה רצף"), "spark")
    engine = make_engine(settings.db_url)
    columns = (
        "institution, raw_action, description_regex, condition, normalized_type, priority, is_seed"
    )
    insert = text(f"INSERT INTO action_mappings ({columns}) VALUES (:i, :a, :d, :c, :t, :p, :s)")
    with engine.begin() as conn:
        for name in ("one", "two"):
            conn.execute(
                text("INSERT INTO portfolios (name, locale) VALUES (:n, 'he')"), {"n": name}
            )
        for m in SEED_MAPPINGS:
            if (normalize_text(m.raw_action), m.institution.value) == overridden:
                continue  # mutated below
            values = (m.institution.value, normalize_text(m.raw_action), m.description_regex)
            values += (m.condition.value, m.normalized_type.value, m.priority, True)
            conn.execute(insert, dict(zip("iadctps", values, strict=True)))
        user_rows = [
            (
                "spark",
                normalize_text("קניה רצף"),
                "",
                "any",
                "SELL",
                10,
                False,
            ),  # the seed, overridden in place
            ("spark", normalize_text("שונות מזומן בשח"), "^התאמה$", "any", "FEE_OTHER", 10, False),
        ]
        for i, a, d, c, t, p, s in user_rows:
            conn.execute(insert, {"i": i, "a": a, "d": d, "c": c, "t": t, "p": p, "s": s})
        old = conn.execute(
            text(
                "SELECT institution, raw_action, normalized_type, condition, description_regex,"
                " priority FROM action_mappings"
            )
        ).all()
    old_rules = [
        MappingRule(Institution(i), a, TransactionType(t), MappingCondition(c), d, p)
        for i, a, t, c, d, p in old
    ]
    engine.dispose()

    def classify(rules: list[MappingRule]) -> list[TransactionType]:
        file = ReportFile("s.xlsx", ms.spark_transactions_xlsx(ms.SPARK_TXS))
        return [r.type for r in parse_file(file, rules).transactions]

    before = classify(old_rules)
    assert TransactionType.SELL in before and TransactionType.UNKNOWN not in before

    migrate(settings)  # upgrades, then syncs the seeds
    engine = make_engine(settings.db_url)
    with Session(engine) as session:
        portfolio_ids = list(session.scalars(select(Portfolio.id).order_by(Portfolio.id)))
        assert len(portfolio_ids) == 2
        own = session.execute(
            select(ActionMapping.portfolio_id, ActionMapping.raw_action, ActionMapping.priority)
            .where(ActionMapping.is_seed.is_(False))
            .order_by(ActionMapping.portfolio_id, ActionMapping.raw_action)
        ).all()
        assert [(p, a, pr) for p, a, pr in own] == [
            (pid, a, 10) for pid in portfolio_ids for a in sorted(("קניה רצף", "שונות מזומן בשח"))
        ]
        seeds = session.scalars(
            select(ActionMapping).where(ActionMapping.portfolio_id.is_(None))
        ).all()
        assert len(seeds) == len(SEED_MAPPINGS)  # the overridden seed is back
        assert not session.scalars(
            select(ActionMapping).where(
                ActionMapping.portfolio_id.is_(None), ActionMapping.is_seed.is_(False)
            )
        ).all()
        for pid in portfolio_ids:
            assert classify(mapping_rules(session, pid)) == before
    engine.dispose()

    command.downgrade(cfg, "f2a427a4b509")  # one global row per key again
    engine = make_engine(settings.db_url)
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT raw_action, is_seed FROM action_mappings WHERE NOT is_seed"
                " AND raw_action IN ('קניה רצף', 'שונות מזומן בשח')"
            )
        ).all()
    engine.dispose()
    assert sorted((a, bool(s)) for a, s in rows) == [
        ("קניה רצף", False),
        ("שונות מזומן בשח", False),
    ]
    command.upgrade(cfg, "head")


def test_external_id_per_account_migration() -> None:
    """Rows, ids and the other constraints survive the swap; an id may then repeat in another
    account but not in its own; the downgrade refuses while one repeats."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "dd3ed22a7e58")

    def transaction(account: int, external_id: str | None) -> dict[str, object]:
        return {"account": account, "external_id": external_id, "print": external_id or "f"}

    def add(*rows: dict[str, object]) -> None:  # plain SQL: the model has later columns
        engine = make_engine(settings.db_url)
        insert = text(
            "INSERT INTO transactions (account_id, import_id, fingerprint, external_id, value_date,"
            " type, raw_action, currency, amount_ccy, commission, custody_fee, tax_il, tax_foreign,"
            " raw_json) VALUES (:account, 1, :print, :external_id, '2026-01-02', 'CASH_DEPOSIT',"
            " 'deposit', 'USD', '10.5', '0', '0', '0', '0', '{}')"
        )
        try:
            with engine.begin() as conn:
                for row in rows:
                    conn.execute(insert, row)
        finally:
            engine.dispose()

    def stored() -> list[tuple[object, ...]]:
        engine = make_engine(settings.db_url)
        with engine.connect() as conn:
            found = conn.execute(text("SELECT * FROM transactions ORDER BY id")).mappings().all()
        engine.dispose()
        return [tuple(str(r[k]) for k in sorted(r)) for r in found]

    def checks() -> set[str | None]:
        engine = make_engine(settings.db_url)
        names = {c["name"] for c in inspect(engine).get_check_constraints("transactions")}
        names |= {i["name"] for i in inspect(engine).get_indexes("transactions")
                  if not i.get("duplicates_constraint")}  # fmt: skip
        engine.dispose()
        return names

    engine = make_engine(settings.db_url)
    with engine.begin() as conn:  # plain SQL: the model has columns this revision doesn't
        for i in (1, 2):
            conn.execute(
                text("INSERT INTO portfolios (id, name, locale) VALUES (:i, :n, 'he')"),
                {"i": i, "n": "AB"[i - 1]},
            )
            conn.execute(
                text(
                    "INSERT INTO accounts (id, portfolio_id, display_name, institution, "
                    "account_kind, base_currency, cash_model) VALUES "
                    "(:i, :i, 'Kraken', 'kraken', 'crypto', 'USD', 'inside')"
                ),
                {"i": i},
            )
        conn.execute(
            text(
                "INSERT INTO imports (id, portfolio_id, account_id, file_name, file_sha256, "
                "raw_path, imported_at, status) VALUES "
                "(1, 1, 1, 'k.zip', :sha, 'k.zip', '2026-01-03 00:00:00.000000', 'staged')"
            ),
            {"sha": "0" * 64},
        )
    engine.dispose()
    add(transaction(1, "TX1"), transaction(1, None), transaction(2, None))
    with pytest.raises(IntegrityError):
        add(transaction(2, "TX1"))
    before, kept = stored(), checks()

    command.upgrade(cfg, "b5e9c3d17a42")
    assert stored() == before and checks() == kept
    add(transaction(2, "TX1"))
    with pytest.raises(IntegrityError):
        add(transaction(2, "TX1"))
    with pytest.raises(RuntimeError, match="two accounts hold the same"):
        command.downgrade(cfg, "dd3ed22a7e58")
    engine = make_engine(settings.db_url)
    with engine.begin() as conn:  # nothing left behind: it works once the repeat is gone
        conn.execute(text("DELETE FROM transactions WHERE account_id = 2 AND external_id = 'TX1'"))
    engine.dispose()
    command.downgrade(cfg, "dd3ed22a7e58")
    assert stored() == before and checks() == kept


def test_devices_from_before_the_kinds_are_told_of_approvals_only() -> None:
    """Also those the previous release saves after a rollback: its insert names no kind."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "df126464b9ff")
    engine = make_engine(settings.db_url)
    with engine.connect() as conn:
        user_id = conn.execute(text("SELECT id FROM users")).scalar_one()
    add = text(
        "INSERT INTO push_devices (user_id, address, p256dh, auth, created_at) "
        "VALUES (:user, :address, 'k', 'a', '2026-01-01 00:00:00')"
    )
    with engine.begin() as conn:
        conn.execute(add, {"user": user_id, "address": "before"})
    command.upgrade(cfg, "4318dcbf6885")
    with engine.begin() as conn:
        conn.execute(add, {"user": user_id, "address": "rolled back"})
        kinds = conn.execute(
            text(
                "SELECT approvals, report_due_since, invitations_since, updates_failing_since "
                "FROM push_devices"
            )
        ).all()
    engine.dispose()
    assert [tuple(k) for k in kinds] == [(True, None, None, None)] * 2


def test_import_queue_statuses_migration() -> None:
    """Imports keep their status and jobs their kind, the queue's statuses and job kind are taken
    after it only, and going back discards a file not yet read and the worker's jobs (on both
    databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "aadb679f163b")
    engine = make_engine(settings.db_url)
    insert = text(
        "INSERT INTO imports (portfolio_id, file_name, file_sha256, raw_path, imported_at, status)"
        " VALUES (:o, :n, 'sha', 'raw', '2026-01-01 00:00:00', :s)"
    )
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO portfolios (name, locale) VALUES ('o', 'he')"))
        portfolio_id = conn.execute(text("SELECT id FROM portfolios")).scalar_one()
        for status in ("staged", "committed"):
            conn.execute(insert, {"o": portfolio_id, "n": status, "s": status})

    def refused(status: str) -> None:
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(insert, {"o": portfolio_id, "n": "refused", "s": status})

    def stored() -> dict[str, str]:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT file_name, status FROM imports"))
            return {r.file_name: r.status for r in rows}

    job = text("INSERT INTO jobs (kind, status, created_at) VALUES (:k, 'pending', '2026-01-01')")

    def job_refused(kind: str) -> None:
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(job, {"k": kind})

    def jobs() -> list[str]:
        with engine.connect() as conn:
            return sorted(conn.execute(text("SELECT kind FROM jobs")).scalars())

    refused("queued")
    job_refused("import_queue")
    with engine.begin() as conn:
        conn.execute(job, {"k": "rebuild"})
    command.upgrade(cfg, "b5e2d7a9c3f1")
    assert stored() == {"staged": "staged", "committed": "committed"}
    assert jobs() == ["rebuild"]
    refused("waiting")
    job_refused("imports")
    with engine.begin() as conn:
        for status in ("queued", "processing", "failed"):
            conn.execute(insert, {"o": portfolio_id, "n": status, "s": status})
        conn.execute(job, {"k": "import_queue"})
    assert jobs() == ["import_queue", "rebuild"]
    command.downgrade(cfg, "aadb679f163b")
    assert jobs() == ["rebuild"]
    job_refused("import_queue")
    assert stored() == {
        "staged": "staged",
        "committed": "committed",
        "queued": "discarded",
        "processing": "discarded",
        "failed": "discarded",
    }
    refused("queued")
    engine.dispose()
    command.upgrade(cfg, "head")


def test_import_queue_columns_migration() -> None:
    """The queue's columns are added empty, existing imports keep everything, a row can take
    them and a preview or error as JSON, and going back drops them without losing a row (on both
    databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "b5e2d7a9c3f1")
    engine = make_engine(settings.db_url)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO portfolios (name, locale) VALUES ('o', 'he')"))
        portfolio_id = conn.execute(text("SELECT id FROM portfolios")).scalar_one()
        conn.execute(
            text(
                "INSERT INTO imports (portfolio_id, file_name, file_sha256, raw_path, imported_at,"
                " status) VALUES (:o, 'a.xls', 'sha', 'raw', '2026-01-01 00:00:00', 'staged')"
            ),
            {"o": portfolio_id},
        )
    new = {"uploaded_by", "file_modified", "queued_at", "processing_since", "ready_at",
           "preview_json", "preview_due", "error_json"}  # fmt: skip

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("imports")}

    assert not new & columns()
    command.upgrade(cfg, "a93e96dd9b61")
    assert new <= columns()
    assert "ix_imports_status" in {i["name"] for i in inspect(engine).get_indexes("imports")}
    with engine.connect() as conn:
        row = conn.execute(text("SELECT file_name, status, uploaded_by, preview_json FROM imports"))
        assert [tuple(r) for r in row] == [("a.xls", "staged", None, None)]
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE imports SET uploaded_by = 7, queued_at = '2026-01-02 00:00:00',"
                " preview_json = :p, error_json = :e"
            ),
            {"p": '{"ready": true}', "e": '{"code": "x"}'},
        )
    command.downgrade(cfg, "b5e2d7a9c3f1")
    assert not new & columns()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM imports")).scalar_one() == 1
    engine.dispose()


def test_import_runs_migration() -> None:
    """The run table and the imports' run columns are added empty, existing imports keep
    everything, a run takes its progress as JSON, and going back drops them without losing a file
    (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "a93e96dd9b61")
    engine = make_engine(settings.db_url)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO portfolios (name, locale) VALUES ('o', 'he')"))
        portfolio_id = conn.execute(text("SELECT id FROM portfolios")).scalar_one()
        conn.execute(
            text(
                "INSERT INTO imports (portfolio_id, file_name, file_sha256, raw_path, imported_at,"
                " status) VALUES (:o, 'a.xls', 'sha', 'raw', '2026-01-01 00:00:00', 'staged')"
            ),
            {"o": portfolio_id},
        )
    new = {"commit_run_id", "commit_seen", "commit_order"}

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("imports")}

    assert not new & columns() and "import_runs" not in inspect(engine).get_table_names()
    command.upgrade(cfg, "2d8d59db1bd4")
    assert new <= columns() and "import_runs" in inspect(engine).get_table_names()
    assert "ix_imports_commit_run_id" in {i["name"] for i in inspect(engine).get_indexes("imports")}
    with engine.begin() as conn:
        row = conn.execute(text("SELECT file_name, status, commit_run_id FROM imports"))
        assert [tuple(r) for r in row] == [("a.xls", "staged", None)]
        conn.execute(
            text(
                "INSERT INTO import_runs (portfolio_id, user_id, created_at, count, saved,"
                " not_saved) VALUES (:o, 1, '2026-01-02 00:00:00', 2, 1, :n)"
            ),
            {
                "o": portfolio_id,
                "n": '[{"id": 3, "file_name": "b.xls", "code": "preview_changed"}]',
            },
        )
        run_id = conn.execute(text("SELECT id FROM import_runs")).scalar_one()
        conn.execute(
            text("UPDATE imports SET commit_run_id = :r, commit_seen = 'tok', commit_order = 0"),
            {"r": run_id},
        )
    command.downgrade(cfg, "a93e96dd9b61")
    assert not new & columns() and "import_runs" not in inspect(engine).get_table_names()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM imports")).scalar_one() == 1
    engine.dispose()
    command.upgrade(cfg, "head")


def test_bond_kind_migration() -> None:
    """Securities keep their kind, "bond" is taken after it only, and going back returns a bond
    to the ETF default (on both databases); a row that refers to a security survives."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "b4e81c2d7a39")
    engine = make_engine(settings.db_url)
    insert = text(
        "INSERT INTO securities (name, tase_number, currency, price_unit, kind)"
        " VALUES (:n, :t, 'ILS', 'agorot', :k)"
    )
    with engine.begin() as conn:
        conn.execute(insert, {"n": "fund", "t": "1000001", "k": "mutual_fund"})
        conn.execute(
            text(
                "INSERT INTO fund_metadata (security_id, is_manual) "
                "SELECT id, true FROM securities WHERE name = 'fund'"
            )
        )

    def refused(kind: str) -> None:
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(insert, {"n": "refused", "t": "1000009", "k": kind})

    def stored() -> dict[str, str]:
        with engine.connect() as conn:
            return {r.name: r.kind for r in conn.execute(text("SELECT name, kind FROM securities"))}

    refused("bond")
    command.upgrade(cfg, "a3f9d2c6b851")
    assert stored() == {"fund": "mutual_fund"}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM fund_metadata")).scalar_one() == 1
    refused("option")
    with engine.begin() as conn:
        conn.execute(insert, {"n": "bond", "t": "1000002", "k": "bond"})
    command.downgrade(cfg, "b4e81c2d7a39")
    assert stored() == {"fund": "mutual_fund", "bond": "etf"}
    refused("bond")
    engine.dispose()
    command.upgrade(cfg, "head")


def test_kind_source_migration() -> None:
    """Securities keep their kind with no source, the previous release (which doesn't name the
    column) still adds one, only the known sources are taken, and going back keeps the rows."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "b4e7d2a9c613")
    engine = make_engine(settings.db_url)
    insert = text(
        "INSERT INTO securities (name, currency, price_unit, kind, no_ticker)"
        " VALUES (:n, 'ILS', 'agorot', 'bond', false)"
    )
    with engine.begin() as conn:
        conn.execute(insert, {"n": "before"})
    command.upgrade(cfg, "c6f1a8d3e527")
    with engine.begin() as conn:
        conn.execute(insert, {"n": "after"})
        stored = conn.execute(text("SELECT kind_source FROM securities")).scalars().all()
        assert stored == [None, None]
        conn.execute(text("UPDATE securities SET kind_source = 'manual'"))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text("UPDATE securities SET kind_source = 'guess'"))
    command.downgrade(cfg, "b4e7d2a9c613")
    with engine.connect() as conn:
        kinds = conn.execute(text("SELECT kind FROM securities")).scalars().all()
        assert kinds == ["bond", "bond"]
    engine.dispose()
    command.upgrade(cfg, "head")


def test_priced_ticker_migration() -> None:
    """Securities keep their rows both ways, with no ticker recorded, and the previous release's
    insert, which doesn't name the column, still works (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "c6f1a8d3e527")
    engine = make_engine(settings.db_url)
    insert = text(
        "INSERT INTO securities (name, currency, price_unit, kind, no_ticker)"
        " VALUES (:n, 'ILS', 'agorot', 'bond', false)"
    )
    with engine.begin() as conn:
        conn.execute(insert, {"n": "before"})
    command.upgrade(cfg, "d3f7b2c9e641")
    with engine.begin() as conn:
        conn.execute(insert, {"n": "after"})
        stored = conn.execute(text("SELECT priced_ticker FROM securities")).scalars().all()
        assert stored == [None, None]
    command.downgrade(cfg, "c6f1a8d3e527")
    with engine.connect() as conn:
        assert len(conn.execute(text("SELECT id FROM securities")).all()) == 2
    engine.dispose()
    command.upgrade(cfg, "head")


def test_unit_changed_migration() -> None:
    """Securities keep their rows both ways, none flagged, and the previous release's insert, which
    doesn't name the column, still works (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "d3f7b2c9e641")
    engine = make_engine(settings.db_url)
    insert = text(
        "INSERT INTO securities (name, currency, price_unit, kind, no_ticker)"
        " VALUES (:n, 'ILS', 'agorot', 'bond', false)"
    )
    with engine.begin() as conn:
        conn.execute(insert, {"n": "before"})
    command.upgrade(cfg, "e8b4d1a6f352")
    with engine.begin() as conn:
        conn.execute(insert, {"n": "after"})
        stored = conn.execute(text("SELECT unit_changed FROM securities")).scalars().all()
        assert [bool(v) for v in stored] == [False, False]
    command.downgrade(cfg, "d3f7b2c9e641")
    with engine.connect() as conn:
        assert len(conn.execute(text("SELECT id FROM securities")).all()) == 2
    engine.dispose()
    command.upgrade(cfg, "head")


def test_kind_claims_migration() -> None:
    """Claims and their sources survive, "kind" is taken after it only, and going back drops the
    claims about a kind (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "e6b3d9f2a714")
    engine = make_engine(settings.db_url)
    claim = text(
        "INSERT INTO security_claims (security_id, field, value, status, created_at)"
        " SELECT id, :f, 'x', 'pending', '2026-01-01 00:00:00' FROM securities"
    )
    source = text(
        "INSERT INTO security_claim_sources (claim_id, import_id)"
        " SELECT c.id, i.id FROM security_claims c, imports i WHERE c.field = :f"
    )
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO portfolios (name, locale) VALUES ('o', 'he')"))
        conn.execute(text(
            "INSERT INTO imports (portfolio_id, file_name, file_sha256, raw_path, imported_at,"
            " status) SELECT id, 'n', 'sha', 'raw', '2026-01-01 00:00:00', 'committed'"
            " FROM portfolios"))  # fmt: skip
        conn.execute(text(
            "INSERT INTO securities (name, currency, price_unit, kind)"
            " VALUES ('fund', 'ILS', 'agorot', 'etf')"))  # fmt: skip
        conn.execute(claim, {"f": "symbol"})
        conn.execute(source, {"f": "symbol"})

    def refused(field: str) -> None:
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(claim, {"f": field})

    def stored() -> list[str]:
        with engine.connect() as conn:
            return list(conn.execute(text(
                "SELECT c.field FROM security_claims c JOIN security_claim_sources s"
                " ON s.claim_id = c.id ORDER BY c.id")).scalars())  # fmt: skip

    refused("kind")
    command.upgrade(cfg, "b8c4d1e7f52a")
    assert stored() == ["symbol"]
    refused("name")
    with engine.begin() as conn:
        conn.execute(claim, {"f": "kind"})
        conn.execute(source, {"f": "kind"})
    assert stored() == ["symbol", "kind"]
    command.downgrade(cfg, "e6b3d9f2a714")
    assert stored() == ["symbol"]
    refused("kind")
    engine.dispose()
    command.upgrade(cfg, "head")


def test_job_heartbeat_migration() -> None:
    """Jobs from before have no heartbeat (the clock judges them), and the previous release, which
    doesn't name the column, still adds one."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "b8c4d1e7f52a")
    engine = make_engine(settings.db_url)
    insert = text(
        "INSERT INTO jobs (kind, status, created_at)"
        " VALUES ('import_queue', 'running', '2026-12-13 10:00:00')"
    )
    with engine.begin() as conn:
        conn.execute(insert)
    command.upgrade(cfg, "c3f8a1d6e920")
    with engine.begin() as conn:
        conn.execute(insert)
        assert conn.execute(text("SELECT heartbeat_at FROM jobs")).scalars().all() == [None, None]
    command.downgrade(cfg, "b8c4d1e7f52a")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM jobs")).scalar_one() == 2
    engine.dispose()
    command.upgrade(cfg, "head")


def test_drop_valuation_cache_migration() -> None:
    """The table goes even if it holds a row, and the downgrade creates it again as it was."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    engine = make_engine(settings.db_url)

    def shape() -> list[object]:
        found = inspect(engine)
        return [
            [(c["name"], str(c["type"]), c["nullable"]) for c in found.get_columns(table)],
            found.get_pk_constraint(table),
            [(c["name"], c["sqltext"]) for c in found.get_check_constraints(table)],
        ]

    table = "valuation_cache"
    insert = text(
        "INSERT INTO valuation_cache (scope_kind, scope_id, date, currency, value,"
        " net_contributions) VALUES ('security', 1, '2025-01-01', 'ILS', '1', '1')"
    )
    command.upgrade(cfg, "c3f8a1d6e920")
    before = shape()
    with engine.begin() as conn:
        conn.execute(insert)
    command.upgrade(cfg, "e7a2c5d90b34")
    assert not inspect(engine).has_table(table)
    command.downgrade(cfg, "c3f8a1d6e920")
    assert shape() == before
    with engine.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM valuation_cache")).scalar_one() == 0
        conn.execute(insert)
        with pytest.raises(IntegrityError):  # the CHECK on the scope is back too
            conn.execute(text("UPDATE valuation_cache SET scope_kind = 'other'"))
        conn.rollback()
    engine.dispose()
    command.upgrade(cfg, "head")


def test_demo_portfolio_migration() -> None:
    """Portfolios from before the flag are nobody's demo and stay open; one demo at most after it;
    the previous release, which doesn't name the columns, still adds a portfolio."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "e5a7c3b91f42")
    engine = make_engine(settings.db_url)
    insert = text("INSERT INTO portfolios (name, locale) VALUES (:n, 'he')")

    def stored() -> list[tuple[str, bool, object]]:
        with engine.connect() as conn:
            found = conn.execute(
                text("SELECT name, is_demo, hidden_since FROM portfolios ORDER BY id")
            )
            return [(r.name, bool(r.is_demo), r.hidden_since) for r in found]

    with engine.begin() as conn:
        conn.execute(insert, {"n": "Demo"})
    command.upgrade(cfg, "a4d7e9c2b615")
    with engine.begin() as conn:
        conn.execute(insert, {"n": "added by the previous release"})
    assert stored() == [("Demo", False, None), ("added by the previous release", False, None)]
    with engine.begin() as conn:
        conn.execute(text("UPDATE portfolios SET is_demo = true WHERE id = 1"))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text("UPDATE portfolios SET is_demo = true WHERE id = 2"))
    command.downgrade(cfg, "e5a7c3b91f42")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM portfolios")).scalar_one() == 2
    engine.dispose()
    command.upgrade(cfg, "head")


def test_user_oidc_identity_migration() -> None:
    """Google's accounts get the new columns, rows without an account stay without one, and nothing
    hanging off a user is lost. The previous release, which knows only `google_sub`, still finds
    people by it and adds them."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "a4d7e9c2b615")
    engine = make_engine(settings.db_url)
    insert = text(
        "INSERT INTO users (google_sub, email, name, locale, is_local)"
        " VALUES (:sub, :email, 'n', 'he', false)"
    )
    with engine.begin() as conn:
        conn.execute(insert, {"sub": "sub-a", "email": "a@example.com"})
        conn.execute(insert, {"sub": None, "email": "added@example.com"})
        conn.execute(text("INSERT INTO portfolios (name, locale) VALUES ('p', 'he')"))
        conn.execute(
            text(
                "INSERT INTO memberships (user_id, portfolio_id, role)"
                " SELECT u.id, p.id, 'manage' FROM users u, portfolios p WHERE NOT u.is_local"
            )
        )
    command.upgrade(cfg, "e6b3d9f2a714")

    def stored() -> dict[str, tuple[str | None, str | None, str | None]]:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT email, google_sub, oidc_issuer, oidc_sub FROM users"))
            return {r.email: (r.google_sub, r.oidc_issuer, r.oidc_sub) for r in rows}

    google = "https://accounts.google.com"
    before = {
        "local@tik.invalid": (None, None, None),
        "a@example.com": ("sub-a", google, "sub-a"),
        "added@example.com": (None, None, None),
    }
    assert stored() == before
    with engine.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM memberships")).scalar_one() == 2
        # The previous release's statements.
        conn.execute(insert, {"sub": "sub-b", "email": "b@example.com"})
        conn.execute(
            text("UPDATE users SET google_sub = 'sub-c' WHERE email = 'added@example.com'")
        )
        found = text("SELECT email FROM users WHERE google_sub = 'sub-a'")
        assert conn.execute(found).scalar_one() == "a@example.com"
    assert stored()["b@example.com"] == ("sub-b", None, None)
    command.downgrade(cfg, "a4d7e9c2b615")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM memberships")).scalar_one() == 2
        subs = conn.execute(text("SELECT google_sub FROM users WHERE google_sub IS NOT NULL"))
        assert set(subs.scalars()) == {"sub-a", "sub-b", "sub-c"}
    engine.dispose()
    command.upgrade(cfg, "head")


@pytest.mark.postgres
def test_accounts_there_are_save_their_fetches_and_the_previous_release_still_adds_some() -> None:
    """The switch is on for the accounts there are and for one the previous release adds, which
    never names the column; going back drops only it (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "8706d5aa7d39")
    engine = make_engine(settings.db_url)
    insert = text(
        "INSERT INTO accounts (portfolio_id, institution, display_name, account_kind, cash_model,"
        " base_currency) VALUES (:o, 'kraken', :n, 'crypto', 'inside', 'USD')"
    )
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO portfolios (name, locale) VALUES ('o', 'he')"))
        portfolio_id = conn.execute(text("SELECT id FROM portfolios")).scalar_one()
        conn.execute(insert, {"o": portfolio_id, "n": "before"})
    command.upgrade(cfg, "a9d3f5c8e271")
    with engine.begin() as conn:
        conn.execute(insert, {"o": portfolio_id, "n": "previous release"})
        saves = conn.execute(text("SELECT auto_save_fetches FROM accounts")).scalars().all()
    assert [bool(s) for s in saves] == [True, True]
    command.downgrade(cfg, "8706d5aa7d39")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM accounts")).scalar_one() == 2
    engine.dispose()


@pytest.mark.postgres
def test_connections_stay_when_their_portfolio_may_be_missing() -> None:
    """Existing connections, with their tokens and codes, are as they were; going back disconnects
    only those to the demo (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "8395184b210f")
    engine = make_engine(settings.db_url)
    day = "'2026-12-01 10:00:00'"

    def connect(conn: Connection, n: int, portfolio: str) -> None:
        conn.execute(text(
            "INSERT INTO connections (id, user_id, portfolio_id, client_id, host, allowed,"
            f" session_version, agreed_at) VALUES ({n}, 7, {portfolio}, 1, 'h', 'read', 0, {day})"
        ))  # fmt: skip
        conn.execute(text(
            "INSERT INTO connector_tokens (id, connection_id, access_hash, refresh_hash,"
            f" created_at, access_until) VALUES ({n}, {n}, 'a{n}', 'r{n}', {day}, {day})"
        ))  # fmt: skip
        conn.execute(text(
            "INSERT INTO connector_codes (id, code_hash, user_id, portfolio_id, client_id,"
            " connection_id, allowed, redirect_uri, code_challenge, session_version, created_at)"
            f" VALUES ({n}, 'c{n}', 7, {portfolio}, 1, {n}, 'read', 'u', 'c', 0, {day})"
        ))  # fmt: skip

    def there() -> list[list[int]]:
        with engine.connect() as conn:
            return [
                list(conn.execute(text(f"SELECT id FROM {t} ORDER BY id")).scalars())
                for t in ("connections", "connector_tokens", "connector_codes")
            ]

    with engine.begin() as conn:
        conn.execute(text("INSERT INTO portfolios (id, name, locale) VALUES (5, 'o', 'he')"))
        conn.execute(
            text(
                "INSERT INTO users (id, email, name, locale, is_local, session_version)"
                " VALUES (7, 'n@example.com', 'N', 'he', false, 0)"
            )
        )
        conn.execute(text(
            "INSERT INTO connector_clients (id, address, name, redirect_uris, fresh_until)"
            f" VALUES (1, 'https://a.example/c', 'A', '[]', {day})"
        ))  # fmt: skip
        connect(conn, 1, "5")
    command.upgrade(cfg, "7380d8d2352e")
    assert there() == [[1]] * 3
    with engine.begin() as conn:
        connect(conn, 2, "NULL")
    command.downgrade(cfg, "8395184b210f")
    assert there() == [[1]] * 3
    engine.dispose()
    command.upgrade(cfg, "head")


def test_purchase_payment_migration_keeps_the_previous_release_working() -> None:
    """The item and who paid are only widened and added: the previous release's rows go in as they
    did, and going back takes only the payments (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "d633263ebca7")
    engine = make_engine(settings.db_url)
    row = text(
        "INSERT INTO transactions (account_id, import_id, fingerprint, value_date, type,"
        " raw_action, currency, amount_ccy, commission, custody_fee, tax_il, tax_foreign,"
        " raw_json, property_item, outside_cash) SELECT account_id, id, :item, '2023-01-02',"
        " 'CASH_DEPOSIT', 'x', 'ILS', '10.5', '0', '0', '0', '0', '{}', :item, false FROM imports"
    )
    typed = text(
        "INSERT INTO property_rows (account_id, item, amount) SELECT account_id, :item, '5'"
        " FROM properties"
    )
    with engine.begin() as conn:
        for said in (
            "INSERT INTO portfolios (name, locale) VALUES ('p', 'he')",
            "INSERT INTO accounts (portfolio_id, institution, display_name, account_kind,"
            " cash_model, base_currency) SELECT id, 'manual', 'home', 'property', 'inside', 'ILS'"
            " FROM portfolios",
            "INSERT INTO properties (account_id, country, occupancy) SELECT id, 'IL', 'rented'"
            " FROM accounts",
            "INSERT INTO imports (portfolio_id, account_id, institution, file_name, file_sha256,"
            " raw_path, imported_at, status) SELECT portfolio_id, id, 'manual', 'f', 's', 'r',"
            " '2026-01-01 00:00:00', 'committed' FROM accounts",
        ):
            conn.execute(text(said))
        conn.execute(row, {"item": "rent"})
        conn.execute(typed, {"item": "purchase_costs"})
    for statement in (row, typed):
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(statement, {"item": "purchase_payment"})

    command.upgrade(cfg, "b5e2c7a9d013")
    with engine.begin() as conn:
        conn.execute(row, {"item": "purchase_payment"})
        conn.execute(typed, {"item": "purchase_costs"})  # as the previous release writes one
        conn.execute(typed, {"item": "purchase_payment"})
        conn.execute(text("UPDATE property_rows SET paid_by = 'mortgage'"
                          " WHERE item = 'purchase_payment'"))  # fmt: skip
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text("UPDATE property_rows SET paid_by = 'bank'"))
    with engine.connect() as conn:
        paid = conn.execute(text("SELECT item, paid_by FROM property_rows ORDER BY id")).all()
    assert [tuple(r) for r in paid] == [
        ("purchase_costs", None), ("purchase_costs", None), ("purchase_payment", "mortgage"),
    ]  # fmt: skip

    command.downgrade(cfg, "d633263ebca7")
    with engine.connect() as conn:
        items = conn.scalars(text("SELECT property_item FROM transactions ORDER BY id")).all()
        kept = conn.scalars(text("SELECT item FROM property_rows ORDER BY id")).all()
    assert (items, kept) == (["rent"], ["purchase_costs", "purchase_costs"])
    engine.dispose()


def test_income_tax_migration_keeps_the_previous_release_working() -> None:
    """The items are only widened, in all three tables: the previous release's rows go in as they
    did, and going back takes only the new ones (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "d4a8e6c2f917")
    engine = make_engine(settings.db_url)
    columns = (
        "import_id, fingerprint, value_date, type, raw_action, currency, amount_ccy, commission,"
        " custody_fee, tax_il, tax_foreign, raw_json, property_item, outside_cash"
    )
    values = (
        "id, :item, '2023-01-02', 'TAX', 'x', 'ILS', '-10.5', '0', '0', '0', '0', '{}', :item, true"
    )
    writes = {
        "transactions": f"INSERT INTO transactions (account_id, {columns})"
        f" SELECT account_id, {values} FROM imports",
        "staged_transactions": f"INSERT INTO staged_transactions (file_row_index, {columns})"
        f" SELECT 1, {values} FROM imports",
        "property_rows": "INSERT INTO property_rows (account_id, item, amount)"
        " SELECT account_id, :item, '5' FROM properties",
    }
    old = ["property_tax", "purchase_payment"]
    new = ["income_tax", "income_tax_refund"]

    def write(items: list[str]) -> None:
        with engine.begin() as conn:
            for statement in writes.values():
                for item in items:
                    conn.execute(text(statement), {"item": item})

    def kept() -> list[list[str]]:
        with engine.connect() as conn:
            return [
                sorted(conn.scalars(text(
                    f"SELECT {'item' if t == 'property_rows' else 'property_item'} FROM {t}")))
                for t in writes
            ]  # fmt: skip

    with engine.begin() as conn:
        for said in (
            "INSERT INTO portfolios (name, locale) VALUES ('p', 'he')",
            "INSERT INTO accounts (portfolio_id, institution, display_name, account_kind,"
            " cash_model, base_currency) SELECT id, 'manual', 'home', 'property', 'inside', 'ILS'"
            " FROM portfolios",
            "INSERT INTO properties (account_id, country, occupancy) SELECT id, 'IL', 'rented'"
            " FROM accounts",
            "INSERT INTO imports (portfolio_id, account_id, institution, file_name, file_sha256,"
            " raw_path, imported_at, status) SELECT portfolio_id, id, 'manual', 'f', 's', 'r',"
            " '2026-01-01 00:00:00', 'committed' FROM accounts",
        ):
            conn.execute(text(said))
    write(old[:1])
    for statement in writes.values():
        for item in new:
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(text(statement), {"item": item})

    command.upgrade(cfg, "c7e1a4d8b326")
    write(old[1:])  # as the previous release writes one
    write(new)
    assert kept() == [sorted(old + new)] * 3
    for statement in writes.values():
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(text(statement), {"item": "no_such_item"})

    command.downgrade(cfg, "d4a8e6c2f917")
    assert kept() == [old] * 3
    engine.dispose()


def test_tase_file_migration_only_widens_the_price_sources() -> None:
    """The rows there are stay as they were, and going back takes only the prices from TASE's files
    (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "c7e1a4d8b326")
    engine = make_engine(settings.db_url)
    price = text(
        "INSERT INTO prices (security_id, date, source, close, currency, unit)"
        " SELECT id, '2024-03-14', :source, '101.5', 'ILS', 'agorot' FROM securities"
    )
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO securities (tase_number, name, currency, price_unit, kind)"
                          " VALUES ('1199990', 'Bond', 'ILS', 'agorot', 'bond')"))  # fmt: skip
        conn.execute(price, {"source": "maya_file"})
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(price, {"source": "tase_file"})

    def sources() -> list[str]:
        with engine.connect() as conn:
            return list(conn.scalars(text("SELECT source FROM prices ORDER BY source")).all())

    command.upgrade(cfg, "a3c7e5f1b984")
    with engine.begin() as conn:
        conn.execute(price, {"source": "tase_file"})
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(price, {"source": "elsewhere"})
    assert sources() == ["maya_file", "tase_file"]

    command.downgrade(cfg, "c7e1a4d8b326")
    assert sources() == ["maya_file"]
    engine.dispose()


def test_ticker_answers_migration_only_widens_the_suggested_fields() -> None:
    """The suggestions there are stay with their links and senders, and going back takes only the
    new ones (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "c4e81f0a7b25")
    engine = make_engine(settings.db_url)
    now = "'2026-12-26 00:00:00'"

    def suggest(field: str) -> None:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO security_suggestions"
                    " (security_id, field, value, status, created_at)"
                    f" SELECT id, :field, 'x', 'waiting', {now} FROM securities"
                ),
                {"field": field},
            )
            conn.execute(
                text(
                    "INSERT INTO security_suggestion_links (suggestion_id, url, first_sent_at)"
                    f" SELECT id, 'https://example.com', {now} FROM security_suggestions"
                    " WHERE field = :field"
                ),
                {"field": field},
            )
            conn.execute(text(
                "INSERT INTO security_suggestion_senders (suggestion_id, user_id, portfolio_id,"
                " link_id, reason, sent_at, decline_shows_at)"
                f" SELECT l.suggestion_id, u.id, p.id, l.id, 'r', {now}, {now}"
                " FROM security_suggestion_links l JOIN security_suggestions s"
                " ON s.id = l.suggestion_id AND s.field = :field, users u, portfolios p"
                " WHERE u.email = 'a@example.com'"),
                {"field": field})  # fmt: skip

    def kept() -> tuple[list[str], int, int]:
        with engine.connect() as conn:
            fields = conn.scalars(text("SELECT field FROM security_suggestions ORDER BY id")).all()
            links, senders = (
                conn.scalar(text(f"SELECT count(*) FROM security_suggestion_{t}")) or 0
                for t in ("links", "senders")
            )
        return list(fields), links, senders

    with engine.begin() as conn:
        for said in (
            "INSERT INTO securities (tase_number, name, currency, price_unit, kind)"
            " VALUES ('12345678', 'Bond', 'USD', 'major', 'etf')",
            "INSERT INTO portfolios (name, locale) VALUES ('p', 'he')",
            "INSERT INTO users (email, name, locale, is_local)"
            " VALUES ('a@example.com', 'a', 'he', false)",
        ):
            conn.execute(text(said))
    suggest("ticker")
    for field in ("kind", "no_ticker"):
        with pytest.raises(IntegrityError):
            suggest(field)

    command.upgrade(cfg, "f1d6a3b8c952")
    assert kept() == (["ticker"], 1, 1)
    suggest("kind")
    suggest("no_ticker")
    with pytest.raises(IntegrityError):
        suggest("elsewhere")
    assert kept() == (["ticker", "kind", "no_ticker"], 3, 3)

    command.downgrade(cfg, "c4e81f0a7b25")
    assert kept() == (["ticker"], 1, 1)
    engine.dispose()


def test_drop_newest_security_migration() -> None:
    """Only the column goes: the claims, their sources and the table's rules stay, both ways, and
    the downgrade adds it again, nullable (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "a9c3e7d15f48")
    engine = make_engine(settings.db_url)
    column = "newest_security"

    def shape() -> tuple[dict[str, object], list[object]]:
        found = inspect(engine)
        table = "security_claims"
        columns = {
            c["name"]: (str(c["type"]), c["nullable"], c["default"])
            for c in found.get_columns(table)
        }
        rules = [
            found.get_pk_constraint(table),
            found.get_unique_constraints(table),
            found.get_foreign_keys(table),
            sorted((c["name"] or "", c["sqltext"]) for c in found.get_check_constraints(table)),
            found.get_foreign_keys("security_claim_sources"),
        ]
        return columns, rules

    def rows() -> tuple[list[dict[str, object]], list[tuple[object, ...]]]:
        with engine.connect() as conn:
            claims = conn.execute(text("SELECT * FROM security_claims ORDER BY id")).mappings()
            sources = text("SELECT claim_id, import_id FROM security_claim_sources ORDER BY 1, 2")
            return (
                [{k: v for k, v in claim.items() if k != column} for claim in claims],
                [tuple(row) for row in conn.execute(sources)],
            )

    with engine.begin() as conn:
        for said in (
            "INSERT INTO portfolios (name, locale) VALUES ('p', 'he')",
            "INSERT INTO imports (portfolio_id, file_name, file_sha256, raw_path, imported_at,"
            " status) SELECT id, 'n', 'sha', 'raw', '2026-01-01 00:00:00', 'committed'"
            " FROM portfolios",
            "INSERT INTO securities (name, currency, price_unit, kind)"
            " VALUES ('fund', 'ILS', 'agorot', 'etf')",
            "INSERT INTO security_claims (security_id, field, value, status, created_at,"
            " answered_at, price_unit, replaced_value, replaced_source, replaced_unit, final,"
            " newest_security) SELECT id, 'currency', 'USD', 'accepted', '2026-01-01 00:00:00',"
            " '2026-01-02 00:00:00', 'major', 'ILS', 'report', 'agorot', true, id FROM securities",
            "INSERT INTO security_claims (security_id, field, value, status, created_at,"
            " settled_by) SELECT security_id, 'kind', 'bond', 'accepted', '2026-01-01 00:00:00', id"
            " FROM security_claims",
            "INSERT INTO security_claim_sources (claim_id, import_id)"
            " SELECT c.id, i.id FROM security_claims c, imports i",
        ):
            conn.execute(text(said))
    columns, rules = shape()
    before = rows()
    assert len(before[0]) == len(before[1]) == 2

    command.upgrade(cfg, "a6e2d9c4b713")
    assert shape() == ({k: v for k, v in columns.items() if k != column}, rules)
    assert rows() == before

    command.downgrade(cfg, "a9c3e7d15f48")
    assert shape() == (columns, rules)
    assert columns[column] == ("INTEGER", True, None)
    assert rows() == before
    with engine.connect() as conn:
        kept = conn.execute(text(f"SELECT {column} FROM security_claims")).scalars().all()
    assert kept == [None, None]
    engine.dispose()
    command.upgrade(cfg, "head")


def test_drop_google_sub_migration() -> None:
    """Someone with only a `google_sub` still signs in to the same portfolios, the other accounts
    and the table's rules stay, and the downgrade fills the column again (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "a6e2d9c4b713")
    engine = make_engine(settings.db_url)
    other = "https://id.example/"
    insert = text(
        "INSERT INTO users (google_sub, oidc_issuer, oidc_sub, email, name, locale, is_local,"
        " session_version) VALUES (:google, :issuer, :sub, :email, 'n', 'he', false, 3)"
    )

    def rules() -> dict[str | None, str]:
        return {c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints("users")}

    before = rules()
    with engine.begin() as conn:
        for google, issuer, sub, name in (
            ("s1", None, None, "only"),
            ("s2", GOOGLE_ISSUER, "s2", "both"),
            (None, other, "s1", "elsewhere"),
            (None, None, None, "added"),
        ):
            conn.execute(insert, {"google": google, "issuer": issuer, "sub": sub,
                                  "email": f"{name}@example.com"})  # fmt: skip
        conn.execute(text("INSERT INTO portfolios (name, locale) VALUES ('Mine', 'he')"))
        conn.execute(text("INSERT INTO portfolios (name, locale) VALUES ('Not mine', 'he')"))
        conn.execute(text(
            "INSERT INTO memberships (user_id, portfolio_id, role) SELECT u.id, p.id, 'manage'"
            " FROM users u, portfolios p WHERE u.email = 'only@example.com' AND p.name = 'Mine'"
        ))  # fmt: skip
        ids = text("SELECT id FROM users ORDER BY id")
        people = conn.scalars(ids).all()

    command.upgrade(cfg, "f5c8b2e7a419")
    assert "google_sub" not in {c["name"] for c in inspect(engine).get_columns("users")}
    after = rules()
    assert after.keys() == before.keys()
    assert "google_sub" not in " ".join(after.values())
    accounts = text("SELECT email, oidc_issuer, oidc_sub, session_version FROM users")
    with engine.connect() as conn:
        assert conn.scalars(ids).all() == people
        assert {tuple(r) for r in conn.execute(accounts)} == {
            ("local@tik.invalid", None, None, 0),
            ("only@example.com", GOOGLE_ISSUER, "s1", 3),
            ("both@example.com", GOOGLE_ISSUER, "s2", 3),
            ("elsewhere@example.com", other, "s1", 3),
            ("added@example.com", None, None, 3),
        }
    for wrong in (
        "UPDATE users SET email = 'x@example.com' WHERE is_local",
        f"UPDATE users SET oidc_issuer = '{other}', oidc_sub = 'x' WHERE is_local",
        "UPDATE users SET locale = 'xx'",
        "UPDATE users SET email = 'both@example.com' WHERE email = 'added@example.com'",
        f"UPDATE users SET oidc_issuer = '{other}', oidc_sub = 's1' WHERE oidc_sub = 's2'",
    ):
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(text(wrong))

    command.upgrade(cfg, "head")
    with Session(engine) as session:
        # By the account, whatever the address is now.
        user = access.sign_in_user(
            session, issuer=GOOGLE_ISSUER, sub="s1", email="new@example.com", name="n"
        )
        assert user.id in people and user.email == "new@example.com"
        assert [p.name for p, _role in access.portfolios(session, user)] == ["Mine"]

    command.downgrade(cfg, "a6e2d9c4b713")
    with engine.connect() as conn:
        subs = conn.execute(
            text("SELECT email, google_sub FROM users WHERE google_sub IS NOT NULL")
        )
        assert {tuple(r) for r in subs} == {("only@example.com", "s1"), ("both@example.com", "s2")}
    assert rules().keys() == before.keys()
    engine.dispose()


def test_drop_purchase_costs_migration() -> None:
    """A sum typed before the rows becomes the property's one undated row, in place of what was
    typed since, and `tik migrate` counts it on the purchase day. Without a purchase it counted in
    nothing, and goes (on both databases)."""
    settings = get_settings()
    cfg = alembic_config(settings.db_url)
    command.upgrade(cfg, "a6e2d9c4b713")
    engine = make_engine(settings.db_url)
    homes = {  # the kind of its first value, its sum, its costs in rows
        "sum": ("purchase", "50000.25", []),
        "sum and rows": ("purchase", "9", ["1", "2"]),
        "rows": ("purchase", None, ["3", "4"]),
        "neither": ("purchase", None, []),
        "no purchase": ("known_value", "7", []),
    }
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO portfolios (id, name, locale) VALUES (5, 'p', 'he')"))
        for n, (name, (kind, total, costs)) in enumerate(homes.items(), start=1):
            said = {"n": n, "name": name, "kind": kind, "total": total and Decimal(total)}
            if engine.dialect.name == "sqlite":
                said["total"] = total
            conn.execute(text(
                "INSERT INTO accounts (id, portfolio_id, institution, display_name, account_kind,"
                " cash_model, base_currency) VALUES (:n, 5, 'manual', :name, 'property', 'inside',"
                " 'ILS')"), said)  # fmt: skip
            conn.execute(text(
                "INSERT INTO properties (account_id, country, occupancy, purchase_costs)"
                " VALUES (:n, 'IL', 'rented', :total)"), said)  # fmt: skip
            conn.execute(text(
                "INSERT INTO property_values (account_id, date, amount, kind)"
                " VALUES (:n, '2023-01-01', 1000000, :kind)"), said)  # fmt: skip
            # A later value, which must not make the row twice.
            conn.execute(text(
                "INSERT INTO property_values (account_id, date, amount, kind)"
                " VALUES (:n, '2024-01-01', 1100000, 'known_value')"), said)  # fmt: skip
            for cost in costs:
                conn.execute(text(
                    "INSERT INTO property_rows (account_id, item, date, amount, kind) VALUES"
                    f" (:n, 'purchase_costs', '2023-02-01', {cost}, 'lawyer')"), said)  # fmt: skip
        conn.execute(text("INSERT INTO property_rows (account_id, item, date, amount, paid_by)"
                          " VALUES (2, 'purchase_payment', '2023-03-01', 8, 'owner')"))  # fmt: skip

    migrate(settings)
    assert "purchase_costs" not in {c["name"] for c in inspect(engine).get_columns("properties")}
    typed_day, bought = date(2023, 2, 1), date(2023, 1, 1)
    with Session(engine) as session:
        rows = session.scalars(select(PropertyRow).order_by(PropertyRow.id)).all()
        kept = {(r.account_id, r.item.value, r.date, r.amount, r.kind) for r in rows}
        assert len(rows) == 5 and kept == {
            (1, "purchase_costs", None, Decimal("50000.25"), None),
            (2, "purchase_costs", None, Decimal(9), None),
            (2, "purchase_payment", date(2023, 3, 1), Decimal(8), None),
            (3, "purchase_costs", typed_day, Decimal(3), CostKind.LAWYER),
            (3, "purchase_costs", typed_day, Decimal(4), CostKind.LAWYER),
        }
        counted = session.scalars(select(Transaction).order_by(Transaction.id)).all()
        assert sorted((t.account_id, t.value_date, t.amount_ccy) for t in counted) == [
            (1, bought, Decimal("50000.25")), (2, bought, 9), (2, date(2023, 3, 1), 8),
            (3, typed_day, 3), (3, typed_day, 4),
        ]  # fmt: skip
        made = [t.id for t in counted]
    migrate(settings)  # every deploy: nothing is made again
    with Session(engine) as session:
        assert session.scalars(select(Transaction.id).order_by(Transaction.id)).all() == made
    command.downgrade(cfg, "a6e2d9c4b713")
    with engine.connect() as conn:
        assert set(conn.scalars(text("SELECT purchase_costs FROM properties"))) == {None}
        assert conn.execute(text("SELECT count(*) FROM property_rows")).scalar_one() == 5
    engine.dispose()
