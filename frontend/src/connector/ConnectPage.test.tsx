import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import en from "../i18n/en.json";
import { renderWithProviders } from "../testing/fakeApi";
import { ConnectErrorPage, ConnectPage } from "./ConnectPage";
import { sendBack } from "./sendBack";

vi.mock("./sendBack", () => ({ sendBack: vi.fn() }));

// The consent page against a stubbed API (invented values, English).

const c = en.connector;
type Portfolio = {
  id: number;
  name: string;
  role: "manage" | "view";
  offered: string[];
  has_other_members: boolean;
};

const ALL = ["read", "details"];
const MANAGER = ["read", "details", "prepare", "settings"];

function consent(over: Record<string, unknown> = {}) {
  return {
    name: "Helper",
    host: "assistant.example",
    on_this_computer: false,
    asked: ["read"],
    portfolios: [
      { id: 1, name: "Mine", role: "manage", offered: MANAGER, has_other_members: false },
      { id: 2, name: "Shared", role: "view", offered: ALL, has_other_members: true },
    ] satisfies Portfolio[],
    demo: null,
    connections: [],
    full: false,
    ...over,
  };
}

function connection(
  id: number,
  portfolio: number | null,
  allowed: string[],
  agreed: string,
  used: string | null,
) {
  return { id, portfolio_id: portfolio, allowed, agreed_at: agreed, last_used_at: used };
}

let sent: { path: string; body: unknown }[];
let request: Response | (() => Response);
let answer: Response | null;

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function serve() {
  sent = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (req: Request) => {
      const path = new URL(req.url).pathname;
      if (path === "/api/portfolios")
        return json([
          { id: 1, name: "Mine", locale: "en", role: "manage", is_demo: false },
          { id: 2, name: "Shared", locale: "en", role: "view", is_demo: false },
        ]);
      if (path === "/api/me")
        return json({ id: 1, locale: "en", is_local: false, is_admin: false });
      if (path.startsWith("/api/connector/requests/")) {
        if (req.method === "GET")
          return typeof request === "function" ? request() : request.clone();
        sent.push({
          path,
          body: req.method === "POST" ? await req.json().catch(() => null) : null,
        });
        return answer ? answer.clone() : json({ address: "https://assistant.example/back?code=1" });
      }
      return json({ code: "not_found", message: "", details: {} }, 404);
    }),
  );
}

function fail(code: string, status = 404): Response {
  return json({ code, message: "", details: {} }, status);
}

async function open(body: unknown = consent()) {
  request = json(body);
  renderWithProviders(<ConnectPage requestKey="k1" />);
  await screen.findByText(c.consent.title);
}

const details = () => screen.getByRole("checkbox", { name: c.permissions.details.label });
const prepare = () => screen.getByRole("checkbox", { name: c.permissions.prepare.label });
const read = () => screen.getByRole("checkbox", { name: c.permissions.read.label });
const allow = () => screen.getByRole("button", { name: c.consent.allow });

