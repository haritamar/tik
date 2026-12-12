import { type KeyboardEvent, useId, useRef, useState } from "react";

import { token } from "../theme/theme";
import { ChartTooltip, type SwatchKind, type TooltipRow } from "./ChartTooltip";
import { linear, niceDomain } from "./scale";

const WIDTH = 800;
/** Pixels a pointer must travel before a press becomes a drag. */
const DRAG_SLOP = 5;

export interface TimeSeriesDef {
  key: string;
  label: string;
  /** A CSS colour, from the theme tokens. */
  color: string;
  /** "area": filled (stacked on the previous areas when the chart is stacked); "line" and
   * "dashed": a line over the areas. */
  kind: "area" | "line" | "dashed";
}

export interface TimePoint {
  key: string;
  /** The tooltip's heading: the month or day in words. */
  title: string;
  /** The short form under the axis. */
  tick: string;
  /** Each series' value for placing marks; null where the series has none. */
  values: Record<string, number | null>;
  /** Each series' value as shown, formatted from the API's string. */
  display: Record<string, string>;
  /** Rows after the series' rows (the gain, say). */
  extra?: TooltipRow[];
  /** Events in the period (a buy, a sell), drawn on the first series' line. */
  marks?: { key: string; color: string; direction: "up" | "down" }[];
}

function swatch(kind: TimeSeriesDef["kind"]): SwatchKind {
  return kind === "area" ? "line" : kind;
}

/** Cumulative heights of the area series (stacked) at each point, bottom to top. */
export function stackAreas(
  series: readonly TimeSeriesDef[],
  points: readonly TimePoint[],
  stacked: boolean,
): Map<string, { low: number; high: number }[]> {
  const out = new Map<string, { low: number; high: number }[]>();
  const base = points.map(() => 0);
  for (const s of series.filter((x) => x.kind === "area")) {
    out.set(
      s.key,
      points.map((p, i) => {
        const v = p.values[s.key] ?? 0;
        const low = stacked ? (base[i] ?? 0) : 0;
        const high = low + v;
        if (stacked) base[i] = high;
        return { low, high };
      }),
    );
  }
  return out;
}

/** The point nearest a pointer at `clientX` over `element` (null when it has no width). */
export function indexAt(element: Element, clientX: number, n: number): number | null {
  const box = element.getBoundingClientRect();
  if (n === 0 || box.width <= 0) return null;
  const fraction = Math.min(1, Math.max(0, (clientX - box.left) / box.width));
  return Math.round(fraction * (n - 1));
}

/**
 * A chart of values over time, oldest on the left in both languages. Hover or tap a month
 * (or focus the chart and use the arrow keys) for a tooltip with every series' value.
 */
