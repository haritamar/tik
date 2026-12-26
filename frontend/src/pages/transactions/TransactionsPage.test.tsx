import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import type { components } from "../../api/schema";
import { createQueryClient, Providers } from "../../app/Providers";
import en from "../../i18n/en.json";
import { media } from "../../setupTests";
import { PortfolioSwitcher } from "../../shell/controls";
import type { Import } from "../dataPage/dataApi";
import { account, staged } from "../dataPage/testFixtures";
import { tx, txPage } from "./testFixtures";
import { TransactionsPage } from "./TransactionsPage";
import type { TransactionPage } from "./txApi";

// The Transactions page against a stubbed API (in English, so the strings read as the
// locale file).

type SecurityOut = components["schemas"]["SecurityOut"];
const s = en.transactions;
const items = en.data.propertyItems;

interface State {
  portfolios: { id: number; name: string; locale: "he" | "en"; role: "manage" | "view" }[];
  accounts: ReturnType<typeof account>[];
  securities: SecurityOut[];
  imports: Import[];
  page: (query: URLSearchParams) => TransactionPage | [number, unknown];
}

let state: State;
const requests: URLSearchParams[] = [];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function security(id: number, name: string): SecurityOut {
  return {
    id,
    name,
    display_names: { he: name, en: name },
    tase_number: null,
    isin: null,
    symbol: null,
    kind: "etf",
    currency: "ILS",
    currency_source: "report",
    price_unit: "agorot",
    ticker: null,
    ticker_origin: null,
    no_ticker: false,
    unit_changed: false,
    last_price_date: null,
    last_price_sources: [],
    last_price: null,
    last_price_unit: null,
    last_price_currency: null,
    abroad_prices: null,
    checked: [],
    overruled_currencies: [],
  };
}

function serve() {
  vi.stubGlobal(
    "fetch",
    vi.fn((request: Request) => {
      const url = new URL(request.url);
      const path = url.pathname;
      if (path === "/api/transactions") {
        requests.push(url.searchParams);
        const out = state.page(url.searchParams);
        return Promise.resolve(Array.isArray(out) ? json(out[1], out[0]) : json(out));
      }
      const importMatch = /^\/api\/imports\/(\d+)$/.exec(path);
      if (importMatch) {
        const imp = state.imports.find((i) => i.id === Number(importMatch[1]));
        return Promise.resolve(imp ? json(imp) : json({ code: "import_not_found" }, 404));
      }
      const routes: Record<string, unknown> = {
        "/api/portfolios": state.portfolios,
        "/api/accounts": state.accounts,
        "/api/securities": state.securities,
        "/api/imports/pending": {
          imports: state.imports,
          counts: { queued: 0, processing: 0, ready: 0, needs_answer: 0, updating: 0, failed: 0 },
        },
      };
      return Promise.resolve(
        path in routes ? json(routes[path]) : json({ code: "not_found" }, 404),
      );
    }),
  );
}

function renderPage() {
  window.localStorage.setItem("tik-language", "en");
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  render(
    <Providers queryClient={client} env="test">
      <PortfolioSwitcher />
      <TransactionsPage />
    </Providers>,
  );
}

const last = () => requests[requests.length - 1] ?? new URLSearchParams();

// An Otsar buy (cash outside), a broker deposit in dollars, and a manual fee.
const ROWS = [
  tx(3, {
    account_id: 2,
    type: "CASH_DEPOSIT",
    raw_action: "Deposit",
    currency: "USD",
    amount_ccy: "1000",
    amount_in_ils: "3600",
    fx_rate: "3.6",
    external: true,
    direction: "in",
    flow_ils: "3600",
    value_date: "2026-03-12",
  }),
  tx(2, {
    account_id: 1,
    security_id: 9,
    quantity: "20",
    price: "5000",
    price_unit: "agorot",
    amount_ccy: "-1002.5",
    amount_in_ils: "-1002.5",
    commission: "2.5",
    external: true,
    direction: "in",
    flow_ils: "1002.5",
    value_date: "2026-03-11",
  }),
  tx(1, {
    account_id: 2,
    type: "FEE_OTHER",
    raw_action: "manual: fee",
    manual: true,
    amount_ccy: "-4",
    amount_in_ils: "-4",
  }),
];

beforeEach(() => {
  requests.length = 0;
  state = {
    portfolios: [{ id: 1, name: "Mine", locale: "en", role: "manage" }],
    accounts: [
      account(1, { display_name: "Bank" }),
      account(2, { display_name: "Broker", cash_model: "inside", institution: "excellence" }),
    ],
    securities: [security(9, "Index fund")],
    imports: [],
    page: () =>
      txPage(ROWS, {
        totals: { into: "4602.5", out_of: "0", costs: "6.5", unvalued: 0, approximate: 0 },
      }),
  };
  serve();
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
});

