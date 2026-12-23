import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import en from "../../i18n/en.json";
import he from "../../i18n/he.json";
import { media } from "../../setupTests";
import {
  ACCOUNTS,
  ALLOCATION,
  failure,
  fakeApi,
  HEALTH,
  HOME_ABROAD,
  NO_RATE,
  OUTDATED,
  portfolioRoutes,
  renderWithProviders,
  requests,
  RETURNS,
  SERIES,
  SUMMARY,
} from "../../testing/fakeApi";
import { HomePage } from "./HomePage";

/** An element's text as a reader sees it: bidi marks dropped, spaces collapsed. */
const text = (el: Element | null) =>
  (el?.textContent ?? "")
    .replace(/[\u200e\u200f\u2066-\u2069]/g, "")
    .replace(/\s+/g, " ")
    .trim();

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
});

describe("Home", () => {
  it("calls a property's negative cash what its manager is owed, not a loan", async () => {
    const homes = ACCOUNTS.map((a) => (a.id === 1 ? { ...a, account_kind: "property" } : a));
    fakeApi(portfolioRoutes({ "/api/accounts": homes }));
    renderWithProviders(<HomePage />);
    const owed = await screen.findByRole("link", { name: /חוב של 5,000\s₪ למנהל של Broker A/ });
    expect(owed).toBeInTheDocument();
    expect(screen.queryByText(/הלוואת מרג׳ין/)).not.toBeInTheDocument();
  });

  it("words a mortgage as a mortgage, beside what a manager is owed on the same home", async () => {
    const homes = ACCOUNTS.map((a) => (a.id === 1 ? { ...a, account_kind: "property" } : a));
    const owed = { ...ALLOCATION.holdings[1], is_mortgage: false };
    const mortgage = { ...owed, is_mortgage: true, value: "-300000", currency: "ILS" };
    fakeApi(
      portfolioRoutes({
        "/api/accounts": homes,
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [ALLOCATION.holdings[0], owed, mortgage],
        },
      }),
    );
    renderWithProviders(<HomePage />);
    expect(
      await screen.findByRole("link", { name: /אחרי משכנתה של 300,000\s₪ על Broker A/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /חוב של 5,000\s₪ למנהל של Broker A/ }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/הלוואת מרג׳ין/)).not.toBeInTheDocument();
  });

  it("words what is still to pay the seller of a home, not as a mortgage", async () => {
    const homes = ACCOUNTS.map((a) => (a.id === 1 ? { ...a, account_kind: "property" } : a));
    const owed = {
      ...ALLOCATION.holdings[1],
      is_mortgage: true,
      is_owed_to_seller: true,
      value: "-200000",
      currency: "ILS",
    };
    fakeApi(
      portfolioRoutes({
        "/api/accounts": homes,
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [ALLOCATION.holdings[0], owed],
        },
      }),
    );
    renderWithProviders(<HomePage />);
    expect(
      await screen.findByRole("link", { name: /אחרי חוב של 200,000\s₪ למוכר של Broker A/ }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/משכנתה/)).not.toBeInTheDocument();
  });

  it("shows net worth, this year's change, the margin loan and returns", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<HomePage />);
    const worth = await screen.findByRole("region", { name: "שווי נקי" });
    expect(worth).toHaveTextContent("100,000 ₪");
    expect(worth).toHaveTextContent("נכון ל־15/11/2026");
    // This year's change as a short sum: what was deposited, what the investments made, the change.
    const sum = [...worth.querySelectorAll("[data-fb='this-year'] dt")].map((dt) => [
      text(dt),
      text(dt.nextElementSibling),
    ]);
    expect(sum).toEqual([
      ["הפקדת (נטו)", "12,000 ₪"],
      ["ההשקעות הרוויחו", "+8,000 ₪†"],
      ["השינוי מאז 1 בינואר", "+20,000 ₪"],
    ]);
    // An account valued to an earlier day: the year's change is marked too.
    expect(worth).toHaveTextContent("+8,000 ₪†");
    // What the † means is said once, above the cards, never inside them.
    expect(worth).not.toHaveTextContent("מוקדם יותר");
    const loan = await within(worth).findByRole("link", {
      name: /הלוואת מרג׳ין של 5,000\s₪ ב־Broker A/,
    });
    expect(loan).toHaveAttribute("href", "#/allocation");

    const returns = screen.getByRole("region", { name: "תשואה על הכסף שלך (XIRR)" });
    expect(await within(returns).findByText("+8.2%")).toBeInTheDocument();
    expect(returns).toHaveTextContent("+6.1%");
    expect(returns).toHaveTextContent("בשנה, מאז 01/01/2024");
    expect(returns).toHaveTextContent("ריאלית: +3.1% בשנה");
    expect(returns).toHaveTextContent("+6.1%†");
    expect(returns).not.toHaveTextContent("מוקדם יותר");
  });

  it("words a net withdrawal, a loss and a year that starts after 1 January", async () => {
    const [first, second] = SUMMARY.lines;
    const total = SUMMARY.total;
    if (!total?.this_year) throw new Error("fixture");
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": {
          ...SUMMARY,
          lines: [first, { ...second, valued_to: null }],
          total: {
            ...total,
            this_year: {
              ...total.this_year,
              start: "2026-03-01",
              deposits: "-3000",
              gain: "-2000",
              change: "-5000",
            },
          },
        },
      }),
    );
    renderWithProviders(<HomePage />);
    const worth = await screen.findByRole("region", { name: "שווי נקי" });
    const sum = [...worth.querySelectorAll("[data-fb='this-year'] dt")].map((dt) => [
      text(dt),
      text(dt.nextElementSibling),
    ]);
    expect(sum).toEqual([
      ["משכת (נטו)", "-3,000 ₪"],
      ["ההשקעות הפסידו", "-2,000 ₪"],
      ["השינוי מאז 01/03/2026", "-5,000 ₪"],
    ]);
  });

  it("says once, above the cards, which accounts are valued to an earlier date", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<HomePage />);
    const notes = await screen.findByRole("note");
    expect(notes).toHaveTextContent("† חלק מהנתונים כוללים חשבון שמוערך לתאריך מוקדם יותר.");
    expect(screen.getAllByText(/מוקדם יותר/)).toHaveLength(1);
    // It comes before the cards.
    const worth = screen.getByRole("region", { name: "שווי נקי" });
    expect(notes.compareDocumentPosition(worth) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    const details = within(notes).getByRole("button", { name: "פירוט" });
    expect(details).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(details);
    const hide = within(notes).getByRole("button", { name: "הסתרה" });
    expect(hide).toHaveAttribute("aria-expanded", "true");
    const list = notes.querySelector("[data-fb='held-list']");
    expect(list).toHaveTextContent("Pension B · שווי נכון ל־30/09/2026");
    // Valued to a day this year: it has a gain or loss in this year's change.
    expect(list).not.toHaveTextContent("ללא רווח");
    // Once the opening animation ends, the list is read out like the rest of the page.
    expect(await within(notes).findByRole("link", { name: "פירוט בדף הנתונים" })).toHaveAttribute(
      "href",
      "#/data",
    );
  });

  it("says which account, known only before 1 January, has no gain this year", async () => {
    const [first, second] = SUMMARY.lines;
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": {
          ...SUMMARY,
          lines: [
            { ...first, valued_to: "2026-10-31" },
            { ...second, valued_to: "2025-12-31" },
          ],
        },
      }),
    );
    renderWithProviders(<HomePage />);
    const notes = await screen.findByRole("note");
    expect(notes).toHaveTextContent(
      "† חלק מהנתונים כוללים שני חשבונות שמוערכים לתאריך מוקדם יותר.",
    );
    fireEvent.click(within(notes).getByRole("button", { name: "פירוט" }));
    const rows = [...notes.querySelectorAll("[data-fb='held-list'] p")].map((r) => r.textContent);
    expect(rows).toEqual([
      "Broker A · שווי נכון ל־31/10/2026",
      "Pension B · שווי נכון ל־31/12/2025 · ללא רווח או הפסד השנה",
    ]);
  });

  it("has no notes line when every account is valued to the end date", async () => {
    const [first, second] = SUMMARY.lines;
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": { ...SUMMARY, lines: [first, { ...second, valued_to: null }] },
      }),
    );
    renderWithProviders(<HomePage />);
    const worth = await screen.findByRole("region", { name: "שווי נקי" });
    expect(worth).toHaveTextContent("+8,000 ₪");
    expect(worth).not.toHaveTextContent("†");
    expect(document.querySelector("[data-fb='held-notice']")).toBeNull();
  });

  it("says from when an account's history counts, with its name once", async () => {
    const [first, second] = SUMMARY.lines;
    const note = {
      code: "history_from",
      params: { account: "Broker A", date: "2026-03-01" },
      text: "x",
    };
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": { ...SUMMARY, lines: [{ ...first, notes: [note] }, second] },
      }),
    );
    renderWithProviders(<HomePage />);
    await waitFor(() => {
      expect(document.querySelector("[data-fb='account-note']")?.textContent).toBe(
        "Broker A: ההיסטוריה שלו נספרת מ־01/03/2026, כי משהו שהוחזק בו לפני כן אי אפשר להעריך.",
      );
    });
  });

  it("says a currency with no exchange rate at all without a day rates would begin on", async () => {
    const [first, second] = SUMMARY.lines;
    const notes = [
      {
        code: "history_from_no_rate",
        params: { account: "Broker A", date: "2026-03-01", currency: "EUR" },
        text: "English",
      },
      {
        code: "no_rate_at_all",
        params: { account: "Broker A", currency: "USD" },
        text: "English",
      },
      {
        code: "statement_no_rate_at_all",
        params: { account: "Broker A", date: "2026-02-28", currency: "GBP" },
        text: "English",
      },
    ];
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": { ...SUMMARY, lines: [{ ...first, notes }, second] },
      }),
    );
    renderWithProviders(<HomePage />);
    await waitFor(() => {
      expect(
        [...document.querySelectorAll("[data-fb='account-note']")].map((n) => n.textContent),
      ).toEqual([
        "Broker A: ההיסטוריה שלו נספרת מ־01/03/2026, כי לפני כן נדרש לו שער המרה של EUR, ואין שער כזה כלל.",
        "Broker A: אין כלל שער המרה של USD.",
        "Broker A: הדוחות החודשיים שלו עד 28/02/2026 לא נספרים: אין כלל שער המרה של GBP.",
      ]);
    });
  });

  it("warns, naming the period, when estimated prices are much of an account's value", async () => {
    const [first, second] = SUMMARY.lines;
    const note = {
      code: "estimated_prices_large",
      params: { account: "Broker A", start: "2026-03-09", end: "2026-04-29" },
      text: "x",
    };
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": { ...SUMMARY, lines: [{ ...first, notes: [note] }, second] },
      }),
    );
    renderWithProviders(<HomePage />);
    await waitFor(() => {
      expect(document.querySelector("[data-fb='account-note']")?.textContent).toBe(
        "Broker A: מ־09/03/2026 עד 29/04/2026, מחירים משוערים הם יותר מחמישית מהשווי שלו בחלק מהימים, ולכן הנתונים שלו לתקופה הזו גסים. מחירים לניירות האלה, היכן שדף הנתונים מציע להוסיף אותם, יחליפו את ההערכות.",
      );
    });
  });

  it("says under the total which account counts at an old value, from when and why", async () => {
    fakeApi(portfolioRoutes({ "/api/analytics/summary": { ...SUMMARY, outdated: [OUTDATED] } }));
    renderWithProviders(<HomePage />);
    const worth = await screen.findByRole("region", { name: "שווי נקי" });
    const line = await within(worth).findByText(
      (_, el) =>
        el?.getAttribute("data-fb") === "outdated" &&
        el.textContent.startsWith("Broker A: לא עדכני, נכון ל־09/11/2026."),
    );
    expect(line).toHaveTextContent("World ETF");
    // The name alone is isolated: the colon stays on its Hebrew side.
    expect(within(line).getByText("Broker A").tagName).toBe("BDI");
    expect(within(worth).getByRole("link", { name: "לדף הנתונים" })).toHaveAttribute(
      "href",
      "#/data",
    );
  });

  it("names an account behind its expected report, and the files waiting for an answer", async () => {
    const [broker, pension] = HEALTH;
    if (!broker || !pension) throw new Error("health");
    fakeApi(
      portfolioRoutes({
        "/api/health/quiet": [{}],
        "/api/health/open-counts": { questions: 1, held_files: 2, stale: 2 },
        "/api/health/accounts": [
          { ...broker, stale: true, due_by: "2026-11-10", held_imports: 2 },
          { ...pension, status: "ok", stale: true, due_by: null, data_as_of: null },
        ],
      }),
    );
    renderWithProviders(<HomePage />);
    const fresh = await screen.findByRole("region", { name: "עדכניות הנתונים" });
    expect(await within(fresh).findByText("0 מתוך 2 חשבונות מעודכנים")).toBeInTheDocument();
    expect(
      within(fresh).getByText("Broker A: דוח היה צריך להגיע עד 10/11/2026"),
    ).toBeInTheDocument();
    expect(within(fresh).getByText("Pension B: עוד אין דוחות")).toBeInTheDocument();
    expect(within(fresh).getByText("שני קבצים מחכים לתשובה שלך")).toBeInTheDocument();
    // The held files aren't counted again among the questions (Data's badge has all three).
    expect(
      await within(fresh).findByText("שאלה פתוחה אחת: לתשובה בדף הנתונים"),
    ).toBeInTheDocument();
  });

  it("shows freshness and the breakdown, which opens groups and accounts", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/health/quiet": [{}, {}],
        "/api/health/open-counts": { questions: 2, held_files: 0, stale: 1 },
      }),
    );
    renderWithProviders(<HomePage />);
    const fresh = await screen.findByRole("region", { name: "עדכניות הנתונים" });
    expect(await within(fresh).findByText("1 מתוך 2 חשבונות מעודכנים")).toBeInTheDocument();
    expect(within(fresh).getByText("Pension B: כדאי לבדוק את הנתונים")).toBeInTheDocument();
    expect(
      await within(fresh).findByText("שתי שאלות פתוחות: לתשובה בדף הנתונים"),
    ).toBeInTheDocument();

    const table = screen.getByRole("region", { name: "פירוט" });
    // The first group starts open; its account opens to its holdings.
    expect(await within(table).findByText("Broker A")).toBeInTheDocument();
    expect(within(table).getByText("ברוקר")).toBeInTheDocument();
    expect(within(table).queryByText("Pension B")).not.toBeInTheDocument();
    // A group and an account open Returns scoped to them.
    expect(within(table).getByRole("link", { name: /השקעות נזילות/ })).toHaveAttribute(
      "href",
      "?scope=investments#/returns",
    );
    expect(within(table).getByRole("link", { name: /Broker A/ })).toHaveAttribute(
      "href",
      "?account=1#/returns",
    );
    fireEvent.click(within(table).getByRole("button", { name: "פתיחת Broker A" }));
    expect(await within(table).findByText("World ETF")).toBeInTheDocument();
    // A security opens its details on Returns; cash has none.
    expect(within(table).getByRole("link", { name: /World ETF/ })).toHaveAttribute(
      "href",
      "?account=1&security=10&in=1#/returns",
    );
    expect(within(table).queryByRole("link", { name: /מזומן/ })).toBeNull();
    expect(within(table).getByText("מזומן (USD)")).toBeInTheDocument();
    const etf = within(table).getByText("World ETF").closest("tr");
    expect(etf).toHaveTextContent("150.5");
    expect(etf).toHaveTextContent("120.00");
    expect(within(table).getByText("מזומן (USD)").closest("tr")).toHaveTextContent("—");
    expect(await within(table).findByText("+11.0%")).toBeInTheDocument();
    expect(
      requests.some(
        (u) => u.searchParams.get("by") === "security" && u.searchParams.get("account_id") === "1",
      ),
    ).toBe(true);
    fireEvent.click(within(table).getByRole("button", { name: "פתיחת חיסכון פנסיוני" }));
    expect(await within(table).findByText("Pension B")).toBeInTheDocument();
    expect(within(table).getByText("30/09/2026")).toBeInTheDocument();
    expect(table).toHaveTextContent("† מחושב עד התאריך שמצוין");
    fireEvent.click(within(table).getByRole("button", { name: "סגירת השקעות נזילות" }));
    expect(within(table).queryByText("Broker A")).not.toBeInTheDocument();
    expect(within(table).getByText("סה״כ")).toBeInTheDocument();

    // The donut is by asset class: the legend has the class shares, not the accounts.
    const donut = screen.getByRole("region", { name: "לפי סוג נכס" });
    expect(within(donut).getByRole("img", { name: "לפי סוג נכס" })).toBeInTheDocument();
    expect(within(donut).getByText("מניות")).toBeInTheDocument();
    expect(within(donut).getByText("37.1%")).toBeInTheDocument();
    expect(within(donut).getByRole("link", { name: "להקצאה המלאה" })).toBeInTheDocument();
  });

  it("shows the leverage line and the unclassified share under the class donut", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          by_class: [
            ...ALLOCATION.by_class,
            {
              key: "unclassified",
              value: "5000",
              share: 0.05,
              estimated: false,
              guaranteed_value: "0",
              guaranteed_share: null,
            },
            {
              key: "leverage",
              value: "-5000",
              share: -0.05,
              estimated: false,
              guaranteed_value: "0",
              guaranteed_share: null,
            },
          ],
        },
      }),
    );
    renderWithProviders(<HomePage />);
    const donut = await screen.findByRole("region", { name: "לפי סוג נכס" });
    expect(
      within(donut).getByText(/סוגי הנכסים מסתכמים ב־105% כי לחלק מהקרנות או ממסלולי הפנסיה/),
    ).toBeInTheDocument();
    expect(within(donut).getByText(/5.0% מהם עדיין לא מסווגים/)).toBeInTheDocument();
    // Leverage is a line of its own, never a slice.
    expect(within(donut).queryByText("מינוף")).not.toBeInTheDocument();
  });

  it("hides the class donut when the allocation can't load", async () => {
    fakeApi(portfolioRoutes({ "/api/analytics/allocation": () => failure() }));
    renderWithProviders(<HomePage />);
    await screen.findByRole("region", { name: "פירוט" });
    await waitFor(() => {
      expect(screen.queryByRole("region", { name: "לפי סוג נכס" })).not.toBeInTheDocument();
    });
  });

  it("shows the breakdown as cards on a phone", async () => {
    media.phoneWidth = true;
    fakeApi(portfolioRoutes());
    renderWithProviders(<HomePage />);
    const table = await screen.findByRole("region", { name: "פירוט" });
    expect(await within(table).findByText("Broker A")).toBeInTheDocument();
    expect(within(table).queryByRole("table")).not.toBeInTheDocument();
    expect(within(table).getAllByRole("listitem").length).toBeGreaterThan(2);
    fireEvent.click(within(table).getByRole("button", { name: "פתיחת Broker A" }));
    expect((await within(table).findByText("World ETF")).closest("li")).toHaveTextContent("150.5");
  });

  it("charts wealth over time and changes its range", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<HomePage />);
    const slider = await screen.findByRole("slider", {
      name: "שווי התיק מול ההפקדות נטו לאורך זמן",
    });
    expect(slider).toHaveAttribute("aria-valuetext", expect.stringContaining("15/11/2026"));
    fireEvent.click(screen.getByRole("button", { name: "שנה" }));
    await waitFor(() => {
      expect(requests.some((u) => u.searchParams.get("start") === "2025-11-15")).toBe(true);
    });
    expect(screen.getByRole("button", { name: "שנה" })).toHaveAttribute("aria-pressed", "true");
  });

  it("says what to do when nothing can be valued yet", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": {
          ...SUMMARY,
          lines: [],
          total: null,
          group_totals: [],
          left_out: [1, 2],
        },
      }),
    );
    renderWithProviders(<HomePage />);
    expect(await screen.findByText(/חשבונות לא נכללים/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "לדף הנתונים" })).toHaveAttribute("href", "#/data");
  });

  it("shows the accounts as the top level when there is one group", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": {
          ...SUMMARY,
          group_totals: [],
          lines: SUMMARY.lines.slice(0, 1),
          left_out: [2],
        },
      }),
    );
    renderWithProviders(<HomePage />);
    const table = await screen.findByRole("region", { name: "פירוט" });
    expect(await within(table).findByText("Broker A")).toBeInTheDocument();
    expect(screen.getByText(/חשבון אחד לא נכלל/)).toBeInTheDocument();
  });

  describe("a portfolio with properties", () => {
    const nothing = { ...SUMMARY, lines: [], total: null, group_totals: [] };
    /** The page's text once it says `expected`, with the name in its place. */
    const said = (key: string) =>
      key.replace("<names/>", HOME_ABROAD.display_name).replace(/\s+/g, " ");

    it.each([
      ["he", he],
      ["en", en],
    ] as const)(
      "says a property left out only lacks an exchange rate (%s)",
      async (lang, words) => {
        window.localStorage.setItem("tik-language", lang);
        fakeApi(
          portfolioRoutes({
            "/api/accounts": [...ACCOUNTS, HOME_ABROAD],
            "/api/analytics/summary": { ...SUMMARY, left_out: [3], problems: [NO_RATE] },
          }),
        );
        const { container } = renderWithProviders(<HomePage />);
        await waitFor(() => {
          expect(text(container.querySelector("[data-fb='property-no-rate']"))).toBe(
            said(words.property.noRate),
          );
        });
        expect(container).not.toHaveTextContent(
          words.analytics.leftOut_one.replace("{{count}}", "1"),
        );
      },
    );

    it("counts an account that isn't a property beside it", async () => {
      fakeApi(
        portfolioRoutes({
          "/api/accounts": [...ACCOUNTS, HOME_ABROAD],
          "/api/analytics/summary": { ...SUMMARY, left_out: [2, 3], problems: [NO_RATE] },
        }),
      );
      const { container } = renderWithProviders(<HomePage />);
      expect(await screen.findByText(/חשבון אחד לא נכלל/)).toBeInTheDocument();
      expect(text(container.querySelector("[data-fb='property-no-rate']"))).toBe(
        said(he.property.noRate),
      );
    });

    it("keeps the usual words for a property left out for another reason", async () => {
      fakeApi(
        portfolioRoutes({
          "/api/accounts": [...ACCOUNTS, HOME_ABROAD],
          "/api/analytics/summary": { ...SUMMARY, left_out: [3], problems: [] },
        }),
      );
      const { container } = renderWithProviders(<HomePage />);
      expect(await screen.findByText(/חשבון אחד לא נכלל/)).toBeInTheDocument();
      expect(container.querySelector("[data-fb='property-no-rate']")).toBeNull();
    });

    it("has no freshness card, nor a link to Data, when nothing expects a report", async () => {
      fakeApi(
        portfolioRoutes({
          "/api/accounts": [HOME_ABROAD],
          "/api/health/accounts": [],
          "/api/analytics/summary": { ...nothing, left_out: [3], problems: [NO_RATE] },
        }),
      );
      const { container } = renderWithProviders(<HomePage />);
      await waitFor(() => {
        expect(container.querySelector("[data-fb='property-no-rate']")).not.toBeNull();
        expect(screen.queryByRole("region", { name: he.home.freshness })).toBeNull();
      });
      expect(screen.queryByRole("link", { name: he.analytics.toData })).toBeNull();
    });

    it("keeps the card, without a count, while a file waits for an answer", async () => {
      fakeApi(
        portfolioRoutes({
          "/api/accounts": [HOME_ABROAD],
          "/api/health/accounts": [],
          "/api/health/open-counts": { questions: 0, held_files: 1, stale: 0 },
        }),
      );
      renderWithProviders(<HomePage />);
      const card = await screen.findByRole("region", { name: he.home.freshness });
      expect(await within(card).findByText(he.home.filesWaiting_one)).toBeInTheDocument();
      expect(card).not.toHaveTextContent(/מתוך/);
    });
  });

  it("counts the accounts the summary left out, not those the returns total left out", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": {
          ...SUMMARY,
          group_totals: [],
          lines: SUMMARY.lines.slice(0, 1),
          left_out: [2], // account 2 is left out of the summary
        },
        "/api/analytics/returns": { ...RETURNS, left_out: [1] }, // an account without returns is still in the total
      }),
    );
    renderWithProviders(<HomePage />);
    expect(await screen.findByText(/חשבון אחד לא נכלל/)).toBeInTheDocument();
    expect(screen.queryByText(/שני חשבונות לא נכללים/)).not.toBeInTheDocument();
  });

  describe("a total with no real return", () => {
    const SINCE = { code: "cpi_starts_later", params: { since: "1985-02-16" }, text: "x" };
    const UNTIL = { code: "cpi_ends_earlier", params: { until: "2026-10-14" }, text: "x" };
    const NONE = { code: "no_cpi", params: {}, text: "x" };
    const returnCard = async (over: Partial<typeof SUMMARY>) => {
      if (!SUMMARY.total) throw new Error("fixture");
      const total = { ...SUMMARY.total, real: null };
      fakeApi(portfolioRoutes({ "/api/analytics/summary": { ...SUMMARY, total, ...over } }));
      renderWithProviders(<HomePage />);
      const card = await screen.findByRole("region", { name: "תשואה על הכסף שלך (XIRR)" });
      await within(card).findByText("+8.2%");
      return card;
    };

    it.each([
      [SINCE, he.notes.cpi_starts_later.replace("{{since}}", "16/02/1985")],
      [UNTIL, he.notes.cpi_ends_earlier.replace("{{until}}", "14/10/2026")],
      [NONE, he.notes.no_cpi],
    ])("says why in its place: $code", async (problem, words) => {
      const card = await returnCard({ problems: [NO_RATE, problem] });
      expect(text(card)).toContain(words);
      // Only that reason: what else is missing isn't about the real return.
      expect(text(card).match(/ריאלית/g)).toHaveLength(1);
      expect(text(card)).not.toContain("שער");
    });

    it("says nothing in dollars, where there is never a real return", async () => {
      const card = await returnCard({ currency: "USD", problems: [SINCE] });
      expect(card).not.toHaveTextContent("ריאלית");
    });

    it("says nothing beside a real return that is shown", async () => {
      const card = await returnCard({ total: SUMMARY.total, problems: [SINCE] });
      expect(card).toHaveTextContent("ריאלית: +3.1% בשנה");
      expect(card).not.toHaveTextContent("16/02/1985");
    });
  });

  it("names an account in the total that the year's return leaves out", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/returns": { ...RETURNS, left_out: [2] },
      }),
    );
    renderWithProviders(<HomePage />);
    const card = await screen.findByRole("region", { name: "תשואה על הכסף שלך (XIRR)" });
    const note = await within(card).findByText(/התשואה השנה לא כוללת את/);
    expect(note).toHaveTextContent("התשואה השנה לא כוללת את Pension B.");
    expect(within(note).getByText("Pension B").tagName).toBe("BDI");
  });

  it("doesn't say what the year's return leaves out when that figure isn't shown", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/returns": { ...RETURNS, rows: [], left_out: [2] },
      }),
    );
    renderWithProviders(<HomePage />);
    const card = await screen.findByRole("region", { name: "תשואה על הכסף שלך (XIRR)" });
    await within(card).findByText("ריאלית: +3.1% בשנה");
    expect(within(card).queryByText(/לא כוללת את/)).not.toBeInTheDocument();
  });

  it("says right under the total which accounts it is without, each name in its own element", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": { ...SUMMARY, left_out: [1, 2] },
      }),
    );
    renderWithProviders(<HomePage />);
    const worth = await screen.findByRole("region", { name: "שווי נקי" });
    const notice = await within(worth).findByText(/לא כולל את/);
    expect(notice).toHaveTextContent("לא כולל את Broker A, Pension B");
    expect(within(notice).getByText("Broker A").tagName).toBe("BDI"); // the name alone
    expect(within(notice).getByText("Pension B").tagName).toBe("BDI");
  });

  it("says, without opening anything, which price is old and from which day", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": {
          ...SUMMARY,
          approximate_values: [
            {
              what: "price" as const,
              name: "World ETF (1234567)",
              kind: "last_price" as const,
              days: 11,
              first: "2026-11-05",
              last: SUMMARY.end,
              security_id: 10,
              as_of: "2026-11-04",
              in_value: true,
            },
            {
              what: "rate" as const,
              name: "USD",
              kind: "last_rate" as const,
              days: 3,
              first: "2026-11-13",
              last: SUMMARY.end,
              security_id: null,
              as_of: "2026-11-02",
              in_value: true,
            },
            {
              // Used elsewhere in the history: not what the total rests on.
              what: "price" as const,
              name: "Old Fund (7)",
              kind: "last_price" as const,
              days: 2,
              first: "2026-03-01",
              last: "2026-03-02",
              security_id: 11,
              as_of: "2026-02-20",
              in_value: false,
            },
          ],
        },
      }),
    );
    renderWithProviders(<HomePage />);
    const worth = await screen.findByRole("region", { name: "שווי נקי" });
    const price = await within(worth).findByText(/המחיר האחרון הידוע של/);
    expect(price).toHaveTextContent("המחיר האחרון הידוע של World ETF הוא מ־04/11/2026.");
    expect(worth).toHaveTextContent("שער החליפין האחרון הידוע של USD הוא מ־02/11/2026.");
    expect(worth).not.toHaveTextContent("Old Fund");
    expect(within(worth).getByRole("link", { name: "לעדכון המחירים בדף הנתונים" })).toHaveAttribute(
      "href",
      "#/data",
    );
    // The name opens the security's details.
    fireEvent.click(within(worth).getByRole("button", { name: "World ETF" }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("offers a retry when the summary fails", async () => {
    fakeApi(portfolioRoutes({ "/api/analytics/summary": () => failure() }));
    renderWithProviders(<HomePage />);
    expect(await screen.findByRole("button", { name: "ניסיון חוזר" })).toBeInTheDocument();
  });

  it("says which prices were estimated, and when the total leaves an account out", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": {
          ...SUMMARY,
          left_out: [2],
          approximate_values: [
            {
              what: "price" as const,
              name: "Fund Y (123)",
              kind: "estimated" as const,
              days: 93,
              first: "2022-01-03",
              last: "2024-08-30",
              security_id: null,
              as_of: null,
              in_value: false,
            },
          ],
        },
        "/api/analytics/value-series": {
          ...SERIES,
          approximate: [
            {
              ...{
                what: "price" as const,
                name: "Fund Y (123)",
                kind: "estimated" as const,
                days: 93,
                first: "2022-01-03",
                last: "2024-08-30",
              },
              name: "Fund W (456)",
            },
          ],
        },
        "/api/analytics/returns": { ...RETURNS, left_out: [2] },
      }),
    );
    renderWithProviders(<HomePage />);
    await waitFor(() => {
      expect(screen.getAllByText(/נייר אחד/)).toHaveLength(2); // the summary's and the chart's
    });
    expect(screen.getByText(/חשבון אחד לא נכלל/)).toBeInTheDocument();
  });
});
