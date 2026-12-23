import { useSyncExternalStore } from "react";

interface Tapped {
  id: number;
  /** When (ms): only a list read since says whether it is there. */
  at: number;
}

/** An id that a link or a notification named, until the page it is for has used it. Kept for the
 * tab, so it is still there after signing in (which loads the page again). */
function keep(key: string) {
  const listeners = new Set<() => void>();

  function stored(): Tapped | null {
    try {
      const id = Number(window.sessionStorage.getItem(key));
      return Number.isInteger(id) && id > 0 ? { id, at: Date.now() } : null;
    } catch {
      return null;
    }
  }

  let tapped = stored();

  function set(id: number | null): void {
    tapped = id === null ? null : { id, at: Date.now() };
    try {
      if (id === null) window.sessionStorage.removeItem(key);
      else window.sessionStorage.setItem(key, String(id));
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

  return { set, use: () => useSyncExternalStore(subscribe, () => tapped) };
}

// The portfolio of the notification that was just tapped, until PortfolioProvider has opened it or
// found that the user can't.
const portfolio = keep("tik-tapped-portfolio");
export const setTapped = portfolio.set;
export const useTapped = portfolio.use;

// The file on Data that a link named (`#/data?portfolio=7&file=12`), until Data has shown it or
// found that it doesn't wait.
const file = keep("tik-tapped-file");
export const setTappedFile = file.set;
export const useTappedFile = file.use;
