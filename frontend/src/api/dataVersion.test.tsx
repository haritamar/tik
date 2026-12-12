import { QueryClient } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { IDLE_MS, POLL_MS, useDataVersion } from "./dataVersion";
import { MANY_FILES_KEY } from "./keys";

let version: string;
let requests: number;
let client: QueryClient;
let invalidate: ReturnType<typeof vi.spyOn>;

function setHidden(hidden: boolean) {
  Object.defineProperty(document, "hidden", { value: hidden, configurable: true });
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  version = "v1";
  requests = 0;
  setHidden(false);
  vi.stubGlobal(
    "fetch",
    vi.fn(() => {
      requests += 1;
      return Promise.resolve(
        new Response(JSON.stringify({ version }), {
          headers: { "Content-Type": "application/json" },
        }),
      );
    }),
  );
  client = new QueryClient();
  invalidate = vi.spyOn(client, "invalidateQueries");
});

afterEach(() => {
  setHidden(false);
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("useDataVersion", () => {
  it("invalidates everything when the token changes, and not otherwise", async () => {
    renderHook(() => {
      useDataVersion(client);
    });
    await advance(0);
    expect(requests).toBe(1); // the baseline
    await advance(POLL_MS);
    await advance(POLL_MS);
    expect(requests).toBe(3);
    expect(invalidate).not.toHaveBeenCalled();
    version = "v2";
    await advance(POLL_MS);
    expect(invalidate).toHaveBeenCalledTimes(1);
    await advance(POLL_MS);
    expect(invalidate).toHaveBeenCalledTimes(1); // the new token is the baseline now
  });

  it("checks once a minute", async () => {
    expect(POLL_MS).toBe(60_000);
    renderHook(() => {
      useDataVersion(client);
    });
    await advance(0);
    await advance(59_999);
    expect(requests).toBe(1);
    await advance(1);
    expect(requests).toBe(2);
  });

  it("never stacks reloads: a change while queries fetch reloads once they finish", async () => {
    renderHook(() => {
      useDataVersion(client);
    });
    await advance(0);
    let finish = () => {};
    const slow = client.query({
      queryKey: ["slow"],
      queryFn: () =>
        new Promise<number>((resolve) => {
          finish = () => {
            resolve(1);
          };
        }),
    });
    for (const next of ["v2", "v3", "v4"]) {
      version = next;
      await advance(POLL_MS);
    }
    expect(requests).toBe(4);
    expect(invalidate).not.toHaveBeenCalled();
    await act(async () => {
      finish();
      await slow;
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(invalidate).toHaveBeenCalledTimes(1);
    await advance(POLL_MS);
    expect(invalidate).toHaveBeenCalledTimes(1); // v4 is the baseline now
  });

  it("waits while many files are being saved, and checks again after", async () => {
    renderHook(() => {
      useDataVersion(client);
    });
    await advance(0);
    let finish = () => {};
    const saving = client
      .getMutationCache()
      .build(client, {
        mutationKey: [...MANY_FILES_KEY, "approve", 1],
        mutationFn: () =>
          new Promise<void>((resolve) => {
            finish = resolve;
          }),
      })
      .execute(undefined);
    version = "v2";
    await advance(POLL_MS * 3);
    expect(requests).toBe(1);
    finish();
    await saving;
    await advance(POLL_MS);
    expect(invalidate).toHaveBeenCalledTimes(1);
  });

  it("makes no request while the tab is hidden, and checks at once when it returns", async () => {
    renderHook(() => {
      useDataVersion(client);
    });
    await advance(0);
    setHidden(true);
    await advance(POLL_MS * 3);
    expect(requests).toBe(1);
    version = "v2";
    setHidden(false);
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(requests).toBe(2);
    expect(invalidate).toHaveBeenCalledTimes(1);
  });

  it("pauses after five minutes without input, and resumes with a check on input", async () => {
    renderHook(() => {
      useDataVersion(client);
    });
    await advance(0);
    await advance(IDLE_MS + POLL_MS);
    const paused = requests;
    await advance(POLL_MS * 5);
    expect(requests).toBe(paused);
    version = "v2";
    await act(async () => {
      window.dispatchEvent(new Event("keydown"));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(requests).toBe(paused + 1);
    expect(invalidate).toHaveBeenCalledTimes(1);
    await advance(POLL_MS);
    expect(requests).toBe(paused + 2); // polling again
  });

  it("input keeps an active user from going idle, and focus checks at once", async () => {
    renderHook(() => {
      useDataVersion(client);
    });
    await advance(0);
    for (let i = 0; i < 6; i += 1) {
      await advance(IDLE_MS / 2);
      window.dispatchEvent(new Event("pointermove"));
    }
    const before = requests;
    await advance(POLL_MS);
    expect(requests).toBe(before + 1); // still polling after 15 minutes of activity
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(requests).toBe(before + 2);
  });

  it("survives a failing request and stops on unmount", async () => {
    const { unmount } = renderHook(() => {
      useDataVersion(client);
    });
    await advance(0);
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.reject(new Error("down"))),
    );
    await advance(POLL_MS);
    expect(invalidate).not.toHaveBeenCalled();
    unmount();
    const calls = requests;
    await advance(POLL_MS * 3);
    expect(requests).toBe(calls);
  });
});
