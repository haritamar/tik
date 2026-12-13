"""Where tik keeps files: one small interface, `ObjectStore`, over a place that holds files by
name. Two kinds: a directory (`LocalObjects`) and part of a bucket (`open_bucket`: Google Cloud
Storage, `tik.gcs`, the only module that knows its client). `config.storage_backend` says which
one the app uses; `place` picks it for one kind of file.

Every kind raises the same errors: FileNotFoundError for a name that isn't there,
`AlreadyExistsError` from `create`, and `StorageError` (an OSError) for any other answer of the
service to a read. Another service is a class with these methods, a value of `TIK_STORAGE` and a
branch in `open_bucket`.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from tik.config import Settings


class StorageError(OSError):
    """The service couldn't read a file that may well be there. `reason` is what went wrong in
    one word (its error's type), safe to show."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class AlreadyExistsError(Exception):
    """`create` found the name taken; what is there is untouched. (Not a FileExistsError, which a
    directory that can't be made raises too.)"""


@dataclass(frozen=True)
class SignedUpload:
    """What a browser needs to PUT a file straight to the store."""

    url: str
    content_type: str
    headers: dict[str, str]  # signed in: the PUT is refused without exactly these


class ObjectStore(Protocol):
    """Files by name in one place (names are relative to it, with `/` between parts)."""

    def save(self, name: str, data: bytes) -> None:
        """Write the file, replacing one of that name."""
        ...

    def create(self, name: str, data: bytes | Path) -> None:
        """Write the file (bytes, or a file's content) only if the name is free, else
        `AlreadyExistsError`."""
        ...

    def read(self, name: str, limit: int | None = None) -> bytes:
        """The file's bytes, at most the first `limit` (1 or more) when given."""
        ...

    def exists(self, name: str) -> bool: ...

    def delete(self, name: str) -> None:
        """Remove the file; nothing happens when it is already gone."""
        ...

    def list(self) -> Iterator[str]:
        """The names of every file here, in no particular order."""
        ...

    def delete_older(self, cutoff: float) -> None:
        """Remove the files last written before `cutoff` (seconds since the epoch)."""
        ...

    def sign_upload(self, name: str, max_bytes: int, minutes: int) -> SignedUpload:
        """Let whoever holds the answer PUT this one file, of at most `max_bytes`, for `minutes`.
        Only a bucket can."""
        ...

    def where(self, name: str) -> str:
        """Where the file is, to show whoever runs tik (a path or a URL)."""
        ...


class LocalObjects:
    """Files in a directory, made on the first write. A reader never sees a partial file. Names
    that start with a dot are not files of the store (one half written is one)."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, name: str) -> Path:
        parts = PurePosixPath(name).parts
        if not parts or parts[0] == "/" or ".." in parts:
            raise ValueError(f"invalid file name {name!r}")
        return self.root.joinpath(*parts)

    def save(self, name: str, data: bytes) -> None:
        path = self._path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def create(self, name: str, data: bytes | Path) -> None:
        """Two writers at the same moment can both find the name free, and the last one's file
        stays: names here are hashes of the bytes (the raw store), so it is the same file."""
        if self._path(name).exists():
            raise AlreadyExistsError(name)
        self.save(name, data.read_bytes() if isinstance(data, Path) else data)

    def read(self, name: str, limit: int | None = None) -> bytes:
        with self._path(name).open("rb") as f:
            return f.read(-1 if limit is None else limit)

    def exists(self, name: str) -> bool:
        return self._path(name).is_file()

    def delete(self, name: str) -> None:
        self._path(name).unlink(missing_ok=True)

    def _files(self) -> Iterator[Path]:
        """Every file, half-written ones too; none when the directory isn't there. One that can't
        be listed raises (`Path.rglob` would pass over it, and the store would look empty), but a
        folder in it that can't is not tik's (a volume's `lost+found`) and is passed over."""

        def failed(e: OSError) -> None:
            if Path(e.filename) == self.root and not isinstance(e, FileNotFoundError):
                raise e

        if not self.root.is_dir():
            return
        for folder, _, names in os.walk(self.root, onerror=failed):
            for name in names:
                path = Path(folder, name)
                if path.is_file():
                    yield path

    def list(self) -> Iterator[str]:
        for path in self._files():
            name = path.relative_to(self.root)
            if not any(part.startswith(".") for part in name.parts):
                yield name.as_posix()

    def delete_older(self, cutoff: float) -> None:
        """Half-written files go too."""
        for path in list(self._files()):
            try:  # another request may remove it meanwhile
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except FileNotFoundError:
                continue

    def sign_upload(self, name: str, max_bytes: int, minutes: int) -> SignedUpload:
        raise NotImplementedError("files are sent in the request itself here")

    def where(self, name: str) -> str:
        return str(self._path(name))


Opener = Callable[[str, str], ObjectStore]
_opener: Opener | None = None


def set_bucket_opener(opener: Opener | None) -> None:
    """Replace what `open_bucket` gives (tests); None puts the real one back."""
    global _opener
    _opener = opener


def open_bucket(bucket: str, prefix: str = "") -> ObjectStore:
    """The part of a bucket under `prefix`. Opening it asks for nothing and needs no credentials:
    only touching a file does."""
    if _opener is not None:
        return _opener(bucket, prefix)
    from tik.gcs import GcsObjects

    return GcsObjects(bucket, prefix)


def place(settings: Settings, prefix: str, local: Path) -> ObjectStore:
    """Where one kind of file is kept: under `prefix` in the bucket, or in the directory `local`
    when files are kept on this computer."""
    if settings.raw_bucket:
        return open_bucket(settings.raw_bucket, prefix)
    return LocalObjects(local)
