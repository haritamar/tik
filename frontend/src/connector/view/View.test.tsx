import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../../i18n/en.json";
import he from "../../i18n/he.json";
import { type RowsAnswer, type RowsView } from "./answer";
import { connect } from "./host";
import sample from "./sample.json";
import { FOLDED, OPENS_MS } from "./StagedRows";
import { View } from "./View";

// The view of staged rows inside an assistant's chat, against a stand-in for the assistant's side
// of MCP Apps. Invented values.

type Message = Record<string, unknown> & { id?: number; method?: string };

const words = en.connector.preview;
const answer = sample as unknown as RowsAnswer;
const own = sample._meta["tik/rows"] as unknown as RowsView;

/** An assistant that holds the view: what the view sent it, and what it says. */
function assistant(locale = "en-US") {
  const sent: Message[] = [];
  const holder = { postMessage: (message: Message) => sent.push(message) };
  let listener: (event: MessageEvent) => void = () => undefined;
  let resized: () => void = () => undefined;
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback: () => void) {
        resized = callback;
      }
      observe() {
        resized();
      }
      disconnect() {
        resized = () => undefined;
      }
    },
  );
  const removed = vi.fn();
  const host = connect(
    {
      parent: holder,
      navigator: { language: locale },
      matchMedia: () => ({ matches: false }),
      document,
      addEventListener: (_: string, heard: typeof listener) => (listener = heard),
      removeEventListener: removed,
    } as unknown as Window,
    "1",
  );
  const say = (message: object, source: unknown = holder) => {
    act(() => {
      listener({ source, data: { jsonrpc: "2.0", ...message } } as MessageEvent);
    });
  };
  render(<View host={host} env="test" />);
  return {
    host,
    sent,
    say,
    removed,
    greet: async (hostContext: object = {}) => {
      say({ id: 1, result: { protocolVersion: "2026-01-26", hostContext } });
      await act(async () => {
        await Promise.resolve();
      });
    },
    result: (params: object) => {
      say({ method: "ui/notifications/tool-result", params });
    },
  };
}

function withView(over: Partial<RowsView>, said: object = {}): object {
  return {
    structuredContent: { ...answer.structuredContent, ...said },
    _meta: { "tik/rows": { ...own, ...over } },
  };
}