describe("the consent page", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem("tik-language", "en");
    answer = null;
    serve();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.mocked(sendBack).mockClear();
    window.history.replaceState(null, "", "/");
  });

  it("names the assistant and the host, warns once and keeps read on", async () => {
    await open();
    expect(screen.getByText("Helper")).toBeInTheDocument();
    expect(screen.getByText("assistant.example").closest("bdi")).toHaveAttribute("dir", "ltr");
    expect(screen.getByText(c.consent.hostNote)).toBeInTheDocument();
    expect(screen.getByText(c.consent.shared)).toBeInTheDocument();
    expect(screen.queryByText(c.consent.computerWarning)).toBeNull();
    expect(read()).toBeChecked();
    expect(read()).toBeDisabled();
    expect(screen.getByText(c.permissions.read.line)).toBeInTheDocument();
  });

  it("warns about an address on this computer", async () => {
    await open(consent({ on_this_computer: true }));
    expect(screen.getByText(c.consent.computerWarning)).toBeInTheDocument();
  });

  it("never ticks full details, and sends only what is ticked", async () => {
    await open(consent({ asked: ["read", "details"] }));
    expect(details()).not.toBeChecked();
    expect(screen.getByText(c.consent.asked)).toBeInTheDocument();
    fireEvent.click(allow());
    await waitFor(() => {
      expect(sendBack).toHaveBeenCalledWith("https://assistant.example/back?code=1");
    });
    expect(sent).toEqual([
      {
        path: "/api/connector/requests/k1/agree",
        body: { portfolio_id: 1, allow: ["read"], renew: null },
      },
    ]);
    // After success nothing can be pressed again.
    expect(allow()).toBeDisabled();
    expect(screen.getByRole("button", { name: c.consent.decline })).toBeDisabled();
  });

  it("sends details when the person ticks it", async () => {
    await open();
    fireEvent.click(details());
    fireEvent.click(allow());
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toEqual({ portfolio_id: 1, allow: ["read", "details"], renew: null });
  });

  it("offers preparing, never ticked, and sends it when the person ticks it", async () => {
    await open(
      consent({
        asked: ["read", "prepare"],
        portfolios: [
          {
            id: 1,
            name: "Mine",
            role: "manage",
            offered: ["read", "details", "prepare", "settings"],
            has_other_members: false,
          },
        ],
      }),
    );
    const prepare = screen.getByRole("checkbox", { name: c.permissions.prepare.label });
    expect(prepare).not.toBeChecked();
    expect(screen.getByText(c.permissions.prepare.line)).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: c.permissions.settings.label })).not.toBeChecked();
    expect(screen.getByText(c.permissions.settings.line)).toBeInTheDocument();
    expect(screen.getByText(c.consent.asked)).toBeInTheDocument();
    fireEvent.click(prepare);
    fireEvent.click(allow());
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toEqual({ portfolio_id: 1, allow: ["read", "prepare"], renew: null });
  });

  it("starts preparing unticked for a connection that has it, and says so", async () => {
    await open(
      consent({
        connections: [connection(9, 1, ["read", "prepare"], "2026-12-01T10:00:00Z", null)],
      }),
    );
    expect(screen.getByText(c.consent.allowedNow)).toBeInTheDocument();
    expect(prepare()).not.toBeChecked();
    fireEvent.click(allow());
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toEqual({ portfolio_id: 1, allow: ["read"], renew: 9 });
  });

  it("doesn't offer preparing in a portfolio the person only views", async () => {
    await open();
    fireEvent.click(prepare());
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "2" } });
    expect(screen.queryByRole("checkbox", { name: c.permissions.prepare.label })).toBeNull();
    fireEvent.click(allow());
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toEqual({ portfolio_id: 2, allow: ["read"], renew: null });
  });

  it("starts details unticked again when the portfolio changes", async () => {
    await open();
    fireEvent.click(details());
    expect(details()).toBeChecked();
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "2" } });
    expect(details()).not.toBeChecked();
    fireEvent.click(allow());
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toEqual({ portfolio_id: 2, allow: ["read"], renew: null });
  });

  it("words the line by role and by other members", async () => {
    await open();
    // Only while preparing is ticked.
    expect(screen.queryByText(new RegExp(c.permissions.details.withoutIt))).toBeNull();
    fireEvent.click(prepare());
    expect(screen.getByText(new RegExp(c.permissions.details.withoutIt))).toBeInTheDocument();
    expect(screen.queryByText(new RegExp(c.permissions.details.managers))).toBeNull();
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "2" } });
    expect(screen.queryByText(new RegExp(c.permissions.details.withoutIt))).toBeNull();
    expect(screen.getByText(new RegExp(c.permissions.details.managers))).toBeInTheDocument();
  });

  it("offers renewing the newest connection, with details unticked though allowed now", async () => {
    await open(
      consent({
        connections: [
          connection(7, 1, ["read"], "2026-11-01T10:00:00Z", null),
          connection(9, 1, ["read", "details"], "2026-12-01T10:00:00Z", "2026-12-05T10:00:00Z"),
        ],
      }),
    );
    const radios = screen.getAllByRole("radio");
    expect(radios).toHaveLength(3);
    expect(radios[1]).toBeChecked();
    expect(screen.getByText(c.consent.renewNote)).toBeInTheDocument();
    expect(screen.getByText(c.consent.allowedNow)).toBeInTheDocument();
    expect(details()).not.toBeChecked();
    fireEvent.click(allow());
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toEqual({ portfolio_id: 1, allow: ["read"], renew: 9 });
  });

  it("unticks details when another connection is chosen, and adds one on request", async () => {
    await open(
      consent({
        asked: ["read", "details"],
        connections: [connection(9, 1, ["read", "details"], "2026-12-01T10:00:00Z", null)],
      }),
    );
    fireEvent.click(details());
    const radios = screen.getAllByRole("radio");
    fireEvent.click(radios[1] as HTMLElement);
    expect(details()).not.toBeChecked();
    expect(screen.queryByText(c.consent.allowedNow)).toBeNull();
    expect(screen.getByText(c.consent.asked)).toBeInTheDocument();
    fireEvent.click(allow());
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toEqual({ portfolio_id: 1, allow: ["read"], renew: null });
  });

  it("preselects the portfolio of the newest connection", async () => {
    await open(
      consent({ connections: [connection(4, 2, ["read"], "2026-12-01T10:00:00Z", null)] }),
    );
    expect(screen.getByRole("combobox")).toHaveValue("2");
  });

  it("at the most connections, only renewing is left; with none here nothing can be agreed", async () => {
    await open(
      consent({
        full: true,
        connections: [connection(4, 1, ["read"], "2026-12-01T10:00:00Z", null)],
      }),
    );
    expect(screen.getByRole("radio", { name: new RegExp(c.consent.add) })).toBeDisabled();
    expect(allow()).toBeEnabled();
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "2" } });
    expect(screen.getByText(/the most there can be, and none/)).toBeInTheDocument();
    expect(allow()).toBeDisabled();
  });

  it("declines, and goes back to the assistant", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: c.consent.decline }));
    await waitFor(() => {
      expect(sendBack).toHaveBeenCalledWith("https://assistant.example/back?code=1");
    });
    expect(sent[0]?.path).toBe("/api/connector/requests/k1/decline");
  });

  it("with no portfolio says to add one, and only declines", async () => {
    await open(consent({ portfolios: [] }));
    expect(screen.getByText(c.consent.noPortfolios)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: c.consent.allow })).toBeNull();
    expect(screen.getByRole("button", { name: c.consent.decline })).toBeEnabled();
  });

  it("offers the demo apart from the person's own portfolios, to read only", async () => {
    await open(consent({ demo: ALL, asked: ["read", "details", "prepare"] }));
    const select = screen.getByRole("combobox");
    expect(select).toHaveValue("1"); // never the demo by itself
    expect(screen.queryByText(c.demo.note)).toBeNull();
    const own = within(select).getByRole("group", { name: c.consent.own });
    expect(
      within(own)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(["Mine", "Shared"]);
    fireEvent.click(details());
    fireEvent.change(select, { target: { value: "demo" } });
    expect(select).toHaveDisplayValue(c.demo.name);
    expect(screen.getByText(c.demo.note)).toBeInTheDocument();
    expect(screen.getByText(c.demo.read.line)).toBeInTheDocument();
    expect(screen.queryByText(new RegExp(c.permissions.details.withoutIt))).toBeNull();
    const boxes = screen.getAllByRole("checkbox");
    expect(boxes).toHaveLength(2);
    const ofDemo = screen.getByRole("checkbox", { name: c.demo.details.label });
    expect(ofDemo).not.toBeChecked();
    fireEvent.click(ofDemo);
    fireEvent.click(allow());
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toEqual({ portfolio_id: null, allow: ["read", "details"], renew: null });
  });

  it("offers the demo to someone with no portfolio, and renews a connection to it", async () => {
    await open(
      consent({
        portfolios: [],
        demo: ALL,
        connections: [connection(8, null, ALL, "2026-12-01T10:00:00Z", null)],
      }),
    );
    expect(screen.queryByText(c.consent.noPortfolios)).toBeNull();
    expect(screen.getByRole("combobox")).toHaveDisplayValue(c.demo.name);
    expect(screen.getByText(c.consent.allowedNow)).toBeInTheDocument();
    fireEvent.click(allow());
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toEqual({ portfolio_id: null, allow: ["read"], renew: 8 });
  });

  it("doesn't choose a demo that is gone, though a connection to it is there", async () => {
    await open(consent({ connections: [connection(8, null, ALL, "2026-12-01T10:00:00Z", null)] }));
    expect(screen.getByRole("combobox")).toHaveValue("1");
    expect(screen.queryByText(c.demo.name)).toBeNull();
  });

  it("only offers what it has words for", async () => {
    await open(
      consent({
        portfolios: [
          {
            id: 1,
            name: "Mine",
            role: "manage",
            offered: ["read", "a_later_one"],
            has_other_members: false,
          },
        ],
      }),
    );
    expect(screen.getAllByRole("checkbox")).toHaveLength(1);
    expect(screen.queryByRole("checkbox", { name: c.permissions.details.label })).toBeNull();
    fireEvent.click(allow());
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect((sent[0]?.body as { allow: string[] }).allow).toEqual(["read"]);
  });

  it.each([
    "connect_request_changed",
    "too_many_connections",
    "portfolio_not_found",
    "connection_not_found",
    "not_offered",
  ])("words the answer %s", async (code) => {
    await open();
    answer = fail(code, 409);
    fireEvent.click(allow());
    const text = en.data.errors[code as keyof typeof en.data.errors];
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(sendBack).not.toHaveBeenCalled();
    expect(allow()).toBeEnabled();
  });

  it("a request that is gone when answering leaves only the way home", async () => {
    await open();
    answer = fail("connect_request_not_found");
    fireEvent.click(allow());
    expect(await screen.findByText(en.data.errors.connect_request_not_found)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: c.consent.allow })).toBeNull();
    expect(screen.getByRole("link", { name: c.home })).toBeInTheDocument();
  });

  it("a request that is not found says to start again", async () => {
    request = fail("connect_request_not_found");
    renderWithProviders(<ConnectPage requestKey="k1" />);
    expect(await screen.findByText(c.gone.title)).toBeInTheDocument();
    expect(screen.getByText(c.gone.body)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: c.home })).toHaveAttribute("href", "/#/");
  });

  it("another failure to load can be tried again", async () => {
    let calls = 0;
    request = () => {
      calls += 1;
      return calls === 1 ? fail("internal_error", 500) : json(consent());
    };
    renderWithProviders(<ConnectPage requestKey="k1" />);
    fireEvent.click(await screen.findByRole("button", { name: en.errors.retry }));
    expect(await screen.findByText(c.consent.title)).toBeInTheDocument();
  });
});

