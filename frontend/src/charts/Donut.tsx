import { type ReactNode, useState } from "react";

import { Isolated } from "../lib/Isolated";
import { token } from "../theme/theme";

export interface DonutSlice {
  key: string;
  label: string;
  /** Its share of the whole (a fraction), for drawing. */
  weight: number;
  /** A badge after the label in its legend row. */
  badge?: ReactNode;
  /** The share as shown ("42.1%"). */
  display: string;
  /** What it amounts to, as shown (₪812,000), when known. */
  amount?: string;
  /** A line under its legend row (bonds: "of which guaranteed 10%"). */
  note?: string;
  color: string;
}

const R = 70;
const STROKE = 26;
const CIRCUMFERENCE = 2 * Math.PI * R;

/**
 * A ring of shares with its legend. The legend lists every slice and its share, so nothing has
 * to be read off the ring; hovering a row or a slice puts that slice in the middle.
 */
export function Donut({
  slices,
  label,
  centerLabel,
  idle,
}: {
  slices: readonly DonutSlice[];
  /** What the ring shows, for screen readers and its heading. */
  label: string;
  /** The middle's caption when no slice is picked (the largest slice's share shows). */
  centerLabel?: string;
  /** The middle when no slice is picked, instead of the largest slice (a total, say). */
  idle?: { label: string; value: string };
}) {
  const [active, setActive] = useState<string | null>(null);
  const shown = slices.filter((s) => s.weight > 0);
  const largest = shown.reduce<DonutSlice | null>(
    (a, s) => (a === null || s.weight > a.weight ? s : a),
    null,
  );
  const picked = shown.find((s) => s.key === active);
  const fallback = idle ? { label: idle.label, display: idle.value } : largest;
  const center = picked ?? fallback;
  const total = shown.reduce((sum, s) => sum + s.weight, 0) || 1;
  const lengths = shown.map((s) => (CIRCUMFERENCE * s.weight) / total);
  const offsets = lengths.map((_, i) => lengths.slice(0, i).reduce((a, b) => a + b, 0));
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      <div style={{ position: "relative", width: 180, height: 180, alignSelf: "center" }}>
        <svg viewBox="0 0 180 180" width={180} height={180} role="img" aria-label={label}>
          <circle cx={90} cy={90} r={R} fill="none" stroke={token("soft")} strokeWidth={STROKE} />
          {shown.map((s, i) => {
            const length = lengths[i] ?? 0;
            const dash = `${String(length)} ${String(CIRCUMFERENCE - length)}`;
            return (
              <circle
                key={s.key}
                data-slice={s.key}
                cx={90}
                cy={90}
                r={R}
                fill="none"
                stroke={s.color}
                strokeWidth={active === s.key ? STROKE + 6 : STROKE}
                strokeDasharray={dash}
                strokeDashoffset={-(offsets[i] ?? 0)}
                transform="rotate(-90 90 90)"
                onMouseEnter={() => {
                  setActive(s.key);
                }}
                onMouseLeave={() => {
                  setActive(null);
                }}
              >
                <title>{`${s.label}: ${s.display}`}</title>
              </circle>
            );
          })}
        </svg>
        {center && (
          <div
            aria-hidden="true"
            style={{
              position: "absolute",
              inset: 40,
              display: "flex",
              flexDirection: "column",
              alignItems: "center",
              justifyContent: "center",
              textAlign: "center",
              pointerEvents: "none",
            }}
          >
            <span style={{ fontSize: 12, color: token("muted"), lineHeight: 1.2 }}>
              {!picked && centerLabel ? centerLabel : center.label}
            </span>
            <span style={{ fontSize: 22, fontWeight: 700 }}>
              <Isolated>{center.display}</Isolated>
            </span>
            {picked?.amount && (
              <span style={{ fontSize: 12, color: token("muted") }}>
                <Isolated>{picked.amount}</Isolated>
              </span>
            )}
          </div>
        )}
      </div>
      <ul
        style={{
          listStyle: "none",
          margin: 0,
          padding: 0,
          display: "flex",
          flexDirection: "column",
          gap: 4,
        }}
      >
        {shown.map((s) => (
          <li
            key={s.key}
            onMouseEnter={() => {
              setActive(s.key);
            }}
            onMouseLeave={() => {
              setActive(null);
            }}
            style={{
              display: "flex",
              flexWrap: "wrap",
              alignItems: "center",
              gap: 10,
              fontSize: 14,
              minHeight: 32,
              padding: "0 6px",
              borderRadius: 8,
              background: active === s.key ? token("chart-hover") : "transparent",
            }}
          >
            <span
              style={{ width: 10, height: 10, borderRadius: 3, background: s.color, flex: "none" }}
            />
            <span style={{ flex: 1, minWidth: 0 }}>
              <Isolated>{s.label}</Isolated>
              {s.badge}
            </span>
            {s.amount && (
              <span style={{ color: token("muted") }}>
                <Isolated>{s.amount}</Isolated>
              </span>
            )}
            <span style={{ color: token("muted"), minWidth: 48, textAlign: "end" }}>
              <Isolated>{s.display}</Isolated>
            </span>
            {s.note && (
              <span
                style={{
                  flexBasis: "100%",
                  paddingInlineStart: 20,
                  fontSize: 13,
                  color: token("muted"),
                }}
              >
                <Isolated>{s.note}</Isolated>
              </span>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}
