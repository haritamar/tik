// Test helpers: a fake API answering by path, and pages rendered with every provider.
// Invented values only.
import { render } from "@testing-library/react";
import type { ReactNode } from "react";
import { vi } from "vitest";

import type { components } from "../api/schema";
import { createQueryClient, Providers } from "../app/Providers";

type S = components["schemas"];

/** A response body, or a function of the request's URL giving one. */
export type Route = unknown;

export const requests: URL[] = [];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** Answers each path from `routes` (a body, or a function of the URL); 404 otherwise.
 * A function may return a promise of a response: one that never settles keeps the path loading. */
export function fakeApi(routes: Record<string, Route>) {
  requests.length = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn((request: Request) => {
      const url = new URL(request.url);
      requests.push(url);
      const route = routes[url.pathname];
      if (route === undefined)
        return Promise.resolve(json({ code: "not_found", message: "x", details: {} }, 404));
      const body = typeof route === "function" ? (route as (u: URL) => unknown)(url) : route;
      if (body instanceof Response) return Promise.resolve(body);
      if (body instanceof Promise) return body as Promise<Response>;
      return Promise.resolve(json(body));
    }),
  );
}

export function failure(status = 500): Response {
  return json({ code: "internal_error", message: "x", details: {} }, status);
}

export function renderWithProviders(node: ReactNode) {
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  return render(
    <Providers queryClient={client} env="test">
      {node}
    </Providers>,
  );
}

export const PORTFOLIOS: S["PortfolioOut"][] = [
  { id: 1, name: "Mine", locale: "he", role: "manage", is_demo: false },
];

export function ret(
  rate: number | null,
  annualized = true,
  days = 400,
  cumulative?: number | null,
): S["ReturnOut"] {
  return cumulative === undefined
    ? { rate, annualized, days }
    : { rate, annualized, days, cumulative };
}

export function period(
  over: Partial<S["PeriodOut"]> & { start: string; end: string },
): S["PeriodOut"] {
  return {
    account_id: null,
    security_id: null,
    name: "x",
    partial: false,
    mwr: ret(0.05, false),
    twr: ret(0.04, false),
    real_mwr: ret(0.02, false),
    real_twr: ret(0.01, false),
    inflation: 0.03,
    valued_to: null,
    held_at_end: null,
    estimate: null,
    ...over,
  };
}

export function line(over: Partial<S["SummaryLineOut"]>): S["SummaryLineOut"] {
  return {
    name: "x",
    account_id: null,
    group: null,
    since: "2024-01-01",
    value: "1000",
    share: null,
    nominal: ret(0.07),
    real: ret(0.04),
    valued_to: null,
    estimate: null,
    this_year: null,
    warnings: [],
    notes: [],
    ...over,
  };
}

export const ACCOUNTS: S["AccountOut"][] = [
  {
    id: 1,
    institution: "excellence",
    external_account_no: null,
    display_name: "Broker A",
    account_kind: "brokerage",
    is_ira: false,
    cash_model: "inside",
    base_currency: "ILS",
    group: "investments",
    group_is_default: true,
    cadence: "monthly",
    cadence_is_default: true,
    fetchable: false,
    auto_save_fetches: null,
    has_transactions: true,
  },
  {
    id: 2,
    institution: "phoenix",
    external_account_no: null,
    display_name: "Pension B",
    account_kind: "pension",
    is_ira: false,
    cash_model: "inside",
    base_currency: "ILS",
    group: "retirement",
    group_is_default: true,
    cadence: "quarterly",
    cadence_is_default: true,
    fetchable: false,
    auto_save_fetches: null,
    has_transactions: true,
  },
];

/** A property abroad, as an account, and why it is left out while its currency has no rate. */
export const HOME_ABROAD: S["AccountOut"] = {
  id: 3,
  institution: "manual",
  external_account_no: null,
  display_name: "Home abroad",
  account_kind: "property",
  is_ira: false,
  cash_model: "inside",
  base_currency: "USD",
  group: "real_estate",
  group_is_default: true,
  cadence: "monthly",
  cadence_is_default: true,
  fetchable: false,
  auto_save_fetches: null,
  has_transactions: false,
};
export const NO_RATE: S["NoteOut"] = {
  code: "no_rate_at_all",
  params: { account: "Home abroad", currency: "USD" },
  text: "Home abroad: there is no USD exchange rate at all",
};

