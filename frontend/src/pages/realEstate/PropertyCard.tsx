import { Anchor, Box, Group, Stack, Text, UnstyledButton } from "@mantine/core";
import { type ReactNode, useId, useState } from "react";
import { useTranslation } from "react-i18next";

import { todayIso, yearsBefore } from "../../analytics/dates";
import { mortgageParts } from "../../analytics/mortgageParts";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatMonth, formatPercent } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { token } from "../../theme/theme";
import { Card, CardTitle } from "../common";
import { ActionButton } from "../dataPage/ui";
import { Location } from "./Location";
import { MortgageYears } from "./MortgageYears";
import { isSome, type Property, type PropertyFigures, startOf } from "./realEstateApi";
import { YearsTable } from "./YearsTable";

function Stat({ label, value, children }: { label: string; value: string; children: ReactNode }) {
  return (
    <Stack gap={2} style={{ flex: "1 1 260px", minWidth: 0 }}>
      <Text fz={14} c={token("muted")}>
        {label}
      </Text>
      <Text fz={26} fw={700}>
        <Isolated>{value}</Isolated>
      </Text>
      {children}
    </Stack>
  );
}

function Line({ children, fb }: { children: ReactNode; fb?: string }) {
  return (
    <Text fz={13} c={token("muted")} {...(fb ? { "data-fb": fb } : {})}>
      {children}
    </Text>
  );
}

type MissingKey = "purchase" | "costs" | "city" | "area" | "value" | "rent" | "mortgage";

/** What would make the property's figures better, the most telling first. None of it blocks. */
export function missingOf(
  property: Property,
  figures: PropertyFigures | undefined,
  today: string,
): MissingKey[] {
  const bought = property.values.some((v) => v.kind === "purchase");
  const checked = property.estimate?.checked_day;
  const rented = property.occupancy === "rented";
  return [
    ...(bought ? [] : (["purchase"] as const)),
    ...(bought && figures && !isSome(figures.purchase_costs) ? (["costs"] as const) : []),
    ...(property.index_series === null
      ? [property.country === "IL" ? ("city" as const) : ("area" as const)]
      : []),
    ...(checked !== undefined && checked < yearsBefore(today, 1) ? (["value"] as const) : []),
    ...(rented && figures?.last_rent === null ? (["rent"] as const) : []),
    ...(property.has_mortgage === null ? (["mortgage"] as const) : []),
  ];
}

/** One property: its value and where it is from, its XIRR, and its return by year. `short`: only
 * the name and the two figures until its details are asked for (a phone's other properties). */
