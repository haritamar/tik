import { api, unwrapEmpty } from "../api/client";
import { forgetDevice } from "../push/device";

/**
 * Ends the session and this device's notifications, and loads the app again, which shows the
 * sign-in page.
 */
export async function signOut(): Promise<void> {
  await forgetDevice(); // while the server still knows who asks
  try {
    await api.POST("/api/auth/logout");
  } finally {
    window.location.assign("/");
  }
}

/**
 * Ends the user's sessions in every browser, this one too, then loads the app again. Unlike
 * `signOut`, a failure is thrown and the page stays: the other devices are still signed in.
 */
export async function signOutEverywhere(): Promise<void> {
  unwrapEmpty(await api.POST("/api/auth/logout-all"));
  await forgetDevice(); // the server has forgotten every device; this is the browser's half
  window.location.assign("/");
}
