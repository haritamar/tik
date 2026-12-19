import { Group, Stack, Text } from "@mantine/core";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { EstimatedMark } from "../../analytics/EstimatedHistory";
import type { PeriodOut } from "../../analytics/rates";
import type { components } from "../../api/schema";
import type { Language } from "../../i18n";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMonth, formatNumber, formatPercent } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { token } from "../../theme/theme";
import { CardTitle } from "../common";
import { type NoteData, NoteText } from "../dataPage/Notice";
import { InfoButton } from "../InfoButton";

type RiskOut = components["schemas"]["RiskOut"];

const KINDS = ["volatility", "fall", "sharpe"] as const;
type Kind = (typeof KINDS)[number];

interface Figure {
  kind: Kind;
  value: string | null;
  /** Why there is no value. */
  why: NoteData | null;
  /** The months of the worst fall; null when it never fell. */
  months: { peak: string; trough: string } | null;
}

/** The months of a fall; its days when both are in one month (a fall in the first month). */
function fallDays(peak: string, trough: string) {
  const format = formatMonth(peak) === formatMonth(trough) ? formatDate : formatMonth;
  return { peak: format(peak), trough: format(trough) };
}

/** The three figures of a row as the page shows them, nominal or real. */
function figuresOf(risk: RiskOut, real: boolean, language: Language): Figure[] {
  const moves = real ? risk.real : risk.nominal;
  const why = risk.why ?? (real ? risk.no_real : null);
  return [
    {
      kind: "volatility",
      value: moves ? formatPercent(moves.volatility, language) : null,
      why,
      months: null,
    },
    {
      kind: "fall",
      value: moves ? formatPercent(moves.fall, language) : null,
      why,
      months: moves?.peak && moves.trough ? fallDays(moves.peak, moves.trough) : null,
    },
    {
      kind: "sharpe",
      value: risk.sharpe === null ? null : formatNumber(risk.sharpe.toFixed(2), language, 2),
      why: risk.why ?? risk.no_sharpe,
      months: null,
    },
  ];
}

const SHORT: Readonly<Record<string, string>> = {
  risk_too_short: "tooShort",
  risk_property: "property",
  risk_gain_in_one_sum: "oneSum",
  risk_no_rate: "noRate",
  risk_steady: "steady",
  no_cpi: "noIndex",
  cpi_starts_later: "noIndex",
  cpi_ends_earlier: "noIndex",
};

/** Why a figure is missing, in the few words a table cell has room for. */
function Why({ note }: { note: NoteData | null }) {
  const { t } = useTranslation();
  if (!note) return null;
  return (
    <span style={{ fontSize: 12, fontWeight: 400, color: token("muted") }}>
      {t(`returns.risk.short.${SHORT[note.code] ?? "other"}`)}
    </span>
  );
}

/**
 * How bumpy the way was, beside the returns: volatility, the worst fall, and the return per unit
 * of risk. A figure that can't be computed says why.
 */
