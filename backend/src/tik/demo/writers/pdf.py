"""A tiny PDF writer for the pension and policy reports: one built-in font whose ToUnicode map
turns single-byte codes into the characters used (Hebrew included), so pypdf reads each line back
exactly as written. The pages don't render legibly; only the text layer matters, which is what
tik reads. Also how those reports print amounts.
"""

from __future__ import annotations

import io
import re
from collections.abc import Iterable, Sequence
from decimal import Decimal as D

_PDF_CHARS = [chr(c) for c in range(0x20, 0x7F)] + [chr(c) for c in range(0x5D0, 0x5EB)] + ["₪"]


_PDF_CODES = {ch: 0x20 + i for i, ch in enumerate(_PDF_CHARS)}


def _to_unicode_cmap() -> bytes:
    pairs = "".join(f"<{code:02X}> <{ord(ch):04X}>\n" for ch, code in _PDF_CODES.items())
    return (
        "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
        "/CMapName /Synthetic def\n/CMapType 2 def\n"
        "1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        f"{len(_PDF_CODES)} beginbfchar\n{pairs}endbfchar\n"
        "endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
    ).encode()


_HEBREW_SPAN = re.compile(r"[^\dA-Za-z]*[\u05d0-\u05ea](?:[^\dA-Za-z]*[\u05d0-\u05ea])*")


_LEADING_NEUTRALS = re.compile(r"^[^\dA-Za-z\u05d0-\u05ea]*")


def _visual_chunks(line: str) -> list[str]:
    """The line as a PDF stores it, in pieces: Hebrew in visual (reversed) order, each piece its
    own text object (pypdf reverses Hebrew runs back, and neutral characters such as "-", "₪"
    or ":" join the run before them, so a piece after Hebrew stores its leading ones reversed)."""
    chunks: list[str] = []
    pos, after_hebrew = 0, False
    for span in [*_HEBREW_SPAN.finditer(line), None]:
        start = len(line) if span is None else span.start()
        if start > pos:
            other = line[pos:start]
            if after_hebrew:
                lead = _LEADING_NEUTRALS.match(other)
                n = lead.end() if lead else 0
                other = other[:n][::-1] + other[n:]
            chunks.append(other)
        if span is None:
            break
        chunks.append(span.group()[::-1])
        pos, after_hebrew = span.end(), True
    return chunks


Placed = tuple[float, float, str]  # where a piece of text begins, in points, and the text


def _text_at(x: float, y: float, chunk: str) -> str:
    codes = "".join(f"{_PDF_CODES[ch]:02X}" for ch in chunk)
    return f"BT /F1 9 Tf {x:g} {y:g} Td <{codes}> Tj ET"


def placed_pdf(pages: Sequence[Sequence[Placed]]) -> bytes:
    """A PDF whose pages hold these pieces of text at their places, stored in the given order. A
    piece is all Hebrew or has none."""
    return _document([[_text_at(x, y, c) for x, y, t in page for c in _visual_chunks(t)]
                      for page in pages])  # fmt: skip


def pdf(pages: Sequence[Sequence[str]]) -> bytes:
    """A PDF whose pages hold these lines of text, top to bottom (a tab separates a table's
    cells). Checks that pypdf reads every line back exactly as given (without the tabs)."""
    streams = []
    for lines in pages:
        ops = []
        for i, line in enumerate(lines):
            # A tab splits a line into cells: separate pieces, as a table's cells are.
            chunks = [c for cell in line.split("\t") for c in _visual_chunks(cell)]
            ops += [_text_at(40 + j, 800 - 14 * i, chunk) for j, chunk in enumerate(chunks)]
        streams.append(ops)
    out = _document(streams)
    _check_pdf_text(out, [line.replace("\t", "") for lines in pages for line in lines])
    return out


def _document(pages: Sequence[Sequence[str]]) -> bytes:
    """A PDF of pages given as their drawing operations."""
    objects: list[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    cmap = _to_unicode_cmap()
    cmap_id = add(b"<< /Length %d >>\nstream\n" % len(cmap) + cmap + b"\nendstream")
    font_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode %d 0 R >>"
                  % cmap_id)  # fmt: skip
    pages_id = len(objects) + 1 + 2 * len(pages)
    kids = []
    for ops in pages:
        stream = "\n".join(ops).encode()
        content = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        kids.append(add(
            b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 595 842] "
            b"/Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>"
            % (pages_id, font_id, content)
        ))  # fmt: skip
    refs = " ".join(f"{k} 0 R" for k in kids).encode()
    add(b"<< /Type /Pages /Kids [%s] /Count %d >>" % (refs, len(kids)))
    catalog = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id)
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, catalog, xref)  # fmt: skip
    return bytes(out)


def _check_pdf_text(data: bytes, lines: list[str]) -> None:
    import pypdf  # the reader the parsers use

    reader = pypdf.PdfReader(io.BytesIO(data))
    got = [line for page in reader.pages for line in (page.extract_text() or "").splitlines()]
    for want, have in zip(lines, got, strict=True):
        if want != have:
            raise AssertionError(f"pypdf reads {have!r}, not {want!r}")


def total(values: Iterable[D]) -> D:
    return sum(values, D(0))


def money(value: D) -> str:
    """As the reports print it: thousands separators, two decimals, a leading minus."""
    return f"{value:,.2f}"


def shekels(value: D) -> str:
    """As the website prints it: whole shekels, the minus before the sign (-₪1,234)."""
    return ("-" if value < 0 else "") + f"₪{abs(value):,.0f}"


def whole(value: D) -> str:
    """As the quarterly report prints it: whole shekels, a leading minus."""
    return f"{value:,.0f}"


def vis(text: str) -> str:
    """Reading order turned into the visual order of Clal's PDFs (also the way back)."""
    return " ".join(word[::-1] for word in reversed(text.split(" ")))
