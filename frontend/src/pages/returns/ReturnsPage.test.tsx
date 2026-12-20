import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { yearsBefore } from "../../analytics/dates";
import { setCurrentPortfolio } from "../../api/client";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { media } from "../../setupTests";
import {
  ACCOUNTS,
  failure,
  fakeApi,
  period,
  portfolioRoutes,
  PROPERTY,
  renderWithProviders,
  requests,
  ret,
  RETURNS,
  SERIES,
} from "../../testing/fakeApi";
import { PORTFOLIOS } from "../../testing/fakeApi";
import { todayIso } from "../transactions/filters";
import { ReturnsPage } from "./ReturnsPage";

function SwitchTo({ id }: { id: number }) {
  const { choose } = usePortfolio();
  return (
    <button
      type="button"
      onClick={() => {
        choose(id);
      }}
    >
      switch
    </button>
  );
}

function visit(search: string) {
  window.history.replaceState(null, "", `/${search}`);
}

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  visit("");
});

describe("Returns", () => {
  it("shows the KPIs, the years and the table, newest year first right to left", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<ReturnsPage />);
    expect(await screen.findByRole("heading", { level: 1, name: "תשואות" })).toBeInTheDocument();
    // Both cards: the yearly rate as the main number, the total since the start beneath it.
    const xirrCard = (await screen.findAllByText("תשואה על הכסף שלך (XIRR)"))[0]?.parentElement;
    expect(xirrCard).toHaveTextContent("+7.0%");
    expect(xirrCard).toHaveTextContent("+90.0% בסך הכול מאז");
    const twrCard = screen.getAllByText("תשואת ההשקעות (TWR)")[0]?.parentElement;
    expect(twrCard).toHaveTextContent("+6.5%");
    expect(twrCard).toHaveTextContent("+84.0% בסך הכול מאז");
    expect(screen.getByText("5.0%")).toBeInTheDocument(); // cumulative inflation
    expect(screen.getAllByText("† כולל חשבון שמחושב עד תאריך מוקדם יותר")).toHaveLength(2);
    // Best full year: 2025's 12%, not the partial 2026.
    expect(screen.getByText("השנה הטובה ביותר (XIRR)").parentElement).toHaveTextContent("+12.0%");

    const bars = screen.getByRole("region", { name: "תשואה לפי שנה" });
    const year = within(bars).getByRole("button", { name: /^2026 עד היום/ });
    fireEvent.focus(year);
    expect(within(bars).getByRole("status")).toHaveTextContent("אינפלציה");
    fireEvent.blur(year);

    const table = screen.getByRole("region", { name: "לפי חשבון ושנה" });
    const heads = within(table)
      .getAllByRole("columnheader")
      .map((h) => h.textContent);
    expect(heads).toEqual([
      "חשבון",
      "כל התקופה",
      "עליות וירידות (תנודתיות)",
      "הירידה הגדולה ביותר",
      "תשואה ליחידת סיכון",
      "2026*",
      "2025*",
    ]);
    expect(within(table).getByText("עד 30/09/2026")).toBeInTheDocument();
  });

  it("says why a home its owner lives in has no return", async () => {
    visit("?scope=real_estate");
    const none = { ...RETURNS, rows: [], all_time: [], properties: [PROPERTY] };
    fakeApi(portfolioRoutes({ "/api/analytics/returns": none }));
    renderWithProviders(<ReturnsPage />);
    expect(await screen.findByText(/לדירת מגורים לא מוצגת תשואה/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: 'נדל"ן' })).toHaveAttribute("aria-pressed", "true");
    expect(requests.some((r) => r.searchParams.get("group") === "real_estate")).toBe(true);
  });

  it("explains TWR and XIRR behind an info button, with the response's numbers", async () => {
    window.localStorage.setItem("tik-language", "en");
    fakeApi(portfolioRoutes());
    renderWithProviders(<ReturnsPage />);
    const twrCard = (await screen.findAllByText("Investment return (TWR)"))[0]?.parentElement;
    if (!twrCard) throw new Error("no card");
    expect(twrCard).toHaveTextContent("+6.5%");
    expect(twrCard).toHaveTextContent("+84.0% in total since 01/01/2025");
    const [xirrButton, twrButton] = screen.getAllByRole("button", { name: "What does this mean?" });
    if (!xirrButton || !twrButton) throw new Error("no buttons");
    expect(twrButton).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(twrButton);
    expect(twrButton).toHaveAttribute("aria-expanded", "true");
    const text = twrCard.textContent.replace(/[\u2068\u2069]/g, "");
    expect(text).toContain("invested on 01/01/2025 and left in would be worth");
    expect(text).toContain("₪1.84"); // 1 + 0.84
    expect(text).toContain("inflation over the same period");
    expect(text).toContain("5.0%");
    fireEvent.click(twrButton);
    expect(twrButton).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(xirrButton);
    expect(xirrButton).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText(/compounded over the period/)).toBeVisible();
    window.localStorage.clear();
  });

  it("opens an account to its securities and a security to its drawer", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<ReturnsPage />);
    const table = await screen.findByRole("region", { name: "לפי חשבון ושנה" });
    fireEvent.click(await within(table).findByRole("button", { name: "פתיחת Broker A" }));
    const security = await within(table).findByRole("button", { name: "World ETF" });
    await waitFor(() => {
      expect(
        requests.some(
          (u) =>
            u.searchParams.get("yearly") === "true" && u.searchParams.get("account_id") === "1",
        ),
      ).toBe(true);
    });
    fireEvent.click(security);
    const drawer = await screen.findByRole("dialog");
    expect(within(drawer).getByText("ב־Broker A · לפני דמי ניהול החשבון.")).toBeInTheDocument();
    expect(await within(drawer).findByText("2026 עד היום")).toBeInTheDocument();
    expect(within(drawer).getByText("2025 מ־10/03")).toBeInTheDocument();
    const slider = await within(drawer).findByRole("slider");
    expect(slider).toHaveAttribute("aria-valuetext", expect.stringContaining("15/11/2026"));
    await waitFor(() => {
      expect(drawer.querySelectorAll("[data-mark]").length).toBeGreaterThan(0);
    });
    fireEvent.click(within(drawer).getByRole("button", { name: "סגירה" }));
    fireEvent.click(within(table).getByRole("button", { name: "סגירת Broker A" }));
    expect(within(table).queryByRole("button", { name: "World ETF" })).not.toBeInTheDocument();
  });

  it("changes scope, mode, currency and view", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<ReturnsPage />);
    await screen.findByText("+7.0%");
    fireEvent.click(screen.getByRole("button", { name: "השקעות נזילות" }));
    await waitFor(() => {
      expect(requests.some((u) => u.searchParams.get("group") === "investments")).toBe(true);
    });
    fireEvent.change(screen.getByRole("combobox", { name: "חשבון" }), { target: { value: "1" } });
    await waitFor(() => {
      expect(
        requests.some(
          (u) => u.pathname.endsWith("/returns") && u.searchParams.get("account_id") === "1",
        ),
      ).toBe(true);
    });
    fireEvent.click(screen.getByRole("button", { name: "ריאלי" }));
    expect(await screen.findByText("תשואה ריאלית לפי שנה")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "$" }));
    expect(await screen.findByText(/תשואה ריאלית מחושבת בשקלים בלבד/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "ריאלי" })).toBeDisabled();
    fireEvent.change(screen.getByRole("combobox", { name: "תצוגה" }), {
      target: { value: "pre_tax" },
    });
    await waitFor(() => {
      expect(
        requests.some(
          (u) =>
            u.searchParams.get("view") === "pre_tax" && u.searchParams.get("currency") === "USD",
        ),
      ).toBe(true);
    });
  });

  it("starts from the whole portfolio when the portfolio changes", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/portfolios": [
          ...PORTFOLIOS,
          { id: 2, name: "Second portfolio", locale: "he", role: "view" },
        ],
      }),
    );
    renderWithProviders(
      <>
        <SwitchTo id={2} />
        <ReturnsPage />
      </>,
    );
    const account = await screen.findByRole("combobox", { name: "חשבון" });
    await within(account).findByRole("option", { name: "Broker A" });
    fireEvent.change(account, { target: { value: "1" } });
    expect(account).toHaveValue("1");
    fireEvent.click(screen.getByRole("button", { name: "switch" }));
    await waitFor(() => {
      expect(screen.getByRole("combobox", { name: "חשבון" })).toHaveValue("");
    });
    expect(screen.getByRole("button", { name: "כל התיק" })).toHaveAttribute("aria-pressed", "true");
  });

  it("takes its scope from the link, and opens a security's details over it", async () => {
    visit("?account=1&security=10&in=1");
    fakeApi(portfolioRoutes());
    renderWithProviders(<ReturnsPage />);
    const account = await screen.findByRole("combobox", { name: "חשבון" });
    await within(account).findByRole("option", { name: "Broker A" });
    expect(account).toHaveValue("1");
    const drawer = await screen.findByRole("dialog");
    expect(within(drawer).getByText("World ETF")).toBeInTheDocument();
    expect(within(drawer).getAllByText(/ב־Broker A/).length).toBeGreaterThan(0);
    fireEvent.click(within(drawer).getByRole("button", { name: "סגירה" }));
    await waitFor(() => {
      expect(window.location.search).toBe("?account=1");
    });
    fireEvent.click(screen.getByRole("button", { name: "חיסכון פנסיוני" }));
    await waitFor(() => {
      expect(window.location.search).toBe("?scope=retirement");
    });
  });

  it("clears the whole query when the last param goes, so closing the drawer closes it", async () => {
    visit("?security=10&in=1");
    fakeApi(portfolioRoutes());
    renderWithProviders(<ReturnsPage />);
    const drawer = await screen.findByRole("dialog");
    fireEvent.click(within(drawer).getByRole("button", { name: "סגירה" }));
    await waitFor(() => {
      expect(window.location.search).toBe("");
    });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
  });

  it("has the wealth chart's range controls on the growth chart, keeping the scope in the URL", async () => {
    visit("?account=1");
    // A long history, so the ranges fit inside it.
    const long = {
      ...SERIES,
      points: [
        { day: "2015-01-31", value: "1000", contributions: "1000", gain: "0" },
        ...SERIES.points,
      ],
    };
    fakeApi(portfolioRoutes({ "/api/analytics/value-series": long }));
    renderWithProviders(<ReturnsPage />);
    const growth = await screen.findByRole("region", { name: "צמיחה לאורך זמן" });
    fireEvent.click(await within(growth).findByRole("button", { name: "שנה" }));
    await waitFor(() => {
      expect(new URLSearchParams(window.location.search).get("growth")).toBe("1y");
    });
    expect(new URLSearchParams(window.location.search).get("account")).toBe("1");
    await waitFor(() => {
      const series = requests.filter((u) => u.pathname === "/api/analytics/value-series");
      expect(series.at(-1)?.searchParams.get("start")).toBe("2025-11-15");
      expect(series.at(-1)?.searchParams.get("account_id")).toBe("1");
    });
    fireEvent.click(within(growth).getByRole("button", { name: "מותאם" }));
    expect(await within(growth).findByLabelText("מתאריך")).toBeInTheDocument();
    expect(within(growth).getByRole("button", { name: "איפוס הגדלה" })).toBeInTheDocument();
  });

  describe("the years of the by-year chart", () => {
    const longReturns = (years: number) => ({
      ...RETURNS,
      rows: Array.from({ length: years }, (_, i) => {
        const year = String(2027 - years + i);
        return year === "2026"
          ? period({ start: "2026-01-01", end: "2026-11-15", partial: true })
          : period({ start: `${year}-01-01`, end: `${year}-12-31` });
      }),
    });

    async function chart(years: number, language = "he") {
      window.localStorage.setItem("tik-language", language);
      fakeApi(portfolioRoutes({ "/api/analytics/returns": longReturns(years) }));
      renderWithProviders(<ReturnsPage />);
      return screen.findByRole("region", {
        name: language === "he" ? "תשואה לפי שנה" : "Return by year",
      });
    }
    const shown = (card: HTMLElement) =>
      [...card.querySelectorAll("button:has([data-bar])")].map((b) =>
        (b.getAttribute("aria-label") ?? "").slice(0, 4),
      );
    const params = () => Object.fromEntries(new URLSearchParams(window.location.search));
    const drag = (card: HTMLElement, from: number, to: number) => {
      const row = card.querySelector("button:has([data-bar])")?.parentElement as HTMLElement;
      const mouse = { pointerType: "mouse", button: 0, buttons: 1 };
      fireEvent.pointerDown(row, { ...mouse, clientX: from });
      fireEvent.pointerMove(row, { ...mouse, clientX: to });
      fireEvent.pointerUp(row, { ...mouse, clientX: to });
    };

    beforeEach(() => {
      vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(
        new DOMRect(0, 0, 318, 280),
      );
      vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
    });
    afterEach(() => {
      vi.restoreAllMocks();
      window.localStorage.clear();
    });

    it("shows the last years a preset names, in its own URL param", async () => {
      visit("?period=3y");
      const card = await chart(17);
      const range = within(card).getByRole("group", { name: "שנים מוצגות" });
      expect(within(range).getByRole("button", { name: "הכול" })).toHaveAttribute(
        "aria-pressed",
        "true",
      );
      expect(within(range).queryByRole("button", { name: "מותאם" })).not.toBeInTheDocument();
      expect(shown(card)).toHaveLength(17);
      fireEvent.click(within(range).getByRole("button", { name: "5 שנים" }));
      expect(shown(card)).toEqual(["2022", "2023", "2024", "2025", "2026"]);
      expect(params()).toEqual({ period: "3y", years: "5y" });
      // Whole labels again, and the control stays to go back.
      expect(card.querySelectorAll("[data-axis=label]")).toHaveLength(5);
      expect(within(card).getByText("2026 עד היום")).toBeInTheDocument();
      fireEvent.click(within(range).getByRole("button", { name: "שנה" }));
      expect(shown(card)).toEqual(["2026"]);
      // One year has nothing to drag across.
      expect(within(card).queryByText(/^גררו על הגרף/)).not.toBeInTheDocument();
      fireEvent.click(within(range).getByRole("button", { name: "הכול" }));
      expect(shown(card)).toHaveLength(17);
    });

    it("zooms to dragged years, and resets to the preset by the button and by Escape", async () => {
      visit("?years=all");
      const card = await chart(17, "en");
      expect(within(card).getByText(/^Drag across the chart/)).toBeInTheDocument();
      drag(card, 5, 60);
      expect(shown(card)).toEqual(["2010", "2011", "2012", "2013"]);
      expect(params()).toEqual({ years: "all", yearsFrom: "2010", yearsTo: "2013" });
      const range = within(card).getByRole("group", { name: "Years shown" });
      expect(range.querySelector("[aria-pressed=true]")).toBeNull();
      fireEvent.click(within(card).getByRole("button", { name: "Reset zoom" }));
      expect(shown(card)).toHaveLength(17);
      expect(params()).toEqual({ years: "all" });

      drag(card, 5, 60);
      expect(card).toHaveFocus();
      fireEvent.keyDown(card, { key: "Escape" });
      expect(params()).toEqual({ years: "all" });
      expect(within(card).queryByRole("button", { name: "Reset zoom" })).not.toBeInTheDocument();
    });

    it("takes the years from the link, and a preset replaces them", async () => {
      visit("?years=5y&yearsFrom=2012&yearsTo=2014");
      const card = await chart(17);
      expect(shown(card)).toEqual(["2012", "2013", "2014"]);
      fireEvent.click(within(card).getByRole("button", { name: "3 שנים" }));
      expect(shown(card)).toEqual(["2024", "2025", "2026"]);
      expect(params()).toEqual({ years: "3y" });
    });

    it("has no range with few years, and shows them all whatever the link says", async () => {
      visit("?years=1y&yearsFrom=2025&yearsTo=2025");
      const card = await chart(3);
      expect(shown(card)).toEqual(["2024", "2025", "2026"]);
      expect(within(card).queryByRole("group")).not.toBeInTheDocument();
      expect(within(card).queryByRole("button", { name: "איפוס הגדלה" })).not.toBeInTheDocument();
      drag(card, 5, 300);
      expect(shown(card)).toHaveLength(3);
    });
  });

  it("picks the period the whole-period figures run from, in the query, the URL and the label", async () => {
    // The server answers with the day the period effectively starts: the chosen start.
    const answer = (url: URL) => {
      const start = url.searchParams.get("start") ?? "2025-01-01";
      return {
        ...RETURNS,
        all_time: RETURNS.all_time.map((r) => (r.account_id === null ? { ...r, start } : r)),
      };
    };
    fakeApi(portfolioRoutes({ "/api/analytics/returns": answer }));
    renderWithProviders(<ReturnsPage />);
    const years = () => requests.filter((u) => u.searchParams.get("by") === "year");
    await screen.findByText("+7.0%");
    expect(years().at(-1)?.searchParams.has("start")).toBe(false); // All: as before
    expect(screen.getAllByText(/בסך הכול מאז 01\/01\/2025$/).length).toBeGreaterThan(0);

    const control = screen.getByRole("group", { name: "תקופה" });
    fireEvent.click(within(control).getByRole("button", { name: "3 שנים" }));
    const three = yearsBefore(todayIso(), 3);
    await waitFor(() => {
      expect(years().at(-1)?.searchParams.get("start")).toBe(three);
    });
    expect(new URLSearchParams(window.location.search).get("period")).toBe("3y");
    const [y, m, d] = three.split("-");
    const total = new RegExp(`בסך הכול מאז ${d ?? ""}/${m ?? ""}/${y ?? ""}$`);
    expect((await screen.findAllByText(total)).length).toBe(1); // the XIRR card's line

    // Custom: only a start field; the end stays today.
    fireEvent.click(within(control).getByRole("button", { name: "מותאם" }));
    const field = await screen.findByLabelText("מתאריך");
    expect(screen.queryByLabelText("עד תאריך")).toBeNull();
    fireEvent.change(field, { target: { value: "2025-06-01" } });
    await waitFor(() => {
      expect(years().at(-1)?.searchParams.get("start")).toBe("2025-06-01");
    });
    expect(new URLSearchParams(window.location.search).get("periodFrom")).toBe("2025-06-01");
    expect(years().at(-1)?.searchParams.has("end")).toBe(false);

    fireEvent.click(within(control).getByRole("button", { name: "הכול" }));
    await waitFor(() => {
      expect(years().at(-1)?.searchParams.has("start")).toBe(false);
    });
    expect(new URLSearchParams(window.location.search).has("periodFrom")).toBe(false);
  });

  it("keeps the figures on screen, dimmed and busy, while a new period loads", async () => {
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    fakeApi(portfolioRoutes());
    // Hold back the returns of a period (the by-year and by-tag answers with a start).
    const answer = fetch;
    vi.stubGlobal("fetch", (request: Request) => {
      const url = new URL(request.url);
      return url.pathname.endsWith("/returns") && url.searchParams.has("start")
        ? gate.then(() => answer(request))
        : answer(request);
    });
    const { container } = renderWithProviders(<ReturnsPage />);
    await screen.findByText("+7.0%");
    const figures = () => container.querySelector('[data-fb="period-figures"]');
    const table = () => screen.getByRole("region", { name: "לפי חשבון ושנה" });
    expect(figures()).toHaveAttribute("aria-busy", "false");

    fireEvent.click(
      within(screen.getByRole("group", { name: "תקופה" })).getByRole("button", { name: "5 שנים" }),
    );
    await waitFor(() => {
      expect(figures()).toHaveAttribute("aria-busy", "true");
    });
    // The previous figures stay, with no skeleton, and the column still names their period.
    expect(screen.getByText("+7.0%")).toBeInTheDocument();
    expect(container.querySelector('[data-fb="loading"]')).toBeNull();
    expect(within(table()).getByRole("columnheader", { name: "כל התקופה" })).toBeInTheDocument();

    release();
    await waitFor(() => {
      expect(figures()).toHaveAttribute("aria-busy", "false");
    });
    const [y, m, d] = yearsBefore(todayIso(), 5).split("-");
    expect(
      within(table()).getByRole("columnheader", { name: `מאז ${d ?? ""}/${m ?? ""}/${y ?? ""}` }),
    ).toBeInTheDocument();
  });

  describe("while a period's figures are on their way", () => {
    const FIVE = yearsBefore(todayIso(), 5);
    const THREE = yearsBefore(todayIso(), 3);
    const since = (iso: string) => `מאז ${iso.split("-").reverse().join("/")}`;
    // Each period has its own rate, so the figures on screen say which period they are for.
    const rateOf = (start: string | null) =>
      start === FIVE ? 0.055 : start === THREE ? 0.033 : 0.077;
    const tagRateOf = (start: string | null) => rateOf(start) + 0.1;

    /** The page with every answer for a chosen start held back until `answer` lets it through. */
    async function openHeld() {
      const held: { by: string | null; start: string; send: (failed: boolean) => void }[] = [];
      fakeApi(
        portfolioRoutes({
          "/api/tags": [{ id: 1, name: "Growth", security_ids: [10] }],
          "/api/analytics/returns": (url: URL) => {
            const start = url.searchParams.get("start");
            if (url.searchParams.get("by") === "tag")
              return {
                ...RETURNS,
                by: "tag",
                rows: [],
                all_time: [],
                tags: [
                  {
                    kind: "tag",
                    tag_id: 1,
                    name: "Growth",
                    value: "5000",
                    security_ids: [10],
                    period: period({
                      start: start ?? "2025-01-01",
                      end: RETURNS.end,
                      mwr: ret(tagRateOf(start)),
                    }),
                  },
                ],
              };
            return {
              ...RETURNS,
              all_time: RETURNS.all_time.map((r) =>
                r.account_id === null ? { ...r, mwr: ret(rateOf(start)) } : r,
              ),
            };
          },
        }),
      );
      const pass = fetch;
      vi.stubGlobal("fetch", (request: Request) => {
        const url = new URL(request.url);
        const start = url.searchParams.get("start");
        if (!url.pathname.endsWith("/analytics/returns") || start === null) return pass(request);
        return new Promise<Response>((resolve) => {
          held.push({
            by: url.searchParams.get("by"),
            start,
            send: (failed) => {
              resolve(failed ? failure() : pass(request));
            },
          });
        });
      });
      const { container } = renderWithProviders(<ReturnsPage />);

      const waiting = (by: string, start: string) =>
        held.filter((h) => h.by === by && h.start === start);
      const answer = async (by: "year" | "tag", start: string, failed = false) => {
        await waitFor(() => {
          expect(waiting(by, start)).not.toHaveLength(0);
        });
        // Past the answer's own promises, so "still the old figures" is checked after it arrived.
        await act(async () => {
          for (const h of waiting(by, start)) {
            held.splice(held.indexOf(h), 1);
            h.send(failed);
          }
          await new Promise((resolve) => setTimeout(resolve, 20));
        });
      };
      const choose = (name: string) => {
        fireEvent.click(
          within(screen.getByRole("group", { name: "תקופה" })).getByRole("button", { name }),
        );
      };
      const part = (fb: string) => {
        const element = container.querySelector<HTMLElement>(`[data-fb="${fb}"]`);
        if (!element) throw new Error(`no ${fb} on the page`);
        return element;
      };
      /** The year figures are `start`'s, under its label, and dimmed or not. */
      const expectYears = (start: string | null, busy: boolean) => {
        const figures = part("period-figures");
        expect(figures).toHaveAttribute("aria-busy", String(busy));
        expect(part("kpis")).toHaveTextContent(`+${(rateOf(start) * 100).toFixed(1)}%`);
        expect(
          within(figures).getByRole("columnheader", {
            name: start === null ? "כל התקופה" : since(start),
          }),
        ).toBeInTheDocument();
      };
      const expectTags = (start: string | null, busy: boolean) => {
        const figures = part("tags-figures");
        expect(figures).toHaveAttribute("aria-busy", String(busy));
        expect(figures).toHaveTextContent(`+${(tagRateOf(start) * 100).toFixed(1)}%`);
        expect(
          within(figures).getByRole("columnheader", {
            name:
              start === null
                ? "תשואה (לפני עמלות החשבון)"
                : `תשואה ${since(start)} (לפני עמלות החשבון)`,
          }),
        ).toBeInTheDocument();
      };
      await screen.findByText("+17.7%");
      expectYears(null, false);
      expectTags(null, false);
      return { answer, choose, part, waiting, expectYears, expectTags };
    }

    it("keeps the tag table's header on the old period until its own figures arrive", async () => {
      const { answer, choose, expectYears, expectTags } = await openHeld();
      choose("5 שנים");
      expectTags(null, true);
      // The year figures arriving first don't move the tag table's label.
      await answer("year", FIVE);
      await waitFor(() => {
        expectYears(FIVE, false);
      });
      expectTags(null, true);
      await answer("tag", FIVE);
      await waitFor(() => {
        expectTags(FIVE, false);
      });
    });

    it("keeps the first period's figures and label through two quick changes", async () => {
      const { answer, choose, expectYears, expectTags } = await openHeld();
      choose("5 שנים");
      expectYears(null, true);
      choose("3 שנים");
      expectYears(null, true);
      expectTags(null, true);
      // The skipped period's late answer isn't shown either.
      await answer("year", FIVE);
      await answer("tag", FIVE);
      expectYears(null, true);
      expectTags(null, true);
      await answer("year", THREE);
      await answer("tag", THREE);
      await waitFor(() => {
        expectYears(THREE, false);
      });
      await waitFor(() => {
        expectTags(THREE, false);
      });
    });

    it("shows the error, not the old figures, when the new period fails", async () => {
      const { answer, choose, part, expectYears, expectTags } = await openHeld();
      choose("5 שנים");
      expectYears(null, true);
      // The tag table's failure stays in its card.
      await answer("tag", FIVE, true);
      await waitFor(() => {
        expect(within(part("tags-figures")).getByRole("alert")).toBeInTheDocument();
      });
      expect(part("tags-figures")).toHaveAttribute("aria-busy", "false");
      expect(screen.queryByText("+17.7%")).toBeNull();
      expectYears(null, true);

      await answer("year", FIVE, true);
      await waitFor(() => {
        expect(screen.getByRole("alert")).toBeInTheDocument();
        expect(screen.queryByText("+7.7%")).toBeNull();
      });
      expect(screen.queryByRole("columnheader")).toBeNull();

      // A retry that works shows the new period under its own label.
      fireEvent.click(screen.getByRole("button", { name: "ניסיון חוזר" }));
      await answer("year", FIVE);
      await waitFor(() => {
        expectYears(FIVE, false);
      });
      await answer("tag", FIVE);
      await waitFor(() => {
        expectTags(FIVE, false);
      });
    });

    it("shows a period it already has at once, not dimmed", async () => {
      const { answer, choose, waiting, expectYears, expectTags } = await openHeld();
      choose("5 שנים");
      await answer("year", FIVE);
      await answer("tag", FIVE);
      await waitFor(() => {
        expectYears(FIVE, false);
        expectTags(FIVE, false);
      });
      choose("הכול");
      expectYears(null, false);
      expectTags(null, false);
      // Back to the held-back period: its figures are up although a fresh answer is still held.
      choose("5 שנים");
      expectYears(FIVE, false);
      expectTags(FIVE, false);
      await waitFor(() => {
        expect(waiting("year", FIVE)).toHaveLength(1);
      });
      expectYears(FIVE, false);
      expectTags(FIVE, false);
    });
  });

  it("starts from a skeleton, not the last figures, when more than the period changes", async () => {
    fakeApi(portfolioRoutes());
    const answer = fetch;
    vi.stubGlobal("fetch", (request: Request) =>
      new URL(request.url).searchParams.get("group") === "investments"
        ? new Promise<Response>(() => undefined)
        : answer(request),
    );
    const { container } = renderWithProviders(<ReturnsPage />);
    await screen.findByText("+7.0%");
    fireEvent.click(screen.getByRole("button", { name: "השקעות נזילות" }));
    await waitFor(() => {
      expect(container.querySelector('[data-fb="loading"]')).not.toBeNull();
    });
    expect(screen.queryByText("+7.0%")).toBeNull();
  });

  it("sends the period to the security rows and labels the whole-period column by it", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<ReturnsPage />);
    let table = await screen.findByRole("region", { name: "לפי חשבון ושנה" });
    expect(within(table).getByRole("columnheader", { name: "כל התקופה" })).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByRole("group", { name: "תקופה" })).getByRole("button", { name: "5 שנים" }),
    );
    const five = yearsBefore(todayIso(), 5);
    const [y, m, d] = five.split("-");
    table = await screen.findByRole("region", { name: "לפי חשבון ושנה" });
    expect(
      await within(table).findByRole("columnheader", {
        name: `מאז ${d ?? ""}/${m ?? ""}/${y ?? ""}`,
      }),
    ).toBeInTheDocument();
    fireEvent.click(await within(table).findByRole("button", { name: "פתיחת Broker A" }));
    await within(table).findByRole("button", { name: "World ETF" });
    await waitFor(() => {
      const rows = requests.filter(
        (u) =>
          u.searchParams.get("by") === "security" &&
          u.searchParams.get("yearly") !== "true" &&
          u.searchParams.get("account_id") === "1",
      );
      expect(rows.at(-1)?.searchParams.get("start")).toBe(five);
    });
  });

  it("names an account valued before the period's start as a period caveat, not missing data", async () => {
    const note = {
      code: "valued_before_period",
      text: "x",
      params: { account: "Broker B", valued_to: "2026-04-30", start: "2026-05-01" },
    };
    fakeApi(portfolioRoutes({ "/api/analytics/returns": { ...RETURNS, problems: [note] } }));
    renderWithProviders(<ReturnsPage />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("הנתונים מאז 01/05/2026 לא כוללים את Broker B");
    expect(alert).toHaveTextContent("מוערך רק עד 30/04/2026");
    expect(screen.queryByText(/נתון אחד לא חושב|נתונים לא חושבו/)).toBeNull();
    expect(screen.queryByText(/הסך הכול לא כולל/)).toBeNull();
  });

  it("shows cards on a phone", async () => {
    media.phoneWidth = true;
    fakeApi(portfolioRoutes());
    renderWithProviders(<ReturnsPage />);
    const table = await screen.findByRole("region", { name: "לפי חשבון ושנה" });
    expect(await within(table).findByText("Broker A")).toBeInTheDocument();
    expect(within(table).queryByRole("table")).not.toBeInTheDocument();
    expect(within(table).getAllByText("'26*").length).toBeGreaterThan(0);
    fireEvent.click(within(table).getByRole("button", { name: "פתיחת Broker A" }));
    expect(await within(table).findByRole("button", { name: "World ETF" })).toBeInTheDocument();
    expect(screen.getByText("הקשה על שנה מציגה את הערכים שלה.")).toBeInTheDocument();
  });

  it("says what to do with no returns, and offers a retry on failure", async () => {
    fakeApi(portfolioRoutes({ "/api/analytics/returns": { ...RETURNS, rows: [], all_time: [] } }));
    const view = renderWithProviders(<ReturnsPage />);
    expect(await screen.findByText(/עוד אין תשואות/)).toBeInTheDocument();
    view.unmount();
    fakeApi(portfolioRoutes({ "/api/analytics/returns": () => failure() }));
    renderWithProviders(<ReturnsPage />);
    expect(await screen.findByRole("button", { name: "ניסיון חוזר" })).toBeInTheDocument();
  });

  it("names what couldn't be computed", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/returns": {
          ...RETURNS,
          problems: [{ code: "cpi_starts_later", params: { since: "1985-02-16" }, text: "x" }],
        },
      }),
    );
    renderWithProviders(<ReturnsPage />);
    expect(await screen.findByText(/נתון אחד לא חושב/)).toBeInTheDocument();
    expect(
      screen.getByText(/תשואה ריאלית רק לתקופות שמתחילות ב־16\/02\/1985 או אחר כך/),
    ).toBeInTheDocument();
  });

  const CUT = {
    code: "history_from_price",
    params: {
      account: "Broker A",
      date: "2025-03-10",
      security_id: 12,
      security_name: "A share",
    },
    text: "English",
  };

  it("names the account, the day and the security that cut a history, linking to its details", async () => {
    const rate = {
      code: "history_from_rate",
      params: { account: "Pension B", date: "2025-02-01", currency: "USD" },
      text: "English",
    };
    fakeApi(
      portfolioRoutes({ "/api/analytics/returns": { ...RETURNS, problems: [CUT, CUT, rate] } }),
    );
    renderWithProviders(<ReturnsPage />);
    expect(await screen.findByText(/שני נתונים לא חושבו/)).toBeInTheDocument();
    const caveats = document.querySelector("[data-fb='caveats']");
    expect(caveats).toHaveTextContent("Broker A: ההיסטוריה שלו נספרת מ־10/03/2025, כי לA share");
    expect(caveats).toHaveTextContent("Pension B: ההיסטוריה שלו נספרת מ־01/02/2025");
    expect(caveats).not.toHaveTextContent("English");
    expect(screen.getByRole("button", { name: "A share" })).toBeInTheDocument();
  });

  it("names what is missing also when no return could be computed", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/returns": { ...RETURNS, rows: [], all_time: [], problems: [CUT] },
      }),
    );
    renderWithProviders(<ReturnsPage />);
    expect(await screen.findByText(/מה שחסר מפורט למטה/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "A share" })).toBeInTheDocument();
  });

  it("says a transfer across a year end left its exchange-rate change out of both years", async () => {
    const note = {
      code: "year_end_transfer",
      params: {
        from_account: "Pension",
        to_account: "Gemel",
        out_date: "2025-12-30",
        in_date: "2026-01-02",
        currency: "USD",
      },
      text: "x",
    };
    fakeApi(
      portfolioRoutes({ "/api/analytics/returns": { ...RETURNS, year_end_transfers: [note] } }),
    );
    const view = renderWithProviders(<ReturnsPage />);
    const found = await screen.findByText(/חצתה סוף שנה/);
    expect(found).toHaveTextContent("Pension אל Gemel, 30/12/2025 עד 02/01/2026");
    expect(found).toHaveTextContent("לא נכלל בתשואה של אף אחת משתי השנים");
    view.unmount();
    // None when no such pair exists.
    fakeApi(portfolioRoutes({ "/api/analytics/returns": RETURNS }));
    renderWithProviders(<ReturnsPage />);
    await screen.findAllByText(/תשואה/);
    expect(screen.queryByText(/חצתה סוף שנה/)).toBeNull();
  });

  it("warns about accounts the total leaves out, and about estimated prices", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/returns": {
          ...RETURNS,
          problems: [
            {
              code: "no_price",
              params: { security_id: 12, security_name: "A share" },
              text: "A share: no price on or shortly before 2023-12-31",
            },
          ],
          left_out: [2],
          approximate: [
            {
              what: "price",
              name: "Fund Y (123)",
              kind: "estimated",
              days: 93,
              first: "2022-01-03",
              last: "2024-08-30",
            },
          ],
        },
      }),
    );
    renderWithProviders(<ReturnsPage />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("הסך הכול לא כולל את");
    expect(alert).toHaveTextContent(ACCOUNTS[1]?.display_name ?? "");
    // In words, with the security's name (a button to its details), not the server's English.
    expect(screen.getByRole("button", { name: "A share" })).toBeInTheDocument();
    expect(screen.queryByText(/no price on or shortly before/)).toBeNull();
    expect(screen.getByText(/נייר אחד/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "הצגת פרטים" }));
    const line = screen.getByText(/Fund Y \(123\)/).parentElement;
    expect(line).toHaveTextContent("משוער בין מחירים ידועים");
    expect(line).toHaveTextContent("93 ימים");
    expect(line).toHaveTextContent("01/2022");
    expect(line).toHaveTextContent("08/2024");
  });

  it("warns about each account that rests much on estimated prices, apart from what failed", async () => {
    const rough = (account: string, start: string, end: string) => ({
      code: "estimated_prices_large",
      params: { account, start, end },
      text: "English",
    });
    fakeApi(
      portfolioRoutes({
        "/api/analytics/returns": {
          ...RETURNS,
          estimated_prices: [
            rough("Broker A", "2025-03-11", "2025-05-30"),
            rough("Pension B", "2025-01-11", "2025-02-14"),
          ],
        },
      }),
    );
    const view = renderWithProviders(<ReturnsPage />);
    await screen.findByText(/מ־11\/03\/2025 עד 30\/05\/2025/);
    const said = [...document.querySelectorAll("[data-fb='estimated-prices']")];
    expect(said).toHaveLength(2);
    expect(said[0]).toHaveTextContent("Broker A: מ־11/03/2025 עד 30/05/2025, מחירים משוערים");
    expect(said[1]).toHaveTextContent("Pension B: מ־11/01/2025 עד 14/02/2025, מחירים משוערים");
    expect(said[0]).not.toHaveTextContent("English");
    expect(screen.queryByText(/לא חושב/)).toBeNull(); // its figures are computed
    view.unmount();
    // Nothing is said where no account rests on them.
    fakeApi(portfolioRoutes({ "/api/analytics/returns": RETURNS }));
    renderWithProviders(<ReturnsPage />);
    await screen.findAllByText(/תשואה/);
    expect(document.querySelector("[data-fb='estimated-prices']")).toBeNull();
  });

  it("shows no portfolio figures when several accounts have no total", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/returns": {
          ...RETURNS,
          rows: RETURNS.rows.filter((r) => r.account_id !== null),
          all_time: RETURNS.all_time.filter((r) => r.account_id !== null),
          problems: [{ code: "no_cpi", params: {}, text: "x" }],
          left_out: [1, 2],
        },
      }),
    );
    renderWithProviders(<ReturnsPage />);
    expect(await screen.findByText(/את הסך הכול של כל התיק אי אפשר היה לחשב/)).toBeInTheDocument();
    expect(screen.queryByText("השנה הטובה ביותר (XIRR)")).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "תשואה לפי שנה" })).not.toBeInTheDocument();
    expect(screen.getByRole("region", { name: "לפי חשבון ושנה" })).toBeInTheDocument();
  });

  it("shows one account's figures when the scope is that account, and counts rates apart", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/returns": {
          ...RETURNS,
          rows: RETURNS.rows.filter((r) => r.account_id === 1),
          all_time: RETURNS.all_time.filter((r) => r.account_id === 1),
          approximate: [
            {
              what: "rate",
              name: "USD",
              kind: "fx_fallback",
              days: 2,
              first: "2024-01-03",
              last: "2024-01-04",
            },
          ],
        },
      }),
    );
    renderWithProviders(<ReturnsPage />);
    expect(await screen.findByText("השנה הטובה ביותר (XIRR)")).toBeInTheDocument();
    expect(screen.queryByText(/את הסך הכול של כל התיק/)).not.toBeInTheDocument();
    expect(screen.getByText(/שער חליפין משוער \(מטבע אחד\)/)).toBeInTheDocument();
  });

  it("says which prices were estimated in a security's drawer chart", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/value-series": {
          ...SERIES,
          approximate: [
            {
              what: "price",
              name: "World ETF (10)",
              kind: "estimated",
              days: 5,
              first: "2024-02-01",
              last: "2024-02-09",
            },
          ],
        },
      }),
    );
    renderWithProviders(<ReturnsPage />);
    const table = await screen.findByRole("region", { name: "לפי חשבון ושנה" });
    fireEvent.click(await within(table).findByRole("button", { name: "פתיחת Broker A" }));
    fireEvent.click(await within(table).findByRole("button", { name: "World ETF" }));
    const drawer = await screen.findByRole("dialog");
    expect(await within(drawer).findByText(/נייר אחד/)).toBeInTheDocument();
  });

  describe("past holdings", () => {
    const rowsFor = (held: Record<number, boolean | null>) => (url: URL) => {
      if (url.searchParams.get("by") !== "security" || url.searchParams.get("yearly") === "true")
        return url.searchParams.get("yearly") === "true"
          ? { ...RETURNS, by: "security", rows: [], all_time: [] }
          : RETURNS;
      const account = Number(url.searchParams.get("account_id"));
      const ids = account === 1 ? [10, 11, 12] : [13, 14];
      return {
        ...RETURNS,
        by: "security",
        all_time: [],
        rows: ids.map((id) =>
          period({
            account_id: account,
            security_id: id,
            name: `Sec ${String(id)}`,
            start: "2025-03-10",
            end: "2026-11-15",
            held_at_end: held[id] ?? null,
          }),
        ),
      };
    };

    async function openAccount(name: string) {
      const table = await screen.findByRole("region", { name: "לפי חשבון ושנה" });
      fireEvent.click(await within(table).findByRole("button", { name: `פתיחת ${name}` }));
      return table;
    }

    it("lists held securities, hides past ones behind a control and remembers it in the URL", async () => {
      fakeApi(
        portfolioRoutes({
          "/api/securities": [],
          "/api/analytics/returns": rowsFor({ 10: true, 11: false }),
        }),
      );
      renderWithProviders(<ReturnsPage />);
      const table = await openAccount("Broker A");
      expect(await within(table).findByRole("button", { name: "Sec 10" })).toBeInTheDocument();
      // An unknown one (null) counts as held: never hidden on unknown.
      expect(within(table).getByRole("button", { name: "Sec 12" })).toBeInTheDocument();
      expect(within(table).queryByRole("button", { name: "Sec 11" })).not.toBeInTheDocument();
      const show = within(table).getByRole("button", { name: "הצגת אחזקות קודמות (1)" });
      expect(show).toHaveAttribute("aria-expanded", "false");
      fireEvent.click(show);
      expect(await within(table).findByRole("button", { name: "Sec 11" })).toBeInTheDocument();
      expect(window.location.search).toContain("past=1");
      const hide = within(table).getByRole("button", { name: "הסתרת אחזקות קודמות" });
      expect(hide).toHaveAttribute("aria-expanded", "true");
      fireEvent.click(hide);
      await waitFor(() => {
        expect(within(table).queryByRole("button", { name: "Sec 11" })).not.toBeInTheDocument();
      });
      expect(window.location.search).not.toContain("past");
    });

    it("starts with past holdings shown when the link says so", async () => {
      visit("?past=1");
      fakeApi(
        portfolioRoutes({
          "/api/securities": [],
          "/api/analytics/returns": rowsFor({ 10: true, 11: false }),
        }),
      );
      renderWithProviders(<ReturnsPage />);
      const table = await openAccount("Broker A");
      expect(await within(table).findByRole("button", { name: "Sec 11" })).toBeInTheDocument();
    });

    it("shows a closed account's securities all, with no control", async () => {
      fakeApi(
        portfolioRoutes({
          "/api/securities": [],
          "/api/analytics/returns": rowsFor({ 13: false, 14: false }),
        }),
      );
      renderWithProviders(<ReturnsPage />);
      const table = await openAccount("Pension B");
      expect(await within(table).findByRole("button", { name: "Sec 13" })).toBeInTheDocument();
      expect(within(table).getByRole("button", { name: "Sec 14" })).toBeInTheDocument();
      expect(
        within(table).queryByRole("button", { name: /אחזקות קודמות/ }),
      ).not.toBeInTheDocument();
    });
  });
});
