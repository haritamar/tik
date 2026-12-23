import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../../i18n/en.json";
import { renderWithProviders } from "../../testing/fakeApi";
import { type Import } from "./dataApi";
import { ImportCard } from "./ImportCard";
import { importFlow, standing } from "./importFlow";
import { account, stagedValues } from "./testFixtures";

// The card of a property's values an assistant prepared, against a stubbed API (invented values).

const w = en.data.addedValues;
let server: Import;
let calls: { method: string; path: string; body: unknown }[];

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

function open(imp: Import, props: { canManage?: boolean; onCommitted?: () => void } = {}) {
  server = imp;
  return renderWithProviders(
    <ImportCard
      imp={imp}
      canManage={props.canManage ?? true}
      onCommitted={props.onCommitted ?? (() => undefined)}
    />,
  );
}

const valueOf = (n: number) => screen.getByRole("listitem", { name: `Value ${String(n)}` });

describe("the card of a property's values an assistant prepared", () => {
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
        if (req.method === "DELETE") {
          calls.push({ method: "DELETE", path, body: null });
          return new Response(null, { status: 204 });
        }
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

  it("shows each value with its document's words, and saves them", async () => {
    const onCommitted = vi.fn();
    open(
      stagedValues([
        { source_text: "Market value: 1,500,000" },
        { kind: "tax_assessment", month_only: true },
      ]),
      { onCommitted },
    );
    expect(screen.getByRole("article", { name: "Appraisal for the bank" })).toBeInTheDocument();
    expect(screen.getByText("Prepared by Helper")).toBeInTheDocument();
    const first = within(valueOf(1));
    expect(first.getByText("Appraisal")).toBeInTheDocument();
    expect(first.getByText("03/02/2026")).toBeInTheDocument();
    expect(first.getByText(/1,500,000(\.00)?$/, { selector: "dd bdi" })).toBeInTheDocument();
    expect(first.getByText("Market value: 1,500,000")).toBeInTheDocument();
    expect(within(valueOf(2)).getByText("Tax assessment")).toBeInTheDocument();
    expect(within(valueOf(2)).getByText("02/2026")).toBeInTheDocument();
    // Nothing asks for the days of a period.
    expect(screen.queryByText(en.data.import.step.period)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: en.data.import.confirm }));
    await waitFor(() => {
      expect(onCommitted).toHaveBeenCalledWith(
        expect.objectContaining({ id: 22 }),
        "Appraisal for the bank",
        "values",
      );
    });
  });

  it("asks about the one that is there already and what couldn't be read, and leaves out", async () => {
    const waits = stagedValues(
      [
        { there: { amount: "1400000", month_only: false, number: null } },
        { there: { amount: "1500000", month_only: false, number: 1 } },
        { amount: null, currency: null, unclear: ["amount", "currency"] },
        { left_out: true },
      ],
      {
        blockers: ["x"],
        conflicts: [{ code: "values_already_there", text: "x", params: { rows: "1, 2" } }],
      },
    );
    expect(standing(waits)).toBe("blocked");
    expect(importFlow(waits).canCommit).toBe(false);
    open(waits);
    expect(
      within(valueOf(1)).getByText(/already has a value of this kind.*1,400,000/),
    ).toBeVisible();
    expect(within(valueOf(2)).getByText(/^Value 1 is of the same kind and day/)).toBeVisible();
    expect(within(valueOf(3)).getAllByText(en.data.added.notReadMark)).toHaveLength(2);
    expect(screen.getByText(/Values 1, 2 are of the same kind/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: en.data.import.confirm })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Leave out value 1" }));
    await waitFor(() => {
      expect(calls).toEqual([
        {
          method: "PATCH",
          path: "/api/imports/22/added",
          body: { answers: [{ rows: [1], answer: "leave_out" }] },
        },
      ]);
    });
    const keep = screen.getByRole("button", { name: "Keep this value (value 4)" });
    await waitFor(() => {
      expect(keep).toBeEnabled();
    });
    fireEvent.click(keep);
    await waitFor(() => {
      expect(calls[1]?.body).toEqual({ answers: [{ rows: [4], answer: "reset" }] });
    });
  });

  it("discards them in their own words", async () => {
    open(stagedValues([{}]));
    fireEvent.click(screen.getByRole("button", { name: en.data.import.cancel }));
    expect(screen.getByText(w.discardNote)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: w.discard }));
    await waitFor(() => {
      expect(calls).toEqual([{ method: "DELETE", path: "/api/imports/22", body: null }]);
    });
  });

  it("only shows them to a viewer", () => {
    open(stagedValues([{}]), { canManage: false });
    expect(valueOf(1)).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });
});
