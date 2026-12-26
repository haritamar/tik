import { Group, Stack, Text, UnstyledButton } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { type CSSProperties, type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { useLanguage } from "../../i18n/LanguageProvider";
import { formatMoney, formatPercent } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { PHONE_QUERY } from "../../shell/nav";
import { token } from "../../theme/theme";
import { InfoButton } from "../InfoButton";
import { periodName } from "./periodName";
import {
  isSome,
  owesOn,
  type Property,
  type PropertyFigures,
  type PropertyPeriod,
} from "./realEstateApi";

/** How many years a phone shows before the rest are asked for. */
const LATEST = 3;

type Column = "income" | "capital" | "total" | "totalIls" | "netRent" | "change" | "yield";

/** The columns a property has: a home its owner lives in has no rent, so only its value's. */
function columnsOf(property: Property): Column[] {
  if (property.occupancy === "lived_in") return ["capital", "change"];
  return [
    "income",
    "capital",
    "total",
    ...(property.currency === "ILS" ? [] : (["totalIls"] as const)),
    "netRent",
    "change",
    "yield",
  ];
}

function tone(value: string | number | null): CSSProperties {
  const below =
    typeof value === "string" ? value.startsWith("-") && isSome(value) : (value ?? 0) < 0;
  return below ? { color: token("loss") } : {};
}

/**
 * A property's return by year, the newest first: rent apart from the change in value, whose
 * figures are estimates. The last row is since its start: amounts and the XIRR, never a sum of
 * the years' percentages.
 */
export function YearsTable({
  property,
  figures,
  since,
  xirr,
}: {
  property: Property;
  figures: PropertyFigures;
  /** The property's first day, in words. */
  since: string;
  /** Its XIRR in words; null when there is none. */
  xirr: string | null;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const [all, setAll] = useState(false);
  const columns = columnsOf(property);
  const years = [...figures.periods].reverse();
  const shown = phone && !all ? years.slice(0, LATEST) : years;
  const hidden = years.length - LATEST;
  const money = (v: string, signed = false) =>
    formatMoney(v, property.currency, language, { signed });
  const pct = (v: number | null) =>
    v === null ? "—" : formatPercent(v, language, { signed: true });

  /** The income tax under a net rent, which is before it; nothing where none is recorded. */
  const taxNote = (tax: string | null) =>
    tax !== null && (
      <Text component="div" fz={12} fw={400} c={token("muted")}>
        {tax.startsWith("-") && isSome(tax)
          ? t("realEstate.years.taxRefund", { amount: money(tax.slice(1)) })
          : t("realEstate.years.tax", { amount: money(tax) })}
      </Text>
    );

  const cell = (p: PropertyPeriod, c: Column): ReactNode => {
    const rates = { income: p.income, capital: p.capital, total: p.total, totalIls: p.total_ils };
    if (c === "yield")
      return (
        <Isolated>
          {p.yield_on_cost === null ? "—" : formatPercent(p.yield_on_cost, language)}
        </Isolated>
      );
    if (c === "netRent")
      return p.net_rent === null ? (
        "—"
      ) : (
        <>
          <span style={tone(p.net_rent)}>
            <Isolated>{money(p.net_rent)}</Isolated>
          </span>
          {taxNote(p.income_tax)}
        </>
      );
    if (c === "change")
      return (
        <>
          <span style={tone(p.change)}>
            <Isolated>{money(p.change, true)}</Isolated>
          </span>
          {isSome(p.put_in) && (
            <Text component="div" fz={12} c={token("muted")}>
              {t("realEstate.years.putIn", { amount: money(p.put_in) })}
            </Text>
          )}
        </>
      );
    return (
      <span style={{ ...tone(rates[c]), fontWeight: c === "total" ? 600 : undefined }}>
        <Isolated>{pct(rates[c])}</Isolated>
      </span>
    );
  };
  const sinceCell = (c: Column): ReactNode => {
    if (c === "total" && xirr !== null)
      return <Isolated>{t("realEstate.years.xirr", { rate: xirr })}</Isolated>;
    if (c === "netRent" && figures.net_rent !== null)
      return (
        <>
          <span style={tone(figures.net_rent)}>
            <Isolated>{money(figures.net_rent)}</Isolated>
          </span>
          {taxNote(figures.income_tax)}
        </>
      );
    if (c === "change")
      return (
        <>
          <span style={tone(figures.change)}>
            <Isolated>{money(figures.change, true)}</Isolated>
          </span>
          {isSome(figures.put_in) && (
            <Text component="div" fz={12} c={token("muted")}>
              {t("realEstate.years.putIn", { amount: money(figures.put_in) })}
            </Text>
          )}
        </>
      );
    return null;
  };
  const label = (c: Column) => (
    <>
      {t(`realEstate.years.${c}`)}
      {c === "capital" && (
        <Text component="span" fz={12} c={token("muted")}>
          {" "}
          ({t("realEstate.years.estimated")})
        </Text>
      )}
    </>
  );
  const sinceName = t("realEstate.years.since", { date: since });
  const rented = property.occupancy === "rented";
  const explained = [
    ...(rented ? (["income"] as const) : []),
    "capital" as const,
    ...(rented ? (["total"] as const) : []),
    "change" as const,
    ...(rented ? (["yield"] as const) : []),
    "part" as const,
    ...(columns.includes("totalIls") ? (["abroad"] as const) : []),
  ];
  const padded = { padding: "10px 12px", textAlign: "start", verticalAlign: "top" } as const;
  return (
    <Stack gap={8} data-fb="property-years">
      <Group justify="space-between" align="flex-start" gap={8}>
        <Stack gap={2} style={{ flex: "1 1 260px" }}>
          <Text component="h3" fz={16} fw={600} m={0}>
            {t("realEstate.years.title")}
          </Text>
          <Text fz={13} c={token("muted")}>
            {t("realEstate.years.asIf")}
            {rented && figures.last_rent === null && ` ${t("realEstate.years.noRent")}`}
            {xirr !== null && owesOn(property) && ` ${t("realEstate.years.xirrMortgage")}`}
            {figures.income_tax !== null &&
              ` ${t(xirr === null ? "realEstate.years.beforeTax" : "realEstate.years.xirrTax")}`}
          </Text>
        </Stack>
      </Group>
      {phone ? (
        <>
          <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
            {[...shown, null].map((p) => (
              <li
                key={p?.start ?? "since"}
                style={{
                  borderTop: `1px solid ${token("line")}`,
                  padding: "12px 0",
                }}
              >
                <Text fz={15} fw={600} mb={6}>
                  {p === null ? sinceName : periodName(p, t)}
                </Text>
                <dl
                  style={{
                    margin: 0,
                    display: "grid",
                    gridTemplateColumns: "minmax(0, 1fr) auto",
                    gap: "6px 12px",
                    fontSize: 14,
                  }}
                >
                  {columns.map((c) => {
                    const content = p === null ? sinceCell(c) : cell(p, c);
                    if (content === null) return null;
                    return (
                      <div key={c} style={{ display: "contents" }}>
                        <dt style={{ color: token("muted") }}>{label(c)}</dt>
                        <dd style={{ margin: 0, textAlign: "end" }}>{content}</dd>
                      </div>
                    );
                  })}
                </dl>
              </li>
            ))}
          </ul>
          {hidden > 0 && (
            <UnstyledButton
              mih={44}
              fz={14}
              fw={600}
              c={token("link")}
              aria-expanded={all}
              onClick={() => {
                setAll((v) => !v);
              }}
              style={{ alignSelf: "flex-start" }}
            >
              {all
                ? t("realEstate.years.showFewer")
                : t("realEstate.years.showAll", { count: hidden })}
            </UnstyledButton>
          )}
        </>
      ) : (
        <div style={{ overflowX: "auto" }}>
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 14 }}>
            <thead>
              <tr style={{ color: token("muted"), fontSize: 13 }}>
                <th scope="col" style={{ ...padded, fontWeight: 500 }}>
                  {t("realEstate.years.year")}
                </th>
                {columns.map((c) => (
                  <th key={c} scope="col" style={{ ...padded, fontWeight: 500 }}>
                    {label(c)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {shown.map((p) => (
                <tr key={p.start} style={{ borderTop: `1px solid ${token("soft")}` }}>
                  <th scope="row" style={{ ...padded, fontWeight: 500 }}>
                    {periodName(p, t)}
                  </th>
                  {columns.map((c) => (
                    <td key={c} style={padded}>
                      {cell(p, c)}
                    </td>
                  ))}
                </tr>
              ))}
              <tr
                style={{
                  borderTop: `1px solid ${token("line")}`,
                  background: token("row-head"),
                  fontWeight: 600,
                }}
              >
                <th scope="row" style={{ ...padded, fontWeight: 600 }}>
                  {sinceName}
                </th>
                {columns.map((c) => (
                  <td key={c} style={padded}>
                    {sinceCell(c)}
                  </td>
                ))}
              </tr>
            </tbody>
          </table>
        </div>
      )}
      <Group gap={0} align="flex-start">
        <InfoButton label={t("realEstate.years.help")}>
          <Stack gap={6}>
            {explained.map((k) => (
              <Text key={k} fz={13}>
                {t(`realEstate.years.explain.${k}`)}
              </Text>
            ))}
          </Stack>
        </InfoButton>
      </Group>
    </Stack>
  );
}
