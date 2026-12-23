import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { portfolioKey, PORTFOLIOS_KEY } from "../api/keys";
import { App } from "../App";
import { createQueryClient, Providers } from "../app/Providers";
import { signOut, signOutEverywhere } from "../auth/signOut";
import en from "../i18n/en.json";
import { PORTFOLIO_KEY, usePortfolio } from "../portfolio/PortfolioProvider";
import { followNotifications } from "./opened";
import { setTapped } from "./tapped";

// "Notifications on this device" in Settings and what signing out does to it, with stand-ins for
// the server and for the browser's push API.

const w = en.notifications;
const KEY = "AQID"; // bytes 1, 2, 3
const KEYS = { p256dh: "invented-key", auth: "invented-auth" };

const ANYONE = ["report_due", "questions", "files_waiting", "invitations"];

interface DeviceBody {
  address: string;
  kinds: string[];
  kind: string;
  on: boolean;
}

let me: { is_local: boolean; is_admin: boolean };
let publicKey: string | null;
/** The addresses the server has for this user, and what each is told. */
let saved: string[];
let told: Record<string, string[]>;
let portfolios: { id: number; name: string; locale: string; role: string }[];
let failing: string | null;
let failure: string;
const sent: string[] = [];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

async function answer(request: Request): Promise<Response> {
  const path = new URL(request.url).pathname;
  sent.push(`${request.method} ${path}`);
  if (path === failing) return json({ code: failure, message: "", details: {} }, 500);
  if (path === "/api/me")
    return json({ id: 1, email: "boss@example.com", name: "Boss", locale: "en", ...me });
  if (path === "/api/people") return json({ people: [], requests: [] });
  if (path === "/api/feedback/mine") return json({ feedback: [], errors: [] });
  if (path === "/api/me/invitations") return json([]);
  if (path === "/api/portfolios") return json(portfolios);
  if (path === "/api/notifications")
    return json({
      public_key: publicKey,
      kinds: me.is_admin ? [...ANYONE, "approvals", "updates_failing"] : ANYONE,
    });
  if (path.startsWith("/api/notifications/device")) {
    const body = (await request.json()) as DeviceBody;
    const { address } = body;
    const on = saved.includes(address);
    if (path.endsWith("/status")) return json({ on, kinds: on ? told[address] : [] });
    if (path.endsWith("/kind")) {
      const others = (told[address] ?? []).filter((k) => k !== body.kind);
      told[address] = body.on ? [...others, body.kind] : others;
      return new Response(null, { status: 204 });
    }
    saved = saved.filter((a) => a !== address);
    if (!path.endsWith("/remove")) {
      expect(body).toEqual({ address, kinds: body.kinds, ...KEYS });
      saved.push(address);
      told[address] = body.kinds;
    }
    return new Response(null, { status: 204 });
  }
  if (path.startsWith("/api/auth/")) return new Response(null, { status: 204 });
  return json([]);
}

/** The browser's side: the permission, and one subscription at a time. */
class Browser {
  permission: NotificationPermission = "default";
  answers: NotificationPermission = "granted";
  current: PushSubscription | null = null;
  made = 0;
  registered = false;
  stuck = false;
  listeners = new Set<(event: { data: unknown }) => void>();

  subscribe = ({ applicationServerKey }: { applicationServerKey: Uint8Array<ArrayBuffer> }) => {
    this.made += 1;
    const made = {
      endpoint: `https://push.example/${String(this.made)}`,
      options: { applicationServerKey: applicationServerKey.buffer },
      toJSON: () => ({ keys: KEYS }),
      unsubscribe: () => {
        if (this.stuck) return Promise.reject(new Error("no network"));
        this.current = null;
        return Promise.resolve(true);
      },
    } as unknown as PushSubscription;
    this.current = made;
    return Promise.resolve(made);
  };