/** An account counted at its last known value: something it holds has no price. */
export const OUTDATED: S["OutdatedOut"] = {
  account_id: 1,
  as_of: "2026-11-09",
  value: "60000",
  reason: {
    code: "no_price",
    params: { security_id: 10, security_name: "World ETF" },
    text: "World ETF: no price",
  },
  without_report: false,
};

/** A property bought in a month, carried by the national index, whose owner lives in it. */
export const PROPERTY: S["PropertyEstimateOut"] = {
  account_id: 2,
  currency: "ILS",
  value: "1200000",
  low: "1104000",
  high: "1296000",
  basis: "national_index",
  index_day: "2026-09-30",
  checked_day: "2023-03-01",
  checked_kind: "purchase",
  checked_month_only: true,
  has_purchase: true,
  lived_in: true,
  owed: "0",
  owed_to_seller: "0",
  equity: "1200000",
  mortgage_as_of: null,
  mortgage_prepared: false,
  mortgage_known_from: null,
  mortgage_missing_years: [],
  before_mortgage: false,
};

export const SUMMARY: S["SummaryOut"] = {
  properties: [],
  estimated_history: [],
  end: "2026-11-15",
  currency: "ILS",
  view: "net",
  lines: [
    line({ account_id: 1, group: "investments", value: "60000", share: 0.6 }),
    line({
      account_id: 2,
      group: "retirement",
      value: "40000",
      share: 0.4,
      valued_to: "2026-09-30",
      nominal: ret(-0.02),
    }),
  ],
  total: line({
    value: "100000",
    share: 1,
    nominal: ret(0.061),
    real: ret(0.031),
    this_year: {
      start: "2026-01-01",
      end: "2026-11-15",
      opening: "80000",
      deposits: "12000",
      gain: "8000",
      change: "20000",
      closing: "100000",
    },
  }),
  group_totals: [
    line({ group: "investments", value: "60000", share: 0.6, nominal: ret(0.07) }),
    line({ group: "retirement", value: "40000", share: 0.4, nominal: ret(-0.02) }),
  ],
  problems: [],
  left_out: [],
  outdated: [],
  approximate_values: [],
  approximate: [],
};

export const HEALTH: S["AccountHealthOut"][] = [
  {
    account_id: 1,
    label: "Broker A",
    status: "ok",
    segments: [{ start: "2024-01-01", end: "2026-11-10" }],
    start: "2024-01-01",
    anchor: null,
    missing: [],
    notes: [],
    messages: [],
    data_as_of: "2026-11-10",
    cadence: "monthly",
    cadence_is_default: true,
    due_through: "2026-11-30",
    due_by: "2026-12-10",
    stale: false,
    closed: false,
    held_imports: 0,
    estimate: null,
  },
  {
    account_id: 2,
    label: "Pension B",
    status: "warning",
    segments: [{ start: "2024-01-01", end: "2026-09-30" }],
    start: "2024-01-01",
    anchor: null,
    missing: [],
    notes: [],
    messages: [],
    data_as_of: "2026-09-30",
    cadence: "quarterly",
    cadence_is_default: true,
    due_through: "2026-12-31",
    due_by: "2027-01-15",
    stale: false,
    closed: false,
    held_imports: 0,
    estimate: null,
  },
];

