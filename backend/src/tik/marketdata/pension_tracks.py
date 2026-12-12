"""Pension and gemel tracks from the Capital Market Authority's public files, uploaded by hand.

Two kinds of file, both public data shared by every portfolio (like prices):

* the Pensia-net and Gemel-net CSVs on data.gov.il: one row per track per month (return, total
  assets, fees, exposures). Four exact headers: pensia or gemel, ending in `REPORTING_YEAR`
  (1999-2022 and 2023) or `CURRENT_DATE` (2024 to now). UTF-8 with a BOM, or Windows-1255.
* the Pensia-net asset-mix XML (pensyanet.cma.gov.il), one month per file: a root of `ROW`
  elements, one line of a track's asset mix each (one `ROW` is empty).

The file is parsed here, compared with what's stored (new months, months already stored and
equal, months that differ: the regulator restates, so a differing month is replaced on commit,
and the preview says how many) and stored. Pension tracks are used by
`reconcile/track_link.py` and `analytics/pension_mix.py`; gemel tracks are only stored so far. See
docs/plan/18-pension-and-gemel-tracks.md. Detection is by structure, never by file name; a header
that is nearly right fails loudly with a coded error (`TrackError.reason`).
"""

from __future__ import annotations

import csv
import io
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any, Literal

from defusedxml import ElementTree as DET
from defusedxml.common import DefusedXmlException
from sqlalchemy import delete, insert, select, update
from sqlalchemy.orm import Session

from tik import storage
from tik.config import Settings
from tik.db.backup import backup_database
from tik.db.enums import TrackDataset
from tik.db.models import (
    PensionTrack,
    PensionTrackMix,
    PensionTrackMixHistory,
    PensionTrackMonth,
    PensionTrackMonthHistory,
)
from tik.db.types import MONEY_PRECISION, MONEY_SCALE, canonical
from tik.diagnostics import GridLocation, XmlLocation, vocabulary
from tik.importers.base import LocatedError, located
from tik.importers.kraken import LOCAL_TZ
from tik.ingest.raw_store import sha256_hex
from tik.text import strip_nul, track_label

FileType = Literal["csv", "mix"]

MAX_TRACK_FILE_BYTES = 100 * 1024 * 1024  # Gemel-net's 1999-2022 file is about 53 MB
BATCH = 5000
MIX_TOLERANCE = Decimal("0.5")  # percent points: the 10 main classes add up to 100
MAIN_GROUP = 2
EXPOSURE_GROUP = 1000  # exposures as % of the track's assets (not part of the 100%)
FIRST_YEAR = 1990
MAX_ID = 2_000_000_000
STAGING_DIR = "track_uploads"

_COMMON_TAIL = (
    "DEPOSITS,WITHDRAWLS,INTERNAL_TRANSFERS,NET_MONTHLY_DEPOSITS,TOTAL_ASSETS,"
    "AVG_ANNUAL_MANAGEMENT_FEE,AVG_DEPOSIT_FEE,MONTHLY_YIELD,YEAR_TO_DATE_YIELD"
)
_YIELDS = (
    "YIELD_TRAILING_3_YRS,YIELD_TRAILING_5_YRS,AVG_ANNUAL_YIELD_TRAILING_3YRS,"
    "AVG_ANNUAL_YIELD_TRAILING_5YRS,STANDARD_DEVIATION,ALPHA,SHARPE_RATIO,LIQUID_ASSETS_PERCENT,"
    "STOCK_MARKET_EXPOSURE,FOREIGN_EXPOSURE,FOREIGN_CURRENCY_EXPOSURE,MANAGING_CORPORATION_LEGAL_ID"
)


def _headers(dataset: TrackDataset, last: str) -> tuple[str, ...]:
    if dataset is TrackDataset.PENSIA:
        text = (
            "FUND_ID,FUND_NAME,PARENT_COMPANY_ID,PARENT_COMPANY_NAME,FUND_CLASSIFICATION,"
            "CONTROLLING_CORPORATION,MANAGING_CORPORATION,REPORT_PERIOD,INCEPTION_DATE,"
            f"{_COMMON_TAIL},ACTUARIAL_ADJUSTMENT,{_YIELDS},{last}"
        )
    else:
        text = (
            "FUND_ID,FUND_NAME,FUND_CLASSIFICATION,CONTROLLING_CORPORATION,MANAGING_CORPORATION,"
            "REPORT_PERIOD,INCEPTION_DATE,TARGET_POPULATION,SPECIALIZATION,SUB_SPECIALIZATION,"
            f"{_COMMON_TAIL},{_YIELDS},{last}"
        )
    return tuple(text.split(","))


