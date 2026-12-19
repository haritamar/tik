import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../api/client";
import { App } from "../App";
import { createQueryClient, Providers } from "../app/Providers";
import { tx, txPage } from "../pages/transactions/testFixtures";
import { fakeApi, portfolioRoutes } from "../testing/fakeApi";
import { describe as describeElement, pathOf, pickableAt } from "./capture";

// What picking an element inside each page gives: a path from the shell (`page`), through the
// page's own name, to the part. Invented values only (the fake API's).

const PARTS: Record<string, { route: string; ready: string; parts: string[] }> = {
  home: {
    route: "/",
    ready: "net-worth",
    parts: ["net-worth", "return", "freshness", "wealth-chart", "breakdown", "class-donut"],
  },
  returns: {
    route: "/returns",
    ready: "kpis",
    parts: ["filters", "kpis", "annual-returns-chart", "accounts-table", "tags-table"],
  },
  allocation: {
    route: "/allocation",
    ready: "holdings-table",
    parts: ["filters", "split", "exposure", "stocks", "holdings-table", "concentration"],
  },
  "real-estate": {
    route: "/real-estate",
    ready: "property-years",
    parts: ["kpi", "property-card", "property-years"],
  },
  costs: {
    route: "/costs",
    ready: "costs-table",
    parts: ["filters", "kpis", "costs-chart", "costs-table"],
  },
  transactions: {
    route: "/transactions",
    ready: "transactions-list",
    parts: ["filters", "transactions-list"],
  },
  data: {
    route: "/data",
    ready: "freshness-table",
    parts: ["freshness-table", "add-reports", "market-data"],
  },
  settings: {
    route: "/settings",
    ready: "display-settings",
    parts: ["display-settings", "accounts-settings", "my-feedback-settings", "advanced-settings"],
  },
};

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
});

function part(name: string): HTMLElement {
  const found = document.querySelector<HTMLElement>(`[data-fb="${name}"]`);
  if (found === null) throw new Error(`no part ${name}`);
  return found;
}

describe("page-level data-fb tags", () => {
  for (const [page, spec] of Object.entries(PARTS)) {
    it(`a pick inside each part of ${page} has the page's name and the part's`, async () => {
      fakeApi(portfolioRoutes({ "/api/transactions": txPage([tx(1), tx(2)]) }));
      window.location.hash = `#${spec.route}`;
      const client = createQueryClient();
      client.setDefaultOptions({ queries: { retry: false } });
      render(
        <Providers queryClient={client} env="test">
          <App />
        </Providers>,
      );
      await waitFor(() => {
        part(spec.ready);
      });
      await screen.findByRole("banner");
      for (const name of spec.parts) {
        const root = part(name);
        // A pick at the part's innermost first element, as a click on its content would be.
        let inner: Element = root;
        while (inner.firstElementChild !== null) inner = inner.firstElementChild;
        const picked = pickableAt(inner) ?? root;
        const path = pathOf(picked);
        expect(path, `${page}: ${name}`).toBeDefined();
        expect(path?.startsWith(`page > ${page}`), `${page}: ${name}: ${String(path)}`).toBe(true);
        expect(path?.split(" > "), `${page}: ${name}`).toContain(name);
        expect(describeElement(picked, "en").path).toBe(path);
      }
    });
  }
});

describe("the drawer's parts", () => {
  it("has its own name in the path of a pick inside it", async () => {
    fakeApi(portfolioRoutes({ "/api/transactions": txPage([tx(1)]) }));
    window.history.replaceState(null, "", "/?account=1&security=10&in=1#/returns");
    const client = createQueryClient();
    client.setDefaultOptions({ queries: { retry: false } });
    render(
      <Providers queryClient={client} env="test">
        <App />
      </Providers>,
    );
    const drawer = await waitFor(() => part("security-drawer"));
    await waitFor(() => {
      part("value-chart");
    });
    for (const name of ["value-chart", "years-table"]) {
      const path = pathOf(part(name));
      expect(path?.split(" > "), name).toContain("security-drawer");
      expect(path?.split(" > "), name).toContain(name);
    }
    expect(drawer).toBeInTheDocument();
    window.history.replaceState(null, "", "/");
  });
});

describe("data-fb names", () => {
  const sources = import.meta.glob<string>("../**/*.tsx", {
    query: "?raw",
    import: "default",
    eager: true,
  });
  const NAME = /^[a-z][a-z-]*$/;

  it("are short fixed lowercase words, never built from data", () => {
    const found: string[] = [];
    for (const [file, text] of Object.entries(sources)) {
      if (file.endsWith(".test.tsx")) continue;
      for (const m of text.matchAll(/\b(?:data-fb|fb)="([^"]*)"/g)) found.push(m[1] ?? "");
      // Anything but a literal goes through the shared components' `fb` prop, which is checked
      // where it is given.
      for (const m of text.matchAll(/\bdata-fb=\{([^}]*)\}/g))
        expect(["fb"], `${file}: data-fb={${m[1] ?? ""}}`).toContain(m[1]);
      for (const m of text.matchAll(/\bfb=\{([^}]*)\}/g))
        expect(["fb"], `${file}: fb={${m[1] ?? ""}}`).toContain(m[1]);
    }
    expect(found.length).toBeGreaterThan(40);
    for (const name of found) expect(name).toMatch(NAME);
  });
});
