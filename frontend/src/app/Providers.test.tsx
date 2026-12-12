import { QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api, ApiFailure, unwrap } from "../api/client";
import { createQueryClient, retryDelay, shouldRetry } from "./Providers";

let statuses: number[];
let requests: number;

function respond(status: number): Response {
  const body = status === 200 ? { version: "v1" } : { code: "busy", message: "x", details: {} };
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  requests = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(() => {
      const status = statuses[Math.min(requests, statuses.length - 1)] ?? 200;
      requests += 1;
      return Promise.resolve(respond(status));
    }),
  );
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function renderQuery() {
  const client = createQueryClient();
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(
    () =>
      useQuery({
        queryKey: ["version"],
        queryFn: async () => unwrap(await api.GET("/api/data-version")),
      }),
    { wrapper },
  );
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe("the query client's retries", () => {
  it("asks a busy server again with backoff, and succeeds without an error", async () => {
    statuses = [429, 503, 200];
    const { result } = renderQuery();
    await advance(0);
    expect(requests).toBe(1);
    await advance(1999);
    expect(requests).toBe(1); // waits 2 s before the first retry
    await advance(1);
    expect(requests).toBe(2);
    await advance(4000);
    expect(requests).toBe(3);
    await advance(100); // the response is read
    expect(result.current.isError).toBe(false);
    expect(result.current.data).toEqual({ version: "v1" });
  });

  it("shows the error after about 30 s of a busy server", async () => {
    statuses = [429];
    const { result } = renderQuery();
    await advance(29_999);
    expect(result.current.isError).toBe(false);
    await advance(1);
    expect(requests).toBe(5); // the first request and four retries: 2 + 4 + 8 + 16 s
    await advance(100);
    expect(result.current.isError).toBe(true);
  });

  it("doesn't ask again after a 400", async () => {
    statuses = [400, 200];
    const { result } = renderQuery();
    await advance(60_000);
    expect(requests).toBe(1);
    expect(result.current.isError).toBe(true);
  });

  it("asks once more after a 500 or no response, as before", () => {
    expect(shouldRetry(0, new ApiFailure("internal_error", 500))).toBe(true);
    expect(shouldRetry(1, new ApiFailure("internal_error", 500))).toBe(false);
    expect(shouldRetry(0, new ApiFailure("network", null))).toBe(true);
    expect(shouldRetry(0, new Error("bug"))).toBe(true);
    expect(shouldRetry(0, new ApiFailure("not_found", 404))).toBe(false);
    expect(shouldRetry(3, new ApiFailure("busy", 504))).toBe(true);
    expect(shouldRetry(4, new ApiFailure("busy", 504))).toBe(false);
    expect(retryDelay(0, new ApiFailure("internal_error", 500))).toBe(1000);
    expect(retryDelay(9, new ApiFailure("internal_error", 500))).toBe(30_000);
  });
});