export const ALLOCATION: S["AllocationOut"] = {
  properties: [],
  estimated_history: [],
  day: "2026-11-15",
  currency: "ILS",
  total: "100000",
  exposure: "105000",
  margin: "-5000",
  mortgages: "0",
  holdings: [
    {
      is_property: false,
      is_mortgage: false,
      is_owed_to_seller: false,
      account_id: 1,
      security_id: 10,
      currency: "USD",
      value: "65000",
      quantity: "150.5",
      price: "120",
      weight: 0.65,
      share: 0.619,
      stock_share: 0.6,
      stock_basis: "band",
      stock_estimated: true,
      fund_balance: false,
      classes: [
        { asset_class: "stocks", value: "39000", share_of_holding: 0.6 },
        { asset_class: "bonds", value: "26000", share_of_holding: 0.4 },
      ],
      region: "north_america",
      style: "broad",
      manager: { kind: "manager", name: "Acme Funds", institution: null },
      class_source: "look_through",
      class_estimated: true,
      class_as_of: "2026-09-30",
      manual: false,
    },
    {
      is_property: false,
      is_mortgage: false,
      is_owed_to_seller: false,
      account_id: 1,
      security_id: null,
      currency: "USD",
      value: "-5000",
      quantity: null,
      price: null,
      weight: -0.05,
      share: null,
      stock_share: null,
      stock_basis: null,
      stock_estimated: false,
      fund_balance: false,
      classes: [],
      region: null,
      style: null,
      manager: null,
      class_source: null,
      class_estimated: false,
      class_as_of: null,
      manual: false,
    },
    {
      is_property: false,
      is_mortgage: false,
      is_owed_to_seller: false,
      account_id: 2,
      security_id: 11,
      currency: "ILS",
      value: "40000",
      quantity: "0.12345678",
      price: "324000.5",
      weight: 0.4,
      share: 0.381,
      stock_share: null,
      stock_basis: null,
      stock_estimated: false,
      fund_balance: false,
      classes: [{ asset_class: "crypto", value: "40000", share_of_holding: 1 }],
      region: "none",
      style: "none",
      manager: { kind: "none", name: null, institution: null },
      class_source: "kind",
      class_estimated: false,
      class_as_of: null,
      manual: false,
    },
  ],
  stocks: { share: 0.6, coverage: 0.619 },
  by_currency: [
    { key: "USD", value: "65000", share: 0.619, stock_share: null, stock_coverage: null },
    { key: "ILS", value: "40000", share: 0.381, stock_share: null, stock_coverage: null },
  ],
  by_currency_exposure: [
    { key: "foreign", value: "60000", share: 0.571, estimated: true },
    { key: "ILS", value: "40000", share: 0.381, estimated: false },
    { key: "unknown", value: "5000", share: 0.048, estimated: false },
  ],
  by_account: [
    { key: "1", value: "65000", share: 0.619, stock_share: 0.6, stock_coverage: 1 },
    { key: "2", value: "40000", share: 0.381, stock_share: null, stock_coverage: null },
  ],
  by_class: [
    {
      key: "stocks",
      value: "39000",
      share: 0.371,
      estimated: true,
      guaranteed_value: "0",
      guaranteed_share: null,
    },
    {
      key: "bonds",
      value: "26000",
      share: 0.248,
      estimated: true,
      guaranteed_value: "0",
      guaranteed_share: null,
    },
    {
      key: "crypto",
      value: "40000",
      share: 0.381,
      estimated: false,
      guaranteed_value: "0",
      guaranteed_share: null,
    },
  ],
  by_region: [
    { key: "none", name: null, security_id: null, value: "40000", share: 0.381 },
    { key: "north_america", name: null, security_id: null, value: "65000", share: 0.619 },
  ],
  by_style: [
    { key: "broad", name: null, security_id: null, value: "65000", share: 0.619 },
    { key: "none", name: null, security_id: null, value: "40000", share: 0.381 },
  ],
  by_manager: [
    {
      key: "manager:acme funds",
      name: "Acme Funds",
      security_id: null,
      value: "65000",
      share: 0.619,
    },
    { key: "none", name: null, security_id: null, value: "40000", share: 0.381 },
  ],
  concentration: {
    lines: [
      {
        account_id: null,
        key: "security:11",
        security_id: 11,
        manager: null,
        value: "40000",
        share: 0.381,
      },
    ],
    diversified: { value: "65000", share: 0.619 },
    cash: { value: "0", share: 0 },
    top5_share: 0.381,
    top10_share: 0.381,
    over: ["security:11"],
  },
  estimates: [],
  problems: [],
  left_out: [],
  outdated: [],
  approximate: [],
};

/** A security's classification: a fund looked through (estimated), nothing tagged by hand. */
export const CLASSIFICATION: S["ClassificationDetailsOut"] = {
  security_id: 10,
  kind: "etf",
  derived: {
    classes: [
      { asset_class: "stocks", pct: "60" },
      { asset_class: "bonds", pct: "40" },
    ],
    asset_class: "stocks",
    region: "north_america",
    style: "broad",
    manager: { kind: "manager", name: "Acme Funds", institution: null },
    guaranteed: false,
    class_source: "look_through",
    region_source: "catalog",
    style_source: "catalog",
    manager_source: "catalog",
    estimated: true,
    as_of: "2026-09-30",
  },
  manual: null,
  effective: {
    classes: [
      { asset_class: "stocks", pct: "60" },
      { asset_class: "bonds", pct: "40" },
    ],
    asset_class: "stocks",
    region: "north_america",
    style: "broad",
    manager: { kind: "manager", name: "Acme Funds", institution: null },
    guaranteed: false,
    class_source: "look_through",
    region_source: "catalog",
    style_source: "catalog",
    manager_source: "catalog",
    estimated: true,
    as_of: "2026-09-30",
  },
  look_through: { classes: [], estimated: true, as_of: "2026-09-30" },
};

