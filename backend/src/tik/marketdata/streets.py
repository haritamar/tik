"""Whether an Israeli street is in the official list of its town's streets, and which it may be
instead: advice on a typed address that asks nobody. See docs/plan/08-market-data.md, "The official
street list" (#34).

`streets.txt` is built from the Population Authority's two lists on data.gov.il (the
`find-provider-data` skill): the plain one, and the one with the streets' other names.

    uv run python -m tik.marketdata.streets STREETS.csv STREETS_WITH_SYNONYMS.csv

A line for each town: its name, then its streets, separated by tabs; a street is its official name
and its other names, separated by `|`.
"""

from __future__ import annotations

import csv
import re
import sys
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher, get_close_matches
from functools import cache, lru_cache
from pathlib import Path

from tik.marketdata.house_places import hebrew_name, place_key

PATH = Path(__file__).with_name("streets.txt")
WHOLE_TOWN = "9000"  # the "street" that stands for the town itself
PLAIN = ["סמל_ישוב", "שם_ישוב", "סמל_רחוב", "שם_רחוב"]
SYNONYMS = ["region_code", "region_name", "city_code", "city_name", "street_code", "street_name",
            "street_name_status", "official_code"]  # fmt: skip
# Street, avenue, alley, road, square, neighbourhood: written or left out as one likes.
KINDS = frozenset(
    ["רחוב", "ברחוב", "רח", "שדרות", "בשדרות", "שדרת", "שד", "סמטת", "סימטת", "סמטה", "סימטה",
     "סמ", "דרך", "בדרך", "כיכר", "ככר", "שכונת", "שכונה", "שכ"]
)  # fmt: skip
# A corner, a flat, a floor, an entrance; and a number or a building, where a number follows (a
# street's name can hold "house").
UNIT = (
    r"(?<!\S)(?:(?:פינת|דירה|קומה|כניסה)(?=\s)"
    r"|(?:מספר|מס['\u05f3]?|בית|בני?ין)(?=\s*\d))"
)
# Where a street's name may end and the rest of the address begins: also at a last lone letter.
REST = re.compile(rf"\d+|[,(]|{UNIT}|(?<=\s)[א-ת]['\u05f3]?(?=\s*(?:$|[,\d]))")
SUGGESTED = 3
CLOSE = 0.7  # how alike two words are for one to be suggested for the other
AS_GOOD = 0.1  # how much less alike than the best one a suggestion may be


@dataclass(frozen=True)
class Town:
    names: tuple[tuple[str, frozenset[str]], ...]  # official name, the words of one of its names
    words: frozenset[str]


@cache
def _towns() -> dict[str, str]:
    """Each town's streets as they are in the file, by the key of its name, or of the first part
    of a joined name where no town has that name and only one starts so."""
    whole: dict[str, str] = {}
    short: dict[str, set[str]] = defaultdict(set)
    for line in PATH.read_text(encoding="utf-8").splitlines():
        name, _, streets = line.partition("\t")
        key = place_key(name)
        # Two towns written alike: nothing can be said of either.
        whole[key] = "" if key in whole else streets
        first, dash, _rest = name.partition("-")
        if dash:
            short[place_key(first)].add(streets)
    return {key: next(iter(of)) for key, of in short.items() if len(of) == 1} | whole


def _words(name: str) -> frozenset[str]:
    """A name as it is compared: its words in any order, without quote marks and the kind of
    street, and each letter once where two are often written."""
    plain = re.sub("['\"`\u05f3\u05f4\u2018-\u201f]", "", unicodedata.normalize("NFKC", name))
    found = re.findall(r"[^\W\d_]+|\d+", plain)
    words = frozenset(w if w.isdigit() else re.sub(r"(.)\1+", r"\1", w) for w in found)
    return words - KINDS or words


@lru_cache(maxsize=8)
def _streets(streets: str) -> Town:
    names = tuple(
        (street.partition("|")[0], _words(name))
        for street in streets.split("\t")
        for name in street.split("|")
    )
    return Town(names, frozenset(w for _, words in names for w in words))


def _in_town(city: str) -> Town | None:
    """The streets of a town; None when tik doesn't know the town or it has no street names."""
    streets = _towns().get(place_key(city))
    if streets is None and (hebrew := hebrew_name(city)) is not None:
        streets = _towns().get(place_key(hebrew))
    return _streets(streets) if streets else None


@lru_cache(maxsize=256)  # the heads of one street share their words
def _close(word: str, known: frozenset[str]) -> dict[str, float]:
    """The known words this one may be, with how alike they are: itself where it is one."""
    if word in known or word.isdigit():
        return {word: 1.0}
    close = get_close_matches(word, known, n=8, cutoff=CLOSE)
    return {other: SequenceMatcher(None, word, other).ratio() for other in close}


