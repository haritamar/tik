import { readFileSync } from "node:fs";

import type { Page, TestInfo } from "@playwright/test";

import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { CSRF } from "./api";
import { expect, test } from "./base";
import { portfolioName } from "./portfolio";
import { ownUser } from "./user";

// The Data page through the real backend, on a server with its own fresh data directory:
// synthetic reports are uploaded, their steps and questions answered, and the files saved.
// Each file is imported in one project (Hebrew for one, English for the other), into a portfolio
// of its own per attempt.

// The second server in playwright.config.ts (IMPORT_PORT).
const BASE = origin(PORTS.import);
const SYNTHETIC = "../backend/tests/synthetic";

test.use({ baseURL: BASE });

async function openData(page: Page, info: TestInfo, language: "he" | "en", label = "data") {
  const created = await page.request.post("/api/portfolios", {
    headers: CSRF,
    data: { name: portfolioName(label, info), locale: language },
  });
  expect(created.ok()).toBe(true);
  const portfolio = (await created.json()) as { id: number };
  await ownUser(page, language);
  await page.addInitScript(
    ([id, lang]) => {
      localStorage.setItem("tik-portfolio", id);
      localStorage.setItem("tik-language", lang);
    },
    [String(portfolio.id), language] as const,
  );
  await page.goto("/#/data");
}

async function noSidewaysScroll(page: Page) {
  const width = page.viewportSize()?.width ?? 0;
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
    width,
  );
}

test("an Excellence file: answer its unknown action, then save it", async ({ page }, info) => {
  test.skip(info.project.name !== "he-light", "imported once per run");
  const s = he.data;
  await openData(page, info, "he");
  await expect(page.getByRole("heading", { name: s.add.title })).toBeVisible();
  await expect(page.getByText(s.questions.none)).toBeVisible();

  await page.getByLabel(s.add.pick).setInputFiles(`${SYNTHETIC}/excellence_transactions.xlsx`);
  const card = page.getByRole("article", { name: "excellence_transactions.xlsx" });
  await expect(card.getByText(s.import.held)).toBeVisible();
  // The account came from the file's number, and the period from its header.
  await expect(card.getByText("01/04/2025–30/06/2025")).toBeVisible();
  await expect(card.getByRole("button", { name: s.import.confirm })).toBeDisabled();

  // The unknown action is a question card.
  const question = page.getByRole("article", { name: s.action.kind });
  await question.getByLabel(s.action.typeLabel).selectOption("SELL");
  await question.getByRole("button", { name: s.questions.save }).click();
  await expect(question.getByRole("status")).toContainText(s.action.done);

  await expect(card.getByText(s.import.held)).toBeHidden();
  await card.getByRole("button", { name: s.import.confirm }).click();
  await expect(card).toBeHidden();
  await expect(
    page.getByRole("status").filter({ hasText: "excellence_transactions.xlsx" }),
  ).toBeVisible();

  // The account it made is covered to the file's end.
  const freshness = page.getByRole("region", { name: s.freshness.title });
  await expect(freshness.getByText("30/06/2025")).toBeVisible();
  await noSidewaysScroll(page);
});