export function PropertyCard({
  property,
  figures,
  canManage,
  short,
  onEdit,
  onValue,
}: {
  property: Property;
  figures: PropertyFigures | undefined;
  canManage: boolean;
  short: boolean;
  onEdit: () => void;
  onValue: () => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const titleId = useId();
  const [asked, setAsked] = useState(false);
  const open = !short || asked;
  const { estimate, currency, name } = property;
  const money = (v: string) => formatMoney(v, currency, language);
  const pct = (v: number) => formatPercent(v, language, { signed: true });
  const start = startOf(property);
  const since = start ? (start.month_only ? formatMonth(start.date) : formatDate(start.date)) : "";
  const address = [property.street, property.city].filter(Boolean).join(", ");
  const livedIn = property.occupancy === "lived_in";
  const abroad = currency !== "ILS";
  const xirr = figures?.xirr?.rate ?? null;
  const missing = canManage ? missingOf(property, figures, todayIso()) : [];
  const held = figures && isSome(figures.held) ? figures.held : null;
  return (
    <Card fb="property-card" aria-labelledby={titleId}>
      <Group justify="space-between" align="flex-start" gap={12}>
        <Stack gap={2} style={{ minWidth: 0, flex: "1 1 240px" }}>
          <CardTitle id={titleId}>
            <Isolated>{name}</Isolated>
          </CardTitle>
          <Text fz={14} c={token("muted")}>
            {address && (
              <>
                <bdi dir="auto">{address}</bdi> ·{" "}
              </>
            )}
            {t(`realEstate.use.${property.occupancy}`)}
          </Text>
        </Stack>
        {canManage && open && (
          <Group gap={8}>
            <ActionButton onClick={onValue} aria-label={t("realEstate.actions.valueOf", { name })}>
              {t("realEstate.actions.value")}
            </ActionButton>
            <ActionButton onClick={onEdit} aria-label={t("realEstate.actions.editOf", { name })}>
              {t("realEstate.actions.edit")}
            </ActionButton>
          </Group>
        )}
      </Group>
      <Group gap={24} align="flex-start">
        {estimate && (
          <Stat label={t("realEstate.estimated")} value={money(estimate.value)}>
            {open && (
              <>
                <Line>
                  {t("property.range", { low: money(estimate.low), high: money(estimate.high) })}
                </Line>
                <Line fb="property-basis">
                  {t(`property.basis.${estimate.basis}`, {
                    month: estimate.index_day ? formatMonth(estimate.index_day) : "",
                  })}{" "}
                  {t("property.checked", {
                    kind: t(`property.kinds.${estimate.checked_kind}`),
                    day: estimate.checked_month_only
                      ? formatMonth(estimate.checked_day)
                      : formatDate(estimate.checked_day),
                  })}
                </Line>
                {mortgageParts(estimate, true, money, t).map((said) => (
                  <Line key={said} fb="property-mortgage">
                    {said}
                  </Line>
                ))}
                {abroad && figures?.value_ils && (
                  <Line>
                    {t("realEstate.inShekels", {
                      value: formatMoney(figures.value_ils, "ILS", language),
                    })}
                  </Line>
                )}
                {held && (
                  <Line>
                    {held.startsWith("-")
                      ? t("realEstate.owed", { amount: money(held.slice(1)) })
                      : t("realEstate.held", { amount: money(held) })}
                  </Line>
                )}
              </>
            )}
          </Stat>
        )}
        {figures && !livedIn && (
          <Stat
            label={t(estimate?.before_mortgage ? "realEstate.xirrMortgage" : "realEstate.xirr", {
              date: since,
            })}
            value={xirr === null ? "—" : pct(xirr)}
          >
            {open && (
              <>
                <Line>
                  {t(
                    xirr === null
                      ? "realEstate.xirrNone"
                      : figures.xirr?.annualized
                        ? "realEstate.xirrNote"
                        : "realEstate.xirrNotAnnual",
                  )}
                </Line>
                {abroad && (
                  <Line>
                    {figures.xirr_ils?.rate == null
                      ? t("realEstate.xirrIlsNone")
                      : t("realEstate.xirrIls", { rate: pct(figures.xirr_ils.rate) })}
                  </Line>
                )}
              </>
            )}
          </Stat>
        )}
        {open && <Location property={property} canManage={canManage} onEdit={onEdit} />}
      </Group>
      {open && livedIn && <Line>{t("realEstate.livedIn")}</Line>}
      {open && figures && (
        <YearsTable
          property={property}
          figures={figures}
          since={since}
          xirr={xirr === null ? null : pct(xirr)}
        />
      )}
      {open && property.mortgage && (
        <MortgageYears property={property} years={property.mortgage.years} />
      )}
      {open && figures?.last_rent && !livedIn && (
        <Line>
          {t("realEstate.rentTo", { date: formatDate(figures.last_rent) })}{" "}
          {canManage && (
            <Anchor href="#/data" c={token("link")} fz={13} fw={600}>
              {t("realEstate.toData")}
            </Anchor>
          )}
        </Line>
      )}
      {open && missing.length > 0 && (
        <Box
          data-fb="property-missing"
          style={{ background: token("soft"), borderRadius: 12, padding: "12px 14px" }}
        >
          <Text component="h3" fz={14} fw={600} m={0}>
            {t("realEstate.missing.title")}
          </Text>
          <ul style={{ margin: 0, paddingInlineStart: 18 }}>
            {missing.map((k) => (
              <li key={k} style={{ fontSize: 14 }}>
                {k === "rent" ? (
                  <Anchor href="#/data" c={token("link")} fz={14} style={LINK}>
                    {t("realEstate.missing.rent")}
                  </Anchor>
                ) : (
                  <UnstyledButton
                    c={token("link")}
                    fz={14}
                    style={LINK}
                    onClick={k === "value" ? onValue : onEdit}
                  >
                    {t(`realEstate.missing.${k}`)}
                  </UnstyledButton>
                )}
              </li>
            ))}
          </ul>
        </Box>
      )}
      {short && (
        <UnstyledButton
          mih={44}
          fz={14}
          fw={600}
          c={token("link")}
          aria-expanded={open}
          aria-label={t(open ? "realEstate.lessOf" : "realEstate.moreOf", { name })}
          onClick={() => {
            setAsked((v) => !v);
          }}
          style={{ alignSelf: "flex-start" }}
        >
          {t(open ? "realEstate.less" : "realEstate.more")}
        </UnstyledButton>
      )}
    </Card>
  );
}

const LINK = { minHeight: 32, display: "inline-flex", alignItems: "center" } as const;
