// Masking screen text in the browser, before anything leaves it. A port of the server's
// `tik.diagnostics.mask_text` (and `tik.feedback.remask_ui_text`), which masks the same text
// again on arrival: what the dialog shows is what is saved.
//
// Dates become their layout (`DD/MM/YYYY`), numbers their shape (`9,999.99`), a word mixing
// letters and digits its shape (`AA9999999999`), and any other run of text is kept only when it
// is the app's own wording (the values of the two locale files), else it is `‹n›`, its length.
// Runs of one or two characters are never kept (a name such as "Or").

import en from "../i18n/en.json";
import he from "../i18n/he.json";

const OPEN = "‹";
const CLOSE = "›";
const MAX_TEXT = 5000;

const TOKEN = new RegExp(
  [
    String.raw`(?<dt>(?<!\d)(?<dty>\d{4})-(?<dtm>\d{2})-(?<dtd>\d{2})(?<dts>[T ])\d{2}:\d{2}(?<dtsec>:\d{2})?(?<dtfrac>\.\d+)?(?<dtz>Z|[+-]\d{2}:?\d{2})?(?!\d))`,
    String.raw`(?<dmy>(?<!\d)(?<dmyd>\d{1,2})(?<dmys>[/.\-])(?<dmym>\d{1,2})\k<dmys>(?<dmyy>\d{4}|\d{2})(?!\d))`,
    String.raw`(?<ymd>(?<!\d)(?<ymdy>\d{4})(?<ymds>[/.\-])(?<ymdm>\d{1,2})\k<ymds>(?<ymdd>\d{1,2})(?!\d))`,
    String.raw`(?<compact>(?<!\d)\d{8}(?!\d))`,
    String.raw`(?<time>(?<!\d)\d{1,2}:\d{2}(?<timesec>:\d{2})?(?!\d))`,
    String.raw`(?<word>[\p{L}\p{N}_]+)`,
  ].join("|"),
  "gu",
);
const NUMBER = /\d+(?:[.,]\d+)*/y;
const SPLIT = /([@:;|/\\=<>[\]{}#&+~^?!()\t\r\n]+)/u;
const SPLIT_FULL = /^[@:;|/\\=<>[\]{}#&+~^?!()\t\r\n]+$/u;
const PLACEHOLDER = /\{\{.*?\}\}/g;
const WORD_CHAR = /[\p{L}\p{N}_]/gu;
const DIGIT = /\p{Nd}/u;
const ALL_DIGITS = /^\p{Nd}+$/u;
const ALPHA = /\p{L}/u;
const RAW_OK = new Set(
  Array.from(
    "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~ \t\n\r\u000b\u000c" +
      "₪€£¥¢ " +
      "־׀׃׳״" +
      "‘’‚‛“”„‟–—…•" +
      OPEN +
      CLOSE,
  ),
);

const chars = (text: string): string[] => Array.from(text);
const mark = (n: number): string => `${OPEN}${String(Math.min(n, 9999))}${CLOSE}`;

function validDate(year: number | null, month: number, day: number): boolean {
  if (month < 1 || month > 12) return false;
  // A two-digit year has no century: allow February 29 for it.
  const y = year ?? 2000;
  const days = new Date(Date.UTC(y, month, 0)).getUTCDate();
  return day >= 1 && day <= days;
}

const width = (text: string, one: string, two: string): string => (text.length === 1 ? one : two);
const shape = (text: string): string =>
  chars(text)
    .map((c) => (DIGIT.test(c) ? "9" : c))
    .join("");
const mixedShape = (text: string): string =>
  chars(text)
    .map((c) => (DIGIT.test(c) ? "9" : "A"))
    .join("");

/** The mask of a date or time match. */
function maskToken(m: RegExpExecArray): string {
  const g = m.groups ?? {};
  const text = m[0];
  if (g.dt !== undefined) {
    if (!validDate(Number(g.dty), Number(g.dtm), Number(g.dtd))) return shape(text);
    let zone = g.dtz ?? "";
    if (zone !== "" && zone !== "Z")
      zone = (zone[0] ?? "") + (zone.includes(":") ? "HH:MM" : "HHMM");
    const frac = g.dtfrac !== undefined ? "." + "f".repeat(g.dtfrac.length - 1) : "";
    const sec = g.dtsec !== undefined ? ":SS" : "";
    return `YYYY-MM-DD${g.dts ?? ""}HH:MM${sec}${frac}${zone}`;
  }
  if (g.dmy !== undefined) {
    const long = (g.dmyy ?? "").length === 4;
    if (!validDate(long ? Number(g.dmyy) : null, Number(g.dmym), Number(g.dmyd)))
      return shape(text);
    const s = g.dmys ?? "";
    return `${width(g.dmyd ?? "", "D", "DD")}${s}${width(g.dmym ?? "", "M", "MM")}${s}${long ? "YYYY" : "YY"}`;
  }
  if (g.ymd !== undefined) {
    if (!validDate(Number(g.ymdy), Number(g.ymdm), Number(g.ymdd))) return shape(text);
    const s = g.ymds ?? "";
    return `YYYY${s}${width(g.ymdm ?? "", "M", "MM")}${s}${width(g.ymdd ?? "", "D", "DD")}`;
  }
  if (g.compact !== undefined) {
    const year = Number(text.slice(0, 4));
    return year >= 1900 &&
      year <= 2100 &&
      validDate(year, Number(text.slice(4, 6)), Number(text.slice(6)))
      ? "YYYYMMDD"
      : shape(text);
  }
  if (g.time !== undefined) {
    return (
      width(text.split(":")[0] ?? "", "H", "HH") + ":MM" + (g.timesec !== undefined ? ":SS" : "")
    );
  }
  return shape(text);
}

/** Dates, times, numbers and mixed words, as [start, end, masked], in order. */
function tokens(text: string): [number, number, string][] {
  const out: [number, number, string][] = [];
  let scan = 0;
  for (;;) {
    TOKEN.lastIndex = scan;
    const m = TOKEN.exec(text);
    if (m === null) return out;
    const start = m.index;
    const end = start + m[0].length;
    const word = m.groups?.word;
    if (word === undefined) {
      out.push([start, end, maskToken(m)]);
      scan = end;
      continue;
    }
    if (!DIGIT.test(word)) {
      scan = end;
    } else if (ALL_DIGITS.test(word)) {
      NUMBER.lastIndex = start;
      const num = NUMBER.exec(text);
      const stop = num ? Math.max(start + num[0].length, end) : end;
      out.push([start, stop, shape(text.slice(start, stop))]);
      scan = stop;
    } else if (ALPHA.test(word)) {
      out.push([start, end, mixedShape(word)]);
      scan = end;
    } else {
      out.push([
        start,
        end,
        chars(word)
          .map((c) => (DIGIT.test(c) ? "9" : c === "_" ? "_" : "A"))
          .join(""),
      ]);
      scan = end;
    }
  }
}

/** (leading, core, trailing): the run without the non-word characters at its ends. */
function core(run: string): [string, string, string] {
  const hits = [...run.matchAll(WORD_CHAR)];
  const first = hits[0];
  const last = hits[hits.length - 1];
  if (first === undefined || last === undefined) return [run, "", ""];
  const end = last.index + last[0].length;
  return [run.slice(0, first.index), run.slice(first.index, end), run.slice(end)];
}

function safeRaw(part: string): string {
  let out = "";
  let hidden = 0;
  for (const c of chars(part)) {
    if (RAW_OK.has(c)) {
      if (hidden > 0) out += mark(hidden);
      hidden = 0;
      out += c;
    } else {
      hidden += 1;
    }
  }
  return hidden > 0 ? out + mark(hidden) : out;
}

/** What the server's `normalize_text` does: one kind of quote, one kind of space. */
export function normalizeText(value: string): string {
  return value
    .replace(/''|[״“”„‟″]/g, '"')
    .replace(/[׳‘’‚‛′]/g, "'")
    .replace(/\s+/g, " ")
    .trim();
}

type Piece = ["raw" | "run" | "tok", string, string];

function pieces(text: string): Piece[] {
  const out: Piece[] = [];
  let pos = 0;
  for (const [start, end, masked] of [...tokens(text), [text.length, text.length, null] as const]) {
    for (const part of text.slice(pos, start).split(SPLIT)) {
      if (part === "") continue;
      if (SPLIT_FULL.test(part)) {
        out.push(["raw", part, ""]);
        continue;
      }
      const [lead, body, trail] = core(part);
      if (lead !== "") out.push(["raw", safeRaw(lead), ""]);
      if (body !== "") out.push(["run", normalizeText(body), body]);
      if (trail !== "") out.push(["raw", safeRaw(trail), ""]);
    }
    if (masked === null) break;
    out.push(["tok", masked, ""]);
    pos = end;
  }
  return out;
}

/** Text reduced to its shape; anything that isn't in `vocabulary` becomes its length. */
export function maskText(text: string, vocabulary: ReadonlySet<string>): string {
  const rest = chars(text).length - MAX_TEXT;
  const out: string[] = [];
  for (const [kind, value, original] of pieces(chars(text).slice(0, MAX_TEXT).join(""))) {
    out.push(
      kind === "run" ? (vocabulary.has(value) ? value : mark(chars(original).length)) : value,
    );
  }
  if (rest > 0) out.push(mark(rest));
  return out.join("");
}

function* strings(node: unknown): Generator<string> {
  if (typeof node === "string") yield node;
  else if (typeof node === "object" && node !== null) {
    for (const value of Object.values(node)) yield* strings(value);
  }
}

let vocab: ReadonlySet<string> | undefined;

/** The app's own wording: the runs of every string in both locale files, none with a digit,
 * none of one or two characters. */
export function uiVocabulary(): ReadonlySet<string> {
  if (vocab !== undefined) return vocab;
  const words = new Set<string>();
  for (const label of [...strings(he), ...strings(en)]) {
    for (const [kind, value] of pieces(label.replace(PLACEHOLDER, "|"))) {
      if (kind === "run" && !DIGIT.test(value) && chars(value).length > 2) words.add(value);
    }
  }
  vocab = words;
  return words;
}

/** Screen text as it may leave the browser: combining marks (Hebrew points) fold into their
 * word, then everything but the app's wording is masked. */
export function maskUiText(text: string): string {
  return maskText(text.replace(/\p{Mn}/gu, ""), uiVocabulary());
}

/** At most `limit` characters, never cutting a length marker in two. */
export function clip(masked: string, limit: number): string {
  if (masked.length <= limit) return masked;
  const cut = masked.slice(0, limit);
  const open = cut.lastIndexOf(OPEN);
  return open > cut.lastIndexOf(CLOSE) ? cut.slice(0, open) : cut;
}
