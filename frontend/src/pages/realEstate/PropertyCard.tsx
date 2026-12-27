import { Anchor, Box, Group, Stack, Text, UnstyledButton } from "@mantine/core";
import { type ReactNode, useId, useState } from "react";
import { useTranslation } from "react-i18next";

import { todayIso, yearsBefore } from "../../analytics/dates";
import { mortgageParts } from "../../analytics/mortgageParts";
import { useLanguage } from "../../i18n/LanguageProvider";
import { subtractDecimals } from "../../lib/decimal";
import { formatDate, formatMoney, formatMonth, formatPercent } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { token } from "../../theme/theme";
import { Card, CardTitle } from "../common";
import { ActionButton, Note } from "../dataPage/ui";
import { CashOnCash } from "./CashOnCash";
import { Location } from "./Location";
import { MortgageYears } from "./MortgageYears";
import { NadlanLink } from "./NadlanLink";
import {
  isSome,
  mortgageOwed,
  owesOn,
  type Property,
  type PropertyFigures,
  startOf,
} from "./realEstateApi";
import { YearsTable } from "./YearsTable";

/** A figure with its lines. `width`: what it takes before the row wraps. `small`: on a phone's
 * short card, where two fit in a row. */
function Stat({
  label,
  value,
  width,
  small,
  fb,
  children,
}: {
  label: string;
  value: string;
  width: number;
  small: boolean;
  fb?: string;
  children: ReactNode;
}) {
  return (
    <Stack
      gap={2}
      style={{ flex: `1 1 ${String(small ? 130 : width)}px`, minWidth: 0 }}
      {...(fb ? { "data-fb": fb } : {})}
    >
      <Text fz={14} c={token("muted")}>
        {label}
      </Text>
      <Text fz={small ? 20 : 26} fw={700}>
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

type MissingKey =
  | "purchase"
  | "costs"
  | "city"
  | "area"
  | "value"
  | "sales"
  | "rent"
  | "mortgage"
  | "statement"
  | "statements";

/** The years whose mortgage statement isn't in: between two that are, and since the last one
 * while something is owed, up to the last year that has ended. */
export function missingStatements({ estimate }: Property, today: string): number[] {
  if (!estimate?.mortgage_as_of) return [];
  const last = Number(estimate.mortgage_as_of.slice(0, 4));
  const owes = estimate.owed === null || isSome(estimate.owed);
  const since = owes ? Math.max(0, Number(today.slice(0, 4)) - 1 - last) : 0;
  return [
    ...estimate.mortgage_missing_years,
    ...Array.from({ length: since }, (_, n) => last + 1 + n),
  ];
}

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
    ...(bought && figures && figures.purchase_costs !== null && !isSome(figures.purchase_costs)
      ? (["costs"] as const)
      : []),
    ...(property.index_series === null
      ? [property.country === "IL" ? ("city" as const) : ("area" as const)]
      : []),
    ...(checked !== undefined && checked < yearsBefore(today, 1)
      ? [property.nadlan_url === null ? ("value" as const) : ("sales" as const)]
      : []),
    ...(rented && figures?.last_rent === null ? (["rent"] as const) : []),
    ...(property.has_mortgage === null && !property.estimate?.mortgage_as_of
      ? (["mortgage"] as const)
      : []),
    ...(property.estimate?.before_mortgage ? (["statement"] as const) : []),
    ...(missingStatements(property, today).length > 0 ? (["statements"] as const) : []),
  ];
}

/** One property: its value and where it is from, what is owed on it, its XIRR, and its return by
 * year. `short`: only the name and the figures until its details are asked for (a phone's other properties). */
