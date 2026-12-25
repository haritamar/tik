import { Stack, Text, UnstyledButton } from "@mantine/core";
import { useId, useState } from "react";
import { useTranslation } from "react-i18next";

import type { components } from "../../api/schema";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatMoney, formatMonth } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { token } from "../../theme/theme";
import { isSome, type Property } from "./realEstateApi";

type Year = components["schemas"]["MortgageYearOut"];

const CELL = { padding: "6px 8px", textAlign: "start", verticalAlign: "top" } as const;
const HEAD = { ...CELL, fontWeight: 500 } as const;

/** What a property's mortgage cost, by year, the newest first; a year opens to its months. */
export function MortgageYears({ property, years }: { property: Property; years: Year[] }) {
  const { t } = useTranslation();
  if (years.length === 0) return null;
  return (
    <Stack gap={4} data-fb="mortgage-years">
      <Text component="h3" fz={16} fw={600} m={0}>
        {t("realEstate.mortgage.title")}
      </Text>
      <Text fz={13} c={token("muted")}>
        {t("realEstate.mortgage.explain")}
      </Text>
      <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
        {years.map((y) => (
          <li key={y.year} style={{ borderTop: `1px solid ${token("soft")}` }}>
            <MortgageYear property={property} year={y} />
          </li>
        ))}
      </ul>
    </Stack>
  );
}

function MortgageYear({ property, year: y }: { property: Property; year: Year }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const [open, setOpen] = useState(false);
  const id = useId();
  const money = (v: string) => formatMoney(v, property.currency, language);
  return (
    <>
      <UnstyledButton
        mih={44}
        w="100%"
        fz={14}
        aria-expanded={open}
        aria-controls={id}
        onClick={() => {
          setOpen((v) => !v);
        }}
      >
        <Text component="span" fz={14} fw={600} c={token("link")}>
          {y.year}
        </Text>{" "}
        {y.paid === null
          ? y.months.some((m) => m.interest !== null)
            ? t("realEstate.mortgage.noticesYear", { interest: money(y.interest) })
            : t("realEstate.mortgage.nothingYear")
          : t("realEstate.mortgage.paidYear", {
              paid: money(y.paid),
              interest: money(y.interest),
            })}
      </UnstyledButton>
      <Stack id={id} gap={6} pb={open ? 12 : 0}>
        {open && (
          <>
            <Text fz={13} c={token("muted")}>
              {y.statement
                ? t("realEstate.mortgage.parts", {
                    principal: money(y.principal ?? "0"),
                    interest: money(y.interest),
                    indexation: money(y.indexation ?? "0"),
                    fees: money(y.fees),
                  })
                : t("realEstate.mortgage.noStatement")}
            </Text>
            {y.prepared && (
              <Text fz={13} c={token("muted")}>
                {t("realEstate.mortgage.prepared")}
              </Text>
            )}
            <table
              aria-label={t("realEstate.mortgage.monthsOf", {
                name: property.name,
                year: y.year,
              })}
              style={{ width: "100%", borderCollapse: "collapse", fontSize: 14 }}
            >
              <thead>
                <tr style={{ color: token("muted"), fontSize: 13 }}>
                  {(["month", "paid", "interest"] as const).map((c) => (
                    <th key={c} scope="col" style={HEAD}>
                      {t(`realEstate.mortgage.${c}`)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {y.months.map((m) => (
                  <tr key={m.month} style={{ borderTop: `1px solid ${token("soft")}` }}>
                    <th scope="row" style={HEAD}>
                      <Isolated>{formatMonth(m.month)}</Isolated>
                    </th>
                    <td style={CELL}>
                      <Isolated>{m.paid === null ? "—" : money(m.paid)}</Isolated>
                    </td>
                    <td style={CELL}>
                      {m.interest === null ? (
                        <Text component="span" fz={13} c={token("muted")}>
                          {t("realEstate.mortgage.unknown")}
                        </Text>
                      ) : (
                        <Isolated>{money(m.interest)}</Isolated>
                      )}
                      {m.interest !== null && m.basis === "unknown" && (
                        <Text component="div" fz={12} c={token("muted")}>
                          {t("realEstate.mortgage.atLeast")}
                        </Text>
                      )}
                      {m.basis === "worked_out" && (
                        <Text component="div" fz={12} c={token("muted")}>
                          {t("realEstate.mortgage.workedOut")}
                        </Text>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {/* Notices that come to more than the year leave nothing to share; Data says so. */}
            {y.rest_months > 0 && isSome(y.rest) && !y.rest.startsWith("-") && (
              <Text fz={13}>
                {t("realEstate.mortgage.rest", { count: y.rest_months, amount: money(y.rest) })}
              </Text>
            )}
          </>
        )}
      </Stack>
    </>
  );
}
