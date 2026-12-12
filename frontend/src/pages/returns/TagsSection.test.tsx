import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import { createQueryClient, Providers } from "../../app/Providers";
import en from "../../i18n/en.json";
import { TagsSection } from "./TagsSection";

// The drawer's tags against a stubbed API (in English). Invented names.

const g = en.tags;

let role: "manage" | "view";
let tags: { id: number; name: string; security_ids: number[] }[];
let failWith: string | null;
const writes: { method: string; path: string; body: unknown }[] = [];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  role = "manage";
  failWith = null;
  writes.length = 0;
  tags = [
    { id: 1, name: "Growth", security_ids: [5] },
    { id: 2, name: "Safe", security_ids: [] },
  ];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      if (path === "/api/portfolios") return json([{ id: 1, name: "Mine", locale: "en", role }]);
      if (path === "/api/tags" && request.method === "GET") return json(tags);
      if (request.method === "GET") return json({ code: "not_found" }, 404);
      const body = (await request.json()) as unknown;
      writes.push({ method: request.method, path, body });
      if (failWith) return json({ code: failWith, message: "", details: {} }, 422);
      if (path === "/api/tags") {
        const made = { id: 3, name: (body as { name: string }).name, security_ids: [] };
        tags = [...tags, made];
        return json(made, 201);
      }
      if (path === "/api/securities/5/tags") {
        const ids = (body as { tag_ids: number[] }).tag_ids;
        tags = tags.map((x) => ({
          ...x,
          security_ids: ids.includes(x.id) ? [5] : [],
        }));
        return json(tags);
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

function renderSection() {
  window.localStorage.setItem("tik-language", "en");
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  return render(
    <Providers queryClient={client} env="test">
      <TagsSection securityId={5} />
    </Providers>,
  );
}

describe("a security's tags", () => {
  it("shows its tags as chips and the other tags to add", async () => {
    renderSection();
    expect(await screen.findByText("Growth")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove the tag Growth" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "+ Safe" })).toBeInTheDocument();
  });

  it("adds an existing tag with a click, and keeps the ones it has", async () => {
    renderSection();
    fireEvent.click(await screen.findByRole("button", { name: "+ Safe" }));
    await waitFor(() => {
      expect(writes).toEqual([
        { method: "PUT", path: "/api/securities/5/tags", body: { tag_ids: [1, 2] } },
      ]);
    });
    expect(await screen.findByRole("button", { name: "Remove the tag Safe" })).toBeInTheDocument();
  });

  it("creates a tag by typing a new name, then puts it on the security", async () => {
    renderSection();
    fireEvent.change(await screen.findByLabelText(g.newLabel), { target: { value: " Dream " } });
    fireEvent.click(screen.getByRole("button", { name: g.add }));
    await waitFor(() => {
      expect(writes.map((w) => `${w.method} ${w.path}`)).toEqual([
        "POST /api/tags",
        "PUT /api/securities/5/tags",
      ]);
    });
    expect(writes[0]?.body).toEqual({ name: "Dream" });
    expect(writes[1]?.body).toEqual({ tag_ids: [1, 3] });
    expect(await screen.findByText("Dream")).toBeInTheDocument();
  });

  it("uses an existing tag when the typed name matches one, ignoring case", async () => {
    renderSection();
    fireEvent.change(await screen.findByLabelText(g.newLabel), { target: { value: "safe" } });
    fireEvent.click(screen.getByRole("button", { name: g.add }));
    await waitFor(() => {
      expect(writes).toEqual([
        { method: "PUT", path: "/api/securities/5/tags", body: { tag_ids: [1, 2] } },
      ]);
    });
  });

  it("removes a tag, and words an error", async () => {
    renderSection();
    failWith = "unknown_tag";
    fireEvent.click(await screen.findByRole("button", { name: "Remove the tag Growth" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(g.errors.unknown_tag);
    failWith = null;
    fireEvent.click(screen.getByRole("button", { name: "Remove the tag Growth" }));
    await waitFor(() => {
      expect(writes.at(-1)).toEqual({
        method: "PUT",
        path: "/api/securities/5/tags",
        body: { tag_ids: [] },
      });
    });
    expect(await screen.findByText(g.none)).toBeInTheDocument();
  });

  it("is read-only for a viewer", async () => {
    role = "view";
    renderSection();
    expect(await screen.findByText("Growth")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByLabelText(g.newLabel)).toBeNull();
  });

  it("says when a security has no tags", async () => {
    role = "view";
    tags = [{ id: 1, name: "Growth", security_ids: [] }];
    renderSection();
    expect(await screen.findByText(g.none)).toBeInTheDocument();
  });
});
