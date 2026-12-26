import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../../i18n/en.json";
import he from "../../i18n/he.json";
import { renderWithProviders } from "../../testing/fakeApi";
import { type Import } from "./dataApi";
import { ImportCard } from "./ImportCard";
import { account, stagedMortgage } from "./testFixtures";

// The card of a mortgage's document an assistant prepared, against a stubbed API (invented figures).

const w = en.data.addedMortgage;
let server: Import;
let calls: { method: string; path: string }[];

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

function open(imp: Import, onCommitted: () => void = () => undefined) {
  server = imp;
  return renderWithProviders(<ImportCard imp={imp} canManage onCommitted={onCommitted} />);
}

describe("the card of a mortgage's document an assistant prepared", () => {
  beforeEach(() => {
    window.localStorage.setItem("tik-language", "en");
    calls = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((req: Request) => {
        const path = new URL(req.url).pathname;
        if (path === "/api/portfolios")
          return Promise.resolve(
            json([{ id: 1, name: "Mine", locale: "en", role: "manage", is_demo: false }]),
          );
        if (path === "/api/accounts")
          return Promise.resolve(json([account(7, { display_name: "Flat" })]));
        if (req.method === "DELETE" || req.method === "POST") {
          calls.push({ method: req.method, path });
          return Promise.resolve(
            req.method === "DELETE"
              ? new Response(null, { status: 204 })
              : json({ ...server, status: "committed" }),
          );
        }
        return Promise.resolve(json({ code: "not_found", message: "", details: {} }, 404));
      }),
    );
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("shows a statement's figures by loan with the document's words, and saves it", async () => {
    const onCommitted = vi.fn();
    open(stagedMortgage(), onCommitted);
    const loan = await screen.findByRole("region", { name: "Loan 12-345-6" });
    expect(screen.getByText("Mortgage statement of 2025")).toBeInTheDocument();
    const payments = within(loan).getByRole("group", { name: "Payments in 2025" });
    expect(within(payments).getByText("01/2025", { selector: "dt" })).toBeInTheDocument();
    expect(within(payments).getAllByText(/1,500/).length).toBeGreaterThan(1);
    expect(within(payments).getByText("January 1,500.00")).toBeInTheDocument();
    const parts = within(loan).getByRole("group", { name: w.groups.parts });
    expect(within(parts).getByText(w.figures.principal)).toBeInTheDocument();
    expect(within(parts).queryByText(w.words)).toBeNull(); // none of them has any
    const owed = within(loan).getByRole("group", { name: "Owed at the end of 2025" });
    expect(within(owed).getByText("Balance 90,000.00")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: en.data.import.confirm }));
    await waitFor(() => {
      expect(onCommitted).toHaveBeenCalled();
    });
    expect(calls).toEqual([{ method: "POST", path: "/api/imports/24/commit" }]);
  });

  it("shows a notice's month, bank account and figures", async () => {
    open(
      stagedMortgage({
        source: "Notice",
        year: null,
        loans: [],
        month: "2025-03-01",
        bank_account: "123456",
        figures: [
          { name: "interest", amount: "500", source_text: "Interest 500", unclear: false },
          { name: "fees", amount: "0", source_text: null, unclear: false },
        ],
      }),
    );
    const notice = await screen.findByRole("region", { name: "Notice for 03/2025" });
    expect(within(notice).getByText("123456")).toBeInTheDocument();
    expect(within(notice).getByText(w.figures.interest, { selector: "dt" })).toBeInTheDocument();
    expect(within(notice).getByText("Interest 500")).toBeInTheDocument();
  });

  it("marks a figure that couldn't be read, says why it can't be saved, and discards", async () => {
    open(
      stagedMortgage(
        {
          loans: [
            {
              number: "12-345-6",
              figures: [{ name: "owed", amount: null, source_text: "smudged", unclear: true }],
            },
          ],
        },
        {
          ready: false,
          blockers: ["prepared_mortgage_unclear"],
          conflicts: [{ code: "prepared_mortgage_unclear", params: {}, text: "unclear" }],
        },
      ),
    );
    // Above the figures, and beside the button.
    expect(await screen.findAllByText(en.notes.prepared_mortgage_unclear)).toHaveLength(2);
    expect(screen.getByRole("button", { name: en.data.import.confirm })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: en.data.import.cancel }));
    expect(await screen.findByText(w.discardNote)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: w.discard }));
    await waitFor(() => {
      expect(calls).toEqual([{ method: "DELETE", path: "/api/imports/24" }]);
    });
  });

  it("has a name for every figure in both languages", () => {
    expect(Object.keys(he.data.addedMortgage.figures)).toEqual(Object.keys(w.figures));
  });
});
