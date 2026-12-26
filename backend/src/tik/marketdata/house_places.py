"""Which house-price index a place has: Israel's towns with their CBS district, and the metropolitan
areas in FHFA's file. See docs/plan/08-market-data.md, "House-price indices" (#27).

`house_places.json` is built from two public files (the `find-provider-data` skill says where):

    uv run python -m tik.marketdata.house_places LOCALITIES.xlsx hpi_at_metro.csv
"""

from __future__ import annotations

import csv
import json
import re
import sys
import unicodedata
from functools import cache
from pathlib import Path
from typing import TypedDict

from tik.marketdata.house_index import DISTRICTS, FHFA, ISRAELI, NATIONAL

PATH = Path(__file__).with_name("house_places.json")
JUDEA_AND_SAMARIA = 7  # CBS publishes no index of it, so the national one stands in (#27)
# The localities file's columns, by their titles.
COLUMNS = {"he": "שם יישוב", "en": "שם יישוב באנגלית", "district": "סמל מחוז"}

SPELLINGS = str.maketrans("qw", "kv")
# English names in use that no spelling rule leads to from the one CBS prints.
ALSO_CALLED = {
    "Safed": "Zefat", "Eilat": "Elat", "Kfar Saba": "Kefar Sava", "Acre": "Akko",
    "Jaffa": "Tel Aviv-Yafo", "Caesarea": "Qesaryya", "Beit Shemesh": "Bet Shemesh",
    "Beit She'an": "Bet She'an", "Bnei Brak": "Bene Beraq", "Sderot": "Sederot",
    "Kiryat Shmona": "Qiryat Shemona", "Kiryat Malachi": "Qiryat Mal'akhi",
    "Zichron Yaakov": "Zikhron Ya'aqov", "Givat Shmuel": "Giv'at Shemu'el",
    "Beitar Illit": "Betar Illit", "Yokneam": "Yoqne'am Illit", "Meitar": "Metar",
    "Tirat Carmel": "Tirat Karmel", "Rechasim": "Rekhasim", "Kochav Yair": "Kokhav Ya'ir",
    "Shfaram": "Shefar'am",
}  # fmt: skip


class Places(TypedDict):
    towns: list[tuple[str, str, int]]  # Hebrew name, English name, district
    areas: dict[str, str]  # FHFA's number of a metropolitan area -> its name


def _tidy(name: object) -> str:
    return re.sub(r"\s*-\s*", "-", " ".join(str(name or "").split()))


def place_key(name: str) -> str:
    """A name as it is compared: its letters and digits, each once where two are often written
    (קריית and קרית), and one spelling for the English ones that vary (Petaẖ Tiqwa and Petah
    Tikva, H̱erẕliyya and Herzliya)."""
    plain = unicodedata.normalize("NFKD", name.casefold())
    letters = "".join(c for c in plain if c.isalnum()).translate(SPELLINGS)
    return re.sub(r"(.)\1+", r"\1", letters).replace("tz", "z").replace("iy", "i")


@cache
def places() -> Places:
    found: Places = json.loads(PATH.read_text(encoding="utf-8"))
    return found


@cache
def _towns() -> dict[str, set[int]]:
    """The towns (their places in the list) by the key of their names, and of the first part of a
    joined name (Tel Aviv for Tel Aviv-Yafo). A key can be more than one town's."""
    whole: dict[str, set[int]] = {}
    short: dict[str, set[int]] = {}
    for n, (he, en, _) in enumerate(places()["towns"]):
        for name in (he, en):
            if key := place_key(name):
                whole.setdefault(key, set()).add(n)
            first, dash, _rest = name.partition("-")
            if dash and len(key := place_key(first)) > 2:
                short.setdefault(key, set()).add(n)
    merged = short | whole  # a town's full name comes before another's first part
    for other, printed in ALSO_CALLED.items():
        merged.setdefault(place_key(other), merged[place_key(printed)])
    return merged


@cache
def _districts() -> dict[str, int]:
    """Each town's district by its key. A key that two districts have is left out."""
    towns = places()["towns"]
    found = {key: {towns[n][2] for n in of} for key, of in _towns().items()}
    return {key: next(iter(of)) for key, of in found.items() if len(of) == 1}


