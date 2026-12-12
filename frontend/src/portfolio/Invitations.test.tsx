import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../api/client";
import { App } from "../App";
import { createQueryClient, Providers } from "../app/Providers";
import en from "../i18n/en.json";
import { PORTFOLIO_KEY } from "./PortfolioProvider";

// An invitation to a portfolio, shown above the page until it is answered (a stubbed API).

const w = en.invitations;

interface Invitation {
  id: number;
  portfolio_name: string;
  role: "manage" | "view";
  invited_by_name: string | null;
  invited_by_email: string | null;
}

let invitations: Invitation[];
let portfolios: { id: number; name: string; locale: "en"; role: string }[];
let isLocal: boolean;
const sent: string[] = [];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function answer(request: Request): Response {
  const path = new URL(request.url).pathname;
  sent.push(`${request.method} ${path}`);
  if (path === "/api/portfolios") return json(portfolios);
  if (path === "/api/me")
    return json({
      id: 1,
      email: "noa@example.com",
      name: "Noa",
      locale: "en",
      is_local: isLocal,
      is_admin: false,
    });
  if (path === "/api/me/invitations") return json(invitations);
  const one = /^\/api\/me\/invitations\/(\d+)(\/accept)?$/.exec(path);
  if (one) {
    const found = invitations.find((i) => i.id === Number(one[1]));
    invitations = invitations.filter((i) => i !== found);
    if (!found) return json({ code: "invitation_not_found", message: "", details: {} }, 404);
    if (!one[2]) return new Response(null, { status: 204 });
    const joined = { id: 7, name: found.portfolio_name, locale: "en" as const, role: found.role };
    portfolios = [...portfolios, joined];
    return json(joined);
  }
  return json({ code: "not_found", message: "", details: {} }, 404);
}

function renderApp() {
  window.location.hash = "#/";
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  render(
    <Providers queryClient={client} env="test">
      <App />
    </Providers>,
  );
}

beforeEach(() => {
  sent.length = 0;
  isLocal = false;
  portfolios = [{ id: 1, name: "Mine", locale: "en", role: "manage" }];
  invitations = [
    {
      id: 5,
      portfolio_name: "Family",
      role: "view",
      invited_by_name: "Dana Example",
      invited_by_email: "dana@example.com",
    },
  ];
  window.localStorage.setItem("tik-language", "en");
  vi.stubGlobal(
    "fetch",
    vi.fn((request: Request) => Promise.resolve(answer(request))),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
  window.location.hash = "";
});

describe("an invitation to a portfolio", () => {
  it("says which portfolio, what they may do and who invited them", async () => {
    portfolios = []; // someone new: no portfolio of their own yet
    renderApp();
    expect(await screen.findByRole("region", { name: w.title })).toBeInTheDocument();
    expect(screen.getByText("Family")).toBeInTheDocument();
    expect(screen.getByText(w.roles.view)).toBeInTheDocument();
    expect(screen.getByText("Dana Example")).toBeInTheDocument();
    expect(screen.getByText("dana@example.com")).toBeInTheDocument();
  });

  it("accepting joins the portfolio and switches to it", async () => {
    renderApp();
    fireEvent.click(await screen.findByRole("button", { name: "Accept the invitation to Family" }));
    await waitFor(() => {
      expect(window.localStorage.getItem(PORTFOLIO_KEY)).toBe("7");
    });
    await waitFor(() => {
      expect(screen.queryByRole("region", { name: w.title })).toBeNull();
    });
    expect(sent).toContain("POST /api/me/invitations/5/accept");
  });

  it("declining only takes it away", async () => {
    renderApp();
    fireEvent.click(
      await screen.findByRole("button", { name: "Decline the invitation to Family" }),
    );
    await waitFor(() => {
      expect(screen.queryByRole("region", { name: w.title })).toBeNull();
    });
    expect(sent).toContain("DELETE /api/me/invitations/5");
    expect(sent.some((r) => r.startsWith("POST /api/me"))).toBe(false);
    expect(window.localStorage.getItem(PORTFOLIO_KEY)).toBeNull();
  });

  it("says when it was cancelled meanwhile", async () => {
    renderApp();
    const accept = await screen.findByRole("button", { name: "Accept the invitation to Family" });
    invitations = [];
    fireEvent.click(accept);
    expect(await screen.findByText(w.errors.invitation_not_found)).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByText("Family")).toBeNull();
    });
    // Nothing is waiting any more: the title says so, and the message can be closed.
    expect(await screen.findByRole("region", { name: w.goneTitle })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: w.dismiss }));
    await waitFor(() => {
      expect(screen.queryByRole("region", { name: w.goneTitle })).toBeNull();
    });
    expect(screen.queryByText(w.errors.invitation_not_found)).toBeNull();
    expect(sent.filter((r) => r === "GET /api/portfolios").length).toBeGreaterThan(1);
  });

  it("leaves out an unknown sender", async () => {
    invitations = invitations.map((i) => ({
      ...i,
      invited_by_name: null,
      invited_by_email: null,
      role: "manage",
    }));
    renderApp();
    expect(await screen.findByText(w.roles.manage)).toBeInTheDocument();
    expect(screen.queryByText(new RegExp(w.by))).toBeNull();
  });

  it("isn't asked for locally", async () => {
    isLocal = true;
    renderApp();
    await waitFor(() => {
      expect(sent).toContain("GET /api/me");
    });
    expect(await screen.findByRole("heading", { level: 1 })).toBeInTheDocument();
    expect(sent).not.toContain("GET /api/me/invitations");
  });
});
