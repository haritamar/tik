"""The files tik keeps besides the raw store, through `tik.objects`: in the bucket hosted
(`TIK_RAW_BUCKET`: the app's own disk doesn't last there), else in directories under the data
directory. One bucket, one prefix per kind of file:

- `raw/`      report files by content hash (`ingest/raw_store.py`);
- `staging/`  uploads waiting between a preview and its confirmation (pension track files);
- `fetched/`  reports tik fetched through a broker's API: `<user_id>/<name>` (30 days);
- `unreadable/` files tik couldn't read, by content hash (`ingest/raw_store.py`, 30 days, old#142);
- `copy-db/` belongs to a lifecycle rule (old#297): nothing here uses it.
"""

from __future__ import annotations

import re
import tempfile
import time
import uuid
from pathlib import Path

from tik.config import Settings
from tik.objects import ObjectStore, SignedUpload, open_bucket, place

STAGING_PREFIX = "staging/"
FETCHED_PREFIX = "fetched/"
STAGING_DIR = "track_uploads"  # the local directory of `staging/`


def _safe_name(name: str) -> str:
    """A file name safe as one path part (a fetched report's name comes from tik, but a
    prefix must never be escaped)."""
    base = Path(name).name
    return re.sub(r"[^\w.\- ]", "_", base) or "file"


def save_fetched(
    settings: Settings, name: str, data: bytes, user_id: int | None = None
) -> Path | None:
    """Keep a fetched report beside the raw store: `DATA_DIR/fetched/<name>` locally (the path
    is returned), `fetched/<user_id>/<name>` in the bucket hosted (None), so two users fetching
    the same range on the same day don't write one object. The bucket expires them (30 days);
    the bytes are also in `raw/`."""
    store = place(settings, FETCHED_PREFIX, settings.data_dir / "fetched")
    name = _safe_name(name)
    if settings.raw_bucket:
        store.save(f"{user_id}/{name}" if user_id is not None else name, data)
        return None
    store.save(name, data)
    return Path(store.where(name))


def scratch_file(name: str, data: bytes) -> Path:
    """A file in a fresh temporary directory, for code that reads files by path."""
    path = Path(tempfile.mkdtemp(prefix="tik-")) / _safe_name(name)
    path.write_bytes(data)
    return path


# Staged uploads between a preview and its confirmation (pension track files: large, and not
# kept in the raw store). Files older than a day are dropped.

STAGING_MAX_AGE = 24 * 3600


def _staging(settings: Settings) -> ObjectStore:
    return place(settings, STAGING_PREFIX, settings.data_dir / STAGING_DIR)


def stage_file(settings: Settings, name: str, data: bytes, now: float | None = None) -> None:
    """Keep `data` as the staged file `name`, and delete staged files older than a day."""
    store = _staging(settings)
    store.delete_older((time.time() if now is None else now) - STAGING_MAX_AGE)
    store.save(name, data)


def staged_file(settings: Settings, name: str) -> bytes:
    """The staged file; FileNotFoundError when it isn't there."""
    return _staging(settings).read(name)


def unstage_file(settings: Settings, name: str) -> None:
    _staging(settings).delete(name)


# Uploads straight to the bucket: a file too big for a request (Cloud Run's 32 MiB) is PUT to a
# signed URL for `staging/<user id>/<uuid>`, then read back by `/imports/from-staging`.

SIGNED_URL_MINUTES = 15


def user_staging_prefix(user_id: int) -> str:
    return f"{STAGING_PREFIX}{user_id}/"


def _bucket(settings: Settings) -> ObjectStore:
    """The whole bucket: an upload's name, as the browser sends it back, includes its prefix."""
    assert settings.raw_bucket
    return open_bucket(settings.raw_bucket)


def signed_upload_url(settings: Settings, user_id: int, max_bytes: int) -> tuple[str, SignedUpload]:
    """(object name, where and how to PUT it) for a fresh staging object of this user."""
    name = f"{user_staging_prefix(user_id)}{uuid.uuid4().hex}"
    return name, _bucket(settings).sign_upload(name, max_bytes, SIGNED_URL_MINUTES)


def take_user_upload(settings: Settings, user_id: int, name: str, limit: int) -> bytes:
    """Read (at most `limit` + 1 bytes) and delete an object under the user's own staging prefix;
    FileNotFoundError for a missing one and for one that is not theirs (the same answer, so
    whether it exists is not told)."""
    prefix = user_staging_prefix(user_id)
    if not name.startswith(prefix) or not re.fullmatch(r"[0-9a-f]{32}", name[len(prefix) :]):
        raise FileNotFoundError(name)
    store = _bucket(settings)
    data = store.read(name, limit + 1)
    store.delete(name)
    return data
