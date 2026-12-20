import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DEFAULT_LENS } from "../../analytics/queries";
import type { PeriodOut } from "../../analytics/rates";
import { setCurrentPortfolio } from "../../api/client";
import type { components } from "../../api/schema";
import { media } from "../../setupTests";
import {
  failure,
  fakeApi,
  period,
  portfolioRoutes,
  renderWithProviders,
  requests,
  RETURNS,
} from "../../testing/fakeApi";
import { ReturnsPage } from "./ReturnsPage";
import { RiskCells, RiskFigures, RiskLine } from "./Risk";
import { SecurityDrawer } from "./SecurityDrawer";

type RiskOut = components["schemas"]["RiskOut"];
type ReturnsOut = components["schemas"]["ReturnsOut"];

const note = (code: string, params: Record<string, string | number> = {}) => ({
  code,
  params,
  text: `server text of ${code}`,
});

const RISK: RiskOut = {
  start: "2023-01-01",
  months: 36,
  nominal: { volatility: 0.1234, fall: -0.215, peak: "2024-03-31", trough: "2024-08-31" },
  real: { volatility: 0.131, fall: -0.25, peak: "2024-02-29", trough: "2024-09-30" },
  sharpe: 0.456,
  why: null,
  no_real: null,
  no_sharpe: null,
  left_out: [],
};

const row = (risk: Partial<RiskOut> = {}): PeriodOut => ({
  ...period({ start: "2023-01-01", end: "2025-12-31" }),
  risk: { ...RISK, ...risk },
});

const none = (code: string, left: RiskOut["left_out"] = []): Partial<RiskOut> => ({
  nominal: null,
  real: null,
  sharpe: null,
  why: note(code, { months: 12, needed: 24 }),
  left_out: left,
});

function show(risk: Partial<RiskOut> = {}, real = false, currency = "ILS") {
  fakeApi(portfolioRoutes());
  const accounts = [
    { id: 1, display_name: "Pension A" },
    { id: 2, display_name: "Pension B" },
    { id: 3, display_name: "Flat" },
  ];
  return renderWithProviders(
    <RiskFigures row={row(risk)} real={real} currency={currency} accounts={accounts} />,
  );
}

// In the order the page shows them.
const KINDS = ["volatility", "fall", "sharpe"];

const card = (kind: string) => {
  const found = document.querySelectorAll('[data-fb="risk-figure"]')[KINDS.indexOf(kind)];
  if (!found) throw new Error(`no ${kind}`);
  return found;
};

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
});

