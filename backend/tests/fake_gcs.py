"""An in-memory stand-in for the `google-cloud-storage` client: just the calls tik makes, with
the real client's semantics where they matter (an upload with `if_generation_match=0` fails with
`PreconditionFailed` when the object exists; a missing object is `NotFound`)."""

from __future__ import annotations

import time
from typing import Any

from google.api_core.exceptions import NotFound, PreconditionFailed, RequestRangeNotSatisfiable


class FakeBlob:
    def __init__(self, bucket: FakeBucket, name: str) -> None:
        self.bucket, self.name = bucket, name

    @property
    def _object(self) -> dict[str, Any] | None:
        return self.bucket.objects.get(self.name)

    @property
    def updated(self) -> Any:
        from datetime import UTC, datetime

        found = self._object
        if found is None:
            raise NotFound(self.name)
        return datetime.fromtimestamp(found["updated"], UTC)

    def upload_from_string(
        self, data: bytes, content_type: str | None = None, if_generation_match: int | None = None
    ) -> None:
        found = self._object
        generation = found["generation"] if found else 0
        if if_generation_match is not None and if_generation_match != generation:
            self.bucket.refused += 1
            raise PreconditionFailed(f"generation {generation} != {if_generation_match}")
        self.bucket.objects[self.name] = {
            "data": bytes(data),
            "generation": generation + 1,
            "updated": self.bucket.clock(),
        }

    def upload_from_filename(
        self, filename: str, content_type: str | None = None, if_generation_match: int | None = None
    ) -> None:
        with open(filename, "rb") as f:
            self.upload_from_string(f.read(), content_type, if_generation_match)

    def download_as_bytes(self, start: int | None = None, end: int | None = None) -> bytes:
        self.bucket.calls.append("download")
        if self.bucket.fail_reads is not None:
            raise self.bucket.fail_reads
        found = self._object
        if found is None:
            raise NotFound(self.name)
        data = bytes(found["data"])
        if end is not None and not data:  # as the real service: a range of nothing
            raise RequestRangeNotSatisfiable("empty object")
        return data if end is None else data[start or 0 : end + 1]  # `end` is inclusive

    def generate_signed_url(self, **kwargs: Any) -> str:
        self.bucket.signed.append({"name": self.name, **kwargs, "headers": dict(kwargs["headers"])})
        # As the real client: what it signs besides goes into the caller's own dict.
        kwargs["headers"].update({"Content-Type": kwargs["content_type"], "Host": "storage"})
        return f"https://storage.example/{self.bucket.name}/{self.name}?signed"

    def exists(self) -> bool:
        self.bucket.calls.append("exists")
        return self._object is not None

    def delete(self) -> None:
        if self._object is None:
            raise NotFound(self.name)
        del self.bucket.objects[self.name]


class FakeBucket:
    def __init__(self, name: str) -> None:
        self.name = name
        self.objects: dict[str, dict[str, Any]] = {}
        self.fail_reads: Exception | None = None  # every download fails with it
        self.calls: list[str] = []  # reads made: "download", "exists", "list"
        self.refused = 0  # uploads refused by a generation precondition
        self.clock = time.time
        self.signed: list[dict[str, Any]] = []  # the calls to `generate_signed_url`

    def blob(self, name: str) -> FakeBlob:
        return FakeBlob(self, name)

    def names(self, prefix: str = "") -> list[str]:
        return sorted(n for n in self.objects if n.startswith(prefix))


class FakeClient:
    def __init__(self) -> None:
        self.buckets: dict[str, FakeBucket] = {}

    def bucket(self, name: str) -> FakeBucket:
        return self.buckets.setdefault(name, FakeBucket(name))

    def list_blobs(self, bucket: str | FakeBucket, prefix: str = "") -> list[FakeBlob]:
        found = bucket if isinstance(bucket, FakeBucket) else self.bucket(bucket)
        found.calls.append("list")
        return [found.blob(n) for n in found.names(prefix)]
