import { afterEach, describe, expect, it, vi } from "vitest";

import {
  api,
  ApiFailure,
  CSRF_HEADER,
  getCurrentPortfolio,
  PORTFOLIO_HEADER,
  setCurrentPortfolio,
  unwrap,
  unwrapEmpty,
} from "./client";
import { forPortfolio } from "./keys";

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("api client", () => {
  afterEach(() => {
    setCurrentPortfolio(null);
    vi.unstubAllGlobals();
  });

  it("sends the chosen portfolio on every request", async () => {
    const fetch = vi.fn<(request: Request) => Promise<Response>>(() => Promise.resolve(json([])));
    vi.stubGlobal("fetch", fetch);
    setCurrentPortfolio(7);
    expect(getCurrentPortfolio()).toBe(7);
    await api.GET("/api/portfolios");
    expect(fetch.mock.calls[0]?.[0].headers.get(PORTFOLIO_HEADER)).toBe("7");
  });

  it("lets a query's own portfolio win over the current one", async () => {
    const fetch = vi.fn<(request: Request) => Promise<Response>>(() => Promise.resolve(json([])));
    vi.stubGlobal("fetch", fetch);
    setCurrentPortfolio(7);
    await api.GET("/api/health/quiet", forPortfolio(3));
    expect(fetch.mock.calls[0]?.[0].headers.get(PORTFOLIO_HEADER)).toBe("3");
    await api.GET("/api/health/quiet", forPortfolio(null));
    expect(fetch.mock.calls[1]?.[0].headers.get(PORTFOLIO_HEADER)).toBe("7");
  });

  it("marks every request as the app's own with the CSRF header", async () => {
    const fetch = vi.fn<(request: Request) => Promise<Response>>(() => Promise.resolve(json([])));
    vi.stubGlobal("fetch", fetch);
    await api.GET("/api/portfolios");
    await api.POST("/api/auth/logout");
    expect(fetch.mock.calls.map(([r]) => r.headers.get(CSRF_HEADER))).toEqual(["1", "1"]);
  });

  it("sends no portfolio before one is chosen", async () => {
    const fetch = vi.fn<(request: Request) => Promise<Response>>(() => Promise.resolve(json([])));
    vi.stubGlobal("fetch", fetch);
    await api.GET("/api/portfolios");
    expect(fetch.mock.calls[0]?.[0].headers.has(PORTFOLIO_HEADER)).toBe(false);
  });

  it("unwraps data, and turns an error response into its code", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve(json([{ id: 1, name: "x", locale: "he", role: "manage" }])),
    );
    expect(unwrap(await api.GET("/api/portfolios"))).toHaveLength(1);

    vi.stubGlobal("fetch", () =>
      Promise.resolve(json({ code: "portfolio_not_found", message: "no", details: {} }, 404)),
    );
    const failure = (() => api.GET("/api/portfolios").then(unwrap))();
    await expect(failure).rejects.toBeInstanceOf(ApiFailure);
    await expect(failure).rejects.toMatchObject({ code: "portfolio_not_found", status: 404 });

    vi.stubGlobal("fetch", () => Promise.reject(new TypeError("Failed to fetch")));
    await expect(api.GET("/api/portfolios")).rejects.toMatchObject({
      code: "network",
      status: null,
    });

    vi.stubGlobal("fetch", () => Promise.resolve(json("oops", 500)));
    await expect(api.GET("/api/portfolios").then(unwrap)).rejects.toMatchObject({
      code: "unknown",
    });
  });

  it("takes an empty answer as done only when its status says so", async () => {
    const answer = (status: number) => {
      const headers = { "Content-Length": "0" };
      vi.stubGlobal("fetch", () => Promise.resolve(new Response(null, { status, headers })));
      return api.POST("/api/auth/logout-all").then(unwrapEmpty);
    };
    await expect(answer(204)).resolves.toBeUndefined();
    await expect(answer(503)).rejects.toMatchObject({ code: "unknown", status: 503 });
  });
});