  install() {
    const worker = {
      pushManager: {
        getSubscription: () => Promise.resolve(this.current),
        subscribe: this.subscribe,
      },
    };
    const container = {
      getRegistration: () => Promise.resolve(this.registered ? worker : undefined),
      register: (url: string) => {
        expect(url).toBe("/sw.js");
        this.registered = true;
        return Promise.resolve(worker);
      },
      ready: Promise.resolve(worker),
      addEventListener: (_: string, f: (event: { data: unknown }) => void) => this.listeners.add(f),
      removeEventListener: (_: string, f: (event: { data: unknown }) => void) =>
        this.listeners.delete(f),
    };
    Object.defineProperty(navigator, "serviceWorker", { value: container, configurable: true });
    vi.stubGlobal("PushManager", vi.fn());
    const permission = () => this.permission;
    vi.stubGlobal("Notification", {
      get permission() {
        return permission();
      },
      requestPermission: () => {
        this.permission = this.answers;
        return Promise.resolve(this.answers);
      },
    });
  }

  /** As if turned on earlier, with the server knowing it. */
  async on(key = [1, 2, 3]) {
    this.permission = "granted";
    this.registered = true;
    const made = await this.subscribe({ applicationServerKey: new Uint8Array(key) });
    saved.push(made.endpoint);
    told[made.endpoint] = ["approvals"];
  }
}

const portfolio = (id: number, name: string) => ({ id, name, locale: "en", role: "manage" });

let browser: Browser;
const assign = vi.fn();

function openSettings() {
  window.location.hash = "#/settings";
  openTik();
}

/** As the pages that make or join a portfolio do. */
let provider: ReturnType<typeof usePortfolio>;
function Chooser() {
  const state = usePortfolio();
  useEffect(() => {
    provider = state;
  }, [state]);
  return null;
}

function openTik() {
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  render(
    <Providers queryClient={client} env="test">
      <App />
      <Chooser />
    </Providers>,
  );
  return client;
}

const theSwitch = (kind: keyof typeof w.kinds = "approvals") =>
  screen.findByRole("switch", { name: w.kinds[kind].label });

async function flip(kind: keyof typeof w.kinds, on: boolean) {
  await waitFor(async () => {
    expect(await theSwitch(kind)).toBeEnabled();
  });
  fireEvent.click(await theSwitch(kind));
  await waitFor(async () => {
    expect((await theSwitch(kind)).matches(":checked")).toBe(on);
  });
}

beforeEach(() => {
  sent.length = 0;
  saved = [];
  told = {};
  portfolios = [portfolio(7, "Invented")];
  failing = null;
  failure = "internal";
  publicKey = KEY;
  me = { is_local: false, is_admin: true };
  browser = new Browser();
  window.localStorage.setItem("tik-language", "en");
  vi.stubGlobal("fetch", vi.fn(answer));
});

afterEach(() => {
  vi.unstubAllGlobals();
  Reflect.deleteProperty(navigator, "serviceWorker");
  window.location.hash = "";
});

