import { describe, expect, it } from "vitest";

import { period } from "../../testing/fakeApi";
import { scopeRows } from "./shape";

const row = (account_id: number | null, year: number) =>
  period({ account_id, start: `${String(year)}-01-01`, end: `${String(year)}-12-31` });

describe("scopeRows", () => {
  it("takes the total's rows when there is a total", () => {
    const total = row(null, 2025);
    expect(scopeRows([row(1, 2025), row(2, 2025), total])).toEqual([total]);
  });

  it("takes the only account's rows when the scope is one account", () => {
    const rows = [row(1, 2024), row(1, 2025)];
    expect(scopeRows(rows)).toEqual(rows);
  });

  it("gives nothing for several accounts without a total", () => {
    expect(scopeRows([row(1, 2025), row(2, 2025), row(2, 2026)])).toEqual([]);
  });

  it("gives nothing for no rows", () => {
    expect(scopeRows([])).toEqual([]);
  });
});
