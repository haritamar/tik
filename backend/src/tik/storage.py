"""Cloud Storage, for hosted tik (Cloud Run has no lasting disk; `/tmp` is lost whenever the
instance scales to zero). One bucket (`TIK_RAW_BUCKET`), one prefix per kind of file:

- `raw/`      report files by content hash (`ingest/raw_store.py`);
- `staging/`  uploads waiting between a preview and its confirmation (pension track files);
- `fetched/`  reports tik fetched through a broker's API: `<user_id>/<name>` (30 days);
- `unreadable/` files tik couldn't read, by content hash (`ingest/raw_store.py`, 30 days, old#142);
- `copy-db/` belongs to a lifecycle rule (old#297): nothing here uses it.

Locally nothing here runs: the same files go to directories under the data directory, as
before. The client is made on first use with the runtime's own credentials, so importing the
app never needs any; tests inject a fake through `set_client_factory`.
"""

from __future__ import annotations

import contextlib
import re
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tik.config import Settings

STAGING_PREFIX = "staging/"
FETCHED_PREFIX = "fetched/"

_factory: Callable[[], Any] | None = None
_client: Any = None


def set_client_factory(factory: Callable[[], Any] | None) -> None:
    """Replace how the client is made (tests); None puts the real one back."""
    global _factory, _client
    _factory, _client = factory, None


def client() -> Any:
    global _client
    if _client is None:
        if _factory is not None:
            _client = _factory()
        else:
            from google.cloud import storage

            _client = storage.Client()
    return _client


def bucket(name: str) -> Any:
    return client().bucket(name)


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
    if settings.raw_bucket:
        owner = f"{user_id}/" if user_id is not None else ""
        blob = bucket(settings.raw_bucket).blob(FETCHED_PREFIX + owner + _safe_name(name))
        blob.upload_from_string(data, content_type="application/octet-stream")
        return None
    path = settings.data_dir / "fetched" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def scratch_file(name: str, data: bytes) -> Path:
    """A file in a fresh temporary directory, for code that reads files by path."""
    path = Path(tempfile.mkdtemp(prefix="tik-")) / _safe_name(name)
    path.write_bytes(data)
    return path


# Staged uploads between a preview and its confirmation (pension track files: large, and not
# kept in the raw store). Files older than a day are dropped.

STAGING_MAX_AGE = 24 * 3600


def _staged_blob(settings: Settings, name: str) -> Any:
    assert settings.raw_bucket
    return bucket(settings.raw_bucket).blob(STAGING_PREFIX + name)


def stage_blob(settings: Settings, name: str, data: bytes, now: float | None = None) -> None:
    """Hosted: keep `data` as `staging/<name>`, and delete staged files older than a day."""
    from google.api_core.exceptions import NotFound

    assert settings.raw_bucket
    now = time.time() if now is None else now
    for blob in client().list_blobs(settings.raw_bucket, prefix=STAGING_PREFIX):
        if now - blob.updated.timestamp() > STAGING_MAX_AGE:
            with contextlib.suppress(NotFound):  # another request dropped it first
                blob.delete()
    _staged_blob(settings, name).upload_from_string(data, content_type="application/octet-stream")


def staged_blob(settings: Settings, name: str) -> bytes:
    from google.api_core.exceptions import NotFound

    try:
        data: bytes = _staged_blob(settings, name).download_as_bytes()
    except NotFound:
        raise FileNotFoundError(name) from None
    return data


def unstage_blob(settings: Settings, name: str) -> None:
    from google.api_core.exceptions import NotFound

    with contextlib.suppress(NotFound):
        _staged_blob(settings, name).delete()


# Uploads straight to the bucket: a file too big for a request (Cloud Run's 32 MiB) is PUT to a
# signed URL for `staging/<user id>/<uuid>`, then read back by `/imports/from-staging`.

SIGNED_URL_MINUTES = 15
UPLOAD_CONTENT_TYPE = "application/octet-stream"
LENGTH_RANGE_HEADER = "x-goog-content-length-range"  # signed in: a bigger PUT is refused


def user_staging_prefix(user_id: int) -> str:
    return f"{STAGING_PREFIX}{user_id}/"


def signed_upload_url(settings: Settings, user_id: int, max_bytes: int) -> tuple[str, str]:
    """(object name, V4 signed PUT URL) for a fresh staging object of this user. Cloud Run's
    credentials hold no private key, so the URL is signed through IAM (the service account
    needs `roles/iam.serviceAccountTokenCreator` on itself)."""
    import uuid
    from datetime import timedelta

    import google.auth
    import google.auth.transport.requests

    assert settings.raw_bucket
    name = f"{user_staging_prefix(user_id)}{uuid.uuid4().hex}"
    credentials: Any
    credentials, _ = google.auth.default()
    credentials.refresh(google.auth.transport.requests.Request())
    url: str = (
        bucket(settings.raw_bucket)
        .blob(name)
        .generate_signed_url(
            version="v4",
            expiration=timedelta(minutes=SIGNED_URL_MINUTES),
            method="PUT",
            content_type=UPLOAD_CONTENT_TYPE,
            headers={LENGTH_RANGE_HEADER: f"0,{max_bytes}"},
            service_account_email=credentials.service_account_email,
            access_token=credentials.token,
        )
    )
    return name, url


def take_user_upload(settings: Settings, user_id: int, name: str, limit: int) -> bytes:
    """Read (at most `limit` + 1 bytes) and delete an object under the user's own staging prefix;
    FileNotFoundError for a missing one and for one that is not theirs (the same answer, so
    whether it exists is not told)."""
    from google.api_core.exceptions import NotFound, RequestRangeNotSatisfiable

    prefix = user_staging_prefix(user_id)
    if not name.startswith(prefix) or not re.fullmatch(r"[0-9a-f]{32}", name[len(prefix) :]):
        raise FileNotFoundError(name)
    assert settings.raw_bucket
    blob = bucket(settings.raw_bucket).blob(name)
    try:
        data: bytes = blob.download_as_bytes(start=0, end=limit)
    except NotFound:
        raise FileNotFoundError(name) from None
    except RequestRangeNotSatisfiable:  # a range of an empty object: an empty file
        data = b""
    with contextlib.suppress(NotFound):
        blob.delete()
    return data
