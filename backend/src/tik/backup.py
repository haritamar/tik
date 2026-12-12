"""The nightly database dump (`tik backup`, a Cloud Run Job started by Cloud Scheduler, old#146).

`pg_dump --format=custom` of the database at TIK_BACKUP_DB_URL (the owner's libpq URL, from a
secret: never printed, logged or put in an error) into a temporary file, then uploaded to the
backups bucket (TIK_BACKUP_BUCKET) as `tik-<UTC yyyymmdd-HHMMSS>.dump`. The writer may only create
objects (no overwrite, no delete, no bucket metadata), so the upload goes through the client
library with `if_generation_match=0`, and only after pg_dump succeeded: a failed dump never
leaves a truncated object behind that can't be deleted. Every failure raises `BackupError`, whose
message is safe to show; the job exits non-zero and the failed-execution alert fires.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

DB_URL_VAR = "TIK_BACKUP_DB_URL"
BUCKET_VAR = "TIK_BACKUP_BUCKET"
PG_DUMP_TIMEOUT_SECONDS = 1800


class BackupError(RuntimeError):
    """The dump failed; the message never includes the database URL."""


def dump_name(now: datetime) -> str:
    return f"tik-{now.astimezone(UTC):%Y%m%d-%H%M%S}.dump"


def _pg_dump(url: str, target: Path) -> None:
    try:
        # The URL is an argument of this one child process, and never in a message.
        subprocess.run(
            ["pg_dump", "--format=custom", f"--file={target}", f"--dbname={url}"],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=PG_DUMP_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        raise BackupError("pg_dump is not installed") from None
    except subprocess.TimeoutExpired:
        raise BackupError("pg_dump timed out") from None
    except subprocess.CalledProcessError as e:
        raise BackupError(f"pg_dump failed (exit {e.returncode})") from None
    if not target.is_file() or target.stat().st_size == 0:
        raise BackupError("pg_dump wrote nothing")


def run_backup(now: datetime | None = None) -> str:
    """Dump and upload; the object's name."""
    url = os.environ.get(DB_URL_VAR, "").strip()
    bucket_name = os.environ.get(BUCKET_VAR, "").strip()
    if not url or not bucket_name:
        raise BackupError(f"{DB_URL_VAR} and {BUCKET_VAR} must be set")
    name = dump_name(now or datetime.now(UTC))
    from tik import storage

    # On Cloud Run /tmp is memory: the dump counts against the job's memory limit (fine while
    # the database is small; raise the limit or stream once dumps near it).
    with tempfile.TemporaryDirectory(prefix="tik-backup-") as tmp:
        target = Path(tmp) / name
        _pg_dump(url, target)
        try:
            storage.bucket(bucket_name).blob(name).upload_from_filename(
                str(target), content_type="application/octet-stream", if_generation_match=0
            )
        except Exception as e:  # the type only: a message may carry more than it should
            raise BackupError(f"upload failed ({type(e).__name__})") from None
    return name
