import { describe, expect, it } from "vitest";

import { ACCOUNTS, ALLOCATION, SUMMARY } from "../../testing/fakeApi";
import { type BreakdownRow, buildBreakdown } from "./rows";

const all = (rows: readonly BreakdownRow[]): BreakdownRow[] =>
  rows.flatMap((r) => [r, ...all(r.children)]);

describe("the breakdown's rows", () => {
  it("shows a property as its account alone, with no cash under it", () => {
    const under = (property: boolean) => {
      const allocation = {
        ...ALLOCATION,
        holdings: ALLOCATION.holdings
          .filter((h) => h.account_id === 1)
          .slice(0, 1)
          .map((h) => ({ ...h, is_property: property })),
      };
      const rows = buildBreakdown({
        summary: SUMMARY,
        accounts: ACCOUNTS,
        allocation,
        health: [],
      });
      return all(rows).filter((r) => r.kind === "holding" && r.accountId === 1).length;
    };
    expect(under(false)).toBeGreaterThan(0);
    expect(under(true)).toBe(0);
  });

  it("lists a property beside the cash its manager holds, so they add up to the account", () => {
    const [first] = ALLOCATION.holdings.filter((h) => h.account_id === 1);
    if (!first) throw new Error("no holding");
    const cash = { ...first, security_id: null, quantity: null, price: null, currency: "ILS" };
    const allocation = {
      ...ALLOCATION,
      holdings: [
        { ...cash, value: "1000000", weight: 0.96, is_property: true },
        { ...cash, value: "42000", weight: 0.04, is_property: false },
      ],
    };
    const rows = buildBreakdown({ summary: SUMMARY, accounts: ACCOUNTS, allocation, health: [] });
    const shown = all(rows).filter((r) => r.kind === "holding");
    expect(shown.map((r) => [r.property, r.cash, r.value])).toEqual([
      [true, undefined, "1000000"],
      [undefined, "ILS", "42000"],
    ]);
    expect(new Set(shown.map((r) => r.key)).size).toBe(2);
  });
});
