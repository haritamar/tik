import { useSyncExternalStore } from "react";

// Whether the server has answered "signed out" (401 `signed_out`) to any request. The app then
// shows the sign-in page instead of the pages. Signing in reloads the page, so it never resets.

let signedOut = false;
const listeners = new Set<() => void>();

export function markSignedOut(): void {
  if (signedOut) return;
  signedOut = true;
  listeners.forEach((listener) => {
    listener();
  });
}

/** For tests: back to "not known to be signed out". */
export function resetSignedOut(): void {
  signedOut = false;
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

export function useSignedOut(): boolean {
  return useSyncExternalStore(
    subscribe,
    () => signedOut,
    () => false,
  );
}
