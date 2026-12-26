import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../../i18n/en.json";
import he from "../../i18n/he.json";
import { renderWithProviders } from "../../testing/fakeApi";
import { type Import } from "./dataApi";
import { ImportCard } from "./ImportCard";
import { actionQuestionId } from "./Questions";
import {
  account,
  addedBatch,
  addedRow,
  diff,
  staged,
  stagedBatch,
  stagedMortgage,
  stagedSales,
  stagedValues,
} from "./testFixtures";

// What the card says beside a disabled "Confirm and save", against a stubbed API (invented values).

type Preview = NonNullable<Import["preview"]>;
const w = en.data.import;

const conflict = (code: string, params: Record<string, string | number> = {}) => ({
  code,
  params,
  text: code,
});
const blockedBy = (...conflicts: ReturnType<typeof conflict>[]): Partial<Preview> => ({
  ready: false,
  conflicts,
  blockers: conflicts.map((c) => c.text),
});

function open(imp: Import, canManage = true) {
  vi.stubGlobal(
    "fetch",
    vi.fn((req: Request) => {
      const path = new URL(req.url).pathname;
      const body =
        path === "/api/portfolios"
          ? [{ id: 1, name: "Mine", locale: "en", role: "manage", is_demo: false }]
          : path === "/api/accounts"
            ? [account(7)]
            : path === `/api/imports/${String(imp.id)}`
              ? imp
              : null;
      return Promise.resolve(
        new Response(JSON.stringify(body ?? { code: "not_found", message: "", details: {} }), {
          status: body === null ? 404 : 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    }),
  );
  return renderWithProviders(
    <ImportCard imp={imp} canManage={canManage} onCommitted={() => undefined} />,
  );
}

const line = (words = w) => screen.findByRole("group", { name: words.needed.label });
const scrolled = vi.fn();

/** Presses the line's link, and gives what it moved to. */
async function follow(): Promise<HTMLElement> {
  scrolled.mockClear();
  fireEvent.click(within(await line()).getByRole("link"));
  const target = document.activeElement as HTMLElement;
  expect(scrolled.mock.contexts).toEqual([target]);
  return target;
}

describe("beside a disabled Confirm and save", () => {
  beforeEach(() => {
    window.localStorage.setItem("tik-language", "en");
    Element.prototype.scrollIntoView = scrolled;
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it.each([
    ["en", en],
    ["he", he],
  ] as const)("says the one conflict of a card whose steps are done (%s)", async (lang, words) => {
    window.localStorage.setItem("tik-language", lang);
    open(staged({}, blockedBy(conflict("covered_by_report", { file_name: "a.pdf" }))));
    const said = await line(words.data.import);
    expect(said).toHaveTextContent(words.notes.covered_by_report.replace("{{file_name}}", "a.pdf"));
    expect(screen.getByRole("button", { name: words.data.import.confirm })).toBeDisabled();
    fireEvent.click(within(said).getByRole("link", { name: words.data.import.needed.to }));
    // A file's rows aren't listed: it moves to where the card says it.
    expect(document.activeElement).toHaveTextContent(/a\.pdf/);
    expect(said).not.toContainElement(document.activeElement as HTMLElement);
  });

  it.each([
    ["en", en, en.data.import.needed.several_other.replace("{{count}}", "2")],
    ["he", he, he.data.import.needed.several_two],
  ] as const)("counts several, and goes to the first (%s)", async (lang, words, count) => {
    window.localStorage.setItem("tik-language", lang);
    open(
      stagedBatch(
        addedBatch(),
        {},
        blockedBy(
          conflict("added_rows_in_report", { rows: "2" }),
          conflict("added_rows_unclear", { rows: "1" }),
        ),
      ),
    );
    const said = await line(words.data.import);
    expect(said).toHaveTextContent(count);
    fireEvent.click(within(said).getByRole("link", { name: words.data.import.needed.toFirst }));
    expect(document.activeElement).toHaveTextContent(
      words.notes.added_rows_in_report.replace("{{rows}}", "2"),
    );
  });

  it("goes to the first row, value or sale that the conflict names", async () => {
    open(
      stagedBatch(
        addedBatch(),
        {},
        blockedBy(conflict("property_rows_early", { rows: "2", start: "2026-02-11" })),
      ),
    );
    expect(await line()).toHaveTextContent("rows 2 are from before that day");
    expect(await follow()).toBe(await screen.findByRole("listitem", { name: "Row 2" }));
    cleanup();
    open(stagedValues([{}, {}], blockedBy(conflict("values_before_purchase", { rows: "2" }))));
    expect(await follow()).toBe(screen.getByRole("listitem", { name: "Value 2" }));
    cleanup();
    open(stagedSales([{}, {}, {}], {}, blockedBy(conflict("sales_unclear", { rows: "3" }))));
    expect(await follow()).toBe(screen.getByRole("listitem", { name: "Sale 3" }));
  });

  it("never folds a row that the conflict names", async () => {
    const rows = Array.from({ length: 60 }, (_, i) => addedRow(i + 1));
    open(
      stagedBatch(
        addedBatch({ rows }),
        {},
        blockedBy(conflict("added_rows_in_report", { rows: "58" })),
      ),
    );
    const row = await screen.findByRole("listitem", { name: "Row 58" });
    expect(screen.queryByRole("listitem", { name: "Row 57" })).toBeNull();
    expect(await follow()).toBe(row);
  });

  it("goes to the totals, to what is asked of the sales, and to a mortgage's conflict", async () => {
    const totals = [{ what: "buy", currency: "ILS", stated: "100", found: "110", differs: true }];
    open(
      stagedBatch(
        addedBatch({ totals, totals_key: "k" }),
        {},
        blockedBy(conflict("added_totals_differ", { count: 1 })),
      ),
    );
    expect(await follow()).toBe(screen.getByRole("group", { name: en.data.added.totalsTitle }));
    cleanup();
    const sales = stagedSales(
      [{}, {}, {}],
      {},
      blockedBy(conflict("sales_unanswered", { rows: "1" })),
    );
    sales.preview?.sales?.comparison?.checks.push({
      key: "area:0",
      code: "area",
      sale: 0,
      other: null,
      low: null,
      high: null,
      asks: true,
    });
    open(sales);
    expect(await follow()).toBe(screen.getByRole("group", { name: en.data.addedSales.ask }));
    cleanup();
    open(stagedMortgage({}, blockedBy(conflict("prepared_mortgage_unclear"))));
    expect(await follow()).toHaveTextContent(en.notes.prepared_mortgage_unclear);
  });

  it("says which step is still asked, and goes to it", async () => {
    const holdings = { report_kind: "holdings", period_from: null, period_to: null } as const;
    const question: Preview["account_question"] = {
      decision: "choose",
      suggested_account_id: null,
      candidates: [],
      may_create: false,
      default_name: "",
      needs_kind: false,
      number: null,
    };
    const waits = { ready: false, diff: null, blockers: ["x"] };
    for (const [imp, words, step] of [
      [staged({ account_id: null }, waits), w.needed.account, w.step.account],
      [
        staged({ account_id: null }, { ...waits, account_question: question }),
        w.needed.property,
        w.step.account,
      ],
      [staged({ period_source: "suggested" }), w.needed.period, w.step.period],
      [staged({ ...holdings, as_of: null }, waits), w.needed.asOf, w.step.asOf],
      [
        staged({}, { ready: false, diff: diff({ removed: 8, warning: true }) }),
        w.needed.removals,
        w.step.removals,
      ],
    ] as const) {
      open(imp);
      expect(await line()).toHaveTextContent(words);
      const target = await follow();
      expect(target).toHaveAttribute("aria-current", "step");
      expect(target).toHaveTextContent(step);
      cleanup();
    }
  });

  it("goes to the question about unknown actions, or to the step while it isn't drawn", async () => {
    const imp = staged(
      {},
      {
        ready: false,
        unknown_actions: [{ raw_action: "x", description: null }],
        blockers: ["x"],
      },
    );
    open(imp);
    expect(await line()).toHaveTextContent(w.needed.actions);
    expect(await follow()).toHaveTextContent(w.step.actions);
    const question = document.createElement("div");
    question.id = actionQuestionId(imp.id);
    question.tabIndex = -1;
    document.body.append(question);
    expect(await follow()).toBe(question);
    question.remove();
  });

  it("says nothing when the file can be saved, or to who can't save it", async () => {
    open(staged());
    expect(await screen.findByRole("button", { name: w.confirm })).toBeEnabled();
    expect(screen.queryByRole("group", { name: w.needed.label })).toBeNull();
    cleanup();
    open(staged({}, blockedBy(conflict("covered_by_report", { file_name: "a.pdf" }))), false);
    expect(await screen.findByText(/a\.pdf/)).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: w.needed.label })).toBeNull();
  });
});
