import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../../i18n/en.json";
import he from "../../i18n/he.json";
import { renderWithProviders } from "../../testing/fakeApi";
import { type Import, type Proposal } from "./dataApi";
import { ImportCard } from "./ImportCard";
import { account, addedBatch, addedRow, alike, staged, stagedBatch } from "./testFixtures";

// The card of rows an assistant prepared, against a stubbed API (English, invented values).

const a = en.data.added;
type Batch = NonNullable<NonNullable<Import["preview"]>["added"]>;

let server: Import;
let role: "manage" | "view";
let commitAnswer: (() => Response) | null = null;
let proposals: Proposal[] = [];
let calls: { method: string; path: string; body: unknown }[];
let patchAnswer: (body: Record<string, unknown>) => Response | null;

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function withRows(imp: Import): Import {
  return imp;
}

function serve() {
  calls = [];
  commitAnswer = null;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (req: Request) => {
      const path = new URL(req.url).pathname;
      if (path === "/api/portfolios")
        return json([{ id: 1, name: "Mine", locale: "en", role, is_demo: false }]);
      if (path === "/api/proposals") return json(proposals);
      if (path === "/api/proposals/approve") {
        calls.push({ method: "POST", path, body: await req.json() });
        return json({ approved: [], not_approved: [{ id: 3, code: "proposal_changed" }] });
      }
      if (path === "/api/accounts") return json([account(7, { display_name: "Brokerage" })]);
      if (path === `/api/imports/${String(server.id)}` && req.method === "GET")
        return json(withRows(server));
      if (path === `/api/imports/${String(server.id)}/added`) {
        const body = (await req.json()) as Record<string, unknown>;
        calls.push({ method: req.method, path, body });
        const refused = patchAnswer(body);
        if (refused) return refused;
        return json(server);
      }
      if (path === `/api/imports/${String(server.id)}` && req.method === "DELETE") {
        calls.push({ method: "DELETE", path, body: null });
        return new Response(null, { status: 204 });
      }
      if (path === `/api/imports/${String(server.id)}/commit`) {
        calls.push({ method: "POST", path, body: await req.json() });
        return commitAnswer?.() ?? json({ ...server, status: "committed" });
      }
      return json({ code: "not_found", message: "", details: {} }, 404);
    }),
  );
}

/** The card as the page's list gives it: a batch without its rows. */
function listed(imp: Import): Import {
  const added = imp.preview?.added;
  if (!added || !imp.preview) return imp;
  return { ...imp, preview: { ...imp.preview, added: { ...added, rows: [] } } };
}

function open(imp: Import, props: { canManage?: boolean; onCommitted?: () => void } = {}) {
  server = imp;
  return renderWithProviders(
    <ImportCard
      imp={listed(imp)}
      canManage={props.canManage ?? true}
      onCommitted={props.onCommitted ?? (() => undefined)}
    />,
  );
}

const rowList = () => screen.getByRole("list", { name: a.rowsTitle });
const rowOf = (n: number) => screen.getByRole("listitem", { name: `Row ${String(n)}` });

