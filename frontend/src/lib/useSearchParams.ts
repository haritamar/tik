import { useCallback } from "react";
import { useSearchParams as useWouterSearchParams } from "wouter";

type Init = URLSearchParams | ((prev: URLSearchParams) => URLSearchParams);

/**
 * wouter's `useSearchParams`, but emptying the query really empties it: with the hash router,
 * navigating to a path with no "?" leaves the old query in the URL (so a drawer that clears its
 * `?security=` params would stay open).
 */
export function useSearchParams(): [
  URLSearchParams,
  (next: Init, options?: { replace?: boolean }) => void,
] {
  const [params, setParams] = useWouterSearchParams();
  const set = useCallback(
    (init: Init, options?: { replace?: boolean }) => {
      const next = new URLSearchParams(
        typeof init === "function" ? init(new URLSearchParams(window.location.search)) : init,
      );
      if (next.toString() !== "") {
        setParams(next, options);
        return;
      }
      const url = new URL(window.location.href);
      url.search = "";
      window.history[options?.replace ? "replaceState" : "pushState"](null, "", url.href);
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    },
    [setParams],
  );
  return [params, set];
}
