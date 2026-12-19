import pytest

from tik.text import decode_entities, normalize_text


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


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("R&amp;D Fund", "R&D Fund"),
        ("&quot;A&quot; &lt;B&gt; C&#39;s &#x26; D", '"A" <B> C\'s & D'),
        ("a&nbsp;b", "a b"),
        ("&#8220;A&#8221;", '"A"'),  # spelled as any other cell's quotes
        ("&amp;lt;", "&lt;"),  # one pass
        # Not entities: a name's own text, however close.
        ("AT&T", "AT&T"),
        ("R&LT Fund", "R&LT Fund"),
        ("R&LTX; Fund", "R&LTX; Fund"),
        ("A  &  B;", "A  &  B;"),  # and nothing else in the name changes
        ("&#1;", "&#1;"),  # never an empty name
        ("&#" + "9" * 5000 + ";", "&#" + "9" * 5000 + ";"),
    ],
)
def test_decode_entities(raw: str, expected: str) -> None:
    assert decode_entities(raw) == expected
