import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import { createQueryClient, Providers } from "../../app/Providers";
import en from "../../i18n/en.json";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { COLOR_SCHEME_KEY } from "../../theme/theme";
import type { RebuildNote } from "../dataPage/dataApi";
import { account } from "../dataPage/testFixtures";
import { SettingsPage } from "./SettingsPage";

// Settings against a stubbed API (in English, so the strings read as the locale file).

const s = en.settings;

type Account = ReturnType<typeof account>;

interface State {
  portfolios: { id: number; name: string; locale: "he" | "en"; role: "manage" | "view" }[];
  accounts: Account[];
  locale: "he" | "en";
  fail: Set<string>;
  /** While set, account changes wait for it: a save in flight. */
  hold: Promise<void> | null;
  /** While set, the notes before a rebuild wait for it. */
  holdNotes: Promise<void> | null;
  isLocal: boolean;
  /** What the rebuild job answers when polled (a started one is "pending" first). */
  rebuildJob: Record<string, unknown> | null;
  started: number;
  rebuildNotes: RebuildNote[];
  rebuildBackup: boolean;
  keys: { kind: string; set: boolean; updated_at: string | null; readable: boolean }[];
  members: Member[];
  invitations: { id: number; email: string; role: Member["role"] }[];
}

interface Member {
  user_id: number;
  email: string;
  name: string;
  role: "manage" | "view";
  signed_in: boolean;
  is_me: boolean;
}

let state: State;
const patches: { path: string; body: unknown }[] = [];
const keyPuts: { kind: string; body: Record<string, string> }[] = [];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function serve() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      const key = `${request.method} ${path}`;
      if (state.fail.has(key)) return json({ code: "read_only", message: "", details: {} }, 409);
      if (path.startsWith("/api/me/keys")) {
        const kind = path.split("/")[4] ?? "";
        if (request.method === "PUT") {
          const body = (await request.json()) as Record<string, string>;
          keyPuts.push({ kind, body });
          if (body.query_id === "bad") {
            return json(
              { code: "invalid_keys", message: "", details: { field: "query_id", reason: "x" } },
              422,
            );
          }
          state.keys = state.keys.map((k) =>
            k.kind === kind
              ? { ...k, set: true, readable: true, updated_at: "2026-12-05T10:00:00Z" }
              : k,
          );
          return json(state.keys.find((k) => k.kind === kind));
        }
        if (request.method === "DELETE") {
          state.keys = state.keys.map((k) =>
            k.kind === kind ? { ...k, set: false, updated_at: null } : k,
          );
          return new Response(null, { status: 204 });
        }
        return json(state.keys);
      }
      const invitation = /^\/api\/portfolios\/1\/invitations(?:\/(\d+))?$/.exec(path);
      if (invitation) return invitations(request, Number(invitation[1]));
      const member = /^\/api\/portfolios\/(\d+)\/members(?:\/(\d+))?$/.exec(path);
      if (member) return members(request, member[2] ? Number(member[2]) : null);
      if (request.method === "POST" && path === "/api/admin/rebuild") {
        state.started += 1;
        return json(rebuildOut("pending"), 202);
      }
      if (key === "POST /api/auth/logout-all") {
        sent.push({ method: request.method, path, body: null });
        return new Response(null, { status: 204 });
      }
      if (path === "/api/marketdata/jobs") return json(state.rebuildJob ? [state.rebuildJob] : []);
      if (path === "/api/marketdata/jobs/7") return json(state.rebuildJob ?? rebuildOut("pending"));
      if (request.method === "PATCH") {
        const body = (await request.json()) as Record<string, unknown>;
        patches.push({ path, body });
        if (path === "/api/me") {
          state.locale = body.locale as "he" | "en";
          return json(me());
        }
        if (state.hold) await state.hold;
        const id = Number(path.split("/").pop());
        state.accounts = state.accounts.map((a) => (a.id === id ? patched(a, body) : a));
        return json(state.accounts.find((a) => a.id === id));
      }
      if (path === "/api/health/rebuild" && state.holdNotes) await state.holdNotes;
      const routes: Record<string, unknown> = {
        "/api/portfolios": state.portfolios,
        "/api/me": me(),
        "/api/accounts": state.accounts,
        "/api/feedback/mine": { feedback: [], errors: [] },
        "/api/settings": {
          version: "0.1.0",
          data_dir: "/tmp/tik-data",
          read_only: false,
          cpi_convention: "known",
          rebuild_backup: state.rebuildBackup,
        },
        "/api/health/rebuild": state.rebuildNotes,
      };
      return path in routes ? json(routes[path]) : json({ code: "not_found" }, 404);
    }),
  );
}

const sent: { method: string; path: string; body: unknown }[] = [];

async function members(request: Request, userId: number | null): Promise<Response> {
  const body: unknown =
    request.method === "GET" || request.method === "DELETE" ? null : await request.json();
  sent.push({ method: request.method, path: new URL(request.url).pathname, body });
  if (request.method === "GET") return json(state.members);
  const manager = state.members.filter((m) => m.role === "manage");
  const target = state.members.find((m) => m.user_id === userId);
  const refuse = target?.role === "manage" && manager.length === 1;
  if (refuse && (request.method === "DELETE" || (body as { role: string }).role === "view"))
    return json({ code: "last_manager", message: "", details: {} }, 409);
  if (request.method === "DELETE")
    state.members = state.members.filter((m) => m.user_id !== userId);
  else if (target) target.role = (body as { role: Member["role"] }).role;
  return new Response(null, { status: 204 });
}

