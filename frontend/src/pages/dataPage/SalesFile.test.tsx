import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import type { components } from "../../api/schema";
import { FLAT, portfolioRoutes, renderWithProviders } from "../../testing/fakeApi";
import { AddReports } from "./AddReports";

// The Tax Authority's list of homes sold, dropped on Data: which property it is for, and then that
// property's own form with its sales. The form itself is SalesDialog.test.tsx's.

type S = components["schemas"];

const SECOND: S["PropertyOut"] = { ...FLAT, account_id: 6, name: "The house" };

function property(id: number, name: string, same: boolean): S["SalesFilePropertyOut"] {
  return {
    ...{ account_id: id, name, city: "Haifa", street: null },
    ...{ same_city: same, other_street: false },
  };
}

const READ: S["SalesFileOut"] = {
  sales: [
    {
      ...{ date: "2026-01-02", area_sqm: "80", price: "1500000", share: "1", rooms: "4" },
      ...{ floor: null, note: null, parts: [], sale_value: null },
    },
  ],
  ...{ rows: 1, counted: true, joined: 0, left_out: 0, apart: [], cities: ["Haifa"] },
  ...{ street: null, property_type: null, kinds: [], suggested: 5 },
  properties: [property(5, "The flat", true), property(6, "The house", false)],
};
const FOUND: S["ComparisonOut"] = {
  ...{ day: "2026-11-15", basis: "flat", index_day: null, checks: [], enough: 3 },
  ...{ amount: "1088000.00", low: "1056000.00", high: "1120000.00" },
  sales: [{ whole: "1500000", price: "1500000", per_sqm: "18750" }],
};

function serve(result: Partial<S["StagedFileOut"]>) {
  const routes = portfolioRoutes({ "/api/properties": [FLAT, SECOND] });
  const saved: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((request: Request) => {
      const { pathname: path } = new URL(request.url);
      let body: unknown = routes[path];
      if (request.method === "POST") {
        if (path === "/api/imports")
          body = [{ file_name: "deals.xls", staged: null, error: null, kind: "sales", ...result }];
        else if (path.endsWith("/preview")) body = FOUND;
        else {
          saved.push(path);
          body = FLAT;
        }
      }
      return Promise.resolve(
        new Response(JSON.stringify(body ?? null), {
          headers: { "Content-Type": "application/json" },
        }),
      );
    }),
  );
  return saved;
}

async function drop() {
  renderWithProviders(<AddReports />);
  const input = await screen.findByLabelText("Choose files", { selector: "input" });
  fireEvent.change(input, { target: { files: [new File(["x"], "deals.xls")] } });
}

const card = () => screen.findByRole("article", { name: "Homes sold, from the Tax Authority" });

beforeEach(() => {
  window.localStorage.setItem("tik-language", "en");
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
});

describe("a list of homes sold, dropped on Data", () => {
  it("suggests the property in its city, and saves the estimate in that one's form", async () => {
    const saved = serve({ sales: READ });
    await drop();
    const file = within(await card());
    expect(file.getByText(/the only property in its city/)).toBeInTheDocument();
    expect(file.getByRole("combobox")).toHaveValue("The flat");
    const open = file.getByRole("button", { name: "See the estimate" });
    await waitFor(() => {
      expect(open).toBeEnabled();
    });
    fireEvent.click(open);
    const form = within(
      await screen.findByRole("dialog", { name: "Similar homes sold near The flat" }),
    );
    expect(form.getByLabelText(/Price/)).toHaveValue("1500000");
    fireEvent.click(form.getByRole("button", { name: "Calculate the estimate" }));
    fireEvent.click(await form.findByRole("button", { name: "Save this estimate" }));
    expect(await screen.findByText(/Saved an estimate of The flat/)).toBeInTheDocument();
    expect(saved).toEqual(["/api/properties/5/sales"]);
    expect(screen.getByRole("link", { name: "Go to Real estate" })).toBeInTheDocument();
  });

  it("asks which property when the city doesn't say", async () => {
    serve({ sales: { ...READ, suggested: null } });
    await drop();
    const file = within(await card());
    expect(file.getByRole("button", { name: "See the estimate" })).toBeDisabled();
    fireEvent.click(file.getByRole("combobox"));
    fireEvent.click(await screen.findByRole("option", { name: "The house", hidden: true }));
    fireEvent.click(file.getByRole("button", { name: "See the estimate" }));
    const form = within(
      await screen.findByRole("dialog", { name: "Similar homes sold near The house" }),
    );
    // Not in the file's city: the form asks about that.
    expect(form.getByRole("checkbox", { name: /Use them anyway/ })).not.toBeChecked();
    fireEvent.click(form.getByRole("button", { name: "Close" }));
    fireEvent.click(file.getByRole("button", { name: "Don't use" }));
    expect(screen.queryByRole("article")).not.toBeInTheDocument();
  });

  it("says why the file can't be used", async () => {
    const details = { reason: "count", count: 12, rows: 10 };
    serve({ error: { code: "sales_invalid", message: "x", details } });
    await drop();
    expect(await screen.findByText(/says it has 12 results, but 10 are in it/)).toBeInTheDocument();
  });
});