def same_town(a: str, b: str) -> bool:
    """Whether two names are of one Israeli town, in either language and any of its spellings."""
    one, other = place_key(a), place_key(b)
    if one == other:
        return bool(one)
    towns = _towns().get(one, set())
    return len(towns) == 1 and towns == _towns().get(other)


def hebrew_name(town: str) -> str | None:
    """The Hebrew name of the one Israeli town called this in either language; None when tik
    doesn't know it, or it is more than one town's."""
    found = _towns().get(place_key(town), set())
    return places()["towns"][next(iter(found))][0] if len(found) == 1 else None


def series_of_town(name: str) -> str | None:
    """The index of an Israeli town's district; None when tik doesn't know the town."""
    district = _districts().get(place_key(name))
    return None if district is None else DISTRICTS.get(district, NATIONAL)


def is_published(series: str, country: str) -> bool:
    """Whether the publisher has this series, for a property in this country. A series that isn't
    there would be asked for again every few days, with a warning to everyone."""
    if country == "IL":
        return series in ISRAELI
    provider, _, code = series.partition(":")
    return country == "US" and provider == FHFA and code in places()["areas"]


def index_name(series: str) -> str:
    """A stored index in words of its own: an American metropolitan area by its name, and in Israel
    `national`, or `district` for a town's own."""
    if series in ISRAELI:
        return "national" if series == NATIONAL else "district"
    return places()["areas"].get(series.partition(":")[2], series)


def area_series(name: str) -> str | None:
    """The index of the metropolitan area with exactly this name, but for case and spacing."""
    wanted = " ".join(name.split()).casefold()
    found = (code for code, area in places()["areas"].items() if area.casefold() == wanted)
    return next((f"{FHFA}:{code}" for code in found), None)


def _cities_and_states(area: str) -> tuple[set[str], set[str]]:
    """What a name such as "Dallas-Plano-Irving, TX (MSAD)" is made of."""
    cities, _, states = area.partition(",")
    return {place_key(c) for c in re.split(r"[-/]", cities)} - {""}, set(
        re.findall(r"\b[A-Z]{2}\b", states.upper())
    )


def areas_like(name: str) -> tuple[list[str], list[str]]:
    """The areas somebody who wrote this may mean: those named after the city, in its state if one
    was given; and all of that state's."""
    cities, states = _cities_and_states(name)
    known = [(area, *_cities_and_states(area)) for area in sorted(places()["areas"].values())]
    there = [k for k in known if not states or states & k[2]]
    named = [area for area, theirs, _ in there if cities & theirs]
    return named, [area for area, _, _ in there] if states else []


def build(localities: Path, metros: Path) -> Places:
    import openpyxl

    rows = (
        openpyxl.load_workbook(localities, read_only=True).worksheets[0].iter_rows(values_only=True)
    )
    titles = [str(t).strip() for t in next(iter(rows))]
    he, en, district = (titles.index(COLUMNS[c]) for c in ("he", "en", "district"))
    towns: list[tuple[str, str, int]] = []
    for row in rows:
        number = int(str(row[district]))
        if number not in {*DISTRICTS, JUDEA_AND_SAMARIA}:
            raise ValueError(f"unknown district {number}")
        if row[en]:  # without one it is a regional council's land or an industrial site
            towns.append((_tidy(row[he]), _tidy(row[en]), number))
    with metros.open(encoding="utf-8", newline="") as file:
        areas = {row[1].strip(): row[0].strip() for row in csv.reader(file) if row}
    return {"towns": sorted(set(towns)), "areas": dict(sorted(areas.items()))}


if __name__ == "__main__":  # pragma: no cover - run by hand with new files
    new = build(Path(sys.argv[1]), Path(sys.argv[2]))
    lines = ",\n".join(json.dumps(t, ensure_ascii=False) for t in new["towns"])
    areas = json.dumps(new["areas"], ensure_ascii=False, indent=0)
    PATH.write_text(f'{{"towns": [\n{lines}\n],\n"areas": {areas}}}\n', encoding="utf-8")
    print(f"{len(new['towns'])} towns, {len(new['areas'])} areas")