def _alike(words: frozenset[str], town: Town) -> list[str]:
    """The official names of the streets that have each of these words, or one close to it."""
    options = {w: _close(w, town.words) for w in words}
    if not all(options.values()):
        return []
    found: dict[str, tuple[float, int]] = {}
    for official, theirs in town.names:
        likeness = [
            max((of[o] for o in of.keys() & theirs), default=0.0) for of in options.values()
        ]
        if all(likeness):
            rank = (-sum(likeness), len(theirs))
            found[official] = min(rank, found.get(official, rank))
    best = min(found.values(), default=(0.0, 0))[0]
    good = [name for name, (likeness, _) in found.items() if likeness <= best + AS_GOOD]
    return sorted(good, key=lambda name: (found[name], name))[:SUGGESTED]


def _instead(street: str, heads: list[str], town: Town) -> list[str]:
    """The listed streets like the longest of these heads that has any, each with what is typed
    after that head, so that no part of a name is both in the name and after it."""
    for n in reversed(range(len(heads))):
        words = _words(heads[n])
        if not words - KINDS or (n and words == _words(heads[n - 1])):
            continue  # nothing to look for, or only a house number that repeats the street's
        rest = street[len(heads[n]) :].strip()
        after = {w for w in _words(rest) if not w.isdigit()}
        found = [
            name
            for name in _alike(words, town)
            if not after & (theirs := _words(name))
            and all(w in words for w in theirs if w.isdigit())
        ]
        if found:
            space = "" if not rest or rest.startswith(",") else " "
            return [name + space + rest for name in found]
    return []


@lru_cache(maxsize=256)  # a page asks again each time it reads the property
def unlisted(city: str, street: str) -> tuple[str, ...] | None:
    """None when there is nothing to say: the street is listed, it isn't written in Hebrew (the
    list is only in Hebrew), or its town isn't known or has no street names. Otherwise what may
    have been meant, best first and maybe nothing, each with the rest of the address as typed.

    A name that is part of a listed one ("Herzl" for "Herzl Binyamin Ze'ev") is listed."""
    if not re.search("[א-ת]", street) or (town := _in_town(city)) is None:
        return None
    heads = [head for m in REST.finditer(street) if (head := street[: m.start()]).strip()]
    heads.append(street)
    # The name may also come after a number or a flat, or before the town's own name.
    first = [part for part in REST.split(street) if re.search("[א-ת]", part)][:1]
    typed = [_words(part) for part in heads + first]
    here = _words(city) | _words(hebrew_name(city) or "")
    typed += [words - here for words in typed]
    named = [words for words in typed if words - KINDS]
    if not named or any(words <= theirs for words in named for _, theirs in town.names):
        return None
    if re.match(UNIT, street.strip()):
        return None  # a flat or a floor comes first: which part is the street isn't clear
    return tuple(_instead(street, heads, town))


def _rows(path: Path, titles: list[str]) -> list[list[str]]:
    with path.open(encoding="cp1255", newline="") as file:
        first, *rows = ([cell.strip() for cell in row] for row in csv.reader(file))
    if first != titles:
        raise ValueError(f"{path.name}: unexpected columns")
    if any(re.search(r"[\t\n|]", cell) for row in rows for cell in row):
        raise ValueError(f"{path.name}: a name holds a separator")
    return rows


def build(plain: Path, synonyms: Path) -> str:
    """The file's text. Official names come from the plain list, as the other one has their
    brackets reversed. Of the other names, those kept are the ones the check needs."""
    towns: dict[str, str] = {}
    streets: dict[str, dict[str, list[str]]] = defaultdict(dict)
    for town, town_name, code, name in _rows(plain, PLAIN):
        towns[town] = town_name
        if code != WHOLE_TOWN:
            streets[town][code] = [name]
    known = {town: {_words(names[0]) for names in of.values()} for town, of in streets.items()}
    for _, _, town, _, _, name, status, official in _rows(synonyms, SYNONYMS):
        names = streets.get(town, {}).get(official)
        if status == "official" or names is None:
            continue
        words = _words(name)
        if words and not any(words <= theirs for theirs in known[town]):
            known[town].add(words)
            names.append(name)
    return "".join(
        "\t".join([towns[t], *sorted("|".join(names) for names in streets[t].values())]) + "\n"
        for t in sorted(towns, key=lambda t: (towns[t], t))
    )


if __name__ == "__main__":  # pragma: no cover - run by hand with new files
    text = build(Path(sys.argv[1]), Path(sys.argv[2]))
    PATH.write_text(text, encoding="utf-8")
    print(f"{len(text.splitlines())} towns, {len(text.encode()) // 1024} KB")
