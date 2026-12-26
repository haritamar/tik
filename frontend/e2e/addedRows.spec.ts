import type { Page } from "@playwright/test";

import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { expect, test } from "./base";
import { ownUser } from "./user";

// Rows an assistant prepared, through the real backend and on a phone: e2e/seed.py gives each
// language a portfolio with an account, a buy saved by hand, a batch that is saved already, and a
// batch that waits (a row like the saved buy, a row that couldn't be read, a plain row, and a
// total that doesn't agree). The person answers the questions, saves, then removes what was saved.
// It changes the seeded server's data, in a portfolio of its own per language.
test.use({ baseURL: origin(PORTS.seeded), viewport: { width: 390, height: 844 } });

const SOURCE = "Insurance bill, email of 03/05 with a rather long description of its own";
const PORTFOLIOS = { he: "Assistant rows he", en: "Assistant rows en" } as const;

/** The account and the security of the seed's own file. */
const FILE_OF = {
  he: { number: "91001", security: "3333331" },
  en: { number: "91002", security: "3333332" },
} as const;

async function noSidewaysScroll(page: Page) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
}

test("answer the questions about rows an assistant prepared, save them, then remove them", async ({
  page,
}, info) => {
  test.skip(!info.project.name.endsWith("-light"), "changes the seeded data once per language");
  const language = info.project.name.startsWith("en") ? "en" : "he";
  const s = (language === "en" ? en : he).data;
  const a = s.added;

  const found = await page.request.get("/api/portfolios");
  const portfolios = (await found.json()) as { id: number; name: string }[];
  const id = portfolios.find((p) => p.name === PORTFOLIOS[language])?.id;
  if (id === undefined) throw new Error("the seed has no such portfolio");
  await ownUser(page, language);
  await page.addInitScript(
    ([portfolio, lang]) => {
      localStorage.setItem("tik-portfolio", portfolio);
      localStorage.setItem("tik-language", lang);
    },
    [String(id), language] as const,
  );
  // By the link an assistant gives, which goes to the batch's card on a page still loading.
  const waiting = await page.request.get("/api/imports/pending", {
    headers: { "X-Tik-Portfolio": String(id) },
  });
  const { imports } = (await waiting.json()) as {
    imports: { id: number; preview: { added: { source: string } | null } | null }[];
  };
  const batch = imports.find((i) => i.preview?.added?.source === SOURCE);
  if (batch === undefined) throw new Error("the seed has no such batch");
  // Questions above the card that come late, and push it down.
  await page.route(
    "**/api/health/same-funds",
    async (route) => {
      await new Promise((done) => setTimeout(done, 1000));
      await route.fulfill({
        json: Array.from({ length: 6 }, (_, i) => ({
          survivor_id: 9000 + i,
          duplicate_id: 9100 + i,
          shared: false,
          note: { code: "invented", params: {}, text: `Invented question ${String(i)}` },
        })),
      });
    },
    { times: 1 },
  );
  await page.goto(`/#/data?portfolio=${String(id)}&file=${String(batch.id)}`);
  await expect(page.getByRole("article", { name: SOURCE })).toBeFocused();
  await expect(page.getByText("Invented question 5")).toBeAttached();
  const top = async () =>
    (await page.getByRole("article", { name: SOURCE }).boundingBox())?.y ?? -1;
  await expect.poll(top).toBeGreaterThanOrEqual(0);
  await page.waitForTimeout(1000); // it stays there
  expect(await top()).toBeGreaterThanOrEqual(0);
  expect(await top()).toBeLessThan(200);
  expect(new URL(page.url()).hash).toBe("#/data");

  // The saved batch is listed already, with what it is.
  const saved = page.getByRole("region", { name: a.saved.title });
  await expect(saved.getByText("Water bill, scanned")).toBeVisible();

  const card = page.getByRole("article", { name: SOURCE });
  await expect(card.getByText(SOURCE)).toBeVisible();
  const rows = card.getByRole("list", { name: a.rowsTitle });
  await expect(rows.getByRole("listitem")).toHaveCount(3);
  const row = (n: number) =>
    rows.getByRole("listitem", { name: a.row.replace("{{number}}", String(n)) });
  // What the assistant said, the words each row came from, and what couldn't be read.
  await expect(
    card.getByText(a.saw_other.replace("{{count}}", "3").replace("{{sent}}", "3")),
  ).toBeVisible();
  await expect(row(1).getByText("Bought 10 at 15.00 on 12/02")).toBeVisible();
  await expect(row(2).getByText(a.notReadMark)).toBeVisible();
  await expect(card.getByRole("cell", { name: a.totalsDiffer })).toBeVisible();
  await expect(card.getByText(a.correctLine)).toBeVisible();
  // Nothing asks for a period or an account, and saving waits for the answers.
  await expect(card.getByLabel(s.import.from)).toHaveCount(0);
  const save = card.getByRole("button", { name: s.import.confirm });
  await expect(save).toBeDisabled();
  // Beside it: how many things stop it, and a link that moves to where they are said.
  const needed = card.getByRole("group", { name: s.import.needed.label });
  await needed.getByRole("link", { name: s.import.needed.toFirst }).click();
  await expect(card.locator('[id$="-conflict-0"]')).toBeFocused();
  await noSidewaysScroll(page);

  // The row like the saved buy: the same one, so it is left out.
  await row(1).getByRole("button", { name: a.yesSame }).click();
  await expect(row(1).getByText(a.rowLeftOut, { exact: true })).toBeVisible();
  // The row that couldn't be read is left out.
  await row(2)
    .getByRole("button", { name: a.leaveOutLabel.replace("{{number}}", "2") })
    .click();
  await expect(row(2).getByText(a.rowLeftOut, { exact: true })).toBeVisible();
  await expect(save).toBeDisabled();
  // Only the total is left: the link moves to it.
  await needed.getByRole("link", { name: s.import.needed.to, exact: true }).click();
  await expect(card.getByRole("group", { name: a.totalsTitle })).toBeFocused();
  // The total doesn't agree with the rows: confirm it.
  await card.getByRole("button", { name: a.confirmTotals }).click();
  await expect(card.getByText(a.totalsConfirmed)).toBeVisible();
  await noSidewaysScroll(page);

  await expect(save).toBeEnabled();
  await expect(needed).toHaveCount(0);
  await save.click();
  await expect(card).toBeHidden();
  await expect(page.getByText(s.add.savedRows.replace("{{account}}", "Savings"))).toBeVisible();

  // It is in the saved list now: remove its rows, after seeing what that does.
  const item = saved.getByRole("listitem").filter({ hasText: SOURCE });
  await expect(item).toBeVisible();
  await noSidewaysScroll(page);
  await item.getByRole("button", { name: a.saved.remove }).click();
  await expect(
    saved.getByText(
      a.saved.confirm_one.replace("{{first}}", "05/03/2025").replace("{{last}}", "05/03/2025"),
    ),
  ).toBeVisible();
  await noSidewaysScroll(page);
  await saved.getByRole("button", { name: a.saved.yes_one }).click();
  await expect(saved.getByText(a.saved.removed)).toBeVisible();
  await expect(saved.getByRole("listitem").filter({ hasText: SOURCE })).toHaveCount(0);
  await expect(saved.getByText("Water bill, scanned")).toBeVisible();
  await noSidewaysScroll(page);

  // A file of the person's own that lists what the water bill's batch added, a day later: it asks
  // whether the two are the same one, and that row is then left out.
  const file = page.getByRole("article", { name: "more.csv" });
  await page.getByLabel(s.add.pick).setInputFiles({
    name: "more.csv",
    mimeType: "text/csv",
    buffer: Buffer.from(
      [
        "tik manual history,1",
        "institution,otsar",
        `account number,${FILE_OF[language].number}`,
        "covers,01/01/2025,31/03/2025",
        "",
        "date,action,security,name,quantity,price,currency,amount,fee,tax,note",
        `10/02/2025,buy,${FILE_OF[language].security},Invented ETF,10,15,ILS,,,,`,
        `21/02/2025,buy,${FILE_OF[language].security},Invented ETF,2,17,ILS,,,,`,
      ].join("\n"),
    ),
  });
  const asked = file.getByRole("list", { name: a.rowsTitle }).getByRole("listitem");
  await expect(asked).toHaveCount(1);
  await expect(asked.getByText("Water bill, scanned")).toBeVisible();
  const saveFile = file.getByRole("button", { name: s.import.confirm });
  await expect(saveFile).toBeDisabled();
  await noSidewaysScroll(page);
  await asked.getByRole("button", { name: a.yesSame }).click();
  await expect(asked.getByText(a.rowLeftOut, { exact: true })).toBeVisible();
  await expect(asked.getByRole("button", { name: a.changeAnswer })).toBeVisible();
  await noSidewaysScroll(page);
  await saveFile.click();
  await expect(file).toBeHidden();
});
