import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Router } from "wouter";
import { memoryLocation } from "wouter/memory-location";

import { renderWithProviders } from "../testing/fakeApi";
import { resetCrashReports } from "./crashReport";
import { ErrorBoundary } from "./ErrorBoundary";

let fail: Error | false = false;
const secret = () => new TypeError("secret 1234 text");
function Broken(): null {
  if (fail) throw fail;
  return null;
}

function setup(path = "/returns") {
  const { hook } = memoryLocation({ path });
  return (
    <Router hook={hook}>
      <ErrorBoundary name="shell">
        <p>header</p>
        <ErrorBoundary name="page:returns" resetKey={path}>
          <Broken />
          <p>page ok</p>
        </ErrorBoundary>
      </ErrorBoundary>
    </Router>
  );
}

let posts: { url: string; body: string }[];
let answer: () => Promise<Response>;

beforeEach(() => {
  fail = secret();
  posts = [];
  answer = () => Promise.resolve(new Response(null, { status: 204 }));
  resetCrashReports();
  vi.spyOn(console, "error").mockImplementation(() => undefined);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url).pathname;
      if (url !== "/api/errors/client") return new Response("{}", { status: 404 }); // the providers'
      posts.push({ url, body: await request.text() });
      return answer();
    }),
  );
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("ErrorBoundary", () => {
  it("shows the fallback, keeps the rest, and sends only the type, path and route", async () => {
    renderWithProviders(setup());
    expect(screen.getByRole("alert")).toHaveTextContent("המסך הזה לא הצליח להיטען");
    expect(screen.getByText("header")).toBeInTheDocument();
    await waitFor(() => {
      expect(posts).toHaveLength(1);
    });
    expect(posts[0]?.url).toBe("/api/errors/client");
    expect(JSON.parse(posts[0]?.body ?? "")).toEqual({
      type: "TypeError",
      path: "shell > page:returns",
      route: "/returns",
    });
    expect(posts[0]?.body).not.toMatch(/secret|1234|text/);
  });

  it("reports an identical crash once per page load", async () => {
    const { unmount } = renderWithProviders(setup());
    await waitFor(() => {
      expect(posts).toHaveLength(1);
    });
    unmount();
    renderWithProviders(setup());
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(posts).toHaveLength(1);
  });

  it("tries again on request", () => {
    renderWithProviders(setup());
    fail = false;
    fireEvent.click(screen.getByRole("button", { name: "ניסיון חוזר" }));
    expect(screen.getByText("page ok")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("reloads the page on request", () => {
    const reload = vi.fn();
    vi.stubGlobal("location", { reload });
    renderWithProviders(setup());
    fireEvent.click(screen.getByRole("button", { name: "רענון" }));
    expect(reload).toHaveBeenCalledOnce();
  });

  it("shows no error when the report can't be sent", async () => {
    answer = () => Promise.reject(new TypeError("offline"));
    renderWithProviders(setup());
    await waitFor(() => {
      expect(posts).toHaveLength(1);
    });
    expect(screen.getAllByRole("alert")).toHaveLength(1); // the fallback alone
    expect(screen.getByText("header")).toBeInTheDocument();
  });

  it("starts a page fresh when its route changes", () => {
    const { rerender } = renderWithProviders(setup("/returns"));
    expect(screen.getByRole("alert")).toBeInTheDocument();
    fail = false;
    rerender(<>{setup("/costs")}</>);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it.each([
    "Failed to fetch dynamically imported module: /assets/Page-ab12.js",
    "Unable to preload CSS for /assets/Page-ab12.css",
  ])("reloads on 'Try again' when a page's code can't be loaded (%s)", async (message) => {
    const reload = vi.fn();
    vi.stubGlobal("location", { reload });
    fail = new TypeError(message);
    const { hook } = memoryLocation({ path: "/returns" });
    renderWithProviders(
      <Router hook={hook}>
        <ErrorBoundary name="page:returns">
          <Broken />
        </ErrorBoundary>
      </Router>,
    );
    fireEvent.click(screen.getByRole("button", { name: "ניסיון חוזר" }));
    expect(reload).toHaveBeenCalledOnce();
    await waitFor(() => {
      expect(posts).toHaveLength(1);
    });
    expect(posts[0]?.body).not.toMatch(/dynamically|preload|assets/); // the message isn't sent
  });

  it("renders its children when nothing fails", () => {
    fail = false;
    render(<>{setup()}</>);
    expect(screen.getByText("page ok")).toBeInTheDocument();
  });

  it("reports a route it doesn't know as a pattern, never the path", async () => {
    renderWithProviders(setup("/securities/4242"));
    await waitFor(() => {
      expect(posts).toHaveLength(1);
    });
    const sent = JSON.parse(posts[0]?.body ?? "{}") as { route: string };
    expect(sent.route).toBe("/not-found");
  });
});