function yearCosts(
  account_id: number | null,
  year: number,
  over: Partial<S["YearCostsOut"]> = {},
): S["YearCostsOut"] {
  return {
    account_id,
    year,
    start: `${String(year)}-01-01`,
    end: `${String(year)}-12-31`,
    trading: "100",
    account_fees: "200",
    crypto: "0",
    property_costs: "0",
    property_costs_by_item: [],
    mortgage_interest: "0",
    mortgage_fees: "0",
    mortgage_partial: false,
    fund_fees: "10",
    fund_fees_state: "full",
    fund_fees_share: 0.0002,
    total: "310",
    total_is_minimum: false,
    average_value: "60000",
    share: 0.0052,
    accounts_left_out: [],
    funds_without_fee: [],
    funds_unvalued: [],
    ...over,
  };
}

function security(
  id: number,
  name: string,
  over: Partial<S["SecurityOut"]> = {},
): S["SecurityOut"] {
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
    ...over,
  };
}

function costSum(over: Partial<S["CostSumOut"]>): S["CostSumOut"] {
  return {
    start: "2026-01-01",
    end: "2026-11-15",
    trading: "100",
    account_fees: "400",
    crypto: "0",
    property_costs: "0",
    property_costs_by_item: [],
    mortgage_interest: "0",
    mortgage_fees: "0",
    mortgage_partial: false,
    fund_fees: "20",
    fund_fees_state: "full",
    fund_fees_share: 0.0002,
    total: "520",
    total_is_minimum: false,
    share: 0.0052,
    pace: "590",
    pace_share: 0.0059,
    accounts_left_out: [],
    funds_without_fee: [],
    funds_unvalued: [],
    ...over,
  };
}

export const COSTS: S["CostsOut"] = {
  properties: [],
  left_out: [],
  outdated: [],
  currency: "ILS",
  end: "2026-11-15",
  rows: [
    yearCosts(1, 2025),
    yearCosts(1, 2026, { end: "2026-11-15", share: 0.004 }),
    yearCosts(2, 2025, { trading: "0", total: "210", share: null }),
    yearCosts(2, 2026, { end: "2026-09-30", trading: "0", total: "210" }),
  ],
  totals: [
    yearCosts(null, 2025, {
      account_fees: "400",
      fund_fees: "20",
      fund_fees_share: 0.0004,
      total: "520",
      share: 0.0052,
    }),
    yearCosts(null, 2026, {
      end: "2026-11-15",
      crypto: "-20",
      fund_fees: "20",
      fund_fees_share: 0.0004,
      total: "300",
    }),
  ],
  to_date: costSum({}),
  same_period_last_year: costSum({
    start: "2025-01-01",
    end: "2025-11-15",
    account_fees: "330",
    total: "450",
    share: 0.0045,
    pace: null,
    pace_share: null,
  }),
  all_time: costSum({
    start: "2025-01-01",
    account_fees: "800",
    fund_fees: "40",
    fund_fees_share: 0.0004,
    total: "1040",
    share: 0.0104,
    pace: null,
    pace_share: null,
  }),
  estimates: [],
  problems: [],
  approximate: [],
};

/** The same costs when two funds (10 has no fee figure; 11 has days that could not be valued)
 * make the sums minimums. */
export const COSTS_MINIMUM: S["CostsOut"] = {
  ...COSTS,
  to_date: costSum({
    fund_fees_state: "minimum",
    total_is_minimum: true,
    funds_without_fee: [10],
    funds_unvalued: [11],
  }),
  all_time: costSum({
    start: "2025-01-01",
    account_fees: "800",
    fund_fees: "40",
    fund_fees_share: 0.0004,
    total: "1040",
    share: 0.0104,
    pace: null,
    pace_share: null,
    fund_fees_state: "minimum",
    total_is_minimum: true,
    funds_without_fee: [10],
    funds_unvalued: [11],
  }),
};

