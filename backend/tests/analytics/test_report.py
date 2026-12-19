"""`tik report` on synthetic imports."""

from __future__ import annotations

import dataclasses
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from tik.analytics.flows import View
from tik.analytics.market import Market
from tik.analytics.report import (
    allocation_lines,
    checked_accounts,
    costs_lines,
    format_report,
    portfolio_report,
    returns_by_security,
    returns_by_year,
)
from tik.cli import main
from tik.db.enums import AccountKind, FxSource, Institution, ReportCadence, TransactionType
from tik.db.models import Account, FundMetadata, FxRate, Portfolio
from tik.ingest.staging import ImportService
from tik.marketdata import fund_catalog
from tik.marketdata.fund_catalog import FundEntry

from ..synthetic import make_synthetic as ms
from .helpers import JUNE_30, PRICES, REMAP, YEAR, Book, add_cpi, load


def test_report_lines_total_and_problems(
    session: Session, svc: ImportService, otsar: Account
) -> None:
    add_cpi(session)
    spark = load(svc, "s.xlsx", ms.spark_transactions_xlsx(), kind=AccountKind.HISHTALMUT,
                 period=YEAR, mappings=REMAP)  # fmt: skip
    load(svc, "sh.xlsx", ms.spark_holdings_xlsx(), account_id=spark.id, as_of=JUNE_30)
    load(svc, "early.xlsx", ms.spark_holdings_xlsx(share=D(80)), account_id=spark.id,
         as_of=date(2025, 1, 3))  # fmt: skip
    portfolio = session.get(Portfolio, otsar.portfolio_id)
    assert portfolio is not None
    report = portfolio_report(
        session, Market(session, portfolio.id), portfolio, JUNE_30, "ILS", View.NET
    )
    line, other = report.lines
    assert (line.name, line.since, line.value) == ("o.xls", date(2025, 1, 1), D(4620))
    assert line.nominal.rate is not None and not line.nominal.annualized
    assert line.real is not None and line.real.rate is not None and report.no_real == []
    assert report.total is not None and report.total.name.startswith(
        "Total, a report that doesn't fit left out"
    )
    # Spark counts as it did before the report of 03/01 (which its transactions don't reproduce).
    assert report.total.value == D(4620) + other.value
    assert other.outdated is not None and other.outdated.without_report
    assert report.problems == [] and report.left_out == []
    text = format_report(report)
    assert text[0] == "As of 30/06/2025, in ILS, net view"
    assert text[1].startswith("o.xls: since 01/01/2025, value 4,620.00, XIRR ")
    assert "d, cumulative)" in text[1]
    first = next(i for i, t in enumerate(text) if t.startswith("approximate values used: "))
    assert any(
        t.startswith("  note: counted without a holdings report that doesn't fit its other data: ")
        for t in text
    )
    named = text[first + 1 :]
    assert named and all(t.startswith("  ") for t in named)
    assert all(" on " in t and "/" in t for t in named)  # what and when, e.g. "price of X on D"

    many = dataclasses.replace(
        report, approximate={f"USD rate on {d:02d}/01/2025" for d in range(1, 13)}
    )
    tail = format_report(many)
    assert tail[-1] == "  ... and 2 more"