describe("the page for a request that never got here", () => {
  beforeEach(() => {
    window.localStorage.setItem("tik-language", "en");
    serve();
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    window.history.replaceState(null, "", "/");
  });

  it.each([
    ["unknown_assistant", c.errorPage.unknown_assistant],
    ["bad_request", c.errorPage.bad_request],
    ["request_too_long", c.errorPage.request_too_long],
    ["something_new", c.errorPage.other],
    [null, c.errorPage.other],
  ])("words ?error=%s", (code, text) => {
    window.history.replaceState(
      null,
      "",
      code === null ? "/#/connect" : `/?error=${code}#/connect`,
    );
    renderWithProviders(<ConnectErrorPage />);
    expect(screen.getByText(text)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: c.home })).toBeInTheDocument();
  });
});

describe("the route", () => {
  beforeEach(() => {
    window.localStorage.setItem("tik-language", "en");
    serve();
    request = json(consent());
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    window.history.replaceState(null, "", "/");
  });

  it("opens the page without the shell when signed in", async () => {
    window.history.replaceState(null, "", "/#/connect/k1");
    renderWithProviders(<App />);
    const page = await screen.findByText(c.consent.title);
    expect(within(document.body).queryByRole("navigation")).toBeNull();
    expect(page).toBeInTheDocument();
  });

  it("opens the error page at /connect", async () => {
    window.history.replaceState(null, "", "/?error=bad_request#/connect");
    renderWithProviders(<App />);
    expect(await screen.findByText(c.errorPage.bad_request)).toBeInTheDocument();
  });

  it("says why to someone signed out too, not that signing in failed", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          new Response(JSON.stringify({ code: "signed_out", message: "", details: {} }), {
            status: 401,
            headers: { "Content-Type": "application/json" },
          }),
        ),
      ),
    );
    window.history.replaceState(null, "", "/?error=request_too_long#/connect");
    renderWithProviders(<App />);
    await waitFor(() => {
      expect(fetch).toHaveBeenCalled();
    });
    expect(await screen.findByText(c.errorPage.request_too_long)).toBeInTheDocument();
  });
});
