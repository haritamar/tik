import { useSyncExternalStore } from "react";
import { navigate } from "wouter/use-hash-location";

// wouter's hash hook re-reads the route on `hashchange` only. Browsers fire no `hashchange` on
// back/forward when the query changes together with the hash (`/?a=1#/returns` -> `/#/`), only
// `popstate`, so the page would stay on the old route. This one listens to both.

const currentPath = () => "/" + window.location.hash.replace(/^#?\/?/, "");

function subscribe(callback: () => void) {
  window.addEventListener("hashchange", callback);
  window.addEventListener("popstate", callback);
  return () => {
    window.removeEventListener("hashchange", callback);
    window.removeEventListener("popstate", callback);
  };
}

export const useHashLocation = (): [string, typeof navigate] => [
  useSyncExternalStore(subscribe, currentPath, () => "/"),
  navigate,
];

// Links render as "#/path", as with wouter's own hook.
useHashLocation.hrefs = (href: string) => "#" + href;