describe("the card of rows an assistant prepared", () => {
  beforeEach(() => {
    window.localStorage.setItem("tik-language", "en");
    role = "manage";
    patchAnswer = () => null;
    serve();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("is titled by its source and the assistant, and shows each row with the words it came from", async () => {
    open(
      stagedBatch(
        addedBatch({
          rows: [
            addedRow(1, { source_text: "BUY 10 INVENTED 5.5", note: "first lot" }),
            addedRow(2, { counts_as: "correction", through: "owner" }),
          ],
        }),
      ),
    );
    expect(screen.getByText("Broker statement, email of 03/02")).toBeInTheDocument();
    expect(screen.getByText("Prepared by Helper")).toBeInTheDocument();
    expect(screen.queryByText("added-0123456789ab.json")).toBeNull();
    const first = await screen.findByRole("listitem", { name: "Row 1" });
    expect(within(first).getByText("BUY 10 INVENTED 5.5")).toBeInTheDocument();
    expect(within(first).getByText(a.fromDocument)).toBeInTheDocument();
    expect(within(first).getByText("03/02/2026")).toBeInTheDocument();
    expect(within(first).getByText("Buy")).toBeInTheDocument();
    expect(within(first).getByText("first lot")).toBeInTheDocument();
    expect(within(first).getByText(a.countsAsHistory)).toBeInTheDocument();
    expect(within(rowOf(2)).getByText(a.countsAsCorrection)).toBeInTheDocument();
    expect(within(rowOf(2)).getByText(a.through.owner)).toBeInTheDocument();
    expect(screen.getByText(a.correctLine)).toBeInTheDocument();
  });

  it("names a property's rows by what they are, and whose hands the money went through", async () => {
    open(
      stagedBatch(
        addedBatch({
          rows: [
            addedRow(1, { action: "withdrawal", through: null }),
            addedRow(2, { action: "purchase_payment", through: "mortgage" }),
            addedRow(3, { action: "repair", through: null, unclear: ["through"] }),
          ],
          totals: [
            { what: "rent", currency: "ILS", stated: "4000", found: "4000", differs: false },
            { what: "payout", currency: "ILS", stated: "3680", found: "3680", differs: false },
          ],
        }),
        { institution: "manual" },
      ),
    );
    const items = en.data.propertyItems;
    const first = await screen.findByRole("listitem", { name: "Row 1" });
    expect(within(first).getByText(items.withdrawal)).toBeInTheDocument();
    expect(within(first).queryByText(a.countsAsHistory)).toBeNull();
    expect(within(first).queryByText(a.fields.through)).toBeNull();
    expect(within(rowOf(2)).getByText(items.purchase_payment)).toBeInTheDocument();
    expect(within(rowOf(2)).getByText(a.through.mortgage)).toBeInTheDocument();
    expect(within(rowOf(3)).getByText(a.fields.through)).toBeInTheDocument();
    expect(within(rowOf(3)).getByText(a.notReadMark)).toBeInTheDocument();
    expect(screen.getByRole("rowheader", { name: items.rent })).toBeInTheDocument();
    expect(screen.getByRole("rowheader", { name: a.what.payout })).toBeInTheDocument();
  });

  it("says when the assistant has no name", async () => {
    open(stagedBatch(addedBatch({ assistant: null })));
    expect(await screen.findByText(a.preparedByAnon)).toBeInTheDocument();
  });

  it("reads the rows from the import's own request, not the list's", async () => {
    open(stagedBatch(addedBatch()));
    expect(await screen.findByRole("listitem", { name: "Row 1" })).toBeInTheDocument();
    expect(
      vi
        .mocked(fetch)
        .mock.calls.some(([r]) => new URL((r as Request).url).pathname === "/api/imports/21"),
    ).toBe(true);
  });

  it("is never asked for an account or a period, and its dates can't be edited", async () => {
    open(stagedBatch(addedBatch()));
    await screen.findByRole("listitem", { name: "Row 1" });
    expect(screen.queryByText(en.data.import.step.period)).toBeNull();
    expect(screen.queryByText(en.data.import.periodMissing)).toBeNull();
    expect(screen.queryByLabelText(en.data.import.from)).toBeNull();
    expect(screen.queryByText(en.data.import.confirmPeriod)).toBeNull();
    expect(screen.queryByText(en.data.import.isItFrom.replace("{{account}}", "x"))).toBeNull();
    expect(screen.getByText("Brokerage")).toBeInTheDocument();
  });

  it("states the days it covers, and counts them as covered once saved", async () => {
    open(
      stagedBatch(addedBatch(), {
        period_from: "2026-01-01",
        period_to: "2026-01-31",
        period_source: "file",
      }),
    );
    expect(
      await screen.findByText(
        a.covers.replace("{{from}}", "01/01/2026").replace("{{to}}", "31/01/2026"),
      ),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText(en.data.import.from)).toBeNull();
  });

  it("says how many rows the assistant saw and sent, also when equal", async () => {
    open(
      stagedBatch(
        addedBatch({ rows_seen: 2, document_from: "2026-01-01", document_to: "2026-01-31" }),
      ),
    );
    expect(
      await screen.findByText("The assistant saw 2 rows in the document and sent 2."),
    ).toBeInTheDocument();
    expect(screen.getByText("The document is about 01/01/2026–31/01/2026.")).toBeInTheDocument();
  });

  it("marks a field that couldn't be read in words, also when it has no value", async () => {
    open(
      stagedBatch(
        addedBatch({
          rows: [
            addedRow(1, {
              price: null,
              amount: "55",
              unclear: ["price", "quantity"],
              quantity: null,
            }),
          ],
        }),
      ),
    );
    const row = await screen.findByRole("listitem", { name: "Row 1" });
    expect(within(row).getAllByText(a.notReadMark)).toHaveLength(2);
    expect(within(row).getByText(a.fields.price)).toBeInTheDocument();
    expect(within(row).getAllByText("—").length).toBeGreaterThanOrEqual(2);
  });

  it("shows untrusted text as plain text, never markup", async () => {
    open(
      stagedBatch(
        addedBatch({
          source: "<b>bold</b> statement",
          rows: [
            addedRow(1, {
              note: "<img src=x onerror=alert(1)>",
              source_text: "<script>x</script>",
            }),
          ],
        }),
      ),
    );
    const row = await screen.findByRole("listitem", { name: "Row 1" });
    expect(within(row).getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(within(row).getByText("<script>x</script>")).toBeInTheDocument();
    expect(screen.getByText("<b>bold</b> statement")).toBeInTheDocument();
    expect(document.querySelector("img[src='x']")).toBeNull();
  });

  it("leaves a row out, keeps it again, and keeps a left-out row visible with the words", async () => {
    open(stagedBatch(addedBatch({ rows: [addedRow(1), addedRow(2, { left_out: true })] })));
    const second = await screen.findByRole("listitem", { name: "Row 2" });
    expect(within(second).getByText(a.rowLeftOut)).toBeInTheDocument();
    fireEvent.click(within(second).getByRole("button", { name: "Keep this row (row 2)" }));
    await waitFor(() => {
      expect(calls).toHaveLength(1);
    });
    expect(calls[0]).toEqual({
      method: "PATCH",
      path: "/api/imports/21/added",
      body: { answers: [{ rows: [2], answer: "reset" }] },
    });
    fireEvent.click(within(rowOf(1)).getByRole("button", { name: "Leave out row 1" }));
    await waitFor(() => {
      expect(calls).toHaveLength(2);
    });
    expect(calls[1]?.body).toEqual({ answers: [{ rows: [1], answer: "leave_out" }] });
  });

  it("shows a likely duplicate beside the movement, and answers yes or no", async () => {
    open(
      stagedBatch(
        addedBatch({
          rows: [
            addedRow(1, {
              alike: [
                alike("k-saved"),
                alike("k-wait", { where: "waiting", source: "Other statement", number: 3 }),
                alike("k-same", { where: "same_batch", source: "x", number: 1 }),
              ],
            }),
          ],
        }),
      ),
    );
    const row = await screen.findByRole("listitem", { name: "Row 1" });
    expect(within(row).getAllByText(a.alikeTitle)).toHaveLength(3);
    expect(within(row).getByText(/Saved in tik, from/)).toHaveTextContent("bank-statement.xlsx");
    expect(within(row).getByText(/Waiting to be saved, from/)).toHaveTextContent(
      "Other statement, Row 3",
    );
    expect(within(row).getByText("An earlier row of these rows, row 1")).toBeInTheDocument();
    const buttons = within(row).getAllByRole("button", { name: a.yesSame });
    fireEvent.click(buttons[0] as HTMLElement);
    await waitFor(() => {
      expect(calls).toHaveLength(1);
    });
    expect(calls[0]?.body).toEqual({ answers: [{ rows: [1], answer: "same", other: "k-saved" }] });
    fireEvent.click(within(row).getAllByRole("button", { name: a.noDifferent })[1] as HTMLElement);
    await waitFor(() => {
      expect(calls).toHaveLength(2);
    });
    expect(calls[1]?.body).toEqual({
      answers: [{ rows: [1], answer: "different", other: "k-wait" }],
    });
  });

  it("shows what a row was left out as, and an answer that it isn't the same, each with Change answer", async () => {
    open(
      stagedBatch(
        addedBatch({
          rows: [
            addedRow(1, { left_out: true, same_as: alike("k1"), counts_as: null }),
            addedRow(2, { different: [alike("k2", { source: "other.xlsx" })] }),
          ],
        }),
      ),
    );
    const first = await screen.findByRole("listitem", { name: "Row 1" });
    expect(
      within(first).getByText(
        "Left out: the same as the movement from \u2068bank-statement.xlsx\u2069.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(within(first).getByRole("button", { name: a.changeAnswer }));
    await waitFor(() => {
      expect(calls).toHaveLength(1);
    });
    expect(calls[0]?.body).toEqual({ answers: [{ rows: [1], answer: "reset" }] });
    const second = rowOf(2);
    expect(
      within(second).getByText(
        "You said it isn't the same as the movement from \u2068other.xlsx\u2069 on 04/02/2026.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(within(second).getByRole("button", { name: a.changeAnswer }));
    await waitFor(() => {
      expect(calls).toHaveLength(2);
    });
    expect(calls[1]?.body).toEqual({ answers: [{ rows: [2], answer: "reset" }] });
  });

  it("offers to keep or leave out a row that was the same as a movement no longer there", async () => {
    open(stagedBatch(addedBatch({ rows: [addedRow(1, { left_out: true, same_gone: true })] })));
    const row = await screen.findByRole("listitem", { name: "Row 1" });
    expect(within(row).getByText(a.sameGone)).toBeInTheDocument();
    fireEvent.click(within(row).getByRole("button", { name: "Keep this row (row 1)" }));
    await waitFor(() => {
      expect(calls).toHaveLength(1);
    });
    expect(calls[0]?.body).toEqual({ answers: [{ rows: [1], answer: "reset" }] });
    fireEvent.click(within(row).getByRole("button", { name: "Leave out row 1" }));
    await waitFor(() => {
      expect(calls).toHaveLength(2);
    });
    expect(calls[1]?.body).toEqual({ answers: [{ rows: [1], answer: "leave_out" }] });
  });

  it("compares the totals, marks a difference in words, and confirms them", async () => {
    const totals: Batch["totals"] = [
      { what: "buy", currency: "ILS", stated: "110", found: "110", differs: false },
      { what: "money_in", currency: "ILS", stated: "500", found: "400", differs: true },
      { what: "cash_end", currency: "USD", stated: "9", found: null, differs: false },
    ];
    open(stagedBatch(addedBatch({ totals, totals_key: "k-totals" })));
    const table = await screen.findByRole("table");
    expect(within(table).getByText(a.what.money_in)).toBeInTheDocument();
    expect(within(table).getByText(a.totalsDiffer)).toBeInTheDocument();
    expect(within(table).getByText(a.totalsAgree)).toBeInTheDocument();
    expect(within(table).getByText(a.totalsUnchecked)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: a.confirmTotals }));
    await waitFor(() => {
      expect(calls).toHaveLength(1);
    });
    expect(calls[0]?.body).toEqual({ answers: [], confirm_totals: "k-totals" });
  });

  it("says that the totals were confirmed, with no button", async () => {
    const totals: Batch["totals"] = [
      { what: "money_in", currency: "ILS", stated: "500", found: "400", differs: true },
    ];
    open(stagedBatch(addedBatch({ totals, totals_key: "k", totals_confirmed: true })));
    expect(await screen.findByText(a.totalsConfirmed)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: a.confirmTotals })).toBeNull();
  });

  it("folds a long list, but shows the rows far down that need an answer", async () => {
    const rows = Array.from({ length: 60 }, (_, i) =>
      addedRow(i + 1, i === 57 ? { alike: [alike("far")] } : {}),
    );
    open(stagedBatch(addedBatch({ rows })));
    await screen.findByRole("listitem", { name: "Row 1" });
    expect(within(rowList()).getAllByRole("listitem")).toHaveLength(51);
    expect(screen.getByRole("listitem", { name: "Row 58" })).toBeInTheDocument();
    expect(screen.queryByRole("listitem", { name: "Row 55" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show all 60 rows" }));
    expect(within(rowList()).getAllByRole("listitem")).toHaveLength(60);
    fireEvent.click(screen.getByRole("button", { name: a.showFewer }));
    expect(within(rowList()).getAllByRole("listitem")).toHaveLength(51);
  });

  it("shows the existing error text when the answer no longer fits, and reads the card again", async () => {
    patchAnswer = () => json({ code: "preview_changed", message: "", details: {} }, 409);
    open(stagedBatch(addedBatch()));
    const row = await screen.findByRole("listitem", { name: "Row 1" });
    const reads = () =>
      vi
        .mocked(fetch)
        .mock.calls.filter(([r]) => new URL((r as Request).url).pathname === "/api/imports/21")
        .length;
    const before = reads();
    fireEvent.click(within(row).getByRole("button", { name: "Leave out row 1" }));
    expect(await screen.findByText(en.data.errors.preview_changed)).toBeInTheDocument();
    await waitFor(() => {
      expect(reads()).toBeGreaterThan(before);
    });
  });

  it("has no buttons for a viewer", async () => {
    open(
      stagedBatch(
        addedBatch({
          rows: [addedRow(1, { alike: [alike("k")] }), addedRow(2, { left_out: true })],
          totals: [{ what: "buy", currency: "ILS", stated: "1", found: "2", differs: true }],
          totals_key: "k",
        }),
      ),
      { canManage: false },
    );
    await screen.findByRole("listitem", { name: "Row 1" });
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("discards with words that the assistant can send the rows again", async () => {
    open(stagedBatch(addedBatch()));
    await screen.findByRole("listitem", { name: "Row 1" });
    fireEvent.click(screen.getByRole("button", { name: en.data.import.cancel }));
    expect(screen.getByText(a.discardNote)).toBeInTheDocument();
    expect(screen.queryByText(en.data.import.discardNote)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: a.discard }));
    await waitFor(() => {
      expect(calls.some((c) => c.method === "DELETE")).toBe(true);
    });
  });

  it("reads the card again when a save is refused as changed since", async () => {
    commitAnswer = () => json({ code: "preview_changed", message: "", details: {} }, 409);
    open(stagedBatch(addedBatch()));
    await screen.findByRole("listitem", { name: "Row 1" });
    const reads = () =>
      vi
        .mocked(fetch)
        .mock.calls.filter(([r]) => new URL((r as Request).url).pathname === "/api/imports/21")
        .length;
    const before = reads();
    fireEvent.click(screen.getByRole("button", { name: en.data.import.confirm }));
    await waitFor(() => {
      expect(reads()).toBeGreaterThan(before);
    });
  });

  it("saves, and says which document was saved", async () => {
    const onCommitted = vi.fn();
    open(stagedBatch(addedBatch(), {}, { ready: true }), { onCommitted });
    await screen.findByRole("listitem", { name: "Row 1" });
    fireEvent.click(screen.getByRole("button", { name: en.data.import.confirm }));
    await waitFor(() => {
      expect(onCommitted).toHaveBeenCalled();
    });
    expect(onCommitted.mock.calls[0]?.[1]).toBe("Broker statement, email of 03/02");
  });

  it("has wording for every field, action and total in both languages", () => {
    const keys = (o: Record<string, unknown>) => Object.keys(o).sort();
    expect(keys(he.data.added.what)).toEqual(keys(a.what));
    expect(keys(he.data.added.action)).toEqual(keys(a.action));
    expect(keys(he.data.added.fields)).toEqual(keys(a.fields));
    expect(keys(he.data.added.saved)).toEqual(keys(a.saved));
    expect(keys(he.data.added)).toEqual(keys(a));
  });
});

describe("a manual file with rows like ones an assistant added", () => {
  beforeEach(() => {
    window.localStorage.setItem("tik-language", "en");
    role = "manage";
    patchAnswer = () => null;
    serve();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  type FileRow = NonNullable<Import["preview"]>["file_rows"][number];

  const repair = (key: string, day: string, over = {}) =>
    alike(key, {
      day,
      type: "FEE_OTHER",
      raw_action: "manual: repair",
      property_item: "repair",
      security: null,
      quantity: null,
      amount: "-500",
      source: "A bill",
      ...over,
    });

  const fileRow = (number: number, over: Partial<FileRow> = {}): FileRow => ({
    number,
    row: repair("own", "2026-03-20", { source: "home.csv" }),
    alike: [],
    different: [],
    same_as: null,
    same_gone: false,
    ...over,
  });

  const file = (rows: FileRow[]) =>
    staged({ file_name: "home.csv", institution: "manual" }, { file_rows: rows, ready: false });

  async function sent(body: unknown) {
    await waitFor(() => {
      expect(calls.at(-1)?.body).toEqual(body);
    });
  }

  it("asks of each whether it is the same one", async () => {
    open(file([fileRow(7, { alike: [repair("k", "2026-03-10")] })]));
    const row = await screen.findByRole("listitem", { name: "Row 7" });
    expect(row).toHaveTextContent("20/03/2026 · Repair");
    expect(row).toHaveTextContent("10/03/2026 · Repair");
    expect(within(row).getByText(/Saved in tik, from/)).toHaveTextContent("A bill");
    fireEvent.click(within(row).getByRole("button", { name: a.yesSame }));
    await sent({ answers: [{ rows: [7], answer: "same", other: "k" }] });
    await waitFor(() => {
      expect(within(row).getByRole("button", { name: a.noDifferent })).toBeEnabled();
    });
    fireEvent.click(within(row).getByRole("button", { name: a.noDifferent }));
    await sent({ answers: [{ rows: [7], answer: "different", other: "k" }] });
  });

  it("shows the answers, to be changed, and a row whose movement is gone", async () => {
    open(
      file([
        fileRow(7, { same_as: repair("k", "2026-03-10") }),
        fileRow(8, { different: [repair("k", "2026-03-10")] }),
        fileRow(9, { same_gone: true }),
      ]),
    );
    const same = await screen.findByRole("listitem", { name: "Row 7" });
    expect(same).toHaveTextContent(a.rowLeftOut);
    expect(rowOf(8)).toHaveTextContent("You said it isn't the same");
    fireEvent.click(within(rowOf(8)).getByRole("button", { name: a.changeAnswer }));
    await sent({ answers: [{ rows: [8], answer: "reset" }] });
    expect(rowOf(9)).toHaveTextContent(a.sameGone);
    await waitFor(() => {
      expect(within(rowOf(9)).getByRole("button")).toBeEnabled();
    });
    fireEvent.click(within(rowOf(9)).getByRole("button", { name: "Keep this row (row 9)" }));
    await sent({ answers: [{ rows: [9], answer: "reset" }] });
  });

  describe("what an assistant suggests", () => {
    const suggested = (id: number, number: number, other: string, answer: string): Proposal => ({
      id,
      seen: `seen-${String(id)}`,
      mine: true,
      sender: null,
      reason: `Reason ${String(id)}`,
      source: "The bill",
      created_at: "2026-12-01T10:00:00Z",
      answer: { answer, types: [], tags: [] },
      arrivals: [],
      file: {
        import_id: server.id,
        file_name: "home.csv",
        institution: "manual",
        report_kind: "transactions",
        asks: "row_same",
        of_property: false,
        number: null,
        pair: { number, row: repair("own", "2026-03-20"), other: repair(other, "2026-03-10") },
      },
    });
    const pairs = () =>
      file([
        fileRow(7, { alike: [repair("k", "2026-03-10"), repair("l", "2026-03-12")] }),
        fileRow(8, { alike: [repair("k", "2026-03-10")] }),
      ]);
    beforeEach(() => {
      server = pairs();
      proposals = [suggested(3, 7, "l", "same"), suggested(4, 8, "k", "different")];
    });
    afterEach(() => {
      proposals = [];
    });

    it("stands beside its own pair, and is approved there", async () => {
      open(pairs());
      const row = await screen.findByRole("listitem", { name: "Row 7" });
      expect(await within(row).findByText(/Your assistant suggests:/)).toHaveTextContent(a.yesSame);
      expect(row).toHaveTextContent("Reason 3");
      expect(row).toHaveTextContent(en.data.proposals.effects.file_row_same);
      // After the second pair's question, not the first's.
      const [first, second] = within(row).getAllByRole("group");
      const reason = within(row).getByText("Reason 3");
      const after = Node.DOCUMENT_POSITION_FOLLOWING;
      expect((first as HTMLElement).compareDocumentPosition(second as HTMLElement)).toBe(after);
      expect((second as HTMLElement).compareDocumentPosition(reason)).toBe(after);
      expect(rowOf(8)).toHaveTextContent("Reason 4");
      expect(rowOf(8)).toHaveTextContent(`Your assistant suggests: ${a.noDifferent}`);
      fireEvent.click(within(row).getByRole("button", { name: en.data.proposals.approve }));
      await sent({ proposals: [{ id: 3, seen: "seen-3", another: false }] });
      expect(await within(row).findByRole("alert")).toHaveTextContent(
        en.data.errors.proposal_changed,
      );
    });

    it("is shown to someone who only views, with no buttons", async () => {
      role = "view";
      open(pairs(), { canManage: false });
      await screen.findByText("Reason 3");
      expect(within(rowList()).queryAllByRole("button")).toHaveLength(0);
    });
  });

  it("has no buttons for someone who only views", async () => {
    role = "view";
    open(
      file([
        fileRow(7, { alike: [repair("k", "2026-03-10")] }),
        fileRow(8, { same_as: repair("k", "2026-03-10") }),
      ]),
      { canManage: false },
    );
    await screen.findByRole("listitem", { name: "Row 7" });
    expect(within(rowList()).queryAllByRole("button")).toHaveLength(0);
  });
});
