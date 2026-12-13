import { type PointerEvent, type RefObject, useLayoutEffect, useRef, useState } from "react";

import { Isolated } from "../lib/Isolated";
import { token } from "../theme/theme";
import {
  barAxis,
  groupAt,
  groupPitch,
  LABEL_SIZE,
  NOTE_SIZE,
  type TextWidth,
  VALUE_SIZE,
  valuesThatFit,
} from "./barAxis";
import { ChartTooltip, type TooltipRow } from "./ChartTooltip";
import { linear, niceDomain } from "./scale";
import { useDragRange } from "./useDragRange";

export interface BarSeriesDef {
  key: string;
  label: string;
  /** The bar's colour (a theme token). */
  color: string;
  /** A soft fill outlined in `color`: the weaker of two measures. */
  outlined?: boolean;
}

export interface BarGroup {
  key: string;
  /** Under the bars when the whole label doesn't fit. */
  year: number;
  /** Under the bars and in the tooltip: the year, "2026 to date". */
  label: string;
  /** A second line under the label (the year's inflation), left out when there is no room: the
   * tooltip has to say it too. */
  note?: string;
  /** Each series' value for placing the bar; null when there is none. */
  values: Record<string, number | null>;
  /** Each series' value as shown. */
  display: Record<string, string>;
  /** Each value's colour (gain or loss) in labels and the tooltip. */
  colors?: Record<string, string>;
  /** A dashed level across the group (inflation), and how it reads. */
  marker?: { value: number | null; display: string };
  /** Stacked bars: the group's total as shown, above the stack and last in the tooltip. */
  total?: string;
}

const MIN_BAR = 2;

/** Where each series' segment sits in a stack: positives up from zero, negatives down. */
export function stackSegments(
  series: readonly BarSeriesDef[],
  values: Record<string, number | null>,
): { key: string; low: number; high: number }[] {
  let up = 0;
  let down = 0;
  const out = [];
  for (const s of series) {
    const v = values[s.key];
    if (v == null || v === 0) continue;
    if (v > 0) {
      out.push({ key: s.key, low: up, high: up + v });
      up += v;
    } else {
      out.push({ key: s.key, low: down + v, high: down });
      down += v;
    }
  }
  return out;
}

export interface Measured {
  width: number;
  textWidth: TextWidth;
}

/** How wide the chart is and how wide its texts are, measured again when either changes. */
export function useMeasured(ref: RefObject<HTMLElement | null>): Measured {
  const [measured, setMeasured] = useState<Measured>({ width: 0, textWidth: () => 0 });
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => {
      const { width } = el.getBoundingClientRect();
      const context = width > 0 ? document.createElement("canvas").getContext("2d") : null;
      const { fontFamily } = getComputedStyle(el);
      setMeasured({
        width,
        textWidth: (text, size, weight = 400) => {
          // Without a canvas: about a digit's width for every letter.
          if (!context) return 0.6 * size * text.length;
          context.font = `${String(weight)} ${String(size)}px ${fontFamily}`;
          return context.measureText(text).width;
        },
      });
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    // The app's font replaces the system's once it loads, with other widths (jsdom has no fonts).
    const fonts = "fonts" in document ? document.fonts : null;
    fonts?.addEventListener("loadingdone", measure);
    return () => {
      observer.disconnect();
      fonts?.removeEventListener("loadingdone", measure);
    };
  }, [ref]);
  return measured;
}

/**
 * Grouped bars per year, oldest on the left in both languages. Each group is a button: hover,
 * tap or focus it for a tooltip with every value. Many years thin the labels, and scroll (from
 * the latest) only once the bars would get too thin (`barAxis`). With `onZoom`, a drag across
 * the bars picks a range of years.
 */