beforeEach(() => {
  window.localStorage.clear();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("the view of staged rows", () => {
  it("shows each row with its words, what is asked, the notes and the totals", async () => {
    const a = assistant();
    expect(screen.getByRole("status")).toHaveTextContent(words.sending);
    await a.greet({ theme: "dark", locale: "en-GB" });
    a.result(answer);
    expect(screen.getByRole("heading")).toHaveTextContent("5 rows for ⁨Orchard Street 5⁩");
    expect(screen.getByText("Manager's statement of March")).toBeInTheDocument();
    expect(screen.getByText(words.waiting)).toBeInTheDocument();
    const table = screen.getByRole("table", { name: en.data.added.rowsTitle });
    const [, first, second, third] = within(table).getAllByRole("rowgroup");
    if (!first || !second || !third) throw new Error("three rows");
    expect(first).toHaveTextContent("01/03/2025");
    expect(first).toHaveTextContent("Rent");
    expect(first).toHaveTextContent("5,000");
    expect(first).toHaveTextContent("Through: the manager");
    expect(first).toHaveTextContent("01/03 Rent for March 5,000.00");
    // The assistant's words are text, never markup.
    expect(second).toHaveTextContent("<b>05/03</b>");
    expect(second).toHaveTextContent("Note: kitchen tap");
    expect(second).toHaveTextContent(words.alike);
    expect(second).toHaveTextContent(`04/03/2025 · Repair · ₪450.00 (${words.where.saved})`);
    expect(third).toHaveTextContent(`${en.data.added.notReadMark}: Amount`);
    expect(first).not.toHaveTextContent(words.alike);
    expect(screen.getByText(/^Rows 3 have a figure/)).toBeInTheDocument();
    expect(screen.getByText(words.notes.compared_in_tik)).toBeInTheDocument();
    expect(screen.getByText(/^All money in: the document says/)).toHaveTextContent("5,200");
    expect(screen.getByText(words.moreRows_other.replace("{{count}}", "2"))).toBeInTheDocument();
    expect(document.documentElement).toHaveAttribute("data-mantine-color-scheme", "dark");
    // Nothing here can save or change anything.
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual([words.open]);
  });

  it("is in the person's own language, also when the assistant is in another", async () => {
    const a = assistant();
    await a.greet({ locale: "en-US" });
    a.result(withView({ language: "he" }));
    expect(screen.getByRole("button", { name: he.connector.preview.open })).toBeInTheDocument();
    expect(screen.getByText(he.connector.preview.notes.compared_in_tik)).toBeInTheDocument();
    expect(document.documentElement).toHaveAttribute("dir", "rtl");
  });

  it("shows units, a price, a fee and a security, and a row with next to nothing", async () => {
    const a = assistant();
    await a.greet();
    const buy = {
      number: 1, day: "2025-02-12", action: "buy", security: "1111", name: "Invented Ltd",
      quantity: "10", price: "15", amount: "150", currency: "USD", fee: "1.5", tax: "0.5",
    }; // prettier-ignore
    a.result(
      withView(
        { of_property: false, rows: [buy, { number: 2, amount: "7", unclear: ["date"] }] },
        {
          asked_about: [
            {
              row: 1, where: "waiting", day: "2025-02-13", action: "BUY", property_item: null,
              security: "1111", units: "10", amount: "150", currency: "USD",
            },
            { ...answer.structuredContent.asked_about[0], row: 9 },
          ],
          asked_about_more: 3,
        },
      ),
    ); // prettier-ignore
    const [, first, second] = screen.getAllByRole("rowgroup");
    expect(first).toHaveTextContent("Buy");
    expect(first).toHaveTextContent("Invented Ltd 1111");
    expect(first).toHaveTextContent(/Units: 10 · Price: \$15.* · Fee: \$1\.50? · Tax: \$0\.50?/);
    expect(first).toHaveTextContent(words.where.waiting);
    expect(second).toHaveTextContent("Currency: —");
    expect(second).toHaveTextContent("Couldn't be read with confidence: Date");
    // A question about a row that isn't in the table is still said.
    expect(screen.getByText("Row 9")).toBeInTheDocument();
    expect(screen.getByText(words.moreAlike_other.replace("{{count}}", "3"))).toBeInTheDocument();
  });

  it("folds a long table, and never a row that asks something", async () => {
    const a = assistant();
    await a.greet();
    const rows = Array.from({ length: FOLDED + 5 }, (_, i) => ({ number: i + 1 }));
    rows[FOLDED + 2] = { number: FOLDED + 3, unclear: ["amount"] } as (typeof rows)[number];
    a.result(withView({ rows, more_rows: 0 }));
    expect(screen.getAllByRole("rowgroup")).toHaveLength(1 + FOLDED + 1);
    fireEvent.click(
      screen.getByRole("button", {
        name: en.data.added.showAll.replace("{{count}}", String(rows.length)),
      }),
    );
    expect(screen.getAllByRole("rowgroup")).toHaveLength(1 + rows.length);
    fireEvent.click(screen.getByRole("button", { name: en.data.added.showFewer }));
    expect(screen.getAllByRole("rowgroup")).toHaveLength(1 + FOLDED + 1);
  });

  it("says what it can when the assistant drops the view's own part", async () => {
    const a = assistant();
    await a.greet({ locale: "he-IL" });
    a.result({ structuredContent: answer.structuredContent });
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getByText(he.connector.preview.noRows)).toBeInTheDocument();
    expect(screen.getByText("tik's own words")).toBeInTheDocument();
    expect(screen.getByText("שורה 2")).toBeInTheDocument();
  });

  it("says that the same rows were sent before", async () => {
    const a = assistant();
    await a.greet();
    a.result(withView({}, { status: "already_saved" }));
    expect(screen.getByText(words.already_saved)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: words.openSaved })).toBeInTheDocument();
  });

  it("opens the file in tik through the assistant, or gives the address", async () => {
    const a = assistant();
    await a.greet();
    a.result(answer);
    const press = async (answered: object) => {
      fireEvent.click(screen.getByRole("button", { name: words.open }));
      const asked = a.sent.at(-1);
      expect(asked).toMatchObject({
        method: "ui/open-link",
        params: { url: "https://tik.example/#/data?portfolio=7&file=12" },
      });
      a.say({ id: asked?.id, ...answered });
      await act(async () => {
        await Promise.resolve();
      });
    };
    await press({ error: { code: -32000, message: "denied" } });
    expect(screen.getByRole("alert")).toHaveTextContent(answer.structuredContent.approve_at);
    await press({ result: {} });
    expect(screen.queryByRole("alert")).toBeNull();
    await press({ result: { isError: true } });
    expect(screen.getByRole("alert")).toBeInTheDocument();
  });

  it("gives the address when the assistant doesn't answer, until it does", async () => {
    const a = assistant();
    await a.greet();
    a.result(answer);
    vi.useFakeTimers();
    fireEvent.click(screen.getByRole("button", { name: words.open }));
    act(() => {
      vi.advanceTimersByTime(OPENS_MS - 1);
    });
    expect(screen.queryByRole("alert")).toBeNull();
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(screen.getByRole("alert")).toHaveTextContent(answer.structuredContent.approve_at);
    a.say({ id: a.sent.at(-1)?.id, result: {} });
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.queryByRole("alert")).toBeNull();
    // Pressed twice, the first never answered: the second's answer counts.
    fireEvent.click(screen.getByRole("button", { name: words.open }));
    fireEvent.click(screen.getByRole("button", { name: words.open }));
    a.say({ id: a.sent.at(-1)?.id, result: {} });
    await act(async () => {
      await Promise.resolve();
      vi.advanceTimersByTime(2 * OPENS_MS);
    });
    expect(screen.queryByRole("alert")).toBeNull();
    vi.useRealTimers();
  });

  it.each([
    ["ui/notifications/tool-result", { isError: true, content: [] }, words.refused],
    ["ui/notifications/tool-result", { structuredContent: { other: 1 } }, words.stopped],
    ["ui/notifications/tool-cancelled", { reason: "stopped" }, words.stopped],
  ])("says when no rows came: %s %j", async (method, params, said) => {
    const a = assistant();
    await a.greet();
    a.say({ method, params });
    expect(screen.getByRole("status")).toHaveTextContent(said);
    expect(screen.queryByRole("button")).toBeNull();
  });
});

