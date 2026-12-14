import type { Page } from "@playwright/test";

import { origin, PORTS } from "../ports";
import he from "../src/i18n/he.json" with { type: "json" };
import { CSRF } from "./api";
import { expect, test } from "./base";
import { ownUser } from "./user";

// In order, not at once: an answer about a shared security is listed in every portfolio, so one
// test's would be counted among the other's earlier answers.
test.describe.configure({ mode: "default" });

// The admin's question about a shared security through the real backend (e2e/seed.py asks it).
// Answers change the shared seeded server, so one project runs this, and it ends as it began.
test("a shared security's question: keep, change the answer, use it, undo", async ({
  page,
}, info) => {
  test.skip(info.project.name !== "he-light", "edits shared data once per run");
  const s = he.data.sharedSecurity;
  const change = he.data.questions.changeAnswer;

  await page.goto(`${origin(PORTS.seeded)}/#/data`);
  const card = page.getByRole("article", { name: s.kind });
  await expect(card).toContainText("ZZFUND");
  await card.getByRole("button", { name: s.keepUnknown }).click();
  await expect(card.getByRole("status")).toBeVisible();
  await card.getByRole("button", { name: change }).click();

  await card.getByRole("button", { name: /ZZFUND/ }).click();
  await expect(card.getByRole("status")).toContainText("ZZFUND");
  // After a reload the answer is under the earlier ones, where it can be changed back.
  await page.reload();
  await expect(card).toBeHidden();
  await page.getByRole("button", { name: /\(1\)$/ }).click();
  await page
    .getByRole("list", { name: he.data.answered.title })
    .getByRole("listitem")
    .filter({ hasText: "ZZFUND" })
    .getByRole("button")
    .click();
  await expect(card.getByRole("button", { name: s.keepUnknown })).toBeVisible();
});

/** Opens the seeded server on the portfolio with statements from before its transactions. */
async function oldStatements(page: Page) {
  const found = await page.request.get(`${origin(PORTS.seeded)}/api/portfolios`);
  const portfolios = (await found.json()) as { id: number; name: string }[];
  const id = portfolios.find((p) => p.name === "Old statements")?.id;
  if (id === undefined) throw new Error("the seed has no such portfolio");
  await page.addInitScript((value) => {
    window.localStorage.setItem("tik-portfolio", value);
  }, String(id));
  return id;
}

// The fund's units grew tenfold between its two statements (31/01 and 29/02/2024): until that is
// answered the history starts after the second one, and a split or a trade brings the first back.
test("the split question: answer, change the answer, and the history it holds back", async ({
  page,
}, info) => {
  test.skip(info.project.name !== "he-light", "edits shared data once per run");
  const s = he.data.splits;
  const change = he.data.questions.changeAnswer;
  const portfolio = { "X-Tik-Portfolio": String(await oldStatements(page)) };
  // A failed attempt may have left its answer: a retry runs on the same server.
  const splits = `${origin(PORTS.seeded)}/api/health/splits`;
  const left = await page.request.get(splits, { headers: portfolio });
  for (const { id } of ((await left.json()) as { answered: { id: number }[] }).answered)
    await page.request.delete(`${splits}/${String(id)}`, { headers: { ...portfolio, ...CSRF } });
  const home = `${origin(PORTS.seeded)}/#/`;
  const returns = page.getByRole("region", { name: he.home.returnTitle });

  await page.goto(`${home}data`);
  const card = page.getByRole("article", { name: s.kind });
  await expect(card).toContainText("קרן מתפצלת סינתטית");
  await expect(card).toContainText("31/01/2024");
  await expect(card).toContainText("29/02/2024");
  await page.goto(home);
  await expect(returns).toContainText("01/03/2024");

  await page.goto(`${home}data`);
  await card.getByRole("button", { name: s.bought }).click();
  await expect(card.getByRole("status")).toContainText("קניתם");
  await card.getByRole("button", { name: change }).click();
  await card.getByRole("button", { name: s.yes }).click();
  await expect(card.getByRole("status")).toContainText("לא עבר כסף");
  await page.goto(home);
  await expect(returns).toContainText("01/02/2024");

  // After a reload the answer is under the earlier ones, where it can be changed back.
  const takeBack = async () => {
    await page.goto(`${home}data`);
    await page.reload();
    await page.getByRole("button", { name: /\(\d+\)$/ }).click();
    await expect(card).toBeHidden();
    await page
      .getByRole("list", { name: he.data.answered.title })
      .getByRole("listitem")
      .filter({ hasText: "קרן מתפצלת סינתטית" })
      .getByRole("button")
      .click();
    await expect(card.getByRole("button", { name: s.yes })).toBeVisible();
  };
  await takeBack();
  await page.goto(home);
  await expect(returns).toContainText("01/03/2024");

  // A purchase brings the first statement back too.
  await page.goto(`${home}data`);
  await card.getByRole("button", { name: s.bought }).click();
  await expect(card.getByRole("status")).toContainText("קניתם");
  await page.goto(home);
  await expect(returns).toContainText("01/02/2024");
  await takeBack();
});

