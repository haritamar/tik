import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import type { components } from "../../api/schema";
import { createQueryClient, Providers } from "../../app/Providers";
import en from "../../i18n/en.json";
import { period, ret } from "../../testing/fakeApi";
import { TagTable } from "./TagTable";

// The by-tag table and the tag manager against a stubbed API (in English). Invented figures.

type Returns = components["schemas"]["ReturnsOut"];
const g = en.tags;

let role: "manage" | "view";
let tagRows: NonNullable<Returns["tags"]>;
let overlap: boolean;
let tags: { id: number; name: string; security_ids: number[] }[];
let failWith: string | null;
let problems: { code: string; text: string; params: Record<string, string> }[];
const asked: string[] = [];
const writes: { method: string; path: string; body: unknown }[] = [];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const row = (
  kind: "tag" | "untagged" | "property" | "cash",
  name: string,
  value: string,
  rate: number | null,
  tagId: number | null = null,
) => ({
  kind,
  tag_id: tagId,
  name,
  value,
  security_ids: [1],
  period:
    rate === null
      ? null
      : period({ start: "2025-01-01", end: "2026-11-15", mwr: ret(rate), real_mwr: ret(rate / 2) }),
});

beforeEach(() => {
  role = "manage";
  overlap = false;
  failWith = null;
  problems = [];
  asked.length = 0;
  writes.length = 0;
  tags = [
    { id: 1, name: "Growth", security_ids: [1] },
    { id: 2, name: "Safe", security_ids: [] },
  ];
  tagRows = [
    row("tag", "Growth", "5000", 0.12, 1),
    row("untagged", "", "2000", 0.03),
    row("property", "", "900", null),
    row("cash", "", "300", null),
  ];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      asked.push(path);
      if (path === "/api/portfolios") return json([{ id: 1, name: "Mine", locale: "en", role }]);
      if (path === "/api/analytics/returns")
        return json({
          by: "tag",
          end: "2026-11-15",
          rows: [],
          all_time: [],
          problems,
          left_out: [],
          approximate: [],
          overlap,
          tags: tagRows,
        });
      if (path === "/api/tags" && request.method === "GET") return json(tags);
      if (path.startsWith("/api/tags/")) {
        writes.push({
          method: request.method,
          path,
          body: request.method === "PATCH" ? await request.json() : null,
        });
        if (failWith) return json({ code: failWith, message: "", details: {} }, 409);
        return request.method === "DELETE" ? new Response(null, { status: 204 }) : json({});
      }
      return json({ code: "not_found" }, 404);
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
});

function renderTable(real = false) {
  window.localStorage.setItem("tik-language", "en");
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  return render(
    <Providers queryClient={client} env="test">
      <TagTable lens={{ currency: "ILS", view: "net" }} scope={{}} real={real} />
    </Providers>,
  );
}