describe("the Transactions page", () => {
  it("lists the rows with the report's action, badges and the API's totals", async () => {
    renderPage();
    const table = await screen.findByRole("table");
    const rows = within(table).getAllByRole("row");
    expect(rows).toHaveLength(4); // the header and three rows
    const buy = rows[2];
    if (!buy) throw new Error("no buy row");
    expect(within(buy).getByText(en.data.types.BUY)).toBeInTheDocument();
    expect(within(buy).getByText("קניה רצף")).toHaveAttribute("lang", "he");
    expect(within(buy).getByText("Index fund")).toBeInTheDocument();
    // The explanation is a tap or key press away, not a hover.
    const badge = within(buy).getByRole("button", { name: s.badges.fromBank });
    expect(badge).toHaveAttribute("aria-expanded", "false");
    expect(within(buy).queryByText(s.badges.fromBankTip)).not.toBeInTheDocument();
    fireEvent.click(badge);
    expect(badge).toHaveAttribute("aria-expanded", "true");
    expect(within(buy).getByText(s.badges.fromBankTip)).toBeInTheDocument();
    fireEvent.click(badge);
    expect(within(buy).queryByText(s.badges.fromBankTip)).not.toBeInTheDocument();
    const deposit = rows[1];
    if (!deposit) throw new Error("no deposit row");
    expect(within(deposit).getByText(s.badges.into)).toBeInTheDocument();
    expect(within(deposit).getByText("$1,000.00")).toBeInTheDocument();
    expect(within(deposit).getByText("₪3,600.00")).toBeInTheDocument();
    expect(within(rows[3] as HTMLElement).getByText(s.badges.manual)).toBeInTheDocument();

    const totals = screen.getByRole("region", { name: s.sums.label });
    expect(within(totals).getByText("₪4,603")).toBeInTheDocument(); // whole shekels
    expect(within(totals).getByText("₪7")).toBeInTheDocument();
    expect(screen.getByText("Rows 1–3 of 3")).toBeInTheDocument();
    expect(last().get("order")).toBe("desc");
    expect(last().get("page_size")).toBe("50");
  });

  it("shows no file for a row tik derived itself", async () => {
    state.page = () => txPage([tx(1, { type: "CASH_DEPOSIT", file_name: null })]);
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /^Open details/ }));
    expect(screen.getByText(s.detail.official)).toBeInTheDocument();
    expect(screen.queryByText(s.detail.file)).toBeNull();
  });

  it("opens a row to the raw row and how it counts", async () => {
    renderPage();
    const toggle = await screen.findByRole("button", {
      name: "Open details of the transaction on 11/03/2026, Buy",
    });
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText(s.detail.official)).toBeInTheDocument();
    expect(screen.getByText("report.xls")).toBeInTheDocument();
    expect(screen.getByText("5,000 agorot")).toBeInTheDocument();
    expect(screen.getByText("₪2.50")).toBeInTheDocument(); // the commission
    expect(screen.getByText("₪1,002.50 into the portfolio")).toBeInTheDocument();
    expect(screen.getByText(s.why.outside)).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Close details of the transaction on 11/03/2026, Buy" }),
    );
    expect(screen.queryByText(s.why.outside)).toBeNull();

    fireEvent.click(
      screen.getByRole("button", {
        name: "Open details of the transaction on 10/03/2026, Other fee or commission",
      }),
    );
    expect(screen.getByText(s.detail.manualSource)).toBeInTheDocument();
    expect(screen.getByText(s.detail.countsNothing)).toBeInTheDocument();
    expect(screen.getByText(s.why.internal)).toBeInTheDocument();
  });

  it("says which group a paired transfer left and which it joined", async () => {
    const pair = {
      type: "CASH_WITHDRAWAL" as const,
      raw_action: "Move",
      external: true,
      direction: "out" as const,
      flow_ils: "1000",
      amount_ccy: "-1000",
      amount_in_ils: "-1000",
      paired: true,
      transfer_ref: "cash-1",
    };
    state.page = () =>
      txPage([
        tx(21, {
          ...pair,
          account_id: 1,
          crosses_groups: { from_group: "investments", to_group: "retirement" },
        }),
        tx(22, { ...pair, account_id: 2, value_date: "2026-03-09" }),
      ]);
    renderPage();
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Open details of the transaction on 10/03/2026, Withdrawal",
      }),
    );
    expect(
      screen.getByText(
        "Transfer between your own accounts: from Liquid investments to Retirement savings, so each group counts it as money in or out.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(s.why.cashPaired)).toBeNull();
    // A pair inside one group keeps the usual wording.
    fireEvent.click(
      screen.getByRole("button", {
        name: "Open details of the transaction on 09/03/2026, Withdrawal",
      }),
    );
    expect(screen.getByText(s.why.cashPaired)).toBeInTheDocument();
  });

  it("offers a property, and what its rows are, only once it has rows", async () => {
    const empty = { display_name: "Empty", account_kind: "property", has_transactions: false };
    state.accounts.push(account(3, empty as Partial<(typeof state.accounts)[number]>));
    renderPage();
    await screen.findByRole("table");
    const offered = () =>
      within(screen.getByLabelText(s.account))
        .getAllByRole("option")
        .map((o) => o.textContent);
    expect(offered()).toEqual([s.allAccounts, "Bank", "Broker"]);
    expect(within(screen.getByLabelText(s.type)).queryByText(items.rent)).toBeNull();
  });

  it("shows the kind of a cost of buying beside its type, and marks a typed row", async () => {
    state.accounts.push(account(3, { display_name: "Flat", account_kind: "property" }));
    state.page = () =>
      txPage([
        tx(1, {
          account_id: 3,
          type: "CASH_DEPOSIT",
          property_item: "purchase_costs",
          cost_kind: "lawyer",
          typed: true,
          manual: true,
          direction: "in",
          external: true,
          flow_ils: "1",
        }),
      ]);
    renderPage();
    const table = await screen.findByRole("table");
    expect(await within(table).findByText(/Costs of buying · Lawyer/)).toBeInTheDocument();
    expect(within(table).getByRole("button", { name: "Typed" })).toBeInTheDocument();
  });

  it("says on which day a cost from before the purchase counts", async () => {
    state.accounts.push(account(3, { display_name: "Flat", account_kind: "property" }));
    state.page = () =>
      txPage([
        tx(1, {
          account_id: 3,
          type: "CASH_DEPOSIT",
          property_item: "purchase_costs",
          counts_on: "2026-04-01",
        }),
      ]);
    renderPage();
    const table = await screen.findByRole("table");
    fireEvent.click(await within(table).findByRole("button", { name: /Open details/ }));
    expect(await screen.findByText("Paid before the purchase; counts on")).toBeInTheDocument();
    expect(screen.getByText("01/04/2026")).toBeInTheDocument();
  });

  it("says who paid a payment of the price", async () => {
    state.accounts.push(account(3, { display_name: "Flat", account_kind: "property" }));
    state.page = () =>
      txPage([
        tx(1, {
          account_id: 3,
          type: "CASH_DEPOSIT",
          property_item: "purchase_payment",
          paid_by: "mortgage",
          typed: true,
          manual: true,
          direction: null,
          external: false,
        }),
        tx(2, {
          account_id: 3,
          type: "CASH_DEPOSIT",
          property_item: "purchase_payment",
          paid_by: "owner",
          typed: true,
          manual: true,
          direction: "in",
          external: true,
          flow_ils: "1",
        }),
      ]);
    renderPage();
    const table = await screen.findByRole("table");
    expect(
      await within(table).findByText(/Payment of the price · paid by the mortgage/),
    ).toBeInTheDocument();
    expect(within(table).getByText(/Payment of the price · paid by you/)).toBeInTheDocument();
  });

  it("names a property's rows by what they are, and filters by it", async () => {
    state.accounts.push(account(3, { display_name: "Flat", account_kind: "property" }));
    const row = (id: number, over: Parameters<typeof tx>[1]) =>
      tx(id, { account_id: 3, manual: true, external: true, flow_ils: "1", ...over });
    const held = { external: false, direction: null, flow_ils: null };
    const rows = [
      row(1, { type: "DIVIDEND", property_item: "rent", direction: "out" }),
      row(2, { type: "FEE_OTHER", property_item: "repair", direction: "in" }),
      row(3, { type: "FEE_MGMT", property_item: "management_fee", ...held }),
      row(4, { type: "CASH_DEPOSIT", property_item: "improvement", direction: "in" }),
      row(5, { type: "CASH_DEPOSIT", property_item: "purchase_costs", direction: "in" }),
      row(6, { type: "CASH_DEPOSIT", property_item: "deposit", direction: "in" }),
      row(7, { type: "CASH_WITHDRAWAL", property_item: "withdrawal", direction: "out" }),
      row(8, { type: "CASH_DEPOSIT", property_item: "mortgage_payment", direction: "in" }),
      row(9, { type: "TAX", property_item: "income_tax", direction: "in" }),
      row(10, { type: "TAX_REFUND", property_item: "income_tax_refund", direction: "out" }),
    ];
    state.page = () => txPage(rows);
    renderPage();
    const table = await screen.findByRole("table");
    expect(within(table).getByText(items.rent)).toBeInTheDocument();
    expect(within(table).getByText(items.mortgage_payment)).toBeInTheDocument();
    expect(within(table).getByText(items.income_tax)).toBeInTheDocument();
    expect(within(table).getByText(items.income_tax_refund)).toBeInTheDocument();
    expect(within(table).queryByText(en.data.types.DIVIDEND)).toBeNull();
    for (const open of within(table).getAllByRole("button", { expanded: false }))
      if (open.getAttribute("aria-label")) fireEvent.click(open);
    for (const why of [
      s.why.propertyReceived,
      s.why.propertyPaid,
      s.why.propertyHeld,
      s.why.propertyImprovement,
      s.why.propertyCosts,
      s.why.propertyDeposit,
      s.why.propertyWithdrawal,
      s.why.propertyMortgage,
      s.why.propertyIncomeTax,
      s.why.propertyTaxRefund,
    ])
      expect(within(table).getByText(why)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(s.type), { target: { value: "repair" } });
    await waitFor(() => {
      expect(last().getAll("property_item")).toEqual(["repair"]);
    });
    expect(last().has("type")).toBe(false);
    expect(
      screen.getByRole("button", { name: s.chip.remove.replace("{{label}}", items.repair) }),
    ).toBeInTheDocument();
  });

  it("filters, shows a chip per filter and removes them", async () => {
    renderPage();
    await screen.findByRole("table");
    fireEvent.change(screen.getByLabelText(s.type), { target: { value: "BUY" } });
    await waitFor(() => {
      expect(last().getAll("type")).toEqual(["BUY"]);
    });
    fireEvent.change(screen.getByLabelText(s.account), { target: { value: "2" } });
    fireEvent.change(screen.getByLabelText(s.security), { target: { value: "9" } });
    fireEvent.click(screen.getByLabelText(s.externalOnly));
    fireEvent.click(screen.getByRole("button", { name: s.presets.thisYear }));
    await waitFor(() => {
      expect(last().get("external")).toBe("true");
    });
    expect(last().get("account_id")).toBe("2");
    expect(last().get("security_id")).toBe("9");
    expect(last().get("from")).toMatch(/^\d{4}-01-01$/);
    expect(screen.getByRole("button", { name: s.presets.thisYear })).toHaveAttribute(
      "aria-pressed",
      "true",
    );

    const remove = screen.getByRole("button", { name: "Remove filter: Broker" });
    fireEvent.click(remove);
    await waitFor(() => {
      expect(last().get("account_id")).toBeNull();
    });
    fireEvent.click(screen.getByRole("button", { name: s.clearAll }));
    await waitFor(() => {
      expect(last().get("type")).toBeNull();
    });
    expect(last().get("external")).toBeNull();
    expect(screen.queryByRole("button", { name: /Remove filter/ })).toBeNull();
  });

  it("searches once typing pauses", async () => {
    renderPage();
    await screen.findByRole("table");
    fireEvent.change(screen.getByLabelText(s.search), { target: { value: "  fund " } });
    expect(screen.getByRole("button", { name: "Remove filter: Search: fund" })).toBeInTheDocument();
    await waitFor(() => {
      expect(last().get("q")).toBe("fund");
    });
  });

  it("takes a custom range, and says when it ends before it starts", async () => {
    renderPage();
    await screen.findByRole("table");
    fireEvent.click(screen.getByRole("button", { name: s.presets.custom }));
    fireEvent.change(screen.getByLabelText(s.from), { target: { value: "2026-03-01" } });
    await waitFor(() => {
      expect(last().get("from")).toBe("2026-03-01");
    });
    expect(screen.getByRole("button", { name: "Remove filter: From 01/03/2026" })).toBeVisible();
    const before = requests.length;
    fireEvent.change(screen.getByLabelText(s.to), { target: { value: "2026-02-01" } });
    expect(await screen.findAllByText(s.badRange)).not.toHaveLength(0);
    expect(requests).toHaveLength(before);
  });

  it("sorts and pages", async () => {
    state.page = (q) => txPage(ROWS, { total: 120, page: Number(q.get("page") ?? 1) });
    renderPage();
    await screen.findByText("Rows 1–50 of 120");
    expect(screen.getByRole("button", { name: s.prev })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: s.next }));
    await screen.findByText("Rows 51–100 of 120");
    fireEvent.click(screen.getByRole("button", { name: s.next }));
    await screen.findByText("Rows 101–120 of 120");
    expect(screen.getByRole("button", { name: s.next })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: s.prev }));
    await waitFor(() => {
      expect(last().get("page")).toBe("2");
    });
    fireEvent.click(screen.getByRole("button", { name: s.columns.date }));
    await waitFor(() => {
      expect(last().get("order")).toBe("asc");
    });
    expect(last().get("page")).toBe("1");
    expect(screen.getByRole("columnheader", { name: s.columns.date })).toHaveAttribute(
      "aria-sort",
      "ascending",
    );
  });

  it("says when rows aren't in the sums, or are estimated", async () => {
    state.page = () =>
      txPage(ROWS, { totals: { into: "0", out_of: "0", costs: "0", unvalued: 2, approximate: 1 } });
    renderPage();
    expect(
      await screen.findByText(
        "2 rows have no stored exchange rate or price for their day, so they aren't in the sums.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "1 row is valued at an approximate exchange rate or price (a market rate, a nearby trade's price, another listing's or the last known one).",
      ),
    ).toBeInTheDocument();
  });

  it("points to the Data page while files wait for an answer", async () => {
    const unknown = { unknown_actions: [{ raw_action: "credit", description: null }] };
    state.imports = [
      staged({ id: 5, rows: 3 }, unknown),
      staged({ id: 6, rows: 2 }, unknown),
      staged({ id: 7, rows: 9 }),
    ];
    renderPage();
    const banner = await screen.findByText(
      "2 files are waiting for your answers on the Data page. Their rows (5) aren't shown here or counted yet.",
    );
    const link = within(banner.parentElement as HTMLElement).getByRole("link", {
      name: s.toQuestions,
    });
    expect(link).toHaveAttribute("href", "#/data");
  });

  it("says what to do when there's nothing, or nothing matches", async () => {
    state.page = () => txPage([]);
    renderPage();
    expect(await screen.findByText(s.emptyAll)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: s.toData })).toHaveAttribute("href", "#/data");
    fireEvent.click(screen.getByLabelText(s.externalOnly));
    expect(await screen.findByText(s.empty)).toBeInTheDocument();
    const region = screen.getByRole("region", { name: s.title });
    fireEvent.click(within(region).getByRole("button", { name: s.clearAll }));
    expect(await screen.findByText(s.emptyAll)).toBeInTheDocument();
  });

  it("shows an error with a retry", async () => {
    let fail = true;
    state.page = () => (fail ? [500, { code: "internal_error" }] : txPage(ROWS));
    renderPage();
    const retry = await screen.findByRole("button", { name: en.errors.retry });
    fail = false;
    fireEvent.click(retry);
    expect(await screen.findByRole("table")).toBeInTheDocument();
  });

  it("asks for a portfolio when there is none", async () => {
    state.portfolios = [];
    renderPage();
    expect(await screen.findByText(en.home.noPortfolio)).toBeInTheDocument();
  });

  it("on a phone: cards, and the filters behind a button with their count", async () => {
    media.phoneWidth = true;
    renderPage();
    const filter = await screen.findByRole("button", { name: s.filterButton });
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.queryByLabelText(s.search)).toBeNull();
    expect(await screen.findAllByRole("listitem")).toHaveLength(3);
    expect(screen.getByText(s.legendQ)).toBeInTheDocument();
    expect(screen.getByText("3 rows · in ₪4,603 · out ₪0 · fees ₪7")).toBeInTheDocument();

    fireEvent.click(filter);
    expect(filter).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(screen.getByLabelText(s.externalOnly));
    expect(screen.getByRole("button", { name: "Filter (1)" })).toBeInTheDocument();

    const [card] = screen.getAllByRole("listitem");
    if (!card) throw new Error("no card");
    expect(within(card).getByText("$1,000.00")).toBeInTheDocument(); // foreign: its own currency first
    fireEvent.click(within(card).getByRole("button", { name: /Open details/ }));
    expect(within(card).getByText(s.why.deposit)).toBeInTheDocument();
    expect(within(card).getByText(s.less)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: s.sortNewest }));
    await waitFor(() => {
      expect(last().get("order")).toBe("asc");
    });
  });
});
