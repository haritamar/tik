import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { fakeApi, portfolioRoutes, renderWithProviders, requests } from "../../testing/fakeApi";
import { monthRuns, MortgageNoticesSection } from "./MortgageNotices";

type Property = Parameters<typeof propertyOf>[0];

function propertyOf(
  mortgage: { missing_notices?: string[]; difference?: string },
  over: Record<string, unknown> = {},
) {
  return {
    account_id: 7,
    name: "Flat",
    country: "IL",
    currency: "ILS",
    mortgage: {
      years: [{ year: 2023, difference: mortgage.difference ?? "0" }],
      missing_notices: mortgage.missing_notices ?? [],
    },
    ...over,
  };
}

beforeEach(() => {
  window.localStorage.setItem("tik-language", "en");
});

afterEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
});

function show(properties: Property[], role = "manage") {
  fakeApi(
    portfolioRoutes({
      "/api/portfolios": [{ id: 1, name: "Mine", locale: "he", role, is_demo: false }],
      "/api/properties": properties,
      "/api/properties/7/notices/dismiss": propertyOf({}),
    }),
  );
  renderWithProviders(<MortgageNoticesSection />);
}

describe("monthRuns", () => {
  it("collapses runs of consecutive months, across a year's end", () => {
    expect(
      monthRuns([
        "2023-12-01",
        "2023-05-01",
        "2024-01-01",
        "2023-08-01",
        "2023-09-01",
        "2023-05-01",
      ]),
    ).toEqual([
      ["2023-05-01", "2023-05-01"],
      ["2023-08-01", "2023-09-01"],
      ["2023-12-01", "2024-01-01"],
    ]);
    expect(monthRuns([])).toEqual([]);
  });
});

describe("mortgage notices on Data", () => {
  it("names the property and the months, and dismisses them", async () => {
    show([propertyOf({ missing_notices: ["2023-05-01", "2023-08-01"] })] as Property[]);
    expect(
      await screen.findByText(/monthly notices for May 2023 and August 2023/),
    ).toHaveTextContent("mortgage of Flat");
    fireEvent.click(screen.getByRole("button", { name: /for Flat/ }));
    await waitFor(() => {
      expect(requests.some((u) => u.pathname === "/api/properties/7/notices/dismiss")).toBe(true);
    });
  });

  it("collapses many months into ranges and counts the rest", async () => {
    const months = Array.from(
      { length: 12 },
      (_, i) => `2022-${String(i + 1).padStart(2, "0")}-01`,
    );
    const odd = [
      "2023-02-01",
      "2023-04-01",
      "2023-06-01",
      "2023-08-01",
      "2023-10-01",
      "2023-12-01",
    ];
    show([propertyOf({ missing_notices: [...months, ...odd] })] as Property[]);
    const text = await screen.findByText(/monthly notices for January 2022 to December 2022/);
    expect(text).toHaveTextContent("and 1 more period");
  });

  it("shows nothing to a viewer, or without a missing notice", async () => {
    show([propertyOf({ missing_notices: ["2023-05-01"] })] as Property[], "view");
    await waitFor(() => {
      expect(requests.some((u) => u.pathname === "/api/properties")).toBe(true);
    });
    expect(screen.queryByText(/monthly notices/)).not.toBeInTheDocument();
  });

  it("warns, to anyone and with no button, when notices differ from the statement", async () => {
    show(
      [
        propertyOf({ difference: "1200" }),
        propertyOf({ difference: "-350" }, { account_id: 8, name: "Cabin" }),
      ] as Property[],
      "view",
    );
    expect(
      await screen.findByText(/Flat, 2023: the monthly notices come to ₪1,200 more/),
    ).toHaveTextContent("tik uses the statement's figure");
    expect(screen.getByText(/Cabin, 2023: .* ₪350 less/)).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });
});
