import { describe, expect, it } from "vitest";

import { period } from "../../testing/fakeApi";
import { lastYears, scopeRows, spanFromParams } from "./shape";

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

describe("the years shown", () => {
  const years = [2010, 2011, 2014, 2015, 2016];

  it("reads a range of years from the URL", () => {
    expect(spanFromParams("2011", "2014", years)).toEqual({ from: 2011, to: 2014 });
    expect(spanFromParams("2015", "2015", years)).toEqual({ from: 2015, to: 2015 });
    // Partly outside the data still shows what is inside it.
    expect(spanFromParams("2000", "2010", years)).toEqual({ from: 2000, to: 2010 });
  });

  it("ignores what isn't a range covering some year", () => {
    expect(spanFromParams(null, "2014", years)).toBeNull();
    expect(spanFromParams("2011", null, years)).toBeNull();
    expect(spanFromParams("2011-01-01", "2014", years)).toBeNull();
    expect(spanFromParams("2014", "2011", years)).toBeNull();
    expect(spanFromParams("2012", "2013", years)).toBeNull();
    expect(spanFromParams("2011", "2014", [])).toBeNull();
  });

  it("counts the last calendar years back from the latest one", () => {
    expect(lastYears(years, 1)).toEqual({ from: 2016, to: 2016 });
    expect(lastYears(years, 3)).toEqual({ from: 2014, to: 2016 });
    expect(lastYears(years, null)).toBeNull();
    expect(lastYears([], 3)).toBeNull();
  });
});
