import { useState } from "react";

import { Isolated } from "../lib/Isolated";
import { token } from "../theme/theme";
import { ChartTooltip, type TooltipRow } from "./ChartTooltip";
import { linear, niceDomain } from "./scale";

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
  /** Under the bars: the year, "2026 to date". */
  label: string;
  /** A second line under the label (the year's inflation). */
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

/**
 * Grouped bars per period, oldest on the left in both languages. Each group is a button: hover,
 * tap or focus it for a tooltip with every value.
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
}: {
  series: readonly BarSeriesDef[];
  groups: readonly BarGroup[];
  /** The dashed marker's name and colour, when the groups have one. */
  marker?: { label: string; color: string };
  height?: number;
  /** The value above each bar (off on a phone, where the tooltip is enough). */
  showLabels?: boolean;
  /** One stacked bar per group (cost types), instead of bars side by side. */
  stacked?: boolean;
  /** The tooltip's name for a stacked group's total. */
  totalLabel?: string;
  dir: "rtl" | "ltr";
}) {
  const [active, setActive] = useState<number | null>(null);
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
  const pad = showLabels ? 22 : 4;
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

  const current = active !== null && active < n ? active : null;
  const shown = current === null ? null : groups[current];
  return (
    <div
      dir="ltr"
      onMouseLeave={() => {
        setActive(null);
      }}
      style={{ position: "relative", display: "flex", gap: 12, alignItems: "stretch" }}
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
              setActive(i);
            }}
            onFocus={() => {
              setActive(i);
            }}
            onBlur={() => {
              setActive(null);
            }}
            onClick={() => {
              setActive(i);
            }}
            style={{
              flex: 1,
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
              {stacked && (
                <>
                  {stackSegments(series, g.values).map((seg) => {
                    const color = series.find((x) => x.key === seg.key)?.color ?? token("muted");
                    return (
                      <div
                        key={seg.key}
                        data-bar={seg.key}
                        style={{
                          position: "absolute",
                          left: "28%",
                          width: "44%",
                          top: y(seg.high),
                          height: Math.max(MIN_BAR, y(seg.low) - y(seg.high)),
                          background: color,
                          boxSizing: "border-box",
                          borderTop: `1px solid ${token("card")}`,
                        }}
                      />
                    );
                  })}
                  {showLabels && g.total !== undefined && (
                    <span
                      style={{
                        position: "absolute",
                        left: 0,
                        right: 0,
                        textAlign: "center",
                        top:
                          Math.min(
                            zero,
                            ...stackSegments(series, g.values).map((seg) => y(seg.high)),
                          ) - 17,
                        fontSize: 12,
                        fontWeight: 700,
                      }}
                    >
                      <Isolated>{g.total}</Isolated>
                    </span>
                  )}
                </>
              )}
              {!stacked &&
                series.map((s, j) => {
                  const v = g.values[s.key];
                  if (v == null) return null;
                  const top = Math.min(y(v), zero);
                  const h = Math.max(MIN_BAR, Math.abs(y(v) - zero));
                  const left = 18 + j * (width + 4);
                  const labelTop = v >= 0 ? top - 17 : top + h + 3;
                  return (
                    <div key={s.key}>
                      <div
                        data-bar={s.key}
                        style={{
                          position: "absolute",
                          left: `${String(left)}%`,
                          width: `${String(width)}%`,
                          top,
                          height: h,
                          background: s.outlined ? token("twr-fill") : s.color,
                          border: s.outlined ? `1.5px solid ${s.color}` : "none",
                          boxSizing: "border-box",
                          borderRadius: 6,
                        }}
                      />
                      {showLabels && (
                        <span
                          style={{
                            position: "absolute",
                            left: `${String(left - width / 2)}%`,
                            width: `${String(width * 2)}%`,
                            textAlign: "center",
                            top: labelTop,
                            fontSize: 12,
                            fontWeight: s.outlined ? 500 : 700,
                            color: s.outlined
                              ? token("muted")
                              : (g.colors?.[s.key] ?? token("text")),
                          }}
                        >
                          <Isolated>{g.display[s.key]}</Isolated>
                        </span>
                      )}
                    </div>
                  );
                })}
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
            <span dir={dir} style={{ fontSize: 14, textAlign: "center" }}>
              {g.label}
            </span>
            {g.note && (
              <span dir={dir} style={{ fontSize: 12, color: token("muted"), textAlign: "center" }}>
                {g.note}
              </span>
            )}
          </button>
        );
      })}
      {shown && current !== null && (
        <ChartTooltip
          title={shown.label}
          rows={rowsFor(shown)}
          xPercent={(100 * (current + 0.5)) / n}
          dir={dir}
          top={4}
        />
      )}
    </div>
  );
}
