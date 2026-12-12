import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../api/client";
import { HomePage } from "../pages/home/HomePage";
import { ReturnsPage } from "../pages/returns/ReturnsPage";
import {
  fakeApi,
  portfolioRoutes,
  renderWithProviders,
  requests,
  RETURNS,
  SERIES,
  SUMMARY,
} from "../testing/fakeApi";

// An account with history from before its transactions, estimated from monthly statements:
// every figure that includes it says so, and "Exact data only" starts the period where the
// data is exact.

const HISTORY = [{ account_id: 1, start: "2019-01-31", exact_from: "2026-09-01" }];
const EXACT = "Exact data only";

const ESTIMATED_SUMMARY = {
  ...SUMMARY,
  estimated_history: HISTORY,
  lines: [{ ...SUMMARY.lines[0], exact_from: "2026-09-01" }, ...SUMMARY.lines.slice(1)],
  total: {
    ...SUMMARY.total,
    exact_from: "2026-09-01",
    this_year: { ...SUMMARY.total?.this_year, exact_from: "2026-09-01" },
  },
};
// The chart starts on 2019-01-31, before the day the data is exact from.
const ESTIMATED_SERIES = {
  ...SERIES,
  estimated_history: HISTORY,
  points: [
    { day: "2019-01-31", value: "1000", contributions: "1000", gain: "0" },
    ...SERIES.points,
  ],
};
const ESTIMATED_RETURNS = {
  ...RETURNS,
  estimated_history: HISTORY,
  rows: RETURNS.rows.map((r) =>
    r.start.startsWith("2025") && r.account_id === 1 ? { ...r, exact_from: "2026-09-01" } : r,
  ),
  all_time: RETURNS.all_time.map((r) =>
    r.account_id === 1 || r.account_id === null ? { ...r, exact_from: "2026-09-01" } : r,
  ),
};

function visit(search: string) {
  window.history.replaceState(null, "", `/${search}`);
}

function estimatedRoutes() {
  return portfolioRoutes({
    "/api/analytics/summary": ESTIMATED_SUMMARY,
    "/api/analytics/value-series": ESTIMATED_SERIES,
    "/api/analytics/returns": (url: URL) =>
      // From the day it is exact on, nothing is estimated.
      url.searchParams.get("start") === "2026-09-01" ? RETURNS : ESTIMATED_RETURNS,
  });
}

function series(): URL[] {
  return requests.filter((u) => u.pathname === "/api/analytics/value-series");
}

beforeEach(() => {
  window.localStorage.setItem("tik-language", "en");
  visit("");
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
  visit("");
});

describe("Home with estimated history", () => {
  it("marks the figures and explains the chart that starts before the data is exact", async () => {
    fakeApi(estimatedRoutes());
    renderWithProviders(<HomePage />);
    const chart = await screen.findByRole("region", { name: "Wealth over time" });
    const note = await within(chart).findByText(/Dividends and interest of that time are missing/);
    expect(note).toHaveTextContent("The data is exact from 01/09/2026.");
    expect(chart).toHaveTextContent("Broker A: estimated from 31/01/2019 to 01/09/2026");
    // This year's change and the all-time return carry the mark, with the day in its title.
    const marks = await screen.findAllByText("estimated");
    expect(marks.length).toBeGreaterThanOrEqual(3);
    expect(marks[0]).toHaveAttribute("title", "Estimated: the data is exact from 01/09/2026");
  });

  it("shows no mark and no explanation when nothing is estimated", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<HomePage />);
    await screen.findByRole("region", { name: "Wealth over time" });
    expect(screen.queryByText("estimated")).toBeNull();
    expect(screen.queryByText(/Dividends and interest of that time/)).toBeNull();
    expect(screen.queryByRole("button", { name: EXACT })).toBeNull();
  });

  it("leaves the explanation out of a chart that starts on or after that day", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": ESTIMATED_SUMMARY,
        "/api/analytics/value-series": {
          ...ESTIMATED_SERIES,
          estimated_history: [{ ...HISTORY[0], exact_from: "2026-08-01" }],
          points: SERIES.points,
        },
      }),
    );
    renderWithProviders(<HomePage />);
    const chart = await screen.findByRole("region", { name: "Wealth over time" });
    await screen.findAllByText("estimated");
    expect(within(chart).queryByText(/Dividends and interest of that time are missing/)).toBeNull();
  });

  it("offers 'Exact data only', which starts the chart where the data is exact, in the URL", async () => {
    fakeApi(estimatedRoutes());
    renderWithProviders(<HomePage />);
    fireEvent.click(await screen.findByRole("button", { name: EXACT }));
    await waitFor(() => {
      expect(series().at(-1)?.searchParams.get("start")).toBe("2026-09-01");
    });
    expect(new URLSearchParams(window.location.search).get("range")).toBe("exact");
    expect(screen.getByRole("button", { name: EXACT })).toHaveAttribute("aria-pressed", "true");
  });

  it("falls back to 'All' when the URL asks for it and nothing is estimated", async () => {
    visit("?range=exact");
    fakeApi(portfolioRoutes());
    renderWithProviders(<HomePage />);
    await screen.findByRole("region", { name: "Wealth over time" });
    expect(screen.queryByRole("button", { name: EXACT })).toBeNull();
    expect(screen.getByRole("button", { name: "All" })).toHaveAttribute("aria-pressed", "true");
    expect(series().some((u) => u.searchParams.get("start") === "2026-09-01")).toBe(false);
  });
});

