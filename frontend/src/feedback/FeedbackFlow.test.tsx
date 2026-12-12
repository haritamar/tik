import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../i18n/en.json";
import he from "../i18n/he.json";
import { renderWithProviders } from "../testing/fakeApi";
import { FeedbackButton } from "./FeedbackButton";

// The whole flow with a stubbed API: the button, picking (mouse, touch, keyboard), the dialog
// and what is sent. Invented values only.

const f = en.feedback;

interface Sent {
  body: Record<string, unknown>;
}
let sent: Sent[];
let fail: boolean;
let followed: number;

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
      if (path === "/api/feedback" && request.method === "POST") {
        sent.push({ body: (await request.json()) as Record<string, unknown> });
        return fail
          ? json({ code: "internal_error", message: "", details: {} }, 500)
          : json(
              {
                id: 1,
                created_at: "2026-11-28T10:00:00Z",
                note: "x",
                status: "open",
                closed_on: null,
                reply: null,
              },
              201,
            );
      }
      if (path === "/api/feedback/mine") return json({ feedback: [], errors: [] });
      if (path === "/api/health")
        return json({ status: "ok", version: "0.1.0", commit: "abc1234" });
      if (path === "/api/portfolios")
        return json([{ id: 1, name: "Mine", locale: "en", role: "manage" }]);
      if (path === "/api/me")
        return json({
          id: 1,
          email: "a@b.c",
          name: "n",
          locale: "en",
          is_local: true,
          is_admin: true,
        });
      return json({ code: "not_found", message: "", details: {} }, 404);
    }),
  );
}

function Page() {
  return (
    <div>
      <FeedbackButton />
      <section aria-labelledby="net">
        <h2 id="net">{en.home.netWorth}</h2>
        <a
          href="#/elsewhere"
          onClick={() => {
            followed += 1;
          }}
        >
          Dana Levi owes 1,234.56 on 03/11/2024
        </a>
        <button
          type="button"
          onClick={() => {
            followed += 1;
          }}
        >
          Press me
        </button>
      </section>
      <table>
        <tbody>
          <tr>
            <td>Salary from Acme 12-345678</td>
          </tr>
        </tbody>
      </table>
      <div role="alert" data-fb="notice">
        {en.errors.load}
      </div>
    </div>
  );
}

/** A pointer event of a given kind (jsdom's own has no pointerType to set). */
function pointer(el: Element, type: string, pointerType: string) {
  const event = new Event(type, { bubbles: true, cancelable: true });
  Object.defineProperty(event, "pointerType", { value: pointerType });
  act(() => {
    el.dispatchEvent(event);
  });
}

const click = (el: Element) => fireEvent.click(el, { detail: 1 });
const key = (name: string, init: KeyboardEventInit = {}) =>
  fireEvent.keyDown(document.body, { key: name, ...init });

async function start() {
  renderWithProviders(<Page />);
  fireEvent.click(await screen.findByRole("button", { name: f.button }));
  return screen.getByRole("region", { name: f.banner.label });
}

const link = () => screen.getByRole("link", { name: /Dana Levi/ });

