import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { PORTFOLIO_HEADER, setCurrentPortfolio } from "./api/client";
import { App } from "./App";
import { createQueryClient, Providers } from "./app/Providers";
import { PORTFOLIO_KEY } from "./portfolio/PortfolioProvider";
import { media } from "./setupTests";
import { headerFitsOneRow } from "./shell/Shell";

type Portfolio = { id: number; name: string; locale: "he" | "en"; role: "manage" | "view" };

interface Api {
  portfolios: Portfolio[] | "fail";
  /** What the server counted: questions, held files and overdue accounts. */
  questions?: number;
  held_files?: number;
  stale?: number;
  /** How many securities of unknown currency wait for the administrator, and whether this is one. */
  currencies?: number;
  facts?: number;
  suggested?: number;
  admin?: boolean;
}

const requests: Request[] = [];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function serve(apiState: Api) {
  vi.stubGlobal(
    "fetch",
    vi.fn((request: Request) => {
      requests.push(request);
      const path = new URL(request.url).pathname;
      if (path === "/api/portfolios" && request.method === "POST") {
        if (apiState.portfolios === "fail") return Promise.resolve(json({}, 500));
        const created: Portfolio = { id: 9, name: "Kids", locale: "he", role: "manage" };
        if (apiState.portfolios.some((p) => p.name === "Kids")) {
          return Promise.resolve(
            json({ code: "portfolio_exists", message: "x", details: {} }, 409),
          );
        }
        apiState.portfolios = [...apiState.portfolios, created];
        return Promise.resolve(json(created, 201));
      }
      if (path === "/api/portfolios") {
        return Promise.resolve(
          apiState.portfolios === "fail"
            ? json({ code: "internal", message: "x", details: {} }, 500)
            : json(apiState.portfolios),
        );
      }
      if (path === "/api/health/open-counts") {
        return Promise.resolve(
          json({
            questions: apiState.questions ?? 0,
            held_files: apiState.held_files ?? 0,
            stale: apiState.stale ?? 0,
          }),
        );
      }
      if (path === "/api/imports/pending")
        return Promise.resolve(
          json({
            imports: [],
            counts: { queued: 0, processing: 0, ready: 0, needs_answer: 0, updating: 0, failed: 0 },
          }),
        );
      if (path === "/api/me" && apiState.admin !== undefined) {
        return Promise.resolve(
          json({ id: 1, locale: "he", is_local: true, is_admin: apiState.admin }),
        );
      }
      if (path === "/api/admin/security-questions") {
        return Promise.resolve(
          json([
            ...Array.from({ length: apiState.facts ?? 0 }, (_, id) => ({ id, status: "pending" })),
            { id: 99, status: "kept" }, // answered: not counted
          ]),
        );
      }
      if (path === "/api/admin/suggestions") {
        return Promise.resolve(
          json([
            ...Array.from({ length: apiState.suggested ?? 0 }, (_, id) => ({
              id,
              status: "waiting",
            })),
            { id: 99, status: "declined" }, // answered: not counted
          ]),
        );
      }
      if (path === "/api/admin/currency-questions") {
        return Promise.resolve(
          json(
            Array.from({ length: apiState.currencies ?? 0 }, (_, i) => ({
              security_id: i + 1,
              name: "Fund",
            })),
          ),
        );
      }
      return Promise.resolve(json({ code: "not_found", message: "x", details: {} }, 404));
    }),
  );
}

function renderApp(path = "/") {
  window.location.hash = `#${path}`;
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  render(
    <Providers queryClient={client} env="test">
      <App />
    </Providers>,
  );
  return client;
}

const ONE: Portfolio[] = [{ id: 1, name: "Mine", locale: "he", role: "manage" }];
const TWO: Portfolio[] = [...ONE, { id: 2, name: "Second portfolio", locale: "he", role: "view" }];

beforeEach(() => {
  requests.length = 0;
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.location.hash = "";
});

