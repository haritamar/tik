import { origin, PORTS } from "../ports";
import en from "../src/i18n/en.json" with { type: "json" };
import he from "../src/i18n/he.json" with { type: "json" };
import { expect, test } from "./base";

// People and the waiting page show on a hosted tik only, and this one is local: the admin and the
// list are stubbed (the backend's own tests cover them). Long values, on a phone, in each
// language: everything is readable and nothing scrolls sideways.
test.use({ baseURL: origin(PORTS.import), viewport: { width: 390, height: 844 } });

const width = () => document.documentElement.scrollWidth;

test("a request waiting for an admin, and the waiting page, on a phone", async ({ page }, info) => {
  const language = info.project.name.startsWith("en") ? "en" : "he";
  const s = language === "en" ? en : he;
  const email = "someone.with.a.rather.long.address@mail.example.com";
  const by = { name: "Dana Example", email: "dana.with.a.rather.long.address@mail.example.com" };
  const row = { name: null, signed_in: false };
  const people = [
    { ...row, id: null, email: "boss@example.com", allowed_by: "admin", signed_in: true },
    { ...row, id: 3, email: by.email, allowed_by: "app" },
  ];
  let requests = [{ email, asked_by: [by] }];
  await page.route("**/api/me", (route) =>
    route.fulfill({
      json: {
        id: 2,
        email: "boss@example.com",
        name: "Boss",
        locale: language,
        is_local: false,
        is_admin: true,
      },
    }),
  );
  await page.route("**/api/me/invitations", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/me/keys", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/portfolios/*/members", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/portfolios/*/invitations", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/people", (route) => route.fulfill({ json: { people, requests } }));
  await page.route("**/api/notifications", (route) =>
    route.fulfill({
      json: {
        public_key: "AQID",
        kinds: ["report_due", "invitations", "approvals", "updates_failing"],
      },
    }),
  );
  await page.route("**/api/people/requests/approve", (route) => {
    requests = [];
    return route.fulfill({ status: 204 });
  });
  await page.addInitScript((lang) => {
    localStorage.setItem("tik-language", lang);
    Object.defineProperty(Notification, "permission", { get: () => "default" });
  }, language);

  await page.goto("/#/");
  await expect(page.getByText(s.people.waiting_one)).toBeVisible();
  await page.getByRole("link", { name: s.people.open }).click();
  const card = page.getByRole("region", { name: s.settings.people.title, exact: true });
  await expect(card.getByText(email)).toBeVisible();
  // The switches, with a browser that hasn't been asked (a headless one may count as blocked).
  const notifications = page.getByRole("region", { name: s.notifications.title, exact: true });
  await expect(notifications.getByRole("switch")).toHaveCount(4);
  for (const { label, about } of Object.values(s.notifications.kinds)) {
    await expect(notifications.getByRole("switch", { name: label, exact: true })).not.toBeChecked();
    await expect(notifications.getByText(about)).toBeVisible();
  }
  expect(await page.evaluate(width)).toBeLessThanOrEqual(390);
  await card
    .getByRole("button", { name: s.settings.people.approveLabel.replace("{{email}}", email) })
    .click();
  await expect(card.getByText(s.settings.people.requestsTitle)).toBeHidden();

  await page.goto("/?error=waiting_approval#/signin");
  await expect(page.getByRole("heading", { name: s.signin.waiting.title })).toBeVisible();
  await expect(page.getByRole("link", { name: s.signin.waiting.check })).toBeVisible();
  expect(await page.evaluate(width)).toBeLessThanOrEqual(390);
});
