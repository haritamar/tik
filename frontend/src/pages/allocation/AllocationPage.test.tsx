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
  HOME_ABROAD,
  NO_RATE,
  portfolioRoutes,
  PROPERTY,
  renderWithProviders,
  requests,
} from "../../testing/fakeApi";
import { AllocationPage, isLoan, sortedHoldings, stockText } from "./AllocationPage";

function visit(search: string) {
  window.history.replaceState(null, "", `/${search}`);
}

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  visit("");
});

describe("Allocation", () => {
  it("shows exposure, the loan and net worth, split by asset class first", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<AllocationPage />);
    const exposure = await screen.findByRole("region", { name: "חשיפה ושווי נקי" });
    expect(exposure).toHaveTextContent("105,000 ₪");
    expect(exposure).toHaveTextContent("הלוואת מרג׳ין ב־Broker A");
    expect(exposure).toHaveTextContent("-5,000 ₪");
    expect(exposure).toHaveTextContent("100,000 ₪");

    const split = screen.getByRole("region", { name: "חשיפה לפי סוג נכס" });
    expect(screen.getByRole("button", { name: "סוג נכס" })).toHaveAttribute("aria-pressed", "true");
    expect(within(split).getByText("חשיפה כוללת")).toBeInTheDocument();
    expect(within(split).getByText("מניות")).toBeInTheDocument();
    expect(within(split).getByText("37.1%")).toBeInTheDocument();
    expect(within(split).getByText("קריפטו")).toBeInTheDocument();
    // The seeded classes are estimated: marked, with its explanation.
    expect(within(split).getByText("הערכה")).toBeInTheDocument();
    fireEvent.click(within(split).getByRole("button", { name: "למה סוגי הנכסים הם הערכה" }));
    expect(within(split).getByText(/חלק מהחלוקה מבוסס על הערכה/)).toBeVisible();
    expect(within(split).queryByText(/כולל מינוף/)).not.toBeInTheDocument();
  });

  it("switches the split by currency, account, region, style and manager", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<AllocationPage />);
    await screen.findByRole("region", { name: "חשיפה לפי סוג נכס" });
    fireEvent.click(screen.getByRole("button", { name: "מטבע מסחר" }));
    const split = screen.getByRole("region", { name: "לפי מטבע מסחר" });
    expect(within(split).getByText("USD")).toBeInTheDocument();
    expect(within(split).getByText("61.9%")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "חשבון" }));
    const byAccount = screen.getByRole("region", { name: "חשיפה לפי חשבון" });
    expect(await within(byAccount).findByText("Pension B")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "אזור" }));
    const byRegion = screen.getByRole("region", { name: "חשיפה לפי אזור" });
    expect(within(byRegion).getByText("צפון אמריקה")).toBeInTheDocument();
    expect(within(byRegion).getByText("ללא אזור")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "סגנון" }));
    const byStyle = screen.getByRole("region", { name: "חשיפה לפי סגנון" });
    expect(within(byStyle).getByText("שוק רחב")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "מנהל" }));
    const byManager = screen.getByRole("region", { name: "חשיפה לפי מנהל" });
    expect(within(byManager).getByText("Acme Funds")).toBeInTheDocument();
    expect(within(byManager).getByText("ללא מנהל")).toBeInTheDocument();
    expect(within(byManager).queryByText("הערכה")).not.toBeInTheDocument();
  });

  it("shows the currency exposure after the asset class, with foreign and unknown worded", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<AllocationPage />);
    await screen.findByRole("region", { name: "חשיפה לפי סוג נכס" });
    fireEvent.click(screen.getByRole("button", { name: "חשיפה למטבע" }));
    const split = screen.getByRole("region", { name: "חשיפה למטבע" });
    expect(within(split).getByText("מטבע חוץ")).toBeInTheDocument();
    expect(within(split).getByText("57.1%")).toBeInTheDocument();
    expect(within(split).getByText("ILS")).toBeInTheDocument();
    expect(within(split).getByText("לא ידוע")).toBeInTheDocument();
    expect(within(split).getAllByText("הערכה").length).toBeGreaterThan(0);
    fireEvent.click(within(split).getByRole("button", { name: "איך נספרת החשיפה למטבע" }));
    expect(within(split).getByText(/לא אומרת אילו מטבעות חוץ/)).toBeVisible();
    expect(within(split).queryByText(/המטבעות מסתכמים/)).not.toBeInTheDocument();
  });

  it("shows currency leverage as a line, not a slice", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          by_currency_exposure: [
            { key: "foreign", value: "110000", share: 1.1, estimated: false },
            { key: "leverage", value: "-5000", share: -0.1, estimated: false },
          ],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    await screen.findByRole("region", { name: "חשיפה לפי סוג נכס" });
    fireEvent.click(screen.getByRole("button", { name: "חשיפה למטבע" }));
    const split = screen.getByRole("region", { name: "חשיפה למטבע" });
    expect(within(split).getByText(/המטבעות מסתכמים ב־110%/)).toBeInTheDocument();
    expect(within(split).queryByText("leverage")).not.toBeInTheDocument();
  });

  it("shows leverage as a line under the donut and guaranteed bonds under their row", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          by_class: [
            {
              key: "stocks",
              value: "60000",
              share: 0.6,
              estimated: false,
              guaranteed_value: "0",
              guaranteed_share: null,
            },
            {
              key: "bonds",
              value: "45000",
              share: 0.45,
              estimated: false,
              guaranteed_value: "10000",
              guaranteed_share: 0.1,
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
    renderWithProviders(<AllocationPage />);
    const split = await screen.findByRole("region", { name: "חשיפה לפי סוג נכס" });
    expect(
      within(split).getByText(/סוגי הנכסים מסתכמים ב־105% כי לחלק מהקרנות או ממסלולי הפנסיה/),
    ).toBeInTheDocument();
    expect(within(split).queryByText("מינוף")).not.toBeInTheDocument();
    expect(within(split).getByText(/מתוכן מובטח 10.0%/)).toBeInTheDocument();
    expect(within(split).queryByText("הערכה")).not.toBeInTheDocument();
  });

  it('shows no leverage line when the leverage is zero, and "—" for a slice with no share', async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          by_class: [
            {
              key: "stocks",
              value: "60000",
              share: null,
              estimated: false,
              guaranteed_value: "0",
              guaranteed_share: null,
            },
            {
              key: "leverage",
              value: "0",
              share: 0,
              estimated: false,
              guaranteed_value: "0",
              guaranteed_share: null,
            },
          ],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    const split = await screen.findByRole("region", { name: "חשיפה לפי סוג נכס" });
    expect(within(split).queryByText(/מסתכמים/)).not.toBeInTheDocument();
    // A slice with no share has no weight: it is left out, never drawn as NaN.
    expect(split).not.toHaveTextContent("NaN");
    expect(within(split).queryByText("מניות")).not.toBeInTheDocument();
  });

  it("shows an empty view without a ring's slices", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": { ...ALLOCATION, by_region: [] },
      }),
    );
    renderWithProviders(<AllocationPage />);
    await screen.findByRole("region", { name: "חשיפה לפי סוג נכס" });
    fireEvent.click(screen.getByRole("button", { name: "אזור" }));
    const split = screen.getByRole("region", { name: "חשיפה לפי אזור" });
    expect(within(split).queryAllByRole("listitem")).toHaveLength(0);
  });

  it("waits for the security names, never showing a bare id, and offers a retry on error", async () => {
    fakeApi(portfolioRoutes({ "/api/securities": () => failure() }));
    renderWithProviders(<AllocationPage />);
    const card = await screen.findByRole("region", { name: "ריכוזיות" });
    expect(await within(card).findByRole("button", { name: "ניסיון חוזר" })).toBeInTheDocument();
    expect(within(card).queryByText("11")).not.toBeInTheDocument();
  });

  it("lists the concentration lines with a drawer link, and notes one over a quarter", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<AllocationPage />);
    const card = await screen.findByRole("region", { name: "ריכוזיות" });
    expect(card).toHaveTextContent("38.1%");
    expect(card).toHaveTextContent(/יותר מרבע ממה שבבעלותך בשוק נמצא בנייר הזה/);
    expect(card).toHaveTextContent("61.9%"); // diversified
    expect(card).toHaveTextContent("5 השורות הגדולות ביחד");
    fireEvent.click(within(card).getByRole("button", { name: /^פרטים על / }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("calls a property's negative cash what its manager is owed, not a loan", async () => {
    const homes = ACCOUNTS.map((a) => (a.id === 1 ? { ...a, account_kind: "property" } : a));
    fakeApi(portfolioRoutes({ "/api/accounts": homes }));
    renderWithProviders(<AllocationPage />);
    expect(await screen.findByText("חוב למנהל של Broker A")).toBeInTheDocument();
    expect(screen.getAllByText("חוב למנהל").length).toBeGreaterThan(0);
    expect(screen.queryByText(/הלוואת מרג׳ין/)).not.toBeInTheDocument();
  });

  it("calls a property's mortgage a mortgage, not a margin loan", async () => {
    const homes = ACCOUNTS.map((a) => (a.id === 1 ? { ...a, account_kind: "property" } : a));
    const mortgage = {
      ...ALLOCATION.holdings[1],
      is_mortgage: true,
      is_property: false,
      value: "-300000",
    };
    fakeApi(
      portfolioRoutes({
        "/api/accounts": homes,
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [ALLOCATION.holdings[0], ALLOCATION.holdings[1], mortgage],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    expect((await screen.findAllByText("משכנתה על Broker A")).length).toBeGreaterThan(0);
    expect(screen.getAllByText("משכנתה").length).toBeGreaterThan(0);
    expect(screen.queryByText(/הלוואת מרג׳ין/)).not.toBeInTheDocument();
  });

  it("calls what is still to pay the seller of a home that, not a mortgage", async () => {
    const homes = ACCOUNTS.map((a) => (a.id === 1 ? { ...a, account_kind: "property" } : a));
    const owed = {
      ...ALLOCATION.holdings[1],
      is_mortgage: true,
      is_owed_to_seller: true,
      is_property: false,
      value: "-200000",
    };
    fakeApi(
      portfolioRoutes({
        "/api/accounts": homes,
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [ALLOCATION.holdings[0], ALLOCATION.holdings[1], owed],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    expect((await screen.findAllByText("עוד לשלם למוכר של Broker A")).length).toBeGreaterThan(0);
    expect(screen.getAllByText("עוד לשלם למוכר").length).toBeGreaterThan(0);
    expect(screen.queryByText("משכנתה")).not.toBeInTheDocument();
  });

  it("names a property by its account, and says what its value rests on", async () => {
    const holding = {
      ...ALLOCATION.holdings[1],
      account_id: 2,
      is_property: true,
      currency: "ILS",
      value: "1200000",
    };
    fakeApi(
      portfolioRoutes({
        "/api/accounts": ACCOUNTS.map((a) =>
          a.id === 2
            ? { ...a, display_name: "Home", account_kind: "property", group: "real_estate" }
            : a,
        ),
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [holding],
          properties: [PROPERTY],
          concentration: {
            ...ALLOCATION.concentration,
            lines: [
              {
                key: "property:2",
                security_id: null,
                account_id: 2,
                manager: null,
                value: "1200000",
                share: 0.9,
              },
            ],
            over: ["property:2"],
          },
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    const card = await screen.findByRole("region", { name: "ריכוזיות" });
    expect(card).toHaveTextContent("Home");
    expect(card).toHaveTextContent(he.allocation.concOverProperty);
    const table = screen.getByRole("region", { name: he.allocation.tableTitle });
    expect(within(table).getByText("Home")).toBeInTheDocument();
    expect(within(table).getByText("נכס")).toBeInTheDocument();
    expect(within(table).queryByText(/מזומן \(/)).not.toBeInTheDocument();
    expect(screen.getByText(/מדד מחירי הדירות הארצי של/)).toHaveTextContent("09/2026");
    expect(screen.getByRole("button", { name: 'נדל"ן' })).toBeInTheDocument();
  });

  it("names a manager line, and notes none when the line is under a quarter", async () => {
    const conc = ALLOCATION.concentration;
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          concentration: {
            ...conc,
            lines: [
              {
                key: "manager:acme funds",
                security_id: null,
                account_id: null,
                manager: "Acme Funds",
                value: "10",
                share: 0.3,
              },
              {
                key: "security:11",
                security_id: 11,
                account_id: null,
                manager: null,
                value: "10",
                share: 0.1,
              },
            ],
            over: ["manager:acme funds"],
          },
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    const card = await screen.findByRole("region", { name: "ריכוזיות" });
    expect(within(card).getByText("Acme Funds")).toBeInTheDocument();
    expect(within(card).getAllByText(/יותר מרבע/)).toHaveLength(1);
    expect(card).toHaveTextContent("אצל המנהל הזה");
  });

  it("shows each directly held share as its own manager slice, by its issuer's name", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          by_manager: [
            { key: "direct:11", name: "Issuer One", value: "40000", share: 0.4 },
            { key: "direct:12", name: "Issuer Two", value: "20000", share: 0.2 },
          ],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    await screen.findByRole("region", { name: "חשיפה לפי סוג נכס" });
    fireEvent.click(screen.getByRole("button", { name: "מנהל" }));
    const split = screen.getByRole("region", { name: "חשיפה לפי מנהל" });
    expect(within(split).getByText("Issuer One")).toBeInTheDocument();
    expect(within(split).getByText("Issuer Two")).toBeInTheDocument();
  });

  it("says nothing stands out with no concentration lines", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          concentration: { ...ALLOCATION.concentration, lines: [], over: [], top5_share: null },
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    expect(await screen.findByText(/שום דבר לא בולט/)).toBeInTheDocument();
  });

  it("lists the unclassified securities with links to their drawer", async () => {
    const [first, loan, third] = ALLOCATION.holdings;
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [
            first,
            loan,
            {
              ...third,
              classes: [{ asset_class: "unclassified", value: "40000", share_of_holding: 1 }],
              class_source: "none",
            },
          ],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    const card = await screen.findByLabelText("נייר אחד ללא סיווג");
    expect(card).toHaveTextContent(/קבע שם את סוג הנכס/);
    fireEvent.click(within(card).getByRole("button", { name: /^פרטים על / }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("tells partly unclassified funds from unknown securities, with their share", async () => {
    const [first, loan, third] = ALLOCATION.holdings;
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [
            {
              ...first,
              classes: [
                { asset_class: "stocks", value: "55250", share_of_holding: 0.85 },
                { asset_class: "unclassified", value: "9750", share_of_holding: 0.15 },
              ],
            },
            // The same fund in a second account is listed once.
            {
              ...first,
              account_id: 2,
              classes: [
                { asset_class: "stocks", value: "850", share_of_holding: 0.85 },
                { asset_class: "unclassified", value: "150", share_of_holding: 0.15 },
              ],
            },
            loan,
            {
              ...third,
              classes: [{ asset_class: "unclassified", value: "40000", share_of_holding: 1 }],
              class_source: "none",
            },
          ],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    const card = await screen.findByLabelText("שני ניירות ללא סיווג");
    const full = card.querySelector('[data-fb="unclassified-full"]');
    const partly = card.querySelector('[data-fb="unclassified-partly"]');
    expect(card).toHaveTextContent(/קבע שם את סוג הנכס/);
    expect(card).toHaveTextContent(/יודע ממה מורכב חלק/);
    // A fully unknown security has no share; the partly classified fund has its own.
    expect(within(full as HTMLElement).getAllByRole("button")).toHaveLength(1);
    expect(full).not.toHaveTextContent(/World ETF|לא מסווג/);
    expect(within(partly as HTMLElement).getAllByRole("button")).toHaveLength(1);
    expect(partly).toHaveTextContent("World ETF: 15% לא מסווג");
    fireEvent.click(
      within(partly as HTMLElement).getByRole("button", { name: "פרטים על World ETF" }),
    );
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it.each([
    ["load", () => new Promise<Response>(() => undefined), 0],
    ["fail to load", () => failure(), 1],
  ])(
    "explains both unclassified groups while the security names %s",
    async (_, securities, retries) => {
      const [first, loan, third] = ALLOCATION.holdings;
      fakeApi(
        portfolioRoutes({
          "/api/securities": securities,
          "/api/analytics/allocation": {
            ...ALLOCATION,
            holdings: [
              {
                ...first,
                classes: [
                  { asset_class: "stocks", value: "55250", share_of_holding: 0.85 },
                  { asset_class: "unclassified", value: "9750", share_of_holding: 0.15 },
                ],
              },
              loan,
              {
                ...third,
                classes: [{ asset_class: "unclassified", value: "40000", share_of_holding: 1 }],
                class_source: "none",
              },
            ],
          },
        }),
      );
      renderWithProviders(<AllocationPage />);
      const card = await screen.findByLabelText("שני ניירות ללא סיווג");
      // One retry for the card, not one per group, and no security by its bare id.
      await waitFor(() => {
        expect(within(card).queryAllByRole("button", { name: "ניסיון חוזר" })).toHaveLength(
          retries,
        );
      });
      expect(card).toHaveTextContent(/קבע שם את סוג הנכס/);
      expect(card).toHaveTextContent(/יודע ממה מורכב חלק/);
      expect(within(card).queryAllByRole("listitem")).toHaveLength(0);
    },
  );

  it("words a leveraged fund's unclassified share of the holding, without the leverage line", async () => {
    const [first, ...rest] = ALLOCATION.holdings;
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [
            {
              ...first,
              classes: [
                { asset_class: "stocks", value: "130000", share_of_holding: 2 },
                { asset_class: "unclassified", value: "6500", share_of_holding: 0.1 },
                { asset_class: "leverage", value: "-71500", share_of_holding: -1.1 },
              ],
            },
            ...rest,
          ],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    const card = await screen.findByLabelText("נייר אחד ללא סיווג");
    expect(card.querySelector('[data-fb="unclassified-full"]')).toBeNull();
    expect(card.querySelector('[data-fb="unclassified-partly"]')).toHaveTextContent(
      "World ETF: 10% לא מסווג",
    );
    expect(card).not.toHaveTextContent(/קבע שם את סוג הנכס/);
  });

  it("marks a manually tagged holding", async () => {
    const [first, ...rest] = ALLOCATION.holdings;
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [{ ...first, manual: true, class_source: "manual" }, ...rest],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    const table = await screen.findByRole("region", { name: "אחזקות" });
    expect(within(table).getAllByText("ידני")).toHaveLength(1);
  });

  it("shows no unclassified card when everything is classified", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<AllocationPage />);
    await screen.findByRole("region", { name: "אחזקות" });
    expect(screen.queryByLabelText(/ללא סיווג/)).not.toBeInTheDocument();
  });

  it("lists holdings largest first with their share of exposure, and opens a security", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<AllocationPage />);
    const table = await screen.findByRole("region", { name: "אחזקות" });
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows.map((r) => r.textContent)).toEqual([
      expect.stringContaining("61.9%"),
      expect.stringContaining("38.1%"),
      expect.stringContaining("הלוואה"),
    ]);
    // The class column: a fund looked through reads as a mix, a coin as its class; a loan has none.
    expect(rows[0]).toHaveTextContent("מעורב: 60% מניות · 40% אג״ח");
    expect(rows[1]).toHaveTextContent("קריפטו");
    expect(within(table).queryByText("ידני")).not.toBeInTheDocument();
    // Units (up to 8 decimals, no trailing zeros) and the price in the quoted currency; cash has none.
    expect(rows[0]).toHaveTextContent("150.5");
    expect(rows[0]).toHaveTextContent("120.00");
    expect(rows[1]).toHaveTextContent("0.12345678");
    expect(rows[2]).toHaveTextContent("—");
    fireEvent.click(await within(table).findByRole("button", { name: "פרטים על World ETF" }));
    const drawer = await screen.findByRole("dialog");
    expect(within(drawer).getByText(/ב־Broker A/)).toBeInTheDocument();
    expect(await within(drawer).findByText(/מוחזקות כעת ב־Broker A: 150\.5 יחידות/)).toBeVisible();
  });

  it("shows a pension's balance as its fund balance, marked when valued to an earlier day", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [
            ...ALLOCATION.holdings,
            {
              account_id: 2,
              security_id: null,
              currency: "ILS",
              value: "900",
              weight: 0.01,
              share: 0.01,
              stock_share: null,
              stock_basis: null,
              stock_estimated: false,
              fund_balance: true,
              classes: [{ asset_class: "unclassified", value: "1", share_of_holding: 1 }],
              region: "unclassified" as const,
              style: "unclassified" as const,
              manager: { kind: "unclassified" as const, name: null, institution: null },
              class_source: "none" as const,
              class_estimated: false,
              class_as_of: null,
              manual: false,
            },
            {
              account_id: 2,
              security_id: 10,
              currency: "USD",
              value: "100",
              weight: 0.001,
              share: 0.001,
              stock_share: null,
              stock_basis: null,
              stock_estimated: false,
              fund_balance: false,
              classes: [{ asset_class: "unclassified", value: "1", share_of_holding: 1 }],
              region: "unclassified" as const,
              style: "unclassified" as const,
              manager: { kind: "unclassified" as const, name: null, institution: null },
              class_source: "none" as const,
              class_estimated: false,
              class_as_of: null,
              manual: false,
            },
          ],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    const table = await screen.findByRole("region", { name: "אחזקות" });
    expect(await within(table).findByText("יתרה בקרן")).toBeInTheDocument();
    expect(within(table).getAllByText(/עד 30\/09\/2026/).length).toBeGreaterThan(0);
  });

  it("shows cash in a self-directed retirement account as cash, not as a fund balance", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [
            ...ALLOCATION.holdings,
            {
              account_id: 2,
              security_id: null,
              currency: "ILS",
              value: "900",
              weight: 0.01,
              share: 0.01,
              stock_share: 0,
              stock_basis: "kind",
              stock_estimated: false,
              fund_balance: false,
              classes: [{ asset_class: "cash", value: "900", share_of_holding: 1 }],
              region: "none" as const,
              style: "none" as const,
              manager: { kind: "none" as const, name: null, institution: null },
              class_source: "kind" as const,
              class_estimated: false,
              class_as_of: null,
              manual: false,
            },
          ],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    const table = await screen.findByRole("region", { name: "אחזקות" });
    expect(await within(table).findByText("מזומן (ILS)")).toBeInTheDocument();
    expect(within(table).queryByText("יתרה בקרן")).not.toBeInTheDocument();
  });

  it("shows the share in stocks with its coverage, per account and per holding", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<AllocationPage />);
    const card = await screen.findByRole("region", { name: "שיעור המניות" });
    expect(card).toHaveTextContent("60% מניות");
    expect(card).toHaveTextContent("יש נתון ל־62% ממה שבבעלותך");
    // The account with no figure is listed as unknown, never as 0%.
    expect(within(card).getByText("Pension B").closest("div")).toHaveTextContent("לא ידוע");
    fireEvent.click(within(card).getByRole("button", { name: "איך מחושב שיעור המניות" }));
    expect(within(card).getByText(/מניות לחלק לכל מה שבבעלותך/)).toBeVisible();
    const table = screen.getByRole("region", { name: "אחזקות" });
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows[0]).toHaveTextContent("60%");
    expect(rows[0]).toHaveTextContent("משוער");
    expect(rows[1]).toHaveTextContent("לא ידוע");
    expect(rows[2]).not.toHaveTextContent("לא ידוע"); // a loan has no stock share to show
  });

  it("lists each account's share when there are several, and says unknown without any", async () => {
    const two = {
      ...ALLOCATION,
      by_account: [
        { key: "1", value: "65000", share: 0.5, stock_share: 0.6, stock_coverage: 1 },
        { key: "2", value: "40000", share: 0.5, stock_share: 1.2, stock_coverage: 0.5 },
      ],
    };
    fakeApi(portfolioRoutes({ "/api/analytics/allocation": two }));
    const view = renderWithProviders(<AllocationPage />);
    const card = await screen.findByRole("region", { name: "שיעור המניות" });
    const accounts = within(card).getByRole("group", { name: "לפי חשבון" });
    expect(accounts).toHaveTextContent("60% מניות · יש נתון ל־100% מהחשבון");
    expect(accounts).toHaveTextContent("120% מניות · יש נתון ל־50% מהחשבון"); // a leveraged fund: above 100%
    view.unmount();
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": { ...ALLOCATION, stocks: { share: null, coverage: null } },
      }),
    );
    renderWithProviders(<AllocationPage />);
    expect(await screen.findByText(/עדיין אין לאף אחזקה נתון על שיעור המניות/)).toBeInTheDocument();
  });

  it("lists an account left out of the valuation by name, even when only one is valued", async () => {
    const left = {
      ...ALLOCATION,
      by_account: [{ key: "1", value: "65000", share: 1, stock_share: 0.6, stock_coverage: 1 }],
      left_out: [2],
    };
    fakeApi(portfolioRoutes({ "/api/analytics/allocation": left }));
    renderWithProviders(<AllocationPage />);
    const card = await screen.findByRole("region", { name: "שיעור המניות" });
    const accounts = within(card).getByRole("group", { name: "לפי חשבון" });
    expect(within(accounts).getByText("Pension B").closest("div")).toHaveTextContent(
      "לא נכלל: ראו למטה",
    );
    expect(accounts).toHaveTextContent("60% מניות");
  });

  it("names the one account left out when no account is valued", async () => {
    const none = {
      ...ALLOCATION,
      stocks: { share: null, coverage: null },
      by_account: [],
      left_out: [2],
    };
    fakeApi(portfolioRoutes({ "/api/analytics/allocation": none }));
    renderWithProviders(<AllocationPage />);
    const card = await screen.findByRole("region", { name: "שיעור המניות" });
    const accounts = within(card).getByRole("group", { name: "לפי חשבון" });
    expect(within(accounts).getByText("Pension B").closest("div")).toHaveTextContent(
      "לא נכלל: ראו למטה",
    );
  });

  it.each([
    ["he", he, "ניהול אישי (IRA)"],
    ["en", en, "IRA"],
  ] as const)("marks an IRA on its account rows (%s)", async (language, words, badge) => {
    const { dims, by, stocksTitle: stocks } = words.allocation;
    const [broker, pension] = ACCOUNTS;
    if (!broker || !pension) throw new Error("two accounts expected");
    const ira = { ...pension, account_kind: "hishtalmut", is_ira: true, display_name: "Fund I" };
    const routes = (over: object) =>
      portfolioRoutes({
        "/api/accounts": [broker, ira],
        "/api/analytics/allocation": { ...ALLOCATION, ...over },
      });
    window.localStorage.setItem("tik-language", language);
    fakeApi(
      routes({
        by_account: [
          { key: "1", value: "65000", share: 0.5, stock_share: 0.6, stock_coverage: 1 },
          { key: "2", value: "40000", share: 0.5, stock_share: 0.6, stock_coverage: 1 },
        ],
      }),
    );
    const view = renderWithProviders(<AllocationPage />);
    fireEvent.click(await screen.findByRole("button", { name: dims.account }));
    const donut = await screen.findByRole("region", { name: by.account });
    const card = screen.getByRole("region", { name: stocks });
    for (const list of [donut, card]) {
      expect(within(list).getAllByText(badge)).toHaveLength(1);
      expect(within(list).getByText(badge).closest("li, div")).toHaveTextContent("Fund I");
    }
    view.unmount();
    fakeApi(
      routes({
        by_account: [{ key: "1", value: "65000", share: 1, stock_share: 0.6, stock_coverage: 1 }],
        left_out: [2],
      }),
    );
    renderWithProviders(<AllocationPage />);
    const left = await screen.findByRole("region", { name: stocks });
    expect(within(left).getByText(badge).closest("div")).toHaveTextContent("Fund I");
  });

  it("says a property left out alone only lacks an exchange rate", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/accounts": [HOME_ABROAD],
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [],
          left_out: [3],
          problems: [NO_RATE],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    expect(await screen.findByText(/כי חסר שער חליפין/)).toHaveTextContent("Home abroad");
    expect(screen.queryByText(/חשבון אחד לא נכלל/)).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "לדף הנתונים" })).not.toBeInTheDocument();
  });

  it("shows holdings as cards on a phone", async () => {
    media.phoneWidth = true;
    fakeApi(portfolioRoutes());
    renderWithProviders(<AllocationPage />);
    const table = await screen.findByRole("region", { name: "אחזקות" });
    expect(within(table).queryByRole("table")).not.toBeInTheDocument();
    expect(within(table).getAllByRole("listitem")).toHaveLength(3);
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

  it("names why every account is left out when nothing can be shown", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [],
          left_out: [1, 2],
          problems: [CUT, INCOMPLETE],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    const empty = (await screen.findByText(/שני חשבונות לא נכללים/)).closest("[data-fb='empty']");
    expect(empty).toHaveTextContent(/Broker A: .*A share/);
    expect(empty).toHaveTextContent(/Pension B/);
  });

  it("counts the missing figures when nothing is held and no account is left out", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
          holdings: [],
          left_out: [],
          problems: [CUT, CUT],
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    const empty = (await screen.findByText(/נתון אחד לא חושב/)).closest("[data-fb='empty']");
    expect(empty).toHaveTextContent(/Broker A: .*A share/);
    expect(screen.queryByText(/עוד אין אחזקות/)).not.toBeInTheDocument();
  });

  it("says what to do with no holdings, names problems, and retries", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": { ...ALLOCATION, holdings: [], problems: [] },
      }),
    );
    const view = renderWithProviders(<AllocationPage />);
    expect(await screen.findByText(/עוד אין אחזקות/)).toBeInTheDocument();
    view.unmount();
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": { ...ALLOCATION, problems: [CUT, CUT, INCOMPLETE] },
      }),
    );
    const again = renderWithProviders(<AllocationPage />);
    const count = await screen.findByText(/שני נתונים לא חושבו/);
    expect(within(count).getByRole("link", { name: "לדף הנתונים" })).toHaveAttribute(
      "href",
      "#/data",
    );
    const named = document.querySelector("[data-fb='problems']");
    expect(named).toHaveTextContent(/Broker A: .*A share/);
    expect(named).toHaveTextContent(/Pension B/);
    expect(named).not.toHaveTextContent("English");
    expect(screen.getAllByRole("button", { name: "A share" })).toHaveLength(1);
    again.unmount();
    fakeApi(portfolioRoutes({ "/api/analytics/allocation": () => failure() }));
    renderWithProviders(<AllocationPage />);
    expect(await screen.findByRole("button", { name: "ניסיון חוזר" })).toBeInTheDocument();
  });

  it("words a stock share, unknown but never 0%, and nothing for a loan", () => {
    const percent = (v: number) => `${String(v * 100)}%`;
    const base = { security_id: 1, value: "10" };
    expect(stockText({ ...base, stock_share: 0 }, percent, "?")).toBe("0%");
    expect(stockText({ ...base, stock_share: null }, percent, "?")).toBe("?");
    expect(stockText({ security_id: null, value: "-5", stock_share: null }, percent, "?")).toBe(
      "—",
    );
  });

  it("orders holdings and finds loans", () => {
    expect(sortedHoldings(ALLOCATION).map((h) => h.security_id)).toEqual([10, 11, null]);
    expect(ALLOCATION.holdings.filter(isLoan)).toHaveLength(1);
  });

  it("says which prices were estimated, grouped", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": {
          ...ALLOCATION,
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
    renderWithProviders(<AllocationPage />);
    expect(await screen.findByText(/נייר אחד/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "הצגת פרטים" }));
    expect(screen.getByText(/Fund Y \(123\)/).parentElement).toHaveTextContent(
      "משוער בין מחירים ידועים, 93 ימים, 01/2022–08/2024",
    );
  });

  describe("group choice", () => {
    const pressed = (name: string) => screen.getByRole("button", { name });
    const sentGroups = (path: string) =>
      requests.filter((u) => u.pathname === path).map((u) => u.searchParams.get("group"));

    it("starts on the whole portfolio and asks for no group", async () => {
      fakeApi(portfolioRoutes());
      renderWithProviders(<AllocationPage />);
      await screen.findByRole("region", { name: "חשיפה ושווי נקי" });
      expect(pressed("כל התיק")).toHaveAttribute("aria-pressed", "true");
      expect(screen.getByRole("button", { name: /קבוצות/ })).toBeInTheDocument();
      expect(sentGroups("/api/analytics/allocation")).toEqual([null]);
      expect(sentGroups("/api/analytics/summary")).toEqual([null]);
    });

    it("opens on the link's group, sending it with every analytics request", async () => {
      visit("?scope=retirement");
      fakeApi(portfolioRoutes());
      renderWithProviders(<AllocationPage />);
      await screen.findByRole("region", { name: "חשיפה ושווי נקי" });
      expect(pressed("חיסכון פנסיוני")).toHaveAttribute("aria-pressed", "true");
      const analytics = requests.filter((u) => u.pathname.startsWith("/api/analytics/"));
      expect(analytics.length).toBeGreaterThan(0);
      for (const u of analytics) expect(u.searchParams.get("group")).toBe("retirement");
    });

    it("changes the group in the URL, keeping other params, and requests that group", async () => {
      visit("?security=10&in=1");
      fakeApi(portfolioRoutes());
      renderWithProviders(<AllocationPage />);
      await screen.findByRole("region", { name: "חשיפה ושווי נקי" });
      fireEvent.click(pressed("השקעות נזילות"));
      await waitFor(() => {
        expect(window.location.search).toBe("?security=10&in=1&scope=investments");
      });
      await waitFor(() => {
        expect(sentGroups("/api/analytics/allocation")).toContain("investments");
      });
      expect(sentGroups("/api/analytics/summary")).toContain("investments");
      fireEvent.click(pressed("כל התיק"));
      await waitFor(() => {
        expect(window.location.search).toBe("?security=10&in=1");
      });
    });

    it("returns focus to the link when the drawer closes, and asks only for its account", async () => {
      visit("?scope=investments");
      fakeApi(portfolioRoutes());
      renderWithProviders(<AllocationPage />);
      const table = await screen.findByRole("region", { name: "אחזקות" });
      const link = await within(table).findByRole("button", { name: "פרטים על World ETF" });
      link.focus();
      fireEvent.click(link);
      const drawer = await screen.findByRole("dialog");
      await within(drawer).findByText(/מוחזקות כעת ב־Broker A/);
      fireEvent.keyDown(drawer, { key: "Escape" });
      await waitFor(() => {
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      });
      await waitFor(() => {
        expect(link).toHaveFocus();
      });
      for (const u of requests.filter((r) => r.pathname.startsWith("/api/analytics/")))
        expect(u.searchParams.get("group") ?? u.searchParams.get("account_id")).not.toBeNull();
    });

    it("treats an unknown group as the whole portfolio", async () => {
      visit("?scope=bogus");
      fakeApi(portfolioRoutes());
      renderWithProviders(<AllocationPage />);
      await screen.findByRole("region", { name: "חשיפה ושווי נקי" });
      expect(pressed("כל התיק")).toHaveAttribute("aria-pressed", "true");
      expect(sentGroups("/api/analytics/allocation")).toEqual([null]);
    });

    it("shows no figures of the old group while the new one loads", async () => {
      fakeApi(
        portfolioRoutes({
          "/api/analytics/allocation": (u: URL) =>
            u.searchParams.get("group") === "retirement"
              ? new Promise(() => undefined)
              : ALLOCATION,
        }),
      );
      renderWithProviders(<AllocationPage />);
      await screen.findByRole("region", { name: "חשיפה ושווי נקי" });
      fireEvent.click(pressed("חיסכון פנסיוני"));
      await waitFor(() => {
        expect(screen.queryByRole("region", { name: "חשיפה ושווי נקי" })).not.toBeInTheDocument();
      });
      expect(pressed("חיסכון פנסיוני")).toHaveAttribute("aria-pressed", "true");
    });

    it("keeps the choice on an empty group, with its own wording and a way back", async () => {
      visit("?scope=retirement");
      fakeApi(
        portfolioRoutes({
          "/api/analytics/allocation": (u: URL) =>
            u.searchParams.get("group") === "retirement"
              ? { ...ALLOCATION, holdings: [], problems: [] }
              : ALLOCATION,
        }),
      );
      renderWithProviders(<AllocationPage />);
      expect(await screen.findByText(/אין אחזקות בקבוצה הזו/)).toBeInTheDocument();
      fireEvent.click(pressed("כל התיק"));
      expect(await screen.findByRole("region", { name: "חשיפה ושווי נקי" })).toBeInTheDocument();
    });
  });
});