describe("the view's side of MCP Apps", () => {
  it("says hello first, and what size it is once it was greeted", async () => {
    const a = assistant();
    expect(a.sent).toEqual([
      {
        jsonrpc: "2.0",
        id: 1,
        method: "ui/initialize",
        params: {
          appInfo: { name: "tik", version: "1" },
          appCapabilities: { availableDisplayModes: ["inline"] },
          protocolVersion: "2026-01-26",
        },
      },
    ]);
    await a.greet();
    expect(a.sent.slice(1).map((m) => m.method)).toEqual([
      "ui/notifications/initialized",
      "ui/notifications/size-changed",
    ]);
  });

  it("reads messages of the page that holds it only", async () => {
    const a = assistant();
    await a.greet();
    a.say({ method: "ui/notifications/tool-result", params: answer }, window);
    a.say({ jsonrpc: "1.0", method: "ui/notifications/tool-result", params: answer });
    expect(screen.getByRole("status")).toHaveTextContent(words.sending);
  });

  it("answers what it is asked, and follows the assistant's theme and language", async () => {
    const a = assistant();
    await a.greet({ theme: "light" });
    a.say({ id: "x", method: "ping" });
    a.say({ id: 5, method: "ui/resource-teardown", params: { reason: "closed" } });
    a.say({ id: 6, method: "tools/list" });
    a.say({ method: "something/new" });
    expect(a.sent.slice(-3)).toEqual([
      { jsonrpc: "2.0", id: "x", result: {} },
      { jsonrpc: "2.0", id: 5, result: {} },
      { jsonrpc: "2.0", id: 6, error: { code: -32601, message: "Method not found" } },
    ]);
    a.say({ method: "ui/notifications/host-context-changed", params: { theme: "dark" } });
    expect(document.documentElement).toHaveAttribute("data-mantine-color-scheme", "dark");
    a.say({ method: "ui/notifications/host-context-changed", params: { locale: "he" } });
    expect(screen.getByRole("status")).toHaveTextContent(he.connector.preview.sending);
    a.host.close();
    expect(a.removed).toHaveBeenCalled();
  });

  it("stays quiet when the assistant refuses it", async () => {
    const a = assistant("he-IL");
    a.say({ id: 1, error: { code: -32600, message: "no" } });
    await act(async () => {
      await Promise.resolve();
    });
    expect(a.sent).toHaveLength(1);
    expect(screen.getByRole("status")).toHaveTextContent(he.connector.preview.sending);
  });
});
