import { useMediaQuery } from "@mantine/hooks";
import { useSyncExternalStore } from "react";

import { useMe } from "../auth/useMe";

// Adding tik to a phone's home screen: which phone this is, whether tik already runs as the
// installed app, the browser's own install prompt (Android) and whether the banner was put away.

export const INSTALL_DISMISSED_KEY = "tik-install-dismissed";
export const STANDALONE_QUERY = "(display-mode: standalone)";

export type Phone = "iphone" | "android";

/** Chrome's event for installing from the page (not in TypeScript's DOM types). */
interface InstallPromptEvent extends Event {
  prompt: () => Promise<unknown>;
  userChoice: Promise<{ outcome: "accepted" | "dismissed" }>;
}

interface InstallState {
  /** The prompt the browser offers; it can be shown once. */
  prompt: InstallPromptEvent | null;
  /** Installed from this page, which itself stays a browser tab. */
  installed: boolean;
  /** Put away during this visit, also when the browser's storage is unavailable. */
  dismissed: boolean;
}

const INITIAL: InstallState = { prompt: null, installed: false, dismissed: false };
let state = INITIAL;
const listeners = new Set<() => void>();

function update(patch: Partial<InstallState>): void {
  state = { ...state, ...patch };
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

function storedDismissed(): boolean {
  try {
    return window.localStorage.getItem(INSTALL_DISMISSED_KEY) !== null;
  } catch {
    return false;
  }
}

/** Hides the banner for good on this device (for this visit, if storage is unavailable). */
export function dismissInstall(): void {
  try {
    window.localStorage.setItem(INSTALL_DISMISSED_KEY, "1");
  } catch {
    // Storage blocked: it stays away until the page is loaded again.
  }
  update({ dismissed: true });
}

function markInstalled(): void {
  update({ installed: true, prompt: null });
  dismissInstall();
}

/** For tests: as when the page has just loaded. */
export function resetInstall(): void {
  update(INITIAL);
}

/** A tablet is neither: an iPad calls itself a Mac, an Android tablet leaves out "Mobile". */
export function phoneOf(userAgent: string): Phone | null {
  if (/iPhone|iPod/.test(userAgent)) return "iphone";
  if (/Android/.test(userAgent) && /Mobile/.test(userAgent)) return "android";
  return null;
}

// Listened to from the first load: the browser sends it once, often before anything is drawn.
window.addEventListener("beforeinstallprompt", (event) => {
  if (phoneOf(navigator.userAgent) === null) return; // a computer keeps its browser's own offer
  event.preventDefault();
  update({ prompt: event as InstallPromptEvent });
});
window.addEventListener("appinstalled", markInstalled);

/** Opens the browser's install prompt. If the user declines, the written steps are left. */
async function install(prompt: InstallPromptEvent): Promise<void> {
  update({ prompt: null });
  try {
    await prompt.prompt();
    if ((await prompt.userChoice).outcome === "accepted") markInstalled();
  } catch {
    // The browser refused to show it: the written steps are left.
  }
}

export function useInstall() {
  const { prompt, installed, dismissed } = useSyncExternalStore(subscribe, () => state);
  return {
    installed,
    dismissed: dismissed || storedDismissed(),
    install: prompt && (() => void install(prompt)),
  };
}

/** The phone whose browser shows the hosted tik to a signed-in user; null anywhere else. */
export function useInstallablePhone(): Phone | null {
  const hosted = useMe().data?.is_local === false;
  const standalone = useMediaQuery(STANDALONE_QUERY, false, { getInitialValueInEffect: false });
  // Safari's own flag, for an iPhone that doesn't answer the media query.
  const iosApp = (navigator as Navigator & { standalone?: boolean }).standalone === true;
  return hosted && !standalone && !iosApp ? phoneOf(navigator.userAgent) : null;
}
