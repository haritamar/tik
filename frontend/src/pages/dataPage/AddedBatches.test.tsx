import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../../i18n/en.json";
import { PORTFOLIO_KEY } from "../../portfolio/PortfolioProvider";
import { renderWithProviders } from "../../testing/fakeApi";
import { AddedBatchesSection } from "./AddedBatches";
import type { Removal, SavedBatch } from "./dataApi";

// Rows added by assistants, saved on Data, and removing them (stubbed API, English, invented values).

const a = en.data.added;

let batches: SavedBatch[];
let removal: Removal;
let role: "manage" | "view";
let demo: boolean;
let calls: { method: string; path: string; body: unknown }[];
let removeAnswer: Response | null;
let removalReads: number;

function json(body: unknown, status = 200): Response {
  return new Response(status === 204 ? null : JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function batch(id: number, over: Partial<SavedBatch> = {}): SavedBatch {
  return {
    id,
    account_id: 7,
    account_name: "Brokerage",
    source: "Insurance bill, email of 03/05",
    assistant: "Helper",
    sent_at: "2026-12-01T10:00:00Z",
    rows: 3,
    first: "2026-02-01",
    last: "2026-04-30",
    mortgage: false,
    ...over,
  };
}

function removalOf(over: Partial<Removal> = {}): Removal {
  return {
    rows: 3,
    first: "2026-02-01",
    last: "2026-04-30",
    period_from: null,
    period_to: null,
    needed_by: [],
    left_elsewhere: [],
    token: "t1",
    ...over,
  };
}

function serve() {
  calls = [];
  removalReads = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (req: Request) => {
      const path = new URL(req.url).pathname;
      if (path === "/api/portfolios")
        return json([
          { id: 1, name: "Mine", locale: "en", role, is_demo: false },
          ...(demo ? [{ id: 7, name: "Demo", locale: "en", role, is_demo: true }] : []),
        ]);
      if (path === "/api/imports/added") return json(batches);
      if (path === "/api/imports/31/removal") {
        removalReads += 1;
        return json(removal);
      }
      if (path === "/api/imports/31/remove-rows") {
        calls.push({ method: "POST", path, body: await req.json() });
        if (removeAnswer) return removeAnswer.clone();
        batches = [];
        return json(null, 204);
      }
      return json({ code: "not_found", message: "", details: {} }, 404);
    }),
  );
}