describe("Returns with estimated history", () => {
  it("marks the cards and the rows, and explains it once", async () => {
    fakeApi(estimatedRoutes());
    renderWithProviders(<ReturnsPage />);
    const table = await screen.findByRole("region", { name: "By account and year" });
    expect(
      await screen.findAllByText(/Dividends and interest of that time are missing/),
    ).toHaveLength(1);
    const xirrCard = (await screen.findAllByText("Return on your money (XIRR)"))[0]?.parentElement;
    expect(xirrCard).toHaveTextContent("estimated");
    // The account's whole-period figure and its estimated year are marked; the other account isn't.
    const rows = within(table).getAllByRole("row");
    const broker = rows.find((r) => r.textContent.includes("Broker A"));
    expect(broker && within(broker).getAllByText("estimated").length).toBeGreaterThanOrEqual(2);
    const other = rows.find((r) => r.textContent.includes("Pension B"));
    expect(other).toBeDefined();
    if (other) expect(within(other).queryByText("estimated")).toBeNull();
  });

  it("shows none of it when nothing is estimated", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<ReturnsPage />);
    await screen.findByRole("region", { name: "By account and year" });
    expect(screen.queryByText("estimated")).toBeNull();
    expect(screen.queryByRole("button", { name: EXACT })).toBeNull();
  });

  it("starts the period where the data is exact, and keeps the choice once nothing is estimated", async () => {
    fakeApi(estimatedRoutes());
    renderWithProviders(<ReturnsPage />);
    const periodControl = await screen.findByRole("group", { name: "Period" });
    fireEvent.click(await within(periodControl).findByRole("button", { name: EXACT }));
    await waitFor(() => {
      expect(
        requests.some(
          (u) =>
            u.pathname === "/api/analytics/returns" && u.searchParams.get("start") === "2026-09-01",
        ),
      ).toBe(true);
    });
    expect(new URLSearchParams(window.location.search).get("period")).toBe("exact");
    // The figures from that day report nothing estimated, yet the choice stays and is selected.
    const table = screen.getByRole("region", { name: "By account and year" });
    await waitFor(() => {
      expect(within(table).queryByText(/Dividends and interest of that time/)).toBeNull();
    });
    expect(within(periodControl).getByRole("button", { name: EXACT })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("is 'All' when the URL asks for exact data and nothing is estimated", async () => {
    visit("?period=exact");
    fakeApi(portfolioRoutes());
    renderWithProviders(<ReturnsPage />);
    await screen.findByRole("region", { name: "By account and year" });
    expect(screen.queryByRole("button", { name: EXACT })).toBeNull();
    expect(
      requests
        .filter((u) => u.pathname === "/api/analytics/returns")
        .every((u) => !u.searchParams.has("start")),
    ).toBe(true);
  });

  it("only offers the choice for the accounts in the scope", async () => {
    visit("?account=2");
    fakeApi(estimatedRoutes());
    renderWithProviders(<ReturnsPage />);
    await screen.findByRole("region", { name: "By account and year" });
    expect(screen.queryByRole("button", { name: EXACT })).toBeNull();
  });
});
