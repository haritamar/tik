import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../i18n/en.json";
import { DataPage } from "../pages/dataPage/DataPage";
import { RealEstatePage } from "../pages/realEstate/RealEstatePage";
import { portfolioRoutes, PORTFOLIOS, renderWithProviders } from "../testing/fakeApi";
import { AssistantHint, ASSISTANTS_ID } from "./AssistantHint";

// The line on Data and Real estate that leads to Settings' AI assistants card.

const h = en.connector.hint;
let asked: string[];

interface Served {
  address?: string | null;
  role?: string;
  connections?: unknown[] | null;
  properties?: unknown[];
}

function serve({
  address = "https://tik.example/api/connector/mcp",
  role = "manage",
  connections = [],
  properties,
}: Served = {}) {
  asked = [];
  const routes: Record<string, unknown> = {
    ...portfolioRoutes(),
    "/api/portfolios": [{ ...PORTFOLIOS[0], role }],
    "/api/me": {
      id: 1,
      locale: "en",
      is_local: false,
      is_admin: false,
      connector_address: address,
    },
    ...(connections && { "/api/connector/connections": connections }),
    ...(properties && { "/api/properties": properties }),
  };
  vi.stubGlobal(
    "fetch",
    vi.fn((request: Request) => {
      const url = new URL(request.url);
      asked.push(url.pathname);
      const route = routes[url.pathname];
      const found = route !== undefined;
      const body = typeof route === "function" ? (route as (u: URL) => unknown)(url) : route;
      return Promise.resolve(
        new Response(JSON.stringify(found ? body : { code: "x", message: "", details: {} }), {
          status: found ? 200 : 404,
          headers: { "Content-Type": "application/json" },
        }),
      );
    }),
  );
}

/** Once the user and the portfolios are in (and the connections, where they are asked for). */
const settled = () => new Promise((r) => setTimeout(r, 60));

describe("the line about assistants", () => {
  beforeEach(() => {
    window.localStorage.setItem("tik-language", "en");
    Element.prototype.scrollIntoView = vi.fn();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    window.location.hash = "";
  });

  it("is on Data, and on Real estate with and without a property", async () => {
    serve();
    renderWithProviders(<DataPage />);
    expect(await screen.findByText(h.data)).toBeInTheDocument();
    cleanup();
    renderWithProviders(<RealEstatePage />);
    expect(await screen.findByText(h.realEstate)).toBeInTheDocument();
    cleanup();
    serve({ properties: [] });
    renderWithProviders(<RealEstatePage />);
    expect(await screen.findByText(en.realEstate.empty)).toBeInTheDocument();
    expect(await screen.findByText(h.realEstate)).toBeInTheDocument();
  });

  it("goes to the card in Settings", async () => {
    serve();
    renderWithProviders(
      <>
        <AssistantHint page="data" />
        <div id={ASSISTANTS_ID} tabIndex={-1} />
      </>,
    );
    const link = await screen.findByRole("link", { name: h.open });
    expect(link).toHaveAttribute("href", "#/settings");
    fireEvent.click(link);
    await waitFor(() => {
      expect(document.getElementById(ASSISTANTS_ID)).toHaveFocus();
    });
  });

  it("stays away once dismissed, on every page", async () => {
    serve();
    renderWithProviders(<AssistantHint page="data" />);
    fireEvent.click(await screen.findByRole("button", { name: h.dismiss }));
    expect(screen.queryByText(h.data)).toBeNull();
    cleanup();
    serve();
    renderWithProviders(<AssistantHint page="realEstate" />);
    await settled();
    expect(screen.queryByText(h.realEstate)).toBeNull();
  });

  it("can be put away for the visit when the browser keeps nothing", async () => {
    serve();
    const blocked = () => {
      throw new Error("blocked");
    };
    const get = vi.spyOn(Storage.prototype, "getItem").mockImplementation(blocked);
    const set = vi.spyOn(Storage.prototype, "setItem").mockImplementation(blocked);
    renderWithProviders(<AssistantHint page="data" />);
    fireEvent.click((await screen.findAllByRole("button"))[0] as HTMLElement);
    expect(screen.queryByRole("note")).toBeNull();
    get.mockRestore();
    set.mockRestore();
  });

  it.each([
    ["one is connected", { connections: [{ id: 1 }] }, true],
    ["the connections can't be read", { connections: null }, true],
    ["the person is a viewer", { role: "view" }, false],
    ["the server takes none", { address: null }, false],
  ])("isn't there when %s", async (_, over, reads) => {
    serve(over);
    renderWithProviders(<AssistantHint page="data" />);
    await waitFor(() => {
      expect(asked).toContain(reads ? "/api/connector/connections" : "/api/portfolios");
    });
    await settled();
    expect(screen.queryByRole("note")).toBeNull();
    expect(asked.includes("/api/connector/connections")).toBe(reads);
  });
});
