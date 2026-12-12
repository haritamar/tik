import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../api/client";
import { AllocationPage } from "../pages/allocation/AllocationPage";
import { CostsPage } from "../pages/costs/CostsPage";
import { ReturnsPage } from "../pages/returns/ReturnsPage";
import {
  ACCOUNTS,
  ALLOCATION,
  COSTS,
  fakeApi,
  OUTDATED,
  portfolioRoutes,
  renderWithProviders,
  RETURNS,
} from "../testing/fakeApi";
import type { ApproximateEntry } from "./Approximate";
import { Approximate } from "./Approximate";
import { plainName, ValueNotice } from "./ValueNotice";

const price: ApproximateEntry = {
  what: "price",
  name: "World ETF (1234567)",
  kind: "last_price",
  days: 11,
  first: "2026-11-05",
  last: "2026-11-15",
  security_id: 10,
  as_of: "2026-11-04",
};
const rate: ApproximateEntry = {
  what: "rate",
  name: "USD",
  kind: "last_rate",
  days: 3,
  first: "2026-11-13",
  last: "2026-11-15",
  security_id: null,
  as_of: "2026-11-02",
};

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
});

describe("ValueNotice", () => {
  beforeEach(() => {
    window.localStorage.setItem("tik-language", "en");
    fakeApi(portfolioRoutes());
  });

  it("says which securities are uncertain while their currency is checked", () => {
    const checked: ApproximateEntry = { ...price, kind: "currency_checked", as_of: null };
    const said = (end: string, outdated: (typeof OUTDATED)[] = []) => {
      const { container, unmount } = renderWithProviders(
        <ValueNotice entries={[checked]} end={end} outdated={outdated} />,
      );
      const text = container.querySelector("[data-fb='currency-checked']")?.textContent ?? null;
      const linked = screen.queryAllByRole("button", { name: "World ETF" }).length > 0;
      unmount();
      return { text, linked };
    };
    expect(said("2026-11-15")).toEqual({
      text: expect.stringContaining("The value of World ETF is uncertain: your report") as string,
      linked: true,
    });
    expect(said("2026-11-16").text).toBeNull(); // not held on the page's day
    // ...unless an account is counted at that day's value.
    const outdated = [{ ...OUTDATED, as_of: "2026-11-15" }];
    expect(said("2026-11-16", outdated).text).toContain("World ETF");
  });

  it("names the old price and rate, with their dates visible, and links to Data", () => {
    const { container } = renderWithProviders(
      <ValueNotice entries={[price, rate]} end="2026-11-15" />,
    );
    const lines = [...container.querySelectorAll("[data-fb='last-known']")];
    expect(lines.map((l) => l.textContent)).toEqual([
      "The last known exchange rate of USD is from 02/11/2026.",
      "The last known price of World ETF is from 04/11/2026.",
    ]);
    expect(screen.getByText("USD").tagName).toBe("BDI");
    expect(screen.getByRole("link", { name: "Update prices on Data" })).toHaveAttribute(
      "href",
      "#/data",
    );
  });

  it("says which accounts are outdated, from when and why, and which report was left out", () => {
    const differs = {
      account_id: 2,
      as_of: "2026-11-15",
      value: "40000",
      reason: {
        code: "holdings_differ",
        params: {
          security_id: 10,
          security_name: "World ETF",
          date: "2026-03-31",
          units: "3",
          direction: "less",
        },
        text: "x",
      },
      without_report: true,
    };
    const { container } = renderWithProviders(
      <ValueNotice
        entries={[]}
        end="2026-11-15"
        outdated={[OUTDATED, differs]}
        accounts={ACCOUNTS}
      />,
    );
    const lines = [...container.querySelectorAll("[data-fb='outdated']")];
    expect(lines.map((l) => l.textContent)).toEqual([
      "Broker A: outdated, as of 09/11/2026. There is no price for World ETF near the day it's needed.",
      "Pension B: counted without a report that doesn't match its other data. The holdings report of 31/03/2026 shows 3 fewer units of World ETF than the transactions explain.",
    ]);
    expect(screen.getByText("Broker A").tagName).toBe("BDI");
    expect(screen.getAllByRole("button", { name: "World ETF" })).toHaveLength(2);
    expect(screen.getByRole("link", { name: "Go to Data" })).toHaveAttribute("href", "#/data");
  });

  it.each([
    ["Allocation", "/api/analytics/allocation", ALLOCATION, <AllocationPage key="a" />],
    ["Costs", "/api/analytics/costs", COSTS, <CostsPage key="c" />],
    ["Returns", "/api/analytics/returns", RETURNS, <ReturnsPage key="r" />],
  ])("shows on %s too", async (_, path, body, page) => {
    fakeApi(portfolioRoutes({ [path]: { ...body, outdated: [OUTDATED] } }));
    renderWithProviders(page);
    await waitFor(() => {
      expect(document.querySelector("[data-fb='outdated']")?.textContent).toContain(
        "Broker A: outdated, as of 09/11/2026.",
      );
    });
  });

  it("names a cost and a first price held back on the end day, like an old price", () => {
    const cost: ApproximateEntry = {
      ...price,
      name: "New Fund (7)",
      kind: "cost",
      security_id: 7,
      as_of: "2025-11-02",
    };
    const first: ApproximateEntry = { ...cost, name: "Old Fund (8)", kind: "first_price" };
    const entries = [
      { ...first, security_id: 8, as_of: "2026-12-01" },
      price,
      cost,
      { ...cost, name: "Other Fund (9)", security_id: 9, as_of: "2025-11-03", last: "2026-01-05" },
      { ...price, name: "Third Fund (3)", as_of: "2025-12-01", last: "2026-01-05" },
    ];
    const { container, unmount } = renderWithProviders(
      <ValueNotice entries={entries} end="2026-11-15" />,
    );
    const said = (root: HTMLElement) =>
      [...root.querySelectorAll("[data-fb='last-known']")].map((l) => l.textContent);
    expect(said(container)).toEqual([
      "The value of New Fund is estimated from what was paid on 02/11/2025.",
      "The last known price of World ETF is from 04/11/2026.",
      "The value of Old Fund is estimated from its first known price, of 01/12/2026.",
    ]);
    expect(screen.getByRole("button", { name: "New Fund" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Update prices on Data" })).toBeInTheDocument();
    unmount();
    // The day an outdated account is counted at is what the total rests on too.
    const outdated = [{ ...OUTDATED, as_of: "2026-01-05" }];
    const later = renderWithProviders(
      <ValueNotice entries={entries} end="2026-11-16" outdated={outdated} />,
    );
    expect(said(later.container)).toEqual([
      "The value of Other Fund is estimated from what was paid on 03/11/2025.",
      "The last known price of Third Fund is from 01/12/2025.",
    ]);
  });

  it("opens the security's details from its name", async () => {
    renderWithProviders(<ValueNotice entries={[price]} end="2026-11-15" />);
    fireEvent.click(screen.getByRole("button", { name: "World ETF" }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("says only what the page's end day rests on, and what isn't an old price stays out", () => {
    const earlier = { ...price, last: "2026-11-10" };
    const estimated: ApproximateEntry = { ...price, kind: "estimated", as_of: null };
    const { container } = renderWithProviders(
      <ValueNotice entries={[earlier, estimated]} end="2026-11-15" />,
    );
    expect(container.querySelector("[data-fb='value-notice']")).toBeNull();
  });

  it("puts the securities that share a day on one line, and keeps the oldest day visible", () => {
    const at = (name: string, as_of: string, id: number): ApproximateEntry => ({
      ...price,
      name,
      security_id: id,
      as_of,
    });
    const entries = [
      at("Fund E (5)", "2026-11-10", 5),
      at("Fund A (1)", "2026-11-04", 1),
      at("Fund B (2)", "2026-11-04", 2),
      at("Fund C (3)", "2026-11-06", 3),
      at("Fund D (4)", "2026-11-08", 4),
      { ...rate, as_of: "2026-11-12" },
    ];
    const { container } = renderWithProviders(<ValueNotice entries={entries} end="2026-11-15" />);
    const shown = () =>
      [...container.querySelectorAll("[data-fb='last-known']")].map((l) => l.textContent);
    // Five days' lines, three show: the oldest first; the date is in each.
    expect(shown().slice(0, 3)).toEqual([
      "The last known prices of Fund A, Fund B are from 04/11/2026.",
      "The last known price of Fund C is from 06/11/2026.",
      "The last known price of Fund D is from 08/11/2026.",
    ]);
    const more = screen.getByRole("button", { name: "Show all" });
    expect(more).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(more);
    expect(screen.getByRole("button", { name: "Show fewer" })).toBeInTheDocument();
    expect(shown()).toHaveLength(5);
    expect(shown().at(-1)).toBe("The last known exchange rate of USD is from 12/11/2026.");
  });

  it("cuts a long list of names to two and the count, three are shown whole", () => {
    const many = Array.from({ length: 14 }, (_, i) => ({
      ...price,
      name: `Fund ${String(i)} (${String(i)})`,
      security_id: i + 1,
    }));
    const { container } = renderWithProviders(<ValueNotice entries={many} end="2026-11-15" />);
    const text = () => container.querySelector("[data-fb='last-known']")?.textContent;
    expect(text()).toBe("The last known prices of Fund 0, Fund 1 and 12 more are from 04/11/2026.");
    fireEvent.click(screen.getByRole("button", { name: "Show all" }));
    expect(text()).toContain("Fund 13");
    expect(text()).not.toContain("more");
  });

  it("shows exactly three names whole, with no toggle", () => {
    const three = [1, 2, 3].map((i) => ({
      ...price,
      name: `Fund ${String(i)} (${String(i)})`,
      security_id: i,
    }));
    const { container } = renderWithProviders(<ValueNotice entries={three} end="2026-11-15" />);
    expect(container.querySelector("[data-fb='last-known']")?.textContent).toBe(
      "The last known prices of Fund 1, Fund 2, Fund 3 are from 04/11/2026.",
    );
    expect(screen.queryByRole("button", { name: "Show all" })).toBeNull();
  });

  it("says which accounts the total is without, each name in its own element", () => {
    renderWithProviders(
      <ValueNotice
        entries={[]}
        end="2026-11-15"
        without={[
          { id: 1, name: "Bank A" },
          { id: 2, name: "Fund B" },
        ]}
      />,
    );
    const notice = screen.getByRole("alert");
    expect(notice).toHaveTextContent("Without Bank A, Fund B");
    expect(screen.getByText("Bank A").tagName).toBe("BDI");
    expect(screen.getByText("Fund B").tagName).toBe("BDI");
    expect(screen.queryByRole("link")).toBeNull(); // no price to update
  });
});

describe("Approximate details", () => {
  it("dates a last known price and rate, and keeps two days of the same security apart", () => {
    window.localStorage.setItem("tik-language", "en");
    fakeApi(portfolioRoutes());
    renderWithProviders(<Approximate entries={[price, { ...price, as_of: "2026-10-01" }, rate]} />);
    fireEvent.click(screen.getByRole("button", { name: "Show details" }));
    expect(screen.getAllByText(/the last known price, from/)).toHaveLength(2);
    expect(screen.getByText(/from 04\/11\/2026/)).toBeInTheDocument();
    expect(screen.getByText(/the last known exchange rate, from 02\/11\/2026/)).toBeInTheDocument();
  });
});

describe("plainName", () => {
  it("drops the number the server appends, and only that", () => {
    expect(plainName("World ETF (1234567)")).toBe("World ETF");
    expect(plainName("Fund (Acc) (1234567)")).toBe("Fund (Acc)");
    expect(plainName("No number")).toBe("No number");
  });
});