describe("notifications on this device", () => {
  it("asks for the permission, then turns on and off", async () => {
    browser.install();
    openSettings();
    expect(await theSwitch()).not.toBeChecked();
    expect(browser.registered).toBe(false); // nothing is installed before it is asked for
    fireEvent.click(await theSwitch());
    await waitFor(async () => {
      expect(await theSwitch()).toBeChecked();
    });
    expect(saved).toEqual([browser.current?.endpoint]);
    await waitFor(async () => {
      expect(await theSwitch()).toBeEnabled();
    });
    fireEvent.click(await theSwitch());
    await waitFor(async () => {
      expect(await theSwitch()).not.toBeChecked();
    });
    expect(saved).toEqual([]);
    expect(browser.current).toBeNull();
  });

  it("has a switch for each kind, on one subscription", async () => {
    browser.install();
    me = { is_local: false, is_admin: false };
    openSettings();
    await theSwitch("report_due");
    expect(screen.queryByRole("switch", { name: w.kinds.approvals.label })).toBeNull();
    expect(screen.queryByRole("switch", { name: w.kinds.updates_failing.label })).toBeNull();
    const here = () => told[browser.current?.endpoint ?? ""];
    await flip("report_due", true);
    expect(here()).toEqual(["report_due"]);
    await flip("invitations", true);
    expect(here()).toEqual(["report_due", "invitations"]);
    await flip("report_due", false);
    expect(here()).toEqual(["invitations"]);
    expect(browser.made).toBe(1);
    await flip("invitations", false); // the last one: nothing is left of it
    expect(saved).toEqual([]);
    expect(browser.current).toBeNull();
  });

  it("starts again, with the others, when the subscription ended meanwhile", async () => {
    browser.install();
    await browser.on();
    openSettings();
    await waitFor(async () => {
      expect(await theSwitch()).toBeChecked();
    });
    browser.current = null; // signed out in another tab
    await flip("invitations", true);
    expect(browser.made).toBe(2);
    expect(await theSwitch()).toBeChecked();
    browser.current = null;
    await flip("invitations", false);
    expect(browser.made).toBe(2);
  });

  it("doesn't count what is on but no longer the user's", async () => {
    browser.install();
    await browser.on(); // approvals, from when they were an admin
    me = { is_local: false, is_admin: false };
    openSettings();
    expect(await theSwitch("report_due")).not.toBeChecked();
    await flip("report_due", true);
    expect(told[browser.current?.endpoint ?? ""]).toEqual(["report_due"]);
  });

  it("stays off when the browser's question is closed, and says when they are blocked", async () => {
    browser.install();
    browser.answers = "default";
    openSettings();
    fireEvent.click(await theSwitch());
    expect(await screen.findByText(w.notAllowed)).toBeInTheDocument();
    expect(browser.made).toBe(0);
    browser.answers = "denied";
    await waitFor(async () => {
      expect(await theSwitch()).toBeEnabled();
    });
    fireEvent.click(await theSwitch());
    expect(await screen.findByText(w.blocked)).toBeInTheDocument();
    expect(screen.queryByRole("switch")).toBeNull();
  });

  it("leaves no subscription behind when the server refuses it", async () => {
    browser.install();
    failing = "/api/notifications/device";
    openSettings();
    fireEvent.click(await theSwitch());
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(await theSwitch()).not.toBeChecked();
    expect(browser.made).toBe(1);
    expect(browser.current).toBeNull();
  });

  it("says so when tik can't reach this browser's push service", async () => {
    browser.install();
    failing = "/api/notifications/device";
    failure = "unknown_push_service";
    openSettings();
    fireEvent.click(await theSwitch());
    expect(await screen.findByText(w.errors.unknown_push_service)).toBeInTheDocument();
  });

  it("is off when the server forgot the device", async () => {
    browser.install();
    await browser.on();
    saved = []; // signed out on all devices since
    openSettings();
    expect(await theSwitch()).not.toBeChecked();
  });

  it("is off when it was made for another key, and turning it on makes a new one", async () => {
    browser.install();
    await browser.on([9, 9, 9]);
    openSettings();
    expect(await theSwitch()).not.toBeChecked();
    fireEvent.click(await theSwitch());
    await waitFor(async () => {
      expect(await theSwitch()).toBeChecked();
    });
    expect(browser.made).toBe(2);
  });

  it("says where it works when this browser can't", async () => {
    openSettings();
    expect(await screen.findByText(w.unsupported)).toBeInTheDocument();
    expect(screen.queryByRole("switch")).toBeNull();
  });

  it.each([
    ["this tik sends none", { is_local: false, is_admin: true }, null],
    ["tik runs locally", { is_local: true, is_admin: true }, KEY],
  ])("isn't offered when %s", async (_, who, key) => {
    browser.install();
    me = who;
    publicKey = key;
    openSettings();
    await screen.findByRole("heading", { name: en.settings.display });
    await waitFor(() => {
      expect(sent).toContain("GET /api/feedback/mine");
    });
    expect(screen.queryByRole("region", { name: w.title })).toBeNull();
    expect(sent.includes("GET /api/notifications")).toBe(key === null);
  });

  it.each([
    ["the user's invitations", "GET /api/me/invitations"],
    ["the portfolio's members", "GET /api/portfolios/7/members"],
    ["its pending invitations", "GET /api/portfolios/7/invitations"],
  ])("reads %s again when a notification comes while tik is open", async (_, path) => {
    browser.install();
    openSettings();
    await theSwitch();
    const asked = () => sent.filter((s) => s === path).length;
    await waitFor(() => {
      expect(asked()).toBe(1);
    });
    browser.listeners.forEach((f) => {
      f({ data: { notification: "invitation_accepted" } });
    });
    await waitFor(() => {
      expect(asked()).toBe(2);
    });
  });

  it("reads People again when a notification comes while tik is open", async () => {
    browser.install();
    openSettings();
    await theSwitch();
    const asked = () => sent.filter((s) => s === "GET /api/people").length;
    const before = asked();
    browser.listeners.forEach((f) => {
      f({ data: { notification: "approval_waiting" } });
    });
    await waitFor(() => {
      expect(asked()).toBe(before + 1);
    });
  });
});

