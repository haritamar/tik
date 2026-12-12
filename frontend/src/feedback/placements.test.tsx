import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import { createQueryClient, Providers } from "../app/Providers";
import he from "../i18n/he.json";
import { media } from "../setupTests";

// Where the Feedback button is: the desktop header, the phone's More sheet, Settings.

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderAt(path: string) {
  window.location.hash = `#${path}`;
  vi.stubGlobal(
    "fetch",
    vi.fn((request: Request) => {
      const route = new URL(request.url).pathname;
      const routes: Record<string, unknown> = {
        "/api/portfolios": [{ id: 1, name: "Mine", locale: "he", role: "manage" }],
        "/api/me": {
          id: 1,
          email: "a@b.c",
          name: "n",
          locale: "he",
          is_local: true,
          is_admin: true,
        },
        "/api/feedback/mine": { feedback: [], errors: [] },
      };
      return Promise.resolve(
        route in routes ? json(routes[route]) : json({ code: "x", message: "", details: {} }, 404),
      );
    }),
  );
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  render(
    <Providers queryClient={client} env="test">
      <App />
    </Providers>,
  );
}

const f = he.feedback;

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
});

describe("the Feedback button", () => {
  it("is in the desktop header, named for screen readers, and starts picking", async () => {
    renderAt("/");
    const header = screen.getByRole("banner");
    const button = within(header).getByRole("button", { name: f.button });
    fireEvent.click(button);
    expect(await screen.findByRole("region", { name: f.banner.label })).toBeInTheDocument();
    expect(button).toBeDisabled();
  });

  it("is in the phone's More sheet, which closes as picking starts", async () => {
    media.phoneWidth = true;
    renderAt("/");
    expect(screen.queryByRole("button", { name: f.button })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: he.nav.more }));
    const sheet = await screen.findByRole("dialog");
    fireEvent.click(within(sheet).getByRole("button", { name: f.button }));
    expect(await screen.findByRole("region", { name: f.banner.label })).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
  });

  it("gives focus back to the More tab after picking started from the sheet", async () => {
    media.phoneWidth = true;
    renderAt("/");
    const tab = screen.getByRole("button", { name: he.nav.more });
    tab.focus();
    fireEvent.click(tab);
    const sheet = await screen.findByRole("dialog");
    fireEvent.click(within(sheet).getByRole("button", { name: f.button }));
    await screen.findByRole("region", { name: f.banner.label });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    // The sheet's own focus return may not happen: the opener is gone either way.
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    fireEvent.keyDown(document.body, { key: "Escape" });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: he.nav.more })).toHaveFocus();
    });
  });

  it("is in Settings, in the user's own feedback", async () => {
    renderAt("/settings");
    const section = await screen.findByRole("region", { name: f.mine.title });
    fireEvent.click(within(section).getByRole("button", { name: f.button }));
    expect(await screen.findByRole("region", { name: f.banner.label })).toBeInTheDocument();
  });
});
