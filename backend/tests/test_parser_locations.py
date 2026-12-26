"""Where a parser failed (`ParseError.location`), by how much a balance check missed
(`ParseError.gap`) and what each parser knows (`VOCABULARY`): Phase 11b, PR C. Synthetic files
only. A location is proven by feeding it to the matching `tik.diagnostics` reader and finding the
failing row, line or element there."""

from __future__ import annotations

import csv
import dataclasses
import io
import re
from decimal import Decimal as D
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from tik.db.enums import TransactionType
from tik.db.seed import SEED_MAPPINGS
from tik.diagnostics import (
    GridLocation,
    PdfLocation,
    XmlLocation,
    gap_band,
    mask_text,
    read_grid,
    read_pdf,
    read_xml,
    vocabulary,
)
from tik.importers import ibkr
from tik.importers.base import Gap, ParseError, ReportFile, located
from tik.importers.clal import MOVEMENTS, ClalQuarterly, ClalYearly, logical
from tik.importers.excellence import ExcellenceHoldings, ExcellenceTransactions
from tik.importers.ibkr import IbkrFlex
from tik.importers.kraken import KrakenLedgers
from tik.importers.manual import ManualHistory
from tik.importers.otsar import OtsarHoldings, OtsarTransactions
from tik.importers.phoenix import PhoenixCurrent, PhoenixQuarterly, PhoenixYearly
from tik.importers.spark import SparkHoldings, SparkTransactions
from tik.importers.vocabulary import PARSER_VOCABULARIES, known_vocabulary
from tik.text import normalize_text

from .synthetic import make_synthetic as ms

# --- ParseError and `located` ------------------------------------------------------------------

WHERE = GridLocation(3, "S")


def test_parse_error_keeps_its_message_and_has_no_location_or_gap_by_default() -> None:
    e = ParseError("row 4: no action")
    assert (str(e), e.args) == ("row 4: no action", ("row 4: no action",))
    assert (e.location, e.gap) == (None, None)
    assert isinstance(e, ValueError)


def test_parse_error_with_a_gap_still_prints_its_message_only() -> None:
    e = ParseError("off", gap=Gap(D("1.5"), "ILS"))
    assert (str(e), e.gap) == ("off", Gap(D("1.5"), "ILS"))


def test_located_sets_the_location_and_reraises_the_same_error() -> None:
    with pytest.raises(ParseError, match="boom") as caught, located(WHERE):
        raise ParseError("boom")
    assert caught.value.location == WHERE
    assert str(caught.value) == "boom"


def test_the_innermost_location_wins() -> None:
    inner = GridLocation(7, "S")
    with pytest.raises(ParseError) as caught, located(WHERE), located(inner):
        raise ParseError("boom")
    assert caught.value.location == inner


def test_an_outer_block_fills_a_location_left_empty() -> None:
    with pytest.raises(ParseError) as caught, located(WHERE), located(None):
        raise ParseError("boom")
    assert caught.value.location == WHERE


def test_other_exceptions_pass_untouched() -> None:
    with pytest.raises(KeyError) as caught, located(WHERE):
        raise KeyError("k")
    assert not hasattr(caught.value, "location")


def test_a_location_function_is_called_only_when_an_error_escapes() -> None:
    calls: list[int] = []

    def where() -> GridLocation:
        calls.append(1)
        return WHERE

    with located(where):
        pass
    assert calls == []
    with pytest.raises(ParseError) as caught, located(where):
        raise ParseError("boom")
    assert (calls, caught.value.location) == ([1], WHERE)


def test_a_location_function_that_fails_never_hides_the_parse_error() -> None:
    def broken() -> GridLocation:
        raise RuntimeError("no")

    with pytest.raises(ParseError, match="boom") as caught, located(broken):
        raise ParseError("boom")
    assert caught.value.location is None


# --- vocabularies ------------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(PARSER_VOCABULARIES))
def test_vocabulary_is_labels_in_the_form_masking_compares(name: str) -> None:
    vocab = PARSER_VOCABULARIES[name]
    assert vocab
    for word in vocab:
        assert word
        assert word == normalize_text(word)
        assert not any(c.isdigit() for c in word)
        assert vocabulary([word]) == {word}  # splits exactly as mask_text does


