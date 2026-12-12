import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../api/client";
import { App } from "../App";
import { resetSignedOut } from "../auth/signedOut";
import en from "../i18n/en.json";
import { media } from "../setupTests";
import { fakeApi, PORTFOLIOS, renderWithProviders, requests } from "../testing/fakeApi";
import { INSTALL_DISMISSED_KEY, phoneOf, resetInstall } from "./install";

// Suggesting the home screen, in the whole app against a stubbed API: when it shows, what each
// phone is told, and the same steps in Settings.

const w = en.install;

const IPHONE =
  "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1";
const ANDROID =
  "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Mobile Safari/537.36";
const ANDROID_TABLET = ANDROID.replace(" Mobile", "");
const MAC_OR_IPAD =
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 Safari/605.1.15";

const ME = {
  id: 1,
  email: "noa@example.com",
  name: "Noa",
  locale: "en",
  is_local: false,
  is_admin: false,
};
const INVITATION = {
  id: 5,
  portfolio_name: "Family",
  role: "view",
  invited_by_name: null,
  invited_by_email: null,
};

function open(userAgent: string, routes: Record<string, unknown> = {}, hash = "#/") {
  vi.spyOn(navigator, "userAgent", "get").mockReturnValue(userAgent);
  window.location.hash = hash;
  fakeApi({
    "/api/me": ME,
    "/api/me/invitations": [],
    "/api/me/keys": [],
    "/api/portfolios": PORTFOLIOS,
    ...routes,
  });
  return renderWithProviders(<App />);
}

const banner = () => document.querySelector<HTMLElement>('[data-fb="install-banner"]');
const settingsCard = () => document.querySelector<HTMLElement>('[data-fb="install-settings"]');

async function shown(): Promise<HTMLElement> {
  await waitFor(() => {
    expect(banner()).not.toBeNull();
  });
  return banner() as HTMLElement;
}

/** Everything the banner waits for has been answered, and it still isn't there. */
async function notShown(asked = ["/api/me", "/api/portfolios"]) {
  await waitFor(() => {
    const paths = requests.map((r) => r.pathname);
    for (const path of asked) expect(paths).toContain(path);
  });
  await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
  expect(banner()).toBeNull();
}

/** The browser offers its install prompt; the user will answer `outcome`. */
function offer(outcome: "accepted" | "dismissed", prompt = vi.fn(() => Promise.resolve())) {
  const event = Object.assign(new Event("beforeinstallprompt", { cancelable: true }), {
    prompt,
    userChoice: Promise.resolve({ outcome }),
  });
  act(() => {
    window.dispatchEvent(event);
  });
  return { event, prompt };
}

beforeEach(() => {
  media.phoneWidth = true;
  window.localStorage.setItem("tik-language", "en");
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  Reflect.deleteProperty(navigator, "standalone");
  act(() => {
    resetInstall();
    resetSignedOut();
  });
  setCurrentPortfolio(null);
  window.location.hash = "";
});

describe("which device it is", () => {
  it("tells phones from tablets and computers", () => {
    expect(phoneOf(IPHONE)).toBe("iphone");
    expect(phoneOf(ANDROID)).toBe("android");
    expect(phoneOf(ANDROID_TABLET)).toBeNull();
    expect(phoneOf(MAC_OR_IPAD)).toBeNull();
  });
});

describe("the banner shows", () => {
  it("in a phone's browser, hosted, signed in, with a portfolio open", async () => {
    open(IPHONE);
    expect(within(await shown()).getByText(w.title)).toBeInTheDocument();
  });

  it("on a phone held sideways, wider than the phone layout", async () => {
    media.phoneWidth = false;
    open(IPHONE);
    await shown();
  });

  it("not on a computer, even in a narrow window", async () => {
    open(MAC_OR_IPAD);
    await notShown();
  });

  it("not in the installed app (the media query)", async () => {
    media.standalone = true;
    open(ANDROID);
    await notShown();
  });

  it("not in the installed app (an iPhone's own flag)", async () => {
    Object.defineProperty(navigator, "standalone", { value: true, configurable: true });
    open(IPHONE);
    await notShown();
  });

  it("not on a local tik", async () => {
    open(IPHONE, { "/api/me": { ...ME, is_local: true } });
    await notShown();
  });

  it("not when signed out", async () => {
    const body = JSON.stringify({ code: "signed_out", message: "", details: {} });
    const signedOut = () =>
      new Response(body, { status: 401, headers: { "Content-Type": "application/json" } });
    open(IPHONE, { "/api/me": signedOut, "/api/portfolios": signedOut });
    await notShown([]);
  });

  it("not with no portfolio", async () => {
    open(IPHONE, { "/api/portfolios": [] });
    await notShown(["/api/me", "/api/portfolios", "/api/me/invitations"]);
  });

  it("not while an invitation waits for an answer", async () => {
    open(IPHONE, { "/api/me/invitations": [INVITATION] });
    await screen.findByRole("region", { name: en.invitations.title });
    expect(banner()).toBeNull();
  });
});