describe("rows added by assistants", () => {
  beforeEach(() => {
    window.localStorage.setItem("tik-language", "en");
    window.localStorage.removeItem(PORTFOLIO_KEY);
    batches = [batch(31)];
    removal = removalOf();
    role = "manage";
    demo = false;
    removeAnswer = null;
    serve();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("is not there while no batch is saved", async () => {
    batches = [];
    renderWithProviders(<AddedBatchesSection />);
    await new Promise((r) => setTimeout(r, 30));
    expect(screen.queryByText(a.saved.title)).toBeNull();
  });

  it("lists each batch with its source, account, assistant, day sent, rows and days", async () => {
    renderWithProviders(<AddedBatchesSection />);
    expect(await screen.findByText(a.saved.title)).toBeInTheDocument();
    expect(screen.getByText("Insurance bill, email of 03/05")).toBeInTheDocument();
    const item = screen.getByRole("listitem");
    expect(item).toHaveTextContent("Account: Brokerage");
    expect(item).toHaveTextContent("Prepared by Helper");
    expect(item).toHaveTextContent("Sent 01/12/2026");
    expect(item).toHaveTextContent("3 rows");
    expect(item).toHaveTextContent("01/02/2026–30/04/2026");
  });

  it("shows plain text for what the assistant sent, never markup", async () => {
    batches = [batch(31, { source: "<b>bill</b>", assistant: null })];
    renderWithProviders(<AddedBatchesSection />);
    expect(await screen.findByText("<b>bill</b>")).toBeInTheDocument();
    expect(screen.getByText(new RegExp(a.preparedByAnon))).toBeInTheDocument();
  });

  it("words a mortgage's document as one, not as rows", async () => {
    const w = en.data.addedMortgage.saved;
    batches = [batch(31, { mortgage: true, rows: 0 })];
    removal = removalOf({ rows: 0 });
    renderWithProviders(<AddedBatchesSection />);
    expect(await screen.findByRole("listitem")).toHaveTextContent(w.what);
    fireEvent.click(screen.getByText(w.remove));
    expect(await screen.findByText(/Remove what this document says/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: w.yes }));
    expect(await screen.findByText(a.saved.removed)).toBeInTheDocument();
    expect(calls).toHaveLength(1);
  });

  it("removes the rows after saying what that does, without window.confirm", async () => {
    const confirm = vi.spyOn(window, "confirm");
    renderWithProviders(<AddedBatchesSection />);
    fireEvent.click(await screen.findByRole("button", { name: /^Remove these rows/ }));
    expect(
      await screen.findByText("Remove 3 rows, from 01/02/2026–30/04/2026?"),
    ).toBeInTheDocument();
    expect(calls).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Yes, remove 3 rows" }));
    await waitFor(() => {
      expect(calls).toHaveLength(1);
    });
    expect(calls[0]).toEqual({
      method: "POST",
      path: "/api/imports/31/remove-rows",
      body: { seen: "t1", add_back: [] },
    });
    expect(await screen.findByText(a.saved.removed)).toBeInTheDocument();
    expect(confirm).not.toHaveBeenCalled();
    confirm.mockRestore();
  });

  it("can be thought over again", async () => {
    renderWithProviders(<AddedBatchesSection />);
    fireEvent.click(await screen.findByRole("button", { name: /^Remove these rows/ }));
    fireEvent.click(await screen.findByRole("button", { name: a.saved.keep }));
    expect(screen.getByRole("button", { name: /^Remove these rows/ })).toBeInTheDocument();
    expect(calls).toEqual([]);
  });

  it("names the batches that need the days these rows cover", async () => {
    removal = removalOf({
      period_from: "2026-02-01",
      period_to: "2026-04-30",
      needed_by: [
        { import_id: 40, source: "Quarterly letter", rows: 2 },
        { import_id: 41, source: "Another letter", rows: 1 },
      ],
    });
    renderWithProviders(<AddedBatchesSection />);
    fireEvent.click(await screen.findByRole("button", { name: /^Remove these rows/ }));
    expect(
      await screen.findByText(
        "Other rows need the days these rows cover, so those days stay counted as covered: \u2068Quarterly letter\u2069 (2 rows), \u2068Another letter\u2069 (one row).",
      ),
    ).toBeInTheDocument();
  });

  it("offers to add back rows that were left out as the same as these, ticked by default", async () => {
    removal = removalOf({
      left_elsewhere: [
        {
          import_id: 50,
          source: "Monthly mail",
          number: 4,
          same_as: 4,
          day: "2026-03-05",
          action: "deposit",
          currency: "ILS",
          amount: "120",
          may_add: true,
        },
        {
          import_id: 51,
          source: "Old mail",
          number: 2,
          same_as: 2,
          day: "2026-03-06",
          action: "withdrawal",
          currency: "ILS",
          amount: "80",
          may_add: false,
        },
      ],
    });
    renderWithProviders(<AddedBatchesSection />);
    fireEvent.click(await screen.findByRole("button", { name: /^Remove these rows/ }));
    const add = await screen.findByRole("checkbox", { name: a.saved.addBack });
    expect(add).toBeChecked();
    expect(screen.getAllByRole("checkbox")).toHaveLength(1);
    expect(screen.getByText(a.saved.cannotAdd)).toBeInTheDocument();
    expect(
      screen.getByText(/Monthly mail\u2069, row 4 \(Deposit, .*120.* on 05\/03\/2026\)/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Yes, remove 3 rows" }));
    await waitFor(() => {
      expect(calls).toHaveLength(1);
    });
    expect(calls[0]?.body).toEqual({ seen: "t1", add_back: [{ import_id: 50, number: 4 }] });
  });

  it("adds back one of the rows that are the same movement, and a conversion whole", async () => {
    const left = (import_id: number, number: number, action: string) => ({
      import_id,
      source: `Letter ${String(import_id)}`,
      number,
      same_as: number,
      day: "2026-03-05",
      action,
      currency: "ILS",
      amount: "120",
      may_add: true,
    });
    removal = removalOf({
      left_elsewhere: [
        left(50, 1, "conversion_out"),
        left(50, 2, "conversion_in"),
        left(51, 1, "conversion_out"),
        left(51, 2, "conversion_in"),
        left(51, 3, "deposit"),
      ],
    });
    renderWithProviders(<AddedBatchesSection />);
    fireEvent.click(await screen.findByRole("button", { name: /^Remove these rows/ }));
    await screen.findAllByRole("checkbox");
    const ticks = () => screen.getAllByRole<HTMLInputElement>("checkbox").map((b) => b.checked);
    const click = (n: number) => {
      const box = screen.getAllByRole("checkbox")[n];
      if (box) fireEvent.click(box);
    };
    expect(ticks()).toEqual([true, true, false, false, true]);
    click(2);
    expect(ticks()).toEqual([false, false, true, true, true]);
    click(3);
    expect(ticks()).toEqual([false, false, false, false, true]);
    click(1);
    expect(ticks()).toEqual([true, true, false, false, true]);
  });

  it("takes two equal conversions of one day as two, of which one is added back", async () => {
    const left = (number: number, same_as: number, action: string) => ({
      import_id: 50,
      source: "Letter",
      number,
      same_as,
      day: "2026-03-05",
      action,
      currency: "ILS",
      amount: "120",
      may_add: true,
    });
    removal = removalOf({
      left_elsewhere: [
        left(1, 1, "conversion_out"),
        left(2, 2, "conversion_in"),
        left(3, 1, "conversion_out"),
        left(4, 2, "conversion_in"),
      ],
    });
    renderWithProviders(<AddedBatchesSection />);
    fireEvent.click(await screen.findByRole("button", { name: /^Remove these rows/ }));
    const boxes = await screen.findAllByRole<HTMLInputElement>("checkbox");
    expect(boxes.map((b) => b.checked)).toEqual([true, true, false, false]);
    if (boxes[3]) fireEvent.click(boxes[3]);
    expect(screen.getAllByRole<HTMLInputElement>("checkbox").map((b) => b.checked)).toEqual([
      false,
      false,
      true,
      true,
    ]);
  });

  it("doesn't add back a row that was unticked", async () => {
    removal = removalOf({
      left_elsewhere: [
        {
          import_id: 50,
          source: "Monthly mail",
          number: 4,
          same_as: 4,
          day: "2026-03-05",
          action: "deposit",
          currency: "ILS",
          amount: "120",
          may_add: true,
        },
      ],
    });
    renderWithProviders(<AddedBatchesSection />);
    fireEvent.click(await screen.findByRole("button", { name: /^Remove these rows/ }));
    fireEvent.click(await screen.findByRole("checkbox", { name: a.saved.addBack }));
    fireEvent.click(screen.getByRole("button", { name: "Yes, remove 3 rows" }));
    await waitFor(() => {
      expect(calls).toHaveLength(1);
    });
    expect(calls[0]?.body).toEqual({ seen: "t1", add_back: [] });
  });

  it("reads what removing does again, and says it changed, when the server says so", async () => {
    removeAnswer = json({ code: "preview_changed", message: "", details: {} }, 409);
    renderWithProviders(<AddedBatchesSection />);
    fireEvent.click(await screen.findByRole("button", { name: /^Remove these rows/ }));
    await screen.findByRole("button", { name: "Yes, remove 3 rows" });
    removal = removalOf({ token: "t2", rows: 2 });
    fireEvent.click(screen.getByRole("button", { name: "Yes, remove 3 rows" }));
    expect(await screen.findByText(a.saved.changed)).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Yes, remove 2 rows" })).toBeInTheDocument();
    expect(removalReads).toBe(2);
  });

  it("words other refusals", async () => {
    removeAnswer = json({ code: "no_rows_to_remove", message: "", details: {} }, 409);
    renderWithProviders(<AddedBatchesSection />);
    fireEvent.click(await screen.findByRole("button", { name: /^Remove these rows/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Yes, remove 3 rows" }));
    expect(await screen.findByText(en.data.errors.no_rows_to_remove)).toBeInTheDocument();
  });

  it("has no button for a viewer, or in the demo", async () => {
    role = "view";
    renderWithProviders(<AddedBatchesSection />);
    expect(await screen.findByText(a.saved.title)).toBeInTheDocument();
    expect(within(screen.getByRole("listitem")).queryByRole("button")).toBeNull();
    cleanup();
    role = "manage";
    demo = true;
    window.localStorage.setItem(PORTFOLIO_KEY, "demo");
    renderWithProviders(<AddedBatchesSection />);
    expect(await screen.findByText(a.saved.title)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });
});
