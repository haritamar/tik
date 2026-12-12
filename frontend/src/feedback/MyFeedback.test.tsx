import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../i18n/en.json";
import he from "../i18n/he.json";
import { renderWithProviders } from "../testing/fakeApi";
import { MyFeedbackSection } from "./MyFeedback";

// Settings, "Your feedback": each status, plain error kinds, delete only on open items.

const m = en.feedback.mine;

function item(over: Record<string, unknown>) {
  return {
    id: 1,
    created_at: "2026-11-20T08:00:00Z",
    note: "A note",
    status: "open",
    closed_on: null,
    reply: null,
    ...over,
  };
}

let mine: unknown;
let deleted: string[];
let deleteStatus: number;

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  deleted = [];
  deleteStatus = 204;
  mine = { feedback: [], errors: [] };
  vi.stubGlobal(
    "fetch",
    vi.fn((request: Request) => {
      const path = new URL(request.url).pathname;
      if (request.method === "DELETE") {
        deleted.push(path);
        return Promise.resolve(
          deleteStatus === 204
            ? new Response(null, { status: 204 })
            : json({ code: "feedback_not_found", message: "", details: {} }, 404),
        );
      }
      if (path === "/api/feedback/mine")
        return Promise.resolve(mine === "fail" ? json({ code: "x" }, 500) : json(mine));
      if (path === "/api/portfolios") return Promise.resolve(json([]));
      if (path === "/api/me")
        return Promise.resolve(
          json({ id: 1, email: "a@b.c", name: "n", locale: "en", is_local: true, is_admin: true }),
        );
      return Promise.resolve(json({ code: "not_found", message: "", details: {} }, 404));
    }),
  );
  window.localStorage.setItem("tik-language", "en");
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Your feedback", () => {
  it("says when there is nothing yet", async () => {
    renderWithProviders(<MyFeedbackSection />);
    expect(await screen.findByText(m.empty)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: en.feedback.button })).toBeInTheDocument();
  });

  it("shows each status: open, fixed with its date, won't fix with the reply", async () => {
    mine = {
      feedback: [
        item({ id: 3, note: "Still open" }),
        item({ id: 2, note: "Was done", status: "done", closed_on: "2026-11-25" }),
        item({
          id: 1,
          note: "Not doing",
          status: "wont_fix",
          closed_on: "2026-11-26",
          reply: "It is by design",
        }),
      ],
      errors: [],
    };
    renderWithProviders(<MyFeedbackSection />);
    const open = (await screen.findByText("Still open")).closest("li") as HTMLElement;
    expect(open).toHaveTextContent(m.status.open);
    expect(open).toHaveTextContent("20/11/2026");
    const done = screen.getByText("Was done").closest("li") as HTMLElement;
    expect(done).toHaveTextContent(m.status.done);
    expect(done).toHaveTextContent("25/11/2026");
    const wont = screen.getByText("Not doing").closest("li") as HTMLElement;
    expect(wont).toHaveTextContent(m.status.wont_fix);
    expect(wont).toHaveTextContent(`${m.reply} It is by design`);
    expect(done).not.toHaveTextContent(m.reply);
  });

  it("offers delete on open items only, and takes the note back", async () => {
    mine = {
      feedback: [
        item({ id: 3, note: "Still open" }),
        item({ id: 2, note: "Was done", status: "done", closed_on: "2026-11-25" }),
        item({
          id: 1,
          note: "Not doing",
          status: "wont_fix",
          reply: "No",
          closed_on: "2026-11-26",
        }),
      ],
      errors: [],
    };
    renderWithProviders(<MyFeedbackSection />);
    await screen.findByText("Still open");
    const buttons = screen.getAllByRole("button", { name: /Delete the note/ });
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0] as HTMLElement);
    await waitFor(() => {
      expect(deleted).toEqual(["/api/feedback/3"]);
    });
  });

  it("says when a delete failed", async () => {
    deleteStatus = 404;
    mine = { feedback: [item({ id: 3, note: "Still open" })], errors: [] };
    renderWithProviders(<MyFeedbackSection />);
    fireEvent.click(await screen.findByRole("button", { name: /Delete the note/ }));
    expect(await screen.findByText(m.deleteFailed)).toBeInTheDocument();
  });

  it("shows errors as plain kinds, with 'fixed, try again' once fixed", async () => {
    const error = (id: number, kind: string, status: string) => ({
      id,
      kind,
      status,
      first_seen: "2026-11-20T08:00:00Z",
      last_seen: "2026-11-21T08:00:00Z",
      closed_on: status === "done" ? "2026-11-24" : null,
    });
    mine = {
      feedback: [],
      errors: [
        error(1, "import_read", "open"),
        error(2, "import_parse", "done"),
        error(3, "fetch_failed", "wont_fix"),
      ],
    };
    renderWithProviders(<MyFeedbackSection />);
    const unread = (await screen.findByText(m.errors.import_read)).closest("li") as HTMLElement;
    expect(unread).not.toHaveTextContent(m.errorFixed);
    expect(unread).toHaveTextContent("21/11/2026");
    const parse = screen.getByText(new RegExp(m.errors.import_parse)).closest("li") as HTMLElement;
    expect(within(parse).getByText(new RegExp(m.errorFixed))).toBeInTheDocument();
    const wont = screen.getByText(new RegExp(m.errors.fetch_failed)).closest("li") as HTMLElement;
    expect(wont).toHaveTextContent(m.status.wont_fix);
    expect(screen.queryByText(m.empty)).toBeNull();
  });

  it("has a sentence, in both languages, for every kind of error", () => {
    const kinds = [
      "import_read",
      "import_parse",
      "import_commit",
      "server_error",
      "rebuild_failed",
      "fetch_failed",
      "price_file_failed",
      "client_crash",
    ];
    expect(Object.keys(en.feedback.mine.errors).sort()).toEqual([...kinds].sort());
    expect(Object.keys(he.feedback.mine.errors).sort()).toEqual([...kinds].sort());
  });

  it("offers to try again when the list can't be loaded", async () => {
    mine = "fail";
    renderWithProviders(<MyFeedbackSection />);
    expect(await screen.findByRole("alert")).toBeInTheDocument();
  });
});
