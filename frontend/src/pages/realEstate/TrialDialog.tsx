import { Box, Group, Modal, Radio, Stack, Text, TextInput } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { Legend } from "../../charts/ChartTooltip";
import { TimeChart } from "../../charts/TimeChart";
import { directionOf } from "../../i18n";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatMonth, formatPercent } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { PHONE_QUERY } from "../../shell/nav";
import { token } from "../../theme/theme";
import { ActionButton, Note } from "../dataPage/ui";
import { ChangeError } from "./PropertyForm";
import {
  amountOf,
  isSome,
  type Property,
  type PropertyTrial,
  startOf,
  useTryValue,
} from "./realEstateApi";

/** A percentage as typed ("7.5%") as the API takes it; null when it isn't above 0 and below 100. */
export function percentOf(text: string): string | null {
  const plain = text.replace(/[\s%]/g, "");
  return /^\d{1,2}(\.\d{1,2})?$/.test(plain) && /[1-9]/.test(plain) ? plain : null;
}

/** The property's figures as they are, in the trial, and the difference. */
function Figures({ property, found }: { property: Property; found: PropertyTrial }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const start = startOf(property);
  const since = start ? (start.month_only ? formatMonth(start.date) : formatDate(start.date)) : "";
  const livedIn = property.occupancy === "lived_in";
  const { now, trial, difference } = found;
  const money = (v: string | null, currency: string, signed = false) =>
    v === null ? "—" : formatMoney(v, currency, language, { signed });
  const amounts = (key: "value" | "equity" | "net_worth", currency: string) => [
    money(now[key], currency),
    money(trial[key], currency),
    money(difference[key], currency, true),
  ];
  const rate = (v: number | null | undefined) =>
    v == null ? "—" : formatPercent(v, language, { signed: true });
  const rows: { key: string; label: string; cells: string[] }[] = [
    {
      key: "value",
      label: t("realEstate.trial.value"),
      cells: amounts("value", property.currency),
    },
    {
      key: "equity",
      label: t("realEstate.equity"),
      cells: amounts("equity", property.currency),
    },
    ...(livedIn
      ? []
      : [
          {
            key: "xirr",
            label: t(
              property.estimate?.before_mortgage ? "realEstate.xirrMortgage" : "realEstate.xirr",
              { date: since },
            ),
            cells: [
              rate(now.xirr?.rate),
              rate(trial.xirr?.rate),
              // Between two rates: points, not a percentage of the first.
              difference.xirr === null
                ? "—"
                : t("realEstate.trial.points", {
                    points: rate(difference.xirr).replace("%", ""),
                  }),
            ],
          },
        ]),
    { key: "netWorth", label: t("home.netWorth"), cells: amounts("net_worth", "ILS") },
  ];
  const columns = [
    t("realEstate.trial.now"),
    t("realEstate.trial.trial"),
    t("realEstate.trial.difference"),
  ];
  const cell = { padding: phone ? "4px 6px" : "10px 12px", textAlign: "start" } as const;
  const line = `1px solid ${token("line")}`;
  return (
    <>
      <table
        style={{ width: "100%", borderCollapse: "collapse", fontSize: phone ? 13 : 14 }}
        data-fb="trial-figures"
      >
        <thead>
          <tr style={{ color: token("muted"), fontSize: 13 }}>
            {!phone && <td />}
            {columns.map((c) => (
              <th key={c} scope="col" style={{ ...cell, fontWeight: 500 }}>
                {c}
              </th>
            ))}
          </tr>
        </thead>
        {rows.map(({ key, label, cells }) => {
          const values = cells.map((v, i) => (
            <td key={columns[i]} style={{ ...cell, fontWeight: i === 1 ? 600 : 400 }}>
              <Isolated>{v}</Isolated>
            </td>
          ));
          // On a phone the figure's name has a line of its own, over its three values.
          return (
            <tbody key={key} style={{ borderTop: line }}>
              <tr>
                <th
                  scope={phone ? "rowgroup" : "row"}
                  colSpan={phone ? columns.length : 1}
                  style={{ ...cell, fontWeight: 500, color: token(phone ? "muted" : "text") }}
                >
                  {label}
                </th>
                {!phone && values}
              </tr>
              {phone && <tr>{values}</tr>}
            </tbody>
          );
        })}
      </table>
      {livedIn ? (
        <Said>{t("realEstate.trial.livedIn")}</Said>
      ) : (
        (now.xirr?.rate == null || trial.xirr?.rate == null) && (
          <Said>{t("realEstate.trial.noXirr")}</Said>
        )
      )}
      {/* While what it owes isn't known it isn't in net worth either; else only a rate is missing. */}
      {trial.equity === null ? (
        <Said>{t("realEstate.trial.noEquity")}</Said>
      ) : (
        trial.net_worth === null && <Said>{t("realEstate.trial.noNetWorth")}</Said>
      )}
    </>
  );
}

function Said({ children }: { children: ReactNode }) {
  return (
    <Text fz={13} c={token("muted")}>
      {children}
    </Text>
  );
}