export function BarChart({
  series,
  groups,
  marker,
  height = 240,
  showLabels = true,
  stacked = false,
  totalLabel,
  dir,
  onZoom,
  onResetZoom,
}: {
  series: readonly BarSeriesDef[];
  groups: readonly BarGroup[];
  /** The dashed marker's name and colour, when the groups have one. */
  marker?: { label: string; color: string };
  height?: number;
  /** The value above each bar (off on a phone, where the tooltip is enough, and when
   * the years are too dense). One that would run into a bar or another value is left out. */
  showLabels?: boolean;
  /** One stacked bar per group (cost types), instead of bars side by side. */
  stacked?: boolean;
  /** The tooltip's name for a stacked group's total. */
  totalLabel?: string;
  dir: "rtl" | "ltr";
  /** With this, a press-and-drag (mouse or pen, never touch) across the bars picks the range
   * between two groups; called with their keys, oldest first, when it is let go. */
  onZoom?: ((from: string, to: string) => void) | undefined;
  /** A double-click on the chart. */
  onResetZoom?: (() => void) | undefined;
}) {
  // By key: the groups change under it when a range is picked.
  const [active, setActive] = useState<string | null>(null);
  const [scrolled, setScrolled] = useState(0);
  const container = useRef<HTMLDivElement>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const { width: chartWidth, textWidth } = useMeasured(container);
  const axis = barAxis(chartWidth, groups, textWidth);
  const { dense, gap, scroll } = axis;
  const scrolls = scroll !== null;
  const showValues = showLabels && !dense;
  useLayoutEffect(() => {
    if (scrolls && scroller.current) scroller.current.scrollLeft = scroller.current.scrollWidth;
  }, [scrolls, groups.length]);

  const all: number[] = [];
  for (const g of groups) {
    if (stacked) {
      for (const seg of stackSegments(series, g.values)) all.push(seg.low, seg.high);
    } else {
      for (const s of series) {
        const v = g.values[s.key];
        if (v != null) all.push(v);
      }
    }
    if (marker && g.marker?.value != null) all.push(g.marker.value);
  }
  // Room above and below for the labels.
  const pad = showValues ? 22 : 4;
  const { domain } = niceDomain(all, 4);
  const y = linear(domain, [height - pad, pad]);
  const zero = y(0);
  const n = groups.length;
  const width = stacked ? 44 : series.length > 0 ? 64 / series.length : 0;

  const rowsFor = (g: BarGroup): TooltipRow[] => [
    ...series.map((s) => ({
      key: s.key,
      label: s.label,
      value: g.display[s.key] ?? "—",
      color: s.color,
      swatch: s.outlined ? ("outlined" as const) : ("bar" as const),
      ...(g.colors?.[s.key] ? { valueColor: g.colors[s.key] } : {}),
      strong: !s.outlined,
    })),
    ...(marker && g.marker
      ? [
          {
            key: "marker",
            label: marker.label,
            value: g.marker.display,
            color: marker.color,
            swatch: "dashed" as const,
            separated: true,
          },
        ]
      : []),
    ...(stacked && g.total !== undefined
      ? [{ key: "total", label: totalLabel ?? "", value: g.total, strong: true, separated: true }]
      : []),
  ];

  const found = groups.findIndex((g) => g.key === active);
  const current = found === -1 ? null : found;
  const shown = current === null ? null : groups[current];
  // The middle of the active group, across the visible part of the chart.
  const xPercent =
    current === null
      ? 0
      : scroll
        ? (100 * (scroll.edge + current * (scroll.slot + gap) + scroll.slot / 2 - scrolled)) /
          chartWidth
        : (100 * (current + 0.5)) / n;

  const drag = useDragRange(
    onZoom &&
      ((from, to) => {
        const a = groups[from];
        const b = groups[to];
        if (a && b) onZoom(a.key, b.key);
      }),
  );
  /** The group under the pointer; past the visible part of a scrolling row, the last one seen. */
  const pointed = (e: PointerEvent): number | null => {
    const seen = container.current?.getBoundingClientRect();
    if (!seen) return null;
    const clientX = Math.min(seen.right, Math.max(seen.left, e.clientX));
    return groupAt(clientX - e.currentTarget.getBoundingClientRect().left, chartWidth, n, axis);
  };
  const pitch = groupPitch(chartWidth, n, axis);
  const { shade } = drag;
  const stack = dense ? { left: "15%", width: "70%" } : { left: "28%", width: "44%" };

  /** A group's bars side by side, in percents across it and pixels down. */
  const barsOf = (g: BarGroup) =>
    series.flatMap((s, j) => {
      const v = g.values[s.key];
      if (v == null) return [];
      const top = Math.min(y(v), zero);
      const barHeight = Math.max(MIN_BAR, Math.abs(y(v) - zero));
      return [{ s, v, top, height: barHeight, left: 18 + j * (width + 4) }];
    });
  /** The values written in a group: one per bar, or a stack's total. */
  const valuesOf = (g: BarGroup) => {
    if (!showValues) return [];
    const bars = stacked ? [] : barsOf(g);
    const values = bars.map(({ s, v, top, height: barHeight, left }) => ({
      key: s.key,
      text: g.display[s.key] ?? "",
      center: left + width / 2,
      top: v >= 0 ? top - 17 : top + barHeight + 3,
      weight: s.outlined ? 500 : 700,
      color: s.outlined ? token("muted") : (g.colors?.[s.key] ?? token("text")),
    }));
    if (stacked && g.total !== undefined) {
      const tops = stackSegments(series, g.values).map((seg) => y(seg.high));
      values.push({
        key: "total",
        text: g.total,
        center: 50,
        top: Math.min(zero, ...tops) - 17,
        weight: 700,
        color: token("text"),
      });
    }
    // Not laid out yet.
    if (chartWidth <= 0) return values;
    const slot = pitch - gap;
    const px = (percent: number) => (percent / 100) * slot;
    const fit = valuesThatFit(
      values.map((v) => ({
        center: px(v.center),
        width: textWidth(v.text, VALUE_SIZE, v.weight),
        top: v.top,
      })),
      bars.map((b) => ({
        left: px(b.left),
        right: px(b.left + width),
        top: b.top,
        bottom: b.top + b.height,
      })),
      slot,
      gap,
    );
    return values.filter((_, k) => fit[k]);
  };
  return (
    <div
      ref={container}
      dir="ltr"
      onMouseLeave={() => {
        setActive(null);
      }}
      style={{ position: "relative" }}
    >
      <div
        ref={scroller}
        onScroll={(e) => {
          setScrolled(e.currentTarget.scrollLeft);
        }}
        style={scroll ? { overflowX: "auto", overflowY: "hidden" } : undefined}
      >
        {/* Not on the scroller, where dragging the scrollbar would pick years too. */}
        <div
          {...(onZoom && {
            onPointerDown: (e: PointerEvent) => {
              drag.press(e, pointed(e));
            },
            onPointerMove: (e: PointerEvent) => {
              const at = pointed(e);
              drag.move(e, at);
              // A captured pointer enters no other bar, so the tooltip follows it here.
              if (e.buttons !== 0 && e.pointerType !== "touch" && at !== null)
                setActive(groups[at]?.key ?? null);
            },
            onPointerUp: (e: PointerEvent) => {
              drag.release(pointed(e));
            },
            onPointerCancel: drag.cancel,
            onLostPointerCapture: drag.cancel,
            onDoubleClick: onResetZoom,
          })}
          style={{
            position: "relative",
            display: "flex",
            gap,
            alignItems: "stretch",
            ...(onZoom ? { userSelect: "none" } : {}),
            ...(scroll ? { width: "max-content", paddingInline: scroll.edge } : {}),
          }}
        >
          {groups.map((g, i) => {
            const rows = rowsFor(g);
            const label = [g.label, ...rows.map((r) => `${r.label} ${r.value}`)].join(", ");
            return (
              <button
                key={g.key}
                type="button"
                aria-label={label}
                onMouseEnter={() => {
                  setActive(g.key);
                }}
                onFocus={() => {
                  setActive(g.key);
                }}
                onBlur={() => {
                  setActive(null);
                }}
                onClick={() => {
                  setActive(g.key);
                }}
                style={{
                  flex: scroll ? `0 0 ${String(scroll.slot)}px` : 1,
                  minWidth: 0,
                  display: "flex",
                  flexDirection: "column",
                  gap: 8,
                  alignItems: "center",
                  border: "none",
                  borderRadius: 10,
                  padding: 0,
                  background: current === i ? token("chart-hover") : "transparent",
                  color: "inherit",
                  font: "inherit",
                  cursor: "crosshair",
                }}
              >
                <div
                  aria-hidden="true"
                  style={{
                    position: "relative",
                    width: "100%",
                    height,
                    borderBottom: `1px solid ${token("soft")}`,
                  }}
                >
                  <div
                    style={{
                      position: "absolute",
                      left: 0,
                      right: 0,
                      top: zero,
                      borderTop: `1px solid ${token("chart-zero")}`,
                    }}
                  />
                  {stacked &&
                    stackSegments(series, g.values).map((seg) => {
                      const color = series.find((x) => x.key === seg.key)?.color ?? token("muted");
                      return (
                        <div
                          key={seg.key}
                          data-bar={seg.key}
                          style={{
                            position: "absolute",
                            ...stack,
                            top: y(seg.high),
                            height: Math.max(MIN_BAR, y(seg.low) - y(seg.high)),
                            background: color,
                            boxSizing: "border-box",
                            borderTop: `1px solid ${token("card")}`,
                          }}
                        />
                      );
                    })}
                  {!stacked &&
                    barsOf(g).map(({ s, top, height: barHeight, left }) => (
                      <div
                        key={s.key}
                        data-bar={s.key}
                        style={{
                          position: "absolute",
                          left: `${String(left)}%`,
                          width: `${String(width)}%`,
                          top,
                          height: barHeight,
                          background: s.outlined ? token("twr-fill") : s.color,
                          border: s.outlined ? `1.5px solid ${s.color}` : "none",
                          boxSizing: "border-box",
                          borderRadius: dense ? 2 : 6,
                        }}
                      />
                    ))}
                  {valuesOf(g).map((v) => (
                    <span
                      key={v.key}
                      data-value={v.key}
                      style={{
                        position: "absolute",
                        left: `${String(v.center)}%`,
                        transform: "translateX(-50%)",
                        whiteSpace: "nowrap",
                        top: v.top,
                        fontSize: VALUE_SIZE,
                        fontWeight: v.weight,
                        color: v.color,
                      }}
                    >
                      <Isolated>{v.text}</Isolated>
                    </span>
                  ))}
                  {marker && g.marker?.value != null && (
                    <div
                      style={{
                        position: "absolute",
                        left: "8%",
                        right: "8%",
                        top: y(g.marker.value),
                        borderTop: `2px dashed ${marker.color}`,
                      }}
                    />
                  )}
                </div>
                {axis.labels[i] != null && (
                  <span
                    data-axis="label"
                    // A short year's apostrophe comes before it in Hebrew too.
                    dir={dense ? "ltr" : dir}
                    style={{
                      fontSize: LABEL_SIZE,
                      textAlign: "center",
                      ...(dense ? { whiteSpace: "nowrap" } : {}),
                    }}
                  >
                    {axis.labels[i]}
                  </span>
                )}
                {axis.notes && g.note && (
                  <span
                    data-axis="note"
                    dir={dir}
                    style={{ fontSize: NOTE_SIZE, color: token("muted"), textAlign: "center" }}
                  >
                    {g.note}
                  </span>
                )}
              </button>
            );
          })}
          {shade && shade.from !== shade.to && (
            <div
              data-testid="zoom-shade"
              aria-hidden="true"
              style={{
                position: "absolute",
                left: (scroll?.edge ?? 0) + Math.min(shade.from, shade.to) * pitch,
                width: (Math.abs(shade.to - shade.from) + 1) * pitch - gap,
                top: 0,
                height,
                boxSizing: "border-box",
                background: `color-mix(in srgb, ${token("accent")} 16%, transparent)`,
                border: `1px solid ${token("accent")}`,
                pointerEvents: "none",
              }}
            />
          )}
        </div>
      </div>
      {shown && xPercent >= 0 && xPercent <= 100 && (
        <ChartTooltip
          title={shown.label}
          rows={rowsFor(shown)}
          xPercent={xPercent}
          dir={dir}
          top={4}
        />
      )}
    </div>
  );
}
