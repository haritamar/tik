import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { CSRF } from "./api";
import { expect, test } from "./base";
import { portfolioName } from "./portfolio";

// Invitations show on a hosted tik only, and this one is local: the user and the invitations
// are stubbed (the backend's own tests cover them), the portfolio is real. Long values, on a
// phone, in each language: everything is readable and nothing scrolls sideways.
test.use({ baseURL: origin(PORTS.import), viewport: { width: 390, height: 844 } });

test("an invitation, and the people invited, on a phone", async ({ page }, info) => {
  const language = info.project.name.startsWith("en") ? "en" : "he";
  const s = language === "en" ? en : he;
  const created = await page.request.post("/api/portfolios", {
    headers: CSRF,
    data: { name: portfolioName("invitations", info), locale: language },
  });
  const portfolio = (await created.json()) as { id: number };
  const invited = "someone.with.a.rather.long.address@mail.example.com";
  const me = { id: 2, email: "noa@example.com", name: "Noa", locale: language };
  await page.route("**/api/me", (route) =>
    route.fulfill({ json: { ...me, is_local: false, is_admin: false } }),
  );
  let mine = [
    {
      id: 5,
      portfolio_name: "Family savings",
      role: "view",
      invited_by_name: "Dana Example",
      invited_by_email: "dana.with.a.rather.long.address@mail.example.com",
    },
  ];
  await page.route("**/api/me/invitations", (route) => route.fulfill({ json: mine }));
  await page.route("**/api/me/invitations/5", (route) => {
    mine = [];
    return route.fulfill({ status: 204 });
  });
  await page.route("**/api/me/keys", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/portfolios/*/members", (route) =>
    route.fulfill({
      json: [{ user_id: 2, ...me, role: "manage", signed_in: true, is_me: true }],
    }),
  );
  await page.route("**/api/portfolios/*/invitations", (route) =>
    route.fulfill({ json: [{ id: 6, email: invited, role: "manage" }] }),
  );
  await page.addInitScript(
    ([id, lang]) => {
      localStorage.setItem("tik-portfolio", id);
      localStorage.setItem("tik-language", lang);
    },
    [String(portfolio.id), language] as const,
  );
  await page.goto("/#/settings");

  const card = page.getByRole("region", { name: s.invitations.title });
  await expect(card.getByText("Family savings", { exact: true })).toBeVisible();
  await expect(card.getByText(s.invitations.roles.view)).toBeVisible();
  const members = page.getByRole("region", { name: s.settings.members.title });
  await expect(members.getByText(invited)).toBeVisible();
  await expect(members.getByText(s.settings.members.invited, { exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);

  await card
    .getByRole("button", {
      name: s.invitations.declineLabel.replace("{{name}}", "Family savings"),
    })
    .click();
  await expect(card).toBeHidden();
});