describe("returns by tag", () => {
  it("lists each tag with its value and return, then the untagged and cash lines", async () => {
    renderTable();
    const growth = (await screen.findByRole("rowheader", { name: "Growth" })).closest("tr");
    expect(growth).toHaveTextContent("+12.0%");
    expect(growth).toHaveTextContent("5,000");
    const untagged = screen.getByRole("rowheader", { name: g.untagged }).closest("tr");
    expect(untagged).toHaveTextContent("+3.0%");
    const cash = screen.getByRole("rowheader", { name: g.cash }).closest("tr");
    expect(cash).toHaveTextContent("300");
    expect(within(cash as HTMLElement).queryByText(/%/)).toBeNull(); // no return of its own
    const homes = screen.getByRole("rowheader", { name: g.property }).closest("tr");
    expect(homes).toHaveTextContent(/900.*—/);
    expect(screen.getByText(g.propertyNote)).toBeInTheDocument();
    expect(screen.getByText(g.beforeFees)).toBeInTheDocument();
    expect(screen.queryByText(g.overlap)).toBeNull();
  });

  it("says rows can overlap when a security has more than one tag, and shows real returns", async () => {
    overlap = true;
    renderTable(true);
    expect(await screen.findByText(g.overlap)).toBeInTheDocument();
    expect(screen.getByRole("rowheader", { name: "Growth" }).closest("tr")).toHaveTextContent(
      "+6.0%",
    );
  });

  it("tells the user to add tags from a security when there are none, without asking for returns", async () => {
    tags = [];
    renderTable();
    expect(await screen.findByText(g.empty)).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
    expect(asked.some((p) => p === "/api/analytics/returns")).toBe(false);
  });

  it("says when no tagged security is held", async () => {
    tagRows = [];
    renderTable();
    expect(await screen.findByText(g.noneHeld)).toBeInTheDocument();
  });

  it("shows what failed, and drops the cash note when its row is gone", async () => {
    problems = [{ code: "no_price", text: "no price for Acme", params: { name: "Acme" } }];
    tagRows = [row("tag", "Growth", "5000", 0.12, 1)];
    renderTable();
    expect(await screen.findByRole("rowheader", { name: "Growth" })).toBeInTheDocument();
    expect(screen.getByText(/figure couldn't be computed/i)).toBeInTheDocument();
    expect(screen.queryByText(g.cashNote)).toBeNull();
  });

  it("shows the problems, not the empty state, when every tag row failed", async () => {
    problems = [{ code: "no_price", text: "no price for Acme", params: { name: "Acme" } }];
    tagRows = [];
    renderTable();
    expect(await screen.findByText(/figure couldn't be computed/i)).toBeInTheDocument();
    expect(screen.queryByText(g.empty)).toBeNull();
    expect(screen.queryByText(g.noneHeld)).toBeNull();
  });

  it("lets a manager rename and delete a tag, and shows the error", async () => {
    renderTable();
    fireEvent.click(await screen.findByRole("button", { name: g.manage }));
    const input = await screen.findByRole("textbox", { name: "New name for the tag Growth" });
    fireEvent.change(input, { target: { value: "Growth funds" } });
    fireEvent.click(screen.getAllByRole("button", { name: g.rename })[0] as HTMLElement);
    await waitFor(() => {
      expect(writes).toEqual([
        { method: "PATCH", path: "/api/tags/1", body: { name: "Growth funds" } },
      ]);
    });
    failWith = "tag_exists";
    fireEvent.change(input, { target: { value: "Safe" } });
    fireEvent.click(screen.getAllByRole("button", { name: g.rename })[0] as HTMLElement);
    expect(await screen.findByRole("alert")).toHaveTextContent(g.errors.tag_exists);
    failWith = null;
    fireEvent.click(screen.getByRole("button", { name: "Delete the tag Safe" }));
    expect(writes).toHaveLength(2); // nothing yet: it asks first
    fireEvent.click(screen.getByRole("button", { name: "Yes, delete Safe" }));
    await waitFor(() => {
      expect(writes.at(-1)).toEqual({ method: "DELETE", path: "/api/tags/2", body: null });
    });
    fireEvent.click(screen.getByRole("button", { name: g.hideManage }));
    expect(screen.queryByRole("textbox", { name: /New name/ })).toBeNull();
  });

  it("can cancel a delete, and gives a viewer no tag manager", async () => {
    renderTable();
    fireEvent.click(await screen.findByRole("button", { name: g.manage }));
    fireEvent.click(await screen.findByRole("button", { name: "Delete the tag Safe" }));
    fireEvent.click(screen.getAllByRole("button", { name: en.security.cancel })[0] as HTMLElement);
    expect(screen.getByRole("button", { name: "Delete the tag Safe" })).toBeInTheDocument();
    expect(writes).toEqual([]);
  });

  it("gives a viewer no tag manager", async () => {
    role = "view";
    renderTable();
    await screen.findByText("Growth");
    expect(screen.queryByRole("button", { name: g.manage })).toBeNull();
  });
});
