import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../../i18n/en.json";
import { renderWithProviders } from "../../testing/fakeApi";
import { AssistantsSection } from "./AssistantsSection";
import { MembersSection } from "./MembersSection";

// Settings' list of AI assistants, and the members list's line about them (invented values).

const a = en.settings.assistants;
const p = en.connector.permissions;

interface Conn {
  id: number;
  name: string;
  host: string;
  portfolio_id: number;
  portfolio_name: string;
  allowed: string[];
  agreed_at: string;
  last_used_at: string | null;
  has_other_members: boolean;
}

function conn(over: Partial<Conn> = {}): Conn {
  return {
    id: 5,
    name: "Helper",
    host: "assistant.example",
    portfolio_id: 1,
    portfolio_name: "Mine",
    allowed: ["read", "details"],
    agreed_at: "2026-12-01T10:00:00Z",
    last_used_at: "2026-12-05T10:00:00Z",
    has_other_members: false,
    ...over,
  };
}

let me: Record<string, unknown>;
let connections: Conn[];
let members: Record<string, unknown>[];
let calls: { method: string; path: string; body: unknown }[];
let failList = false;

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function serve() {
  calls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (req: Request) => {
      const path = new URL(req.url).pathname;
      if (path === "/api/me") return json(me);
      if (path === "/api/portfolios")
        return json([{ id: 1, name: "Mine", locale: "en", role: "manage", is_demo: false }]);
      if (path === "/api/portfolios/1/members") return json(members);
      if (path === "/api/portfolios/1/invitations") return json([]);
      if (path === "/api/connector/connections") {
        return failList ? json({ code: "x", message: "", details: {} }, 500) : json(connections);
      }
      const id = /^\/api\/connector\/connections\/(\d+)$/.exec(path)?.[1];
      if (id) {
        const body = req.method === "PATCH" ? ((await req.json()) as { turn_off: string }) : null;
        calls.push({ method: req.method, path, body });
        if (req.method === "PATCH") {
          connections = connections.map((c) =>
            c.id === Number(id)
              ? { ...c, allowed: c.allowed.filter((x) => x !== body?.turn_off) }
              : c,
          );
          return new Response(null, { status: 204 });
        }
        if (id === "99")
          return json({ code: "connection_not_found", message: "", details: {} }, 404);
        connections = connections.filter((c) => c.id !== Number(id));
        return new Response(null, { status: 204 });
      }
      return json({ code: "not_found", message: "", details: {} }, 404);
    }),
  );
}