describe("a tap while tik is open", () => {
  it("goes to the page, and nowhere else", () => {
    browser.install();
    followNotifications();
    const say = (data: unknown) => {
      browser.listeners.forEach((f) => {
        f({ data });
      });
    };
    window.location.hash = "#/";
    for (const other of [null, "x", { notification: "approval_waiting" }, { open: "https://a.b/" }])
      say(other);
    expect(window.location.hash).toBe("#/");
    say({ open: "/#/settings" });
    expect(window.location.hash).toBe("#/settings");
  });

  it("is nothing to a browser without service workers", () => {
    expect(followNotifications).not.toThrow();
  });
});

describe("the portfolio a tapped notification is about", () => {
  const remembered = () => window.localStorage.getItem(PORTFOLIO_KEY);
  const tap = (id: number) => {
    act(() => {
      browser.listeners.forEach((f) => {
        f({ data: { open: "/#/settings", portfolio: id } });
      });
    });
  };
  const isOpen = async (name: string) => {
    expect(
      await screen.findByRole("button", { name: `Portfolio shown: ${name}` }),
    ).toBeInTheDocument();
  };
  const listRead = (times: number) =>
    waitFor(() => {
      expect(sent.filter((s) => s === "GET /api/portfolios")).toHaveLength(times);
    });
  const dropped = () =>
    waitFor(() => {
      expect(window.sessionStorage).toHaveLength(0);
    });

  beforeEach(() => {
    portfolios = [portfolio(7, "First"), portfolio(8, "Second"), portfolio(9, "Third")];
    window.localStorage.setItem(PORTFOLIO_KEY, "8");
    browser.install();
  });

  afterEach(() => {
    setTapped(null);
    window.localStorage.removeItem(PORTFOLIO_KEY);
  });

  it("is opened when tik wasn't, and leaves the address", async () => {
    window.location.hash = "#/settings?portfolio=9";
    followNotifications();
    expect(window.location.hash).toBe("#/settings");
    openTik();
    await isOpen("Third");
    await dropped();
    expect(remembered()).toBe("9");
    await isOpen("Third");
  });

  it("comes with the file on Data that an assistant's link names", async () => {
    window.location.hash = "#/settings?portfolio=9&file=12";
    followNotifications();
    expect(window.location.hash).toBe("#/settings");
    expect(window.sessionStorage.getItem("tik-tapped-file")).toBe("12");
    // A link without one names none.
    window.location.hash = "#/settings?portfolio=9";
    window.dispatchEvent(new HashChangeEvent("hashchange"));
    expect(window.sessionStorage.getItem("tik-tapped-file")).toBeNull();
    openTik();
    await isOpen("Third");
    await dropped();
  });

  it("is opened when tik was, with its page", async () => {
    followNotifications();
    openTik();
    await isOpen("Second");
    tap(9);
    await isOpen("Third");
    expect(window.location.hash).toBe("#/settings");
    await dropped();
    expect(remembered()).toBe("9");
    await isOpen("Third");
  });

  it("is opened also when the browser puts the address in the open window", async () => {
    followNotifications();
    openTik();
    await isOpen("Second");
    act(() => {
      window.location.hash = "#/settings?portfolio=9";
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    });
    expect(window.location.hash).toBe("#/settings");
    await isOpen("Third");
  });

  it("is opened when it is newer than the list", async () => {
    followNotifications();
    openTik();
    await isOpen("Second");
    portfolios = [...portfolios, portfolio(10, "Newest")];
    tap(10);
    await isOpen("Newest");
  });

  it.each([true, false])("changes nothing when it is no longer theirs (open: %s)", async (open) => {
    if (!open) {
      portfolios = portfolios.filter((p) => p.id !== 9);
      window.location.hash = "#/settings?portfolio=9";
    }
    followNotifications();
    openTik();
    if (open) {
      await isOpen("Second");
      portfolios = portfolios.filter((p) => p.id !== 9);
      tap(9);
      await listRead(2);
    }
    await dropped();
    await isOpen("Second");
    expect(remembered()).toBe("8");
  });

  it("gives way to another that is chosen meanwhile", async () => {
    followNotifications();
    openTik();
    await isOpen("Second");
    let answerList: () => void = () => undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (request: Request) => {
        if (new URL(request.url).pathname === "/api/portfolios")
          await new Promise<void>((resolve) => (answerList = resolve));
        return answer(request);
      }),
    );
    tap(9);
    fireEvent.click(await screen.findByRole("button", { name: "Portfolio shown: Third" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "First" }));
    await isOpen("First");
    answerList();
    await listRead(2);
    await isOpen("First");
    expect(remembered()).toBe("7");
  });

  it.each([
    ["opened", 9, "Third", "9"],
    ["dropped", 10, "Second", "8"],
  ])("is %s by the next list when the first can't be read", async (_, id, name, kept) => {
    window.location.hash = `#/data?portfolio=${String(id)}`;
    failing = "/api/portfolios";
    followNotifications();
    openTik();
    const retry = await screen.findByRole("button", { name: en.errors.retry });
    failing = null;
    fireEvent.click(retry);
    await dropped();
    await isOpen(name);
    expect(remembered()).toBe(kept);
  });

  it("leaves the page, and waits for the next list, when it can't be read again", async () => {
    followNotifications();
    const client = openTik();
    await isOpen("Second");
    failing = "/api/portfolios";
    portfolios = [...portfolios, portfolio(10, "Newest")];
    tap(10);
    await waitFor(() => {
      expect(client.getQueryState(PORTFOLIOS_KEY)?.status).toBe("error");
    });
    await isOpen("Second");
    expect(screen.queryByRole("button", { name: en.errors.retry })).toBeNull();
    failing = null;
    await act(() => client.invalidateQueries({ queryKey: PORTFOLIOS_KEY }));
    await isOpen("Newest");
    expect(remembered()).toBe("10");
    expect(client.getQueryCache().findAll({ queryKey: portfolioKey(8) })).toEqual([]);
  });

  it("isn't mistaken for one just made, which the list must hold", async () => {
    const client = openTik();
    await isOpen("Second");
    failing = "/api/portfolios";
    await act(() => client.invalidateQueries({ queryKey: PORTFOLIOS_KEY }));
    expect(client.getQueryState(PORTFOLIOS_KEY)?.status).toBe("error");
    expect(provider.isError).toBe(false);
    portfolios = [...portfolios, portfolio(10, "Just made")];
    act(() => {
      provider.choose(10);
    });
    expect(provider.isError).toBe(true);
    failing = null;
    act(() => {
      provider.retry();
    });
    await isOpen("Just made");
    expect(provider.isError).toBe(false);
  });

  it("is kept until the list can be read, as after signing in", async () => {
    window.location.hash = "#/settings?portfolio=9";
    failing = "/api/portfolios";
    followNotifications();
    openTik();
    await listRead(1);
    expect(window.sessionStorage).toHaveLength(1);
    vi.resetModules(); // the page loads again
    const again = await import("./tapped");
    const { renderHook } = await import("@testing-library/react");
    expect(renderHook(() => again.useTapped()).result.current?.id).toBe(9);
  });
});

describe("signing out", () => {
  beforeEach(() => {
    assign.mockClear();
    vi.stubGlobal("location", {
      href: window.location.href,
      origin: window.location.origin,
      assign,
    });
    browser.install();
  });

  it("ends this device's notifications while the session is still there", async () => {
    await browser.on();
    await signOut();
    expect(sent).toEqual(["POST /api/notifications/device/remove", "POST /api/auth/logout"]);
    expect(saved).toEqual([]);
    expect(browser.current).toBeNull();
    expect(assign).toHaveBeenCalledWith("/");
  });

  it("asks nothing when they were off", async () => {
    await signOut();
    expect(sent).toEqual(["POST /api/auth/logout"]);
  });

  it("goes on when they can't be ended", async () => {
    await browser.on();
    browser.stuck = true;
    failing = "/api/notifications/device/remove";
    await signOut();
    expect(sent).toContain("POST /api/auth/logout");
    expect(assign).toHaveBeenCalledWith("/");
  });

  it("ends the browser's half when signing out everywhere", async () => {
    await browser.on();
    await signOutEverywhere();
    expect(sent[0]).toBe("POST /api/auth/logout-all");
    expect(browser.current).toBeNull();
    expect(assign).toHaveBeenCalledWith("/");
  });
});
