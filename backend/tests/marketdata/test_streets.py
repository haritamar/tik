"""The offline check of an Israeli street. Towns are real public names; the streets are invented."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tik.marketdata import streets
from tik.marketdata.house_places import hebrew_name
from tik.marketdata.streets import PLAIN, SYNONYMS, build, unlisted

LIST = """\
חיפה\tשד דוגמה\tז'קרנדה לבנה|הלבנה\tבן חרוב (הגדול)\tרח 120\tשקמה\tשיקמון\tחטיבה 7
באר שבע
כוכב יאיר-צור יגאל\tאשחר
מעלות-תרשיחא\tערבה
צוקי ים\tערבה
צוקים
"""


@pytest.fixture
def listed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    path = tmp_path / "streets.txt"
    path.write_text(LIST, encoding="utf-8")
    monkeypatch.setattr(streets, "PATH", path)
    streets._towns.cache_clear()
    unlisted.cache_clear()
    yield
    streets._towns.cache_clear()
    unlisted.cache_clear()


@pytest.mark.usefixtures("listed")
@pytest.mark.parametrize(
    ("city", "street"),
    [
        ("חיפה", "דוגמה"), ("Haifa", "שדרות דוגמה 5א"), ("חיפה", "דוגמה 12/3, דירה 4"),
        ("חיפה", "לבנה ז\u05f3קרנדה 3"), ("חיפה", "זקרנדה 3"), ("חיפה", "הלבנה 3"),
        ("חיפה", "בן-חרוב 7"), ("חיפה", "רחוב 120 8"), ("חיפה", "רח' 120"),
        ("חיפה", "שקמה פינת דוגמה"), ("חיפה", "שקמה דירה 4"),
        ("חיפה", "שקמה מס' 5"), ("חיפה", "שקמה מס 5"), ("חיפה", "שקמה בית 5"),
        ("חיפה", "שקמה בניין 2"), ("חיפה", "שקמה א"), ("חיפה", "5 שקמה"),
        ("חיפה", "שקמה - חיפה"), ("Haifa", "שקמה חיפה"),
        ("חיפה", "ברחוב שקמה 5"), ("חיפה", "דירה 4, שקמה 5"),
        ("כוכב יאיר", "אשחר 1"), ("Kochav Yair", "אשחר 1"), ("מעלות", "ערבה"),
    ],
)  # fmt: skip
def test_a_listed_street_needs_no_advice(city: str, street: str) -> None:
    assert unlisted(city, street) is None


@pytest.mark.usefixtures("listed")
@pytest.mark.parametrize(
    ("city", "street"),
    [
        ("Haifa", "Nowhere St 5"),  # the list is only in Hebrew
        ("באר שבע", "אין כזה 5"),  # a town with no street names
        ("עיר שאיננה", "אין כזה 5"),
        ("חיפה", "רחוב"),
        ("חיפה", "דירה 4"),
        ("צוקי ים", "אין כזה 5"),  # another town is written alike
    ],
)
def test_nothing_is_said_where_the_list_cannot_tell(city: str, street: str) -> None:
    assert unlisted(city, street) is None


@pytest.mark.usefixtures("listed")
@pytest.mark.parametrize(
    ("street", "similar"),
    [
        ("דוגמא 5", ["שד דוגמה 5"]),
        ("רחוב זקרנדא 5א, דירה 2", ["ז'קרנדה לבנה 5א, דירה 2"]),
        ("בן חרוף", ["בן חרוב (הגדול)"]),
        ("שקמא, נווה", ["שקמה, נווה"]),
        ("בן חרוף (הגדול) 5", ["בן חרוב (הגדול) 5"]),  # nothing of the name twice
        ("בן חרוף (הגדול מאוד) 5", []),
        ("חטבה 7", ["חטיבה 7"]),
        ("חטבה 7 7, דירה 1", ["חטיבה 7 7, דירה 1"]),
        ("חטבה 8", []),  # not that number, and not "7 8"
        ("רחוב 9999 3", []),
        ("אין כזה 5", []),
        ("דוגמה לבנה", []),  # each word is of another street
    ],
)
def test_an_unlisted_street_has_the_ones_like_it(street: str, similar: list[str]) -> None:
    assert unlisted("חיפה", street) == tuple(similar)


@pytest.mark.usefixtures("listed")
def test_a_joined_town_is_known_by_its_first_part_only_when_no_other_has_it() -> None:
    assert unlisted("כוכב יאיר", "אין כזה") == unlisted("מעלות-תרשיחא", "אין כזה") == ()


def test_the_hebrew_name_of_a_town() -> None:
    assert hebrew_name("Haifa") == hebrew_name("חיפה") == "חיפה"
    assert hebrew_name("Nowhere") is None


def _csv(path: Path, rows: list[list[str]]) -> Path:
    text = "".join(",".join(f"{cell} " for cell in row) + "\r\n" for row in rows)
    path.write_bytes(text.encode("cp1255"))
    return path


def test_the_list_is_built_from_the_two_files(tmp_path: Path) -> None:
    plain = _csv(tmp_path / "plain.csv", [
        PLAIN, ["2", "חיפה", "9000", "חיפה"], ["2", "חיפה", "101", "שקמה (הגדולה)"],
        ["2", "חיפה", "102", "אשחר"], ["1", "באר שבע", "9000", "באר שבע"],
    ])  # fmt: skip

    def other(code: str, name: str, status: str, official: str) -> list[str]:
        return ["3", "חיפה", "2", "חיפה", code, name, status, official]

    synonyms = _csv(tmp_path / "synonyms.csv", [
        SYNONYMS, other("101", "שקמה )הגדולה(", "official", "101"),
        other("201", "שקמה", "synonym of 101", "101"),  # already known: a part of the name
        other("202", "העץ", "synonym of 101", "101"),
        other("203", "העץ", "synonym of 101", "101"),
        other("204", "חיפה עיר", "synonym of 9000", "9000"),
    ])  # fmt: skip
    assert build(plain, synonyms) == "באר שבע\nחיפה\tאשחר\tשקמה (הגדולה)|העץ\n"
    with pytest.raises(ValueError, match="unexpected columns"):
        build(synonyms, plain)
    split = _csv(tmp_path / "split.csv", [PLAIN, ["2", "חיפה", "101", "שקמה|אשחר"]])
    with pytest.raises(ValueError, match="separator"):
        build(split, synonyms)


def test_the_committed_list_has_the_towns_tik_knows() -> None:
    lines = streets.PATH.read_text(encoding="utf-8").splitlines()
    assert len(lines) > 1300 and sum("\t" in line for line in lines) > 800
    assert unlisted("Tel Aviv", "דיזנגוף 1") is None
    similar = unlisted("תל אביב", "דיזנגוב 1")
    assert similar and similar[0] == "דיזנגוף 1"
