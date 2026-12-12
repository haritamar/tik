import { Group, Stack, Text } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { checkWindow, type DayWindow } from "../analytics/range";
import { formatDate } from "../lib/format";
import { token } from "../theme/theme";
import { Segmented } from "./common";

// The range control shared by Home's wealth chart and Returns' period: the presets (1Y, 3Y, 5Y,
// All, Custom) and the custom date fields. Each page keeps its range in its own URL params.

export const RANGES = ["1y", "3y", "5y", "all"] as const;
export type Range = (typeof RANGES)[number];
export const RANGE_YEARS: Record<Range, number | null> = { "1y": 1, "3y": 3, "5y": 5, all: null };
export type RangeChoice = Range | "exact" | "custom";

/**
 * "Exact data only": the period starts at the latest day from which every account in the scope
 * is exact, when some of the history is estimated from monthly statements.
 */
export const EXACT = "exact" as const;

/** The range a URL value names, "exact" included (see `effectiveChoice`). */
export function asChoice(value: string | null): Range | "exact" {
  return value === EXACT ? EXACT : asRange(value);
}

/**
 * What the choice means now: "exact" needs a day to start from (`exactFrom`, known from a
 * whole-history response), and without one it is "all".
 */
export function effectiveChoice(
  choice: Range | "exact",
  exactFrom: string | null,
): Range | "exact" {
  return choice === EXACT && exactFrom === null ? "all" : choice;
}

export function asRange(value: string | null): Range {
  return RANGES.find((r) => r === value) ?? "all";
}

export interface RangeKeys {
  range: string;
  from: string;
  to: string;
}
export const RANGE_KEYS: RangeKeys = { range: "range", from: "from", to: "to" };

const INPUT_STYLE = {
  font: "inherit",
  minHeight: 44,
  padding: "0 10px",
  borderRadius: 10,
  border: `1px solid ${token("line")}`,
  background: token("card"),
  color: token("text"),
} as const;

/**
 * The date fields of a custom range: a pair is applied only once it can be shown. With
 * `fromOnly` the end is fixed at `max` and only the start is edited.
 */
export function RangeInputs({
  window,
  min,
  max,
  fromOnly = false,
  onChange,
}: {
  window: DayWindow;
  min: string | null;
  max: string;
  fromOnly?: boolean;
  onChange: (next: DayWindow) => void;
}) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState(window);
  const [seen, setSeen] = useState(window);
  // The chart can change the range under the fields (a drag): follow it.
  if (seen.from !== window.from || seen.to !== window.to) {
    setSeen(window);
    setDraft(window);
  }
  const check = checkWindow(draft.from, draft.to, min, max);
  const message =
    check === "invalid"
      ? t("home.rangeInvalid")
      : check === "order"
        ? t("home.rangeOrder")
        : check === "outside"
          ? t("home.rangeOutside", {
              min: formatDate(min ?? draft.from),
              max: formatDate(max),
            })
          : null;
  const edit = (next: DayWindow) => {
    setDraft(next);
    if (checkWindow(next.from, next.to, min, max) === "ok") onChange(next);
  };
  const field = (which: "from" | "to") => (
    <label style={{ display: "flex", flexDirection: "column", gap: 4, fontSize: 14 }}>
      <span style={{ color: token("muted") }}>
        {which === "from" ? t("home.rangeFrom") : t("home.rangeTo")}
      </span>
      <input
        type="date"
        value={draft[which]}
        min={min ?? undefined}
        max={max}
        aria-invalid={check !== "ok"}
        style={INPUT_STYLE}
        onChange={(e) => {
          edit({ ...draft, [which]: e.target.value });
        }}
      />
    </label>
  );
  return (
    <Stack gap={6}>
      <Group gap={12} align="flex-end" wrap="wrap">
        {field("from")}
        {!fromOnly && field("to")}
      </Group>
      {message && (
        <Text fz={14} c={token("loss")} role="alert">
          {message}
        </Text>
      )}
    </Stack>
  );
}

/** The preset buttons and Custom. */
export function RangePresets({
  value,
  customDisabled = false,
  exact = false,
  label,
  onChange,
}: {
  label?: string;
  /** Offers "exact data only" (only when some of the history is estimated). */
  exact?: boolean;
  value: RangeChoice;
  customDisabled?: boolean;
  onChange: (choice: RangeChoice) => void;
}) {
  const { t } = useTranslation();
  return (
    <Segmented<RangeChoice>
      label={label ?? t("home.range")}
      options={[
        ...RANGES.map((r) => ({ value: r, label: t(`home.ranges.${r}`) })),
        ...(exact ? [{ value: EXACT, label: t("home.ranges.exact") }] : []),
        { value: "custom" as const, label: t("home.ranges.custom"), disabled: customDisabled },
      ]}
      value={value}
      onChange={onChange}
      background={token("soft")}
    />
  );
}