beforeEach(() => {
  sent = [];
  fail = false;
  followed = 0;
  window.history.replaceState(null, "", "/?range=3y&q=dana&scope=retirement#/");
  Element.prototype.scrollIntoView = vi.fn();
  document.documentElement.dir = "ltr";
  serve();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("picking with a mouse", () => {
  it("outlines what is under the pointer without changing it", async () => {
    await start();
    expect(screen.queryByTestId("feedback-outline")).toBeNull();
    const before = link().outerHTML;
    pointer(link(), "pointermove", "mouse");
    expect(screen.getByTestId("feedback-outline")).toBeInTheDocument();
    expect(link().outerHTML).toBe(before);
    pointer(screen.getByRole("heading"), "pointermove", "mouse");
    expect(screen.getByTestId("feedback-outline")).toBeInTheDocument();
    pointer(document.body, "pointermove", "mouse");
    expect(screen.queryByTestId("feedback-outline")).toBeNull();
  });

  it("takes the click: a link is not followed, a control is not pressed", async () => {
    await start();
    click(link());
    expect(followed).toBe(0);
    expect(window.location.hash).toBe("#/");
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("chooses the nearest pickable ancestor and shows it masked", async () => {
    await start();
    click(screen.getByRole("button", { name: "Press me" }));
    expect(followed).toBe(0);
    const dialog = await screen.findByRole("dialog");
    const saved = within(dialog).getByRole("group", { name: f.dialog.saved });
    expect(saved).toHaveTextContent(`${f.dialog.element}region`);
    expect(saved).toHaveTextContent(`${f.dialog.label}Net worth`);
    expect(saved).toHaveTextContent("home.netWorth");
    expect(saved.textContent).not.toMatch(/Dana|Levi|1,234|2024/);
    expect(saved).toHaveTextContent("9,999.99");
    expect(saved).toHaveTextContent("DD/MM/YYYY");
  });

  it("picks a table row and a message with its data-fb path", async () => {
    await start();
    click(screen.getByText(/Salary from/));
    let dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("group", { name: f.dialog.saved })).toHaveTextContent(
      `${f.dialog.element}row`,
    );
    expect(dialog.textContent).not.toMatch(/Salary|Acme|345678/);
    fireEvent.click(within(dialog).getByRole("button", { name: f.dialog.cancel }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    fireEvent.click(screen.getByRole("button", { name: f.button }));
    click(screen.getByRole("alert"));
    dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("group", { name: f.dialog.saved })).toHaveTextContent(
      `${f.dialog.path}notice`,
    );
  });

  it("ignores a click on something that cannot be picked", async () => {
    await start();
    click(document.body);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("region", { name: f.banner.label })).toBeInTheDocument();
  });

  it("ignores a click made with the keyboard on a control", async () => {
    await start();
    fireEvent.click(screen.getByRole("button", { name: "Press me" })); // detail 0
    expect(followed).toBe(0);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("cancels from the banner and with Escape", async () => {
    const banner = await start();
    fireEvent.click(within(banner).getByRole("button", { name: f.banner.cancel }));
    expect(screen.queryByRole("region", { name: f.banner.label })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: f.button }));
    key("Escape");
    expect(screen.queryByRole("region", { name: f.banner.label })).toBeNull();
  });
});

describe("picking by touch", () => {
  it("outlines on a tap, then Choose, Bigger or Cancel", async () => {
    await start();
    pointer(link(), "pointerdown", "touch");
    click(link());
    expect(followed).toBe(0);
    expect(screen.getByTestId("feedback-outline")).toBeInTheDocument();
    const group = screen.getByRole("group", { name: f.touch.label });
    expect(screen.getByRole("status")).toHaveTextContent("Net worth");
    fireEvent.click(within(group).getByRole("button", { name: f.touch.bigger }));
    expect(screen.getByRole("status")).toHaveTextContent("Net worth");
    fireEvent.click(within(group).getByRole("button", { name: f.touch.choose }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(/coarse/);
  });

  it("shows no bar when the tap is on nothing pickable", async () => {
    await start();
    pointer(document.body, "pointerdown", "touch");
    click(document.body);
    expect(screen.queryByRole("group", { name: f.touch.label })).toBeNull();
  });

  it("does not outline on the pointer move a tap makes", async () => {
    await start();
    pointer(link(), "pointermove", "touch");
    expect(screen.queryByTestId("feedback-outline")).toBeNull();
  });
});

describe("picking with the keyboard", () => {
  it("moves over pickable parts, announces them, and chooses with Enter", async () => {
    await start();
    key("Tab");
    expect(screen.getByRole("status")).toHaveTextContent("Net worth");
    expect(screen.getByTestId("feedback-outline")).toBeInTheDocument();
    key("ArrowDown");
    expect(screen.getByRole("status")).toHaveTextContent(f.roles.row);
    key("ArrowRight");
    key("ArrowUp");
    key("ArrowLeft");
    key("Enter");
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("goes to the larger part with Alt+ArrowUp", async () => {
    await start();
    key("Tab");
    key("ArrowDown");
    key("ArrowDown"); // the message
    key("ArrowUp", { altKey: true });
    // Nothing pickable above the message: it stays selected.
    key("Enter");
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(`${f.dialog.path}notice`);
  });

  it("moves to the buttons past either end and back again", async () => {
    const banner = await start();
    const whole = within(banner).getByRole("button", { name: f.banner.whole });
    const cancel = within(banner).getByRole("button", { name: f.banner.cancel });
    key("Tab", { shiftKey: true }); // from nothing: the last part
    key("ArrowDown"); // past the end
    expect(whole).toHaveFocus();
    expect(screen.getByRole("status")).toHaveTextContent(f.announce.banner);
    fireEvent.keyDown(cancel, { key: "Tab" }); // last button: back to the first part
    expect(screen.getByTestId("feedback-outline")).toBeInTheDocument();
    fireEvent.keyDown(whole, { key: "Tab", shiftKey: true }); // first button: the last part
    expect(screen.getByTestId("feedback-outline")).toBeInTheDocument();
    fireEvent.keyDown(whole, { key: "Tab" }); // between buttons: left to the browser
    fireEvent.keyDown(whole, { key: "ArrowUp" });
    key("ArrowUp"); // before the start from the first part
    key("ArrowUp");
    key("ArrowUp");
    expect(cancel).toHaveFocus();
  });

  it("does nothing on Enter or Alt+ArrowUp with nothing selected, and says so", async () => {
    await start();
    key("Enter");
    key("ArrowUp", { altKey: true });
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("keys and the page while picking", () => {
  it("swaps the left and right arrows in a right-to-left page", async () => {
    await start();
    document.documentElement.dir = "rtl";
    key("Tab"); // the section
    key("ArrowLeft"); // forward in RTL: the row
    expect(screen.getByRole("status")).toHaveTextContent(f.roles.row);
    key("ArrowRight"); // back
    expect(screen.getByRole("status")).toHaveTextContent("Net worth");
    document.documentElement.dir = "ltr";
    key("ArrowRight"); // forward again in LTR
    expect(screen.getByRole("status")).toHaveTextContent(f.roles.row);
  });

  it("takes submits, pointer downs and touch starts from the page, and blurs a field", async () => {
    renderWithProviders(
      <form
        onSubmit={() => {
          followed += 1;
        }}
      >
        <FeedbackButton />
        <input aria-label="Amount" />
        <button type="submit">Go</button>
      </form>,
    );
    await screen.findByRole("button", { name: f.button });
    const input = screen.getByRole("textbox", { name: "Amount" });
    input.focus();
    const seen: string[] = [];
    for (const name of ["pointerdown", "touchstart"])
      document.body.addEventListener(name, () => seen.push(name));
    fireEvent.click(screen.getByRole("button", { name: f.button }));
    await screen.findByRole("region", { name: f.banner.label });
    expect(input).not.toHaveFocus();
    pointer(input, "pointerdown", "mouse");
    act(() => {
      input.dispatchEvent(new Event("touchstart", { bubbles: true, cancelable: true }));
    });
    fireEvent.submit(input.closest("form") as HTMLFormElement);
    expect(seen).toEqual([]);
    expect(followed).toBe(0);
  });

  it("cannot pick the Feedback button itself", async () => {
    await start();
    pointer(screen.getByRole("button", { name: f.button }), "pointermove", "mouse");
    expect(screen.queryByTestId("feedback-outline")).toBeNull();
  });
});

describe("focus after picking", () => {
  const opener = () => screen.getByRole("button", { name: f.button });
  const open = async () => {
    renderWithProviders(<Page />);
    await screen.findByRole("button", { name: f.button });
    opener().focus();
    fireEvent.click(opener());
    return screen.findByRole("region", { name: f.banner.label });
  };

  it("returns to where it was on Escape", async () => {
    await open();
    key("Escape");
    await waitFor(() => {
      expect(opener()).toHaveFocus();
    });
  });

  it("returns on Cancel in the banner", async () => {
    const banner = await open();
    fireEvent.click(within(banner).getByRole("button", { name: f.banner.cancel }));
    await waitFor(() => {
      expect(opener()).toHaveFocus();
    });
  });

  it("returns when the dialog is closed, and after it was sent", async () => {
    const banner = await open();
    fireEvent.click(within(banner).getByRole("button", { name: f.banner.whole }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: f.dialog.cancel }));
    await waitFor(() => {
      expect(opener()).toHaveFocus();
    });
    fireEvent.click(opener());
    fireEvent.click(
      within(await screen.findByRole("region", { name: f.banner.label })).getByRole("button", {
        name: f.banner.whole,
      }),
    );
    const again = await screen.findByRole("dialog");
    fireEvent.change(within(again).getByRole("textbox"), { target: { value: "x" } });
    fireEvent.click(within(again).getByRole("button", { name: f.dialog.send }));
    fireEvent.click(await within(again).findByRole("button", { name: f.dialog.close }));
    await waitFor(() => {
      expect(opener()).toHaveFocus();
    });
  });
});

describe("the dialog", () => {
  it("sends the note as written with what is shown, nothing from the screen unmasked", async () => {
    await start();
    click(link());
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(f.dialog.warning);
    expect(screen.getByRole("button", { name: f.dialog.send })).toBeDisabled();
    const note = "  Why is Dana Levi's 2024 total 1,234.56?  ";
    fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: note } });
    fireEvent.click(screen.getByRole("button", { name: f.dialog.send }));
    expect(await screen.findByText(f.dialog.sent)).toBeInTheDocument();
    expect(sent).toHaveLength(1);
    const body = sent[0]?.body ?? {};
    expect(body.note).toBe(note.trim());
    expect(body).toMatchObject({
      portfolio_id: 1,
      route: "/",
      params: { range: "3y" },
      language: "en",
      theme: "light",
      pointer: "fine",
      app_version: "abc1234",
    });
    expect(body.viewport_w).toBeGreaterThan(0);
    const element = body.element as Record<string, string>;
    expect(element.role).toBe("region");
    expect(element.key).toBe("home.netWorth");
    expect(element).not.toHaveProperty("path"); // this page has no data-fb above it
    expect(JSON.stringify({ ...body, note: "" })).not.toMatch(/Dana|Levi|1,234|2024|dana/);
    // The search text never leaves the browser.
    expect(body.params).not.toHaveProperty("q");
    expect(body.params).not.toHaveProperty("scope"); // not one of Home's
    fireEvent.click(screen.getByRole("button", { name: f.dialog.close }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
  });

  it("sends no element for the whole page", async () => {
    const banner = await start();
    fireEvent.click(within(banner).getByRole("button", { name: f.banner.whole }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(f.dialog.wholePage);
    fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: "Looks odd" } });
    fireEvent.submit(within(dialog).getByRole("textbox").closest("form") as HTMLFormElement);
    await screen.findByText(f.dialog.sent);
    expect(sent[0]?.body).not.toHaveProperty("element");
  });

  it("does not send an empty note", async () => {
    const banner = await start();
    fireEvent.click(within(banner).getByRole("button", { name: f.banner.whole }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: "   " } });
    fireEvent.submit(within(dialog).getByRole("textbox").closest("form") as HTMLFormElement);
    expect(sent).toHaveLength(0);
  });

  it("says when it could not be saved, and keeps the note", async () => {
    fail = true;
    const banner = await start();
    fireEvent.click(within(banner).getByRole("button", { name: f.banner.whole }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: "Looks odd" } });
    fireEvent.click(screen.getByRole("button", { name: f.dialog.send }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(f.dialog.failed);
    expect(within(dialog).getByRole("textbox")).toHaveValue("Looks odd");
  });

  it("has Hebrew wording for everything it shows", () => {
    expect(Object.keys(he.feedback)).toEqual(Object.keys(en.feedback));
  });
});
