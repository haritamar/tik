import { api, unwrap, unwrapEmpty } from "../api/client";
import type { components } from "../api/schema";

// Notifications on this device (web push): the browser's permission, its subscription with the
// push service, and the server's record of it. The service worker (public/sw.js) is registered
// only when someone turns them on.

const WORKER = "/sw.js";
/** Signing out never waits longer than this for the push service or the server. */
const FORGET_MS = 3000;

/** What a user may be told of, each with its own switch. */
export type Kind = components["schemas"]["NotificationKind"];

/**
 * none: this tik sends no notifications. unsupported: this browser can't show them (Safari on an
 * iPhone, outside the home-screen app). blocked: the user refused them in the browser.
 */
export type DeviceState = { state: "none" | "unsupported" | "blocked" } | ReadyDevice;

/** This browser can show them: what the user may turn on, and what is on here. */
export interface ReadyDevice {
  state: "ready";
  publicKey: string;
  kinds: Kind[];
  on: Kind[];
}

/** The user closed the browser's question, or refused. */
export class NotAllowed extends Error {}

function supported(): boolean {
  return "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
}

async function subscription(): Promise<PushSubscription | null> {
  if (!supported()) return null;
  const worker = await navigator.serviceWorker.getRegistration("/");
  return (await worker?.pushManager.getSubscription()) ?? null;
}

function bytes(base64url: string): Uint8Array<ArrayBuffer> {
  const text = atob(base64url.replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(text, (c) => c.charCodeAt(0));
}

/** Whether the subscription was made for tik's present key: one for an older key gets nothing. */
function hasKey(found: PushSubscription, publicKey: string): boolean {
  const key = found.options.applicationServerKey;
  return key !== null && String(new Uint8Array(key)) === String(bytes(publicKey));
}

export async function deviceState(): Promise<DeviceState> {
  const { public_key: publicKey, kinds } = unwrap(await api.GET("/api/notifications"));
  if (publicKey === null) return { state: "none" };
  if (!supported()) return { state: "unsupported" };
  if (Notification.permission === "denied") return { state: "blocked" };
  const found = await subscription();
  if (found === null || Notification.permission !== "granted" || !hasKey(found, publicKey))
    return { state: "ready", publicKey, kinds, on: [] };
  // The browser may still have one the server forgot (after "sign out on all devices").
  const { kinds: on } = unwrap(
    await api.POST("/api/notifications/device/status", { body: { address: found.endpoint } }),
  );
  // One that isn't the user's any more (no longer an admin) has no switch, and is never sent.
  return { state: "ready", publicKey, kinds, on: on.filter((k) => kinds.includes(k)) };
}

/** The first one on needs the browser's permission and a subscription; the last one off ends it. */
export async function setKind(device: ReadyDevice, kind: Kind, on: boolean): Promise<void> {
  const others = device.on.filter((k) => k !== kind);
  if (others.length === 0) return on ? turnOn(device.publicKey, [kind]) : turnOff();
  const found = await subscription();
  // It ended meanwhile (signed out in another tab): as from the start, with the others.
  if (found === null) return on ? turnOn(device.publicKey, [...others, kind]) : undefined;
  unwrapEmpty(
    await api.POST("/api/notifications/device/kind", {
      body: { address: found.endpoint, kind, on },
    }),
  );
}

async function turnOn(publicKey: string, kinds: Kind[]): Promise<void> {
  // First, while the tap still counts: browsers ask only in answer to one.
  if ((await Notification.requestPermission()) !== "granted") throw new NotAllowed();
  await navigator.serviceWorker.register(WORKER);
  const { pushManager } = await navigator.serviceWorker.ready;
  // One left from another key or user would be refused or kept: always a new one.
  await (await pushManager.getSubscription())?.unsubscribe();
  const made = await pushManager.subscribe({
    userVisibleOnly: true,
    applicationServerKey: bytes(publicKey),
  });
  try {
    const { keys } = made.toJSON();
    unwrapEmpty(
      await api.POST("/api/notifications/device", {
        body: {
          address: made.endpoint,
          p256dh: keys?.["p256dh"] ?? "",
          auth: keys?.["auth"] ?? "",
          kinds,
        },
      }),
    );
  } catch (e) {
    await made.unsubscribe().catch(() => false);
    throw e;
  }
}

/**
 * Either half is enough to end them: without its record the server sends nothing, and without the
 * subscription the push service refuses (and the server then forgets it). Fails only if both do.
 */
export async function turnOff(): Promise<void> {
  const found = await subscription();
  if (found === null) return;
  const [told, ended] = await Promise.allSettled([
    api
      .POST("/api/notifications/device/remove", { body: { address: found.endpoint } })
      .then(unwrapEmpty),
    found.unsubscribe(),
  ]);
  if (told.status === "rejected" && !(ended.status === "fulfilled" && ended.value))
    throw told.reason;
}

/** For signing out: ends this device's notifications if it can, soon, and never fails. */
export async function forgetDevice(): Promise<void> {
  await Promise.race([
    turnOff().catch(() => undefined),
    new Promise((resolve) => setTimeout(resolve, FORGET_MS)),
  ]);
}
