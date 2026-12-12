import { type QueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

import { api } from "./client";
import { MANY_FILES_KEY } from "./keys";

// The UI picks up changes made outside it (a CLI import or refresh): `GET /data-version` is a
// cheap token that changes with any write to the database. While the tab is visible and the
// user active, it is checked once a minute, and at once when the tab returns or the user
// does something after a pause. A change invalidates every query: the old data stays on screen
// while it is refetched. Hidden or idle tabs make no requests (hosted, an idle tab shouldn't
// keep an instance busy), and neither does a tab that is saving many files one by one.
// Reloads never stack: while queries are still fetching, a change is only remembered, and the
// page is reloaded once when they finish (the server's import queue changes the token every few
// seconds, and a reload of the Data page takes longer than that on one vCPU, old#568).

export const POLL_MS = 60_000;
export const IDLE_MS = 5 * 60_000;
const INPUT_EVENTS = ["pointerdown", "pointermove", "keydown", "scroll", "wheel", "touchstart"];

export function useDataVersion(client: QueryClient, pollMs = POLL_MS, idleMs = IDLE_MS): void {
  useEffect(() => {
    let known: string | null = null;
    let lastInput = Date.now();
    let checking = false;
    let owed = false; // the token moved while queries were fetching

    const reload = () => {
      if (client.isFetching() > 0) {
        owed = true;
        return;
      }
      owed = false;
      void client.invalidateQueries();
    };
    const unsubscribe = client.getQueryCache().subscribe(() => {
      if (owed && client.isFetching() === 0) reload();
    });

    const active = () => !document.hidden && Date.now() - lastInput < idleMs;
    const check = async () => {
      if (checking || client.isMutating({ mutationKey: MANY_FILES_KEY }) > 0) return;
      checking = true;
      try {
        const { data } = await api.GET("/api/data-version");
        if (data) {
          if (known !== null && data.version !== known) reload();
          known = data.version;
        }
      } catch {
        // The server may be restarting: the next check tries again.
      } finally {
        checking = false;
      }
    };
    const resume = () => {
      lastInput = Date.now();
      void check();
    };
    const onInput = () => {
      if (Date.now() - lastInput >= idleMs) resume();
      else lastInput = Date.now();
    };
    const onVisible = () => {
      if (!document.hidden) resume();
    };

    void check(); // the baseline
    const timer = window.setInterval(() => {
      if (active()) void check();
    }, pollMs);
    for (const name of INPUT_EVENTS) window.addEventListener(name, onInput, { passive: true });
    window.addEventListener("focus", onVisible);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      unsubscribe();
      window.clearInterval(timer);
      for (const name of INPUT_EVENTS) window.removeEventListener(name, onInput);
      window.removeEventListener("focus", onVisible);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [client, pollMs, idleMs]);
}
