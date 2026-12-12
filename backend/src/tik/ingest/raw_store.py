"""Raw file store: every uploaded file is kept, named by its content hash, so the DB can be
rebuilt from the originals after a parser fix. A local directory by default; hosted (Cloud Run
has no lasting disk) `TIK_RAW_BUCKET` names a Cloud Storage bucket, where the files live under
`raw/`. Code gets its store from `raw_store(settings)`, never by building one."""

from __future__ import annotations

import contextlib
import hashlib
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from tik.config import Settings

RAW_PREFIX = "raw/"
UNREADABLE_PREFIX = "unreadable/"  # hosted: files tik can't read; a bucket rule deletes them
UNREADABLE_DAYS = 30  # that rule's age (set where the bucket is created); the UI says it


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class RawStore(Protocol):
    def put(self, data: bytes, suffix: str) -> str: ...

    def has(self, key: str) -> bool: ...

    def has_kept(self, key: str) -> bool:
        """`has()` for the file of a committed import, which nothing deletes while that import
        is listed: the bucket remembers it once found (`GcsRawStore.has_kept`)."""
        ...

    def get(self, key: str) -> bytes: ...

    def list(self) -> list[str]: ...

    def delete(self, key: str) -> None:
        """Remove the file; nothing happens when it is already gone."""
        ...

    def where(self, key: str) -> str:
        """Where the file is, to show whoever runs tik (a path or a gs:// URL)."""
        ...


def valid_key(key: str) -> bool:
    return not (set(key) & {"/", "\\"}) and not key.startswith(".") and bool(key)


class LocalRawStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def put(self, data: bytes, suffix: str) -> str:
        """Store the bytes as `<sha256><suffix>` (idempotent) and return that key."""
        key = f"{sha256_hex(data)}{suffix.lower()}"
        path = self.root / key
        if not path.exists():
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{key}.{os.getpid()}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)  # atomic: a reader never sees a partial file
        return key

    def has(self, key: str) -> bool:
        return valid_key(key) and (self.root / key).is_file()

    def has_kept(self, key: str) -> bool:
        return self.has(key)  # a file on disk is cheap to look at, and may go by hand

    def get(self, key: str) -> bytes:
        if not valid_key(key):
            raise ValueError(f"invalid raw store key {key!r}")
        return (self.root / key).read_bytes()

    def delete(self, key: str) -> None:
        if valid_key(key):
            (self.root / key).unlink(missing_ok=True)

    def where(self, key: str) -> str:
        return str(self.root / key)

    def list(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(
            p.name for p in self.root.iterdir() if p.is_file() and not p.name.startswith(".")
        )


# Bucket files this process found present with `has_kept()`, by `where()` (old#556). A key is the
# hash of its bytes and the upload only creates the object, so a file found stays the same file;
# only `delete()` takes it away, and it forgets the key first. A missing file is never
# remembered: it is asked about again each time.
_found: set[str] = set()


def forget_found() -> None:
    """Forget every bucket file found present (tests: each gets a fresh fake bucket)."""
    _found.clear()


class GcsRawStore:
    """The same store in a Cloud Storage bucket, under `raw/`. Credentials are the runtime's
    (Cloud Run's service account); the client is made on first use, so importing the app never
    needs them."""

    def __init__(self, bucket: str, prefix: str = RAW_PREFIX) -> None:
        self.bucket_name = bucket
        self.prefix = prefix

    def _bucket(self) -> Any:
        from tik.storage import bucket

        return bucket(self.bucket_name)

    def put(self, data: bytes, suffix: str) -> str:
        """Store the bytes as `<sha256><suffix>` (idempotent) and return that key. The upload
        only creates the object (`if_generation_match=0`): a request that lost the race finds
        it there, and the key is the bytes' hash, so what is there is what it would have
        written."""
        from google.api_core.exceptions import PreconditionFailed

        key = f"{sha256_hex(data)}{suffix.lower()}"
        with contextlib.suppress(PreconditionFailed):
            self._bucket().blob(self.prefix + key).upload_from_string(
                data, content_type="application/octet-stream", if_generation_match=0
            )
        return key

    def has(self, key: str) -> bool:
        return valid_key(key) and bool(self._bucket().blob(self.prefix + key).exists())

    def has_kept(self, key: str) -> bool:
        """`has()`, remembered once true: Data Health asks about every committed import's file
        on each page view, one request each (old#556). Only for files of committed imports, which
        nothing deletes while they are listed (a failed or discarded import's copy goes only when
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

    def get(self, key: str) -> bytes:
        from google.api_core.exceptions import GoogleAPIError, NotFound

        if not valid_key(key):
            raise ValueError(f"invalid raw store key {key!r}")
        try:
            data: bytes = self._bucket().blob(self.prefix + key).download_as_bytes()
        except NotFound:
            raise FileNotFoundError(key) from None
        except GoogleAPIError as e:  # callers that skip a file they can't read catch OSError
            raise OSError(f"can't read {key} from the bucket ({type(e).__name__})") from None
        return data

    def list(self) -> list[str]:
        from tik.storage import client

        names = (
            b.name.removeprefix(self.prefix)
            for b in client().list_blobs(self.bucket_name, prefix=self.prefix)
        )
        return sorted(n for n in names if valid_key(n))

    def delete(self, key: str) -> None:
        from google.api_core.exceptions import NotFound

        _found.discard(self.where(key))
        if valid_key(key):
            with contextlib.suppress(NotFound):
                self._bucket().blob(self.prefix + key).delete()

    def where(self, key: str) -> str:
        return f"gs://{self.bucket_name}/{self.prefix}{key}"


def raw_store(settings: Settings) -> RawStore:
    """The raw store for these settings: the bucket when `TIK_RAW_BUCKET` is set, else the
    local directory."""
    if settings.raw_bucket:
        return GcsRawStore(settings.raw_bucket)
    return LocalRawStore(settings.raw_store)


def unreadable_store(settings: Settings) -> RawStore:
    """Where a file tik can't read is kept. Hosted: under `unreadable/`, which the bucket's
    lifecycle rule empties after `UNREADABLE_DAYS` whether or not tik runs (old#142). Locally: the
    raw store, for good (the user's own machine)."""
    if settings.raw_bucket:
        return GcsRawStore(settings.raw_bucket, UNREADABLE_PREFIX)
    return LocalRawStore(settings.raw_store)
