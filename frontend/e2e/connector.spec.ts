import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { CSRF } from "./api";
import { expect, test } from "./base";
import { portfolioName } from "./portfolio";

// Assistants connect to a hosted tik only, and this one is local: the user and the connector's
// answers are stubbed (the backend's own tests cover them). Long values, on a phone, in each
// language: everything is readable and nothing scrolls sideways.
test.use({ baseURL: origin(PORTS.import), viewport: { width: 390, height: 844 } });

test("the consent page, and Settings' connections, on a phone", async ({ page }, info) => {
  const language = info.project.name.startsWith("en") ? "en" : "he";
  const s = language === "en" ? en : he;
  const created = await page.request.post("/api/portfolios", {
    headers: CSRF,
    data: { name: portfolioName("connector", info), locale: language },
  });
  const portfolio = (await created.json()) as { id: number };
  const name = "An assistant with a rather long name of its own";
  const host = "connect.a-rather-long-host-name-of-an-assistant.example.com";
  await page.route("**/api/me", (route) =>
    route.fulfill({
      json: {
        id: 2,
        email: "noa@example.com",
        name: "Noa",
        locale: language,
        is_local: false,
        is_admin: false,
        connector_address: "https://tik.a-rather-long-host-name.example.com/api/connector/mcp",
      },
    }),
  );
  await page.route("**/api/me/invitations", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/me/keys", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/portfolios/*/members", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/portfolios/*/invitations", (route) => route.fulfill({ json: [] }));
  const when = { agreed_at: "2026-11-03T10:00:00Z", last_used_at: "2026-12-01T10:00:00Z" };
  let allowed = ["read", "details"];
  await page.route("**/api/connector/requests/a-key", (route) =>
    route.fulfill({
      json: {
        name,
        host,
        on_this_computer: false,
        asked: ["read", "details"],
        portfolios: [
          {
            id: portfolio.id,
            name: "Family savings",
            role: "manage",
            offered: ["read", "details", "prepare", "settings"],
            has_other_members: true,
          },
        ],
        demo: ["read", "details"],
        connections: [{ id: 7, portfolio_id: portfolio.id, allowed, ...when }],
        full: false,
      },
    }),
  );
  let agreed: unknown;
  await page.route("**/api/connector/requests/a-key/agree", (route) => {
    agreed = route.request().postDataJSON();
    return route.fulfill({ json: { address: "/#/settings" } });
  });
  await page.route("**/api/connector/connections", (route) =>
    route.fulfill({
      json: [
        {
          id: 7,
          name,
          host,
          portfolio_id: portfolio.id,
          portfolio_name: "Family savings",
          allowed,
          has_other_members: true,
          ...when,
        },
        {
          id: 8,
          name: "Another assistant",
          host: "other.example.com",
          portfolio_id: null,
          portfolio_name: null,
          allowed: ["read", "details"],
          has_other_members: false,
          ...when,
        },
      ],
    }),
  );
  const long = "An account with quite a long name that the person gave it themselves";
  const change = {
    account_id: 1,
    account_name: long,
    changed_at: "2026-12-01T10:00:00Z",
    undone_at: null,
    can_undo: true,
    mine: true,
    sender: "Noa",
    assistant: name,
  };
  await page.route("**/api/assistant-changes", (route) =>
    route.fulfill({
      json: [
        { ...change, id: 2, setting: "expected_report", old_value: null, new_value: "yearly" },
        { ...change, id: 1, setting: "name", old_value: `${long}, before`, new_value: long },
      ],
    }),
  );
  await page.route("**/api/connector/connections/7", (route) => {
    allowed = ["read"];
    return route.fulfill({ status: 204 });
  });
  await page.addInitScript(
    ([id, lang]) => {
      localStorage.setItem("tik-portfolio", id);
      localStorage.setItem("tik-language", lang);
    },
    [String(portfolio.id), language] as const,
  );
  const fits = async () => {
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
      390,
    );
  };
  const words = s.connector.permissions.details;

  await page.goto("/#/connect/a-key");
  await expect(page.getByText(host)).toBeVisible();
  const details = page.getByRole("checkbox", { name: words.label });
  await expect(details).not.toBeChecked();
  await expect(page.getByText(s.connector.consent.allowedNow)).toBeVisible();
  await fits();
  // The demo, apart from the person's own portfolios.
  const portfolios = page.getByRole("combobox");
  await portfolios.selectOption({ label: s.connector.demo.name });
  await expect(page.getByText(s.connector.demo.note)).toBeVisible();
  await expect(page.getByRole("checkbox")).toHaveCount(2);
  await fits();
  await portfolios.selectOption(String(portfolio.id));
  await details.check();
  await page.getByRole("button", { name: s.connector.consent.allow }).click();

  const card = page.getByRole("region", { name: s.settings.assistants.title });
  await expect(card.getByText(host)).toBeVisible();
  expect(agreed).toEqual({ portfolio_id: portfolio.id, allow: ["read", "details"], renew: 7 });
  await expect(card.getByText(s.connector.demo.details.label)).toBeVisible();
  await fits();
  // How to connect: each opens on its own, and the command with the long address fits.
  const steps = s.settings.assistants.steps;
  for (const title of [
    steps.claude.name,
    steps.claudeCode.name,
    steps.chatgpt.name,
    steps.permissions,
  ])
    await card.getByRole("button", { name: title, exact: true }).click();
  await expect(card.getByText(/claude mcp add .*a-rather-long-host-name/)).toBeVisible();
  await expect(card.getByText(steps.chatgpt.plans)).toBeVisible();
  await fits();
  await card
    .getByRole("button", { name: s.settings.assistants.turnOffLabel.replace("{{name}}", name) })
    .click();
  // Seeing details, and preparing and changing settings, which weren't allowed.
  await expect(card.getByText(s.settings.assistants.detailsOff)).toHaveCount(3);
  await expect(card.getByRole("alert")).toHaveCount(0);
  await expect(card.getByText(s.settings.assistants.changes.undo, { exact: true })).toHaveCount(2);
  await fits();
});
