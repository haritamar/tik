import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import { createI18n } from "../../i18n";
import { media } from "../../setupTests";
import {
  COSTS,
  COSTS_MINIMUM,
  failure,
  fakeApi,
  portfolioRoutes,
  renderWithProviders,
  requests,
} from "../../testing/fakeApi";
import { costBars, CostsPage, typesIn, yearName } from "./CostsPage";

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
});

describe("Costs", () => {
  it("shows this year with its pace and last year's same period, last year and all time", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<CostsPage />);
    const ytd = (await screen.findByText("עלויות 2026 עד היום · חלקי"))
      .parentElement as HTMLElement;
    // One total, with the fund fees in it; the line under it says how much of it they are.
    expect(ytd).toHaveTextContent("520 ₪");
    expect(ytd).toHaveTextContent("0.52% מהנכסים עד 15/11, לא בחישוב שנתי");
    expect(ytd).toHaveTextContent("בקצב שנתי כ־590 ₪ · באותה תקופה ב־2025: 450 ₪");
    expect(ytd).toHaveTextContent("מתוכם דמי ניהול בקרנות (הערכה): 20 ₪");
    expect(ytd).not.toHaveTextContent("לפחות");
    const last = screen.getByText("עלויות 2025").parentElement;
    expect(last).toHaveTextContent("0.52% מהנכסים, שנה מלאה");
    expect(last).toHaveTextContent("מתוכם דמי ניהול בקרנות (הערכה): 20 ₪");
    const every = screen.getByText("עלויות מאז 01/01/2025").parentElement;
    expect(every).toHaveTextContent("1,040 ₪");
    expect(every).toHaveTextContent("מתוכם דמי ניהול בקרנות (הערכה): 40 ₪");
    // Everything is complete: no notice, no separate fund fees card, no "not in the total".
    expect(screen.queryByText(/לא נספרו|לא נספרה/)).not.toBeInTheDocument();
    expect(screen.queryByText(/כלולים במחיר הקרן/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "% מהנכסים" }));
    expect(ytd).toHaveTextContent("0.52%");
    expect(ytd).toHaveTextContent("בקצב שנתי כ־0.59%");
    expect(ytd).toHaveTextContent("מתוכם דמי ניהול בקרנות (הערכה): 0.02%");
    expect(screen.getByText("כאחוז מהשווי הממוצע באותה שנה")).toBeInTheDocument();
    expect(screen.getByText("מהשווי הממוצע מאז 01/01/2025, לא בחישוב שנתי")).toBeInTheDocument();
  });

  it("stacks each year's costs by type, fund fees included, and tables a chosen year", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<CostsPage />);
    const chart = await screen.findByRole("region", { name: "עלויות לפי שנה" });
    const year = within(chart).getByRole("button", { name: /^2025, / });
    fireEvent.focus(year);
    const tip = within(chart).getByRole("status");
    expect(tip).toHaveTextContent("דמי ניהול בקרנות (הערכה)20 ₪");
    expect(tip).toHaveTextContent("סה״כ520 ₪");
    expect(chart.querySelectorAll("[data-bar]").length).toBeGreaterThan(2);

    const table = screen.getByRole("region", { name: "לפי חשבון" });
    expect(within(table).getByRole("button", { name: "2026" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(within(table).getByText("% מהנכסים, עד היום")).toBeInTheDocument();
    fireEvent.click(within(table).getByRole("button", { name: "2025" }));
    expect(within(table).getByText("% מהנכסים")).toBeInTheDocument();
    expect(within(table).getByText("Pension B")).toBeInTheDocument();
    expect(within(table).getByText("—")).toBeInTheDocument();
  });

  it("puts the fund fees column before the total, with the same total in every row", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<CostsPage />);
    const table = await screen.findByRole("region", { name: "לפי חשבון" });
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((h) => h.textContent);
    expect(headers).toEqual([
      "חשבון",
      "דמי ניהול וחשבון",
      "עמלות מסחר",
      "עמלות קריפטו",
      "דמי ניהול בקרנות (הערכה)",
      "סה״כ",
      "% מהנכסים, עד היום",
    ]);
    const row = (name: string | RegExp) =>
      within(table).getByRole("rowheader", { name }).parentElement;
    expect(row("סה״כ")).toHaveTextContent("20 ₪"); // the fund fees
    expect(row("סה״כ")).toHaveTextContent("300 ₪"); // the total, from the API
    const chart = screen.getByRole("region", { name: "עלויות לפי שנה" });
    expect(chart).not.toHaveTextContent(/כלולים במחיר הקרן/);
  });

  it("shows fund fees that could not be counted as unknown, and the total as a minimum", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/costs": {
          ...COSTS,
          rows: COSTS.rows.map((r) =>
            r.account_id === 2 && r.year === 2025
              ? {
                  ...r,
                  fund_fees: null,
                  fund_fees_state: "unknown" as const,
                  total: "200",
                  total_is_minimum: true,
                  funds_without_fee: [11],
                }
              : r,
          ),
        },
      }),
    );
    renderWithProviders(<CostsPage />);
    const table = await screen.findByRole("region", { name: "לפי חשבון" });
    fireEvent.click(within(table).getByRole("button", { name: "2025" }));
    const row = within(table).getByRole("rowheader", { name: /Pension B/ })
      .parentElement as HTMLElement;
    expect(within(row).getByTitle("לא ניתן היה לספור")).toHaveTextContent("—");
    expect(row).toHaveTextContent("לפחות 200 ₪");
    // The year's other account has no mark.
    expect(
      within(table).getByRole("rowheader", { name: /Broker A/ }).parentElement,
    ).not.toHaveTextContent("לפחות");
  });

  it("marks a minimum everywhere it reaches, names its own funds and links to Data", async () => {
    fakeApi(portfolioRoutes({ "/api/analytics/costs": COSTS_MINIMUM }));
    renderWithProviders(<CostsPage />);
    const ytd = (await screen.findByText("עלויות 2026 עד היום · חלקי"))
      .parentElement as HTMLElement;
    expect(ytd).toHaveTextContent("לפחות 520 ₪");
    expect(ytd).toHaveTextContent("לפחות 0.52% מהנכסים עד 15/11, לא בחישוב שנתי");
    expect(ytd).toHaveTextContent("בקצב שנתי של לפחות כ־590 ₪");
    expect(ytd).toHaveTextContent("מתוכם דמי ניהול בקרנות (הערכה): לפחות 20 ₪");
    // Its own funds, named with a link, each with its own reason.
    expect(ytd).toHaveTextContent("לקרן הזו אין נתון דמי ניהול");
    expect(await within(ytd).findByRole("button", { name: "World ETF" })).toBeInTheDocument();
    expect(ytd).toHaveTextContent("לא ניתן היה לשערך את הקרן הזו");
    expect(await within(ytd).findByRole("button", { name: "Pension track" })).toBeInTheDocument();
    expect(within(ytd).getByRole("link", { name: "לדף הנתונים" })).toHaveAttribute(
      "href",
      "#/data",
    );
    // Only this year's side is a minimum: the page says the comparison is approximate.
    expect(ytd).toHaveTextContent("באותה תקופה ב־2025: 450 ₪");
    expect(ytd).toHaveTextContent("הסכום השנה הוא מינימום והסכום אשתקד שלם");
    const last = screen.getByText("עלויות 2025").parentElement as HTMLElement;
    expect(last).not.toHaveTextContent("לפחות");
    expect(last).toHaveTextContent("0.52% מהנכסים, שנה מלאה");
    const every = screen.getByText("עלויות מאז 01/01/2025").parentElement as HTMLElement;
    expect(every).toHaveTextContent("לפחות 1,040 ₪");
    expect(every).toHaveTextContent("מתוכם דמי ניהול בקרנות (הערכה): לפחות 40 ₪");
    expect(screen.queryByRole("button", { name: /לא נספרו/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "% מהנכסים" }));
    expect(ytd).toHaveTextContent("לפחות 0.52%");
    expect(ytd).toHaveTextContent("בקצב שנתי של לפחות כ־0.59%");
    expect(ytd).toHaveTextContent("מתוכם דמי ניהול בקרנות (הערכה): לפחות 0.02%");
    expect(ytd).toHaveTextContent("באותה תקופה ב־2025: 0.45%");
    expect(every).toHaveTextContent("לפחות 1.04%");
  });

  it("carries the mark into last year's note, in both units", async () => {
    const minimum = {
      total_is_minimum: true,
      fund_fees_state: "minimum" as const,
      funds_unvalued: [11],
    };
    fakeApi(
      portfolioRoutes({
        "/api/analytics/costs": {
          ...COSTS,
          totals: COSTS.totals.map((r) => (r.year === 2025 ? { ...r, ...minimum } : r)),
        },
      }),
    );
    renderWithProviders(<CostsPage />);
    const last = (await screen.findByText("עלויות 2025")).parentElement as HTMLElement;
    expect(last).toHaveTextContent("לפחות 520 ₪");
    expect(last).toHaveTextContent("לפחות 0.52% מהנכסים, שנה מלאה");
    expect(last).toHaveTextContent("מתוכם דמי ניהול בקרנות (הערכה): לפחות 20 ₪");
    fireEvent.click(screen.getByRole("button", { name: "% מהנכסים" }));
    expect(last).toHaveTextContent("לפחות 0.52%");
    expect(last).toHaveTextContent("לפחות 0.04%");
  });

  it("marks the chart's tooltip and total, and puts no second mark under the year", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/costs": {
          ...COSTS,
          totals: COSTS.totals.map((r) =>
            r.year === 2025
              ? { ...r, total_is_minimum: true, fund_fees_state: "minimum" as const }
              : r,
          ),
        },
      }),
    );
    renderWithProviders(<CostsPage />);
    const chart = await screen.findByRole("region", { name: "עלויות לפי שנה" });
    fireEvent.focus(within(chart).getByRole("button", { name: /^2025, / }));
    const tip = within(chart).getByRole("status");
    expect(tip).toHaveTextContent("דמי ניהול בקרנות (הערכה)לפחות 20 ₪");
    expect(tip).toHaveTextContent("סה״כלפחות 520 ₪");
    expect((chart.textContent.match(/לפחות/g) ?? []).length).toBe(3); // the bar's total, the tooltip's fund fees and total
    fireEvent.click(screen.getByRole("button", { name: "% מהנכסים" }));
    fireEvent.focus(within(chart).getByRole("button", { name: /^2025, / }));
    expect(within(chart).getByRole("status")).toHaveTextContent("לפחות 0.52%");
  });

  it("names the accounts left out next to each headline they are missing from", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/costs": {
          ...COSTS,
          to_date: {
            ...COSTS.to_date,
            total_is_minimum: true,
            accounts_left_out: [2],
          } as NonNullable<typeof COSTS.to_date>,
        },
      }),
    );
    renderWithProviders(<CostsPage />);
    const ytd = (await screen.findByText("עלויות 2026 עד היום · חלקי"))
      .parentElement as HTMLElement;
    expect(ytd).toHaveTextContent("לפחות 520 ₪");
    expect(ytd).toHaveTextContent(
      "העלויות של החשבון הזה לא ידועות, או לא ידועות לכל הימים האלה: Pension B",
    );
    expect(screen.getByText("עלויות 2025").parentElement).not.toHaveTextContent("לא ידועות");
  });

  it("has no percentage while an account is left out, and says why once", async () => {
    const left = {
      total_is_minimum: true,
      accounts_left_out: [2],
      share: null,
      pace_share: null,
      fund_fees_share: null,
      fund_fees_state: "minimum" as const,
      funds_without_fee: [10],
    };
    fakeApi(
      portfolioRoutes({
        "/api/analytics/costs": {
          ...COSTS,
          to_date: { ...COSTS.to_date, ...left } as NonNullable<typeof COSTS.to_date>,
          totals: COSTS.totals.map((r) => (r.year === 2026 ? { ...r, ...left } : r)),
        },
      }),
    );
    renderWithProviders(<CostsPage />);
    const ytd = (await screen.findByText("עלויות 2026 עד היום · חלקי"))
      .parentElement as HTMLElement;
    // In shekels the total and the pace keep "at least", with the account named and a link to Data.
    expect(ytd).toHaveTextContent("לפחות 520 ₪");
    expect(ytd).toHaveTextContent("בקצב שנתי של לפחות כ־590 ₪");
    expect(ytd).toHaveTextContent(
      "העלויות של החשבון הזה לא ידועות, או לא ידועות לכל הימים האלה: Pension B",
    );
    expect(ytd).not.toHaveTextContent("לפחות:");
    expect(within(ytd).getByRole("link", { name: "לדף הנתונים" })).toBeInTheDocument();
    // One short note under the chart and the table: the parts are without that account.
    const chart = screen.getByRole("region", { name: "עלויות לפי שנה" });
    expect(chart).toHaveTextContent("המספרים כאן הם בלי העלויות של Pension B");
    expect(screen.getByRole("region", { name: "לפי חשבון" })).toHaveTextContent(
      "המספרים כאן הם בלי העלויות של Pension B",
    );
    // In %: no percentage anywhere, and only the reason that explains it.
    fireEvent.click(screen.getByRole("button", { name: "% מהנכסים" }));
    expect(ytd).toHaveTextContent("אין אחוז: העלויות והנכסים של Pension B לא ידועים");
    expect(ytd).not.toHaveTextContent("אין נתון דמי ניהול");
    expect(ytd).not.toHaveTextContent("בקצב שנתי");
    expect(ytd).not.toHaveTextContent("מתוכם");
    expect(ytd).not.toHaveTextContent("לפחות 0.");
  });

  it("keeps the comma after a name that wraps on the name's last line", async () => {
    fakeApi(portfolioRoutes({ "/api/analytics/costs": COSTS_MINIMUM }));
    renderWithProviders(<CostsPage />);
    const [link] = await screen.findAllByRole("button", { name: "World ETF" });
    expect(link).toHaveStyle({ display: "inline" });
    // Not a <button>, which browsers lay out as one block; it still works by keyboard.
    expect(link?.tagName).toBe("SPAN");
    expect(link).toHaveAttribute("tabindex", "0");
    fireEvent.keyDown(link as HTMLElement, { key: "Enter" });
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("says which fund leaves a period without a percentage, and compares nothing then", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/costs": {
          ...COSTS_MINIMUM,
          to_date: {
            ...COSTS_MINIMUM.to_date,
            share: null,
            pace_share: null,
            fund_fees_share: null,
          } as NonNullable<typeof COSTS.to_date>,
        },
      }),
    );
    renderWithProviders(<CostsPage />);
    const ytd = (await screen.findByText("עלויות 2026 עד היום · חלקי"))
      .parentElement as HTMLElement;
    expect(ytd).toHaveTextContent("ההשוואה");
    fireEvent.click(screen.getByRole("button", { name: "% מהנכסים" }));
    expect(ytd).toHaveTextContent("לא ניתן היה לשערך את הקרן הזו");
    expect(ytd).not.toHaveTextContent("אין נתון דמי ניהול");
    expect(ytd).not.toHaveTextContent("ההשוואה");
  });

  it("cuts a long list of funds, with a toggle", async () => {
    const many = Array.from({ length: 5 }, (_, i) => 100 + i);
    fakeApi(
      portfolioRoutes({
        "/api/analytics/costs": {
          ...COSTS,
          to_date: {
            ...COSTS.to_date,
            total_is_minimum: true,
            fund_fees_state: "minimum" as const,
            funds_without_fee: many,
          } as NonNullable<typeof COSTS.to_date>,
        },
      }),
    );
    renderWithProviders(<CostsPage />);
    const ytd = (await screen.findByText("עלויות 2026 עד היום · חלקי"))
      .parentElement as HTMLElement;
    expect(ytd).toHaveTextContent("ועוד 3");
    fireEvent.click(within(ytd).getByRole("button", { name: "הצגת הכול" }));
    expect(ytd).not.toHaveTextContent("ועוד 3");
    expect(within(ytd).getAllByRole("button", { name: /^10\d$/ })).toHaveLength(5);
  });

  it("leaves a sentence out when there is no percentage to put in it", async () => {
    const none = { share: null, pace_share: null, fund_fees_share: null };
    fakeApi(
      portfolioRoutes({
        "/api/analytics/costs": {
          ...COSTS,
          to_date: { ...COSTS.to_date, ...none, total_is_minimum: true } as NonNullable<
            typeof COSTS.to_date
          >,
          same_period_last_year: { ...COSTS.same_period_last_year, ...none } as NonNullable<
            typeof COSTS.same_period_last_year
          >,
          totals: COSTS.totals.map((r) => ({ ...r, share: null, fund_fees_share: null })),
        },
      }),
    );
    renderWithProviders(<CostsPage />);
    await screen.findByText("עלויות 2026 עד היום · חלקי");
    fireEvent.click(screen.getByRole("button", { name: "% מהנכסים" }));
    const ytd = screen.getByText("עלויות 2026 עד היום · חלקי").parentElement as HTMLElement;
    expect(ytd).not.toHaveTextContent("מתוכם");
    expect(ytd).not.toHaveTextContent("בקצב שנתי");
    expect(ytd).not.toHaveTextContent("באותה תקופה");
    const last = screen.getByText("עלויות 2025").parentElement as HTMLElement;
    expect(last).toHaveTextContent("שנה מלאה");
    for (const card of [ytd, last]) {
      expect((card.textContent.match(/עדיין אין אחוז/g) ?? []).length).toBeLessThanOrEqual(1);
    }
    expect(last).not.toHaveTextContent("עדיין אין אחוז מהנכסים");
    expect(ytd).not.toHaveTextContent("לפחות עדיין");
  });

  it("says when the earlier side of the comparison is the minimum", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/costs": {
          ...COSTS,
          same_period_last_year: {
            ...COSTS.same_period_last_year,
            total_is_minimum: true,
            fund_fees_state: "minimum" as const,
            funds_unvalued: [11],
          } as NonNullable<typeof COSTS.same_period_last_year>,
        },
      }),
    );
    renderWithProviders(<CostsPage />);
    const ytd = (await screen.findByText("עלויות 2026 עד היום · חלקי"))
      .parentElement as HTMLElement;
    expect(ytd).toHaveTextContent("באותה תקופה ב־2025: לפחות 450 ₪");
    expect(ytd).toHaveTextContent("הסכום אשתקד הוא מינימום והסכום השנה שלם");
  });

  it("says the total is only what was paid when no fund fee could be counted", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/costs": {
          ...COSTS,
          to_date: {
            ...COSTS.to_date,
            fund_fees: null,
            fund_fees_share: null,
            fund_fees_state: "unknown" as const,
            total: "500",
            total_is_minimum: true,
            funds_without_fee: [10, 11],
          } as NonNullable<typeof COSTS.to_date>,
        },
      }),
    );
    renderWithProviders(<CostsPage />);
    const ytd = (await screen.findByText("עלויות 2026 עד היום · חלקי"))
      .parentElement as HTMLElement;
    expect(ytd).toHaveTextContent("לפחות 500 ₪");
    expect(ytd).toHaveTextContent("דמי ניהול בקרנות (הערכה): לא ניתן היה לספור");
    expect(ytd).toHaveTextContent("רק מה ששולם");
  });

  it("leaves out the pace when the API gives none (under a month)", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/costs": {
          ...COSTS,
          to_date: { ...COSTS.to_date, pace: null, pace_share: null },
          same_period_last_year: null,
        },
      }),
    );
    renderWithProviders(<CostsPage />);
    const ytd = (await screen.findByText("עלויות 2026 עד היום · חלקי"))
      .parentElement as HTMLElement;
    expect(ytd).not.toHaveTextContent("בקצב שנתי");
  });

  it("asks for the chosen group", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<CostsPage />);
    await screen.findByText("עלויות 2026 עד היום · חלקי");
    fireEvent.click(screen.getByRole("button", { name: "חיסכון פנסיוני" }));
    await waitFor(() => {
      expect(requests.some((u) => u.searchParams.get("group") === "retirement")).toBe(true);
    });
  });

  it("shows cards on a phone", async () => {
    media.phoneWidth = true;
    fakeApi(portfolioRoutes());
    renderWithProviders(<CostsPage />);
    const table = await screen.findByRole("region", { name: "לפי חשבון" });
    expect(within(table).queryByRole("table")).not.toBeInTheDocument();
    expect(within(table).getAllByRole("listitem").length).toBeGreaterThan(1);
  });

  it("says what to do without costs, and retries on failure", async () => {
    fakeApi(portfolioRoutes({ "/api/analytics/costs": { ...COSTS, rows: [], totals: [] } }));
    const view = renderWithProviders(<CostsPage />);
    expect(await screen.findByText(/עוד אין עלויות/)).toBeInTheDocument();
    view.unmount();
    fakeApi(portfolioRoutes({ "/api/analytics/costs": () => failure() }));
    renderWithProviders(<CostsPage />);
    expect(await screen.findByRole("button", { name: "ניסיון חוזר" })).toBeInTheDocument();
  });

  const CUT = {
    code: "no_price",
    params: { account: "Broker A", security_id: 12, security_name: "A share" },
    text: "English",
  };
  const INCOMPLETE = {
    code: "account_incomplete",
    params: { account: "Pension B" },
    text: "English",
  };

  it.each([
    ["with", COSTS.rows],
    ["without", []],
  ])("names each figure that is missing once, %s costs to show", async (_, rows) => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/costs": { ...COSTS, rows, problems: [CUT, CUT, INCOMPLETE] },
      }),
    );
    renderWithProviders(<CostsPage />);
    expect(await screen.findByText(/שני נתונים לא חושבו/)).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "A share" })).toHaveLength(1);
    const page = document.querySelector("[data-fb='costs']");
    expect(page).toHaveTextContent(/Broker A: .*A share/);
    expect(page).toHaveTextContent(/Pension B/);
    expect(page).not.toHaveTextContent("English");
    expect(screen.getByRole("link", { name: "לדף הנתונים" })).toHaveAttribute("href", "#/data");
  });

  it("shows a property's costs by what they were, only where there are some", async () => {
    const over = {
      property_costs: "1350",
      property_costs_by_item: [
        { item: "repair" as const, amount: "450" },
        { item: "insurance" as const, amount: "900" },
      ],
    };
    const last = (r: (typeof COSTS.rows)[number]) =>
      r.year === 2026 && r.account_id !== 1 ? { ...r, ...over } : r;
    const costs = { ...COSTS, rows: COSTS.rows.map(last), totals: COSTS.totals.map(last) };
    fakeApi(portfolioRoutes({ "/api/analytics/costs": costs }));
    renderWithProviders(<CostsPage />);
    expect((await screen.findAllByText(/תיקון .*450.* · ביטוח הנכס .*900/)).length).toBe(2);
    expect(screen.getByRole("columnheader", { name: "עלויות נכסים" })).toBeInTheDocument();
    const t = createI18n("en").t;
    expect(costBars(costs, "ils", t, "en")[1]?.values).toMatchObject({ property_costs: 1350 });
    expect(typesIn(COSTS)).not.toContain("property_costs");
  });

  it("shows a mortgage interest and fees only where there are some", async () => {
    const over = { mortgage_interest: "8000", mortgage_fees: "300", mortgage_partial: true };
    const last = (r: (typeof COSTS.rows)[number]) =>
      r.year === 2026 && r.account_id !== 1 ? { ...r, ...over } : r;
    const costs = {
      ...COSTS,
      rows: COSTS.rows.map(last),
      totals: COSTS.totals.map(last),
      to_date: { ...COSTS.to_date, ...over } as typeof COSTS.to_date,
    };
    fakeApi(portfolioRoutes({ "/api/analytics/costs": costs }));
    renderWithProviders(<CostsPage />);
    expect(await screen.findByRole("columnheader", { name: "ריבית משכנתה" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "עמלות משכנתה" })).toBeInTheDocument();
    expect(screen.getAllByText(/הריבית על המשכנתה בחלק מהחודשים/).length).toBeGreaterThan(0);
    const t = createI18n("en").t;
    expect(costBars(costs, "ils", t, "en")[1]?.values).toMatchObject({
      mortgage_interest: 8000,
      mortgage_fees: 300,
    });
    expect(typesIn(COSTS)).not.toContain("mortgage_interest");
    expect(typesIn(COSTS)).not.toContain("mortgage_fees");
  });

  it("shapes the bars", () => {
    const t = createI18n("en").t;
    const ils = costBars(COSTS, "ils", t, "en");
    expect(ils.map((g) => g.label)).toEqual(["2025", "2026 to 15/11"]);
    const late = { ...COSTS.totals[0], start: "2025-03-10" } as (typeof COSTS.totals)[number];
    expect(yearName(late, t)).toBe("2025 from 10/03");
    expect(ils[1]?.values).toEqual({ account_fees: 200, trading: 100, crypto: -20, fund_fees: 20 });
    expect(ils[1]?.total).toBe("₪300");
    const pct = costBars(COSTS, "pct", t, "en");
    expect(pct[0]?.display.share).toBe("0.52%");
  });

  it("says which prices were estimated, grouped", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/costs": {
          ...COSTS,
          approximate: [
            {
              what: "price" as const,
              name: "Fund Y (123)",
              kind: "estimated" as const,
              days: 93,
              first: "2022-01-03",
              last: "2024-08-30",
            },
          ],
        },
      }),
    );
    renderWithProviders(<CostsPage />);
    expect(await screen.findByText(/נייר אחד/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "הצגת פרטים" }));
    expect(screen.getByText(/Fund Y \(123\)/).parentElement).toHaveTextContent(
      "משוער בין מחירים ידועים, 93 ימים, 01/2022–08/2024",
    );
  });
});
