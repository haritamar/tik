import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../api/client";
import { App } from "../App";
import { createQueryClient, Providers } from "../app/Providers";
import en from "../i18n/en.json";
import type { AccessRequest, Person } from "./peopleApi";

// Settings' People and the main screen's notice, for an admin of a hosted tik (a stubbed API).

const w = en.settings.people;
const WAITING = "new@example.com";

let people: Person[];
let requests: AccessRequest[];
let me: { is_local: boolean; is_admin: boolean };
let failList: boolean;
const sent: { call: string; body: unknown }[] = [];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const refused = (code: string, status: number) => json({ code, message: "", details: {} }, status);

function person(email: string, over: Partial<Person> = {}): Person {
  return { id: null, email, name: null, allowed_by: "app", signed_in: false, ...over };
}

async function answer(request: Request): Promise<Response> {
  const path = new URL(request.url).pathname;
  const body: unknown = request.method === "POST" ? await request.json() : null;
  sent.push({ call: `${request.method} ${path}`, body });
  if (path === "/api/me")
    return json({ id: 1, email: "boss@example.com", name: "Boss", locale: "en", ...me });
  if (path === "/api/portfolios") return json([]);
  if (path === "/api/me/invitations" || path === "/api/me/keys") return json([]);
  if (path === "/api/feedback/mine") return json({ feedback: [], errors: [] });
  if (!path.startsWith("/api/people")) return refused("not_found", 404);
  if (request.method === "GET")
    return failList ? refused("internal", 500) : json({ people, requests });
  if (request.method === "DELETE") {
    const id = Number(path.split("/").pop());
    if (!people.some((p) => p.id === id)) return refused("person_not_found", 404);
    people = people.filter((p) => p.id !== id);
    return new Response(null, { status: 204 });
  }
  const { email } = body as { email: string };
  if (path === "/api/people") {
    if (people.some((p) => p.email === email)) return refused("already_allowed", 409);
    people = [...people, person(email, { id: 9 })];
    return new Response(null, { status: 204 });
  }
  if (!requests.some((r) => r.email === email)) return refused("request_not_found", 404);
  requests = requests.filter((r) => r.email !== email);
  if (path.endsWith("/approve")) people = [...people, person(email, { id: 9 })];
  return new Response(null, { status: 204 });
}

function renderAt(hash: string) {
  window.location.hash = hash;
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  render(
    <Providers queryClient={client} env="test">
      <App />
    </Providers>,
  );
}

const section = () => screen.findByRole("region", { name: w.title });
const asked = () => sent.some((s) => s.call === "GET /api/people");

beforeEach(() => {
  sent.length = 0;
  failList = false;
  me = { is_local: false, is_admin: true };
  people = [
    person("boss@example.com", { name: "Boss", allowed_by: "admin", signed_in: true }),
    person("dan@example.com", { allowed_by: "settings" }),
    person("noa@example.com", { id: 4, name: "Noa", signed_in: true }),
  ];
  requests = [{ email: WAITING, asked_by: [{ name: "Noa", email: "noa@example.com" }] }];
  window.localStorage.setItem("tik-language", "en");
  vi.stubGlobal("fetch", vi.fn(answer));
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
  window.location.hash = "";
});

describe("the notice on the main screen", () => {
  it("says how many wait and leads to People", async () => {
    renderAt("#/");
    expect(await screen.findByText("1 person is waiting for your approval")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: en.people.open })).toHaveAttribute(
      "href",
      "#/settings",
    );
  });

  it("isn't there when nobody waits", async () => {
    requests = [];
    renderAt("#/");
    await waitFor(() => {
      expect(asked()).toBe(true);
    });
    expect(screen.queryByRole("link", { name: en.people.open })).toBeNull();
  });
});

