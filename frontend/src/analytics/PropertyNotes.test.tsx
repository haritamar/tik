import { screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { fakeApi, portfolioRoutes, PROPERTY, renderWithProviders } from "../testing/fakeApi";
import { PropertyNotes } from "./PropertyNotes";
import { groupsIn, scopeOf } from "./scopes";

beforeEach(() => {
  window.localStorage.setItem("tik-language", "en");
  fakeApi(portfolioRoutes());
});

afterEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
});

describe("PropertyNotes", () => {
  it("says what carried the value, when it was last checked, and its range", async () => {
    renderWithProviders(<PropertyNotes properties={[PROPERTY]} />);
    const item = await screen.findByRole("listitem");
    expect(item).toHaveTextContent(
      "Estimated from the national house-price index of 09/2026. " +
        "Last checked against the purchase price, 03/2023. " +
        "Likely between ₪1,104,000 and ₪1,296,000. " +
        "A home you live in counts in the value, not in the returns.",
    );
  });

  it("says that there is no index and no purchase", async () => {
    renderWithProviders(
      <PropertyNotes
        properties={[
          {
            ...PROPERTY,
            basis: "flat",
            index_day: null,
            checked_kind: "known_value",
            checked_day: "2024-05-20",
            checked_month_only: false,
            has_purchase: false,
            lived_in: false,
          },
        ]}
      />,
    );
    const item = await screen.findByRole("listitem");
    expect(item).toHaveTextContent("no house-price index carries it");
    expect(item).toHaveTextContent("a known value, 20/05/2024.");
    expect(item).toHaveTextContent("No purchase history");
    expect(item).not.toHaveTextContent("A home you live in");
  });

  it("promises no return for a home its owner lives in", async () => {
    renderWithProviders(<PropertyNotes properties={[{ ...PROPERTY, has_purchase: false }]} />);
    const item = await screen.findByRole("listitem");
    expect(item).toHaveTextContent("No purchase history. A home you live in");
  });

  it("shows no number in place of a name it doesn't have", async () => {
    renderWithProviders(<PropertyNotes properties={[{ ...PROPERTY, account_id: 987 }]} />);
    const item = await screen.findByRole("listitem");
    expect(item.textContent).toMatch(/^Estimated from/);
  });

  it("shows nothing without a property", () => {
    renderWithProviders(<PropertyNotes properties={[]} />);
    expect(screen.queryByText("Estimated property values")).not.toBeInTheDocument();
  });
});

describe("the groups a page offers", () => {
  it("has real estate only where there is a property, or a link chose it", () => {
    expect(groupsIn([])).toEqual(["investments", "retirement"]);
    expect(groupsIn(undefined, "real_estate")).toContain("real_estate");
    expect(scopeOf("real_estate")).toBe("real_estate");
    expect(scopeOf("other")).toBe("all");
    expect(scopeOf(null)).toBe("all");
  });
});
