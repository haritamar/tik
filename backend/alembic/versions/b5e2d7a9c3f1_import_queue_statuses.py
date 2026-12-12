"""import statuses and a job kind for the upload queue (old#502)

`imports.status` also takes "queued", "processing" and "failed": an uploaded file waits for the
import worker, is read by it, and ends staged or failed. `jobs.kind` also takes "import_queue",
the worker's own job row. Nothing writes them in this release (a new value goes in a release
before anything writes it, AGENTS.md, "Migrations"), so the release after it can be rolled back
to this one: this one reads such rows (the enums know them) and leaves them alone, since
everything that acts on files asks for "staged" and every job runs by its own kind.

Written for both dialects: batch mode rebuilds the table on SQLite and issues plain ALTERs on
Postgres.

Revision ID: b5e2d7a9c3f1
Revises: aadb679f163b
Create Date: 2026-12-10 12:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "b5e2d7a9c3f1"
down_revision: str | Sequence[str] | None = "aadb679f163b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen: this migration must not change if the live enums change later.
STATUS = "ck_imports_import_status"
OLD_STATUS = "status IN ('staged', 'committed', 'discarded')"
NEW_STATUS = "status IN ('queued', 'processing', 'failed', 'staged', 'committed', 'discarded')"
KIND = "ck_jobs_job_kind"
OLD_KIND = "kind IN ('marketdata_refresh', 'rebuild', 'fetch_kraken', 'fetch_ibkr')"
NEW_KIND = "kind IN ('marketdata_refresh', 'rebuild', 'fetch_kraken', 'fetch_ibkr', 'import_queue')"


def _swap(table: str, name: str, condition: str) -> None:
    with op.batch_alter_table(table) as batch_op:
        batch_op.drop_constraint(op.f(name), type_="check")
        batch_op.create_check_constraint(op.f(name), condition)


def upgrade() -> None:
    _swap("imports", STATUS, NEW_STATUS)
    _swap("jobs", KIND, NEW_KIND)


def downgrade() -> None:
    # The old constraint can't hold them: a file not yet read is dropped (its raw file stays in
    # the store, as a discarded import's does).
    op.execute(
        "UPDATE imports SET status = 'discarded' WHERE status IN ('queued', 'processing', 'failed')"
    )
    _swap("imports", STATUS, OLD_STATUS)
    # The worker's job rows are only a record of what ran: dropped, as fetch jobs were.
    op.execute("DELETE FROM jobs WHERE kind = 'import_queue'")
    _swap("jobs", KIND, OLD_KIND)
