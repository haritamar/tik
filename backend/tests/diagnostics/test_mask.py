"""Masking rules, one expected value each."""

from __future__ import annotations

import pytest

from tik.diagnostics import mask_text, vocabulary

V = vocabulary(["Total value (ILS)", "Date", "Amount", "ILS", "USD", "סך הכל", "Net value"])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("31/12/2024", "DD/MM/YYYY"),
        ("1/2/24", "D/M/YY"),
        ("05.03.2024", "DD.MM.YYYY"),
        ("2024-01-31", "YYYY-MM-DD"),
        ("2024/1/5", "YYYY/M/D"),
        ("2024-01-31T10:20:30Z", "YYYY-MM-DDTHH:MM:SSZ"),
        ("2024-01-31 10:20", "YYYY-MM-DD HH:MM"),
        ("2024-01-31T10:20:30.123+02:00", "YYYY-MM-DDTHH:MM:SS.fff+HH:MM"),
        ("2024-01-31T10:20:30-0500", "YYYY-MM-DDTHH:MM:SS-HHMM"),
        ("20240131", "YYYYMMDD"),
        ("20241345", "99999999"),  # not a calendar date: a number
        ("12345678", "99999999"),
        ("31/13/2024", "99/99/9999"),
        ("30/02/2024", "99/99/9999"),
        ("9:05", "H:MM"),
        ("10:05:07", "HH:MM:SS"),
        ("1,234.50", "9,999.99"),
        ("-1,234.50", "-9,999.99"),
        ("(1,234.50)", "(9,999.99)"),
        ("12.5%", "99.9%"),
        ("₪1,000", "₪9,999"),
        ("$5", "$9"),
        ("1.234,56", "9.999,99"),
        ("IL0011234567", "AA9999999999"),
        ("US0378331005", "AA9999999999"),
        ("12-3456-AB", "99-9999-‹2›"),
        ("Date", "Date"),
        ("Date: 31/12/2024", "Date: DD/MM/YYYY"),
        ("Total value (ILS)", "Total value (ILS)"),
        ("Total value (ILS) 1,500", "Total value (ILS) 9,999"),
        ("סך הכל", "סך הכל"),
        ("דנה כהן", "‹7›"),
        ("Dana Levi", "‹9›"),
        ("  Date  ", "  Date  "),
        ("Amount  USD", "‹11›"),  # compared as a whole run, not word by word
        ("dana@example.com", "‹4›@‹11›"),
        ("- Date -", "- Date -"),
        ("", ""),
        ("---", "---"),
    ],
)
def test_mask_text(text: str, expected: str) -> None:
    assert mask_text(text, V) == expected


def test_run_length_counts_characters_and_mark_is_stable() -> None:
    assert mask_text("דנה", V) == "‹3›"


def test_quotes_normalize_before_compare() -> None:
    vocab = vocabulary(['חברה בע"מ'])
    assert mask_text("חברה בע״מ", vocab) == 'חברה בע"מ'


def test_vocabulary_splits_like_mask_text() -> None:
    vocab = vocabulary(["Total value (ILS)", "Net P/L", "Q1 total", "Σ 12"])
    assert {"Total value", "ILS", "Net P", "L", "total"} <= vocab
    assert not any(any(c.isdigit() for c in w) for w in vocab)
    assert mask_text("Net P/L", vocab) == "Net P/L"


def test_vocabulary_splits_at_placeholders() -> None:
    vocab = vocabulary(["Hello {{name}}, you hold {{count}} items", "{{x}} of {{y}}"])
    assert vocab == {"Hello", "you hold", "items", "of"}
    assert "name" not in vocab
    assert mask_text("Hello 5, you hold 3 items", vocab) == "Hello 9, you hold 9 items"


def test_long_text_is_fast_and_counted() -> None:
    import time

    start = time.perf_counter()
    out = mask_text("a" * 100_000, V)
    assert time.perf_counter() - start < 10  # linear in a blink; the bound only catches blow-ups
    assert out == "\u20395000\u203a\u20399999\u203a"
    assert mask_text("1" * 100_000, V).endswith("\u20399999\u203a")
    start = time.perf_counter()
    mask_text("ab1 " * 1000 + "x" * 50_000, V)
    assert time.perf_counter() - start < 10


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("\u24b9\u24d0", "\u20392\u203a"),  # circled letters
        ("\U0001f173", "\u20391\u203a"),
        ("\u2810\u2811", "\u20392\u203a"),
        ("Date\u0301", "Date\u20391\u203a"),  # a trailing combining mark
        ("\u05d0\u05f3 - \u05be", "\u20391\u203a\u05f3 - \u05be"),  # geresh, maqaf kept
        ("\u00b2", "9"),
        ("1\u00b2", "99"),
    ],
)
def test_raw_characters_are_allow_listed(text: str, expected: str) -> None:
    assert mask_text(text, V) == expected


def test_number_like_words_keep_no_other_characters() -> None:
    assert mask_text("1_000", frozenset()) == "9_999"
    assert mask_text("Ⅻ1", frozenset()) == "A9"
    assert mask_text("½1", frozenset()) == "A9"


def test_invalid_dates_are_numbers() -> None:
    assert mask_text("2024-02-30T10:00:00", V) == "9999-99-99T99:99:99"
    assert mask_text("2024/13/1", V) == "9999/99/9"


def test_numeric_marks_next_to_digits_are_not_kept() -> None:
    # A Roman numeral sign is a word character but neither a letter nor a digit.
    assert mask_text("\u216b1", V) == "A9"
    assert mask_text("1\u216b_2", V) == "9A_9"
