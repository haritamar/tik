"""Files in a Google Cloud Storage bucket (`tik.objects.ObjectStore`). The only module that uses
the Cloud Storage client and its exceptions. The client is made on first use with the runtime's
own credentials, so importing the app never needs any."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import timedelta
from functools import cache
from pathlib import Path
from typing import Any

from tik.objects import AlreadyExistsError, SignedUpload, StorageError

CONTENT_TYPE = "application/octet-stream"
LENGTH_RANGE_HEADER = "x-goog-content-length-range"  # signed in: a bigger PUT is refused


@cache
def client() -> Any:
    from google.cloud import storage

    return storage.Client()


class GcsObjects:
    """The objects of `bucket` whose names start with `prefix`, named without it."""

    def __init__(self, bucket: str, prefix: str = "") -> None:
        self.bucket_name = bucket
        self.prefix = prefix

    def _blob(self, name: str) -> Any:
        return client().bucket(self.bucket_name).blob(self.prefix + name)

    def save(self, name: str, data: bytes) -> None:
        self._blob(name).upload_from_string(data, content_type=CONTENT_TYPE)

    def create(self, name: str, data: bytes | Path) -> None:
        """`if_generation_match=0`: the service itself refuses to write over an object, so this
        needs no permission to read or delete one."""
        from google.api_core.exceptions import PreconditionFailed

        blob = self._blob(name)
        try:
            if isinstance(data, Path):
                blob.upload_from_filename(
                    str(data), content_type=CONTENT_TYPE, if_generation_match=0
                )
            else:
                blob.upload_from_string(data, content_type=CONTENT_TYPE, if_generation_match=0)
        except PreconditionFailed:
            raise AlreadyExistsError(name) from None

    def read(self, name: str, limit: int | None = None) -> bytes:
        from google.api_core.exceptions import (
            GoogleAPIError,
            NotFound,
            RequestRangeNotSatisfiable,
        )

        part = {} if limit is None else {"start": 0, "end": limit - 1}  # `end` is inclusive
        try:
            data: bytes = self._blob(name).download_as_bytes(**part)
        except NotFound:
            raise FileNotFoundError(name) from None
        except RequestRangeNotSatisfiable:  # a range of an empty object: an empty file
            return b""
        except GoogleAPIError as e:  # callers that skip a file they can't read catch OSError
            reason = type(e).__name__
            raise StorageError(f"can't read {name} from the bucket ({reason})", reason) from e
        return data

    def exists(self, name: str) -> bool:
        return bool(self._blob(name).exists())

    def delete(self, name: str) -> None:
        from google.api_core.exceptions import NotFound

        with contextlib.suppress(NotFound):
            self._blob(name).delete()

    def list(self) -> Iterator[str]:
        for blob in client().list_blobs(self.bucket_name, prefix=self.prefix):
            yield blob.name.removeprefix(self.prefix)

    def delete_older(self, cutoff: float) -> None:
        from google.api_core.exceptions import NotFound

        for blob in client().list_blobs(self.bucket_name, prefix=self.prefix):
            if blob.updated.timestamp() < cutoff:
                with contextlib.suppress(NotFound):  # another request dropped it first
                    blob.delete()

    def sign_upload(self, name: str, max_bytes: int, minutes: int) -> SignedUpload:
        """A V4 signed PUT URL. Cloud Run's credentials hold no private key, so it is signed
        through IAM (the service account needs `roles/iam.serviceAccountTokenCreator` on
        itself)."""
        import google.auth
        import google.auth.transport.requests

        credentials: Any
        credentials, _ = google.auth.default()
        credentials.refresh(google.auth.transport.requests.Request())
        headers = {LENGTH_RANGE_HEADER: f"0,{max_bytes}"}
        url: str = self._blob(name).generate_signed_url(
            version="v4",
            expiration=timedelta(minutes=minutes),
            method="PUT",
            content_type=CONTENT_TYPE,
            headers=dict(headers),  # the client adds its own to the dict it gets
            service_account_email=credentials.service_account_email,
            access_token=credentials.token,
        )
        return SignedUpload(url, CONTENT_TYPE, headers)

    def where(self, name: str) -> str:
        return f"gs://{self.bucket_name}/{self.prefix}{name}"