describe("People", () => {
  it.each([
    ["someone who isn't an admin", { is_local: false, is_admin: false }],
    ["the local user", { is_local: true, is_admin: true }],
  ])("isn't there, or asked for, for %s", async (_who, who) => {
    me = who;
    renderAt("#/settings");
    expect(await screen.findByText(en.settings.title, { selector: "h1" })).toBeInTheDocument();
    await waitFor(() => {
      expect(sent.some((s) => s.call === "GET /api/me")).toBe(true);
    });
    window.location.hash = "#/";
    expect(screen.queryByRole("region", { name: w.title })).toBeNull();
    expect(asked()).toBe(false);
  });

  it("lists who can sign in, removing only those added in the app", async () => {
    renderAt("#/settings");
    const card = await section();
    expect(await within(card).findByText("dan@example.com")).toBeInTheDocument();
    expect(within(card).getByText(new RegExp(w.allowedBy.settings))).toBeInTheDocument();
    expect(within(card).getAllByRole("button", { name: /^Remove / })).toHaveLength(1);

    const remove = { name: "Remove noa@example.com" };
    fireEvent.click(within(card).getByRole("button", remove));
    fireEvent.click(within(card).getByRole("button", { name: en.settings.cancel }));
    fireEvent.click(within(card).getByRole("button", remove));
    expect(sent.some((s) => s.call.startsWith("DELETE"))).toBe(false); // asks first
    fireEvent.click(within(card).getByRole("button", { name: w.confirmYes }));
    await waitFor(() => {
      expect(within(card).queryByRole("button", remove)).toBeNull();
    });
    expect(sent.map((s) => s.call)).toContain("DELETE /api/people/4");
  });

  it("approves a request, which names who asked", async () => {
    renderAt("#/settings");
    const card = await section();
    const approve = await within(card).findByRole("button", { name: `Approve ${WAITING}` });
    const row = approve.closest("li");
    expect(row).toHaveTextContent("Invited by Noa · noa@example.com");
    fireEvent.click(approve);
    await waitFor(() => {
      expect(within(card).queryByText(w.requestsTitle)).toBeNull();
    });
    expect(within(card).getByRole("button", { name: `Remove ${WAITING}` })).toBeInTheDocument();
    expect(sent).toContainEqual({
      call: "POST /api/people/requests/approve",
      body: { email: WAITING },
    });
  });

  it("refuses a request", async () => {
    renderAt("#/settings");
    const card = await section();
    fireEvent.click(await within(card).findByRole("button", { name: `Refuse ${WAITING}` }));
    await waitFor(() => {
      expect(within(card).queryByText(WAITING)).toBeNull();
    });
    expect(sent.map((s) => s.call)).toContain("POST /api/people/requests/refuse");
  });

  it("says when a request was settled meanwhile", async () => {
    renderAt("#/settings");
    const card = await section();
    const approve = await within(card).findByRole("button", { name: `Approve ${WAITING}` });
    requests = [];
    fireEvent.click(approve);
    expect(await within(card).findByRole("alert")).toHaveTextContent(w.errors.request_not_found);
    expect(within(card).queryByText(WAITING)).toBeNull();
  });

  it("adds an email, and refuses one that isn't or that can already sign in", async () => {
    renderAt("#/settings");
    const card = await section();
    await within(card).findByText("dan@example.com");
    const field = within(card).getByLabelText(w.email);
    const submit = within(card).getByRole("button", { name: w.add });
    fireEvent.change(field, { target: { value: "nope" } });
    fireEvent.click(submit);
    expect(await within(card).findByRole("alert")).toHaveTextContent(w.errors.invalid_email);
    fireEvent.change(field, { target: { value: "dan@example.com" } });
    fireEvent.click(submit);
    expect(await within(card).findByText(w.errors.already_allowed)).toBeInTheDocument();
    fireEvent.change(field, { target: { value: " eli@example.com " } });
    fireEvent.click(submit);
    expect(
      await within(card).findByRole("button", { name: "Remove eli@example.com" }),
    ).toBeInTheDocument();
    expect(field).toHaveValue("");
    expect(within(card).queryByRole("alert")).toBeNull();
  });

  it("offers to try again when the list fails", async () => {
    failList = true;
    renderAt("#/settings");
    const card = await section();
    const retry = await within(card).findByRole("button", { name: en.errors.retry });
    failList = false;
    fireEvent.click(retry);
    expect(await within(card).findByText("dan@example.com")).toBeInTheDocument();
  });
});
