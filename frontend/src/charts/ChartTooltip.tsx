import type { CSSProperties, ReactNode } from "react";

import { Isolated } from "../lib/Isolated";
import { token } from "../theme/theme";
import { tooltipShift } from "./scale";

/** How a series is drawn, for its swatch in a legend or a tooltip. */
export type SwatchKind = "line" | "dashed" | "area" | "bar" | "outlined";

export interface TooltipRow {
  key: string;
  label: string;
  /** Already formatted (from the API's string). */
  value: string;
  color?: string;
  swatch?: SwatchKind;
  /** The value's own colour (gain or loss). */
  valueColor?: string;
  strong?: boolean;
  /** A line above the row: a total or a derived figure. */
  separated?: boolean;
}

export function Swatch({ color, kind }: { color: string; kind: SwatchKind }) {
  const base: CSSProperties = { display: "inline-block", flex: "none", boxSizing: "border-box" };
  if (kind === "line")
    return <span style={{ ...base, width: 14, height: 3, borderRadius: 2, background: color }} />;
  if (kind === "dashed")
    return <span style={{ ...base, width: 14, height: 0, borderTop: `2px dashed ${color}` }} />;
  if (kind === "outlined")
    return (
      <span
        style={{
          ...base,
          width: 12,
          height: 12,
          borderRadius: 3,
          background: token("twr-fill"),
          border: `1.5px solid ${color}`,
        }}
      />
    );
  return <span style={{ ...base, width: 12, height: 12, borderRadius: 3, background: color }} />;
}

/** The legend under or beside a chart. */
export function Legend({
  items,
}: {
  items: { key: string; label: string; color: string; kind: SwatchKind }[];
}) {
  return (
    <div
      style={{
        display: "flex",
        flexWrap: "wrap",
        gap: "8px 18px",
        fontSize: 14,
        color: token("muted"),
      }}
    >
      {items.map((item) => (
        <span key={item.key} style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
          <Swatch color={item.color} kind={item.kind} />
          {item.label}
        </span>
      ))}
    </div>
  );
}

/** The card a chart shows for the point or bar under the pointer (or keyboard focus). */
export function ChartTooltip({
  title,
  rows,
  xPercent,
  dir,
  top = 8,
  id,
}: {
  title: ReactNode;
  rows: TooltipRow[];
  xPercent: number;
  dir: "rtl" | "ltr";
  top?: number;
  id?: string;
}) {
  return (
    <div
      id={id}
      role="status"
      dir={dir}
      style={{
        position: "absolute",
        top,
        left: `${String(xPercent)}%`,
        transform: tooltipShift(xPercent),
        minWidth: 190,
        maxWidth: "min(320px, 90%)",
        background: token("card"),
        color: token("text"),
        border: `1px solid ${token("line")}`,
        borderRadius: 14,
        padding: "12px 14px",
        boxShadow: `0 8px 24px ${token("shadow")}`,
        display: "flex",
        flexDirection: "column",
        gap: 6,
        fontSize: 14,
        pointerEvents: "none",
        zIndex: 2,
      }}
    >
      <span style={{ fontWeight: 600 }}>{title}</span>
      {rows.map((row) => (
        <div
          key={row.key}
          style={{
            display: "flex",
            justifyContent: "space-between",
            gap: 16,
            ...(row.separated ? { borderTop: `1px solid ${token("soft")}`, paddingTop: 6 } : {}),
          }}
        >
          <span
            style={{ display: "inline-flex", alignItems: "center", gap: 6, color: token("muted") }}
          >
            {row.color && row.swatch && <Swatch color={row.color} kind={row.swatch} />}
            {row.label}
          </span>
          <span
            style={{ fontWeight: row.strong ? 600 : 400, color: row.valueColor ?? token("text") }}
          >
            <Isolated>{row.value}</Isolated>
          </span>
        </div>
      ))}
    </div>
  );
}