async function invitations(request: Request, id: number): Promise<Response> {
  const body: unknown = request.method === "POST" ? await request.json() : null;
  sent.push({ method: request.method, path: new URL(request.url).pathname, body });
  if (request.method === "GET") return json(state.invitations);
  if (request.method === "DELETE") {
    const found = state.invitations.some((i) => i.id === id);
    state.invitations = state.invitations.filter((i) => i.id !== id);
    if (!found) return json({ code: "invitation_not_found", message: "", details: {} }, 404);
    return new Response(null, { status: 204 });
  }
  const { email, role } = body as { email: string; role: Member["role"] };
  if (state.members.some((m) => m.email === email.toLowerCase()))
    return json({ code: "already_member", message: "", details: {} }, 409);
  state.invitations.push({ id: 20 + state.invitations.length, email: email.toLowerCase(), role });
  return new Response(null, { status: 204 });
}

function me() {
  return {
    id: 1,
    email: "local@tik.invalid",
    name: "local",
    locale: state.locale,
    is_local: state.isLocal,
    is_admin: state.isLocal,
  };
}

function rebuildOut(status: string, over: Record<string, unknown> = {}) {
  return {
    id: 7,
    kind: "rebuild",
    status,
    created_at: "2026-11-21T10:00:00Z",
    started_at: null,
    finished_at: null,
    lines: [],
    results: [],
    error: null,
    import_id: null,
    error_code: null,
    error_names: [],
    saved: false,
    rebuild: null,
    rebuild_progress: null,
    ...over,
  };
}

/** What the server would answer: a null puts the account's default back. */
function patched(a: Account, body: Record<string, unknown>): Account {
  const out = { ...a };
  if ("display_name" in body) out.display_name = body.display_name as string;
  if ("portfolio_group" in body) {
    out.group = (body.portfolio_group as Account["group"] | null) ?? "investments";
    out.group_is_default = body.portfolio_group === null;
  }
  if ("report_cadence" in body) {
    out.cadence = (body.report_cadence as Account["cadence"] | null) ?? "monthly";
    out.cadence_is_default = body.report_cadence === null;
  }
  if ("auto_save_fetches" in body) out.auto_save_fetches = body.auto_save_fetches as boolean;
  return out;
}

function SwitchTo({ id }: { id: number }) {
  const { choose } = usePortfolio();
  return (
    <button
      type="button"
      onClick={() => {
        choose(id);
      }}
    >
      switch
    </button>
  );
}

function renderPage() {
  window.localStorage.setItem("tik-language", "en");
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  render(
    <Providers queryClient={client} env="test">
      <SwitchTo id={2} />
      <SettingsPage />
    </Providers>,
  );
}

beforeEach(() => {
  patches.length = 0;
  keyPuts.length = 0;
  state = {
    portfolios: [{ id: 1, name: "Mine", locale: "en", role: "manage" }],
    accounts: [
      account(1, { display_name: "Bank" }),
      account(2, {
        display_name: "Crypto",
        institution: "kraken",
        cadence: "on_fetch",
        auto_save_fetches: true,
      }),
    ],
    locale: "en",
    fail: new Set(),
    hold: null,
    holdNotes: null,
    isLocal: true,
    rebuildJob: null,
    started: 0,
    rebuildNotes: [],
    rebuildBackup: true,
    keys: [
      { kind: "kraken", set: false, updated_at: null, readable: true },
      { kind: "ibkr", set: true, updated_at: "2026-11-30T09:00:00Z", readable: true },
    ],
    members: [],
    invitations: [],
  };
  sent.length = 0;
  serve();
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
});

