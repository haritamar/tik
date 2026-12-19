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
});
