import { type QueryKey, useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

import { setTapped, setTappedFile } from "./tapped";

/** Reads the list again when a notification comes while tik is open (public/sw.js says so). */
export function useRereadOnNotification(queryKey: QueryKey): void {
  const client = useQueryClient();
  useEffect(() => {
    if (!("serviceWorker" in navigator)) return;
    const { serviceWorker } = navigator;
    const reread = () => void client.invalidateQueries({ queryKey });
    serviceWorker.addEventListener("message", reread);
    return () => {
      serviceWorker.removeEventListener("message", reread);
    };
  }, [client, queryKey]);
}

/**
 * The address a tap opened tik with, `#/data?portfolio=7`, made the plain page's. An assistant's link
 * to what it prepared has the file on Data too (`&file=12`).
 */
function readAddress(): void {
  const [, page, id, file] =
    /^(#\/[^?]*)\?portfolio=(\d+)(?:&file=(\d+))?$/.exec(window.location.hash) ?? [];
  if (page === undefined) return;
  window.history.replaceState(window.history.state, "", page);
  setTapped(Number(id));
  setTappedFile(file === undefined ? null : Number(file));
}

/**
 * A tap on a notification: the service worker (public/sw.js) opens tik at the page, or says which
 * one when tik is open, and the portfolio it is about. Called before the first render, so that its
 * listeners come first and no page sees the address with the portfolio in it.
 */
export function followNotifications(): void {
  readAddress();
  // A browser may open the address in the window that is there.
  window.addEventListener("popstate", readAddress);
  window.addEventListener("hashchange", readAddress);
  if (!("serviceWorker" in navigator)) return;
  navigator.serviceWorker.addEventListener("message", ({ data }: MessageEvent<unknown>) => {
    if (typeof data !== "object" || data === null || !("open" in data)) return;
    const page = data.open;
    // Only ever a page of the app; the same one changes nothing.
    if (typeof page !== "string" || !page.startsWith("/#/")) return;
    if ("portfolio" in data && typeof data.portfolio === "number") setTapped(data.portfolio);
    window.location.hash = page.slice(1);
  });
}