describe("the shell", () => {
  it("shows the Hebrew header and the page, right to left", async () => {
    serve({ portfolios: ONE });
    renderApp();
    const nav = screen.getByRole("navigation", { name: "ניווט ראשי" });
    expect(within(nav).getByRole("link", { name: "סקירה" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(within(nav).getByRole("link", { name: "תשואות" })).toHaveAttribute("href", "#/returns");
    expect(await screen.findByRole("heading", { level: 1, name: "סקירה" })).toBeInTheDocument();
    expect(document.documentElement.dir).toBe("rtl");
    expect(screen.getByRole("link", { name: "הגדרות" })).toHaveAttribute("href", "#/settings");
    expect(screen.getByRole("link", { name: "עדכון נתונים" })).toHaveAttribute("href", "#/data");
  });

  it("switches to English, left to right, and remembers it", async () => {
    serve({ portfolios: ONE });
    renderApp();
    fireEvent.click(screen.getByRole("button", { name: "EN, Switch to English" }));
    expect(await screen.findByRole("link", { name: "Home" })).toBeInTheDocument();
    expect(document.documentElement.dir).toBe("ltr");
    expect(document.documentElement.lang).toBe("en");
    expect(window.localStorage.getItem("tik-language")).toBe("en");
    fireEvent.click(screen.getByRole("button", { name: "עב, מעבר לעברית" }));
    expect(await screen.findByRole("link", { name: "סקירה" })).toBeInTheDocument();
  });

  it("toggles dark and light mode", async () => {
    serve({ portfolios: ONE });
    renderApp();
    fireEvent.click(screen.getByRole("button", { name: "מעבר למצב כהה" }));
    await waitFor(() => {
      expect(document.documentElement).toHaveAttribute("data-mantine-color-scheme", "dark");
    });
    expect(window.localStorage.getItem("tik-color-scheme")).toBe("dark");
    fireEvent.click(screen.getByRole("button", { name: "מעבר למצב בהיר" }));
    await waitFor(() => {
      expect(document.documentElement).toHaveAttribute("data-mantine-color-scheme", "light");
    });
  });

  it("marks the current page from the route, and has a not-found page", async () => {
    serve({ portfolios: ONE });
    renderApp("/costs");
    expect(await screen.findByRole("heading", { name: "עלויות" })).toBeInTheDocument();
    act(() => {
      window.location.hash = "#/nowhere";
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });
    expect(await screen.findByRole("heading", { name: "הדף לא נמצא." })).toBeInTheDocument();
  });
});

describe("the desktop header's layout", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("stays on one row when everything fits", async () => {
    serve({ portfolios: ONE });
    renderApp();
    await screen.findByRole("heading", { level: 1, name: "סקירה" });
    expect(document.querySelector("[data-layout]")).toHaveAttribute("data-layout", "one-row");
  });

  it("gives the navigation its own row when it would not fit, and the header grows", async () => {
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(150);
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(1000);
    serve({ portfolios: TWO });
    renderApp();
    await screen.findByRole("button", { name: "תיק להצגה: Mine" });
    await waitFor(() => {
      expect(document.querySelector("[data-layout]")).toHaveAttribute("data-layout", "two-rows");
    });
    const nav = screen.getByRole("navigation", { name: "ניווט ראשי" });
    expect(within(nav).getAllByRole("link")).toHaveLength(7);
  });

  it("builds its ResizeObserver once, however often it renders", async () => {
    const original = window.ResizeObserver;
    let built = 0;
    window.ResizeObserver = class {
      constructor() {
        built += 1;
      }
      observe() {}
      unobserve() {}
      disconnect() {}
    };
    try {
      serve({ portfolios: ONE });
      renderApp();
      await screen.findByRole("heading", { level: 1, name: "סקירה" });
      const initial = built;
      expect(initial).toBeGreaterThan(0);
      act(() => {
        window.location.hash = "#/returns";
      });
      await screen.findByRole("heading", { level: 1, name: "תשואות" });
      fireEvent.click(screen.getByRole("button", { name: "מעבר למצב כהה" }));
      expect(built).toBe(initial);
    } finally {
      window.ResizeObserver = original;
    }
  });

  it("keeps its controls, and the focus, when it changes between one row and two", async () => {
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(100);
    const width = vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(2000);
    serve({ portfolios: ONE });
    renderApp();
    await screen.findByRole("heading", { level: 1, name: "סקירה" });
    const layout = () => document.querySelector("[data-layout]")?.getAttribute("data-layout");
    const button = screen.getByRole("button", { name: "משוב" });
    const link = within(screen.getByRole("navigation")).getByRole("link", { name: /נתונים/ });
    button.focus();
    expect(layout()).toBe("one-row");
    // A render measures again: the theme toggle is one that changes nothing else here.
    const rerender = () => fireEvent.click(screen.getByRole("button", { name: /^מעבר למצב/ }));
    for (const [px, rows] of [
      [500, "two-rows"],
      [2000, "one-row"],
    ] as const) {
      width.mockReturnValue(px);
      rerender();
      await waitFor(() => {
        expect(layout()).toBe(rows);
      });
      expect(button).toBeInTheDocument();
      expect(link).toBeInTheDocument();
      expect(button).toHaveFocus();
    }
  });

  it("measures the logo, every link with its gaps, and the actions", () => {
    const el = document.createElement("div");
    el.innerHTML =
      "<a data-header-logo></a><nav data-header-nav><a></a><a></a></nav><div data-header-actions></div>";
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(100);
    // 100 logo + 200 links + 4 gap + 100 actions + 48 row gaps = 452, plus 48 padding.
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(500);
    expect(headerFitsOneRow(el)).toBe(true);
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(499);
    expect(headerFitsOneRow(el)).toBe(false);
  });
});

describe("portfolios", () => {
  it("shows the switcher with one portfolio and sends its id", async () => {
    serve({ portfolios: ONE });
    renderApp();
    expect(await screen.findByRole("button", { name: "תיק להצגה: Mine" })).toBeInTheDocument();
    await waitFor(() => {
      expect(requests.some((r) => r.url.endsWith("/api/health/open-counts"))).toBe(true);
    });
    const counts = requests.find((r) => r.url.endsWith("/api/health/open-counts"));
    expect(counts?.headers.get(PORTFOLIO_HEADER)).toBe("1");
  });

  it.each([false, true])(
    "creates another portfolio from the menu, switches to it and opens Data (phone: %s)",
    async (phone) => {
      media.phoneWidth = phone;
      serve({ portfolios: ONE });
      renderApp();
      fireEvent.click(await screen.findByRole("button", { name: "תיק להצגה: Mine" }));
      fireEvent.click(await screen.findByRole("menuitem", { name: "תיק חדש" }));
      const dialog = await screen.findByRole("dialog", { name: "פתיחת תיק" });
      const create = within(dialog).getByRole("button", { name: "יצירת התיק" });
      expect(create).toBeDisabled();
      fireEvent.change(within(dialog).getByLabelText("שם התיק"), { target: { value: " Kids " } });
      fireEvent.click(create);
      expect(await screen.findByRole("button", { name: "תיק להצגה: Kids" })).toBeInTheDocument();
      await waitFor(() => {
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      });
      expect(window.location.hash).toBe("#/data");
      expect(window.localStorage.getItem(PORTFOLIO_KEY)).toBe("9");
      const post = requests.find((r) => r.method === "POST" && r.url.endsWith("/api/portfolios"));
      expect(await post?.clone().json()).toEqual({ name: "Kids", locale: "he" });
      await waitFor(() => {
        expect(requests.some((r) => r.headers.get(PORTFOLIO_HEADER) === "9")).toBe(true);
      });
      // The menu now lists both.
      fireEvent.click(screen.getByRole("button", { name: "תיק להצגה: Kids" }));
      expect(await screen.findByRole("menuitem", { name: "Mine" })).toBeInTheDocument();
      expect(screen.getByRole("menuitem", { name: "Kids" })).toHaveAttribute(
        "aria-current",
        "true",
      );
    },
  );

  it("says when the new portfolio's name is taken, and stays on the shown one", async () => {
    serve({ portfolios: [...ONE, { id: 5, name: "Kids", locale: "he", role: "view" }] });
    renderApp();
    fireEvent.click(await screen.findByRole("button", { name: "תיק להצגה: Mine" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "תיק חדש" }));
    const dialog = await screen.findByRole("dialog", { name: "פתיחת תיק" });
    fireEvent.change(within(dialog).getByLabelText("שם התיק"), { target: { value: "Kids" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "יצירת התיק" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("כבר יש תיק בשם הזה");
    expect(screen.getByRole("button", { name: "תיק להצגה: Mine" })).toBeInTheDocument();
    expect(window.location.hash).not.toBe("#/data");
  });

  it("switches between portfolios, drops the old one's cache and remembers the choice", async () => {
    serve({ portfolios: TWO, questions: 1 });
    const client = renderApp();
    await screen.findByText("פריט אחד דורש תשומת לב בעמוד הנתונים");
    expect(client.getQueryCache().findAll({ queryKey: ["portfolio", 1] })).not.toHaveLength(0);
    const switcher = await screen.findByRole("button", { name: "תיק להצגה: Mine" });
    fireEvent.click(switcher);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Second portfolio" }));
    expect(
      await screen.findByRole("button", { name: "תיק להצגה: Second portfolio" }),
    ).toBeInTheDocument();
    expect(window.localStorage.getItem(PORTFOLIO_KEY)).toBe("2");
    expect(client.getQueryCache().findAll({ queryKey: ["portfolio", 1] })).toHaveLength(0);
    await waitFor(() => {
      expect(requests.some((r) => r.headers.get(PORTFOLIO_HEADER) === "2")).toBe(true);
    });
  });

  it("starts from the remembered portfolio", async () => {
    window.localStorage.setItem(PORTFOLIO_KEY, "2");
    serve({ portfolios: TWO });
    renderApp();
    expect(
      await screen.findByRole("button", { name: "תיק להצגה: Second portfolio" }),
    ).toBeInTheDocument();
  });

  it("says what to do when there is no portfolio yet", async () => {
    serve({ portfolios: [] });
    renderApp();
    expect(
      await screen.findByText("עוד אין תיק. הוסיפו את הדוחות הראשונים בדף הנתונים."),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "לדף הנתונים" })).toHaveAttribute("href", "#/data");
  });

  it("shows an error with a retry when portfolios can't load", async () => {
    serve({ portfolios: "fail" });
    renderApp();
    const retry = await screen.findByRole("button", { name: "ניסיון חוזר" });
    serve({ portfolios: ONE });
    fireEvent.click(retry);
    // The portfolio loaded: the page asks for its own data.
    await waitFor(() => {
      expect(requests.some((r) => r.url.includes("/api/analytics/summary"))).toBe(true);
    });
  });
});

describe("Data's question badge", () => {
  it("shows the server's counts: questions, held files and overdue accounts", async () => {
    serve({ portfolios: ONE, questions: 4, held_files: 3, stale: 1 });
    renderApp();
    expect(await screen.findByText("8 פריטים דורשים תשומת לב בעמוד הנתונים")).toBeInTheDocument();
  });

  it.each([
    // 1 question + 1 held file + 1 overdue account, and the 2 securities with no currency
    // for the administrator, who alone can answer.
    { admin: true, text: "5 פריטים דורשים תשומת לב בעמוד הנתונים" },
    { admin: false, text: "3 פריטים דורשים תשומת לב בעמוד הנתונים" },
  ])("adds unknown currencies and securities (admin: $admin)", async ({ admin, text }) => {
    serve({
      portfolios: ONE,
      questions: 1,
      held_files: 1,
      stale: 1,
      currencies: 1,
      facts: 1,
      admin,
    });
    renderApp();
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(requests.some((r) => r.url.includes("/api/admin/"))).toBe(admin);
  });

  it("asks the server once, not for each list", async () => {
    serve({ portfolios: ONE, questions: 1 });
    renderApp();
    expect(await screen.findByText("פריט אחד דורש תשומת לב בעמוד הנתונים")).toBeInTheDocument();
    const paths = requests.map((r) => new URL(r.url).pathname);
    expect(paths.filter((path) => path === "/api/health/open-counts")).toHaveLength(1);
    // (Home reads /api/health/accounts itself, for the accounts it shows.)
    for (const list of ["quiet", "transfers", "tracks", "closed", "splits"]) {
      expect(paths).not.toContain(`/api/health/${list}`);
    }
    expect(paths).not.toContain("/api/health/same-funds");
    expect(paths).not.toContain("/api/health/kinds");
  });

  it("shows nothing when there are no questions", async () => {
    serve({ portfolios: ONE });
    renderApp();
    await waitFor(() => {
      expect(requests.some((r) => r.url.endsWith("/api/health/open-counts"))).toBe(true);
    });
    expect(screen.queryByText(/תשומת לב בעמוד הנתונים/)).not.toBeInTheDocument();
  });
});

describe("the phone shell", () => {
  beforeEach(() => {
    media.phoneWidth = true;
  });

  it("has bottom tabs and a More sheet that is a dialog", async () => {
    serve({ portfolios: ONE, questions: 2 });
    renderApp();
    const tabs = screen.getByRole("navigation", { name: "ניווט ראשי" });
    expect(within(tabs).getByRole("link", { name: "סקירה" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(within(tabs).queryByRole("link", { name: "עלויות" })).not.toBeInTheDocument();
    expect(await screen.findByText("Mine")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "עדכון" })).toHaveAttribute("href", "#/data");

    const more = within(tabs).getByRole("button", { name: /עוד/ });
    fireEvent.click(more);
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("link", { name: "עלויות" })).toHaveAttribute("href", "#/costs");
    expect(
      await within(dialog).findByText("שני פריטים דורשים תשומת לב בעמוד הנתונים"),
    ).toBeInTheDocument();
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("returns focus to More when the sheet closes", async () => {
    serve({ portfolios: ONE });
    renderApp();
    const more = screen.getByRole("button", { name: /עוד/ });
    more.focus();
    fireEvent.click(more);
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => {
      expect(dialog.contains(document.activeElement)).toBe(true);
    });
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => {
      expect(document.activeElement).toBe(more);
    });
  });

  it("closes the sheet when a page is chosen", async () => {
    serve({ portfolios: ONE });
    renderApp();
    fireEvent.click(screen.getByRole("button", { name: /עוד/ }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("link", { name: "הגדרות" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("shows the switcher in the top bar with several portfolios", async () => {
    serve({ portfolios: TWO });
    renderApp();
    expect(await screen.findByRole("button", { name: "תיק להצגה: Mine" })).toBeInTheDocument();
  });
});