export function PropertyCard({
  property,
  figures,
  canManage,
  short,
  onEdit,
  onValue,
  onSales,
  onTry,
}: {
  property: Property;
  figures: PropertyFigures | undefined;
  canManage: boolean;
  short: boolean;
  onEdit: () => void;
  onValue: () => void;
  onSales: () => void;
  onTry: () => void;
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
  const owes = owesOn(property);
  const width = owes ? 170 : 260; // four figures and the map still fit in a desktop's row
  const abroad = currency !== "ILS";
  const xirr = figures?.xirr?.rate ?? null;
  const missing = canManage ? missingOf(property, figures, todayIso()) : [];
  const years = missingStatements(property, todayIso());
  const mortgageLeft = estimate ? mortgageOwed(estimate) : null;
  const toSeller = estimate && isSome(estimate.owed_to_seller) ? estimate.owed_to_seller : null;
  const loanGap =
    estimate?.loan_gap != null && isSome(estimate.loan_gap) ? estimate.loan_gap : null;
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
        {open && (canManage || figures) && (
          <Group gap={8}>
            {canManage && (
              <>
                <ActionButton
                  onClick={onValue}
                  aria-label={t("realEstate.actions.valueOf", { name })}
                >
                  {t("realEstate.actions.value")}
                </ActionButton>
                <ActionButton
                  onClick={onEdit}
                  aria-label={t("realEstate.actions.editOf", { name })}
                >
                  {t("realEstate.actions.edit")}
                </ActionButton>
              </>
            )}
            {figures && ( // saves nothing, so a viewer may too
              <ActionButton onClick={onTry} aria-label={t("realEstate.actions.tryOf", { name })}>
                {t("realEstate.actions.try")}
              </ActionButton>
            )}
          </Group>
        )}
      </Group>
      <Group gap={24} align="flex-start">
        {estimate && (
          <Stat
            label={t("realEstate.estimated")}
            value={money(estimate.value)}
            width={width}
            small={!open}
          >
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
                {property.nadlan_url && (
                  <Line>
                    <NadlanLink url={property.nadlan_url} />
                  </Line>
                )}
                {mortgageParts(estimate, true, money, t, !owes).map((said) => (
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
        {owes && mortgageLeft !== null && estimate?.equity && estimate.mortgage_as_of && (
          <>
            <Stat
              label={t("realEstate.mortgageLeft")}
              value={money(mortgageLeft)}
              width={width}
              small={!open}
              fb="property-owed"
            >
              {open && (
                <Line>
                  {t("realEstate.mortgageLeftNote", { date: formatDate(estimate.mortgage_as_of) })}
                </Line>
              )}
            </Stat>
            <Stat
              label={t("realEstate.equity")}
              value={money(estimate.equity)}
              width={width}
              small={!open}
              fb="property-equity"
            >
              {open && <Line>{t("realEstate.equityNote")}</Line>}
            </Stat>
          </>
        )}
        {figures && !livedIn && (
          <Stat
            width={width}
            small={!open}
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
      {open && toSeller !== null && (
        <Line fb="property-seller">{t("realEstate.toSeller", { amount: money(toSeller) })}</Line>
      )}
      {open && loanGap !== null && (
        <Note tone="warn" role="status">
          {t(loanGap.startsWith("-") ? "realEstate.loanGapLess" : "realEstate.loanGapMore", {
            statement: money(estimate?.loan_lent ?? "0"),
            paid: money(subtractDecimals(estimate?.loan_lent ?? "0", loanGap) ?? "0"),
            gap: money(loanGap.replace(/^-/, "")),
          })}
        </Note>
      )}
      {open && livedIn && <Line>{t("realEstate.livedIn")}</Line>}
      {open && figures && (
        <YearsTable
          property={property}
          figures={figures}
          since={since}
          xirr={xirr === null ? null : pct(xirr)}
        />
      )}
      {open && figures?.cash_on_cash && (
        <CashOnCash
          property={property}
          cash={figures.cash_on_cash}
          taxed={figures.periods.some(
            (p) => p.end === figures.cash_on_cash?.end && p.income_tax !== null,
          )}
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
                {k === "rent" || k === "statement" || k === "statements" ? (
                  <Anchor href="#/data" c={token("link")} fz={14} style={LINK}>
                    {k === "statements"
                      ? t("realEstate.missing.statements", {
                          count: years.length,
                          years: years.join(", "),
                        })
                      : t(`realEstate.missing.${k}`)}
                  </Anchor>
                ) : (
                  <UnstyledButton
                    c={token("link")}
                    fz={14}
                    style={LINK}
                    onClick={k === "value" ? onValue : k === "sales" ? onSales : onEdit}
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
