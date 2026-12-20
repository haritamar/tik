import { Anchor, Group, Stack, Text, UnstyledButton } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { type ReactNode, useState } from "react";
import { Trans, useTranslation } from "react-i18next";

import { Approximate } from "../../analytics/Approximate";
import { EstimatedFoot } from "../../analytics/EstimatedFoot";
import { PropertyNotes } from "../../analytics/PropertyNotes";
import {
  type AccountOut,
  type CostsOut,
  type Scope,
  useAccounts,
  useCosts,
  useSecurities,
} from "../../analytics/queries";
import { groupsIn, type ScopeChoice } from "../../analytics/scopes";
import { MOST_NAMES, type NameItem, NameList, ValueNotice } from "../../analytics/ValueNotice";
import { BarChart, type BarGroup } from "../../charts/BarChart";
import { Legend } from "../../charts/ChartTooltip";
import { plotValue } from "../../charts/scale";
import { directionOf } from "../../i18n";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatPercent } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { PHONE_QUERY } from "../../shell/nav";
import { token } from "../../theme/theme";
import { Card, CardSkeleton, CardTitle, EmptyState, ErrorState, Segmented } from "../common";
import { distinctNotes, SecurityLink } from "../dataPage/Notice";
import { GroupHelp } from "../GroupHelp";
import { PageTitle, PortfolioGate } from "../Page";
import { ProblemList, Problems } from "../Problems";

/** The cost types, in the order of the stack: what was paid, then the estimated fund fees. */
const COST_TYPES = [
  "account_fees",
  "trading",
  "crypto",
  "property_costs",
  "mortgage_interest",
  "mortgage_fees",
  "fund_fees",
] as const;
export type CostType = (typeof COST_TYPES)[number];
type Unit = "ils" | "pct";
type YearRow = CostsOut["rows"][number];
type Sum = NonNullable<CostsOut["to_date"]>;
type Figure = YearRow | Sum;
type T = ReturnType<typeof useTranslation>["t"];
type Format = { money: (v: string) => string; pct: (v: number | null) => string };

const TYPE_COLOR: Record<CostType, string> = {
  account_fees: token("series-1"),
  trading: token("series-2"),
  crypto: token("series-4"),
  property_costs: token("series-3"),
  mortgage_interest: token("series-6"),
  mortgage_fees: token("series-7"),
  fund_fees: token("series-5"),
};

const NONZERO = /[1-9]/;

/** The types shown: the properties' costs and the mortgages' interest and fees only where there
 * were some (a mortgage whose interest isn't known yet still shows its note, not a column). */
export function typesIn(costs: CostsOut): CostType[] {
  const some = (k: "mortgage_interest" | "mortgage_fees") =>
    costs.totals.some((r) => NONZERO.test(r[k]));
  const hasProperty = costs.totals.some((r) => r.property_costs_by_item.length > 0);
  return COST_TYPES.filter(
    (k) =>
      (k !== "property_costs" || hasProperty) &&
      (k !== "mortgage_interest" || some(k)) &&
      (k !== "mortgage_fees" || some(k)),
  );
}

/** "2025"; "2026 to 15/11" for a year that stops early; "2024 from 10/06" for one that
 * starts late. */
export function yearName(row: YearRow, t: T): string {
  if (!row.start.endsWith("-01-01"))
    return t("returns.fromDate", { year: row.year, date: formatDate(row.start, { short: true }) });
  if (!row.end.endsWith("-12-31"))
    return t("returns.toDate", { year: row.year, date: formatDate(row.end, { short: true }) });
  return String(row.year);
}

/** A figure that is a minimum reads "At least ..." (the API says which; never worked out here). */
function least(text: string, minimum: boolean, t: T, inline = false): string {
  return minimum ? t(inline ? "costs.atLeastInline" : "costs.atLeast", { value: text }) : text;
}

/** One cost type of a row or period in shekels: null for fund fees that could not be counted. */
function typeAmount(r: Figure, k: CostType): string | null {
  return r[k];
}

function Kpi({
  label,
  value,
  note,
  more,
  children,
}: {
  label: string;
  value: string;
  note: string;
  more?: string | undefined;
  children?: ReactNode;
}) {
  return (
    <Card fb="kpi" style={{ flex: "1 1 220px", gap: 4 }} padding="20px 22px" component="div">
      <Text fz={14} c={token("muted")}>
        {label}
      </Text>
      <Text fz={28} fw={700}>
        <Isolated>{value}</Isolated>
      </Text>
      <Text fz={13} c={token("muted")}>
        {note}
      </Text>
      {more && (
        <Text fz={13} c={token("muted")}>
          {more}
        </Text>
      )}
      {children}
    </Card>
  );
}