export const SECURITIES: S["SecurityOut"][] = [
  security(10, "World ETF", {
    symbol: "VT",
    currency: "USD",
    price_unit: "major",
    ticker: "VT",
    ticker_origin: "catalog",
    no_ticker: false,
    unit_changed: false,
    last_price_date: "2026-11-13",
    last_price_sources: ["yfinance"],
    last_price: "112.4",
    last_price_unit: "major",
    last_price_currency: "USD",
    abroad_prices: null,
    checked: [],
    overruled_currencies: [],
  }),
  security(11, "Pension track", { kind: "mutual_fund" }),
  security(12, "A share", { kind: "stock" }),
];

export const SERIES: S["SeriesOut"] = {
  properties: [],
  since: "2026-08-01",
  left_out: [],
  outdated: [],
  currency: "ILS",
  points: [
    { day: "2026-08-31", value: "90000", contributions: "85000", gain: "5000" },
    { day: "2026-09-30", value: "95000", contributions: "88000", gain: "7000" },
    { day: "2026-10-31", value: "97000", contributions: "99000", gain: "-2000" },
    { day: "2026-11-15", value: "100000", contributions: "92000", gain: "8000" },
  ],
  estimates: [],
  estimated_history: [],
  problems: [],
  approximate: [],
};

export const RETURNS: S["ReturnsOut"] = {
  properties: [],
  estimated_history: [],
  estimated_prices: [],
  by: "year",
  overlap: false,
  end: "2026-11-15",
  rows: [
    period({ account_id: 1, start: "2025-03-10", end: "2025-12-31", partial: true }),
    period({ account_id: 1, start: "2026-01-01", end: "2026-11-15", partial: true }),
    period({ account_id: 2, start: "2025-01-01", end: "2025-12-31", mwr: ret(-0.03, false) }),
    period({ account_id: 2, start: "2026-01-01", end: "2026-09-30", partial: true }),
    period({ start: "2025-01-01", end: "2025-12-31", mwr: ret(0.12, false) }),
    period({ start: "2026-01-01", end: "2026-11-15", partial: true, mwr: ret(0.082, false) }),
  ],
  all_time: [
    period({ account_id: 1, start: "2025-03-10", end: "2026-11-15", mwr: ret(0.09) }),
    period({
      account_id: 2,
      start: "2025-01-01",
      end: "2026-09-30",
      mwr: ret(-0.01),
      valued_to: "2026-09-30",
    }),
    period({
      start: "2025-01-01",
      end: "2026-11-15",
      mwr: ret(0.07, true, 400, 0.9),
      twr: ret(0.065, true, 400, 0.84),
      inflation: 0.05,
    }),
  ],
  problems: [],
  left_out: [],
  outdated: [],
  approximate: [],
};

/** A rented flat bought in March 2023, with two years and a half of its own return. */
/** What only an estimate from sales has. */
export const TYPED = { low: null, high: null, sales: null };

export const FLAT: S["PropertyOut"] = {
  account_id: 5,
  name: "The flat",
  country: "IL",
  currency: "ILS",
  city: "Haifa",
  street: "Example 1",
  area_sqm: "64",
  occupancy: "rented",
  has_mortgage: false,
  index_series: "cbs:1",
  mortgage: null,
  costs: [{ id: 1, amount: "30000", date: null, kind: null }],
  payments: [],
  payments_in_rows: false,
  paid_days_in_rows: [],
  to_pay: null,
  nadlan_url: null,
  land_parcel: null,
  location: {
    check: null,
    matched: null,
    latitude: null,
    longitude: null,
    street_unlisted: false,
    similar_streets: [],
  },
  values: [
    { id: 1, date: "2022-03-01", month_only: true, amount: "900000", kind: "purchase", ...TYPED },
    {
      id: 2,
      date: "2026-05-20",
      month_only: false,
      amount: "1100000",
      kind: "appraisal",
      ...TYPED,
    },
  ],
  estimate: {
    account_id: 5,
    currency: "ILS",
    value: "1120000",
    low: "1064000",
    high: "1176000",
    basis: "district_index",
    index_day: "2026-09-30",
    checked_day: "2026-05-20",
    checked_kind: "appraisal",
    checked_month_only: false,
    has_purchase: true,
    lived_in: false,
    owed: "0",
    owed_to_seller: "0",
    equity: "1120000",
    mortgage_as_of: null,
    mortgage_prepared: false,
    mortgage_known_from: null,
    mortgage_missing_years: [],
    before_mortgage: false,
  },
  rows: 0,
};