export function TimeChart({
  series,
  points,
  stacked = false,
  height = 260,
  label,
  formatAxis,
  dir,
  onZoom,
  onResetZoom,
}: {
  series: readonly TimeSeriesDef[];
  points: readonly TimePoint[];
  stacked?: boolean;
  height?: number;
  /** What the chart shows, for screen readers. */
  label: string;
  formatAxis: (value: number) => string;
  dir: "rtl" | "ltr";
  /** With this, a press-and-drag (mouse or pen, never touch) across the chart picks the range
   * between two points; called with their keys, oldest first, when it is let go. */
  onZoom?: ((from: string, to: string) => void) | undefined;
  /** A double-click on the chart. */
  onResetZoom?: (() => void) | undefined;
}) {
  const [active, setActive] = useState<number | null>(null);
  // A drag in progress: where it began (as an index and a screen position) and where it is.
  const drag = useRef<{ from: number; x: number; moved: boolean } | null>(null);
  const [shade, setShade] = useState<{ from: number; to: number } | null>(null);
  const tooltipId = useId();
  const n = points.length;
  const areas = stackAreas(series, points, stacked);
  const lines = series.filter((s) => s.kind !== "area");

  const all: number[] = [];
  for (const bands of areas.values()) for (const b of bands) all.push(b.low, b.high);
  for (const s of lines)
    for (const p of points) if (p.values[s.key] != null) all.push(p.values[s.key] ?? 0);
  const { domain, ticks } = niceDomain(all, 4);
  const y = linear(domain, [height, 0]);
  const x = (i: number) => (n <= 1 ? WIDTH / 2 : (WIDTH * i) / (n - 1));
  const xPercent = (i: number) => (n <= 1 ? 50 : (100 * i) / (n - 1));

  const path = (ys: (number | null)[]) => {
    let d = "";
    let pen = false;
    ys.forEach((v, i) => {
      if (v === null) {
        pen = false;
        return;
      }
      d += `${pen ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)} `;
      pen = true;
    });
    return d.trim();
  };
  const band = (bands: { low: number; high: number }[]) => {
    if (bands.length === 0) return "";
    const top = bands.map((b, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(b.high).toFixed(1)}`);
    const bottom = bands.map((b, i) => `L${x(i).toFixed(1)},${y(b.low).toFixed(1)}`).reverse();
    return `${top.join(" ")} ${bottom.join(" ")} Z`;
  };

  const current = active !== null && active < n ? active : null;
  const rowsAt = (at: number | null): TooltipRow[] => {
    const p = at === null ? undefined : points[at];
    if (!p) return [];
    return [
      ...[...series].reverse().map((s) => ({
        key: s.key,
        label: s.label,
        value: p.display[s.key] ?? "—",
        color: s.color,
        swatch: swatch(s.kind),
        strong: s.kind === "area" && !stacked,
      })),
      ...(p.extra ?? []),
    ];
  };
  const point = current === null ? null : points[current];
  const rows = rowsAt(current);
  // Read out the active point, or the latest one before any is chosen.
  const described = current ?? (n > 0 ? n - 1 : null);
  const describedPoint = described === null ? undefined : points[described];
  const valueText = describedPoint
    ? [describedPoint.title, ...rowsAt(described).map((r) => `${r.label} ${r.value}`)].join(", ")
    : label;

  const onKey = (e: KeyboardEvent) => {
    if (n === 0) return;
    const at = current ?? n - 1;
    const next =
      e.key === "ArrowRight"
        ? Math.min(n - 1, at + 1)
        : e.key === "ArrowLeft"
          ? Math.max(0, at - 1)
          : e.key === "Home"
            ? 0
            : e.key === "End"
              ? n - 1
              : e.key === "Escape"
                ? null
                : undefined;
    if (next === undefined) return;
    if (e.key === "Escape") {
      setActive(null);
      // Cancelling a drag is this Escape's whole job; otherwise it goes on (to reset a zoom).
      if (drag.current) {
        drag.current = null;
        setShade(null);
        e.preventDefault();
      }
      return;
    }
    e.preventDefault();
    setActive(next);
  };

  const endDrag = (e: { currentTarget: Element; clientX: number }, commit: boolean) => {
    const d = drag.current;
    drag.current = null;
    setShade(null);
    const at = indexAt(e.currentTarget, e.clientX, n);
    if (!commit || !d?.moved || at === null || at === d.from) return;
    const [lo, hi] = d.from < at ? [d.from, at] : [at, d.from];
    const a = points[lo];
    const b = points[hi];
    if (a && b) onZoom?.(a.key, b.key);
  };

  const mid = Math.floor((n - 1) / 2);
  return (
    <div dir="ltr">
      <div style={{ position: "relative", height }}>
        <svg
          viewBox={`0 0 ${String(WIDTH)} ${String(height)}`}
          preserveAspectRatio="none"
          aria-hidden="true"
          style={{ width: "100%", height, display: "block", overflow: "visible" }}
        >
          {ticks.map((t) => (
            <line
              key={t}
              x1={0}
              x2={WIDTH}
              y1={y(t)}
              y2={y(t)}
              stroke={t === 0 ? token("chart-zero") : token("chart-grid")}
              strokeWidth={1}
              vectorEffect="non-scaling-stroke"
            />
          ))}
          {series
            .filter((s) => s.kind === "area")
            .map((s) => (
              <g key={s.key}>
                <path
                  d={band(areas.get(s.key) ?? [])}
                  fill={s.color}
                  fillOpacity={stacked ? 0.55 : 0.14}
                />
                <path
                  d={path((areas.get(s.key) ?? []).map((b) => b.high))}
                  fill="none"
                  stroke={s.color}
                  strokeWidth={stacked ? 1.5 : 2.5}
                  vectorEffect="non-scaling-stroke"
                />
              </g>
            ))}
          {lines.map((s) => (
            <path
              key={s.key}
              d={path(points.map((p) => p.values[s.key] ?? null))}
              fill="none"
              stroke={s.color}
              strokeWidth={2}
              strokeDasharray={s.kind === "dashed" ? "5 4" : undefined}
              vectorEffect="non-scaling-stroke"
            />
          ))}
          {shade && (
            <rect
              data-testid="zoom-shade"
              x={Math.min(x(shade.from), x(shade.to))}
              width={Math.abs(x(shade.to) - x(shade.from))}
              y={0}
              height={height}
              fill={token("accent")}
              fillOpacity={0.16}
              stroke={token("accent")}
              strokeWidth={1}
              vectorEffect="non-scaling-stroke"
            />
          )}
          {current !== null && (
            <line
              x1={x(current)}
              x2={x(current)}
              y1={0}
              y2={height}
              stroke={token("muted")}
              strokeWidth={1}
              vectorEffect="non-scaling-stroke"
            />
          )}
        </svg>
        {ticks.map((t) => (
          <span
            key={t}
            aria-hidden="true"
            style={{
              position: "absolute",
              left: 4,
              top: y(t) - 18,
              fontSize: 12,
              color: token("muted"),
              pointerEvents: "none",
            }}
          >
            {formatAxis(t)}
          </span>
        ))}
        {points.map((p, i) =>
          (p.marks ?? []).map((m, j) => {
            const first = series[0];
            const v = first ? (areas.get(first.key)?.[i]?.high ?? p.values[first.key] ?? 0) : 0;
            return (
              <span
                key={`${p.key}-${m.key}`}
                data-mark={m.direction}
                aria-hidden="true"
                style={{
                  position: "absolute",
                  left: `${String(xPercent(i))}%`,
                  top: y(v) + (m.direction === "up" ? 8 + j * 12 : -18 - j * 12),
                  width: 0,
                  height: 0,
                  marginLeft: -5,
                  borderLeft: "5px solid transparent",
                  borderRight: "5px solid transparent",
                  ...(m.direction === "up"
                    ? { borderBottom: `9px solid ${m.color}` }
                    : { borderTop: `9px solid ${m.color}` }),
                  pointerEvents: "none",
                }}
              />
            );
          }),
        )}
        {point && current !== null && (
          <ChartTooltip
            id={tooltipId}
            title={point.title}
            rows={rows}
            xPercent={xPercent(current)}
            dir={dir}
          />
        )}
        {/* Pointer and keyboard both move the active point; the slider announces it. */}
        <div
          role="slider"
          tabIndex={0}
          aria-label={label}
          aria-valuemin={0}
          aria-valuemax={Math.max(0, n - 1)}
          aria-valuenow={current ?? Math.max(0, n - 1)}
          aria-valuetext={valueText}
          aria-orientation="horizontal"
          onKeyDown={onKey}
          onFocus={() => {
            if (current === null && n > 0) setActive(n - 1);
          }}
          onBlur={() => {
            setActive(null);
          }}
          onPointerMove={(e) => {
            const at = indexAt(e.currentTarget, e.clientX, n);
            setActive(at);
            const d = drag.current;
            if (!d || at === null) return;
            // The button was let go somewhere we didn't hear (alt-tab, a lost capture).
            if (e.buttons === 0) {
              drag.current = null;
              setShade(null);
              return;
            }
            // A few pixels of wobble is still a click.
            if (!d.moved && Math.abs(e.clientX - d.x) < DRAG_SLOP) return;
            d.moved = true;
            setShade({ from: d.from, to: at });
          }}
          onPointerDown={(e) => {
            const at = indexAt(e.currentTarget, e.clientX, n);
            setActive(at);
            // Touch keeps scrolling and the tooltip: touch users pick a range with Custom.
            if (!onZoom || e.pointerType === "touch" || e.button !== 0 || at === null) return;
            drag.current = { from: at, x: e.clientX, moved: false };
            try {
              e.currentTarget.setPointerCapture(e.pointerId);
            } catch {
              // Not every environment can capture; the drag still ends on pointer up.
            }
          }}
          onPointerUp={(e) => {
            endDrag(e, true);
          }}
          onPointerCancel={(e) => {
            endDrag(e, false);
          }}
          onLostPointerCapture={(e) => {
            endDrag(e, false);
          }}
          onDoubleClick={() => {
            onResetZoom?.();
          }}
          onPointerLeave={(e) => {
            if (e.pointerType === "mouse") setActive(null);
          }}
          style={{
            position: "absolute",
            inset: 0,
            outlineOffset: 4,
            borderRadius: 8,
            cursor: "crosshair",
            userSelect: "none",
            touchAction: "pan-y",
          }}
        />
      </div>
      {n > 0 && (
        <div
          aria-hidden="true"
          style={{
            display: "flex",
            justifyContent: "space-between",
            fontSize: 13,
            color: token("muted"),
            paddingTop: 8,
          }}
        >
          <span>{points[0]?.tick}</span>
          {n > 2 && <span>{points[mid]?.tick}</span>}
          {n > 1 && <span>{points[n - 1]?.tick}</span>}
        </div>
      )}
    </div>
  );
}
