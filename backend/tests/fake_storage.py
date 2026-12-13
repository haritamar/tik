"""An in-memory stand-in for the buckets hosted tik keeps files in (`tik.objects.open_bucket`),
with the contract every `ObjectStore` has (`test_objects.py` runs the same tests on it, on the
Cloud Storage one and on the local one)."""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from tik.objects import AlreadyExistsError, ObjectStore, SignedUpload


@dataclass
class FakeObject:
    data: bytes
    updated: float


class FakeBucket:
    """One whole bucket, as the tests see it: names with their prefixes."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.objects: dict[str, FakeObject] = {}
        self.fail_reads: Exception | None = None  # every read fails with it
        self.calls: list[str] = []  # questions asked: "download", "exists", "list"
        self.refused = 0  # creations refused because the name was taken
        self.clock = time.time
        self.signed: list[tuple[str, int, int]] = []  # the calls to `sign_upload`

    def put(self, name: str, data: bytes) -> None:
        self.objects[name] = FakeObject(bytes(data), self.clock())

    def names(self, prefix: str = "") -> list[str]:
        return sorted(n for n in self.objects if n.startswith(prefix))


class FakeObjects:
    """The `ObjectStore` over a part of it, which the app gets."""

    def __init__(self, bucket: FakeBucket, prefix: str = "") -> None:
        self.bucket, self.prefix = bucket, prefix

    def save(self, name: str, data: bytes) -> None:
        self.bucket.put(self.prefix + name, data)

    def create(self, name: str, data: bytes | Path) -> None:
        if self.prefix + name in self.bucket.objects:
            self.bucket.refused += 1
            raise AlreadyExistsError(name)
        self.save(name, data.read_bytes() if isinstance(data, Path) else data)

    def read(self, name: str, limit: int | None = None) -> bytes:
        self.bucket.calls.append("download")
        if self.bucket.fail_reads is not None:
            raise self.bucket.fail_reads
        found = self.bucket.objects.get(self.prefix + name)
        if found is None:
            raise FileNotFoundError(name)
        return found.data[:limit]

    def exists(self, name: str) -> bool:
        self.bucket.calls.append("exists")
        return self.prefix + name in self.bucket.objects

    def delete(self, name: str) -> None:
        self.bucket.objects.pop(self.prefix + name, None)

    def list(self) -> Iterator[str]:
        self.bucket.calls.append("list")
        return iter([n.removeprefix(self.prefix) for n in self.bucket.names(self.prefix)])

    def delete_older(self, cutoff: float) -> None:
        for name in self.bucket.names(self.prefix):
            if self.bucket.objects[name].updated < cutoff:
                del self.bucket.objects[name]

    def sign_upload(self, name: str, max_bytes: int, minutes: int) -> SignedUpload:
        self.bucket.signed.append((self.prefix + name, max_bytes, minutes))
        url = f"https://storage.example/{self.bucket.name}/{self.prefix}{name}?signed"
        return SignedUpload(url, "application/octet-stream", {"x-fake-limit": str(max_bytes)})

    def where(self, name: str) -> str:
        return f"fake://{self.bucket.name}/{self.prefix}{name}"


class FakeBuckets:
    """Every bucket there is; `open` is what `set_bucket_opener` takes."""

    def __init__(self) -> None:
        self.buckets: dict[str, FakeBucket] = {}

    def bucket(self, name: str) -> FakeBucket:
        return self.buckets.setdefault(name, FakeBucket(name))

    def open(self, name: str, prefix: str) -> ObjectStore:
        return FakeObjects(self.bucket(name), prefix)
