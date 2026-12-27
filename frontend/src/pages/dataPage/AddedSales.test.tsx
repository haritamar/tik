import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../../i18n/en.json";
import { renderWithProviders } from "../../testing/fakeApi";
import { type Import } from "./dataApi";
import { ImportCard } from "./ImportCard";
import { importFlow } from "./importFlow";
import { account, stagedSales } from "./testFixtures";

// The card of similar homes' sales an assistant prepared, against a stubbed API (invented sales).

const w = en.data.addedSales;
const nothingAsked = { low: null, high: null, other: null };
let server: Import;
let calls: { method: string; path: string; body: unknown }[];

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

function open(
  listed: Import,
  props: { canManage?: boolean; onCommitted?: () => void; single?: Import } = {},
) {
  server = props.single ?? listed;
  return renderWithProviders(
    <ImportCard
      imp={listed}
      canManage={props.canManage ?? true}
      onCommitted={props.onCommitted ?? (() => undefined)}
    />,
  );
}

const saleOf = (n: number) => screen.getByRole("listitem", { name: `Sale ${String(n)}` });

describe("the card of similar homes' sales an assistant prepared", () => {
  beforeEach(() => {
    window.localStorage.setItem("tik-language", "en");
    calls = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (req: Request) => {
        const path = new URL(req.url).pathname;
        if (path === "/api/portfolios")
          return json([{ id: 1, name: "Mine", locale: "en", role: "manage", is_demo: false }]);
        if (path === "/api/accounts") return json([account(7, { display_name: "Flat" })]);
        if (req.method === "GET" && path === "/api/imports/23") return json(server);
        if (req.method === "PATCH" || req.method === "POST") {
          calls.push({ method: req.method, path, body: await req.json() });
          return json(path.endsWith("/commit") ? { ...server, status: "discarded" } : server);
        }
        return json({ code: "not_found", message: "", details: {} }, 404);
      }),
    );
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("shows each sale and today's estimate, and saves what was seen", async () => {
    const onCommitted = vi.fn();
    const sales = [
      { rooms: "3.5", floor: 0, built: 1995, kind: "apartment", source_text: "Line one" },
      { share: "0.5" },
      {},
    ];
    const comparison = stagedSales(sales).preview?.sales?.comparison;
    if (!comparison) throw new Error("no comparison");
    open(stagedSales(sales, {}, { token: "listed" }), {
      onCommitted,
      // The list's estimate is an older day's: the one opened is compared again.
      single: stagedSales(
        sales,
        { comparison: { ...comparison, amount: "1550000" } },
        { token: "opened" },
      ),
    });
    expect(screen.getByRole("article", { name: "List of sales" })).toBeInTheDocument();
    expect(await screen.findByText(/1,550,000/)).toBeInTheDocument();
    expect(screen.getByText("Estimated value on 01/05/2026")).toBeInTheDocument();
    const first = within(saleOf(1));
    for (const text of ["03/02/2026", "70 m²", "3.5", "0", "1995", "apartment", "Line one"])
      expect(first.getByText(text)).toBeInTheDocument();
    expect(first.getByText(/1,400,000/)).toBeInTheDocument();
    expect(first.queryByText(w.fields.share)).not.toBeInTheDocument();
    expect(within(saleOf(2)).getByText("0.5")).toBeInTheDocument();
    expect(within(saleOf(2)).queryByText(w.fields.rooms)).not.toBeInTheDocument();
    expect(screen.queryByText(en.data.import.step.period)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: en.data.import.confirm }));
    await waitFor(() => {
      expect(onCommitted).toHaveBeenCalledWith(
        expect.objectContaining({ id: 23 }),
        "List of sales",
        "sales",
      );
    });
    expect(calls[0]?.body).toMatchObject({ seen: "opened" });
  });

  it("asks what tik asks, by the sale's own number, and sends the ticks", async () => {
    const sales = [{ left_out: true }, {}, {}, {}, { area_sqm: "300" }];
    const comparison = stagedSales(sales).preview?.sales?.comparison;
    if (!comparison) throw new Error("no comparison");
    const waits = stagedSales(
      sales,
      {
        agreed: ["same_sale:1"],
        comparison: {
          ...comparison,
          checks: [
            {
              ...nothingAsked,
              key: "same_sale:1",
              code: "same_sale",
              sale: 1,
              other: 0,
              asks: true,
            },
            { ...nothingAsked, key: "area:3", code: "area", sale: 3, asks: true },
          ],
        },
      },
      {
        blockers: ["x"],
        conflicts: [{ code: "sales_unanswered", text: "x", params: { rows: "5" } }],
      },
    );
    expect(importFlow(waits).canCommit).toBe(false);
    open(waits);
    expect(screen.getAllByText(/something to check about sales 5/)).toHaveLength(2);
    expect(screen.getByRole("button", { name: en.data.import.confirm })).toBeDisabled();
    const asked = within(screen.getByRole("group", { name: w.ask }));
    const same = asked.getByRole("checkbox", { name: /^Sale 3 has the same day.*sale 2/ });
    expect(same).toBeChecked();
    fireEvent.click(asked.getByRole("checkbox", { name: /^The home in sale 5 is 300 m².*70 m²/ }));
    await waitFor(() => {
      expect(calls[0]?.body).toEqual({
        answers: [],
        agree: { of: "these", keys: ["same_sale:1", "area:3"] },
      });
    });
    await waitFor(() => {
      expect(same).toBeEnabled();
    });
    fireEvent.click(same);
    await waitFor(() => {
      expect(calls[1]?.body).toEqual({ answers: [], agree: { of: "these", keys: [] } });
    });
    const keep = screen.getByRole("button", { name: "Keep this sale (sale 1)" });
    await waitFor(() => {
      expect(keep).toBeEnabled();
    });
    fireEvent.click(keep);
    await waitFor(() => {
      expect(calls[2]?.body).toEqual({ answers: [{ rows: [1], answer: "reset" }] });
    });
  });

  it("marks the sales in the property's building, and asks about the home itself", async () => {
    const sales = [
      { land_parcel: "10001-20-3" },
      { land_parcel: "10001-20" },
      { land_parcel: "10001-21-3" },
      {},
    ];
    const comparison = stagedSales(sales).preview?.sales?.comparison;
    if (!comparison) throw new Error("no comparison");
    const own = { ...nothingAsked, key: "own_home:0", code: "own_home" as const, sale: 0 };
    const checks = [{ ...own, asks: true }];
    open(stagedSales(sales, { land_parcel: "10001-20-3", comparison: { ...comparison, checks } }));
    const mark = en.realEstate.sales.sameBuilding;
    expect([1, 2, 3, 4].map((n) => within(saleOf(n)).queryByText(mark) !== null)).toEqual([
      true,
      true,
      false,
      false,
    ]);
    expect(within(saleOf(3)).getByText("10001-21-3")).toBeInTheDocument();
    expect(within(saleOf(4)).queryByText(w.fields.land_parcel)).not.toBeInTheDocument();
    const asked = within(screen.getByRole("group", { name: w.ask }));
    fireEvent.click(asked.getByRole("checkbox", { name: w.checks.own_home.replace("{{n}}", "1") }));
    await waitFor(() => {
      expect(calls[0]?.body).toEqual({ answers: [], agree: { of: "these", keys: ["own_home:0"] } });
    });
  });

  it("marks what couldn't be read, and leaves it out", async () => {
    open(
      stagedSales(
        [{ price: null, unclear: ["price"] }, {}, {}],
        { comparison: null },
        {
          blockers: ["x"],
          conflicts: [{ code: "sales_unclear", text: "x", params: { rows: "1" } }],
        },
      ),
    );
    expect(within(saleOf(1)).getByText(en.data.added.notReadMark)).toBeInTheDocument();
    expect(screen.queryByText(/Estimated value/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Leave out sale 1" }));
    await waitFor(() => {
      expect(calls[0]?.body).toEqual({ answers: [{ rows: [1], answer: "leave_out" }] });
    });
  });

  it("discards them in their own words", () => {
    open(stagedSales([{}, {}, {}]));
    fireEvent.click(screen.getByRole("button", { name: en.data.import.cancel }));
    expect(screen.getByText(w.discardNote)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: w.discard })).toBeInTheDocument();
  });

  it("only shows them to a viewer", () => {
    const sales = [{}, {}, {}];
    const comparison = stagedSales(sales).preview?.sales?.comparison;
    if (!comparison) throw new Error("no comparison");
    const home = { ...nothingAsked, code: "same_home" as const, sale: 1, other: 0, asks: true };
    const checks = [{ ...home, key: "same_home:1" }];
    const waits = { ...comparison, basis: "awaiting_index" as const, checks };
    open(stagedSales(sales, { comparison: waits }), { canManage: false });
    expect(screen.getByRole("group", { name: w.askViewer })).toBeInTheDocument();
    expect(screen.getByText(/ask the assistant to send them as one sale/)).toBeInTheDocument();
    expect(screen.getByText(w.awaiting)).toBeInTheDocument();
    expect(saleOf(1)).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(screen.getByRole("checkbox")).toBeDisabled();
  });
});
