// What picking finds on a page, and what is said about the picked element. Everything that
// comes from the screen's text goes through `maskUiText`; role, key and path are identifiers
// from the app's own code.

import type { components } from "../api/schema";
import { resources } from "../i18n";
import { paramsOf } from "../pages/routeParams";
import { PAGES } from "../shell/nav";
import { clip, maskUiText, normalizeText } from "./mask";

export type PickedElement = components["schemas"]["FeedbackElementIn"];
export type Language = keyof typeof resources;

/** Marks the feedback UI itself (banner, outline, dialog): never pickable, never captured. */
export const UI_MARK = "data-fb-ui";

/** What can be picked: a tagged element, a chart, a table row, a message, a card or section. */
export const PICKABLE = [
  "[data-fb]",
  "svg[role='img']",
  "[role='img']",
  "[role='alert']",
  "[role='status']",
  "[role='row']",
  "[role='region']",
  "[role='dialog']",
  "tbody > tr",
  "figure",
  "article",
  "section",
  "form",
  "nav",
].join(",");

const IMPLICIT_ROLES: Record<string, string> = {
  section: "region",
  article: "article",
  nav: "navigation",
  form: "form",
  figure: "figure",
  tr: "row",
  svg: "img",
};

function visible(el: Element): boolean {
  if (el.closest(`[${UI_MARK}]`) !== null || el.closest("[aria-hidden='true']") !== null)
    return false;
  // jsdom lays nothing out; a real browser gives an unlaid-out element a zero box.
  if (navigator.userAgent.includes("jsdom")) return true;
  const box = el.getBoundingClientRect();
  return box.width > 0 && box.height > 0;
}

/** Every pickable element now on the page, in document order. */
export function pickables(root: ParentNode = document): HTMLElement[] {
  return [...root.querySelectorAll<HTMLElement>(PICKABLE)].filter(visible);
}

/** The nearest pickable element at or above `from`. */
export function pickableAt(from: EventTarget | null): HTMLElement | null {
  if (!(from instanceof Element) || from.closest(`[${UI_MARK}]`) !== null) return null;
  const found = from.closest<HTMLElement>(PICKABLE);
  return found !== null && visible(found) ? found : null;
}

/** The next pickable ancestor above `el` (the "Bigger" step). */
export function pickableParent(el: Element): HTMLElement | null {
  return el.parentElement === null ? null : pickableAt(el.parentElement);
}

export function roleOf(el: Element): string {
  const explicit = el.getAttribute("role");
  const role = explicit ?? IMPLICIT_ROLES[el.tagName.toLowerCase()] ?? el.tagName.toLowerCase();
  return /^[A-Za-z][A-Za-z0-9_-]{0,39}$/.test(role) ? role : "element";
}

function textOf(el: Element): string {
  return normalizeText(el.textContent);
}

/** The accessible name, as far as the app's own markup gives one. */
export function labelOf(el: Element): string {
  const own = el.getAttribute("aria-label");
  if (own !== null && own.trim() !== "") return normalizeText(own);
  const ids = el.getAttribute("aria-labelledby");
  if (ids !== null) {
    const doc = el.ownerDocument;
    const text = ids
      .split(/\s+/)
      .map((id) => doc.getElementById(id))
      .map((n) => (n ? textOf(n) : ""))
      .join(" ");
    if (text.trim() !== "") return normalizeText(text);
  }
  const heading = el.querySelector("h1, h2, h3, h4");
  return heading ? textOf(heading) : "";
}

function flatten(node: unknown, prefix: string, out: Map<string, string>): void {
  if (typeof node === "string") out.set(prefix, node);
  else if (typeof node === "object" && node !== null) {
    for (const [name, value] of Object.entries(node))
      flatten(value, prefix === "" ? name : `${prefix}.${name}`, out);
  }
}

const byLanguage = new Map<Language, Map<string, string[]>>();

/** For a language, each plain string (none with a placeholder) and the keys that spell it. */
function reverse(language: Language): Map<string, string[]> {
  const cached = byLanguage.get(language);
  if (cached) return cached;
  const flat = new Map<string, string>();
  flatten(resources[language].translation, "", flat);
  const out = new Map<string, string[]>();
  for (const [key, value] of flat) {
    if (value.includes("{{")) continue;
    const text = normalizeText(value);
    out.set(text, [...(out.get(text) ?? []), key]);
  }
  byLanguage.set(language, out);
  return out;
}

/** The translation key whose text in this language is exactly `text`: only when one key does,
 * or one of them belongs to the page being shown (`home.` on Home). A word like "Cancel" is
 * spelled by many, and a wrong key would mislead. */
export function keyFor(text: string, language: Language, page?: string): string | undefined {
  const keys = reverse(language).get(normalizeText(text));
  const here = page === undefined ? [] : (keys ?? []).filter((k) => k.startsWith(`${page}.`));
  const key = keys?.length === 1 ? keys[0] : here.length === 1 ? here[0] : undefined;
  return key !== undefined && /^[A-Za-z0-9_.:-]{1,200}$/.test(key) ? key : undefined;
}

/** The `data-fb` values from the outermost ancestor to the element, joined by ` > `. Nothing
 * when it would hold a run of four digits or more (an id or a number has no place in it). */
export function pathOf(el: Element): string | undefined {
  const parts: string[] = [];
  for (let n: Element | null = el; n !== null; n = n.parentElement) {
    const value = n.getAttribute("data-fb");
    if (value !== null) {
      const clean = value.replace(/[^A-Za-z0-9_./:-]/g, "");
      if (clean !== "") parts.unshift(clean);
    }
  }
  const path = parts.join(" > ");
  return path === "" || path.length > 300 || /\d{4}/.test(path) ? undefined : path;
}

/** What is said about the picked element: nothing in it is the user's text unmasked. */
export function describe(el: Element, language: Language, route = currentRoute()): PickedElement {
  const label = labelOf(el);
  const text = textOf(el);
  const out: PickedElement = { role: roleOf(el) };
  const maskedLabel = clip(maskUiText(label), 300);
  if (maskedLabel !== "") out.label = maskedLabel;
  const maskedText = clip(maskUiText(text), 1000);
  if (maskedText !== "") out.text = maskedText;
  const page = PAGES.find((p) => p.path === route)?.id;
  const key = keyFor(label, language, page) ?? keyFor(text, language, page);
  if (key !== undefined) out.key = key;
  const path = pathOf(el);
  if (path !== undefined) out.path = path;
  return out;
}

/** The route, as the hash router has it (`/returns`). */
export function currentRoute(): string {
  const path = `/${window.location.hash.replace(/^#?\/?/, "").split("?")[0] ?? ""}`;
  return /^\/[A-Za-z0-9_/-]*$/.test(path) && path.length <= 100 ? path : "/";
}

/** The URL params the current page keeps (never the search text), as sent. */
export function currentParams(route: string): Record<string, string> {
  const query = new URLSearchParams(window.location.search);
  const out: Record<string, string> = {};
  for (const name of paramsOf(route)) {
    const value = query.get(name);
    if (value !== null && value.length <= 200) out[name] = value;
  }
  return out;
}