# The four exact headers: dataset x its last column.
HEADERS: dict[tuple[str, ...], TrackDataset] = {
    _headers(dataset, last): dataset
    for dataset in TrackDataset
    for last in ("REPORTING_YEAR", "CURRENT_DATE")
}

_NUMBER = re.compile(r"-?\d+(\.\d+)?")
_PERIOD = re.compile(r"\d{6}")
_INT = re.compile(r"\d{1,10}")
_LIMIT = Decimal(10) ** (MONEY_PRECISION - MONEY_SCALE)


class TrackError(LocatedError, ValueError):
    """The file isn't a usable track file, or it disagrees with what tik has. `reason` and
    `params` say why in a form the UI translates (the text is English, for the CLI)."""

    def __init__(self, text: str, reason: str = "other", **params: int | str) -> None:
        super().__init__(text)
        self.reason = reason
        self.params = params


# ---------------------------------------------------------------------------------------------
# Detection


def _first_line(data: bytes) -> bytes:
    end = data.find(b"\n", 0, 8000)
    line = data[: end if end >= 0 else 8000]
    return line.removeprefix(b"\xef\xbb\xbf").rstrip(b"\r")


def looks_like_csv(data: bytes) -> bool:
    """A Pensia-net or Gemel-net CSV, or one that nearly is (a header starting `FUND_ID,`),
    which `parse_csv` then refuses with the reason."""
    return _first_line(data).startswith(b"FUND_ID,")


def looks_like_mix(data: bytes) -> bool:
    """Pensia-net's asset-mix XML: `ROW` elements with a track id (`ID_MASLUL_RISHUY`)."""
    head = data[:65536]
    return b"<ROW>" in head and b"<ID_MASLUL_RISHUY>" in head and b"<ID_SUG_NECHES>" in head


def looks_like_track_file(data: bytes) -> bool:
    return looks_like_csv(data) or looks_like_mix(data)