def test_a_header_in_a_file_matches_its_parsers_vocabulary() -> None:
    excellence = PARSER_VOCABULARIES["excellence"]
    assert mask_text("שם נייר", excellence) == "שם נייר"
    assert mask_text("סכום מס בחו״ל", excellence) == 'סכום מס בחו"ל'  # a typographic quote
    assert mask_text("Dana Levi", excellence) == "\u20399\u203a"
    assert mask_text("tradePrice", PARSER_VOCABULARIES["ibkr"]) == "tradePrice"
    assert mask_text("txid", PARSER_VOCABULARIES["kraken"]) == "txid"
    assert mask_text("conversion_in", PARSER_VOCABULARIES["manual"]) == "conversion_in"
    assert mask_text("Sheet 1", PARSER_VOCABULARIES["spark"]) == "Sheet 9"


def test_clal_knows_a_label_in_both_orders() -> None:
    vocab = PARSER_VOCABULARIES["clal"]
    assert mask_text(MOVEMENTS, vocab) == MOVEMENTS
    assert mask_text(logical(MOVEMENTS), vocab) == logical(MOVEMENTS)


def test_ibkr_vocabulary_names_every_attribute_the_parser_reads() -> None:
    source = Path(ibkr.__file__).read_text(encoding="utf-8")
    read = set(re.findall(r"\.get\(\s*\"(\w+)\"", source))
    read |= set(re.findall(r"_dec\(\w+,\s*\"(\w+)\"", source))
    read |= set(re.findall(r"_date\(.*?,\s*\"(\w+)\"\)", source))
    assert {"tradePrice", "levelOfDetail", "dateOpened", "endingCash", "reportDate"} <= read
    assert {normalize_text(a) for a in read} <= ibkr.VOCABULARY


def test_the_combined_vocabulary_holds_the_parsers_and_the_seed_actions_only() -> None:
    seed = vocabulary(m.raw_action for m in SEED_MAPPINGS)
    assert seed
    assert known_vocabulary() == frozenset().union(seed, *PARSER_VOCABULARIES.values())
    assert not any(c.isdigit() for word in known_vocabulary() for c in word)


# --- grid locations ----------------------------------------------------------------------------


def f(name: str, data: bytes | str) -> ReportFile:
    return ReportFile(name, data.encode() if isinstance(data, str) else data)


def raised(parser: object, file: ReportFile) -> ParseError:
    with pytest.raises(ParseError) as caught:
        parser.parse(file)  # type: ignore[attr-defined]
    return caught.value


def masked(cells: list[object], vocab: frozenset[str]) -> list[str]:
    return [
        "" if c is None else mask_text(format(c, "f") if isinstance(c, D) else str(c), vocab)
        for c in cells
    ]


def shown_row(file: ReportFile, loc: GridLocation, vocab: frozenset[str]) -> list[str]:
    """The cells `read_grid` shows as the failing row for `loc` (exactly one must be)."""
    excerpt = read_grid(file.data, file.name, vocab, loc)
    rows = [r for m in excerpt.members for s in m.sheets for r in s.window if r.failing]
    assert len(rows) == 1, "read_grid must find the failing row"
    assert rows[0].row == loc.row
    return rows[0].cells


def assert_points_at(
    file: ReportFile, loc: object, rows: list[list[object]], vocab: frozenset[str]
) -> None:
    """`loc` makes `read_grid` show the masked `rows[loc.row]`: the row the parser failed on."""
    assert isinstance(loc, GridLocation)
    assert shown_row(file, loc, vocab) == masked(rows[loc.row][:40], vocab)


def sheet_rows(file: ReportFile, name: str) -> list[list[object]]:
    return next(s for s in file.sheets if s.name == name).rows  # type: ignore[return-value]


def otsar_tx(**changes: object) -> ReportFile:
    txs = [dataclasses.replace(ms.OTSAR_TXS[0], **changes)]  # type: ignore[arg-type]
    return f("o.xls", ms.otsar_transactions_xls(txs))