def test_report_without_cpi_and_the_command(
    session: Session, otsar: Account, capsys: pytest.CaptureFixture[str]
) -> None:
    portfolio = session.get(Portfolio, otsar.portfolio_id)
    assert portfolio is not None
    report = portfolio_report(
        session, Market(session, portfolio.id), portfolio, JUNE_30, "ILS", View.GROSS_OF_FEES
    )
    assert report.total is not None and report.total.name == "Total"
    assert report.total.real is None and "real n/a" in format_report(report)[1]
    assert [n.code for n in report.no_real] == ["no_cpi"]  # once, for the account and the total
    assert "no real return: the consumer price index for the period is not stored" in format_report(
        report
    )
    session.commit()
    assert main(["report", "--portfolio", "Portfolio", "--end", "30/06/2025"]) == 0
    assert "o.xls: since 01/01/2025, value 4,620.00" in capsys.readouterr().out
    assert main(["report", "--portfolio", "Nobody"]) == 1
    assert main(["report", "--portfolio", "Portfolio", "--end", "31/02/2025"]) == 1
    assert (
        main(["report", "--portfolio", "Portfolio", "--end", "30/06/2025", "--currency", "USD"])
        == 1
    )
    assert "there is no USD exchange rate at all" in capsys.readouterr().out
    for day in (date(2025, 1, 1), date(2025, 1, 5), date(2025, 1, 10), date(2025, 2, 3),
                date(2025, 3, 31), date(2025, 4, 15), JUNE_30):  # fmt: skip
        session.add(FxRate(currency="USD", date=day, source=FxSource.BOI, rate_to_ils=D(4)))
    add_cpi(session)
    session.commit()
    usd = portfolio_report(
        session, Market(session, portfolio.id), portfolio, JUNE_30, "USD", View.NET
    )
    assert usd.total is not None and usd.total.real is None and usd.total.value == D(1155)
    assert "real n/a (shekels only)" in format_report(usd)[1] and usd.no_real == []


def test_report_labels_assumptions_and_late_starts(
    session: Session, otsar: Account, capsys: pytest.CaptureFixture[str]
) -> None:
    from .test_flows import bare_account

    bare_account(session, otsar.portfolio_id, "Other")  # no holdings report: positions assumed
    portfolio = session.get(Portfolio, otsar.portfolio_id)
    assert portfolio is not None
    report = portfolio_report(
        session, Market(session, portfolio.id), portfolio, JUNE_30, "ILS", View.NET
    )
    assert report.total is not None and report.total.name == "Total, with assumed values"
    text = format_report(report)
    assert "  warning: no holdings report: opening positions assumed to be zero" in text
    early = portfolio_report(
        session, Market(session, portfolio.id), portfolio, date(2024, 12, 31), "ILS", View.NET
    )
    assert early.lines == [] and early.total is None
    assert early.problems == [
        "o.xls: starts after the end date",
        "Other: starts after the end date",
    ]


