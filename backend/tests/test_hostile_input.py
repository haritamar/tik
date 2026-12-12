"""Hostile uploads (old#147): XML with entities or a DTD, and zips that inflate past the limits, are
refused as unreadable files, never expanded. Everything here is generated; no real data."""

from __future__ import annotations

import io
import zipfile

import pytest

from tik.diagnostics.xml_reader import read_xml
from tik.importers import safezip
from tik.importers.base import ParseError, ReportFile
from tik.importers.ibkr import IbkrFlex
from tik.importers.workbook import WorkbookError, read_xlsx
from tik.ingest.ibkr_api import IbkrApiError, _answer
from tik.marketdata import pension_tracks as pt

LAUGHS = (
    b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
    b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
    b'<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>'
    b"<%s>&lol3;</%s>"
)
EXTERNAL = (
    b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY xxe SYSTEM "file:///etc/hostname">]><%s>&xxe;</%s>'
)
DTD_ONLY = b'<?xml version="1.0"?><!DOCTYPE x SYSTEM "http://invalid.example/x.dtd"><%s/>'


def hostile(root: bytes) -> list[bytes]:
    return [
        LAUGHS.replace(b"%s", root),
        EXTERNAL.replace(b"%s", root),
        DTD_ONLY.replace(b"%s", root),
    ]


def xlsx_with(member: str, xml: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if member != "xl/workbook.xml":
            zf.writestr("xl/workbook.xml", b"<workbook/>")
        zf.writestr(member, xml)
    return buf.getvalue()


@pytest.mark.parametrize("xml", hostile(b"FlexQueryResponse"))
def test_flex_report_with_entities_is_unreadable(xml: bytes) -> None:
    with pytest.raises(ParseError, match="not a readable Flex report"):
        IbkrFlex().parse(ReportFile("flex.xml", xml))


@pytest.mark.parametrize("xml", hostile(b"FlexStatementResponse"))
def test_flex_api_answer_with_entities_is_not_xml(xml: bytes) -> None:
    with pytest.raises(IbkrApiError, match="wasn't XML"):
        _answer(xml)


@pytest.mark.parametrize("xml", hostile(b"ROWSET"))
def test_track_mix_xml_with_entities_is_refused(xml: bytes) -> None:
    with pytest.raises(pt.TrackError) as e:
        pt.parse_mix(xml)
    assert e.value.reason in {"xml_unsafe", "xml_unreadable"}


@pytest.mark.parametrize("xml", hostile(b"ROWSET"))
def test_diagnostic_excerpt_of_entity_xml_is_a_failure_not_an_expansion(xml: bytes) -> None:
    assert read_xml(xml, set()).failed is not None


@pytest.mark.parametrize("member", ["xl/sharedStrings.xml", "xl/workbook.xml"])
@pytest.mark.parametrize("xml", hostile(b"sst"))
def test_xlsx_xml_with_entities_is_unreadable(member: str, xml: bytes) -> None:
    buf = io.BytesIO(xlsx_with(member, xml))
    with pytest.raises(WorkbookError):
        read_xlsx(buf)


def bomb(limit_name: str, monkeypatch: pytest.MonkeyPatch, members: int = 1) -> bytes:
    """A small zip whose members inflate past a (lowered) limit."""
    monkeypatch.setattr(safezip, limit_name, 1000)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i in range(members):
            zf.writestr(f"m{i}.csv", b"0" * 5000)
    assert len(buf.getvalue()) < 1000 * members
    return buf.getvalue()


def test_a_member_over_the_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    data = bomb("MAX_MEMBER_BYTES", monkeypatch)
    assert ReportFile("k.zip", data).csv_members == []
    with zipfile.ZipFile(io.BytesIO(data)) as zf, pytest.raises(safezip.UnsafeZipError):
        safezip.SafeZip(zf).read("m0.csv")


def test_the_total_over_the_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i in range(3):
            zf.writestr(f"m{i}.csv", b"0" * 400)
    monkeypatch.setattr(safezip, "MAX_TOTAL_BYTES", 1000)
    assert ReportFile("k.zip", buf.getvalue()).csv_members == []


def test_too_many_members_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(safezip, "MAX_MEMBERS", 3)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(4):
            zf.writestr(f"m{i}.csv", b"a,b")
    assert ReportFile("k.zip", buf.getvalue()).csv_members == []
    with pytest.raises(WorkbookError):
        read_xlsx(io.BytesIO(buf.getvalue()))


def test_an_xlsx_bomb_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(safezip, "MAX_MEMBER_BYTES", 1000)
    data = xlsx_with("xl/sharedStrings.xml", b"<sst>" + b" " * 5000 + b"</sst>")
    with pytest.raises(WorkbookError):
        read_xlsx(io.BytesIO(data))
    assert ReportFile("a.xlsx", data).sheets == []


def test_a_normal_zip_still_reads() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.csv", "x,y\n1,2\n")
        zf.writestr("__MACOSX/b.csv", "no")
    assert [n for n, _ in ReportFile("k.zip", buf.getvalue()).csv_members] == ["a.csv"]


def test_the_limits_fit_the_instances_memory() -> None:
    from tik.diagnostics import grid_reader

    assert (safezip.MAX_MEMBER_BYTES, safezip.MAX_TOTAL_BYTES) == (10_000_000, 20_000_000)
    assert grid_reader._MAX_MEMBER_BYTES == safezip.MAX_MEMBER_BYTES
    assert grid_reader._MAX_TOTAL_BYTES == safezip.MAX_TOTAL_BYTES