export function RiskFigures({
  row,
  real,
  currency,
  accounts = [],
}: {
  row: PeriodOut | undefined;
  real: boolean;
  currency: string;
  /** To name the accounts the figures leave out. */
  accounts?: readonly { id: number; display_name: string }[];
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const risk = row?.risk;
  if (!risk) return null;
  const names = new Map(accounts.map((a) => [a.id, a.display_name]));
  // The accounts with the same reason are named together.
  const reasons = new Map<string, { why: NoteData; names: string[] }>();
  // No figures because every account is left out: one such account's reason says it all. Else the
  // reason is about the accounts that count, and those left out are named beside it.
  const allLeftOut = risk.left_out.some((left) => left.why.code === risk.why?.code);
  if (!allLeftOut || risk.left_out.length > 1) {
    for (const left of risk.left_out) {
      const found = reasons.get(left.why.code) ?? { why: left.why, names: [] };
      found.names.push(names.get(left.account_id) ?? String(left.account_id));
      reasons.set(left.why.code, found);
    }
  }
  const against = t(`returns.risk.against.${currency === "USD" ? "USD" : "ILS"}`);
  return (
    <Stack gap={10}>
      <CardTitle>{t("returns.risk.title")}</CardTitle>
      {risk.why ? (
        (!allLeftOut || reasons.size === 0) && (
          <Text fz={14} c={token("muted")} data-fb="risk-why">
            <NoteText note={risk.why} />
          </Text>
        )
      ) : (
        <>
          <Group gap={24} align="flex-start" wrap="wrap">
            {figuresOf(risk, real, language).map((f) => (
              <Stack key={f.kind} gap={2} style={{ flex: "1 1 180px" }} data-fb={`risk-${f.kind}`}>
                <Text fz={14} c={token("muted")}>
                  {t(`returns.risk.${f.kind}`)}
                </Text>
                <Text fz={20} fw={600} component="div">
                  <Isolated>{f.value ?? "—"}</Isolated> <EstimatedMark exactFrom={row.exact_from} />
                </Text>
                <Text fz={13} c={token("muted")} component="div">
                  {f.value === null && f.why ? (
                    <NoteText note={f.why} />
                  ) : f.kind === "fall" ? (
                    f.months ? (
                      t("returns.risk.fallMonths", f.months)
                    ) : (
                      f.value !== null && t("returns.risk.noFall")
                    )
                  ) : f.kind === "volatility" ? (
                    t("returns.risk.aYear")
                  ) : (
                    against
                  )}
                </Text>
                <div style={{ marginInlineStart: -10 }}>
                  <InfoButton
                    label={t("returns.risk.info", { figure: t(`returns.risk.${f.kind}`) })}
                  >
                    <Text fz={14} lh={1.5} c={token("muted")}>
                      {t(`returns.risk.${f.kind}Help`, { against })}
                    </Text>
                  </InfoButton>
                </div>
              </Stack>
            ))}
          </Group>
          {risk.start && (
            <Text fz={13} c={token("muted")}>
              {t("returns.risk.basis", {
                months: risk.months,
                date: formatDate(risk.start),
                ...(real ? { context: "real" } : {}),
              })}
            </Text>
          )}
        </>
      )}
      {[...reasons.values()].map((r) => (
        <Text key={r.why.code} fz={13} c={token("muted")} data-fb="risk-left-out">
          {t("returns.risk.without", { names: r.names.join(", ") })} <NoteText note={r.why} />
        </Text>
      ))}
    </Stack>
  );
}

/** The headings of the three columns `RiskCells` fills. */
export function useRiskColumns(): { key: Kind; label: string }[] {
  const { t } = useTranslation();
  return KINDS.map((key) => ({ key, label: t(`returns.risk.${key}`) }));
}

/** One row's three cells: the figures, or one cell across with why there are none. */
export function RiskCells({ row, real }: { row: PeriodOut | undefined; real: boolean }) {
  const { language } = useLanguage();
  const risk = row?.risk;
  const padding = "10px 12px";
  if (!risk || risk.why)
    return (
      <td colSpan={KINDS.length} style={{ padding }}>
        {risk ? <Why note={risk.why} /> : "—"}
      </td>
    );
  return figuresOf(risk, real, language).map((f) => (
    <td key={f.kind} style={{ padding }}>
      {f.value === null ? <Why note={f.why} /> : <Isolated>{f.value}</Isolated>}
    </td>
  ));
}

/** The same in one line, for a phone's card. */
export function RiskLine({ row, real }: { row: PeriodOut | undefined; real: boolean }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const risk = row?.risk;
  if (!risk) return null;
  const items: [string, ReactNode][] = risk.why
    ? [[t("returns.risk.title"), <Why key="why" note={risk.why} />]]
    : figuresOf(risk, real, language).map((f) => [
        t(`returns.risk.${f.kind}`),
        f.value === null ? (
          <Why key={f.kind} note={f.why} />
        ) : (
          <Isolated key={f.kind}>{f.value}</Isolated>
        ),
      ]);
  return (
    <div style={{ display: "flex", flexWrap: "wrap", gap: "2px 12px", fontSize: 12 }}>
      {items.map(([label, value]) => (
        <span key={label}>
          <span style={{ color: token("muted") }}>{label}:</span> {value}
        </span>
      ))}
    </div>
  );
}