def is_track_file(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return looks_like_track_file(f.read(65536))
    except OSError:
        return False


# ---------------------------------------------------------------------------------------------
# Parsing


def _fail(text: str, reason: str, at: int, unit: str) -> TrackError:
    """An error at a CSV line or an XML row (its reason is prefixed `xml_` for a row)."""
    return TrackError(
        f"{unit} {at}: {text}", reason if unit == "line" else f"xml_{reason}", **{unit: at}
    )


def _decimal(raw: str, at: int, column: str, unit: str = "line") -> Decimal | None:
    """A plain decimal; blank is unknown (None), anything else that isn't a number is an error.
    More than 12 decimal places fail (the exact-money column's limit), never rounded."""
    raw = raw.strip()
    if not raw:
        return None
    if not _NUMBER.fullmatch(raw):
        raise _fail(f"{column} isn't a number", "number", at, unit)
    if "." in raw and len(raw.split(".", 1)[1]) > MONEY_SCALE:
        raise _fail(f"{column} has too many decimals", "decimals", at, unit)
    value = Decimal(raw)
    if abs(value) >= _LIMIT:
        raise _fail(f"{column} is too large", "too_large", at, unit)
    return value


def _int(raw: str, at: int, column: str, unit: str = "line") -> int:
    raw = raw.strip()
    if not _INT.fullmatch(raw) or int(raw) > MAX_ID:
        raise _fail(f"{column} isn't a valid id", "id", at, unit)
    return int(raw)


def _month(raw: str, at: int, today: date, unit: str = "line") -> date:
    raw = raw.strip()
    if not _PERIOD.fullmatch(raw):
        raise _fail(f"bad month {raw!r}", "month", at, unit)
    year, month = int(raw[:4]), int(raw[4:])
    if not 1 <= month <= 12 or year < FIRST_YEAR or (year, month) > (today.year, today.month):
        raise _fail(f"month {raw} is not valid", "month", at, unit)
    return date(year, month, 1)


def _text(raw: str) -> str | None:
    return raw.strip() or None


@dataclass(frozen=True, slots=True)
class TrackRow:
    """One track in one month, as stored (`values` are the columns of `PensionTrackMonth`)."""

    track_id: int
    month: date
    name: str | None
    classification: str | None
    managing_corporation: str | None
    target_population: str | None
    specialization: str | None
    sub_specialization: str | None
    values: tuple[Decimal | None, ...]


VALUE_COLUMNS = (
    "monthly_return_pct",
    "total_assets_m",
    "mgmt_fee_pct",
    "deposit_fee_pct",
    "stock_exposure_m",
    "foreign_exposure_m",
    "fx_exposure_m",
)
_VALUE_SOURCES = (
    "MONTHLY_YIELD",
    "TOTAL_ASSETS",
    "AVG_ANNUAL_MANAGEMENT_FEE",
    "AVG_DEPOSIT_FEE",
    "STOCK_MARKET_EXPOSURE",
    "FOREIGN_EXPOSURE",
    "FOREIGN_CURRENCY_EXPOSURE",
)
_META_SOURCES = (
    "FUND_NAME",
    "FUND_CLASSIFICATION",
    "MANAGING_CORPORATION",
    "TARGET_POPULATION",
    "SPECIALIZATION",
    "SUB_SPECIALIZATION",
)


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1255")
    except UnicodeDecodeError:
        raise TrackError(
            "not a track file: it is neither UTF-8 nor Windows-1255 text", "encoding"
        ) from None


def parse_csv(data: bytes, today: date | None = None) -> tuple[TrackDataset, Iterator[TrackRow]]:
    """The dataset a Pensia-net or Gemel-net CSV is from, and its rows, read lazily (a row that
    can't be read raises `TrackError` when reached). The header is checked now, exactly."""
    today = today or datetime.now(LOCAL_TZ).date()
    text = _decode(data)
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = tuple(h.strip() for h in next(reader))
    except (StopIteration, csv.Error):
        raise TrackError("not a track file: it is empty", "header") from None
    dataset = HEADERS.get(header)
    if dataset is None:
        raise TrackError("the header row isn't Pensia-net's or Gemel-net's", "header")
    index = {name: i for i, name in enumerate(header)}
    width = len(header)
    id_i, period_i = index["FUND_ID"], index["REPORT_PERIOD"]
    value_i = [index[c] for c in _VALUE_SOURCES]
    meta_i = [index.get(c) for c in _META_SOURCES]

    def rows() -> Iterator[TrackRow]:
        try:
            for record, cells in enumerate(reader, start=1):  # the header is record 0
                line = reader.line_num
                if not cells:
                    continue
                with located(GridLocation(record)):
                    if len(cells) != width:
                        raise TrackError(
                            f"line {line}: {len(cells)} columns instead of {width}",
                            "columns",
                            line=line,
                            count=len(cells),
                            expected=width,
                        )
                    name, classification, managing, population, special, sub = (
                        None if i is None else _text(cells[i]) for i in meta_i
                    )
                    row = TrackRow(
                        _int(cells[id_i], line, "FUND_ID"),
                        _month(cells[period_i], line, today),
                        name,
                        classification,
                        managing,
                        population,
                        special,
                        sub,
                        tuple(
                            _decimal(cells[i], line, name)
                            for i, name in zip(value_i, _VALUE_SOURCES, strict=True)
                        ),
                    )
                yield row
        except csv.Error as e:
            raise TrackError(f"line {reader.line_num}: {e}", "unreadable") from None

    return dataset, rows()


@dataclass(frozen=True, slots=True)
class MixLine:
    name: str | None
    group_name: str | None
    amount_k: Decimal | None
    pct: Decimal | None


@dataclass(frozen=True)
class MixFile:
    # (track, month) -> (group, code) -> line
    mixes: dict[tuple[int, date], dict[tuple[int, int], MixLine]]
    funds: dict[int, tuple[int | None, str | None]]  # track -> (fund id, fund name)


_ROW_TAGS = (
    "ID_KRN",
    "SHM_KRN",
    "ID_MASLUL_RISHUY",
    "TKF_DIVUACH",
    "ID_SUG_NECHES",
    "SHM_SUG_NECHES",
    "ID_SUG_NECHES_KVUTZA",
    "KVUTZAT_NECHASIM",
    "SCHUM_SUG_NECHES",
    "ACHUZ_SUG_NECHES",
)
_REQUIRED_TAGS = (
    "ID_MASLUL_RISHUY",
    "TKF_DIVUACH",
    "ID_SUG_NECHES",
    "ID_SUG_NECHES_KVUTZA",
)


# What the readers know of a track file, for masking its excerpt: the headers and element names.
VOCABULARY = vocabulary([*(c for header in HEADERS for c in header), *_ROW_TAGS])

_DECLARED = re.compile(rb"^\s*<\?xml[^>]*encoding\s*=\s*[\"']([^\"']+)[\"']")


def _require_utf8_xml(data: bytes) -> None:
    """Only UTF-8 (or ASCII) XML is read, so the byte search for entity declarations below is
    on the text the parser sees: UTF-16 or another declared encoding is refused."""
    body = data.removeprefix(b"\xef\xbb\xbf")
    declared = _DECLARED.match(body)
    if declared and declared.group(1).lower() not in (b"utf-8", b"utf8", b"us-ascii", b"ascii"):
        raise TrackError("the XML isn't UTF-8", "xml_encoding")
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        raise TrackError("the XML isn't UTF-8", "xml_encoding") from None
    if b"\x00" in body[:64]:
        raise TrackError("the XML isn't UTF-8", "xml_encoding")


def parse_mix(data: bytes, today: date | None = None) -> MixFile:
    """Pensia-net's asset-mix XML. Entity and DOCTYPE declarations are refused before parsing
    (the file is user-uploaded). Every `ROW` is kept; an empty one is skipped. Per track and
    month the 10 main classes (group 2) must add up to 100% within `MIX_TOLERANCE`."""
    today = today or datetime.now(LOCAL_TZ).date()
    _require_utf8_xml(data)
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise TrackError("the XML declares entities, which tik doesn't read", "xml_unsafe")
    try:
        root = DET.fromstring(data, forbid_dtd=True)
    except (ET.ParseError, DefusedXmlException) as e:
        raise TrackError(f"not readable XML: {e}", "xml_unreadable") from None
    mixes: dict[tuple[int, date], dict[tuple[int, int], MixLine]] = {}
    funds: dict[int, tuple[int | None, str | None]] = {}
    seen: dict[tuple[int, date, int, int], MixLine] = {}
    first_row: dict[tuple[int, date], ET.Element] = {}  # where each track and month starts
    for n, row in enumerate(root, 1):
        if row.tag == "DESCRIPTION" and n == 1:
            continue  # the real file's root (ROWSET) opens with an empty description
        cells = {child.tag: (child.text or "") for child in row}
        if row.tag == "ROW" and not any(v.strip() for v in cells.values()):
            continue  # the empty ROW
        with located(partial(XmlLocation.of, root, row)):
            _read_mix_row(n, row, cells, today, mixes, funds, seen, first_row)
    if not mixes:
        raise TrackError("the file has no asset-mix rows", "no_rows")
    for (track, month), lines in mixes.items():
        with located(partial(XmlLocation.of, root, first_row[track, month])):
            _check_mix(track, month, lines)
    return MixFile(mixes, funds)


def _read_mix_row(
    n: int,
    row: ET.Element,
    cells: dict[str, str],
    today: date,
    mixes: dict[tuple[int, date], dict[tuple[int, int], MixLine]],
    funds: dict[int, tuple[int | None, str | None]],
    seen: dict[tuple[int, date, int, int], MixLine],
    first_row: dict[tuple[int, date], ET.Element],
) -> None:
    """One `ROW` of the asset-mix file, added to `mixes` and `funds`."""
    if row.tag != "ROW":
        raise TrackError(f"element {n} isn't a ROW", "xml_structure", row=n)
    for tag in _REQUIRED_TAGS:
        if not cells.get(tag, "").strip():
            raise TrackError(f"row {n}: {tag} is missing", "xml_structure", row=n)
    track = _int(cells["ID_MASLUL_RISHUY"], n, "ID_MASLUL_RISHUY", "row")
    month = _month(cells["TKF_DIVUACH"], n, today, "row")
    code = _int(cells["ID_SUG_NECHES"], n, "ID_SUG_NECHES", "row")
    group = _int(cells["ID_SUG_NECHES_KVUTZA"], n, "ID_SUG_NECHES_KVUTZA", "row")
    line = MixLine(
        _text(cells.get("SHM_SUG_NECHES", "")),
        _text(cells.get("KVUTZAT_NECHASIM", "")),
        _decimal(cells.get("SCHUM_SUG_NECHES", ""), n, "SCHUM_SUG_NECHES", "row"),
        _decimal(cells.get("ACHUZ_SUG_NECHES", ""), n, "ACHUZ_SUG_NECHES", "row"),
    )
    key = (track, month, group, code)
    if key in seen:
        if seen[key] != line:
            raise TrackError(
                f"row {n}: a second, different line for the same class",
                "duplicate",
                row=n,
                track=track,
                month=month.isoformat(),
            )
        return
    seen[key] = line
    mixes.setdefault((track, month), {})[(group, code)] = line
    first_row.setdefault((track, month), row)
    krn = cells.get("ID_KRN", "").strip()
    fund_id = _int(krn, n, "ID_KRN", "row") if krn else None
    fund_name = _text(cells.get("SHM_KRN", ""))
    if fund_id is not None or fund_name is not None:
        funds[track] = (fund_id, fund_name)


def _check_mix(track: int, month: date, lines: dict[tuple[int, int], MixLine]) -> None:
    """The 10 main classes of one track and month have shares that add up to 100%."""
    pcts = [ln.pct for (g, _), ln in lines.items() if g == MAIN_GROUP]
    if any(p is None for p in pcts) or not pcts:
        raise TrackError(
            f"track {track}, {month:%m/%Y}: the main classes have no shares",
            "mix_missing",
            track=track,
            month=month.isoformat(),
        )
    total = canonical(sum((p for p in pcts if p is not None), Decimal(0)))
    if abs(total - 100) > MIX_TOLERANCE:
        raise TrackError(
            f"track {track}, {month:%m/%Y}: the main classes add up to {total}%, not 100%",
            "mix_sum",
            track=track,
            month=month.isoformat(),
            total=format(total, "f"),
        )


# ---------------------------------------------------------------------------------------------
# Comparing with what's stored, and storing


@dataclass
class TrackPreview:
    sha256: str
    dataset: TrackDataset
    file_type: FileType
    first_month: date
    last_month: date
    months: int  # distinct months in the file
    tracks: int
    new_tracks: int
    rows: int  # track-months (a mix's: tracks x months)
    new: int  # track-months not stored yet
    equal: int  # already stored, the same
    differing: int  # stored with other values: replaced on commit
    first_differing: tuple[int, date] | None = None
    first_differing_name: str | None = None
    # stored tracks whose name or description (a CSV) or fund (a mix) the file changes
    updated_tracks: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def changes(self) -> int:
        return self.new + self.differing + self.updated_tracks


def _stored_dataset(session: Session) -> dict[int, TrackDataset]:
    return {t.track_id: t.dataset for t in session.scalars(select(PensionTrack))}


def _clash(track: int, stored: TrackDataset, new: TrackDataset) -> TrackError:
    return TrackError(
        f"track {track} is stored from {stored.value} data and the file is {new.value} data",
        "id_clash",
        track=track,
        stored=stored.value,
        file=new.value,
    )


class _Meta:
    """The latest month's descriptive fields of each track in a file."""

    def __init__(self) -> None:
        self.latest: dict[int, TrackRow] = {}

    def see(self, row: TrackRow) -> None:
        old = self.latest.get(row.track_id)
        if old is None or row.month >= old.month:
            self.latest[row.track_id] = row


@dataclass(frozen=True, slots=True)
class Replacer:
    """Who is storing a file: what a commit writes into the history of the months it replaces."""

    sha256: str
    user_id: int | None
    at: datetime


def _no_nul(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Core inserts skip the ORM's clean-up: Postgres text refuses NUL, which XML text may hold."""
    return [{k: strip_nul(v) if isinstance(v, str) else v for k, v in r.items()} for r in rows]


def _flush_months(
    session: Session,
    new: list[dict[str, Any]],
    changed: list[dict[str, Any]],
    history: list[dict[str, Any]],
) -> None:
    session.flush()
    if new:
        session.execute(insert(PensionTrackMonth), _no_nul(new))
        new.clear()
    if history:
        session.execute(insert(PensionTrackMonthHistory), _no_nul(history))
        history.clear()
    if changed:
        session.execute(update(PensionTrackMonth), changed)
        changed.clear()


def history_record(
    key: tuple[int, date],
    old: tuple[Decimal | None, ...],
    new: tuple[Decimal | None, ...],
    replacer: Replacer,
) -> dict[str, Any]:
    """A `PensionTrackMonthHistory` row: the month `key` held `old` and the file wrote `new`."""
    record: dict[str, Any] = {f"old_{c}": v for c, v in zip(VALUE_COLUMNS, old, strict=True)}
    record.update({f"new_{c}": v for c, v in zip(VALUE_COLUMNS, new, strict=True)})
    record.update(
        track_id=key[0],
        month=key[1],
        file_sha256=replacer.sha256,
        user_id=replacer.user_id,
        at=replacer.at,
    )
    return record


def _apply_csv(
    session: Session,
    dataset: TrackDataset,
    rows: Iterator[TrackRow],
    write: bool,
    replacer: Replacer | None = None,
) -> TrackPreview:
    known = _stored_dataset(session)
    value_cols = [getattr(PensionTrackMonth, c) for c in VALUE_COLUMNS]
    stored: dict[tuple[int, date], tuple[Decimal | None, ...]] = {
        (r[0], r[1]): tuple(r[2:])
        for r in session.execute(
            select(PensionTrackMonth.track_id, PensionTrackMonth.month, *value_cols)
            .join(PensionTrack, PensionTrack.track_id == PensionTrackMonth.track_id)
            .where(PensionTrack.dataset == dataset)
        )
    }
    seen: dict[tuple[int, date], int] = {}
    meta = _Meta()
    tracks_in_file: set[int] = set()
    new_tracks: set[int] = set()
    new_batch: list[dict[str, Any]] = []
    changed_batch: list[dict[str, Any]] = []
    history_batch: list[dict[str, Any]] = []
    first = last = None
    months: set[date] = set()
    new = equal = differing = count = 0
    first_diff: tuple[int, date] | None = None
    first_diff_row: TrackRow | None = None
    for row in rows:
        key = (row.track_id, row.month)
        digest = hash((row.values, row.name))
        if key in seen:
            if seen[key] != digest:
                raise TrackError(
                    f"track {row.track_id} has two different rows for {row.month:%m/%Y}",
                    "duplicate",
                    track=row.track_id,
                    month=row.month.isoformat(),
                )
            continue
        seen[key] = digest
        count += 1
        months.add(row.month)
        first = row.month if first is None or row.month < first else first
        last = row.month if last is None or row.month > last else last
        if row.track_id not in tracks_in_file:
            tracks_in_file.add(row.track_id)
            other = known.get(row.track_id)
            if other is not None and other is not dataset:
                raise _clash(row.track_id, other, dataset)
            if other is None:
                new_tracks.add(row.track_id)
                if write:
                    session.add(_new_track(row, dataset))
        meta.see(row)
        have = stored.get(key)
        record: dict[str, Any] = dict(zip(VALUE_COLUMNS, row.values, strict=True))
        record.update(track_id=row.track_id, month=row.month)
        if have is None:
            new += 1
            new_batch.append(record)
        elif have == row.values:
            equal += 1
        else:
            differing += 1
            changed_batch.append(record)
            if write and replacer is not None:
                history_batch.append(history_record(key, have, row.values, replacer))
            if first_diff is None:
                first_diff, first_diff_row = key, row
        if write and len(new_batch) + len(changed_batch) >= BATCH:
            _flush_months(session, new_batch, changed_batch, history_batch)
        elif not write:
            new_batch.clear()
            changed_batch.clear()
    if first is None or last is None:
        raise TrackError("the file has no rows", "no_rows")
    if write:
        _flush_months(session, new_batch, changed_batch, history_batch)
    updated = _update_meta(session, meta, set(known), write)
    return TrackPreview(
        sha256="",
        dataset=dataset,
        file_type="csv",
        first_month=first,
        last_month=last,
        months=len(months),
        tracks=len(tracks_in_file),
        new_tracks=len(new_tracks),
        rows=count,
        new=new,
        equal=equal,
        differing=differing,
        first_differing=first_diff,
        first_differing_name=track_label(first_diff_row.name)
        if first_diff_row and first_diff_row.name
        else None,
        updated_tracks=updated,
    )


def _new_track(row: TrackRow, dataset: TrackDataset) -> PensionTrack:
    return PensionTrack(
        track_id=row.track_id,
        dataset=dataset,
        name=row.name,
        classification=row.classification,
        managing_corporation=row.managing_corporation,
        target_population=row.target_population,
        specialization=row.specialization,
        sub_specialization=row.sub_specialization,
        meta_month=row.month,
    )


def _update_meta(session: Session, meta: _Meta, known: set[int], write: bool) -> int:
    """The latest month's fields win: a name that changed takes the newer one, an older file
    never overwrites a newer month's. Returns how many tracks stored before this file it changes
    (a track the file adds isn't one); with `write` False nothing is changed."""
    updated = 0
    for track in session.scalars(
        select(PensionTrack).where(PensionTrack.track_id.in_(meta.latest))
    ):
        row = meta.latest[track.track_id]
        if track.meta_month is not None and row.month < track.meta_month:
            continue
        fields = (
            row.name,
            row.classification,
            row.managing_corporation,
            row.target_population,
            row.specialization,
            row.sub_specialization,
        )
        old = (
            track.name,
            track.classification,
            track.managing_corporation,
            track.target_population,
            track.specialization,
            track.sub_specialization,
        )
        if track.track_id in known and fields != old:
            updated += 1
        if write:
            (
                track.name,
                track.classification,
                track.managing_corporation,
                track.target_population,
                track.specialization,
                track.sub_specialization,
            ) = fields
            track.meta_month = row.month
    return updated


MIX_COLUMNS = ("name", "group_name", "amount_k", "pct")


def _apply_mix(
    session: Session, mix: MixFile, write: bool, replacer: Replacer | None = None
) -> TrackPreview:
    known = _stored_dataset(session)
    dataset = TrackDataset.PENSIA
    tracks = {t for t, _ in mix.mixes}
    for track in tracks:
        other = known.get(track)
        if other is not None and other is not dataset:
            raise _clash(track, other, dataset)
    months = {m for _, m in mix.mixes}
    stored: dict[tuple[int, date], dict[tuple[int, int], MixLine]] = {}
    for r in session.execute(
        select(
            PensionTrackMix.track_id,
            PensionTrackMix.month,
            PensionTrackMix.group_code,
            PensionTrackMix.code,
            PensionTrackMix.name,
            PensionTrackMix.group_name,
            PensionTrackMix.amount_k,
            PensionTrackMix.pct,
        ).where(PensionTrackMix.track_id.in_(tracks))
    ):
        if r.month in months:
            stored.setdefault((r.track_id, r.month), {})[(r.group_code, r.code)] = MixLine(
                r.name, r.group_name, r.amount_k, r.pct
            )
    new = equal = differing = 0
    first_diff: tuple[int, date] | None = None
    for key in sorted(mix.mixes):
        have = stored.get(key)
        if have is None:
            new += 1
        elif have == mix.mixes[key]:
            equal += 1
        else:
            differing += 1
            first_diff = first_diff or key
    new_tracks = tracks - set(known)
    if write:
        _store_mix(session, mix, stored, new_tracks, replacer)
    updated = _update_funds(session, mix, set(known), write)
    names = {
        t.track_id: t.label
        for t in session.scalars(select(PensionTrack).where(PensionTrack.track_id.in_(tracks)))
    }
    return TrackPreview(
        sha256="",
        dataset=dataset,
        file_type="mix",
        first_month=min(months),
        last_month=max(months),
        months=len(months),
        tracks=len(tracks),
        new_tracks=len(new_tracks),
        rows=len(mix.mixes),
        new=new,
        equal=equal,
        differing=differing,
        first_differing=first_diff,
        first_differing_name=names.get(first_diff[0]) if first_diff else None,
        updated_tracks=updated,
    )


def _update_funds(session: Session, mix: MixFile, known: set[int], write: bool) -> int:
    """Like `_update_meta`, for the fund a track belongs to: an older file never overwrites a
    newer month's, and a file that names no fund for a track leaves it (the site's files hold one
    month each, so a file has one fund per track).
    Returns how many tracks stored before this file get another fund (or their first); with
    `write` False nothing is changed."""
    updated = 0
    month_of = dict(sorted(mix.mixes))  # the latest one stays
    for track in session.scalars(select(PensionTrack).where(PensionTrack.track_id.in_(month_of))):
        fund = mix.funds.get(track.track_id)
        month = month_of[track.track_id]
        if fund is None or (track.fund_month is not None and month < track.fund_month):
            continue
        if track.track_id in known and fund != (track.fund_id, track.fund_name):
            updated += 1
        if write:
            track.fund_id, track.fund_name = fund
            track.fund_month = month
    return updated


def mix_history_rows(
    key: tuple[int, date],
    lines: dict[tuple[int, int], MixLine],
    side: str,
    replacer: Replacer,
) -> list[PensionTrackMixHistory]:
    """`PensionTrackMixHistory` rows for the month `key`'s `lines` (`side` "old" or "new")."""
    return [
        PensionTrackMixHistory(
            track_id=key[0],
            month=key[1],
            side=side,
            group_code=group,
            code=code,
            name=line.name,
            group_name=line.group_name,
            amount_k=line.amount_k,
            pct=line.pct,
            file_sha256=replacer.sha256,
            user_id=replacer.user_id,
            at=replacer.at,
        )
        for (group, code), line in lines.items()
    ]


def _store_mix(
    session: Session,
    mix: MixFile,
    stored: dict[tuple[int, date], dict[tuple[int, int], MixLine]],
    new_tracks: set[int],
    replacer: Replacer | None = None,
) -> None:
    for new_id in new_tracks:
        session.add(PensionTrack(track_id=new_id, dataset=TrackDataset.PENSIA))
    session.flush()
    batch: list[dict[str, Any]] = []
    for key, lines in mix.mixes.items():
        have = stored.get(key)
        if have == lines:
            continue
        if have is not None:
            if replacer is not None:
                session.add_all(mix_history_rows(key, have, "old", replacer))
                session.add_all(mix_history_rows(key, lines, "new", replacer))
            session.execute(
                delete(PensionTrackMix).where(
                    PensionTrackMix.track_id == key[0], PensionTrackMix.month == key[1]
                )
            )
        for (group, code), line in lines.items():
            batch.append(
                {
                    "track_id": key[0],
                    "month": key[1],
                    "group_code": group,
                    "code": code,
                    "name": line.name,
                    "group_name": line.group_name,
                    "amount_k": line.amount_k,
                    "pct": line.pct,
                }
            )
        if len(batch) >= BATCH:
            session.execute(insert(PensionTrackMix), _no_nul(batch))
            batch = []
    if batch:
        session.execute(insert(PensionTrackMix), _no_nul(batch))


def _run(
    session: Session,
    data: bytes,
    write: bool,
    today: date | None,
    user_id: int | None = None,
) -> TrackPreview:
    if looks_like_csv(data):
        dataset, rows = parse_csv(data, today)
        replacer = Replacer(sha256_hex(data), user_id, datetime.now(UTC)) if write else None
        found = _apply_csv(session, dataset, rows, write, replacer)
    elif looks_like_mix(data):
        replacer = Replacer(sha256_hex(data), user_id, datetime.now(UTC)) if write else None
        found = _apply_mix(session, parse_mix(data, today), write, replacer)
    else:
        raise TrackError("not a Pensia-net or Gemel-net file", "unrecognized")
    found.sha256 = sha256_hex(data)
    return found


def preview(session: Session, data: bytes, today: date | None = None) -> TrackPreview:
    """What storing the file would do. Nothing is written (the session's pending state is left
    untouched), but the whole file is read, so any error in it comes now."""
    return _run(session, data, False, today)


def commit(
    session: Session,
    settings: Settings,
    data: bytes,
    today: date | None = None,
    user_id: int | None = None,
) -> TrackPreview:
    """Store the file: new months added, differing months replaced (their old values kept in
    `PensionTrackMonthHistory`, with the file, `user_id` and the time). Reads it again and
    refuses what `preview` refuses. Takes a backup first. Doesn't commit the session."""
    _run(session, data, False, today)  # all of it parses, and nothing clashes, before any write
    backup_database(session, settings, "tracks")
    return _run(session, data, True, today, user_id)


# ---------------------------------------------------------------------------------------------
# Staging an upload between its preview and its commit (the files are large; a preview that
# was never committed is dropped after a day)

STAGING_MAX_AGE = 24 * 3600


def _staging(settings: Settings) -> Path:
    return settings.data_dir / STAGING_DIR


def stage(settings: Settings, data: bytes, now: float | None = None) -> str:
    """Keep an uploaded file until it is committed or dropped; return its key (the sha256).
    Files (and half-written temporary ones) older than a day are removed."""
    import os
    import tempfile
    import time

    if settings.raw_bucket:  # hosted: no lasting disk, so the bucket keeps it
        key = sha256_hex(data)
        storage.stage_blob(settings, f"{key}.tracks", data, now)
        return key
    root = _staging(settings)
    root.mkdir(parents=True, exist_ok=True)
    now = time.time() if now is None else now
    for old in (*root.glob("*.tracks"), *root.glob(".*.tmp")):
        try:  # another upload or a commit may remove it meanwhile
            if now - old.stat().st_mtime > STAGING_MAX_AGE:
                old.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
    key = sha256_hex(data)
    fd, tmp = tempfile.mkstemp(prefix=f".{key}.", suffix=".tmp", dir=root)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, root / f"{key}.tracks")
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return key


def staged(settings: Settings, key: str) -> bytes:
    """The staged file for `key` (a sha256); FileNotFoundError when it isn't there."""
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise FileNotFoundError(key)
    if settings.raw_bucket:
        return storage.staged_blob(settings, f"{key}.tracks")
    return (_staging(settings) / f"{key}.tracks").read_bytes()


def unstage(settings: Settings, key: str) -> None:
    if re.fullmatch(r"[0-9a-f]{64}", key):
        if settings.raw_bucket:
            storage.unstage_blob(settings, f"{key}.tracks")
            return
        (_staging(settings) / f"{key}.tracks").unlink(missing_ok=True)