describe("The risk figures", () => {
  it("shows the three, with the months of the fall and what the last is compared with", () => {
    window.localStorage.setItem("tik-language", "en");
    show();
    expect(card("volatility")).toHaveTextContent("12.3%");
    expect(card("fall")).toHaveTextContent("21.5%");
    expect(card("fall")).toHaveTextContent("From 03/2024 to 08/2024");
    expect(card("sharpe")).toHaveTextContent("0.46");
    expect(card("sharpe")).toHaveTextContent("Compared with the Bank of Israel rate");
    expect(screen.getByText("From 36 whole months of returns, since 01/01/2023.")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "What does this mean? Return per unit of risk" }),
    ).toHaveAttribute("aria-expanded", "false");
  });

  it("follows the real mode and the currency, with the same return per unit of risk", () => {
    window.localStorage.setItem("tik-language", "en");
    const { unmount } = show({}, true);
    expect(card("volatility")).toHaveTextContent("13.1%");
    expect(card("fall")).toHaveTextContent("From 02/2024 to 09/2024");
    expect(card("sharpe")).toHaveTextContent("0.46");
    expect(screen.getByText(/whole months of returns after inflation/)).toBeVisible();
    unmount();
    show({}, false, "USD");
    expect(card("sharpe")).toHaveTextContent("Compared with 3-month US Treasury bills");
  });

  it("says when it never fell", () => {
    window.localStorage.setItem("tik-language", "en");
    show({ nominal: { volatility: 0.01, fall: 0, peak: null, trough: null } });
    expect(card("fall")).toHaveTextContent("0.0%");
    expect(card("fall")).toHaveTextContent("It never ended a month below an earlier one");
  });

  it("says why a figure is missing, beside the others", () => {
    window.localStorage.setItem("tik-language", "en");
    show(
      { sharpe: null, no_sharpe: note("risk_no_rate", { month: "03/2024", currency: "ILS" }) },
      false,
    );
    expect(card("volatility")).toHaveTextContent("12.3%");
    expect(card("sharpe")).toHaveTextContent("—");
    expect(card("sharpe")).toHaveTextContent("isn't stored for 03/2024");
  });

  it("says why there is no real figure", () => {
    window.localStorage.setItem("tik-language", "en");
    show({ real: null, no_real: note("no_cpi") }, true);
    expect(card("volatility")).toHaveTextContent("consumer price index");
    expect(card("sharpe")).toHaveTextContent("0.46");
  });

  it("says why there are none at all", () => {
    window.localStorage.setItem("tik-language", "en");
    show(none("risk_too_short"));
    expect(screen.getByText(/at least 24 whole months in the period/)).toHaveTextContent("12");
    expect(document.querySelector('[data-fb="risk-figure"]')).toBeNull();
  });

  it("names the accounts left out, those with one reason together", () => {
    window.localStorage.setItem("tik-language", "en");
    const left = [
      { account_id: 1, why: note("risk_gain_in_one_sum") },
      { account_id: 2, why: note("risk_gain_in_one_sum") },
      { account_id: 3, why: note("risk_property") },
    ];
    const { unmount } = show({ left_out: left });
    const said = () =>
      [...document.querySelectorAll('[data-fb="risk-left-out"]')].map((e) => e.textContent);
    expect(said()).toHaveLength(2);
    expect(said()[0]).toContain("Without Pension A, Pension B: The reports give the gain");
    expect(said()[1]).toContain("Without Flat: The value of a property");
    unmount();
    // Nothing else is in scope: each reason once, with its accounts.
    show(none("risk_gain_in_one_sum", left));
    expect(said()).toHaveLength(2);
    expect(document.querySelector('[data-fb="risk-why"]')).toBeNull();
  });

  it.each([1, 2])("names the %i left out beside why the others have none", (count) => {
    window.localStorage.setItem("tik-language", "en");
    const left = [
      { account_id: 1, why: note("risk_gain_in_one_sum") },
      { account_id: 2, why: note("risk_gain_in_one_sum") },
    ].slice(0, count);
    show(none("risk_too_short", left));
    expect(document.querySelector('[data-fb="risk-why"]')).toHaveTextContent("here there are 12");
    expect(document.querySelector('[data-fb="risk-left-out"]')).toHaveTextContent(
      count === 1 ? "Without Pension A:" : "Without Pension A, Pension B:",
    );
  });

  it("names the days of a fall within one month", () => {
    window.localStorage.setItem("tik-language", "en");
    show({
      nominal: { volatility: 0.1, fall: -0.2, peak: "2024-01-01", trough: "2024-01-31" },
    });
    expect(card("fall")).toHaveTextContent("From 01/01/2024 to 31/01/2024");
  });

  it("gives the reason once for an account on its own", () => {
    show(none("risk_property", [{ account_id: 3, why: note("risk_property") }]));
    expect(document.querySelector('[data-fb="risk-why"]')).toBeInTheDocument();
    expect(document.querySelector('[data-fb="risk-left-out"]')).toBeNull();
  });

  it("is nothing where the server sends none", () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<RiskFigures row={{ ...row(), risk: null }} real={false} currency="ILS" />);
    expect(document.querySelector('[data-fb="risk-figure"]')).toBeNull();
  });

  it("fills a table's row: figures, or one short reason across", () => {
    window.localStorage.setItem("tik-language", "en");
    fakeApi(portfolioRoutes());
    const rows = [
      row(),
      row(none("risk_too_short")),
      row(none("no_rate")),
      row({ sharpe: null, no_sharpe: note("risk_steady") }),
      undefined,
    ];
    renderWithProviders(
      <table>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i}>
              <RiskCells row={r} real={false} />
            </tr>
          ))}
        </tbody>
      </table>,
    );
    const cells = screen.getAllByRole("row").map((r) =>
      within(r)
        .getAllByRole("cell")
        .map((c) => c.textContent),
    );
    expect(cells[0]).toHaveLength(3);
    expect(cells[0]?.[2]).toContain("0.46");
    expect(cells[1]).toEqual(["Under 24 months"]);
    expect(cells[2]).toEqual(["Can't be computed"]);
    expect(cells[3]?.[2]).toBe("Hardly moves");
    expect(cells[4]).toEqual(["—"]);
  });

  it("fits a phone's card in one line", () => {
    window.localStorage.setItem("tik-language", "en");
    fakeApi(portfolioRoutes());
    renderWithProviders(
      <>
        <div data-testid="all">
          <RiskLine row={row()} real={false} />
        </div>
        <div data-testid="none">
          <RiskLine row={row(none("risk_property"))} real={false} />
        </div>
        <div data-testid="part">
          <RiskLine row={row({ real: null, no_real: note("no_cpi") })} real />
        </div>
      </>,
    );
    expect(screen.getByTestId("all")).toHaveTextContent("Worst fall:");
    expect(screen.getByTestId("none")).toHaveTextContent("Value is estimated");
    expect(screen.getByTestId("part")).toHaveTextContent("No CPI for the period");
  });

  it.each([false, true])("is on the Returns page and in its table (phone: %s)", async (phone) => {
    window.localStorage.setItem("tik-language", "en");
    media.phoneWidth = phone;
    const all_time = RETURNS.all_time.map((r) => ({ ...r, risk: RISK }));
    fakeApi(portfolioRoutes({ "/api/analytics/returns": { ...RETURNS, all_time } }));
    renderWithProviders(<ReturnsPage />);
    const table = await screen.findByRole("region", { name: "By account and year" });
    expect(screen.getByRole("heading", { name: "How bumpy the way was" })).toBeInTheDocument();
    expect(within(table).getAllByText("0.46").length).toBeGreaterThan(0);
  });

  it("shows in a security's drawer what its row shows, for the page's period and mode", async () => {
    window.localStorage.setItem("tik-language", "en");
    window.history.replaceState(null, "", "/?period=3y");
    const routes = portfolioRoutes();
    const base = routes["/api/analytics/returns"];
    fakeApi({
      ...routes,
      "/api/analytics/returns": (url: URL) => {
        const found = (base as (url: URL) => ReturnsOut)(url);
        if (url.searchParams.get("by") !== "security" || url.searchParams.get("yearly"))
          return found;
        const risk = url.searchParams.get("start") ? RISK : { ...RISK, months: 99 };
        return { ...found, rows: found.rows.map((r) => ({ ...r, risk })) };
      },
    });
    renderWithProviders(<ReturnsPage />);
    const table = await screen.findByRole("region", { name: "By account and year" });
    fireEvent.click(screen.getByRole("button", { name: "Real" }));
    fireEvent.click(await within(table).findByRole("button", { name: "Open Broker A" }));
    fireEvent.click(await within(table).findByRole("button", { name: "World ETF" }));
    const drawer = await screen.findByRole("dialog");
    expect(await within(drawer).findByText("13.1%")).toBeInTheDocument(); // the real one
    expect(within(drawer).getByText(/From 36 whole months of returns after/)).toBeInTheDocument();
    window.history.replaceState(null, "", "/");
  });

  it("says in the drawer that the figures couldn't be loaded", async () => {
    window.localStorage.setItem("tik-language", "en");
    fakeApi(portfolioRoutes({ "/api/analytics/returns": failure(500) }));
    renderWithProviders(
      <SecurityDrawer
        security={{ id: 10, name: "World ETF", accountId: 1 }}
        lens={DEFAULT_LENS}
        accountName="Broker A"
        onClose={vi.fn()}
      />,
    );
    const drawer = await screen.findByRole("dialog");
    // The years' and the risk figures', each with its own way to try again.
    await waitFor(() => {
      expect(within(drawer).getAllByRole("alert")).toHaveLength(2);
    });
    const before = requests.length;
    const last = within(drawer).getAllByRole("button", { name: "Try again" }).at(-1);
    if (!last) throw new Error("no retry");
    fireEvent.click(last);
    await waitFor(() => {
      expect(requests.length).toBeGreaterThan(before);
    });
  });
});
