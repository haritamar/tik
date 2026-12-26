import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import type { components } from "../../api/schema";
import en from "../../i18n/en.json";
import { FLAT, portfolioRoutes, renderWithProviders } from "../../testing/fakeApi";
import { SentBy, SentFiles } from "./SentFiles";

// A price file and a list of homes sold that an assistant sent, waiting on Data: opened as the
// cards of an upload, saved or discarded. Invented values.

type S = components["schemas"];

const PRICES: S["SentFileOut"] = {
  ...{ id: 3, kind: "prices", file_name: "prices.csv", assistant: "Helper" },
  sent_at: "2026-11-15T10:00:00Z",
};
const SALES: S["SentFileOut"] = { ...PRICES, id: 4, kind: "sales", file_name: "deals.xls" };

const PRICE_FILE: S["PriceFileOut"] = {
  ...{ key: "k", source: "maya_file", title: null, security_id: 10, name: "World ETF" },
  ...{ tase_number: "5100001", first: "2024-03-01", last: "2024-03-14", rows: 10, new_days: 10 },
  ...{ already_stored: 0, agreeing_days: 0, mismatches: 0, first_mismatch: null },
  ...{ estimated_replaced: null, estimated_left: null, warnings: [], possible_securities: [] },
};
const READ: S["SalesFileOut"] = {
  sales: [
    {
      ...{ date: "2026-01-02", area_sqm: "80", price: "1500000", share: "1", rooms: "4" },
      ...{ floor: null, note: null, parts: [], sale_value: null },
    },
  ],
  ...{ rows: 1, counted: true, joined: 0, left_out: 0, apart: [], cities: ["Haifa"] },
  ...{ street: null, property_type: null, kinds: [], suggested: 5 },
  properties: [
    {
      ...{ account_id: 5, name: "The flat", city: "Haifa", street: null },
      ...{ same_city: true, other_street: false },
    },
  ],
};
const FOUND: S["ComparisonOut"] = {
  ...{ day: "2026-11-15", basis: "flat", index_day: null, checks: [], enough: 3 },
  ...{ amount: "1088000.00", low: "1056000.00", high: "1120000.00" },
  sales: [{ whole: "1500000", price: "1500000", per_sqm: "18750" }],
};

function answer(body: unknown, status = 200) {
  return new Response(status === 204 ? null : JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** `read`: what tik makes of the file when it is opened. */
function serve(file: S["SentFileOut"], read: Partial<S["StagedFileOut"]>) {
  const routes = portfolioRoutes({ "/api/properties": [FLAT] });
  let waiting = [file];
  const sent: { what: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const { pathname: path } = new URL(request.url);
      const one = `/api/imports/sent/${String(file.id)}`;
      if (request.method === "GET") {
        if (path === "/api/imports/sent") return answer(waiting);
        if (path === one)
          return answer({
            ...{ file_name: file.file_name, kind: file.kind, staged: null, error: null },
            ...read,
          });
        return answer(routes[path] ?? null);
      }
      if (path.endsWith("/sales/preview")) return answer(FOUND);
      sent.push({
        what: `${request.method} ${path}`,
        body: request.method === "POST" ? await request.json().catch(() => null) : null,
      });
      waiting = [];
      if (request.method === "DELETE") return answer(null, 204);
      return answer(
        path.includes("/prices/")
          ? { ...PRICE_FILE, estimated_replaced: 0, estimated_left: 0 }
          : FLAT,
      );
    }),
  );
  return sent;
}

beforeEach(() => {
  window.localStorage.setItem("tik-language", "en");
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
});

describe("files an assistant sent that make no import", () => {
  it("shows who sent a price file, and saves it from the card of an upload", async () => {
    const sent = serve(PRICES, { prices: PRICE_FILE });
    renderWithProviders(<SentFiles />);
    const line = within(await screen.findByRole("article", { name: "prices.csv" }));
    expect(line.getByText("Sent by Helper")).toBeInTheDocument();
    expect(line.getByText("Old prices of a security")).toBeInTheDocument();
    fireEvent.click(line.getByRole("button", { name: "Check the file" }));
    fireEvent.click(await screen.findByRole("button", { name: /^Save/ }));
    expect(await screen.findByRole("status")).toHaveTextContent(/World ETF/);
    await waitFor(() => {
      expect(screen.queryByRole("article")).not.toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(sent.map((s) => s.what)).toEqual(["POST /api/imports/prices/k/commit"]);
  });

  it("discards one, from its line or from its card", async () => {
    const sent = serve(PRICES, { prices: PRICE_FILE });
    const { unmount } = renderWithProviders(<SentFiles />);
    fireEvent.click(await screen.findByRole("button", { name: "Discard" }));
    await waitFor(() => {
      expect(screen.queryByRole("article")).not.toBeInTheDocument();
    });
    unmount();
    // With nothing new to save, an upload's card says "Close"; this one says what it does.
    const again = serve(PRICES, { prices: { ...PRICE_FILE, new_days: 0, already_stored: 10 } });
    renderWithProviders(<SentFiles />);
    fireEvent.click(await screen.findByRole("button", { name: "Check the file" }));
    const card = within(await screen.findByRole("article", { name: /World ETF/ }));
    fireEvent.click(card.getByRole("button", { name: en.data.prices.discard }));
    await waitFor(() => {
      expect(again.map((s) => s.what)).toEqual(["DELETE /api/imports/sent/3"]);
    });
    expect(sent.map((s) => s.what)).toEqual(["DELETE /api/imports/sent/3"]);
  });

  it("says which file an estimate was made from, so that it stops waiting", async () => {
    const sent = serve(SALES, { sales: READ });
    renderWithProviders(<SentFiles />);
    fireEvent.click(await screen.findByRole("button", { name: "Check the file" }));
    expect(await screen.findByText(/waits here until you save an estimate/)).toBeInTheDocument();
    const open = screen.getByRole("button", { name: "See the estimate" });
    await waitFor(() => {
      expect(open).toBeEnabled();
    });
    fireEvent.click(open);
    const form = within(await screen.findByRole("dialog"));
    fireEvent.click(form.getByRole("button", { name: "Calculate the estimate" }));
    fireEvent.click(await form.findByRole("button", { name: "Save this estimate" }));
    expect(await screen.findByText(/Saved an estimate of The flat/)).toBeInTheDocument();
    expect(sent[0]).toMatchObject({
      what: "POST /api/properties/5/sales",
      body: { sent_file: 4 },
    });
  });

  it("says why one can't be used now, and still lets go of it", async () => {
    const error = { code: "sales_no_property", message: "x", details: {} };
    serve({ ...SALES, assistant: null }, { error });
    renderWithProviders(<SentFiles />);
    expect(await screen.findByText("Sent by an assistant")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Check the file" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Discard" })).toBeEnabled();
  });
});

describe("who sent a file", () => {
  it.each([
    [{ assistant: "Helper", fetched: false }, "Sent by Helper"],
    [{ assistant: null, fetched: false }, "Sent by an assistant"],
    [{ assistant: "Helper", fetched: true }, "Fetched by tik because Helper asked"],
    [{ assistant: null, fetched: true }, "Fetched by tik because an assistant asked"],
  ])("%o reads %s", (by, words) => {
    const { container } = renderWithProviders(<SentBy {...by} />);
    expect(container).toHaveTextContent(words);
  });
});
