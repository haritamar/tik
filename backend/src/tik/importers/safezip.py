"""Reading an uploaded zip (an .xlsx is one) without trusting its headers: a small file can
inflate to gigabytes. Members are counted, and each is read with a bound (the declared
`file_size` alone is not trusted), in total too. The limits are `diagnostics/grid_reader.py`'s."""

from __future__ import annotations

import zipfile

MAX_MEMBERS = 500
# Parsing costs about 25-30 times the XML in memory and a small server has about 1 GiB; a report's
# biggest member is well under 1 MB.
MAX_MEMBER_BYTES = 10_000_000
MAX_TOTAL_BYTES = 20_000_000  # uncompressed, over all the members read


class UnsafeZipError(ValueError):
    """The zip has too many members or inflates past the limits: refused as unreadable."""


class SafeZip:
    """A `ZipFile` whose `read` is bounded per member and over the whole zip."""

    def __init__(self, zf: zipfile.ZipFile) -> None:
        if len(zf.infolist()) > MAX_MEMBERS:
            raise UnsafeZipError(f"the zip has more than {MAX_MEMBERS} files")
        self.zf = zf
        self.total = 0

    def names(self) -> list[str]:
        return self.zf.namelist()

    def read(self, name: str) -> bytes:
        info = self.zf.getinfo(name)
        if info.file_size > MAX_MEMBER_BYTES:
            raise UnsafeZipError("a file inside the zip is too large")
        with self.zf.open(info) as f:
            data = f.read(MAX_MEMBER_BYTES + 1)
        self.total += len(data)
        if len(data) > MAX_MEMBER_BYTES or self.total > MAX_TOTAL_BYTES:
            raise UnsafeZipError("the zip inflates to more than tik reads")
        return data
