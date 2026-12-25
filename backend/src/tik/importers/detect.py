"""Pick the parser for a file: every parser scores it, the best score above the threshold wins."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from tik.importers.base import Parser, ParseResult, ReportFile, clear_income_quantities
from tik.importers.mapping import MappingRule, classify

THRESHOLD = 0.5


class UnrecognizedFormatError(ValueError):
    pass


class SpreadsheetTooLargeError(UnrecognizedFormatError):
    """A workbook with far more rows, columns or cells than a report (`workbook.MAX_*`): its own
    code in the API (`spreadsheet_too_large`), as the file may well be a real report in a sheet
    that holds a lot of empty cells."""


def all_parsers() -> list[Parser]:
    from tik.importers.added import AddedRows
    from tik.importers.added_mortgage import AddedMortgage
    from tik.importers.clal import ClalQuarterly, ClalYearly
    from tik.importers.clal_policy import ClalPolicyQuarterly, ClalPolicyYearly
    from tik.importers.excellence import (
        ExcellenceEndOfDay,
        ExcellenceHoldings,
        ExcellenceTransactions,
    )
    from tik.importers.ibkr import IbkrFlex
    from tik.importers.kraken import KrakenLedgers
    from tik.importers.manual import ManualHistory
    from tik.importers.otsar import OtsarHoldings, OtsarStatement, OtsarTransactions
    from tik.importers.otsar_mortgage import OtsarMortgageYearly
    from tik.importers.otsar_mortgage_notice import OtsarMortgageNotice
    from tik.importers.phoenix import PhoenixCurrent, PhoenixQuarterly, PhoenixYearly
    from tik.importers.phoenix_policy import PhoenixPolicyYearly
    from tik.importers.spark import SparkHoldings, SparkTransactions

    return [
        OtsarTransactions(),
        OtsarHoldings(),
        OtsarStatement(),
        ExcellenceTransactions(),
        ExcellenceHoldings(),
        ExcellenceEndOfDay(),
        SparkTransactions(),
        SparkHoldings(),
        KrakenLedgers(),
        ManualHistory(),
        AddedRows(),
        AddedMortgage(),
        PhoenixYearly(),
        PhoenixCurrent(),
        PhoenixQuarterly(),
        PhoenixPolicyYearly(),
        ClalYearly(),
        ClalQuarterly(),
        ClalPolicyYearly(),
        ClalPolicyQuarterly(),
        IbkrFlex(),
        OtsarMortgageYearly(),
        OtsarMortgageNotice(),
    ]


def detect(file: ReportFile, parsers: Sequence[Parser] | None = None) -> Parser:
    scored = sorted(
        (
            (p.detect(file), i, p)
            for i, p in enumerate(all_parsers() if parsers is None else parsers)
        ),
        key=lambda t: (-t[0], t[1]),
    )
    if not scored or scored[0][0] < THRESHOLD:
        if file.sheet_problem:
            raise SpreadsheetTooLargeError(f"{file.name}: {file.sheet_problem}")
        problem = file.pdf_problem
        why = f" ({problem})" if problem else ""
        raise UnrecognizedFormatError(f"unrecognized format: {file.name}{why}")
    return scored[0][2]


def parse_file(
    file: ReportFile, rules: Iterable[MappingRule], parsers: Sequence[Parser] | None = None
) -> ParseResult:
    """Detect, parse, classify and finalize one file."""
    parser = detect(file, parsers)
    result = parser.parse(file)
    classify(result, rules)
    parser.finalize(result)
    clear_income_quantities(result)
    return result
