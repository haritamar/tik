import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { PORTFOLIO_HEADER, setCurrentPortfolio } from "../api/client";
import type { components } from "../api/schema";
import { App } from "../App";
import en from "../i18n/en.json";
import he from "../i18n/he.json";
import { fakeApi, PORTFOLIOS, renderWithProviders, requests } from "../testing/fakeApi";
import { PORTFOLIO_KEY } from "./PortfolioProvider";

// The demo portfolio (#47): apart from the user's own, with a banner on every page, read only.

const DEMO = { id: 7, name: "Demo", locale: "he", role: "view", is_demo: true } as const;
const QUESTION: components["schemas"]["CurrencyQuestionOut"] = {
  security_id: 1,
  name: "Fund",
  display_names: { he: "Fund", en: "Fund" },
};

let listed: components["schemas"]["PortfolioOut"][];
let version: string;

function renderApp(path = "/", locale: "en" | "he" = "en") {
  window.location.hash = `#${path}`;
  fakeApi({
    "/api/portfolios": () => listed,
    "/api/me": {
      id: 1,
      email: "a@example.com",
      name: "A",
      locale,
      is_local: false,
      is_admin: true,
    },
    "/api/me/invitations": [],
    "/api/data-version": () => ({ version }),
    "/api/accounts": [],
    "/api/health/accounts": [],
    "/api/health/open-counts": { questions: 0, held_files: 0, stale: 0 },
    "/api/imports/pending": { imports: [], counts: {} },
    "/api/admin/currency-questions": [QUESTION],
    "/api/admin/security-questions": [],
    "/api/admin/suggestions": [],
  });
  renderWithProviders(<App />);
}

function shown(name: string) {
  return screen.findByRole("button", { name: en.header.portfolioShown.replace("{{name}}", name) });
}

function asked(path: string) {
  return requests.filter((url) => url.pathname === path);
}

/** The portfolio the latest request for Data's counts was about. */
function countsAskedFor() {
  const calls = vi.mocked(fetch).mock.calls.map(([request]) => request as Request);
  return calls
    .findLast((r) => new URL(r.url).pathname === "/api/health/open-counts")
    ?.headers.get(PORTFOLIO_HEADER);
}

beforeEach(() => {
  version = "1";
  listed = [...PORTFOLIOS, DEMO];
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
  window.location.hash = "";
});

describe("the demo portfolio", () => {
  it("opens from the switcher, apart from the user's own, and is remembered through a rebuild", async () => {
    renderApp();
    fireEvent.click(await shown("Mine"));
    expect(screen.queryByText(en.demo.bannerNote)).not.toBeInTheDocument();
    fireEvent.click(await screen.findByRole("menuitem", { name: en.demo.name }));
    expect(await shown(en.demo.name)).toBeInTheDocument();
    expect(screen.getByRole("region", { name: en.demo.name })).toHaveTextContent(en.demo.banner);
    // By what it is: the next build of it has another id.
    expect(window.localStorage.getItem(PORTFOLIO_KEY)).toBe("demo");
  });

  it("shows the next build of the demo to whoever had chosen it, also while it is open", async () => {
    window.localStorage.setItem(PORTFOLIO_KEY, "demo");
    renderApp();
    await waitFor(() => {
      expect(countsAskedFor()).toBe("7");
    });
    await waitFor(() => {
      expect(asked("/api/data-version")).toHaveLength(1);
    });
    listed = [...PORTFOLIOS, { ...DEMO, id: 8 }];
    version = "2";
    fireEvent.focus(window); // the tab returns: it asks whether the data changed
    await waitFor(() => {
      expect(countsAskedFor()).toBe("8");
    });
    expect(await shown(en.demo.name)).toBeInTheDocument();
  });

  it("goes back to the user's own portfolio when there is no demo, and stays when it is chosen", async () => {
    window.localStorage.setItem(PORTFOLIO_KEY, "demo");
    listed = [...PORTFOLIOS];
    renderApp();
    fireEvent.click(await shown("Mine"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Mine" }));
    expect(window.localStorage.getItem(PORTFOLIO_KEY)).toBe("1");
  });

  it("never stands in for a first portfolio, but is offered", async () => {
    listed = [DEMO];
    renderApp();
    expect(await screen.findByText(en.home.noPortfolio)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: en.demo.name })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: en.header.choosePortfolio })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: en.demo.open }));
    expect(await screen.findByRole("region", { name: en.demo.name })).toBeInTheDocument();
  });

  it.each(
    [
      "/",
      "/returns",
      "/allocation",
      "/real-estate",
      "/costs",
      "/transactions",
      "/data",
      "/settings",
    ].flatMap((path) => [
      { path, locale: "he" as const, words: he.demo },
      { path, locale: "en" as const, words: en.demo },
    ]),
  )("has its banner on $path ($locale)", async ({ path, locale, words }) => {
    window.localStorage.setItem(PORTFOLIO_KEY, "demo");
    renderApp(path, locale);
    const banner = await screen.findByRole("region", { name: words.name });
    expect(within(banner).getByText(words.banner)).toBeInTheDocument();
  });

  it("takes no reports, and asks the administrator nothing about real portfolios", async () => {
    window.localStorage.setItem(PORTFOLIO_KEY, "demo");
    renderApp("/data");
    expect(await screen.findByText(en.demo.readOnly)).toBeInTheDocument();
    expect(screen.queryByText(en.data.add.title)).not.toBeInTheDocument();
    expect(asked("/api/admin/currency-questions")).toHaveLength(0);
    expect(asked("/api/admin/security-questions")).toHaveLength(0);
    expect(asked("/api/admin/suggestions")).toHaveLength(0);
  });

  it("has no members to show in Settings", async () => {
    window.localStorage.setItem(PORTFOLIO_KEY, "demo");
    renderApp("/settings");
    expect(await screen.findByText(en.demo.readOnly)).toBeInTheDocument();
    expect(screen.queryByText(en.settings.members.title)).not.toBeInTheDocument();
    expect(asked("/api/portfolios/7/members")).toHaveLength(0);
  });
});