// Whatever the question's answer is meanwhile, the data is exact from the transactions' first day.
test("\"exact data only\" starts Home's chart and Returns' period at the transactions", async ({
  page,
}) => {
  await ownUser(page);
  await oldStatements(page);
  const exact = { name: he.home.ranges.exact };
  const starts = (url: string, from: string) =>
    page.waitForResponse((r) => {
      const asked = new URL(r.url());
      return asked.pathname === url && asked.searchParams.get("start") === from && r.ok();
    });

  await page.goto(`${origin(PORTS.seeded)}/#/`);
  const chart = page.getByRole("region", { name: he.home.overTime });
  const button = chart.getByRole("button", exact);
  await expect(button).toHaveAttribute("aria-pressed", "false");
  const series = starts("/api/analytics/value-series", "2024-04-01");
  await button.click();
  const { estimated_history, points } = (await (await series).json()) as {
    estimated_history: unknown[];
    points: { day: string }[];
  };
  expect(estimated_history).toEqual([]);
  expect((points[0]?.day ?? "") >= "2024-04-01").toBe(true);
  await expect(button).toHaveAttribute("aria-pressed", "true");
  await expect(page).toHaveURL(/range=exact/);

  await page.goto(`${origin(PORTS.seeded)}/#/returns`);
  const period = page.getByRole("group", { name: he.returns.period });
  const table = page.getByRole("region", { name: "לפי חשבון ושנה" });
  const mark = table.getByText(he.analytics.estimatedHistory.mark, { exact: true });
  await expect(mark.first()).toBeVisible();
  await period.getByRole("button", exact).click();
  await expect(page).toHaveURL(/period=exact/);
  await expect(table.getByRole("columnheader", { name: "מאז 01/04/2024" })).toBeVisible();
  // The choice is in the URL: a reload keeps it.
  await page.reload();
  await expect(period.getByRole("button", exact)).toHaveAttribute("aria-pressed", "true");
  await expect(table.getByRole("columnheader", { name: "מאז 01/04/2024" })).toBeVisible();
});

// The fund's number is invented, so no list has it. Last, as an answer stays: it can only be
// changed for another, and its security is in this portfolio alone.
test("what a security is: answer, reload, change the answer", async ({ page }, info) => {
  test.skip(info.project.name !== "he-light", "edits shared data once per run");
  const s = he.data.whatKind;
  const kinds = he.security.kinds;
  const portfolio = { "X-Tik-Portfolio": String(await oldStatements(page)) };
  const url = `${origin(PORTS.seeded)}/api/health/kinds`;
  type Kinds = { security_id: number; answer: string | null }[];
  const stored = async () =>
    (await (await page.request.get(url, { headers: portfolio })).json()) as Kinds;
  const [before] = await stored();

  await page.goto(`${origin(PORTS.seeded)}/#/data`);
  const card = page.getByRole("article", { name: s.kind });
  const earlier = page.getByRole("button", { name: /\(\d+\)$/ });
  const row = page
    .getByRole("list", { name: he.data.answered.title })
    .getByRole("listitem")
    .filter({ hasText: "קרן מתפצלת סינתטית" });
  if (before?.answer === null) {
    // (a retry finds the failed attempt's answer instead)
    await expect(card).toContainText("קרן מתפצלת סינתטית");
    await card.getByRole("button", { name: kinds.bond, exact: true }).click();
    await expect(card.getByRole("status")).toContainText(kinds.bond);
    await page.reload();
  }
  await earlier.click();
  await expect(card).toBeHidden();
  await row.getByRole("button").click();
  await card.getByRole("button", { name: kinds.mutual_fund, exact: true }).click();
  await expect(card.getByRole("status")).toContainText(kinds.mutual_fund);
  expect((await stored()).map((k) => k.answer)).toEqual(["mutual_fund"]);
});
