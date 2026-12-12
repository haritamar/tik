import { origin, PORTS } from "../ports";
import he from "../src/i18n/he.json" with { type: "json" };
import { expect, test } from "./base";

// The security drawer's ticker and price forms through the real backend, on the synthetic
// portfolio (e2e/seed.py). The edits change the shared seeded server, so one project runs them.
const BASE = origin(PORTS.seeded);
const TICKERS = ["ZZTEST.TA", "ZZTEST2.TA"] as const; // alternated, so a reused server still has a change
const DAY = "2024-12-02"; // a Monday between the seed's weekly prices

test("the security drawer: set a ticker, then enter a price", async ({ page, request }, info) => {
  test.skip(info.project.name !== "he-light", "edits shared data once per run");
  const s = he.security;

  const portfolios = (await (await request.get(`${BASE}/api/portfolios`)).json()) as {
    id: number;
    name: string;
  }[];
  const portfolio = portfolios.find((p) => p.name === "Demo");
  if (!portfolio) throw new Error("the seeded portfolio is missing");
  const headers = { "X-Tik-Portfolio": String(portfolio.id) };
  const securities = (await (await request.get(`${BASE}/api/securities`, { headers })).json()) as {
    id: number;
    tase_number: string | null;
    ticker: string | null;
  }[];
  const security = securities.find((x) => x.tase_number === "2222222");
  const accounts = (await (await request.get(`${BASE}/api/accounts`, { headers })).json()) as {
    id: number;
  }[];
  const account = accounts[0];
  const TICKER = security?.ticker === TICKERS[0] ? TICKERS[1] : TICKERS[0];
  if (!security || !account) throw new Error("the seeded security or account is missing");

  await page.goto(`${BASE}/?security=${String(security.id)}&in=${String(account.id)}#/returns`);
  const drawer = page.getByRole("dialog");
  await expect(drawer.getByText(s.managerOnly)).toBeHidden();

  // The ticker: typed, confirmed, saved.
  await drawer.getByRole("button", { name: s.changeTicker }).click();
  await drawer.getByLabel(s.tickerLabel).fill(TICKER);
  await drawer.getByRole("button", { name: s.saveTicker }).click();
  await expect(drawer.getByRole("alert")).toContainText(TICKER);
  await drawer.getByRole("button", { name: s.confirmChange }).click();
  await expect(drawer.getByText(s.tickerSaved)).toBeVisible();
  await expect(drawer.getByText(TICKER)).toBeVisible();

  // A manual price for a past day, near the neighbouring ones so no unit question comes up.
  await drawer.getByLabel(s.date).fill(DAY);
  await drawer.getByLabel(s.priceIn.replace("{{unit}}", s.agorot)).fill("1501");
  await drawer.getByRole("button", { name: s.savePrice }).click();
  await expect(drawer.getByText(s.priceSaved.replace("{{date}}", "02/12/2024"))).toBeVisible();
});
