import { type QueryKey, useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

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

/** A tap on a notification while tik is open: the service worker (public/sw.js) says which page. */
export function followNotifications(): void {
  if (!("serviceWorker" in navigator)) return;
  navigator.serviceWorker.addEventListener("message", ({ data }: MessageEvent<unknown>) => {
    if (typeof data !== "object" || data === null || !("open" in data)) return;
    const page = data.open;
    // Only ever a page of the app; the same one changes nothing.
    if (typeof page === "string" && page.startsWith("/#/")) window.location.hash = page.slice(1);
  });
}
