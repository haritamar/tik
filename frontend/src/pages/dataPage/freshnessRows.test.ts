import { describe, expect, it } from "vitest";

import { cadenceOf, coveredSince, freshnessRows, questionLinkOf, reasonsOf } from "./freshnessRows";
import { account, health } from "./testFixtures";

describe("freshness", () => {
  it("covers an account from its first transactions", () => {
    const h = health(1, {
      segments: [
        { start: "2025-03-01", end: "2025-06-30" },
        { start: "2024-01-01", end: "2024-12-31" },
      ],
    });
    expect(coveredSince(h)).toBe("2024-01-01");
    expect(coveredSince(health(1, { segments: [], start: "2025-02-01" }))).toBe("2025-02-01");
    expect(coveredSince(health(1, { segments: [], start: null }))).toBeNull();
  });

  it("dates each account by the API's data as of", () => {
    const rows = freshnessRows([account(1)], [health(1, { data_as_of: "2026-06-30" })]);
    expect(rows[0]?.asOf).toBe("2026-06-30");
  });

  it("puts accounts that need something first, then keeps the API's order", () => {
    const rows = freshnessRows(
      [
        account(1),
        account(2),
        account(3),
        account(4, { institution: "kraken" }),
        account(5),
        account(7),
      ],
      [
        health(1),
        health(2, { status: "warning" }),
        health(3, { status: "fail" }),
        health(4, { held_imports: 1 }),
        health(5, { data_as_of: null }),
        health(6),
        health(7, { stale: true }),
      ],
    );
    expect(rows.map((r) => [r.account.id, r.status])).toEqual([
      [7, "stale"],
      [5, "empty"],
      [4, "held"],
      [3, "fail"],
      [2, "warning"],
      [1, "ok"],
    ]);
    expect(rows.find((r) => r.account.id === 4)?.fetched).toBe(true);
  });

  it("shows a closed account last, with no due date, and says so", () => {
    const rows = freshnessRows(
      [account(1), account(2)],
      [health(1, { closed: true, stale: false, due_by: null, due_through: null }), health(2)],
    );
    expect(rows.map((r) => [r.account.id, r.status])).toEqual([
      [2, "ok"],
      [1, "closed"],
    ]);
    const closed = rows[1];
    expect(closed?.cadence).toMatchObject({ closed: true, dueBy: null, stale: false });
    expect(reasonsOf(closed as never)).toEqual([
      { code: "closed", params: { date: "2026-10-31" } },
    ]);
    // A file held for an answer still comes first.
    const held = freshnessRows([account(3)], [health(3, { closed: true, held_imports: 1 })]);
    expect(held[0]?.status).toBe("held");
  });

  it("reads the expected report, and whether the user set it", () => {
    expect(cadenceOf(health(1, { cadence: "quarterly", cadence_is_default: false }))).toEqual({
      cadence: "quarterly",
      isDefault: false,
      dueBy: "2026-12-10",
      stale: false,
      closed: false,
    });
  });
});

function only(
  accounts: Parameters<typeof freshnessRows>[0],
  healths: Parameters<typeof freshnessRows>[1],
) {
  const [row] = freshnessRows(accounts, healths);
  if (!row) throw new Error("no row");
  return row;
}

describe("why an account isn't up to date", () => {
  const msg = (
    level: "warning" | "fail",
    code: string,
    params: Record<string, string | number> = {},
  ) => ({ level, code, params, text: code });

  it("names an overdue report first, then failures, then warnings", () => {
    const row = only(
      [account(1)],
      [
        health(1, {
          stale: true,
          due_by: "2026-11-10",
          messages: [msg("warning", "no_holdings_positions"), msg("fail", "transactions_missing")],
        }),
      ],
    );
    expect(reasonsOf(row).map((r) => r.code)).toEqual([
      "stale",
      "transactions_missing",
      "no_holdings_positions",
    ]);
  });

  it("makes one reason, with a count, of the same problem in many securities", () => {
    const row = only(
      [account(1)],
      [
        health(1, {
          status: "fail",
          messages: [
            msg("fail", "holdings_differ", { security_id: 1 }),
            msg("fail", "holdings_differ", { security_id: 2 }),
            msg("fail", "holdings_differ", { security_id: 2 }),
          ],
        }),
      ],
    );
    const reasons = reasonsOf(row);
    expect(reasons).toHaveLength(1);
    expect(reasons[0]?.params.count).toBe(2);
  });

  it("has no reason for an account that is up to date", () => {
    const row = only([account(1)], [health(1)]);
    expect(reasonsOf(row)).toEqual([]);
  });

  it("links an account to the question that covers it", () => {
    const held = only([account(1)], [health(1, { held_imports: 1 })]);
    expect(questionLinkOf(held, "q-action-3", new Map())).toBe("q-action-3");
    const currency = only(
      [account(1)],
      [
        health(1, {
          status: "warning",
          messages: [msg("warning", "currency_unknown", { security_id: 40 })],
        }),
      ],
    );
    expect(questionLinkOf(currency, null, new Map([[40, "q-currency-40"]]))).toBe("q-currency-40");
    // Not one this user is asked about.
    expect(questionLinkOf(currency, null, new Map([[41, "q-currency-41"]]))).toBeNull();
    const plain = only([account(1)], [health(1)]);
    expect(questionLinkOf(plain, null, new Map([[40, "q-currency-40"]]))).toBeNull();
  });
});