def test_otsar_xls_row_is_the_raw_index_and_round_trips_through_read_grid() -> None:
    file = otsar_tx(not_executed="חסר כיסוי")
    e = raised(OtsarTransactions(), file)
    assert isinstance(e.location, GridLocation)
    assert (e.location.sheet, e.location.member, e.location.column) == ("Activities", None, None)
    rows = sheet_rows(file, "Activities")
    assert "חסר כיסוי" in rows[e.location.row]  # the row the parser objected to
    assert_points_at(file, e.location, rows, PARSER_VOCABULARIES["otsar"])


def test_otsar_a_broken_identity_carries_the_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ms.OtsarTx, "net", property(lambda self: self.gross + D(1)))
    file = f("o.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS[:1]))
    e = raised(OtsarTransactions(), file)
    # Computed (gross -1,500 and the commission -5) less reported (the net, a shekel above gross).
    assert e.gap == Gap(D(-6), "ILS")
    assert_points_at(file, e.location, sheet_rows(file, "Activities"), PARSER_VOCABULARIES["otsar"])


def test_otsar_holdings_row_location() -> None:
    rows = [("קבוצה לא מוכרת", "", "שורה", D(1), D(1), D(1)), *ms.OTSAR_HOLDINGS]
    file = f("h.xlsx", ms.otsar_holdings_xlsx(rows))
    e = raised(OtsarHoldings(), file)
    assert isinstance(e.location, GridLocation)
    assert e.location.sheet == "Portfolio"
    all_rows = sheet_rows(file, "Portfolio")
    assert "קבוצה לא מוכרת" in all_rows[e.location.row]
    assert_points_at(file, e.location, all_rows, PARSER_VOCABULARIES["otsar"])


def test_otsar_finalize_check_is_located_too() -> None:
    result = OtsarTransactions().parse(f("o.xls", ms.otsar_transactions_xls(ms.OTSAR_TXS)))
    trade = next(t for t in result.transactions if t.security is not None and t.quantity)
    trade.type = TransactionType.BUY
    trade.price = (trade.price or D(1)) * 2
    with pytest.raises(ParseError, match="price unit") as caught:
        OtsarTransactions().finalize(result)
    assert caught.value.location == GridLocation(trade.file_row_index, "Activities")
    assert caught.value.gap is not None
    assert caught.value.gap.currency == "ILS"


def test_otsar_holdings_value_mismatch_carries_its_gap() -> None:
    # Each row's value is 50 above quantity times price (the check allows 0.5%, at least 1).
    file = f("h.xlsx", ms.otsar_holdings_xlsx(value_shift=D(50)))
    e = raised(OtsarHoldings(), file)
    assert e.gap == Gap(D(-50), "ILS")
    assert_points_at(file, e.location, sheet_rows(file, "Portfolio"), PARSER_VOCABULARIES["otsar"])
    e = raised(OtsarHoldings(), f("h.xlsx", ms.otsar_holdings_xlsx(value_shift=D(-40))))
    assert e.gap == Gap(D(40), "ILS")  # the other direction flips the sign


def test_spark_holdings_value_mismatch_carries_its_gap() -> None:
    file = f("s.xlsx", ms.spark_holdings_xlsx(value_shift=D(100)))
    e = raised(SparkHoldings(), file)
    assert e.gap == Gap(D(-100), "ILS")  # computed less reported
    assert_points_at(file, e.location, sheet_rows(file, "Sheet 1"), PARSER_VOCABULARIES["spark"])
    e = raised(SparkHoldings(), f("s.xlsx", ms.spark_holdings_xlsx(value_shift=D("-45.5"))))
    assert e.gap == Gap(D("45.5"), "ILS")


def test_excellence_holdings_row_without_a_security_number_is_located(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [("", *ms.EXC_HOLDINGS[0][1:]), *ms.EXC_HOLDINGS[1:]]
    monkeypatch.setattr(ms, "EXC_HOLDINGS", rows)
    file = f("e.xlsx", ms.excellence_holdings_xlsx())
    e = raised(ExcellenceHoldings(), file)
    assert "no security number" in str(e)
    assert e.gap is None
    assert_points_at(
        file, e.location, sheet_rows(file, "יתרות מקוונות"), PARSER_VOCABULARIES["excellence"]
    )


def exc_tx(**changes: object) -> ReportFile:
    txs = [dataclasses.replace(ms.EXC_TXS[1], **changes)]  # type: ignore[arg-type]
    return f("e.xlsx", ms.excellence_transactions_xlsx(txs))


def test_excellence_row_location_and_gap() -> None:
    file = exc_tx(total=D("15.00"))
    e = raised(ExcellenceTransactions(), file)
    assert isinstance(e.location, GridLocation)
    assert e.location.sheet == "תנועות היסטוריות"
    assert e.gap is not None
    assert (e.gap.currency, e.gap.amount != 0) == ("ILS", True)
    assert_points_at(
        file, e.location, sheet_rows(file, "תנועות היסטוריות"), PARSER_VOCABULARIES["excellence"]
    )


def test_excellence_finalize_is_located_by_the_rows_index() -> None:
    parser = ExcellenceTransactions()
    result = parser.parse(f("e.xlsx", ms.excellence_transactions_xlsx()))
    result.transactions[0].type = TransactionType.SECURITY_TRANSFER_IN  # no amount rule
    with pytest.raises(ParseError, match="no amount rule") as caught:
        parser.finalize(result)
    row = result.transactions[0].file_row_index
    assert caught.value.location == GridLocation(row, "תנועות היסטוריות")


def test_spark_amount_mismatch_is_located_with_its_gap() -> None:
    bad = [dataclasses.replace(ms.SPARK_TXS[1], amount=D("-37.05"))]
    file = f("s.xlsx", ms.spark_transactions_xlsx(bad))
    e = raised(SparkTransactions(), file)
    assert isinstance(e.location, GridLocation)
    assert e.location.sheet == "Sheet 1"
    assert e.gap is not None
    assert e.gap.currency == "ILS"
    assert_points_at(file, e.location, sheet_rows(file, "Sheet 1"), PARSER_VOCABULARIES["spark"])


def test_a_failure_about_the_whole_file_has_no_location() -> None:
    e = raised(SparkTransactions(), f("x.xlsx", ms.spark_holdings_xlsx()))
    assert e.location is None


def kraken_rows(**changes: str) -> list[tuple[str, ...]]:
    keys = ["txid", "ref", "time", "type", "sub", "asset", "wallet", "amount", "fee", "bal"]
    base = dict(zip(keys, ms.KRAKEN_ROWS[0], strict=True))
    base.update(changes)
    return [tuple(base[k] for k in keys)]


def test_kraken_zip_member_and_row_round_trip() -> None:
    file = f("k.zip", ms.kraken_zip(kraken_rows(amount="abc")))
    e = raised(KrakenLedgers(), file)
    assert e.location == GridLocation(1, member=ms.KRAKEN_MEMBER)  # the header is row 0
    assert file.csv_members[0][0] == ms.KRAKEN_MEMBER  # named as csv_members names it
    cells = shown_row(file, e.location, PARSER_VOCABULARIES["kraken"])  # type: ignore[arg-type]
    assert len(cells) == 16
    assert "abc" not in cells  # not vocabulary: masked


def test_kraken_raw_index_counts_blank_lines() -> None:
    head, *body = ms.kraken_csv(kraken_rows(time="yesterday")).splitlines()
    text = "\n".join([head, "", *body]) + "\n"  # a blank line after the header
    file = f("k.csv", text)
    e = raised(KrakenLedgers(), file)
    assert e.location == GridLocation(2)  # header 0, the blank line 1, the bad row 2
    raw = list(csv.reader(io.StringIO(text)))
    assert raw[2][2] == "yesterday"
    vocab = PARSER_VOCABULARIES["kraken"]
    assert shown_row(file, e.location, vocab) == masked(raw[2], vocab)  # type: ignore[arg-type]


def test_kraken_group_error_is_located_at_the_groups_first_row() -> None:
    e = raised(KrakenLedgers(), f("k.zip", ms.kraken_zip(kraken_rows(type="spend", ref="R1"))))
    assert e.location == GridLocation(1, member=ms.KRAKEN_MEMBER)


MANUAL_COLUMNS = "date,action,security,name,quantity,price,currency,amount,fee,tax,note"
MANUAL_HEAD = (
    f"tik manual history,1\ninstitution,otsar\ncovers,01/12/2021,31/12/2023\n\n{MANUAL_COLUMNS}\n"
)


def test_manual_row_location_round_trip() -> None:
    text = MANUAL_HEAD + "15/12/2021,deposit,,,,,ILS,100,,,\n16/12/2021,bogus,,,,,ILS,100,,,\n"
    file = f("m.csv", text)
    e = raised(ManualHistory(), file)
    assert e.location == GridLocation(6)  # title 0, meta 1-2, blank 3, header 4, rows 5 and 6
    raw = list(csv.reader(io.StringIO(text)))
    assert raw[6][1] == "bogus"
    vocab = PARSER_VOCABULARIES["manual"]
    assert shown_row(file, e.location, vocab) == masked(raw[6], vocab)  # type: ignore[arg-type]


def test_manual_header_block_errors_point_at_their_row() -> None:
    text = MANUAL_HEAD.replace("institution,otsar", "institution,nowhere")
    text += "15/12/2021,deposit,,,,,ILS,100,,,\n"
    assert raised(ManualHistory(), f("m.csv", text)).location == GridLocation(1)
    text = MANUAL_HEAD.replace("covers,01/12/2021,31/12/2023", "covers,01/12/2021,31/12/2021")
    text += "15/12/2022,deposit,,,,,ILS,100,,,\n"
    e = raised(ManualHistory(), f("m.csv", text))
    assert (e.location, str(e)) == (GridLocation(2), "a movement falls outside the 'covers' dates")
    text = MANUAL_HEAD.replace("date,action", "date,what")
    assert raised(ManualHistory(), f("m.csv", text)).location == GridLocation(4)


def test_manual_conversion_check_is_located_and_a_trade_gap_is_reported() -> None:
    lone = "15/12/2021,conversion_out,,,,,USD,100,,,\n"
    assert raised(ManualHistory(), f("m.csv", MANUAL_HEAD + lone)).location == GridLocation(5)
    trade = "15/12/2021,buy,2222222,an ETF,10,150,ILS,1000,,,\n"  # 10 x 150 is 1500
    e = raised(ManualHistory(), f("m.csv", MANUAL_HEAD + trade))
    assert (e.location, e.gap) == (GridLocation(5), Gap(D(500), "ILS"))


def test_a_manual_file_in_a_zip_names_its_member() -> None:
    import zipfile

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("history.csv", MANUAL_HEAD + "15/12/2021,bogus,,,,,ILS,100,,,\n")
    file = f("m.zip", out.getvalue())
    e = raised(ManualHistory(), file)
    assert e.location == GridLocation(5, member="history.csv")
    assert shown_row(file, e.location, PARSER_VOCABULARIES["manual"])  # type: ignore[arg-type]


# --- PDF locations -----------------------------------------------------------------------------

Pages = list[list[str]]


def edit_line(pages: Pages, find: str, replace: str) -> Pages:
    out = [list(page) for page in pages]
    for page in out:
        for i, line in enumerate(page):
            if find in line:
                page[i] = line.replace(find, replace)
                return out
    raise AssertionError(f"no line with {find!r}")


def global_index(file: ReportFile, loc: PdfLocation) -> int:
    return sum(file.pdf_page_counts(loc.basis)[: loc.page]) + loc.line


def assert_pdf_points_at(file: ReportFile, loc: object, vocab: frozenset[str]) -> int:
    """`loc` makes `read_pdf` show the failing line, masked; returns the line's global index."""
    assert isinstance(loc, PdfLocation)
    index = global_index(file, loc)
    excerpt = read_pdf(file.data, vocab, loc)
    (shown,) = [line for line in excerpt.lines if line.failing]
    assert shown.line == loc.line
    if loc.basis == "lines":
        assert [p.text for p in shown.pieces] == [mask_text(file.pdf_lines[index], vocab)]
    else:
        assert sorted(p.text for p in shown.pieces) == sorted(
            mask_text(cell, vocab) for cell in file.pdf_cells[index]
        )
    return index


def test_page_counts_add_up_to_the_flattened_lists() -> None:
    for pages in (ms.phoenix_yearly_pages(), ms.clal_yearly_pages(), ms.phoenix_quarterly_pages()):
        file = ReportFile("x.pdf", ms._pdf(pages))
        assert sum(file.pdf_page_counts("lines")) == len(file.pdf_lines)
        assert sum(file.pdf_page_counts("cells")) == len(file.pdf_cells)
        for basis, flat in (("lines", file.pdf_lines), ("cells", file.pdf_cells)):
            for index in range(len(flat)):
                loc = file.pdf_location(basis, index)  # type: ignore[arg-type]
                assert loc is not None
                assert global_index(file, loc) == index
            assert file.pdf_location(basis, len(flat)) is None  # type: ignore[arg-type]
    assert ReportFile("x.pdf", b"not a pdf").pdf_page_counts("lines") == []


def test_phoenix_yearly_line_and_gap() -> None:
    pages = edit_line(
        ms.phoenix_yearly_pages(),
        "3,000.004,000.005,000.0012,000.00",
        "3,000.004,000.005,000.0012,000.01",
    )
    file = ReportFile("y.pdf", ms._pdf(pages))
    e = raised(PhoenixYearly(), file)
    assert isinstance(e.location, PdfLocation)
    assert e.location.basis == "lines"
    assert e.gap == Gap(D("-0.01"), "ILS")  # the parts less the printed total
    index = assert_pdf_points_at(file, e.location, PARSER_VOCABULARIES["phoenix"])
    assert "12,000.01" in file.pdf_lines[index]


def test_phoenix_yearly_deposit_row_line() -> None:
    pages = edit_line(ms.phoenix_yearly_pages(), "10/03/2024", "10/03/2025")
    file = ReportFile("y.pdf", ms._pdf(pages))
    e = raised(PhoenixYearly(), file)
    assert isinstance(e.location, PdfLocation)
    index = assert_pdf_points_at(file, e.location, PARSER_VOCABULARIES["phoenix"])
    assert file.pdf_lines[index].startswith("10/03/2025")


def test_phoenix_quarterly_deposit_row_is_located_in_cells() -> None:
    pages = edit_line(ms.phoenix_quarterly_pages(), "\t417\t1,042", "\t417\t1,043")
    file = ReportFile("q.pdf", ms._pdf(pages))
    e = raised(PhoenixQuarterly(), file)
    assert isinstance(e.location, PdfLocation)
    assert e.location.basis == "cells"
    assert e.gap is not None
    assert (e.gap.currency, abs(e.gap.amount)) == ("ILS", D(1))
    index = assert_pdf_points_at(file, e.location, PARSER_VOCABULARIES["phoenix"])
    assert "1,043" in file.pdf_cells[index]


def test_phoenix_current_deposits_total_gap_has_no_line_of_its_own() -> None:
    pages = edit_line(
        ms.phoenix_current_pages(), "כספים שהופקדו לקרן₪24,996", "כספים שהופקדו לקרן₪24,997"
    )
    e = raised(PhoenixCurrent(), ReportFile("c.pdf", ms._pdf(pages)))
    assert e.gap == Gap(D("-1"), "ILS")  # the table adds up to 24,996; the total says 24,997
    assert e.location is None


def test_phoenix_current_deposit_token_is_located_on_its_own_line() -> None:
    pages = edit_line(ms.phoenix_current_pages(), "10.03.2025", "31.02.2025")
    file = ReportFile("c.pdf", ms._pdf(pages))
    e = raised(PhoenixCurrent(), file)
    assert isinstance(e.location, PdfLocation)
    index = assert_pdf_points_at(file, e.location, PARSER_VOCABULARIES["phoenix"])
    assert file.pdf_lines[index].startswith("31.02.2025")


def test_a_line_on_a_later_page_is_numbered_within_its_page() -> None:
    pages = ms.phoenix_current_pages()
    file = ReportFile("c.pdf", ms._pdf(pages))
    first_page = len(pages[0])
    assert file.pdf_location("lines", first_page) == PdfLocation(1, 0, "lines")
    assert file.pdf_lines[first_page] == pages[1][0]


def test_phoenix_balance_gap() -> None:
    e = raised(PhoenixCurrent(), ReportFile("c.pdf", ms.phoenix_current_pdf(rounding=D(9))))
    assert e.gap is not None
    assert (e.gap.currency, abs(e.gap.amount)) == ("ILS", D(9))


def test_clal_yearly_deposit_row_round_trip_in_visual_order() -> None:
    pages = ms.clal_yearly_pages()
    row = next(i for i, line in enumerate(pages[0]) if line.startswith("3,125.00 1,250.00"))
    pages[0][row] = pages[0][row].replace("3,125.00", "3,126.00", 1)
    file = ReportFile("y.pdf", ms._pdf(pages))
    e = raised(ClalYearly(), file)
    assert isinstance(e.location, PdfLocation)
    assert e.gap is not None
    assert (e.gap.currency, abs(e.gap.amount)) == ("ILS", D("1.00"))
    index = assert_pdf_points_at(file, e.location, PARSER_VOCABULARIES["clal"])
    assert file.pdf_lines[index].startswith("3,126.00 1,250.00")


def test_clal_quarterly_deposit_row_is_located_in_cells() -> None:
    pages = ms.clal_quarterly_pages()
    pages[0] = [line.replace("3,125 1,250 975 900", "3,125 1,252 975 900") for line in pages[0]]
    file = ReportFile("q.pdf", ms._pdf(pages))
    e = raised(ClalQuarterly(), file)
    assert isinstance(e.location, PdfLocation)
    assert e.location.basis == "cells"
    assert e.gap is not None
    assert (e.gap.currency, abs(e.gap.amount)) == ("ILS", D(2))
    index = assert_pdf_points_at(file, e.location, PARSER_VOCABULARIES["clal"])
    assert any("1,252" in cell for cell in file.pdf_cells[index])


def test_clal_balance_gap() -> None:
    pages = ms.clal_quarterly_pages()
    pages[0] = [line.replace("23,366", "23,396") for line in pages[0]]
    e = raised(ClalQuarterly(), ReportFile("q.pdf", ms._pdf(pages)))
    assert e.gap is not None
    # The file's own figures already miss by a shekel of rounding; the edit adds 30.
    assert e.gap == Gap(D(-31), "ILS")


# --- XML locations -----------------------------------------------------------------------------


def edit(rows: list[dict[str, str]], index: int, **changes: str) -> list[dict[str, str]]:
    out = [dict(r) for r in rows]
    out[index].update(changes)
    return out


def element_at(data: bytes, loc: XmlLocation) -> ET.Element:
    node = ET.fromstring(data)
    for i in loc.path:
        node = node[i]
    return node


def assert_xml_points_at(data: bytes, loc: object, vocab: frozenset[str]) -> ET.Element:
    """`loc` makes `read_xml` show the failing element (as its masked tag and attributes)."""
    assert isinstance(loc, XmlLocation)
    element = element_at(data, loc)
    excerpt = read_xml(data, vocab, loc)
    (shown,) = [n for n in excerpt.nodes if n.failing]
    assert shown.tag == mask_text(element.tag, vocab)
    assert shown.index == loc.path[-1]
    known = {k for k in element.attrib if mask_text(k, vocab) == k}  # the masks may coincide
    assert known <= set(shown.attributes)
    assert len(shown.attributes) == len(element.attrib)
    return element


def test_ibkr_trade_location_round_trips_through_read_xml_and_carries_the_gap() -> None:
    trades = edit(ms.IBKR_TRADES, 1, tradePrice="120")
    data = ms.ibkr_flex_xml(trades=trades)
    e = raised(IbkrFlex(), ReportFile("flex.xml", data))
    element = assert_xml_points_at(data, e.location, PARSER_VOCABULARIES["ibkr"])
    assert (element.tag, element.get("tradePrice")) == ("Trade", "120")
    row = trades[1]
    expected = -D(row["quantity"]) * D("120") - D(row["proceeds"])
    assert e.gap == Gap(expected, row["currency"])


def test_ibkr_net_cash_gap() -> None:
    trades = edit(ms.IBKR_TRADES, 1, netCash="-2205")
    e = raised(IbkrFlex(), ReportFile("flex.xml", ms.ibkr_flex_xml(trades=trades)))
    row = trades[1]
    assert e.gap == Gap(D(row["proceeds"]) + D(row["ibCommission"]) - D("-2205"), row["currency"])


def test_ibkr_cash_report_gap_and_location() -> None:
    report = edit(ms.IBKR_CASH_REPORT, 1, endingCash="1005")
    data = ms.ibkr_flex_xml(cash_report=report)
    e = raised(IbkrFlex(), ReportFile("flex.xml", data))
    element = assert_xml_points_at(data, e.location, PARSER_VOCABULARIES["ibkr"])
    assert (element.tag, element.get("endingCash")) == ("CashReportCurrency", "1005")
    assert e.gap is not None
    assert (e.gap.currency, e.gap.amount) == ("ILS", D("-5"))  # rows add up to 1,000


def test_ibkr_cash_report_row_without_a_currency_has_no_currency_in_its_gap() -> None:
    report = edit(ms.IBKR_CASH_REPORT, 1, currency="", endingCash="1005")
    e = raised(IbkrFlex(), ReportFile("flex.xml", ms.ibkr_flex_xml(cash_report=report)))
    assert e.gap is not None
    assert e.gap.currency == "unknown"  # never "": gap_band reads it as an unknown currency
    assert gap_band(e.gap.amount, e.gap.currency)["currency"] == "unknown"


@pytest.mark.parametrize(
    ("data", "tag", "attribute"),
    [
        (
            ms.ibkr_flex_xml(cash=edit(ms.IBKR_CASH, 0, reportDate="20250701")),
            "CashTransaction",
            "reportDate",
        ),
        (
            ms.ibkr_flex_xml(positions=edit(ms.IBKR_POSITIONS, 0, side="Short")),
            "OpenPosition",
            "side",
        ),
        (
            ms.ibkr_flex_xml(trades=edit(ms.IBKR_TRADES, 1, isin="")),
            "Trade",
            "isin",
        ),
    ],
)
def test_ibkr_row_errors_point_at_the_row(data: bytes, tag: str, attribute: str) -> None:
    e = raised(IbkrFlex(), ReportFile("flex.xml", data))
    element = assert_xml_points_at(data, e.location, PARSER_VOCABULARIES["ibkr"])
    assert element.tag == tag
    assert attribute in element.attrib


def test_ibkr_statement_level_errors_point_at_the_statement() -> None:
    data = ms.ibkr_flex_xml().replace(b'dateOpened="20250602"', b'dateOpened="2025"')
    e = raised(IbkrFlex(), ReportFile("flex.xml", data))
    element = assert_xml_points_at(data, e.location, PARSER_VOCABULARIES["ibkr"])
    assert element.tag == "AccountInformation"


def test_ibkr_file_level_errors_have_no_location() -> None:
    assert raised(IbkrFlex(), ReportFile("flex.xml", b"<FlexQueryResponse")).location is None


# --- the combined list -------------------------------------------------------------------------


def test_every_parser_module_declares_a_vocabulary() -> None:
    assert set(PARSER_VOCABULARIES) == {
        "clal", "clal_policy", "excellence", "ibkr", "kraken", "manual", "otsar", "phoenix",
        "phoenix_policy", "spark", "catalog", "fund_catalog", "maya", "pension_tracks",
        "otsar_mortgage", "otsar_mortgage_notice", "added_mortgage", "added",
        "tase_history",
    }  # fmt: skip