test("a Spark file: create its account, confirm the period, answer, save", async ({
  page,
}, info) => {
  test.skip(info.project.name !== "en-light", "imported once per run");
  const s = en.data;
  await openData(page, info, "en");

  await page.getByLabel(s.add.pick).setInputFiles(`${SYNTHETIC}/spark_transactions.xlsx`);
  const card = page.getByRole("article", { name: "spark_transactions.xlsx" });
  await expect(card).toBeVisible();

  // The period is confirmed while the account is still being created, on every run: that request
  // is held until then. Both are kept (#22).
  let release = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/api/imports/*", async (route) => {
    if (route.request().postData()?.includes("new_account")) await held;
    await route.continue();
  });

  // A Spark file doesn't say its account's kind.
  await card.getByLabel(s.import.accountKind).selectOption("hishtalmut");
  await card.getByRole("button", { name: s.import.createAccount }).click();

  // Its period is suggested from its first row to its last.
  await expect(card.getByText(s.import.periodSuggested_rows)).toBeVisible();
  // One set too short is asked again, from dates that include every row: confirm those.
  await card.getByLabel(s.import.to).fill("2025-02-28");
  await card.getByRole("button", { name: s.import.confirmPeriod }).click();
  release();
  await expect(card.getByText(s.import.periodWiden)).toBeVisible();
  await expect(card.getByLabel(s.import.to)).toHaveValue("2025-04-01");
  await card.getByRole("button", { name: s.import.confirmPeriod }).click();
  await expect(card.getByText("02/01/2025–01/04/2025")).toBeVisible();

  const question = page.getByRole("article", { name: s.action.kind });
  await question.getByLabel(s.action.typeLabel).selectOption("FEE_OTHER");
  await question.getByRole("button", { name: s.questions.save }).click();
  await expect(question.getByRole("status")).toContainText(s.action.done);

  await card.getByRole("button", { name: s.import.confirm }).click();
  await expect(card).toBeHidden();
  const freshness = page.getByRole("region", { name: s.freshness.title });
  await expect(freshness.getByText(s.kinds.hishtalmut, { exact: false })).toBeVisible();
  await noSidewaysScroll(page);
});

test("Home says a report waits for approval, and links to it", async ({ page }, info) => {
  // Staged only, never saved, so each project can upload the same file.
  const language = info.project.name.startsWith("he") ? "he" : "en";
  const { data, home } = language === "he" ? he : en;
  await openData(page, info, language, "waiting");
  const notice = page.getByText(home.staged.waiting_one);
  await page.goto("/#/");
  await expect(page.getByText(home.empty)).toBeVisible();
  await expect(notice).toBeHidden();

  await page.goto("/#/data");
  await page.getByLabel(data.add.pick).setInputFiles(`${SYNTHETIC}/spark_transactions.xlsx`);
  await expect(page.getByRole("article", { name: "spark_transactions.xlsx" })).toBeVisible();
  await page.goto("/#/");
  await expect(notice).toBeVisible();
  await noSidewaysScroll(page);
  await page.getByRole("link", { name: home.staged.open }).click();
  const files = page.getByRole("group", { name: data.add.previewTitle });
  await expect(files).toBeFocused();
  await expect(files).toBeInViewport();
});

test("several files: the ready ones are approved together, one that asks stays", async ({
  page,
}, info) => {
  test.skip(info.project.name !== "he-light", "imported once per run");
  const s = he.data;
  await openData(page, info, "he", "approve");
  const names = [
    "spark_transactions.xlsx",
    "otsar_holdings.xlsx",
    "otsar_transactions.xls",
    "kraken_ledgers.zip",
  ];
  await page.getByLabel(s.add.pick).setInputFiles(names.map((n) => `${SYNTHETIC}/${n}`));
  // Four files: a line each, and one opens to show what it changes.
  const holdings = page.getByRole("article", { name: "otsar_holdings.xlsx" });
  await holdings.getByRole("button", { name: "otsar_holdings.xlsx" }).click();
  await expect(holdings.getByRole("button", { name: s.import.confirm })).toBeVisible();
  await noSidewaysScroll(page);

  // One request approves them all; the server saves them whether or not the page stays open, so
  // a reload right after it loses nothing and the page picks the run up again.
  const approved = page.waitForResponse(
    (r) => r.request().method() === "POST" && new URL(r.url()).pathname === "/api/imports/approve",
  );
  await page
    .getByRole("button", { name: s.add.approveReady_other.replace("{{count}}", "3") })
    .click();
  expect((await approved).status()).toBe(201);
  await page.reload();
  await expect(page.getByText(s.add.approved_other.replace("{{count}}", "3"))).toBeVisible({
    timeout: 30_000,
  });
  await expect(holdings).toBeHidden();
  await expect(page.getByRole("article", { name: "spark_transactions.xlsx" })).toBeVisible();
  await noSidewaysScroll(page);
});

test("a mortgage statement: say which property, then dismiss the missing notices", async ({
  page,
}, info) => {
  const language = info.project.name.startsWith("he") ? "he" : "en";
  const s = (language === "he" ? he : en).data;
  await openData(page, info, language, "mortgage");
  const portfolio = await page.evaluate(() => localStorage.getItem("tik-portfolio") ?? "");
  for (const name of ["Example Street 1", "Example Street 2"]) {
    const added = await page.request.post("/api/properties", {
      headers: { ...CSRF, "X-Tik-Portfolio": portfolio },
      data: {
        name,
        country: "IL",
        occupancy: "lived_in",
        first_value: { date: "2023-01-01", amount: "1000000", kind: "purchase" },
      },
    });
    expect(added.ok()).toBe(true);
  }
  await page.reload();

  const file = "otsar_mortgage_2024.pdf";
  await page.getByLabel(s.add.pick).setInputFiles(`${SYNTHETIC}/${file}`);
  const card = page.getByRole("article", { name: file });
  // The statement names no property, and can't make one: pick from those there are.
  const property = card.getByLabel(s.import.whichProperty);
  await expect(property.getByRole("option")).toHaveCount(3); // "choose", and the two
  await expect(card.getByRole("button", { name: s.import.useProperty })).toBeDisabled();
  await property.selectOption({ label: "Example Street 2" });
  await noSidewaysScroll(page);
  await card.getByRole("button", { name: s.import.useProperty }).click();
  await expect(property).toBeHidden();
  await card.getByRole("button", { name: s.import.confirm }).click();
  await expect(card).toBeHidden();

  // The year's months have no notice yet: they are asked for, until dismissed.
  const section = page.getByRole("region", { name: s.mortgage.sectionTitle });
  const missing = section.getByRole("article", { name: "Example Street 2" });
  await expect(missing).toContainText("2024");
  await expect(section.getByRole("article")).toHaveCount(1);
  await noSidewaysScroll(page);
  await missing
    .getByRole("button", { name: s.mortgage.dismissFor.replace("{{name}}", "Example Street 2") })
    .click();
  await expect(section).toBeHidden();
  // Not only until the next load.
  const reloaded = page.waitForResponse(
    (r) => new URL(r.url()).pathname === "/api/properties" && r.request().method() === "GET",
  );
  await page.reload();
  await reloaded;
  await expect(page.getByRole("heading", { name: s.freshness.title })).toBeVisible();
  await expect(section).toBeHidden();
});

test.describe("answers", () => {
  // Its own server (ANSWERS_PORT in playwright.config.ts): the Transactions test imports the
  // same Otsar file, and an account number belongs to one portfolio.
  test.use({ baseURL: origin(PORTS.answers) });

  test("an Otsar transfer out: say what happened, then change the answer", async ({
    page,
  }, info) => {
    test.skip(info.project.name !== "en-dark", "imported once per run");
    const s = en.data;
    await openData(page, info, "en");

    await page.getByLabel(s.add.pick).setInputFiles(`${SYNTHETIC}/otsar_transactions.xls`);
    const file = page.getByRole("article", { name: "otsar_transactions.xls" });
    await file.getByRole("button", { name: s.import.confirm }).click();
    await expect(file).toBeHidden();

    // Units left Otsar and no account in tik shows them arriving.
    const card = page.getByRole("article", { name: s.transfer.kind });
    await card.getByRole("button", { name: s.outcome.elsewhere }).click();
    await expect(card.getByRole("status")).toContainText("Recorded: they moved to an account");
    await card.getByRole("button", { name: s.questions.changeAnswer }).click();
    await card.getByRole("button", { name: s.outcome.sold }).click();
    await expect(card.getByRole("status")).toContainText("Recorded: the units were sold");

    // After a reload the answer is listed among the earlier ones, and can be changed there.
    await page.reload();
    await page.getByRole("button", { name: "Your earlier answers (1)" }).click();
    const earlier = page.getByRole("list", { name: s.answered.title });
    await expect(earlier).toContainText("sold, the money left the portfolio");
    await earlier.getByRole("button", { name: s.questions.changeAnswer }).click();
    await expect(page.getByRole("article", { name: s.transfer.kind })).toBeVisible();
    await expect(earlier).toBeHidden();
    await noSidewaysScroll(page);
  });
});

test("a bond's price file: say it is another bond's, save it, take it back", async ({
  page,
}, info) => {
  test.skip(info.project.name !== "en-light", "imported once per run");
  const s = en.data;
  await openData(page, info, "en", "bond prices");
  // Two bonds TASE lists, so tik knows them as bonds; the first has the name in the file's title.
  const rows = [
    "tik manual history,1",
    "institution,otsar",
    "covers,01/03/2024,31/03/2024",
    "",
    "date,action,security,name,quantity,price,currency,amount,fee,tax,note",
    "03/03/2024,buy,1097708,אגח לדוגמה 0330,100,1.01,ILS,,,,",
    "03/03/2024,buy,1105535,Second bond,100,1.01,ILS,,,,",
  ];
  await page.getByLabel(s.add.pick).setInputFiles({
    name: "bonds.csv",
    mimeType: "text/csv",
    buffer: Buffer.from(rows.join("\n")),
  });
  const report = page.getByRole("article", { name: "bonds.csv" });
  await report.getByRole("button", { name: s.import.confirm }).click();
  await expect(report).toBeHidden();

  await page.getByLabel(s.add.pick).setInputFiles(`${SYNTHETIC}/tase_bond_prices.csv`);
  await page.getByRole("button", { name: s.prices.tase.another }).click();
  const question = page.getByRole("article", { name: s.prices.tase.which });
  const bond = question.getByLabel(s.prices.tase.whichLabel);
  await expect(bond).toHaveValue("");
  const second = question.getByRole("option", { name: /1105535/ });
  await bond.selectOption((await second.getAttribute("value")) ?? "");
  await noSidewaysScroll(page);
  await question.getByRole("button", { name: s.prices.tase.whichNext }).click();
  await page.getByRole("button", { name: "Save 10 new days" }).click();

  const saved = page.getByRole("region", { name: s.prices.savedFiles.title });
  await expect(saved.getByText(/\(1105535\)/)).toBeVisible();
  await saved.getByRole("button", { name: /^Take back the price file/ }).click();
  await expect(saved.getByText("אגח לדוגמה 0330")).toBeVisible();
  await noSidewaysScroll(page);
  await saved.getByRole("button", { name: s.prices.savedFiles.yes }).click();
  await expect(saved.getByRole("status")).toContainText(s.prices.savedFiles.done);
  await expect(saved.getByText(/\(1105535\)/)).toBeHidden();
});

test.describe("pension track files", () => {
  // Track files are shared by every portfolio on a server and can't be removed, so a second
  // attempt would start without the card's steps: a retry could never pass.
  test.describe.configure({ retries: 0 });

  test("the card goes from three steps, through the files and the question, to none", async ({
    page,
  }, info) => {
    test.skip(info.project.name !== "en-light", "imported once per run");
    const s = en.data;
    const steps = s.trackFiles.step;
    await openData(page, info, "en", "tracks");

    await page.getByLabel(s.add.pick).setInputFiles(`${SYNTHETIC}/phoenix_yearly.pdf`);
    const report = page.getByRole("article", { name: "phoenix_yearly.pdf" });
    await report.getByRole("button", { name: s.import.confirm }).click();
    await expect(report).toBeHidden();

    const card = page.getByRole("article", { name: s.trackFiles.sectionTitle });
    const question = page.getByRole("article", { name: s.track.kind });
    const toQuestion = card.getByRole("link", { name: s.freshness.toQuestion });
    const step = (title: string) => card.getByText(title, { exact: true });
    await expect(step(steps.tracks_csv.title)).toBeVisible();
    await expect(step(steps.answer.title)).toBeVisible();
    await expect(step(steps.mix.title)).toBeVisible();
    await expect(toQuestion).toHaveCount(0); // nothing to answer before the list of tracks
    await expect(question).toHaveCount(0);
    await noSidewaysScroll(page);

    const addTrackFile = async (name: string, title: string, buffer: Buffer) => {
      await page.getByLabel(s.add.pick).setInputFiles({ name, mimeType: "", buffer });
      const preview = page.getByRole("article", { name: title });
      await preview.getByRole("button", { name: /^Save / }).click();
      await expect(page.getByRole("status").filter({ hasText: `Saved: ${title}` })).toBeVisible();
    };

    // The synthetic list's company is invented: name the account's, so its tracks are candidates.
    const invented = "חברה מנהלת א";
    const csv = new TextDecoder("windows-1255").decode(
      readFileSync(`${SYNTHETIC}/pensia_tracks_2024.csv`),
    );
    expect(csv).toContain(invented);
    await addTrackFile(
      "pensia_tracks_2024.csv",
      s.tracks.title.csv_pensia,
      Buffer.from(csv.replaceAll(invented, "הפניקס")),
    );
    await expect(step(steps.tracks_csv.title)).toHaveCount(0);
    await expect(step(steps.answer.title)).toBeVisible();
    await expect(step(steps.mix.title)).toBeVisible();

    // The link leads to the real question card.
    await toQuestion.click();
    await expect(question).toBeFocused();
    await expect(question).toBeInViewport();
    // The report names this track, so it is the one suggested.
    await question.getByRole("button", { name: /^Yes, .*מסלול כללי לדוגמה/ }).click();
    await expect(question.getByRole("status")).toContainText("Recorded:");
    await expect(step(steps.answer.title)).toHaveCount(0);
    await expect(step(steps.mix.title)).toBeVisible();

    await addTrackFile(
      "pensia_asset_mix.xml",
      s.tracks.title.mix_pensia,
      readFileSync(`${SYNTHETIC}/pensia_asset_mix.xml`),
    );
    await expect(card).toHaveCount(0);
    // Not only until the next load.
    const reloaded = page.waitForResponse((r) => r.url().includes("/api/health/track-files"));
    await page.reload();
    expect(await (await reloaded).json()).toEqual([]);
    await expect(card).toHaveCount(0);
    await noSidewaysScroll(page);
  });
});

test.describe("a viewer, in dark mode", () => {
  // Read-only and routed: the main server, with the API answered here.
  test.use({ baseURL: origin(PORTS.e2e) });

  test("sees the questions read-only and no way to add files", async ({ page }, info) => {
    test.skip(info.project.use.colorScheme !== "dark", "the dark projects");
    const language = info.project.use.locale === "en-US" ? "en" : "he";
    const s = language === "en" ? en.data : he.data;
    const routes: Record<string, unknown> = {
      "/api/portfolios": [{ id: 1, name: "Second portfolio", locale: language, role: "view" }],
      "/api/accounts": [
        {
          id: 7,
          institution: "otsar",
          external_account_no: null,
          display_name: "Bank",
          account_kind: "bank_securities",
          is_ira: false,
          cash_model: "outside",
          base_currency: "ILS",
          group: "investments",
          group_is_default: true,
        },
      ],
      "/api/health/accounts": [
        {
          account_id: 7,
          label: "",
          status: "ok",
          segments: [{ start: "2025-01-01", end: "2026-09-30" }],
          start: "2025-01-01",
          anchor: "2026-09-30",
          missing: [],
          notes: [],
          messages: [],
          data_as_of: "2026-09-30",
          cadence: "monthly",
          cadence_is_default: true,
          due_through: "2026-10-31",
          due_by: "2026-11-10",
          stale: true,
          held_imports: 0,
        },
      ],
      "/api/health/open-counts": { questions: 1, held_files: 0, stale: 1 },
      "/api/health/quiet": [
        { account_id: 7, start: "2026-10-01", end: "2026-10-31", last_trade: null, question: "" },
      ],
      "/api/health/transfers": { pairs: [], arrivals: [], unmatched: [], answered: [] },
      "/api/health/splits": { questions: [], answered: [] },
      "/api/health/quiet/confirmed": [],
      "/api/securities": [],
      "/api/imports/pending": {
        imports: [],
        counts: { queued: 0, processing: 0, ready: 0, needs_answer: 0, updating: 0, failed: 0 },
      },
    };
    await page.route("**/api/**", (route) => {
      const path = new URL(route.request().url()).pathname;
      return path in routes ? route.fulfill({ json: routes[path] }) : route.fallback();
    });
    await ownUser(page, language);
    await page.goto("/#/data");

    await expect(page.locator("html")).toHaveAttribute("data-mantine-color-scheme", "dark");
    const card = page.getByRole("article", { name: s.quiet.kind });
    await expect(card.getByText(s.questions.managerCanAnswer)).toBeVisible();
    await expect(card.getByRole("button")).toHaveCount(0);
    await expect(page.getByText(s.viewerNote)).toBeVisible();
    await expect(page.getByRole("button", { name: s.add.pick })).toHaveCount(0);
    // The cards take the dark theme's colours, not white.
    const background = await card.evaluate((el) => getComputedStyle(el).backgroundColor);
    expect(background).not.toBe("rgb(255, 255, 255)");
    const region = page.getByRole("region", { name: s.freshness.title });
    await expect(region.getByText("30/09/2026")).toBeVisible();
    await noSidewaysScroll(page);
  });
});

test.describe("a price file an assistant sent", () => {
  // Routed: the seed has no assistant that sends one.
  test.use({ baseURL: origin(PORTS.e2e), viewport: { width: 390, height: 844 } });

  test("is opened as an upload's card, and discarded", async ({ page }, info) => {
    const language = info.project.name.startsWith("en") ? "en" : "he";
    const s = (language === "en" ? en : he).data;
    const name = "prices-with-a-rather-long-name-of-its-own-2024.csv";
    let waits = true;
    await page.route("**/api/portfolios", (route) =>
      route.fulfill({
        json: [{ id: 1, name: "Invented", locale: language, role: "manage", is_demo: false }],
      }),
    );
    await page.route(/\/api\/imports\/sent(\/|$)/, (route) => {
      const request = route.request();
      if (request.method() === "DELETE") {
        waits = false;
        return route.fulfill({ status: 204 });
      }
      if (new URL(request.url()).pathname.endsWith("/sent"))
        return route.fulfill({
          json: waits
            ? [
                {
                  ...{ id: 3, kind: "prices", file_name: name, assistant: "Helper" },
                  sent_at: "2026-11-15T10:00:00Z",
                },
              ]
            : [],
        });
      return route.fulfill({
        json: {
          ...{ file_name: name, kind: "prices", staged: null, error: null },
          prices: {
            ...{ key: "k", source: "maya_file", title: null, security_id: 9999 },
            ...{ name: "Invented fund", tase_number: "5100001", rows: 10, new_days: 10 },
            ...{ first: "2024-03-01", last: "2024-03-14", already_stored: 0, agreeing_days: 0 },
            ...{ mismatches: 0, first_mismatch: null, estimated_replaced: null },
            ...{ estimated_left: null, warnings: [], possible_securities: [] },
          },
        },
      });
    });
    await ownUser(page, language);
    await page.goto("/#/data");
    const line = page.getByRole("article", { name });
    await expect(line.getByText(s.sent.by.replace("{{assistant}}", "Helper"))).toBeVisible();
    await noSidewaysScroll(page);
    await info.attach("line", { body: await line.screenshot(), contentType: "image/png" });
    await line.getByRole("button", { name: s.sent.open }).click();
    const card = page.getByRole("article", { name: /Invented fund/ });
    await expect(card).toBeVisible();
    await noSidewaysScroll(page);
    await card.getByRole("button", { name: s.prices.discard }).click();
    await expect(card).toHaveCount(0);
    await expect(line).toHaveCount(0);
  });
});

