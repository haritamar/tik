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
  portfolio_id: number | null;
  portfolio_name: string | null;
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
let changes: Record<string, unknown>[] = [];
let failChanges = false;
let role = "manage";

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
        return json([{ id: 1, name: "Mine", locale: "en", role, is_demo: false }]);
      if (path === "/api/portfolios/1/members") return json(members);
      if (path === "/api/portfolios/1/invitations") return json([]);
      if (path === "/api/connector/connections") {
        return failList ? json({ code: "x", message: "", details: {} }, 500) : json(connections);
      }
      if (path === "/api/assistant-changes")
        return failChanges ? json({ code: "x", message: "", details: {} }, 500) : json(changes);
      if (path.startsWith("/api/assistant-changes/")) {
        calls.push({ method: req.method, path, body: null });
        if (path.includes("/9/"))
          return json({ code: "changed_since", message: "", details: {} }, 409);
        changes = changes.map((c) =>
          path.includes(`/${String(c.id)}/`)
            ? { ...c, can_undo: false, undone_at: "2026-12-06T10:00:00Z" }
            : c,
        );
        return new Response(null, { status: 204 });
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
    changes = [];
    failChanges = false;
    role = "manage";
    serve();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("says in one sentence that the server has it off, and is not there on a local tik", async () => {
    me = { ...me, connector_address: null };
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText(a.off)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: a.title })).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByText(a.empty)).toBeNull();
    cleanup();
    me = { ...me, is_local: true };
    renderWithProviders(<AssistantsSection />);
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByText(a.title)).toBeNull();
  });

  it("says on top which are connected, the last used first, and the same one once", async () => {
    connections = [
      conn({ id: 1, name: "Unused", last_used_at: null }),
      conn({ id: 2 }),
      conn({ id: 3, name: "Fresh", last_used_at: "2026-12-01T10:00:00Z" }),
      conn({ id: 4, name: "Fresh", last_used_at: new Date().toISOString() }),
    ];
    renderWithProviders(<AssistantsSection />);
    const lines = await screen.findAllByText(/^Connected: /);
    expect(lines.map((l) => l.textContent.replace(/[\u2068\u2069]/g, ""))).toEqual([
      "Connected: Fresh, last used today",
      "Connected: Helper, last used 05/12/2026",
      "Connected: Unused, not used yet",
    ]);
    expect(screen.queryByText(a.empty)).toBeNull();
  });

  it("opens each assistant's steps on its own, with the command for this tik", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    connections = [];
    renderWithProviders(<AssistantsSection />);
    const claude = await screen.findByRole("button", { name: a.steps.claude.name });
    const code = screen.getByRole("button", { name: a.steps.claudeCode.name });
    expect(screen.getByRole("button", { name: a.steps.chatgpt.name })).toBeInTheDocument();
    expect(claude).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(claude);
    expect(claude).toHaveAttribute("aria-expanded", "true");
    expect(code).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(code);
    expect(claude).toHaveAttribute("aria-expanded", "true");
    const off = a.steps.allow.replace("{{prepare}}", p.prepare.label);
    expect(screen.getAllByText(off)).toHaveLength(2);
    expect(screen.queryByText(a.steps.chatgpt.plans)).toBeNull();
    const command =
      "claude mcp add --transport http --scope user tik https://tik.example/api/connector/mcp";
    expect(screen.getByText(command)).toHaveAttribute("dir", "ltr");
    fireEvent.click(await screen.findByRole("button", { name: `${a.copy}: ${a.steps.command}` }));
    await screen.findByRole("button", { name: `${a.copied}: ${a.steps.command}` });
    expect(writeText).toHaveBeenCalledWith(command);
    expect(await screen.findByRole("link", { name: a.steps.claude.help })).toHaveAttribute(
      "href",
      expect.stringContaining("https://support.claude.com/"),
    );
  });

  it("says what each permission is for, and offers requests to copy", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    connections = [];
    renderWithProviders(<AssistantsSection />);
    fireEvent.click(await screen.findByRole("button", { name: a.steps.permissions }));
    for (const one of [p.read, p.details, p.prepare, p.settings])
      expect(await screen.findByText(one.line)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: `${a.copy}: ${a.try.bills}` }));
    await screen.findByRole("button", { name: `${a.copied}: ${a.try.bills}` });
    expect(writeText).toHaveBeenCalledWith(a.try.bills);
    expect(
      screen.getByText(a.try.billsNeeds.replace("{{permission}}", p.prepare.label)),
    ).toBeInTheDocument();
  });

  it("offers a viewer only what they can allow", async () => {
    role = "view";
    connections = [];
    renderWithProviders(<AssistantsSection />);
    fireEvent.click(await screen.findByRole("button", { name: a.steps.claude.name }));
    fireEvent.click(screen.getByRole("button", { name: a.steps.permissions }));
    expect(screen.getByText(a.steps.allowViewer)).toBeInTheDocument();
    expect(screen.getByText(a.noteViewer)).toBeInTheDocument();
    expect(screen.queryByText(a.note)).toBeNull();
    expect(screen.getByText(p.details.line)).toBeInTheDocument();
    expect(screen.getByText(a.try.earned)).toBeInTheDocument();
    expect(screen.queryByText(a.try.bills)).toBeNull();
    expect(screen.queryByText(p.prepare.line)).toBeNull();
  });

  it("says of one that may only read what it can't do, and how to allow it", async () => {
    const note = a.readOnly.replace("{{prepare}}", p.prepare.label);
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText(note)).toBeInTheDocument();
    cleanup();
    role = "view";
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText(a.readOnlyViewer)).toBeInTheDocument();
    cleanup();
    connections = [conn({ portfolio_id: null, portfolio_name: null })];
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText(a.readOnlyDemo)).toBeInTheDocument();
    cleanup();
    role = "manage";
    connections = [conn({ allowed: ["read", "prepare"] })];
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText("Helper")).toBeInTheDocument();
    expect(screen.queryByText(note)).toBeNull();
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
    fireEvent.click(screen.getByRole("button", { name: `${a.copy}: ${a.address}` }));
    await screen.findByRole("button", { name: `${a.copied}: ${a.address}` });
    expect(writeText).toHaveBeenCalledWith("https://tik.example/api/connector/mcp");
  });

  it("turns details off, then says how to turn it on", async () => {
    renderWithProviders(<AssistantsSection />);
    fireEvent.click(await screen.findByRole("button", { name: /^Turn off/ }));
    await waitFor(() => {
      expect(screen.getAllByText(a.detailsOff)).toHaveLength(3); // and the two never allowed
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
    expect(screen.getAllByText(a.detailsOff)).toHaveLength(3);
  });

  it("lists a connection to the demo with what it may read, and nothing it can't do", async () => {
    connections = [conn({ portfolio_id: null, portfolio_name: null })];
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText(/Portfolio: Demo \(invented data\)/)).toBeInTheDocument();
    expect(screen.getByText(en.connector.demo.read.label)).toBeInTheDocument();
    expect(screen.getByText(en.connector.demo.details.line)).toBeInTheDocument();
    for (const other of [p.read, p.details, p.prepare, p.settings])
      expect(screen.queryByText(other.label)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Turn off/ }));
    await waitFor(() => {
      expect(calls[0]?.body).toEqual({ turn_off: "details" });
    });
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

  it("turns changing settings off on its own", async () => {
    connections = [conn({ allowed: ["read", "settings"] })];
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText(p.settings.line)).toBeInTheDocument();
    const name = a.turnOffSettingsLabel.replace("{{name}}", "Helper");
    fireEvent.click(screen.getByRole("button", { name }));
    await waitFor(() => {
      expect(calls[0]?.body).toEqual({ turn_off: "settings" });
    });
  });

  it("lists what only managers may allow for them, and for a viewer who still has it", async () => {
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText(p.prepare.label)).toBeInTheDocument();
    expect(screen.getByText(p.settings.label)).toBeInTheDocument();
    expect(screen.queryByText(new RegExp(p.details.withoutIt))).toBeNull();
    cleanup();
    connections = [conn({ allowed: ["read", "prepare"] })];
    renderWithProviders(<AssistantsSection />);
    // The assistant can prepare without full details: said while it is allowed.
    expect(await screen.findByText(new RegExp(p.details.withoutIt))).toBeInTheDocument();
    cleanup();
    role = "view";
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText(p.prepare.label)).toBeInTheDocument();
    expect(screen.queryByText(p.settings.label)).toBeNull();
    cleanup();
    connections = [conn()];
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText(p.details.label)).toBeInTheDocument();
    expect(screen.queryByText(p.prepare.label)).toBeNull();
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