describe("AI assistants in Settings", () => {
  beforeEach(() => {
    window.localStorage.setItem("tik-language", "en");
    me = {
      id: 1,
      locale: "en",
      is_local: false,
      is_admin: false,
      connector_address: "https://tik.example/api/connector/mcp",
    };
    connections = [conn()];
    failList = false;
    serve();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("is not there without an address", async () => {
    me = { ...me, connector_address: null };
    renderWithProviders(<AssistantsSection />);
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByText(a.title)).toBeNull();
    expect(calls).toEqual([]);
  });

  it("shows the address to copy and the connections with their wording", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    connections = [conn({ has_other_members: true })];
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText("Helper")).toBeInTheDocument();
    expect(screen.getByText("https://tik.example/api/connector/mcp")).toHaveAttribute("dir", "ltr");
    expect(screen.getByText("assistant.example")).toBeInTheDocument();
    expect(screen.getByText(/Portfolio: Mine/)).toBeInTheDocument();
    expect(screen.getByText(/Allowed 01\/12\/2026/)).toBeInTheDocument();
    expect(screen.getByText(/Last used 05\/12\/2026/)).toBeInTheDocument();
    expect(screen.getByText(p.read.label)).toBeInTheDocument();
    expect(screen.getByText(p.read.line)).toBeInTheDocument();
    expect(screen.getByText(new RegExp(p.details.managers))).toBeInTheDocument();
    expect(screen.getByText(a.stays)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: a.copy }));
    await screen.findByRole("button", { name: a.copied });
    expect(writeText).toHaveBeenCalledWith("https://tik.example/api/connector/mcp");
  });

  it("turns details off, then says how to turn it on", async () => {
    renderWithProviders(<AssistantsSection />);
    fireEvent.click(await screen.findByRole("button", { name: /^Turn off/ }));
    await waitFor(() => {
      expect(screen.getAllByText(a.detailsOff)).toHaveLength(2); // and preparing, never allowed
    });
    expect(calls[0]).toEqual({
      method: "PATCH",
      path: "/api/connector/connections/5",
      body: { turn_off: "details" },
    });
    expect(screen.queryByRole("button", { name: /^Turn off/ })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("says when it was never used and has no managers sentence alone", async () => {
    connections = [conn({ allowed: ["read"], last_used_at: null })];
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText(new RegExp(a.neverUsed))).toBeInTheDocument();
    expect(screen.queryByText(new RegExp(p.details.managers))).toBeNull();
    expect(screen.getAllByText(a.detailsOff)).toHaveLength(2);
  });

  it("turns preparing off on its own", async () => {
    connections = [conn({ allowed: ["read", "details", "prepare"] })];
    renderWithProviders(<AssistantsSection />);
    const name = a.turnOffPrepareLabel.replace("{{name}}", "Helper");
    fireEvent.click(await screen.findByRole("button", { name }));
    await waitFor(() => {
      expect(calls[0]?.body).toEqual({ turn_off: "prepare" });
    });
  });

  it("disconnects after asking, and can be cancelled", async () => {
    renderWithProviders(<AssistantsSection />);
    fireEvent.click(await screen.findByRole("button", { name: "Disconnect Helper" }));
    fireEvent.click(screen.getByRole("button", { name: en.settings.cancel }));
    expect(calls).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Disconnect Helper" }));
    fireEvent.click(screen.getByRole("button", { name: a.confirmYes }));
    expect(await screen.findByText(a.empty)).toBeInTheDocument();
    expect(calls[0]?.method).toBe("DELETE");
  });

  it("words a failure to disconnect", async () => {
    connections = [conn({ id: 99 })];
    renderWithProviders(<AssistantsSection />);
    fireEvent.click(await screen.findByRole("button", { name: "Disconnect Helper" }));
    fireEvent.click(screen.getByRole("button", { name: a.confirmYes }));
    expect(await screen.findByText(en.data.errors.connection_not_found)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: a.confirmYes })).toBeNull();
  });

  it("says when none is connected, and can read the list again", async () => {
    connections = [];
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText(a.empty)).toBeInTheDocument();
    cleanup();
    failList = true;
    renderWithProviders(<AssistantsSection />);
    fireEvent.click(await screen.findByRole("button", { name: en.errors.retry }));
    failList = false;
    await waitFor(() => {
      expect(screen.getByRole("button", { name: en.errors.retry })).toBeInTheDocument();
    });
  });
});

describe("the members list's line about assistants", () => {
  beforeEach(() => {
    window.localStorage.setItem("tik-language", "en");
    me = { id: 1, locale: "en", is_local: false, is_admin: false, connector_address: null };
    connections = [];
    members = [
      {
        user_id: 1,
        email: "noa@example.com",
        name: "Noa",
        role: "manage",
        signed_in: true,
        is_me: true,
        assistant_details_since: "2026-12-03T09:00:00Z",
      },
      {
        user_id: 2,
        email: "dan@example.com",
        name: "Dan",
        role: "view",
        signed_in: true,
        is_me: false,
        assistant_details_since: null,
      },
    ];
    serve();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("is on the member whose assistant may read the details, with the date", async () => {
    renderWithProviders(<MembersSection />);
    const line = await screen.findByText(/Has an AI assistant connected/);
    expect(line).toHaveTextContent("since 03/12/2026");
    expect(screen.getAllByText(/Has an AI assistant connected/)).toHaveLength(1);
    const row = line.closest("li") as HTMLElement;
    expect(within(row).getByText("noa@example.com")).toBeInTheDocument();
  });
});
