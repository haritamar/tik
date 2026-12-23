import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import { fakeApi, portfolioRoutes, PORTFOLIOS, renderWithProviders } from "../../testing/fakeApi";
import { staged } from "../dataPage/testFixtures";
import { importCardId, revealLinked, revealStaged, STAGED_ID } from "../dataPage/ui";
import { HomePage } from "./HomePage";

const COUNTS = {
  queued: 0,
  processing: 0,
  ready: 0,
  needs_answer: 0,
  updating: 0,
  failed: 0,
  saving: 0,
};

/** Home with these unfinished files. */
function home(imports: ReturnType<typeof staged>[], over: Record<string, unknown> = {}) {
  fakeApi(
    portfolioRoutes({ "/api/imports/pending": { counts: COUNTS, run: null, imports }, ...over }),
  );
  renderWithProviders(<HomePage />);
}

const notice = () => document.querySelector("[data-fb='staged-notice']");

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
  setCurrentPortfolio(null);
  document.body.replaceChildren();
});

describe("Home's notice of reports waiting for approval", () => {
  it("says a report waits, links to Data and marks its account's line only", async () => {
    home([staged({ account_id: 1 })]);
    const link = await screen.findByRole("link", { name: "לבדיקה ולאישור" });
    expect(link).toHaveAttribute("href", "#/data");
    expect(notice()).toHaveTextContent(
      "דוח חדש מחכה לאישור שלך. המספרים כאן עדיין לא כוללים אותו.",
    );
    const table = await screen.findByRole("region", { name: "פירוט" });
    const line = (await within(table).findByText("Broker A")).closest("tr");
    expect(line).toHaveTextContent("דוח חדש מחכה לאישור");
    fireEvent.click(within(table).getByRole("button", { name: "פתיחת חיסכון פנסיוני" }));
    expect((await within(table).findByText("Pension B")).closest("tr")).not.toHaveTextContent(
      "מחכה לאישור",
    );
  });

  it("counts held files and ones with no account, not files being read, failed or being saved", async () => {
    home([
      staged({ id: 1, account_id: null }),
      staged({ id: 2, account_id: 2 }, { ready: false, blockers: ["x"] }),
      staged({ id: 3, in_run: true }),
      staged({ id: 4, status: "queued", preview: null }),
      staged({ id: 5, status: "failed", preview: null }),
    ]);
    await waitFor(() => {
      expect(notice()).toHaveTextContent("שני דוחות חדשים מחכים לאישור שלך.");
    });
  });

  it("shows on a portfolio with no values yet", async () => {
    home([staged()], {
      "/api/analytics/summary": {
        ...(portfolioRoutes()["/api/analytics/summary"] as object),
        total: null,
        lines: [],
        group_totals: [],
      },
    });
    expect(await screen.findByText(/^עוד אין ערכים/)).toBeInTheDocument();
    await waitFor(() => {
      expect(notice()).not.toBeNull();
    });
  });

  it("tells a viewer without a link, as only a manager can approve", async () => {
    home([staged()], { "/api/portfolios": [{ ...PORTFOLIOS[0], role: "view" }] });
    await waitFor(() => {
      expect(notice()).toHaveTextContent("דוח חדש מחכה לאישור של מי שמנהל את התיק.");
    });
    expect(screen.queryByRole("link", { name: "לבדיקה ולאישור" })).toBeNull();
  });

  it("shows nothing with no staged report", async () => {
    home([]);
    expect(await screen.findByRole("region", { name: "פירוט" })).not.toHaveTextContent(
      "מחכה לאישור",
    );
    expect(notice()).toBeNull();
  });
});

describe("revealStaged", () => {
  function box() {
    const el = document.createElement("div");
    el.id = STAGED_ID;
    el.tabIndex = -1;
    const scroll = vi.fn();
    el.scrollIntoView = scroll;
    document.body.append(el);
    return { el, scroll };
  }

  it("waits for the files to be drawn and the page to settle", () => {
    vi.useFakeTimers();
    let settled = false;
    revealStaged(() => settled);
    vi.advanceTimersByTime(300);
    const { el, scroll } = box();
    vi.advanceTimersByTime(300);
    expect(el).not.toHaveFocus();
    settled = true;
    vi.advanceTimersByTime(100);
    expect(el).toHaveFocus();
    expect(scroll).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(5000);
    expect(scroll).toHaveBeenCalledTimes(1);
  });

  it("goes there after 2 seconds even if something still loads, and gives up with no files", () => {
    vi.useFakeTimers();
    const { el } = box();
    revealStaged(() => false);
    vi.advanceTimersByTime(1900);
    expect(el).not.toHaveFocus();
    vi.advanceTimersByTime(100);
    expect(el).toHaveFocus();
    el.remove();
    revealStaged(() => true);
    vi.advanceTimersByTime(10_000);
    expect(vi.getTimerCount()).toBe(0);
  });
});

describe("revealLinked", () => {
  function card() {
    const el = document.createElement("article");
    el.id = importCardId(7);
    el.tabIndex = -1;
    const scroll = vi.fn();
    el.scrollIntoView = scroll;
    document.body.append(el);
    return { el, scroll };
  }

  it("keeps the card's top in place until the page has settled for a moment", () => {
    vi.useFakeTimers();
    let settled = false;
    revealLinked(7, () => settled);
    vi.advanceTimersByTime(300);
    const { el, scroll } = card();
    vi.advanceTimersByTime(100);
    expect(el).toHaveFocus();
    expect(scroll).toHaveBeenLastCalledWith({ block: "start" });
    vi.advanceTimersByTime(3000);
    expect(scroll.mock.calls.length).toBeGreaterThan(20);
    settled = true;
    vi.advanceTimersByTime(500);
    expect(vi.getTimerCount()).toBe(0);
    el.remove();
  });

  it("leaves the page to a person who scrolls it, and gives up in the end", () => {
    vi.useFakeTimers();
    const { el, scroll } = card();
    revealLinked(7, () => false);
    vi.advanceTimersByTime(200);
    const before = scroll.mock.calls.length;
    window.dispatchEvent(new Event("wheel"));
    vi.advanceTimersByTime(1000);
    expect(scroll).toHaveBeenCalledTimes(before);
    revealLinked(7, () => false);
    vi.advanceTimersByTime(11_000);
    expect(vi.getTimerCount()).toBe(0);
    el.remove();
  });
});
