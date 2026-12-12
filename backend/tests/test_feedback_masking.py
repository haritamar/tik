import pytest

from tik.feedback import clean_params, mask_element, remask_ui_text, translation_keys


def test_digits_and_words_are_reduced_to_shapes() -> None:
    assert remask_ui_text("Total 1,234.56 ILS") == "Total 9,999.99 ‹3›"
    assert remask_ui_text("IL0012345678") == "AA9999999999"
    assert remask_ui_text("שלום עולם") == "‹9›"  # a whole run, spaces included
    assert remask_ui_text("") == ""


def test_masked_forms_are_kept_and_masking_is_idempotent() -> None:
    once = remask_ui_text("on DD/MM/YYYY and YYYYMMDD, 31/12/2025")
    assert once == "‹2› DD/MM/YYYY and YYYYMMDD, DD/MM/YYYY"
    assert remask_ui_text(once) == once
    assert remask_ui_text("‹5›") == "‹5›"


def test_a_date_format_inside_a_word_is_not_kept() -> None:
    assert remask_ui_text("xDD/MM/YYYY") == "‹3›/‹2›/‹4›"


def test_app_wording_survives_and_names_do_not() -> None:
    import json

    from tik.feedback import _I18N, ui_vocabulary

    en = json.loads((_I18N / "en.json").read_text(encoding="utf-8"))
    assert remask_ui_text(en["nav"]["home"]) == "Home"
    assert remask_ui_text("Dana Levi") == "‹9›"
    assert remask_ui_text(f"{en['nav']['home']} 12 דנה") == "Home 99 ‹3›"
    assert "Home" in ui_vocabulary()


def test_unreadable_locale_files_mask_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    from tik import feedback

    feedback.ui_vocabulary.cache_clear()
    monkeypatch.setattr(feedback, "_I18N", feedback.Path("/nonexistent"))
    try:
        assert feedback.remask_ui_text("Home") == "‹4›"
    finally:
        feedback.ui_vocabulary.cache_clear()


def test_masking_is_idempotent_on_every_layout() -> None:
    for text in ["31/12/2025 10:20:30", "2025-01-31T10:20:30Z", "9:05", "x IL0012345678 (1,5)%"]:
        once = remask_ui_text(text)
        assert remask_ui_text(once) == once


def test_mask_element_drops_empty_and_non_text_values() -> None:
    assert mask_element(None) is None
    assert mask_element({"role": "", "label": None, "text": 5}) is None
    assert mask_element({"role": "row", "label": "Dana"}) == {
        "role": "row",
        "label": "‹4›",
    }


def test_params_keep_only_known_valid_values() -> None:
    assert clean_params({}) == {}
    assert clean_params({"q": ""}) == {"q_len": 0}
    assert clean_params({"to": "2024-13-01", "from": "20240101", "range": "all"}) == {
        "range": "all"
    }
    assert clean_params({"account": "12345678901"}) == {}


def test_a_length_marker_keeps_only_short_numbers() -> None:
    assert remask_ui_text("\u20395\u203a") == "\u20395\u203a"
    assert remask_ui_text("\u20391234\u203a") == "\u20391234\u203a"
    assert "541234567" not in remask_ui_text("\u20390541234567\u203a")
    assert "0541" not in remask_ui_text("\u20390541234567\u203a")


def test_combining_marks_fold_into_their_word() -> None:
    assert remask_ui_text("שָׁלוֹם") == "\u20394\u203a"
    assert remask_ui_text("café") == "\u20394\u203a"
    assert remask_ui_text("e\u0301") == "\u20391\u203a"


def test_only_layouts_masking_prints_are_protected() -> None:
    for text in ["M.D.", "D M", "MM DD", "YYYY", "DD"]:
        assert "\u2039" in remask_ui_text(text), text
    for layout in ["D/M/YY", "YYYY/M/D", "YYYY-MM-DDTHH:MM:SS.fff+HH:MM", "H:MM", "YYYYMMDD"]:
        assert remask_ui_text(layout) == layout


def test_zone_offset_datetime_is_idempotent() -> None:
    once = remask_ui_text("2024-01-31T10:20:30-0500")
    assert once == "YYYY-MM-DDTHH:MM:SS-HHMM"
    assert remask_ui_text(once) == once
    again = remask_ui_text("2024-01-31 10:20:30.123+02:00")
    assert remask_ui_text(again) == again


def test_short_app_words_are_not_vocabulary() -> None:
    from tik.feedback import ui_vocabulary

    assert all(len(w) > 2 for w in ui_vocabulary())


def test_only_real_translation_keys_survive_in_an_element() -> None:
    assert "nav.home" in translation_keys() and "nav.openQuestions" in translation_keys()
    assert mask_element({"key": "nav.home"}) == {"key": "nav.home"}
    assert mask_element({"key": "nav.homme", "role": "row"}) == {"role": "row"}
    assert mask_element({"key": "Dana Levi's key"}) is None


def test_a_path_with_a_long_digit_run_is_dropped_when_stored() -> None:
    assert mask_element({"path": "card > row 123"}) == {"path": "card > row 123"}
    assert mask_element({"path": "card > 12345"}) is None


def test_without_locale_files_no_key_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    from tik import feedback

    translation_keys.cache_clear()
    monkeypatch.setattr(feedback, "_I18N", feedback.Path("/nonexistent"))
    try:
        assert mask_element({"key": "nav.home"}) is None
    finally:
        translation_keys.cache_clear()