/** The headline: the total in the chosen unit, a minimum marked. The API sends the total and its
 * share; nothing is added here. */
function headline(f: Figure, unit: Unit, format: Format, t: T, inline = false): string {
  if (unit === "ils") return least(format.money(f.total), f.total_is_minimum, t, inline);
  return least(format.pct(f.share), f.total_is_minimum && f.share !== null, t, inline);
}

/** The line under a headline: how much of it is estimated fund fees, "at least" when that part
 * is a minimum; null when there is no figure to say (a % without an average value). */
function feesLine(f: Figure, unit: Unit, format: Format, t: T): string | null {
  if (f.fund_fees === null || f.fund_fees_state === "unknown") return t("costs.ofWhichFeesUnknown");
  if (unit === "pct" && f.fund_fees_share === null) return null;
  const text = unit === "ils" ? format.money(f.fund_fees) : format.pct(f.fund_fees_share);
  return t("costs.ofWhichFees", {
    value: least(text, f.fund_fees_state === "minimum", t, true),
  });
}

/** Names of securities, each a link to its details, cut when long (as the old-price notice). */
function Names({ items }: { items: NameItem[] }) {
  const [open, setOpen] = useState(false);
  const { t } = useTranslation();
  return (
    <>
      <NameList items={items} collapsed={!open} />
      {items.length > MOST_NAMES && (
        <>
          {" "}
          <UnstyledButton
            fz={13}
            fw={600}
            c={token("link")}
            aria-expanded={open}
            onClick={() => {
              setOpen((o) => !o);
            }}
          >
            {open ? t("analytics.showFewer") : t("analytics.showAll")}
          </UnstyledButton>
        </>
      )}
    </>
  );
}

/** Under a headline: the fund fees part, and when the figure is a minimum why, with the
 * accounts and funds that make it so (this figure's own, held now or not). */
function FeeNotes({
  f,
  unit,
  format,
  accounts,
}: {
  f: Figure;
  unit: Unit;
  format: Format;
  accounts: readonly AccountOut[];
}) {
  const { t } = useTranslation();
  const securities = useSecurities();
  const line = feesLine(f, unit, format, t);
  const funds = (ids: readonly number[]): NameItem[] =>
    ids.map((id) => {
      const name = securities.data?.find((s) => s.id === id)?.name ?? String(id);
      return { key: id, name, node: <SecurityLink id={id}>{name}</SecurityLink> };
    });
  const left = f.accounts_left_out;
  // No percentage: the lines explain only why there is none (an account left out, else a fund
  // that couldn't be valued), never a missing fee, which doesn't.
  const noShare = unit === "pct" && f.share === null;
  const lines = [
    {
      key: "left",
      i18nKey: noShare ? "costs.leftOutNoShare" : "costs.leftOut",
      count: left.length,
      items: left.map((id) => ({
        key: id,
        name: accounts.find((a) => a.id === id)?.display_name ?? String(id),
      })),
    },
    {
      key: "nofee",
      i18nKey: "costs.minimumNoFee",
      count: f.funds_without_fee.length,
      items: funds(f.funds_without_fee),
    },
    {
      key: "unvalued",
      i18nKey: "costs.minimumUnvalued",
      count: f.funds_unvalued.length,
      items: funds(f.funds_unvalued),
    },
  ].filter((l) => l.count > 0 && (!noShare || l.key === (left.length > 0 ? "left" : "unvalued")));
  return (
    <>
      {line && (
        <Text fz={13} c={token("muted")}>
          <Isolated>{line}</Isolated>
        </Text>
      )}
      {f.mortgage_partial && (
        <Text fz={13} c={token("warn")}>
          {t("costs.mortgagePartial")}
        </Text>
      )}
      {f.total_is_minimum && f.fund_fees === null && !noShare && (
        <Text fz={13} c={token("warn")}>
          {t("costs.paidOnly")}
        </Text>
      )}
      {f.total_is_minimum &&
        lines.map((l) => (
          <Text key={l.key} fz={13} c={token("warn")}>
            <Trans
              t={t}
              i18nKey={l.i18nKey}
              count={l.count}
              components={{ names: <Names items={l.items} /> }}
            />
          </Text>
        ))}
      {f.total_is_minimum && lines.some((l) => l.key !== "unvalued") && (
        <Anchor href="#/data" c={token("link")} fz={13} fw={600}>
          {t("costs.toData")}
        </Anchor>
      )}
    </>
  );
}