describe("Not now", () => {
  it("hides it for good on this device", async () => {
    const first = open(IPHONE);
    fireEvent.click(within(await shown()).getByRole("button", { name: w.notNow }));
    expect(banner()).toBeNull();
    expect(window.localStorage.getItem(INSTALL_DISMISSED_KEY)).not.toBeNull();

    first.unmount();
    resetInstall(); // a new visit
    open(IPHONE);
    await notShown(["/api/me", "/api/portfolios", "/api/me/invitations"]);
  });

  it("hides it for this visit when the browser's storage is unavailable", async () => {
    const blocked = () => {
      throw new Error("blocked");
    };
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(blocked);
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(blocked);
    open(IPHONE);
    fireEvent.click(within(await shown()).getByRole("button", { name: w.notNow }));
    expect(banner()).toBeNull();
  });
});

describe("Show me how", () => {
  it("opens and closes the iPhone's steps", async () => {
    open(IPHONE);
    const b = within(await shown());
    const how = b.getByRole("button", { name: w.how });
    expect(how).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(how);
    expect(how).toHaveAttribute("aria-expanded", "true");
    const [share, add] = b.getAllByRole("listitem");
    expect(share).toHaveTextContent(w.iphone.share);
    expect(share?.querySelector("svg")).not.toBeNull();
    expect(add).toHaveTextContent(w.iphone.add);
    expect(b.getByText(w.iphone.signIn)).toBeInTheDocument();
    fireEvent.click(how);
    expect(b.queryByRole("list")).toBeNull();
  });

  it("gives the menu's steps on an Android browser that offers no prompt", async () => {
    open(ANDROID);
    const b = within(await shown());
    fireEvent.click(b.getByRole("button", { name: w.how }));
    expect(b.getByText(w.android.menu)).toBeInTheDocument();
    expect(b.getByText(w.android.add)).toBeInTheDocument();
    expect(b.queryByRole("button", { name: w.button })).toBeNull();
  });

  it("installs from the button when the browser offers it, and hides for good", async () => {
    vi.spyOn(navigator, "userAgent", "get").mockReturnValue(ANDROID);
    const { event, prompt } = offer("accepted"); // before anything is drawn
    expect(event.defaultPrevented).toBe(true);
    open(ANDROID);
    const b = within(await shown());
    fireEvent.click(b.getByRole("button", { name: w.how }));
    expect(b.queryByRole("list")).toBeNull();
    fireEvent.click(b.getByRole("button", { name: w.button }));
    await waitFor(() => {
      expect(banner()).toBeNull();
    });
    expect(prompt).toHaveBeenCalledOnce();
    expect(window.localStorage.getItem(INSTALL_DISMISSED_KEY)).not.toBeNull();
  });

  it.each([
    ["the user declines the prompt", undefined],
    ["the browser refuses to show it", vi.fn(() => Promise.reject(new Error("used")))],
  ])("leaves the steps when %s", async (_, prompt) => {
    open(ANDROID);
    const b = within(await shown());
    fireEvent.click(b.getByRole("button", { name: w.how }));
    offer("dismissed", prompt);
    fireEvent.click(b.getByRole("button", { name: w.button }));
    expect(await b.findByText(w.android.menu)).toBeInTheDocument();
    await act(() => Promise.resolve());
    expect(banner()).not.toBeNull();
    expect(window.localStorage.getItem(INSTALL_DISMISSED_KEY)).toBeNull();
  });

  it("leaves a computer's browser its own offer", () => {
    vi.spyOn(navigator, "userAgent", "get").mockReturnValue(MAC_OR_IPAD);
    expect(offer("accepted").event.defaultPrevented).toBe(false);
  });

  it("hides when tik is installed from the browser's menu", async () => {
    open(ANDROID);
    await shown();
    act(() => {
      window.dispatchEvent(new Event("appinstalled"));
    });
    expect(banner()).toBeNull();
  });
});

describe("Settings", () => {
  async function card() {
    await waitFor(() => {
      expect(settingsCard()).not.toBeNull();
    });
    return within(settingsCard() as HTMLElement);
  }

  it("keeps the steps after Not now", async () => {
    window.localStorage.setItem(INSTALL_DISMISSED_KEY, "1");
    open(IPHONE, {}, "#/settings");
    expect((await card()).getByText(w.iphone.add)).toBeInTheDocument();
    expect(banner()).toBeNull();
  });

  it("installs from its button and says so", async () => {
    open(ANDROID, {}, "#/settings");
    const c = await card();
    offer("accepted");
    fireEvent.click(c.getByRole("button", { name: w.button }));
    expect(await c.findByText(w.installed)).toBeInTheDocument();
  });

  it.each([
    ["on a computer", MAC_OR_IPAD, false],
    ["in the installed app", IPHONE, true],
  ])("has no such section %s", async (_, userAgent, standalone) => {
    media.standalone = standalone;
    open(userAgent, {}, "#/settings");
    // The keys' section shows once the user is known to be hosted, as this one would.
    await screen.findByRole("region", { name: en.settings.connections.title });
    expect(settingsCard()).toBeNull();
  });
});
