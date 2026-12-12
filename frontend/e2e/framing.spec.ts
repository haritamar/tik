import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";

import { origin, PORTS } from "../ports";
import { expect, test } from "./base";

// Another site can't frame the app (clickjacking, old#635): the browser refuses, by the answer's
// `frame-ancestors 'none'` (and `X-Frame-Options: DENY`). The framing page is served by the test
// on a second loopback port, so it is a different origin that really loads, and the proof is the
// browser's own message naming the directive: with the headers removed the message is absent and
// the app loads in the frame.
test.use({ allowCspViolations: true });

let outer: Server;
let outerOrigin = "";

test.beforeAll(async () => {
  const app = origin(PORTS.e2e);
  outer = createServer((_req, res) => {
    res.setHeader("Content-Type", "text/html");
    res.end(`<!doctype html><iframe id="f" src="${app}/"></iframe>`);
  });
  await new Promise<void>((done) => outer.listen(0, "127.0.0.1", done));
  outerOrigin = `http://127.0.0.1:${String((outer.address() as AddressInfo).port)}`;
});

test.afterAll(async () => {
  await new Promise((done) => outer.close(done));
});

test("a page on another origin can't frame the app", async ({ page, context, baseURL }) => {
  expect(outerOrigin).not.toBe(new URL(baseURL ?? "").origin);
  // The refusal isn't a console message of the page: the browser reports it as an audit issue
  // that names the directive.
  const cdp = await context.newCDPSession(page);
  const issues: string[] = [];
  cdp.on("Audits.issueAdded", ({ issue }) => {
    const csp = issue.details.contentSecurityPolicyIssueDetails;
    if (csp) issues.push(`${csp.violatedDirective} ${csp.blockedURL ?? ""}`);
  });
  await cdp.send("Audits.enable");
  await page.goto(outerOrigin);
  await expect
    .poll(() =>
      issues.some((i) => i.startsWith("frame-ancestors") && i.includes(origin(PORTS.e2e))),
    )
    .toBe(true);
  const innerUrl = () =>
    page
      .frames()
      .find((f) => f !== page.mainFrame())
      ?.url() ?? "";
  await expect.poll(innerUrl).toMatch(/^chrome-error:/);
});

test("the app's answers say so in headers", async ({ request }) => {
  for (const path of ["/", "/api/health"]) {
    const headers = (await request.get(path)).headers();
    expect(headers["x-frame-options"]).toBe("DENY");
    expect(headers["content-security-policy"]).toContain("frame-ancestors 'none'");
    expect(headers["x-content-type-options"]).toBe("nosniff");
    expect(headers["referrer-policy"]).toBe("same-origin");
  }
});
