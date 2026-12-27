import { describe, expect, it } from "vitest";

import { reasonOf, type RefreshResult, summarize } from "./refreshResults";

const r = (over: Partial<RefreshResult> & { code: string }): RefreshResult => ({
  security_id: null,
  security_name: null,
  level: "info",
  params: {},
  text: "",
  ...over,
});
const sec = (id: number, code: string, params = {}, level: RefreshResult["level"] = "info") =>
  r({ security_id: id, security_name: `S${String(id)}`, code, params, level });

describe("summarize", () => {
  it("groups by security, sums the exchange-rate days and orders problems failures first", () => {
    const found = summarize([
      r({ code: "cpi_new", params: { count: 2, up_to: "2026-09" } }),
      r({ code: "fx_new", params: { count: 1 } }),
      r({ code: "fx_new", params: { count: 2 } }),
      sec(1, "prices_new", { count: 4, provider: "yahoo" }),
      sec(1, "earlier_prices_new", { count: 7 }),
      sec(2, "prices_new", { count: 0, provider: "funder" }),
      sec(3, "prices_new", { count: 0, provider: "yahoo" }),
      sec(3, "no_ticker", {}, "warning"),
      sec(4, "splits_refetched"),
      sec(4, "prices_new", { count: 0, provider: "yahoo" }),
      r({ code: "stored_concurrently" }),
      r({ code: "cpi_failed", level: "failure" }),
    ]);
    expect(found.cpi).toEqual({ months: 2, upTo: "2026-09" });
    expect(found.fx).toEqual({ days: 3 });
    expect(found.problems.map((p) => p.code)).toEqual(["cpi_failed", "no_ticker"]);
    expect(found.changed.map((s) => [s.id, s.added])).toEqual([
      [
        1,
        [
          { count: 4, provider: "yahoo" },
          { count: 7, provider: "other_listing" },
        ],
      ],
      [4, []], // nothing new, but something to say
    ]);
    // Security 3 has a problem, so it is not listed as "nothing new".
    expect(found.unchanged).toEqual([{ id: 2, name: "S2" }]);
    expect(found.general.map((g) => g.code)).toEqual(["stored_concurrently"]);
  });

  it("says nothing of prices fetched before the portfolio held the security", () => {
    const found = summarize([sec(1, "prices_new", { provider: "yahoo" })]);
    expect([found.changed, found.unchanged]).toEqual([[], []]);
  });

  it("has no CPI or exchange-rate figure when none were asked for", () => {
    const found = summarize([]);
    expect([found.cpi, found.fx]).toEqual([null, null]);
  });
});

describe("problem cards", () => {
  const failed = (id: number, provider: string, reason: string) =>
    sec(id, "prices_failed", { provider, reason }, "failure");

  it("keeps the bonds Funder failed for apart from the funds, which have a file from Maya", () => {
    const bond = { provider: "funder", reason: "refused", page: "bond" };
    const { cards } = summarize([
      failed(1, "funder", "refused"),
      sec(2, "prices_failed", bond, "failure"),
      failed(3, "yahoo", "refused"),
    ]);
    expect(cards.map((c) => [c.items?.map((i) => i.name), c.funds])).toEqual([
      [["S1"], true],
      [["S2"], false],
      [["S3"], false],
    ]);
  });

  it("makes one card of the lines with the same source and reason, each security once", () => {
    const { cards } = summarize([
      failed(1, "funder", "refused"),
      failed(2, "funder", "refused"),
      failed(1, "funder", "refused"), // the same security twice (a shared and a scoped line)
      failed(3, "funder", "timeout"),
      failed(4, "yahoo", "refused"),
      r({ code: "cpi_failed", level: "failure", params: { reason: "timeout" } }),
      r({ code: "fx_failed", level: "failure", params: { reason: "timeout", currency: "USD" } }),
      r({ code: "fx_failed", level: "failure", params: { reason: "timeout", currency: "EUR" } }),
    ]);
    expect(cards.map((c) => c.items?.map((i) => i.name) ?? c.result.code)).toEqual([
      ["S1", "S2"],
      ["S3"],
      ["S4"],
      "cpi_failed",
      ["USD", "EUR"], // currencies of the same source and reason: one card
    ]);
    // Funds whose expense ratio failed, and a rate source of its own, are cards of their own.
    const more = summarize([
      sec(5, "ter_failed", { reason: "timeout" }, "warning"),
      sec(6, "ter_failed", { reason: "timeout" }, "warning"),
      sec(7, "ter_failed", { reason: "refused" }, "warning"),
      r({
        code: "fx_boi_failed",
        level: "warning",
        params: { reason: "timeout", currency: "USD" },
      }),
      r({ code: "fx_failed", level: "failure", params: { reason: "timeout", currency: "USD" } }),
    ]);
    expect(more.cards.map((c) => [c.key, c.items?.map((i) => i.id ?? i.name)])).toEqual([
      ["fx_failed|yahoo|timeout", ["USD"]],
      ["ter_failed|yahoo|timeout", [5, 6]],
      ["ter_failed|yahoo|refused", [7]],
      ["fx_boi_failed|boi|timeout", ["USD"]],
    ]);
  });

  it("groups the funds whose asset mix failed, apart from those whose expense ratio did", () => {
    const { cards } = summarize([
      sec(5, "mix_failed", { reason: "timeout" }, "warning"),
      sec(6, "mix_failed", { reason: "timeout" }, "warning"),
      sec(5, "ter_failed", { reason: "timeout" }, "warning"),
    ]);
    expect(cards.map((c) => [c.key, c.items?.map((i) => i.id)])).toEqual([
      ["mix_failed|yahoo|timeout", [5, 6]],
      ["ter_failed|yahoo|timeout", [5]],
    ]);
  });

  it("reads a reason this build doesn't know as other, and none as none", () => {
    expect(reasonOf({ params: { reason: "refused" } })).toBe("refused");
    expect(reasonOf({ params: { reason: "brand_new" } })).toBe("other");
    expect(reasonOf({ params: {} })).toBeNull();
    const { cards } = summarize([
      failed(1, "yahoo", "brand_new"),
      sec(2, "prices_failed", {}, "failure"),
    ]);
    expect(cards.map((c) => c.key)).toEqual(["prices_failed|yahoo|other", "prices_failed||other"]);
  });
});
