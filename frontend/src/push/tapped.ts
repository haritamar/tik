import { useSyncExternalStore } from "react";

// The portfolio of the notification that was just tapped, until PortfolioProvider has opened it or
// found that the user can't. Kept for the tab, so it is still there after signing in (which loads
// the page again).

const KEY = "tik-tapped-portfolio";
const listeners = new Set<() => void>();

function stored(): number | null {
  try {
    const id = Number(window.sessionStorage.getItem(KEY));
    return Number.isInteger(id) && id > 0 ? id : null;
  } catch {
    return null;
  }
}

let tapped = stored();

export function setTapped(id: number | null): void {
  tapped = id;
  try {
    if (id === null) window.sessionStorage.removeItem(KEY);
    else window.sessionStorage.setItem(KEY, String(id));
  } catch {
    // Storage blocked: it lasts for this page only.
  }
  listeners.forEach((listener) => {
    listener();
  });
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export const useTapped = () => useSyncExternalStore(subscribe, () => tapped);
