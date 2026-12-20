"""Raw file store: every uploaded file is kept, named by its content hash, so the DB can be
rebuilt from the originals after a parser fix. A local directory by default; hosted (the app's
own disk doesn't last) `TIK_RAW_BUCKET` names a bucket, where the files live under `raw/`. The
rules here are the same for both; `tik.objects` does the reading and writing. Code gets its store
from `raw_store(settings)`, never by building one."""

from __future__ import annotations

import contextlib
import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

from tik.objects import AlreadyExistsError, LocalObjects, ObjectStore, open_bucket

if TYPE_CHECKING:
    from tik.config import Settings

RAW_PREFIX = "raw/"
UNREADABLE_PREFIX = "unreadable/"  # hosted: files tik can't read; a bucket rule deletes them
UNREADABLE_DAYS = 30  # that rule's age (set where the bucket is created); the UI says it


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def valid_key(key: str) -> bool:
    return not (set(key) & {"/", "\\"}) and not key.startswith(".") and bool(key)


class RawStore:
    """Files by the hash of their bytes, in `objects`."""

    def __init__(self, objects: ObjectStore) -> None:
        self.objects = objects

    def put(self, data: bytes, suffix: str) -> str:
        """Store the bytes as `<sha256><suffix>` (idempotent) and return that key. The file is only
        ever created: the key is the bytes' hash, so one that is there already (or that a request
        that won the race just wrote) is what this would have written."""
        key = f"{sha256_hex(data)}{suffix.lower()}"
        with contextlib.suppress(AlreadyExistsError):
            self.objects.create(key, data)
        return key

    def has(self, key: str) -> bool:
        return valid_key(key) and self.objects.exists(key)

    def has_kept(self, key: str) -> bool:
        """`has()` for the file of a committed import, which nothing deletes while that import
        is listed: the bucket remembers it once found (`BucketRawStore.has_kept`)."""
        return self.has(key)  # a file on disk is cheap to look at, and may go by hand

    def get(self, key: str) -> bytes:
        """The file's bytes. FileNotFoundError when it isn't there, another OSError when it can't
        be read."""
        if not valid_key(key):
            raise ValueError(f"invalid raw store key {key!r}")
        return self.objects.read(key)

    def list(self) -> list[str]:
        return sorted(n for n in self.objects.list() if valid_key(n))

    def delete(self, key: str) -> None:
        """Remove the file; nothing happens when it is already gone."""
        if valid_key(key):
            self.objects.delete(key)

    def where(self, key: str) -> str:
        """Where the file is, to show whoever runs tik (a path or a gs:// URL)."""
        return self.objects.where(key)


class LocalRawStore(RawStore):
    def __init__(self, root: Path) -> None:
        super().__init__(LocalObjects(root))


# Bucket files this process found present with `has_kept()`, by `where()` (old#556). A key is the
# hash of its bytes and the upload only creates the object, so a file found stays the same file;
# only `delete()` takes it away, and it forgets the key first. A missing file is never
# remembered: it is asked about again each time.
_found: set[str] = set()


def forget_found() -> None:
    """Forget every bucket file found present (tests: each gets a fresh fake bucket)."""
    _found.clear()


class BucketRawStore(RawStore):
    """The same store in a bucket, under `raw/`."""

    def __init__(self, bucket: str, prefix: str = RAW_PREFIX) -> None:
        super().__init__(open_bucket(bucket, prefix))

    def has_kept(self, key: str) -> bool:
        """`has()`, remembered once true: Data Health asks about every committed import's file
        on each page view, one request each (old#556). Only for files of committed imports, which
        nothing deletes while they are listed (the copy of a failed or discarded import, or of one
        that went with a deleted property, goes only when
        no committed or waiting import shares its key, `ingest/queue.raw_wanted`); another process's
        `delete()` isn't seen here, nor one in this process that lands between the request and
        remembering the answer (neither can happen to a committed import's file)."""
        where = self.where(key)
        if where in _found:
            return True
        found = self.has(key)
        if found:
            _found.add(where)
        return found

    def delete(self, key: str) -> None:
        _found.discard(self.where(key))
        super().delete(key)


def raw_store(settings: Settings) -> RawStore:
    """The raw store for these settings: the bucket when `TIK_RAW_BUCKET` is set, else the
    local directory."""
    if settings.raw_bucket:
        return BucketRawStore(settings.raw_bucket)
    return LocalRawStore(settings.raw_store)


def unreadable_store(settings: Settings) -> RawStore:
    """Where a file tik can't read is kept. Hosted: under `unreadable/`, which the bucket's
    lifecycle rule empties after `UNREADABLE_DAYS` whether or not tik runs (old#142). Locally: the
    raw store, for good (the user's own machine)."""
    if settings.raw_bucket:
        return BucketRawStore(settings.raw_bucket, UNREADABLE_PREFIX)
    return LocalRawStore(settings.raw_store)
