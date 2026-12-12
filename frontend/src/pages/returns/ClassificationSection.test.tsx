import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import type { components } from "../../api/schema";
import { createQueryClient, Providers } from "../../app/Providers";
import en from "../../i18n/en.json";
import { CLASSIFICATION } from "../../testing/fakeApi";
import { ClassificationSection } from "./ClassificationSection";

// The drawer's classification against a stubbed API (in English). Invented figures only.

type Details = components["schemas"]["ClassificationDetailsOut"];
const c = en.classification;

let role: "manage" | "view";
let current: Details;
let failWith: string | null;
let hold: Promise<void> | null;
const writes: Record<string, unknown>[] = [];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function tagged(body: Record<string, unknown>): Details {
  return {
    ...CLASSIFICATION,
    security_id: 5,
    manual: body as unknown as NonNullable<Details["manual"]>,
    effective: {
      ...CLASSIFICATION.effective,
      classes: [{ asset_class: "bonds", pct: "100" }],
      class_source: "manual",
      estimated: false,
      guaranteed: body.guaranteed === true,
    },
  };
}

beforeEach(() => {
  role = "manage";
  current = { ...CLASSIFICATION, security_id: 5 };
  failWith = null;
  hold = null;
  writes.length = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      if (path === "/api/portfolios") return json([{ id: 1, name: "Mine", locale: "en", role }]);
      if (path !== "/api/securities/5/classification") return json({ code: "not_found" }, 404);
      if (request.method === "GET") return json(current);
      const body = (await request.json()) as Record<string, unknown>;
      writes.push(body);
      if (hold) await hold;
      if (failWith) return json({ code: failWith, message: "", details: {} }, 422);
      const empty = Object.values(body).every((v) => v === null || v === false);
      current = empty ? { ...CLASSIFICATION, security_id: 5 } : tagged(body);
      return json(current);
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
});

function renderSection() {
  window.localStorage.setItem("tik-language", "en");
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  return render(
    <Providers queryClient={client} env="test">
      <ClassificationSection securityId={5} />
    </Providers>,
  );
}