function Kpis({
  costs,
  unit,
  accounts,
}: {
  costs: CostsOut;
  unit: Unit;
  accounts: readonly AccountOut[];
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const money = (v: string) => formatMoney(v, costs.currency, language);
  const pct = (v: number | null) =>
    v === null ? t("costs.noPct") : formatPercent(v, language, { decimals: 2 });
  const format: Format = { money, pct };
  const toDate = costs.to_date;
  const same = costs.same_period_last_year;
  const year = Number(costs.end.slice(0, 4));
  const last = costs.totals.find((r) => r.year === year - 1);
  // "0.52% of assets": "at least" in front when the figure is a minimum; no sentence at all
  // when there is no percentage.
  const shareOf = (f: Figure) =>
    f.share === null ? null : least(pct(f.share), f.total_is_minimum, t, true);
  const inUnit = (f: Figure, amount: string | null, share: number | null) =>
    least(unit === "ils" ? money(amount ?? f.total) : pct(share), f.total_is_minimum, t, true);
  const paceText = (sum: Sum) => {
    if (sum.pace === null || (unit === "pct" && sum.pace_share === null)) return false;
    const pace = unit === "ils" ? money(sum.pace) : pct(sum.pace_share);
    return t(sum.total_is_minimum ? "costs.paceLeast" : "costs.pace", { pace });
  };
  // Comparing this year with the same days last year: say when only one side is a minimum.
  const compare =
    toDate &&
    same &&
    toDate.total_is_minimum !== same.total_is_minimum &&
    (unit === "ils" || (toDate.share !== null && same.share !== null))
      ? t(toDate.total_is_minimum ? "costs.compareThis" : "costs.compareLast")
      : null;
  const sameText =
    same && (unit === "ils" || same.share !== null)
      ? t("costs.samePeriod", {
          year: year - 1,
          value: inUnit(same, same.total, same.share),
        })
      : false;
  return (
    <Group gap={16} align="stretch" wrap="wrap" data-fb="kpis">
      {toDate && (
        <Kpi
          label={t("costs.ytd", { year })}
          value={headline(toDate, unit, format, t)}
          note={
            shareOf(toDate) === null
              ? t("costs.ytdNoteIls", { date: formatDate(toDate.end, { short: true }) })
              : t("costs.ytdNote", {
                  share: shareOf(toDate),
                  date: formatDate(toDate.end, { short: true }),
                })
          }
          more={[paceText(toDate), sameText].filter(Boolean).join(" · ")}
        >
          <FeeNotes f={toDate} unit={unit} format={format} accounts={accounts} />
          {compare && (
            <Text fz={13} c={token("warn")}>
              {compare}
            </Text>
          )}
        </Kpi>
      )}
      {last && (
        <Kpi
          label={t("costs.lastYear", { year: last.year })}
          value={headline(last, unit, format, t)}
          note={lastYearNote(last, shareOf(last), t)}
        >
          <FeeNotes f={last} unit={unit} format={format} accounts={accounts} />
        </Kpi>
      )}
      {costs.all_time && (
        <Kpi
          label={t("costs.allTime", { date: formatDate(costs.all_time.start) })}
          value={headline(costs.all_time, unit, format, t)}
          note={
            unit === "pct"
              ? t("costs.allTimePct", { date: formatDate(costs.all_time.start) })
              : t("costs.allTimeNote")
          }
        >
          <FeeNotes f={costs.all_time} unit={unit} format={format} accounts={accounts} />
        </Kpi>
      )}
    </Group>
  );
}

/** Under last year's headline: its share of assets (or nothing about assets without one). */
function lastYearNote(last: YearRow, share: string | null, t: T): string {
  const full = last.start.endsWith("-01-01") && last.end.endsWith("-12-31");
  const from = formatDate(last.start, { short: true });
  const to = formatDate(last.end, { short: true });
  if (share === null)
    return full ? t("costs.lastYearFull") : t("costs.lastYearRange", { from, to });
  return full
    ? t("costs.lastYearNote", { share })
    : t("costs.lastYearPartial", { share, from, to });
}

/** One short note under the chart and the table: the parts of a total are sums of the accounts
 * counted, so say which account they are without (instead of marking each part). */
function WithoutNote({
  ids,
  accounts,
}: {
  ids: readonly number[];
  accounts: readonly AccountOut[];
}) {
  const { t } = useTranslation();
  if (ids.length === 0) return null;
  const items = ids.map((id) => ({
    key: id,
    name: accounts.find((a) => a.id === id)?.display_name ?? String(id),
  }));
  return (
    <Text fz={13} c={token("warn")}>
      <Trans
        t={t}
        i18nKey="costs.withoutNote"
        count={ids.length}
        components={{ names: <NameList items={items} /> }}
      />
    </Text>
  );
}

/** One bar per year: stacked by cost type in shekels, the total's share of assets in %. */
export function costBars(costs: CostsOut, unit: Unit, t: T, language: "he" | "en"): BarGroup[] {
  const money = (v: string) => formatMoney(v, costs.currency, language);
  const pct = (v: number) => formatPercent(v, language, { decimals: 2 });
  const types = typesIn(costs);
  return [...costs.totals]
    .sort((a, b) => a.year - b.year)
    .map((row) => {
      const display = Object.fromEntries(
        types.map((k) => {
          const amount = typeAmount(row, k);
          if (amount === null) return [k, t("costs.fundFeesUnknown")];
          return [
            k,
            least(money(amount), k === "fund_fees" && row.fund_fees_state === "minimum", t),
          ];
        }),
      );
      const share = row.share === null ? "—" : least(pct(row.share), row.total_is_minimum, t);
      return unit === "ils"
        ? {
            key: String(row.year),
            year: row.year,
            label: yearName(row, t),
            values: Object.fromEntries(types.map((k) => [k, plotValue(typeAmount(row, k))])),
            display,
            total: least(money(row.total), row.total_is_minimum, t),
          }
        : {
            key: String(row.year),
            year: row.year,
            label: yearName(row, t),
            values: { share: row.share },
            display: { ...display, share },
          };
    });
}

function CostChart({
  costs,
  unit,
  accounts,
}: {
  costs: CostsOut;
  unit: Unit;
  accounts: readonly AccountOut[];
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const types = typesIn(costs).map((k) => ({
    key: k,
    label: t(`costs.types.${k}`),
    color: TYPE_COLOR[k],
  }));
  return (
    <Card fb="costs-chart" aria-labelledby="costs-chart">
      <Group justify="space-between" gap={12}>
        <Stack gap={2}>
          <CardTitle id="costs-chart">{t("costs.chartTitle")}</CardTitle>
          <Text fz={14} c={token("muted")}>
            {unit === "ils" ? t("costs.subIls") : t("costs.subPct")}
          </Text>
        </Stack>
        {unit === "ils" && <Legend items={types.map((x) => ({ ...x, kind: "bar" as const }))} />}
      </Group>
      <BarChart
        series={
          unit === "ils"
            ? types
            : [{ key: "share", label: t("costs.share"), color: token("series-1") }]
        }
        groups={costBars(costs, unit, t, language)}
        stacked={unit === "ils"}
        totalLabel={t("costs.total")}
        showLabels={!phone}
        dir={directionOf(language)}
      />
      <Text fz={13} c={token("muted")}>
        {phone ? t("charts.tapHint") : t("costs.pctNote")}
      </Text>
      <WithoutNote
        ids={[...new Set(costs.totals.flatMap((r) => r.accounts_left_out))]}
        accounts={accounts}
      />
    </Card>
  );
}

function CostTable({
  costs,
  unit,
  accounts,
}: {
  costs: CostsOut;
  unit: Unit;
  accounts: readonly AccountOut[];
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const years = [...new Set(costs.totals.map((r) => r.year))].sort((a, b) => a - b);
  const [chosen, setChosen] = useState<number | null>(null);
  const year = chosen !== null && years.includes(chosen) ? chosen : (years.at(-1) ?? null);
  const names = new Map(accounts.map((a) => [a.id, a]));
  const rows = costs.rows.filter((r) => r.year === year);
  const total = costs.totals.find((r) => r.year === year);
  const money = (v: string) => formatMoney(v, costs.currency, language);
  const pct = (v: number | null) =>
    v === null ? "—" : formatPercent(v, language, { decimals: 2 });
  const amount = (r: YearRow, k: CostType) => {
    const v = typeAmount(r, k);
    return v === null
      ? "—"
      : least(money(v), k === "fund_fees" && r.fund_fees_state === "minimum", t);
  };
  const types = typesIn(costs);
  // What a property's costs were: "Insurance ₪900 · Repair ₪450".
  const itemsOf = (r: YearRow) =>
    r.property_costs_by_item
      .map((c) => `${t(`data.propertyItems.${c.item}`)} ${money(c.amount)}`)
      .join(" · ");
  const headlineOf = (r: YearRow) => headline(r, unit, { money, pct: (v) => pct(v) }, t);
  const partial = total !== undefined && !total.end.endsWith("-12-31");
  const nameOf = (r: YearRow) =>
    r.account_id === null
      ? t("costs.total")
      : (names.get(r.account_id)?.display_name ?? String(r.account_id));
  const kindOf = (r: YearRow) => {
    const kind = r.account_id === null ? undefined : names.get(r.account_id)?.account_kind;
    return kind ? t(`analytics.kinds.${kind}`) : "";
  };
  const lines = total ? [...rows, total] : rows;
  const header = { textAlign: "start", fontWeight: 500, padding: "8px 12px" } as const;
  return (
    <Card fb="costs-table" padding="20px 8px 12px" aria-labelledby="costs-table">
      <Group justify="space-between" px={20} gap={12}>
        <CardTitle id="costs-table">{t("costs.tableTitle")}</CardTitle>
        {year !== null && (
          <div dir="ltr">
            <Segmented
              label={t("costs.year")}
              options={years.map((y) => ({ value: String(y), label: String(y) }))}
              value={String(year)}
              onChange={(y) => {
                setChosen(Number(y));
              }}
              background={token("soft")}
            />
          </div>
        )}
      </Group>
      {phone ? (
        <ul style={{ listStyle: "none", margin: 0, padding: "0 8px" }}>
          {lines.map((r) => (
            <li
              key={String(r.account_id)}
              style={{
                borderTop: `1px solid ${token("soft")}`,
                padding: "12px 8px",
                display: "flex",
                flexDirection: "column",
                gap: 4,
                background: r.account_id === null ? token("row-head") : "transparent",
              }}
            >
              <Group justify="space-between" wrap="nowrap">
                <b>
                  <Isolated>{nameOf(r)}</Isolated>
                </b>
                <b>
                  <Isolated>{headlineOf(r)}</Isolated>
                </b>
              </Group>
              <Text fz={12} c={token("muted")}>
                {types.map((k) => `${t(`costs.types.${k}`)} ${amount(r, k)}`).join(" · ")}
              </Text>
              {r.property_costs_by_item.length > 0 && (
                <Text fz={12} c={token("muted")}>
                  {t("costs.propertyItems", { items: itemsOf(r) })}
                </Text>
              )}
            </li>
          ))}
        </ul>
      ) : (
        <div style={{ overflowX: "auto" }}>
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 15, minWidth: 900 }}>
            <thead>
              <tr style={{ color: token("muted"), fontSize: 13 }}>
                <th scope="col" style={{ ...header, padding: "8px 20px" }}>
                  {t("costs.colAccount")}
                </th>
                {types.map((k) => (
                  <th key={k} scope="col" style={header}>
                    <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                      <span
                        style={{
                          width: 10,
                          height: 10,
                          borderRadius: 3,
                          background: TYPE_COLOR[k],
                        }}
                      />
                      {t(`costs.types.${k}`)}
                    </span>
                  </th>
                ))}
                <th scope="col" style={header}>
                  {t("costs.colTotal")}
                </th>
                <th scope="col" style={{ ...header, padding: "8px 20px" }}>
                  {partial ? t("costs.colPctYtd") : t("costs.colPct")}
                </th>
              </tr>
            </thead>
            <tbody>
              {lines.map((r) => (
                <tr
                  key={String(r.account_id)}
                  style={{
                    borderTop: `1px solid ${token("soft")}`,
                    background: r.account_id === null ? token("row-head") : "transparent",
                    fontWeight: r.account_id === null ? 600 : 400,
                  }}
                >
                  <th
                    scope="row"
                    style={{ textAlign: "start", fontWeight: "inherit", padding: "10px 20px" }}
                  >
                    <div style={{ display: "flex", flexDirection: "column" }}>
                      <Isolated>{nameOf(r)}</Isolated>
                      <span style={{ fontSize: 12, fontWeight: 400, color: token("muted") }}>
                        {kindOf(r)}
                      </span>
                    </div>
                  </th>
                  {types.map((k) => (
                    <td
                      key={k}
                      style={{ padding: "10px 12px" }}
                      title={
                        k === "fund_fees" && r.fund_fees === null
                          ? t("costs.fundFeesUnknown")
                          : undefined
                      }
                    >
                      <Isolated>{amount(r, k)}</Isolated>
                      {k === "property_costs" && r.property_costs_by_item.length > 0 && (
                        <div style={{ fontSize: 12, fontWeight: 400, color: token("muted") }}>
                          {itemsOf(r)}
                        </div>
                      )}
                    </td>
                  ))}
                  <td style={{ padding: "10px 12px", fontWeight: 600 }}>
                    <Isolated>{least(money(r.total), r.total_is_minimum, t)}</Isolated>
                  </td>
                  <td style={{ padding: "10px 20px", color: token("muted") }}>
                    <Isolated>
                      {least(pct(r.share), r.total_is_minimum && r.share !== null, t)}
                    </Isolated>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {total && (
        <div style={{ padding: "0 12px" }}>
          <WithoutNote ids={total.accounts_left_out} accounts={accounts} />
        </div>
      )}
    </Card>
  );
}

function CostsContent() {
  const { t } = useTranslation();
  const accounts = useAccounts();
  const [scopeChoice, setScopeChoice] = useState<ScopeChoice>("all");
  const [unit, setUnit] = useState<Unit>("ils");
  const scope: Scope = scopeChoice === "all" ? {} : { group: scopeChoice };
  const costs = useCosts("ILS", scope);

  const controls = (
    <Group gap={10} wrap="wrap" data-fb="filters">
      <Segmented
        label={t("costs.scope")}
        options={(["all", ...groupsIn(accounts.data, scopeChoice)] as const).map((s) => ({
          value: s,
          label: t(`returns.scopes.${s}`),
        }))}
        value={scopeChoice}
        onChange={setScopeChoice}
      />
      <GroupHelp />
      <Segmented
        label={t("costs.units")}
        options={[
          { value: "ils", label: t("costs.unitIls") },
          { value: "pct", label: t("costs.unitPct") },
        ]}
        value={unit}
        onChange={setUnit}
      />
    </Group>
  );

  let body;
  if (costs.isPending || accounts.isPending) {
    body = (
      <Card fb="loading">
        <CardSkeleton lines={5} />
      </Card>
    );
  } else if (costs.isError) {
    body = <ErrorState retry={() => void costs.refetch()} />;
  } else if (costs.data.rows.length === 0) {
    body = (
      <Card fb="empty">
        <EmptyState action={{ href: "#/data", label: t("analytics.toData") }}>
          {costs.data.problems.length > 0
            ? t("analytics.problems", { count: distinctNotes(costs.data.problems).length })
            : t("costs.empty")}
        </EmptyState>
        <ProblemList problems={costs.data.problems} />
      </Card>
    );
  } else {
    body = (
      <>
        <ValueNotice
          entries={costs.data.approximate}
          outdated={costs.data.outdated}
          accounts={accounts.data ?? []}
        />
        <Kpis costs={costs.data} unit={unit} accounts={accounts.data ?? []} />
        <CostChart costs={costs.data} unit={unit} accounts={accounts.data ?? []} />
        <CostTable costs={costs.data} unit={unit} accounts={accounts.data ?? []} />
        <Approximate entries={costs.data.approximate} />
        <EstimatedFoot estimates={costs.data.estimates} />
        <PropertyNotes properties={costs.data.properties} />
        <Problems problems={costs.data.problems} />
      </>
    );
  }
  return (
    <Stack gap={20}>
      {controls}
      {body}
    </Stack>
  );
}

export function CostsPage() {
  const { t } = useTranslation();
  const portfolioId = usePortfolio().current?.id ?? null;
  return (
    <Stack gap={20} data-fb="costs">
      <PageTitle>{t("nav.costs")}</PageTitle>
      <PortfolioGate>
        <CostsContent key={String(portfolioId)} />
      </PortfolioGate>
    </Stack>
  );
}
