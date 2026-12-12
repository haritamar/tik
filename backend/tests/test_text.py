import pytest

from tik.text import normalize_text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  קניה   רצף ", "קניה רצף"),
        ("תנועות בני״ע", 'תנועות בני"ע'),  # gershayim
        ("מס בחו''ל", 'מס בחו"ל'),  # doubled apostrophe
        ("“quoted”", '"quoted"'),
        ("מח׳", "מח'"),  # geresh
        ("it’s", "it's"),
        ("a\tb\nc", "a b c"),
        ("", ""),
    ],
)
def test_normalize_text(raw: str, expected: str) -> None:
    assert normalize_text(raw) == expected


def test_idempotent() -> None:
    once = normalize_text(" תיק ני״ע  ")
    assert normalize_text(once) == once


def test_space_marks_are_every_whitespace_normalize_text_collapses() -> None:
    from tik.text import SPACE_MARKS

    assert {"\x0b", "\x0c", "\x1c", "\x85", "\u1680", "\u2000", "\u200a", "\u2028", "\u2029",
            "\u202f", "\u205f", "\u3000", "\u00a0"} <= set(SPACE_MARKS)  # fmt: skip
    assert " " not in SPACE_MARKS
    assert all(normalize_text(f"a{c}b") == "a b" for c in SPACE_MARKS)