function change(over: Record<string, unknown> = {}) {
  return {
    id: 3,
    account_id: 1,
    account_name: "Main",
    setting: "name",
    old_value: "Broker",
    new_value: "Main",
    changed_at: "2026-12-05T10:00:00Z",
    undone_at: null,
    can_undo: true,
    mine: true,
    sender: "Noa",
    assistant: "Helper",
    ...over,
  };
}

describe("what assistants changed", () => {
  const c = a.changes;
  const plain = (li: HTMLElement) => li.textContent.replace(/[\u2068\u2069]/g, "");
  const items = async () =>
    (await screen.findByRole("list", { name: /What assistants changed/ })).querySelectorAll("li");

  beforeEach(() => {
    window.localStorage.setItem("tik-language", "en");
    me = {
      id: 1,
      locale: "en",
      is_local: false,
      is_admin: false,
      connector_address: "https://tik.example/api/connector/mcp",
    };
    connections = [];
    failList = false;
    failChanges = false;
    role = "manage";
    serve();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("lists each with whose assistant, and undoes one", async () => {
    changes = [
      change(),
      change({
        id: 2,
        setting: "expected_report",
        old_value: null,
        new_value: "yearly",
        mine: false,
        sender: "Dan",
        assistant: null,
      }),
      change({ id: 1, can_undo: false, mine: false, sender: null, assistant: null }),
    ];
    renderWithProviders(<AssistantsSection />);
    const rows = await items();
    const row = (i: number) => rows[i] as HTMLElement;
    const first = row(0);
    const second = row(1);
    const third = row(2);
    expect(plain(first)).toContain("Renamed “Broker” to “Main”Helper · 05/12/2026");
    expect(plain(second)).toContain(
      "Expected report of “Main”: was detected from the source, now YearlyDan's assistant",
    );
    expect(plain(third)).toContain(c.anyone);
    expect(plain(third)).toContain(c.since);
    expect(within(third).queryByRole("button")).toBeNull();
    fireEvent.click(within(first).getByRole("button", { name: /^Undo: / }));
    expect(await screen.findByText(c.undone)).toBeInTheDocument();
    expect(calls).toEqual([{ method: "POST", path: "/api/assistant-changes/3/undo", body: null }]);
  });

  it("says why one can't be undone", async () => {
    changes = [change({ id: 9 })];
    renderWithProviders(<AssistantsSection />);
    fireEvent.click(await screen.findByRole("button", { name: /^Undo: / }));
    expect(await screen.findByText(en.data.errors.changed_since)).toBeInTheDocument();
  });

  it("shows a viewer the list without the button", async () => {
    role = "view";
    changes = [change()];
    renderWithProviders(<AssistantsSection />);
    expect(await items()).toHaveLength(1);
    expect(screen.queryByRole("button", { name: /^Undo/ })).toBeNull();
  });

  it("is not there when nothing changed, and can be read again", async () => {
    changes = [];
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByText(a.empty)).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByText(/What assistants changed/)).toBeNull();
    });
    cleanup();
    failChanges = true;
    renderWithProviders(<AssistantsSection />);
    expect(await screen.findByRole("button", { name: en.errors.retry })).toBeInTheDocument();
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