function flatYear(
  start: string,
  end: string,
  over: Partial<S["PropertyPeriodOut"]> = {},
): S["PropertyPeriodOut"] {
  return {
    start,
    end,
    partial: !start.endsWith("-01-01") || !end.endsWith("-12-31"),
    put_in: "0",
    change: "45000",
    net_rent: "36000",
    income: 0.036,
    capital: 0.045,
    total: 0.081,
    yield_on_cost: 0.039,
    total_ils: null,
    income_tax: null,
    ...over,
  };
}

export const FLAT_FIGURES: S["PropertyFiguresOut"] = {
  account_id: 5,
  value_ils: "1120000",
  owed_ils: "0",
  to_seller_ils: "0",
  equity_ils: "1120000",
  cash_on_cash: null,
  periods: [
    flatYear("2022-03-01", "2022-12-31", {
      put_in: "930000",
      change: "-30000",
      capital: -0.032,
      total: 0.004,
    }),
    flatYear("2023-01-01", "2023-12-31"),
    flatYear("2024-01-01", "2024-12-31"),
    flatYear("2025-01-01", "2025-12-31"),
    flatYear("2026-01-01", "2026-11-15", { net_rent: "31000" }),
  ],
  first_value: null,
  put_in: "930000",
  change: "190000",
  net_rent: "175000",
  income_tax: null,
  purchase_costs: "30000",
  costs_in_rows: false,
  last_rent: "2026-11-01",
  held: "2500",
  xirr: ret(0.067),
  xirr_ils: null,
  missing_rate: false,
};

export const PLACES: S["PlacesOut"] = {
  towns: [{ he: "חיפה", en: "Haifa", series: "cbs:1" }],
  areas: [{ series: "fhfa:10180", name: "Abilene, TX" }],
  national: "cbs:national",
  israeli: ["cbs:1", "cbs:national"],
};

/** The routes every page here reads, answered with the invented portfolio above. */
export function portfolioRoutes(over: Record<string, Route> = {}): Record<string, Route> {
  return {
    "/api/portfolios": PORTFOLIOS,
    "/api/health/quiet": [],
    "/api/health/splits": { questions: [], answered: [] },
    "/api/health/tracks": [],
    "/api/health/closed": [],
    "/api/health/same-funds": [],
    "/api/health/kinds": [],
    "/api/health/open-counts": { questions: 0, held_files: 0, stale: 0 },
    "/api/imports": [],
    "/api/imports/sent": [],
    "/api/health/transfers": {
      pairs: [],
      cash_pairs: [],
      arrivals: [],
      unmatched: [],
      answered: [],
    },
    "/api/analytics/summary": SUMMARY,
    "/api/accounts": ACCOUNTS,
    "/api/health/accounts": HEALTH,
    "/api/analytics/allocation": ALLOCATION,
    "/api/securities": SECURITIES,
    "/api/securities/10/classification": CLASSIFICATION,
    "/api/analytics/value-series": SERIES,
    "/api/analytics/costs": COSTS,
    "/api/properties": [FLAT],
    "/api/properties/places": PLACES,
    "/api/analytics/properties": {
      end: "2026-11-15",
      value: "1120000",
      owed: "0",
      owed_to_seller: "0",
      equity: "1120000",
      left_out: [],
      properties: [FLAT_FIGURES],
    },
    "/api/analytics/returns": (url: URL) => {
      if (url.searchParams.get("yearly") === "true")
        return {
          ...RETURNS,
          by: "security",
          rows: [
            period({ security_id: 10, start: "2025-03-10", end: "2025-12-31", partial: true }),
            period({ security_id: 10, start: "2026-01-01", end: "2026-11-15", partial: true }),
            period({ security_id: 11, start: "2026-01-01", end: "2026-11-15", partial: true }),
          ],
          all_time: [period({ security_id: 10, start: "2025-03-10", end: "2026-11-15" })],
        };
      if (url.searchParams.get("by") === "security")
        return {
          ...RETURNS,
          by: "security",
          all_time: [],
          rows: [
            period({
              account_id: null,
              security_id: 10,
              name: "World ETF",
              start: "2025-03-10",
              end: "2026-11-15",
              mwr: ret(0.11),
            }),
          ],
        };
      return RETURNS;
    },
    "/api/transactions": {
      items: [
        { value_date: "2026-09-12", type: "BUY" },
        { value_date: "2026-10-02", type: "SELL" },
        { value_date: "2026-10-03", type: "BUY" },
      ],
      total: 3,
      page: 1,
      page_size: 500,
    },
    ...over,
  };
}