describe("a security's classification", () => {
  it("shows each field with its source in words, the look-through date and estimated", async () => {
    renderSection();
    expect(await screen.findByText("Mixed: 60% stocks · 40% bonds")).toBeInTheDocument();
    expect(screen.getByText(c.title)).toBeInTheDocument();
    expect(
      screen.getByText(/looked through to the fund's holdings · as of 30\/09\/2026/),
    ).toBeInTheDocument();
    expect(screen.getByText(`· ${c.estimated}`)).toBeInTheDocument();
    expect(screen.getByText("North America")).toBeInTheDocument();
    expect(screen.getByText("Acme Funds")).toBeInTheDocument();
    expect(screen.getAllByText(new RegExp(c.sources.catalog))).toHaveLength(3);
  });

  it("words a kind's default and an unclassified security", async () => {
    current = {
      ...CLASSIFICATION,
      security_id: 5,
      effective: {
        ...CLASSIFICATION.effective,
        classes: [{ asset_class: "unclassified", pct: "100" }],
        region: "unclassified",
        style: "unclassified",
        manager: { kind: "unclassified", name: null, institution: null },
        class_source: "none",
        region_source: "none",
        style_source: "kind",
        manager_source: "none",
        estimated: false,
        as_of: null,
      },
    };
    renderSection();
    expect(await screen.findAllByText(c.class.unclassified)).toHaveLength(4);
    expect(screen.getByText(new RegExp(c.sources.kind))).toBeInTheDocument();
    expect(screen.queryByText(`· ${c.estimated}`)).not.toBeInTheDocument();
  });

  it("names an institution as the manager of a balance", async () => {
    current = {
      ...CLASSIFICATION,
      security_id: 5,
      effective: {
        ...CLASSIFICATION.effective,
        manager: { kind: "institution", name: null, institution: "phoenix" },
      },
    };
    renderSection();
    expect(await screen.findByText("Phoenix")).toBeInTheDocument();
  });

  it("lets a manager tag it, showing guaranteed only for bonds, and clear the tag", async () => {
    renderSection();
    fireEvent.click(await screen.findByRole("button", { name: c.enter }));
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(c.fieldClass), { target: { value: "bonds" } });
    fireEvent.click(screen.getByRole("checkbox", { name: c.guaranteed }));
    fireEvent.change(screen.getByLabelText(c.fieldRegion), { target: { value: "israel" } });
    fireEvent.change(screen.getByLabelText(c.managerLabel), { target: { value: " Beta " } });
    fireEvent.click(screen.getByRole("button", { name: c.save }));
    expect(await screen.findByText(c.saved)).toBeInTheDocument();
    expect(writes).toEqual([
      { asset_class: "bonds", region: "israel", style: null, guaranteed: true, manager: "Beta" },
    ]);
    expect(screen.getByText(`(${c.guaranteed})`, { exact: false })).toBeInTheDocument();
    expect(screen.getByText(new RegExp(c.sources.manual))).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: c.edit }));
    // Leaving bonds drops the flag.
    fireEvent.change(screen.getByLabelText(c.fieldClass), { target: { value: "stocks" } });
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: c.clear }));
    await waitFor(() => {
      expect(writes[1]).toEqual({
        asset_class: null,
        region: null,
        style: null,
        guaranteed: false,
        manager: null,
      });
    });
    expect(await screen.findByText("Mixed: 60% stocks · 40% bonds")).toBeInTheDocument();
  });

  it("words each error code the server can answer with", async () => {
    renderSection();
    fireEvent.click(await screen.findByRole("button", { name: c.enter }));
    fireEvent.change(screen.getByLabelText(c.managerLabel), { target: { value: "Start" } });
    for (const code of [
      "bad_class",
      "bad_region",
      "bad_style",
      "guaranteed_not_bonds",
      "bad_manager",
    ]) {
      failWith = code;
      fireEvent.click(screen.getByRole("button", { name: c.save }));
      expect(await screen.findByRole("alert")).toHaveTextContent(
        c.errors[code as keyof typeof c.errors],
      );
      fireEvent.change(screen.getByLabelText(c.managerLabel), { target: { value: code } });
    }
    failWith = "boom";
    fireEvent.click(screen.getByRole("button", { name: c.save }));
    expect(await screen.findByRole("alert")).toHaveTextContent(en.data.errors.unknown);
  });

  it("keeps Save off until something differs, and while a save is pending", async () => {
    renderSection();
    fireEvent.click(await screen.findByRole("button", { name: c.enter }));
    const save = screen.getByRole("button", { name: c.save });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByLabelText(c.fieldRegion), { target: { value: "israel" } });
    expect(save).toBeEnabled();
    fireEvent.change(screen.getByLabelText(c.fieldRegion), { target: { value: "" } });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByLabelText(c.managerLabel), { target: { value: "Beta" } });
    let release = () => {};
    hold = new Promise<void>((resolve) => {
      release = resolve;
    });
    fireEvent.click(save);
    await waitFor(() => {
      expect(writes).toHaveLength(1);
    });
    expect(save).toBeDisabled(); // pending
    release();
    expect(await screen.findByText(c.saved)).toBeInTheDocument();
    expect(writes).toHaveLength(1);
  });

  it("shows a viewer the classification but no form", async () => {
    role = "view";
    renderSection();
    expect(await screen.findByText("Mixed: 60% stocks · 40% bonds")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: c.enter })).not.toBeInTheDocument();
  });

  it("offers a retry when it can't load", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((request: Request) =>
        Promise.resolve(
          new URL(request.url).pathname === "/api/portfolios"
            ? json([{ id: 1, name: "Mine", locale: "en", role }])
            : json({ code: "internal_error", message: "", details: {} }, 500),
        ),
      ),
    );
    renderSection();
    expect(await screen.findByRole("button", { name: en.errors.retry })).toBeInTheDocument();
  });
});