function Chart({ property, found }: { property: Property; found: PropertyTrial }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const money = (v: string) => formatMoney(v, property.currency, language);
  const series = [
    {
      key: "now",
      label: t("realEstate.trial.now"),
      color: token("chart-contrib"),
      kind: "dashed" as const,
    },
    {
      key: "trial",
      label: t("realEstate.trial.trial"),
      color: token("accent"),
      kind: "line" as const,
    },
  ];
  return (
    <Stack gap={20} data-fb="trial-chart">
      <Text component="h3" fz={16} fw={600} m={0}>
        {t("realEstate.trial.chart")}
      </Text>
      <TimeChart
        series={series}
        points={found.points.map((p) => ({
          key: p.day,
          title: formatDate(p.day),
          tick: formatMonth(p.day),
          values: { now: Number(p.now), trial: Number(p.trial) },
          display: { now: money(p.now), trial: money(p.trial) },
        }))}
        height={180}
        label={t("realEstate.trial.chartLabel")}
        dir={directionOf(language)}
        formatAxis={(v) => formatMoney(String(v), property.currency, language, { compact: true })}
      />
      <Legend items={series} />
    </Stack>
  );
}

/** Tries another value for a property: what it would make of its figures. Nothing is saved.
 * `today`: the last day the figures count, which a value can be tried for. */
export function TrialDialog({
  property,
  today,
  onClose,
}: {
  property: Property;
  today: string;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const ask = useTryValue(property.account_id);
  const start = startOf(property);
  const bought = start?.kind === "purchase";
  const first = start?.date ?? "";
  const [by, setBy] = useState<"value" | "below">("value");
  const [day, setDay] = useState(today);
  const [amount, setAmount] = useState("");
  const [percent, setPercent] = useState("");
  const [tried, setTried] = useState(false);
  const badDay = day === "" || day < first || day > today;
  const given = amountOf(amount);
  const below = percentOf(percent);
  const found = ask.data;
  const money = (v: string) => formatMoney(v, property.currency, language);
  const gain = found?.gain_on_day ?? null;
  // A value entered for a later day wins from there on, so today's stays as it is.
  const later = found && property.values.filter((v) => v.date > found.day).at(-1);

  /** What was worked out is of other input now. */
  function changed() {
    setTried(false);
    ask.reset();
  }

  return (
    <Modal
      opened
      onClose={onClose}
      title={t("realEstate.trial.title", { name: property.name })}
      closeButtonProps={{ "aria-label": t("realEstate.values.close") }}
      size="lg"
      centered
    >
      <Stack gap={16}>
        <Note tone="soft">{t("realEstate.trial.note")}</Note>
        <form
          noValidate
          onSubmit={(e) => {
            e.preventDefault();
            setTried(true);
            if (by === "below") {
              if (below !== null) ask.mutate({ below_market: below });
            } else if (!badDay && given !== null) ask.mutate({ day, amount: given });
          }}
        >
          <Stack gap={12}>
            {bought && (
              <Radio.Group
                label={t("realEstate.trial.by")}
                value={by}
                onChange={(v) => {
                  setBy(v === "below" ? "below" : "value");
                  changed();
                }}
              >
                <Stack gap={8} mt={8}>
                  <Radio value="value" label={t("realEstate.trial.byValue")} />
                  <Radio value="below" label={t("realEstate.trial.byBelow")} />
                </Stack>
              </Radio.Group>
            )}
            <Group gap={12} align="flex-start">
              {by === "value" ? (
                <>
                  <TextInput
                    type="date"
                    label={t("realEstate.values.date")}
                    value={day}
                    min={first}
                    max={today}
                    required
                    onChange={(e) => {
                      setDay(e.currentTarget.value);
                      changed();
                    }}
                    error={
                      tried && badDay
                        ? t("realEstate.trial.badDay", {
                            first: formatDate(first),
                            last: formatDate(today),
                          })
                        : undefined
                    }
                    style={{ flex: "1 1 160px" }}
                  />
                  <TextInput
                    label={t("realEstate.values.amount", {
                      currency: property.currency === "ILS" ? "₪" : "$",
                    })}
                    value={amount}
                    inputMode="decimal"
                    dir="ltr"
                    required
                    data-autofocus
                    onChange={(e) => {
                      setAmount(e.currentTarget.value);
                      changed();
                    }}
                    error={
                      tried && given === null ? t("realEstate.form.required.amount") : undefined
                    }
                    style={{ flex: "1 1 160px" }}
                  />
                </>
              ) : (
                <TextInput
                  label={t("realEstate.trial.below")}
                  value={percent}
                  inputMode="decimal"
                  dir="ltr"
                  required
                  onChange={(e) => {
                    setPercent(e.currentTarget.value);
                    changed();
                  }}
                  error={
                    tried && below === null ? t("realEstate.form.errors.bad_percentage") : undefined
                  }
                  style={{ flex: "1 1 160px" }}
                />
              )}
            </Group>
            <ChangeError error={ask.error} fallback={t("realEstate.trial.failed")} />
            <Box>
              <ActionButton primary type="submit" loading={ask.isPending}>
                {t("realEstate.trial.show")}
              </ActionButton>
            </Box>
          </Stack>
        </form>
        {found && (
          <Stack gap={16} role="status" data-fb="trial-result">
            <Text fz={14} fw={600}>
              {t("realEstate.trial.tried", {
                amount: money(found.amount),
                date: formatDate(found.day),
              })}
            </Text>
            <Figures property={property} found={found} />
            {later && (
              <Text fz={14}>
                {t("realEstate.trial.later", {
                  date: later.month_only ? formatMonth(later.date) : formatDate(later.date),
                })}
              </Text>
            )}
            {gain !== null && isSome(gain) && (
              <Text fz={14} data-fb="trial-gain">
                {t(gain.startsWith("-") ? "realEstate.trial.loss" : "realEstate.trial.gain", {
                  amount: money(gain.replace(/^-/, "")),
                })}
              </Text>
            )}
            <Chart property={property} found={found} />
          </Stack>
        )}
      </Stack>
    </Modal>
  );
}