describe("Settings", () => {
  it("saves the language to the user and the theme to this browser", async () => {
    renderPage();
    const english = await screen.findByRole("button", { name: "English" });
    expect(english).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(screen.getByRole("button", { name: s.themes.dark }));
    expect(window.localStorage.getItem(COLOR_SCHEME_KEY)).toBe("dark");

    fireEvent.click(screen.getByRole("button", { name: "עברית" }));
    await waitFor(() => {
      expect(patches).toContainEqual({ path: "/api/me", body: { locale: "he" } });
    });
    await waitFor(() => {
      expect(document.documentElement.dir).toBe("rtl");
    });
  });

  it("explains auto", async () => {
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: s.themes.auto }));
    expect(screen.getByRole("button", { name: s.themes.auto })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByText(s.autoNote)).toBeInTheDocument();
  });

  it("marks an IRA next to its kind, and no other account", async () => {
    state.accounts = [
      account(1, { display_name: "Managed", account_kind: "gemel" }),
      account(2, { display_name: "Own picks", account_kind: "hishtalmut", is_ira: true }),
    ];
    renderPage();
    const badge = await screen.findByText(en.analytics.ira);
    const row = badge.closest("li");
    expect(row).toHaveTextContent("Own picks");
    expect(row).toHaveTextContent(`${en.data.kinds.hishtalmut}${en.analytics.ira}`);
  });

  it("renames an account", async () => {
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Rename Bank" }));
    const field = screen.getByRole("textbox", { name: "New name for Bank" });
    await waitFor(() => {
      expect(field).toHaveFocus();
    });
    fireEvent.change(field, { target: { value: "  Savings " } });
    fireEvent.click(screen.getByRole("button", { name: s.save }));
    expect(await screen.findByText("Savings")).toBeInTheDocument();
    expect(patches).toEqual([{ path: "/api/accounts/1", body: { display_name: "Savings" } }]);

    // Unchanged or cancelled: nothing is sent.
    fireEvent.click(screen.getByRole("button", { name: "Rename Savings" }));
    fireEvent.click(screen.getByRole("button", { name: s.save }));
    fireEvent.click(screen.getByRole("button", { name: "Rename Savings" }));
    fireEvent.click(screen.getByRole("button", { name: s.cancel }));
    expect(patches).toHaveLength(1);
  });

  it("switches saving fetched reports automatically, for an account tik fetches only", async () => {
    renderPage();
    const toggle = await screen.findByRole("switch", {
      name: "Save fetched reports for Crypto automatically when they only add rows",
    });
    expect(screen.getAllByRole("switch", { name: /Save fetched reports/ })).toHaveLength(1);
    expect(toggle).toBeChecked();
    fireEvent.click(toggle);
    await waitFor(() => {
      expect(toggle).not.toBeChecked();
    });
    expect(patches).toEqual([{ path: "/api/accounts/2", body: { auto_save_fetches: false } }]);
  });

  it("shows a viewer whether fetched reports are saved automatically, with no switch", async () => {
    state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
    renderPage();
    const line = await screen.findByText(s.autoSave, { exact: false });
    expect(line).toHaveTextContent(`${s.autoSave}: ${s.autoSaveOn}`);
    expect(screen.queryByRole("switch", { name: /Save fetched reports/ })).toBeNull();
  });

  it("sets the expected report by hand and back to detected", async () => {
    renderPage();
    const list = await screen.findByRole("list");
    const [bank, crypto] = within(list).getAllByRole("listitem");
    if (!bank || !crypto) throw new Error("no rows");
    expect(within(bank).getByText(s.cadenceDetected)).toBeInTheDocument();
    // A fetched source has no report to choose.
    expect(within(crypto).getByText(en.data.cadence.on_fetch)).toBeInTheDocument();
    expect(within(crypto).queryByRole("button", { name: /Change the expected/ })).toBeNull();

    fireEvent.click(
      within(bank).getByRole("button", { name: "Change the expected report for Bank" }),
    );
    const select = within(bank).getByRole("combobox", { name: "Expected report for Bank" });
    await waitFor(() => {
      expect(select).toHaveFocus();
    });
    fireEvent.change(select, { target: { value: "quarterly" } });
    await waitFor(() => {
      expect(patches).toContainEqual({
        path: "/api/accounts/1",
        body: { report_cadence: "quarterly" },
      });
    });
    fireEvent.change(select, { target: { value: "yearly" } });
    await waitFor(() => {
      expect(patches.at(-1)?.body).toEqual({ report_cadence: "yearly" });
    });
    fireEvent.click(within(bank).getByRole("button", { name: s.done }));
    expect(await within(bank).findByText(s.cadenceSet)).toBeInTheDocument();
    expect(await within(bank).findByText(en.data.cadence.yearly)).toBeInTheDocument();
    fireEvent.click(
      within(bank).getByRole("button", {
        name: "Return the expected report for Bank to the detected one",
      }),
    );
    expect(await within(bank).findByText(s.cadenceDetected)).toBeInTheDocument();
    expect(patches.at(-1)).toEqual({ path: "/api/accounts/1", body: { report_cadence: null } });
  });

  it("moves an account to another group and back to its default", async () => {
    renderPage();
    const select = await screen.findByRole("combobox", { name: "Group for Bank" });
    fireEvent.change(select, { target: { value: "retirement" } });
    const reset = await screen.findByRole("button", {
      name: "Return Bank to its default group",
    });
    expect(patches).toContainEqual({
      path: "/api/accounts/1",
      body: { portfolio_group: "retirement" },
    });
    fireEvent.click(reset);
    await waitFor(() => {
      expect(patches.at(-1)).toEqual({ path: "/api/accounts/1", body: { portfolio_group: null } });
    });
  });

  it("still offers the real estate group for a property moved out of it", async () => {
    state.accounts = state.accounts.map((a) =>
      a.id === 1
        ? { ...a, institution: "manual", account_kind: "property", group: "investments" }
        : a,
    );
    renderPage();
    const group = await screen.findByRole("combobox", { name: "Group for Bank" });
    expect(within(group).getByText(s.groups.real_estate)).toBeInTheDocument();
  });

  it("offers the real estate group for a property, which expects no report", async () => {
    state.accounts = state.accounts.map((a) =>
      a.id === 1
        ? { ...a, institution: "manual", account_kind: "property", group: "real_estate" }
        : a,
    );
    renderPage();
    const group = await screen.findByRole("combobox", { name: "Group for Bank" });
    expect(group).toHaveValue("real_estate");
    const cadence = { name: "Change the expected report for Bank" };
    expect(screen.queryByRole("button", cadence)).not.toBeInTheDocument();
    // No other account is offered a group that holds only properties.
    const other = screen.getAllByRole("combobox", { name: /^Group for/ }).find((g) => g !== group);
    expect(within(other as HTMLElement).queryByText(s.groups.real_estate)).toBeNull();
  });

  it("waits while a change is saved", async () => {
    let release = () => {};
    state.hold = new Promise((resolve) => {
      release = resolve;
    });
    renderPage();
    const group = await screen.findByRole("combobox", { name: "Group for Bank" });
    fireEvent.change(group, { target: { value: "retirement" } });
    await waitFor(() => {
      expect(group).toBeDisabled();
    });
    expect(
      screen.getByRole("button", { name: "Change the expected report for Bank" }),
    ).toBeDisabled();
    release();
    await waitFor(() => {
      expect(group).toBeEnabled();
    });
  });

  it("drops a half-typed rename when the portfolio changes", async () => {
    state.portfolios = [
      { id: 1, name: "Mine", locale: "en", role: "manage" },
      { id: 2, name: "Second portfolio", locale: "en", role: "manage" },
    ];
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Rename Bank" }));
    fireEvent.change(screen.getByRole("textbox", { name: "New name for Bank" }), {
      target: { value: "Half typ" },
    });
    fireEvent.click(screen.getByRole("button", { name: "switch" }));
    expect(await screen.findByRole("button", { name: "Rename Bank" })).toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "New name for Bank" })).toBeNull();
    expect(patches).toHaveLength(0);
  });

  it("says when a change can't be saved", async () => {
    state.fail.add("PATCH /api/accounts/1");
    renderPage();
    fireEvent.change(await screen.findByRole("combobox", { name: "Group for Bank" }), {
      target: { value: "retirement" },
    });
    expect(await screen.findByRole("alert")).toHaveTextContent(en.data.errors.read_only);
  });

  it("shows a viewer the accounts without the controls", async () => {
    state.portfolios = [{ id: 1, name: "Second portfolio", locale: "en", role: "view" }];
    renderPage();
    expect(await screen.findByText(s.viewerNote)).toBeInTheDocument();
    expect(await screen.findByText("Bank")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Rename/ })).toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.queryByRole("button", { name: /Change the expected/ })).toBeNull();
    // Their own display still changes.
    expect(screen.getByRole("button", { name: "English" })).toBeEnabled();
  });

  it("shows the app's settings read only, and what comes later", async () => {
    renderPage();
    expect(await screen.findByText("/tmp/tik-data")).toBeInTheDocument();
    expect(screen.getByText(s.cpiConventions.known)).toBeInTheDocument();
    expect(screen.getByText(s.readWrite)).toBeInTheDocument();
    expect(screen.getByText(s.coming)).toBeInTheDocument();
    // Members are for a hosted tik only.
    expect(screen.queryByText(/members/i)).toBeNull();
  });

  it("says what to do with no portfolio or no accounts", async () => {
    state.portfolios = [];
    renderPage();
    expect(await screen.findByText(en.home.noPortfolio)).toBeInTheDocument();
  });

  it("says where accounts come from when there are none", async () => {
    state.accounts = [];
    renderPage();
    expect(await screen.findByText(s.noAccounts)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: s.toData })).toHaveAttribute("href", "#/data");
  });

  it("shows errors with a retry", async () => {
    state.fail.add("GET /api/settings");
    state.fail.add("GET /api/accounts");
    renderPage();
    await waitFor(() => {
      expect(screen.getAllByRole("button", { name: en.errors.retry })).toHaveLength(2);
    });
  });

  describe("rebuild from your files", () => {
    const r = en.settings.rebuild;

    it("asks first, then runs and shows what it did", async () => {
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: r.button }));
      expect(screen.getByText(r.confirm)).toBeInTheDocument();
      expect(state.started).toBe(0);
      // Cancelling sends nothing.
      fireEvent.click(screen.getByRole("button", { name: en.settings.cancel }));
      expect(state.started).toBe(0);

      fireEvent.click(screen.getByRole("button", { name: r.button }));
      state.rebuildJob = rebuildOut("running");
      fireEvent.click(screen.getByRole("button", { name: r.confirmYes }));
      expect(await screen.findByText(r.active)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: r.running })).toBeInTheDocument();
      expect(state.started).toBe(1);

      state.rebuildJob = rebuildOut("succeeded", {
        finished_at: "2026-11-21T10:01:00Z",
        rebuild: {
          imports_replayed: 9,
          answers_reapplied: 5,
          answers_dropped: 1,
          maya_files: 1,
          held_kept: 0,
          securities_merged: 2,
          corrections_left_out: 3,
        },
      });
      expect(await screen.findByText(r.done, {}, { timeout: 4000 })).toBeInTheDocument();
      expect(screen.getByText("9 reports read again")).toBeInTheDocument();
      expect(screen.getByText("1 price file read again")).toBeInTheDocument();
      expect(screen.getByText("5 answers of yours kept")).toBeInTheDocument();
      expect(screen.getByText(/1 answer no longer fits its row/)).toBeInTheDocument();
      expect(
        screen.getByText(/2 securities have no transactions or holdings of their own now/),
      ).toBeInTheDocument();
      expect(screen.getByText(/3 rows entered by hand fall inside a report/)).toBeInTheDocument();
      expect(screen.queryByText(/waiting for your answer/)).toBeNull();
    });

    it("shows what to look at before the button is pressed", async () => {
      state.rebuildNotes = [
        {
          level: "warning",
          code: "raw_file_missing",
          params: { file: "march.xlsx", account: "Bank" },
          text: "x",
        },
      ];
      renderPage();
      const list = await screen.findByRole("region", { name: r.before });
      expect(list).toHaveTextContent("The report file march.xlsx (Bank) is missing");
      expect(list).toHaveTextContent("on the Data page");
      expect(list).toHaveTextContent(r.beforeNote);
      // It never blocks the button.
      fireEvent.click(screen.getByRole("button", { name: r.button }));
      expect(screen.getByRole("button", { name: r.confirmYes })).toBeEnabled();
      expect(screen.getByRole("region", { name: r.before })).toBeInTheDocument();
    });

    it("shows nothing extra without notes, and says when they couldn't be read", async () => {
      renderPage();
      const card = await screen.findByRole("region", { name: r.title });
      await screen.findByText(r.noteBackup);
      expect(screen.queryByText(r.before)).toBeNull();
      expect(within(card).queryByRole("button", { name: en.errors.retry })).toBeNull();
      cleanup();
      state.fail.add("GET /api/health/rebuild");
      renderPage();
      const failed = await screen.findByRole("region", { name: r.title });
      const retry = await within(failed).findByRole("button", { name: en.errors.retry });
      state.fail.clear();
      state.rebuildNotes = [
        { level: "warning", code: "brand_new_code", params: {}, text: "English fallback" },
      ];
      fireEvent.click(retry);
      expect(await screen.findByText("English fallback")).toBeInTheDocument();
    });

    it("shows that the notes are on their way, without blocking the button", async () => {
      let release = () => {};
      state.holdNotes = new Promise((resolve) => {
        release = resolve;
      });
      renderPage();
      const card = await screen.findByRole("region", { name: r.title });
      expect(within(card).getByLabelText(en.app.loading)).toBeInTheDocument();
      expect(within(card).getByRole("button", { name: r.button })).toBeEnabled();
      release();
      await waitFor(() => {
        expect(within(card).queryByLabelText(en.app.loading)).toBeNull();
      });
      expect(within(card).queryByText(r.before)).toBeNull();
    });

    it("promises a backup only where the rebuild takes one", async () => {
      renderPage();
      expect(await screen.findByText(r.noteBackup)).toBeInTheDocument();
      cleanup();
      state.rebuildBackup = false;
      renderPage();
      expect(await screen.findByText(r.note)).toBeInTheDocument();
      await screen.findByText("0.1.0"); // the app's settings have arrived
      expect(screen.queryByText(r.noteBackup)).toBeNull();
      expect(r.note).not.toMatch(/backup/i);
      expect(r.note).toContain("if anything fails nothing changes");
    });

    it("says a failure changed nothing", async () => {
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: r.button }));
      state.rebuildJob = rebuildOut("failed", {
        error: "import 3: broken",
        error_code: "rebuild_failed",
      });
      fireEvent.click(screen.getByRole("button", { name: r.confirmYes }));
      expect(await screen.findByText(r.failed, {}, { timeout: 4000 })).toBeInTheDocument();
      expect(screen.queryByText(r.done)).toBeNull();
    });

    it("explains a refusal, and a start that is turned down", async () => {
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: r.button }));
      state.rebuildJob = rebuildOut("failed", {
        error_code: "rebuild_refused",
        problems: [
          { code: "file_missing", file: "march.xlsx" },
          { code: "price_file", file: null },
          ...Array.from({ length: 5 }, () => ({ code: "job_running", file: null })),
        ],
      });
      fireEvent.click(screen.getByRole("button", { name: r.confirmYes }));
      expect(await screen.findByText(r.refused, {}, { timeout: 4000 })).toBeInTheDocument();
      expect(screen.getByText(/march\.xlsx is missing/)).toBeInTheDocument();
      expect(screen.getByText(r.problems.price_file)).toBeInTheDocument();
      expect(screen.getByText("And 2 more problems.")).toBeInTheDocument();
      expect(screen.getByRole("link", { name: r.toData })).toHaveAttribute("href", "#/data");

      state.fail.add("POST /api/admin/rebuild");
      fireEvent.click(screen.getByRole("button", { name: r.button }));
      fireEvent.click(screen.getByRole("button", { name: r.confirmYes }));
      expect(await screen.findByText(en.data.errors.read_only)).toBeInTheDocument();
    });

    it("follows a rebuild that is already running", async () => {
      state.rebuildJob = rebuildOut("running");
      renderPage();
      expect(await screen.findByText(r.active)).toBeInTheDocument();
    });

    it("shows how far a running rebuild is, also on a page opened meanwhile", async () => {
      state.rebuildJob = rebuildOut("running", { rebuild_progress: { done: 120, total: 400 } });
      renderPage();
      expect(await screen.findByText("120 of 400 files read.")).toBeInTheDocument();
      expect(screen.getByText(r.active)).toBeInTheDocument();
      state.rebuildJob = rebuildOut("running", { rebuild_progress: { done: 400, total: 400 } });
      expect(await screen.findByText(r.finishing, {}, { timeout: 4000 })).toBeInTheDocument();
      expect(screen.queryByText(/files read\./)).toBeNull();
    });

    it("says only that it is rebuilding when there is no count", async () => {
      state.rebuildJob = rebuildOut("running", { rebuild_progress: null });
      renderPage();
      expect(await screen.findByText(r.active)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: r.running })).toBeInTheDocument();
      expect(screen.queryByText(/files read\./)).toBeNull();
      expect(screen.queryByText(r.finishing)).toBeNull();
    });

    it("is hidden for a viewer and for anyone but the local user", async () => {
      state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
      renderPage();
      await screen.findByText(en.settings.viewerNote);
      expect(screen.queryByText(r.title)).toBeNull();
      cleanup();
      state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "manage" }];
      state.isLocal = false;
      renderPage();
      await screen.findByText("Bank");
      expect(screen.queryByText(r.title)).toBeNull();
    });

    it("has wording in Hebrew too", async () => {
      const he = (await import("../../i18n/he.json")).default.settings.rebuild;
      const base = (o: object) =>
        [...new Set(Object.keys(o).map((k) => k.replace(/_(one|two|other)$/, "")))].sort();
      expect(base(he)).toEqual(base(r));
      expect(base(he.problems)).toEqual(base(r.problems));
    });
  });

  describe("connections", () => {
    const c = en.settings.connections;

    it("is hidden locally, where the keys are in .env", async () => {
      renderPage();
      await screen.findByText("Bank");
      expect(screen.queryByText(c.title)).toBeNull();
    });

    it("shows what is set without any key, and saves keys in password fields", async () => {
      state.isLocal = false;
      renderPage();
      await screen.findByText(c.title);
      expect(await screen.findByText(c.notSet)).toBeInTheDocument();
      expect(screen.getByText(/Keys saved/)).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: `${c.add}: Kraken` }));
      const apiKey = screen.getByLabelText(c.fields.api_key);
      expect(apiKey).toHaveAttribute("type", "password");
      fireEvent.change(apiKey, { target: { value: "AAA" } });
      fireEvent.change(screen.getByLabelText(c.fields.private_key), { target: { value: "QkJC" } });
      fireEvent.click(screen.getByRole("button", { name: c.save }));
      await waitFor(() => {
        expect(keyPuts).toEqual([
          { kind: "kraken", body: { api_key: "AAA", private_key: "QkJC" } },
        ]);
      });
      await waitFor(() => {
        expect(screen.queryByLabelText(c.fields.api_key)).toBeNull();
      });
      expect(screen.queryByText("AAA")).toBeNull(); // never shown back
      expect(screen.queryByText(c.notSet)).toBeNull();
    });

    it("says which field is wrong and keeps the form open", async () => {
      state.isLocal = false;
      renderPage();
      fireEvent.click(
        await screen.findByRole("button", { name: `${c.replace}: Interactive Brokers` }),
      );
      fireEvent.change(screen.getByLabelText(c.fields.flex_token), { target: { value: "T" } });
      fireEvent.change(screen.getByLabelText(c.fields.query_id), { target: { value: "bad" } });
      fireEvent.click(screen.getByRole("button", { name: c.save }));
      expect(await screen.findByText(/Query ID/)).toBeInTheDocument();
      expect(screen.getByLabelText(c.fields.query_id)).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: c.cancel }));
      expect(screen.queryByLabelText(c.fields.query_id)).toBeNull();
    });

    it("removes keys after a confirmation", async () => {
      state.isLocal = false;
      renderPage();
      fireEvent.click(
        await screen.findByRole("button", { name: `${c.remove}: Interactive Brokers` }),
      );
      fireEvent.click(screen.getByRole("button", { name: c.remove }));
      await waitFor(() => {
        expect(state.keys.find((k) => k.kind === "ibkr")?.set).toBe(false);
      });
    });

    it("says when saved keys can't be read", async () => {
      state.isLocal = false;
      state.keys = state.keys.map((k) => ({ ...k, readable: k.kind !== "ibkr" }));
      renderPage();
      expect(await screen.findByText(new RegExp(c.unreadable))).toBeInTheDocument();
    });

    it("has wording in Hebrew too", async () => {
      const he = (await import("../../i18n/he.json")).default.settings.connections;
      const names = (o: object) => Object.keys(o).sort();
      expect(names(he)).toEqual(names(c));
      expect(names(he.fields)).toEqual(names(c.fields));
      expect(names(he.errors)).toEqual(names(c.errors));
    });
  });

  describe("members", () => {
    const m = en.settings.members;
    beforeEach(() => {
      state.isLocal = false;
      state.members = [
        {
          user_id: 1,
          email: "boss@example.com",
          name: "Boss Example",
          role: "manage",
          signed_in: true,
          is_me: true,
        },
        {
          user_id: 2,
          email: "noa@example.com",
          name: "noa",
          role: "view",
          signed_in: false,
          is_me: false,
        },
      ];
    });

    it("lists who may open the portfolio, and who hasn't signed in yet", async () => {
      renderPage();
      expect(await screen.findByText("Boss Example")).toBeInTheDocument();
      expect(screen.getByText("boss@example.com")).toBeInTheDocument();
      expect(screen.getByText(new RegExp(`· ${m.you}`))).toBeInTheDocument();
      expect(screen.getByText(new RegExp(m.notSignedIn))).toBeInTheDocument();
      expect(screen.getByRole("combobox", { name: "What noa may do" })).toHaveValue("view");
      expect(screen.getByText(m.inviteNote)).toBeInTheDocument();
      expect(screen.queryByText(m.viewerNote)).toBeNull();
    });

    it("invites someone by email with a role, and shows them as invited", async () => {
      renderPage();
      fireEvent.change(await screen.findByLabelText(m.email), {
        target: { value: " Dan@Example.com " },
      });
      fireEvent.change(screen.getByLabelText(m.newRole), { target: { value: "manage" } });
      fireEvent.click(screen.getByRole("button", { name: m.inviteButton }));
      const row = (await screen.findByText("dan@example.com")).closest("li");
      if (!row) throw new Error("no row");
      expect(within(row).getByText(m.invited)).toBeInTheDocument();
      expect(within(row).getByText(m.roles.manage)).toBeInTheDocument();
      expect(within(row).queryByText(new RegExp(m.notSignedIn))).toBeNull();
      expect(sent).toContainEqual({
        method: "POST",
        path: "/api/portfolios/1/invitations",
        body: { email: "Dan@Example.com", role: "manage" },
      });
      expect(screen.getByLabelText(m.email)).toHaveValue("");
    });

    it("says when the person is already a member", async () => {
      renderPage();
      fireEvent.change(await screen.findByLabelText(m.email), {
        target: { value: "noa@example.com" },
      });
      fireEvent.click(screen.getByRole("button", { name: m.inviteButton }));
      expect(await screen.findByText(m.errors.already_member)).toBeInTheDocument();
    });

    it("shows someone who accepted meanwhile as a member when inviting them again", async () => {
      state.invitations = [{ id: 20, email: "dan@example.com", role: "view" }];
      renderPage();
      const cancel = { name: "Cancel the invitation to dan@example.com" };
      expect(await screen.findByRole("button", cancel)).toBeInTheDocument();
      expect(await screen.findByText("noa@example.com")).toBeInTheDocument();
      // Dan accepts while the page is open.
      state.invitations = [];
      state.members = [
        ...state.members,
        {
          user_id: 3,
          email: "dan@example.com",
          name: "Dan Example",
          role: "view",
          signed_in: true,
          is_me: false,
        },
      ];
      const reads = () =>
        sent.filter((r) => r.method === "GET" && r.path === "/api/portfolios/1/members").length;
      const before = reads();
      fireEvent.change(screen.getByLabelText(m.email), { target: { value: "dan@example.com" } });
      fireEvent.click(screen.getByRole("button", { name: m.inviteButton }));
      expect(await screen.findByText(m.errors.already_member)).toBeInTheDocument();
      expect(await screen.findByText("Dan Example")).toBeInTheDocument();
      expect(reads()).toBeGreaterThan(before);
      await waitFor(() => {
        expect(screen.queryByRole("button", cancel)).toBeNull();
      });
    });

    it("cancels an invitation, and says so when it was answered meanwhile", async () => {
      state.invitations = [
        { id: 20, email: "dan@example.com", role: "view" },
        { id: 21, email: "eli@example.com", role: "view" },
      ];
      renderPage();
      fireEvent.click(
        await screen.findByRole("button", { name: "Cancel the invitation to dan@example.com" }),
      );
      await waitFor(() => {
        expect(screen.queryByText("dan@example.com")).toBeNull();
      });
      state.invitations = [];
      fireEvent.click(
        screen.getByRole("button", { name: "Cancel the invitation to eli@example.com" }),
      );
      expect(await screen.findByText(m.errors.invitation_not_found)).toBeInTheDocument();
      await waitFor(() => {
        expect(screen.queryByText("eli@example.com")).toBeNull();
      });
    });

    it("offers a retry when the invitations can't be read", async () => {
      state.fail.add("GET /api/portfolios/1/invitations");
      renderPage();
      expect(await screen.findByText("noa@example.com")).toBeInTheDocument();
      expect(await screen.findByRole("button", { name: en.errors.retry })).toBeInTheDocument();
    });

    it("changes a role", async () => {
      renderPage();
      fireEvent.change(await screen.findByRole("combobox", { name: "What noa may do" }), {
        target: { value: "manage" },
      });
      await waitFor(() => {
        expect(sent).toContainEqual({
          method: "PATCH",
          path: "/api/portfolios/1/members/2",
          body: { role: "manage" },
        });
      });
      await waitFor(() => {
        expect(screen.getByRole("combobox", { name: "What noa may do" })).toHaveValue("manage");
      });
    });

    it("asks before removing, in the page, then removes", async () => {
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "Remove noa" }));
      expect(screen.getByText(m.confirm.replace("{{name}}", "noa"))).toBeInTheDocument();
      expect(sent.some((r) => r.method === "DELETE")).toBe(false);
      fireEvent.click(screen.getByRole("button", { name: m.confirmYes }));
      await waitFor(() => {
        expect(screen.queryByText("noa@example.com")).toBeNull();
      });
      expect(sent).toContainEqual({
        method: "DELETE",
        path: "/api/portfolios/1/members/2",
        body: null,
      });
    });

    it("cancelling the confirm changes nothing", async () => {
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "Remove noa" }));
      fireEvent.click(screen.getByRole("button", { name: en.settings.cancel }));
      expect(screen.queryByText(m.confirmYes)).toBeNull();
      expect(sent.some((r) => r.method === "DELETE")).toBe(false);
    });

    it("says why the last manager can't step down or leave", async () => {
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "Remove Boss Example" }));
      expect(screen.getByText(m.confirmSelf)).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: m.confirmYes }));
      expect(await screen.findByText(m.errors.last_manager)).toBeInTheDocument();
      expect(screen.getByText("boss@example.com")).toBeInTheDocument();
    });

    it("asks before you make yourself a viewer", async () => {
      state.members = state.members.map((x) => ({ ...x, role: "manage" }));
      renderPage();
      fireEvent.change(await screen.findByRole("combobox", { name: "What Boss Example may do" }), {
        target: { value: "view" },
      });
      expect(screen.getByText(m.confirmDemoteSelf)).toBeInTheDocument();
      expect(sent.some((r) => r.method === "PATCH")).toBe(false);
      fireEvent.click(screen.getByRole("button", { name: m.confirmDemoteYes }));
      await waitFor(() => {
        expect(sent).toContainEqual({
          method: "PATCH",
          path: "/api/portfolios/1/members/1",
          body: { role: "view" },
        });
      });
    });

    it("words an invalid email itself and sends nothing", async () => {
      renderPage();
      fireEvent.change(await screen.findByLabelText(m.email), { target: { value: "nope" } });
      fireEvent.click(screen.getByRole("button", { name: m.inviteButton }));
      expect(await screen.findByText(m.errors.invalid_email)).toBeInTheDocument();
      expect(sent.some((r) => r.method === "POST")).toBe(false);
    });

    it("says when no one has access", async () => {
      state.members = [];
      renderPage();
      expect(await screen.findByText(m.empty)).toBeInTheDocument();
    });

    it("leaving the portfolio yourself removes you and drops it from the list", async () => {
      state.members = state.members.map((x) => ({ ...x, role: "manage" }));
      state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "manage" }];
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "Remove Boss Example" }));
      fireEvent.click(screen.getByRole("button", { name: m.confirmYes }));
      await waitFor(() => {
        expect(sent).toContainEqual({
          method: "DELETE",
          path: "/api/portfolios/1/members/1",
          body: null,
        });
      });
      // The portfolio list is asked for again, so the page moves on.
      await waitFor(() => {
        expect(
          (fetch as unknown as { mock: { calls: [Request][] } }).mock.calls.filter(
            ([r]) => new URL(r.url).pathname === "/api/portfolios",
          ).length,
        ).toBeGreaterThan(1);
      });
    });

    it("shows a viewer the list without the controls", async () => {
      state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
      state.invitations = [{ id: 20, email: "dan@example.com", role: "manage" }];
      renderPage();
      expect(await screen.findByText(m.viewerNote)).toBeInTheDocument();
      expect(await screen.findByText("dan@example.com")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /^Cancel the invitation/ })).toBeNull();
      expect(await screen.findByText("noa@example.com")).toBeInTheDocument();
      expect(screen.queryByLabelText(m.email)).toBeNull();
      expect(screen.queryByRole("button", { name: /^Remove (noa|Boss)/ })).toBeNull();
      expect(screen.queryByRole("combobox", { name: "What noa may do" })).toBeNull();
      expect(screen.getByText(m.roles.view)).toBeInTheDocument();
    });

    it("is hidden locally and asks for nothing", async () => {
      state.isLocal = true;
      renderPage();
      await screen.findByText("Bank");
      expect(screen.queryByText(m.title)).toBeNull();
      expect(sent).toEqual([]);
    });

    it("has wording in Hebrew too", async () => {
      const he = (await import("../../i18n/he.json")).default.settings.members;
      expect(Object.keys(he).sort()).toEqual(Object.keys(m).sort());
      expect(Object.keys(he.errors).sort()).toEqual(Object.keys(m.errors).sort());
    });
  });

  describe("signing out on all devices", () => {
    const o = s.signOutAll;
    const ended = () => sent.filter((r) => r.path === "/api/auth/logout-all");

    it("asks first, then ends every session and loads the app again", async () => {
      state.isLocal = false;
      const assign = vi.fn();
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: o.action }));
      expect(screen.getByText(o.confirm)).toBeInTheDocument();
      fireEvent.click(within(screen.getByRole("alert")).getByRole("button", { name: s.cancel }));
      expect(screen.queryByText(o.confirm)).toBeNull();
      expect(ended()).toEqual([]);

      fireEvent.click(screen.getByRole("button", { name: o.action }));
      vi.stubGlobal("location", { assign, hash: "", search: "", pathname: "/" });
      fireEvent.click(screen.getByRole("button", { name: o.confirmYes }));
      await waitFor(() => {
        expect(assign).toHaveBeenCalledWith("/");
      });
      expect(ended()).toHaveLength(1);
    });

    it("stays on the page and says so when it fails", async () => {
      state.isLocal = false;
      state.fail.add("POST /api/auth/logout-all");
      const assign = vi.fn();
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: o.action }));
      vi.stubGlobal("location", { assign, hash: "", search: "", pathname: "/" });
      fireEvent.click(screen.getByRole("button", { name: o.confirmYes }));
      expect(await screen.findByText(en.data.errors.read_only)).toBeInTheDocument();
      expect(assign).not.toHaveBeenCalled();
      expect(screen.getByRole("button", { name: o.action })).toBeInTheDocument();
    });

    it("isn't offered to the local user", async () => {
      renderPage();
      await screen.findByText("Bank");
      expect(screen.queryByText(o.title)).toBeNull();
    });
  });
});
