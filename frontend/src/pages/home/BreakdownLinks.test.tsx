import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import { App } from "../../App";
import { fakeApi, portfolioRoutes, renderWithProviders, SUMMARY } from "../../testing/fakeApi";

// The real router: the links must land on Returns (a hash route) with their query in the URL.
function go(hash: string) {
  window.history.replaceState(null, "", `/${hash}`);
}

beforeEach(() => {
  go("#/");
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  go("");
});

async function breakdown() {
  fakeApi(portfolioRoutes());
  renderWithProviders(<App />);
  const table = await screen.findByRole("region", { name: "פירוט" });
  await within(table).findByText("Broker A");
  return table;
}

describe("Home's breakdown links", () => {
  it("opens Returns scoped to a group", async () => {
    const table = await breakdown();
    fireEvent.click(within(table).getByRole("link", { name: /השקעות נזילות/ }));
    expect(await screen.findByRole("heading", { level: 1, name: "תשואות" })).toBeInTheDocument();
    expect(window.location.hash).toBe("#/returns");
    expect(window.location.search).toBe("?scope=investments");
    expect(await screen.findByRole("button", { name: "השקעות נזילות" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("opens Returns scoped to an account", async () => {
    const table = await breakdown();
    fireEvent.click(within(table).getByRole("link", { name: /Broker A/ }));
    const account = await screen.findByRole("combobox", { name: "חשבון" });
    await within(account).findByRole("option", { name: "Broker A" });
    expect(account).toHaveValue("1");
    expect(window.location.hash).toBe("#/returns");
    // Back goes to Home.
    act(() => {
      window.history.back();
    });
    expect(await screen.findByRole("heading", { level: 1, name: "סקירה" })).toBeInTheDocument();
  });

  it("opens a security's details on Returns", async () => {
    const table = await breakdown();
    fireEvent.click(within(table).getByRole("button", { name: "פתיחת Broker A" }));
    fireEvent.click(await within(table).findByRole("link", { name: /World ETF/ }));
    const drawer = await screen.findByRole("dialog");
    expect(within(drawer).getByText("World ETF")).toBeInTheDocument();
    expect(window.location.search).toBe("?account=1&security=10&in=1");
  });

  it("leaves one page's params behind when moving to another by the menu", async () => {
    go("?range=1y#/");
    await breakdown();
    fireEvent.click(
      within(screen.getByRole("navigation", { name: "ניווט ראשי" })).getByRole("link", {
        name: "תשואות",
      }),
    );
    await screen.findByRole("heading", { level: 1, name: "תשואות" });
    await waitFor(() => {
      expect(window.location.search).toBe("");
    });
    // ...and an open security doesn't follow to Home either.
    go("?account=1&security=10&in=1#/returns");
    fireEvent.click(
      within(screen.getByRole("navigation", { name: "ניווט ראשי" })).getByRole("link", {
        name: "סקירה",
      }),
    );
    await waitFor(() => {
      expect(window.location.search).toBe("");
    });
  });
});

describe("Home's account notes", () => {
  it("words what an account's figures include, in Hebrew, and skips the rest", async () => {
    const lines = SUMMARY.lines.map((l) =>
      l.account_id === 2
        ? {
            ...l,
            notes: [
              {
                code: "unreported_period",
                params: { start: "2024-01-01", end: "2024-12-31" },
                text: "includes an estimated unreported period (01/01/2024-31/12/2024)",
              },
              {
                code: "fund_restated",
                params: { date: "2025-01-01", amount: "500.00", direction: "out" },
                text: "the fund restated its balance",
              },
              { code: "note", params: {}, text: "valued as of its latest report" },
              {
                code: "estimated_dates_one_day",
                params: { count: 2, first: "2024-07-01", last: "2024-07-01" },
                text: "includes 2 transfer(s) on an estimated date",
              },
              {
                code: "estimated_dates",
                params: { count: 2, first: "2024-07-01", last: "2024-09-01" },
                text: "includes 2 transfer(s) on estimated dates",
              },
              {
                code: "fund_restated",
                params: { date: "2025-01-01", amount: "500.00", direction: "out" },
                text: "the fund restated its balance",
              },
            ],
          }
        : l,
    );
    fakeApi(portfolioRoutes({ "/api/analytics/summary": { ...SUMMARY, lines } }));
    renderWithProviders(<App />);
    const table = await screen.findByRole("region", { name: "פירוט" });
    const notes = await within(table).findAllByText(/תקופה ללא דוח|הקרן עדכנה|משוער/);
    // The restated note is given twice and shown once.
    expect(notes).toHaveLength(4);
    expect(notes.map((n) => n.textContent).filter((t) => t.includes("הקרן עדכנה"))).toHaveLength(1);
    // One day reads as one date; a range as "from ... to ...".
    expect(within(table).getByText(/שתי העברות בתאריך משוער \(/)).toBeInTheDocument();
    expect(within(table).getByText(/שתי העברות בתאריכים משוערים, מ־.* עד /)).toBeInTheDocument();
    expect(within(table).queryByText(/latest report/)).toBeNull();
    expect(within(table).getAllByText(/Pension B/).length).toBeGreaterThan(0);
  });
});