test.describe("an emptied account", () => {
  // Routed, like the viewer test: no synthetic report ends at zero, so the API is answered here.
  test.use({ baseURL: origin(PORTS.e2e) });

  test("asks if it is closed, records yes for that data, and shows it closed", async ({
    page,
  }, info) => {
    test.skip(info.project.name !== "en-light", "answered once per run");
    const s = en.data;
    let closed = false;
    const account = {
      id: 7,
      institution: "otsar",
      external_account_no: null,
      display_name: "Bank",
      account_kind: "bank_securities",
      is_ira: false,
      cash_model: "outside",
      base_currency: "ILS",
      group: "investments",
      group_is_default: true,
    };
    const health = () => ({
      account_id: 7,
      label: "",
      status: "ok",
      segments: [{ start: "2025-01-01", end: "2026-09-30" }],
      start: "2025-01-01",
      anchor: "2026-09-30",
      missing: [],
      notes: [],
      messages: [],
      data_as_of: "2026-09-30",
      cadence: "monthly",
      cadence_is_default: true,
      due_through: closed ? null : "2026-10-31",
      due_by: closed ? null : "2026-11-10",
      stale: !closed,
      closed,
      held_imports: 0,
    });
    const ask = () => ({
      account_id: 7,
      data_as_of: "2026-09-30",
      answer: closed ? "closed" : null,
      open: !closed,
    });
    let body: unknown = null;
    await page.route("**/api/**", (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (path === "/api/health/closed/7" && request.method() === "PUT") {
        body = request.postDataJSON();
        closed = true;
        return route.fulfill({ status: 204 });
      }
      const routes: Record<string, unknown> = {
        "/api/portfolios": [{ id: 1, name: "Mine", locale: "en", role: "manage" }],
        "/api/accounts": [account],
        "/api/health/accounts": [health()],
        "/api/health/closed": [ask()],
        "/api/health/open-counts": { questions: closed ? 0 : 1, held_files: 0, stale: 0 },
        "/api/health/quiet": [],
        "/api/health/transfers": { pairs: [], arrivals: [], unmatched: [], answered: [] },
        "/api/health/quiet/confirmed": [],
        "/api/health/tracks": [],
        "/api/health/splits": { questions: [], answered: [] },
        "/api/securities": [],
        "/api/imports/pending": {
          imports: [],
          counts: { queued: 0, processing: 0, ready: 0, needs_answer: 0, updating: 0, failed: 0 },
        },
      };
      return path in routes && request.method() === "GET"
        ? route.fulfill({ json: routes[path] })
        : route.fallback();
    });
    await ownUser(page, "en");
    await page.goto("/#/data");

    const card = page.getByRole("article", { name: s.closed.kind });
    await expect(card).toContainText("ended at zero on 30/09/2026");
    await card.getByRole("button", { name: s.closed.yes }).click();
    await expect(card.getByRole("status")).toContainText("is closed");
    expect(body).toEqual({ closed: true, data_as_of: "2026-09-30" });
    const region = page.getByRole("region", { name: s.freshness.title });
    await expect(region.getByText("Closed: its data ends on 30/09/2026")).toBeVisible();
    await expect(region.getByRole("button", { name: s.freshness.whatToExport })).toHaveCount(0);
    await noSidewaysScroll(page);
  });
});