def test_report_sections(session: Session, capsys: pytest.CaptureFixture[str]) -> None:
    b = Book(session)
    x = b.security("1100001", PRICES)
    b.add(b.account, x, date(2024, 6, 10), TransactionType.BUY, "10", "-1006", "6")
    b.add(b.account, x, date(2025, 3, 1), TransactionType.BUY, "10", "-1300")
    other = b.add_account("Other")
    b.add(other, x, date(2025, 3, 1), TransactionType.BUY, "1", "-130")
    session.commit()
    end = ["--portfolio", "Portfolio", "--end", "30/06/2025"]
    assert main(["report", *end, "--by", "year", "--costs", "--allocation"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert "Bank 2024 10/06/2024-31/12/2024 (partial): MWR " in "\n".join(out)
    assert any(x.startswith("Bank 2025 01/01/2025-30/06/2025 (partial): MWR -") for x in out)
    assert any(x.startswith("Total 2025 01/01/2025-30/06/2025 (partial)") for x in out)
    # The fund has no fee figure yet: its fees are unknown, not 0, so every total is a minimum.
    assert ("Bank 2024: total at least 6.00 = trading 6.00 + account fees 0.00 + crypto 0.00 + "
            "fund fees unknown (held, but none of it could be counted); at least 1.00% of the "
            "average value; no fee figure for S1100001") in out  # fmt: skip
    assert any(x.startswith("All accounts 2025: total at least 0.00 = ") for x in out)
    assert "Allocation on 30/06/2025, total 2,457.00 ILS" in out  # 21 x 117
    assert "  Bank: 2,340.00 (95.2%)" in out and "  ILS: 2,457.00 (100.0%)" in out
    assert "  S1100001: 2,457.00 (100.0%)" in out
    # The fund has no figure yet: its stock share is unknown, never 0, and so is its fee.
    assert "Stocks: stock share unknown (no holding has a figure)" in out
    session.add(FundMetadata(security_id=x.id, equity_exposure_pct=D(80), ter_pct=D(1)))
    session.commit()
    assert main(["report", *end, "--by", "year", "--costs", "--allocation"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert "Stocks: 80% stocks, covering 100% of the exposure" in out
    assert "  Bank: 80% stocks, covering 100% of the exposure" in out
    # Bank held 10 units from 10/06/2024, about 1,000 at 1% a year: roughly 5.6 for the year.
    # 10 units from 10/06/2024 (about 1,000 to 1,200) at 1% a year: 5.69 in 2024, and in 2025
    # the same figures as the page: the accounts' fees add up to the scope's.
    assert ("Bank 2024: total 11.69 = trading 6.00 + account fees 0.00 + crypto 0.00 + fund fees "
            "(estimated) 5.69; 1.95% of the average value") in out  # fmt: skip
    assert any(x.startswith("Bank 2025: total 10.53 = ") for x in out)
    assert any(x.startswith("Other 2025: total 0.43 = ") for x in out)
    assert any(x.startswith("All accounts 2025: total 10.96 = ") for x in out)
    assert main(["report", *end, "--by", "security"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert any(x.startswith("S1100001 10/06/2024-30/06/2025: MWR ") for x in out)


def test_report_sections_skip_what_cant_be_valued(
    session: Session, svc: ImportService, otsar: Account, capsys: pytest.CaptureFixture[str]
) -> None:
    spark = load(svc, "s.xlsx", ms.spark_transactions_xlsx(), kind=AccountKind.HISHTALMUT,
                 period=YEAR, mappings=REMAP)  # fmt: skip
    load(svc, "sh.xlsx", ms.spark_holdings_xlsx(), account_id=spark.id, as_of=JUNE_30)
    load(svc, "early.xlsx", ms.spark_holdings_xlsx(share=D(80)), account_id=spark.id,
         as_of=date(2025, 1, 3))  # a report the transactions don't reproduce  # fmt: skip
    session.commit()
    portfolio = session.get(Portfolio, otsar.portfolio_id)
    assert portfolio is not None
    both, others = checked_accounts(session, portfolio)
    assert [d.account.id for d in both] == [otsar.id, spark.id] and others == []
    loaded = both[:1]
    market = Market(session, portfolio.id)
    # Otsar has prices only at its trades and its report: other days are estimated between them.
    assert returns_by_year(loaded, market, JUNE_30, "ILS", View.NET)[0].startswith("o.xls 2025")
    lines = returns_by_security(session, loaded, market, JUNE_30, "ILS", View.NET)
    # the title, and both securities (valued by nearby trades) with why they have no risk figures
    assert len(lines) == 5 and lines[2].startswith("  risk: none: needs at least 24 whole")
    line = costs_lines(loaded, market, JUNE_30, "ILS")[1]
    assert line.startswith("o.xls 2025: total at least 55.00 = trading 30.00 + account fees 25.00 "
                           "+ crypto 0.00 + fund fees unknown ")  # fmt: skip
    assert "; at least 1.04% of the average value; no fee figure for " in line
    assert allocation_lines(session, loaded, market, JUNE_30, "ILS")[0].startswith(
        "Allocation on 30/06/2025, total 4,620.00"
    )
    estimated = allocation_lines(session, loaded, market, date(2025, 3, 20), "ILS")
    assert estimated[0] == "Allocation on 20/03/2025, total 5,180.42 ILS"  # between two prices
    assert any("(estimated between " in label for label in market.approximate)
    assert main(["report", "--portfolio", "Portfolio", "--end", "30/06/2025", "--by", "year"]) == 1


def test_report_says_when_it_includes_manual_history(
    session: Session, svc: ImportService, otsar: Account
) -> None:
    """A money market fund bought and sold in December 2024, before the official export."""
    from tik.importers.base import ReportFile

    text = "\n".join([
        "tik manual history,1", "institution,otsar",
        f"account number,{ms.OTSAR_BRANCH}-{ms.OTSAR_ACCOUNT}", "covers,01/12/2024,31/12/2024", "",
        "date,action,security,name,quantity,price,currency,amount,fee,tax,note",
        f"02/12/2024,buy,{ms.MMF[0]},,10,118,ILS,,,,",
        f"30/12/2024,sell,{ms.MMF[0]},,10,119,ILS,,,,",
    ]) + "\n"  # fmt: skip
    imp = svc.stage(ReportFile("m.csv", text.encode()))
    svc.commit(imp.id)
    portfolio = session.get(Portfolio, otsar.portfolio_id)
    assert portfolio is not None
    report = portfolio_report(
        session, Market(session, portfolio.id), portfolio, JUNE_30, "ILS", View.NET
    )
    (line,) = report.lines
    assert line.since == date(2024, 12, 1)
    assert line.notes[0] == "includes manual history (2 row(s), 02/12/2024-30/12/2024)"
    # The synthetic funds' prices are mostly estimated between reports (old#444).
    assert [getattr(n, "code", None) for n in line.notes[1:]] == ["estimated_prices_large"]
    assert report.total is not None and report.total.name.endswith("includes manual history")
    assert "  note: includes manual history (2 row(s), 02/12/2024-30/12/2024)" in format_report(
        report
    )


def test_totals_per_portfolio_group(
    session: Session, svc: ImportService, otsar: Account, capsys: pytest.CaptureFixture[str]
) -> None:
    """A second, fully manual account moved to the retirement group: a total per group, then
    the overall total; `--group` keeps one group."""
    from tik.db.enums import PortfolioGroup
    from tik.importers.base import ReportFile

    text = "\n".join([
        "tik manual history,1", "institution,otsar", "account number,999-1",
        "covers,01/02/2025,30/06/2025", "",
        "date,action,security,name,quantity,price,currency,amount,fee,tax,note",
        f"03/03/2025,buy,{ms.ETF[0]},,10,15,ILS,,,,",
    ]) + "\n"  # fmt: skip
    imp = svc.stage(ReportFile("m.csv", text.encode()))
    pension = svc.create_account(imp.id, "Old fund")
    svc.commit(imp.id)
    assert pension.group is PortfolioGroup.INVESTMENTS  # the kind's default
    pension.portfolio_group = PortfolioGroup.RETIREMENT
    session.flush()
    portfolio = session.get(Portfolio, otsar.portfolio_id)
    assert portfolio is not None
    report = portfolio_report(
        session, Market(session, portfolio.id), portfolio, JUNE_30, "ILS", View.NET
    )
    assert [line.name for line in report.lines] == ["o.xls", "Old fund"]
    names = [line.name for line in report.group_totals]
    assert names[0] == "Investments total"
    assert names[1].startswith("Retirement total, with assumed values, includes manual history")
    assert report.total is not None and report.total.value == sum(
        (line.value for line in report.group_totals), D(0)
    )
    lines = format_report(report)
    assert lines.index(next(t for t in lines if t.startswith("Investments total"))) < lines.index(
        next(t for t in lines if t.startswith("Total"))
    )
    market = Market(session, portfolio.id)
    only = portfolio_report(session, market, portfolio, JUNE_30, "ILS", View.NET,
                            PortfolioGroup.RETIREMENT)  # fmt: skip
    assert [line.name for line in only.lines] == ["Old fund"] and only.group_totals == []
    assert only.total is not None and only.total.name.startswith("Retirement total")
    session.commit()
    # Every section keeps to the group (the synthetic data lacks some per-year prices, so a
    # section may report a problem: what matters here is whose rows appear).
    for extra in ([], ["--by", "year"], ["--by", "security"], ["--costs"], ["--allocation"]):
        main(["report", "--portfolio", portfolio.name, "--end", "30/06/2025", "--group",
              "investments",
              *extra])  # fmt: skip
        out = capsys.readouterr().out
        assert "Old fund" not in out and "o.xls" in out, extra


def test_accounts_command(
    session: Session, otsar: Account, capsys: pytest.CaptureFixture[str]
) -> None:
    portfolio = session.get(Portfolio, otsar.portfolio_id)
    assert portfolio is not None
    session.commit()
    name = portfolio.name
    assert main(["accounts", "--portfolio", name]) == 0
    assert f"[{otsar.id}] o.xls (otsar, bank securities" in capsys.readouterr().out
    assert main(["accounts", "--portfolio", name, str(otsar.id), "--name", "Otsar",
                 "--group", "retirement"]) == 0  # fmt: skip
    assert capsys.readouterr().out.strip().endswith(": retirement, report monthly (detected)")
    assert main(["accounts", "--portfolio", name, str(otsar.id), "--group", "default"]) == 0
    assert capsys.readouterr().out.strip().endswith(": investments (default), report monthly "
                                                    "(detected)")  # fmt: skip
    assert main(["accounts", "--portfolio", name, str(otsar.id), "--cadence", "quarterly"]) == 0
    assert capsys.readouterr().out.strip().endswith(": investments (default), report quarterly")
    session.expire_all()
    assert otsar.report_cadence is ReportCadence.QUARTERLY
    assert main(["accounts", "--portfolio", name, str(otsar.id), "--cadence", "default"]) == 0
    assert capsys.readouterr().out.strip().endswith("report monthly (detected)")
    assert main(["accounts", "--portfolio", name, "--cadence", "monthly"]) == 1  # which account?
    assert main(["accounts", "--portfolio", name, "--auto-save", "off"]) == 1
    capsys.readouterr()
    assert main(["accounts", "--portfolio", name, str(otsar.id), "--auto-save", "off"]) == 1
    assert "doesn't fetch this account's reports" in capsys.readouterr().out
    otsar.institution = Institution.KRAKEN
    session.commit()
    assert main(["accounts", "--portfolio", name, str(otsar.id), "--auto-save", "off"]) == 0
    assert capsys.readouterr().out.strip().endswith("fetched reports confirmed by hand")
    assert main(["accounts", "--portfolio", name, str(otsar.id), "--auto-save", "on"]) == 0
    assert capsys.readouterr().out.strip().endswith("fetched reports saved automatically")
    otsar.institution = Institution.OTSAR
    session.commit()
    assert main(["accounts", "--portfolio", name]) == 0
    out = capsys.readouterr().out
    assert "Otsar (otsar" in out and "(default)" in out
    assert main(["accounts", "--portfolio", name, str(otsar.id), "--name", "   "]) == 1
    assert "can't be empty" in capsys.readouterr().out
    assert main(["accounts", "--portfolio", name, "--name", "x"]) == 1
    assert main(["accounts", "--portfolio", name, "999"]) == 1
    assert main(["accounts", "--portfolio", "Nobody"]) == 1


def test_cli_allocation_says_when_a_stock_share_is_estimated(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = Book(session)
    monkeypatch.setattr(
        fund_catalog, "lookup", lambda n: FundEntry(number=n, kind="mutual_fund", share_band="2")
    )
    monkeypatch.setattr(fund_catalog, "as_of", lambda: {"mutual_fund": date(2026, 11, 20)})
    x = b.security("1100002", PRICES)
    b.add(b.account, x, date(2025, 3, 1), TransactionType.BUY, "10", "-1300")
    lines = allocation_lines(session, b.loaded(), Market(session, b.portfolio.id), JUNE_30, "ILS")
    assert "Stocks: 20% stocks, covering 100% of the exposure" in lines
    assert any("1 holding(s) use an estimated stock share" in x for x in lines)
    assert "By asset class:" in lines
    assert any(x.startswith("  stocks: ") and x.endswith("(20.0%)") for x in lines)
