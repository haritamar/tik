// How a bar chart's years fit its width: which labels the axis shows, and whether it scrolls.

/** A year as the axis may show it. */
export interface AxisYear {
  year: number;
  /** The whole label: "2025", "2026 to 15/11". It may wrap. */
  label: string;
  /** The line under it. It may wrap. */
  note?: string | undefined;
}

export interface BarAxis {
  /** Too narrow for the whole labels: bare years, some left out, on one line each. */
  dense: boolean;
  /** Under each group; null where the label is left out. */
  labels: readonly (string | null)[];
  notes: boolean;
  /** Between two groups. */
  gap: number;
  /** When the groups don't fit even so: each one's width, in a row that scrolls. */
  scroll: { slot: number; edge: number } | null;
}

/** A text's width in pixels at a font size (and weight, when it isn't the normal one). */
export type TextWidth = (text: string, fontSize: number, fontWeight?: number) => number;

export const LABEL_SIZE = 14;
export const NOTE_SIZE = 12;
export const VALUE_SIZE = 12;
/** From the top of a value's line to just under its digits. */
const VALUE_HEIGHT = 15;
const GAP = 12;
const MIN_GAP = 2;
/** The narrowest group: its bars take about two thirds of it, so 10px. */
const MIN_SLOT = 15;
/** Room at both ends of a scrolling row for half a year's label. */
const EDGE = 12;
/** Between two neighbouring texts. */
const CLEAR = 4;

/** How far apart the groups start, in a row `width` pixels wide. */
export function groupPitch(width: number, n: number, axis: BarAxis): number {
  return axis.scroll ? axis.scroll.slot + axis.gap : (width + axis.gap) / n;
}

/**
 * The group at `x` pixels from the row's start (null when there is none to find). The gap
 * between two groups goes half to each, and past the ends it is the first or the last.
 */
export function groupAt(x: number, width: number, n: number, axis: BarAxis): number | null {
  if (n === 0 || width <= 0) return null;
  const from = x - (axis.scroll?.edge ?? 0) + axis.gap / 2;
  return Math.min(n - 1, Math.max(0, Math.floor(from / groupPitch(width, n, axis))));
}

/** Which of `n` labels to show, every `step`th counting back from the last, and always the first. */
export function everyNth(n: number, step: number): number[] {
  const kept: number[] = [];
  // Those too close to the first one make room for it.
  for (let i = n - 1; i >= step; i -= step) kept.unshift(i);
  return n > 0 ? [0, ...kept.filter((i) => i > 0)] : [];
}

/** The widest part of a text that can't wrap (a Hebrew maqaf may end a line, like a space). */
function widestWord(text: string, size: number, textWidth: TextWidth): number {
  const words = text.replaceAll("־", "־ ").split(" ");
  return Math.max(...words.map((w) => textWidth(w, size)));
}

/**
 * The axis for a chart `width` pixels wide. Whole labels with their notes while they fit; then
 * the labels alone; then bare years ("2019"), or short ones ("'19") when that shows more of
 * them, and only every Nth if they still don't fit. The row scrolls only once the bars would
 * get too thin.
 */
export function barAxis(width: number, years: readonly AxisYear[], textWidth: TextWidth): BarAxis {
  const n = years.length;
  const whole = { dense: false, labels: years.map((y) => y.label), gap: GAP, scroll: null };
  // Not laid out yet, or nothing to collide with.
  if (width <= 0 || n < 2) return { ...whole, notes: true };

  const room = (width + GAP) / n - CLEAR;
  if (years.every((y) => widestWord(y.label, LABEL_SIZE, textWidth) <= room)) {
    const notes = years.every((y) => widestWord(y.note ?? "", NOTE_SIZE, textWidth) <= room);
    return { ...whole, notes };
  }

  const scrolls = (width + MIN_GAP) / n < MIN_SLOT + MIN_GAP;
  const gap = scrolls ? MIN_GAP : Math.min(GAP, Math.max(MIN_GAP, Math.round((0.15 * width) / n)));
  const pitch = scrolls ? MIN_SLOT + MIN_GAP : (width + gap) / n;
  const stepFor = (texts: readonly string[]) =>
    Math.ceil((Math.max(...texts.map((x) => textWidth(x, LABEL_SIZE))) + CLEAR) / pitch);
  const full = years.map((y) => String(y.year));
  const short = full.map((y) => `'${y.slice(-2)}`);
  const texts = stepFor(short) < stepFor(full) ? short : full;
  const kept = new Set(everyNth(n, Math.min(n - 1, stepFor(texts))));
  return {
    dense: true,
    labels: texts.map((text, i) => (kept.has(i) ? text : null)),
    notes: false,
    gap,
    scroll: scrolls ? { slot: MIN_SLOT, edge: EDGE } : null,
  };
}

/** A value written above or below its bar, in pixels from its group's left and the chart's top. */
export interface ValueText {
  center: number;
  width: number;
  top: number;
}

/** A bar, in pixels from its group's left and the chart's top. */
export interface Bar {
  left: number;
  right: number;
  top: number;
  bottom: number;
}

/**
 * Which of a group's values have room on one line: inside the group (`slot` pixels wide, `gap`
 * from the next one), and clear of its bars and of the values before them, so the first series'
 * value wins. The rest are left to the tooltip.
 */
export function valuesThatFit(
  texts: readonly ValueText[],
  bars: readonly Bar[],
  slot: number,
  gap: number,
): boolean[] {
  const beyond = (gap - CLEAR) / 2;
  const kept: Bar[] = [];
  return texts.map(({ center, width, top }) => {
    const box = {
      left: center - width / 2,
      right: center + width / 2,
      top,
      bottom: top + VALUE_HEIGHT,
    };
    const touches = (other: Bar) =>
      box.left < other.right + CLEAR / 2 &&
      other.left < box.right + CLEAR / 2 &&
      box.top < other.bottom &&
      other.top < box.bottom;
    const fits =
      box.left >= -beyond && box.right <= slot + beyond && ![...bars, ...kept].some(touches);
    if (fits) kept.push(box);
    return fits;
  });
}
