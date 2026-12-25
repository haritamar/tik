import { Box, Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { useLanguage } from "../../i18n/LanguageProvider";
import { formatMoney, formatMonth } from "../../lib/format";
import { token } from "../../theme/theme";
import { Figure, FromDocument } from "./addedParts";
import type { AddedFigure, AddedMortgage } from "./dataApi";

// The preview of a mortgage's document that an assistant read (docs/plan/21-connector-for-ai-
// assistants.md, "A property's mortgage"): a yearly statement's loans or a monthly notice, each
// figure to be checked against the document's own words. The assistant's texts are untrusted, as in
// `AddedBatch.tsx`.

const MONTH = /^month_(\d+)$/;
const PAYMENT = /^(month_\d+|paid)$/;
const OWED = /^owed/;

function Figures({
  title,
  figures,
  year,
}: {
  /** None: a notice, which has one group only. */
  title: string | null;
  figures: AddedFigure[];
  year: number | null;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const nameOf = (name: string) => {
    const month = MONTH.exec(name)?.[1];
    return month !== undefined && year !== null
      ? formatMonth(`${String(year)}-${month.padStart(2, "0")}-01`)
      : t(`data.addedMortgage.figures.${name}`, { defaultValue: name });
  };
  const words = figures.filter((f) => f.source_text !== null);
  return (
    <Stack gap={6} role="group" aria-label={title ?? undefined}>
      {title !== null && (
        <Text fz={14} fw={600}>
          {title}
        </Text>
      )}
      <Box
        component="dl"
        m={0}
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(130px, 1fr))",
          gap: 8,
        }}
      >
        {figures.map((f) => (
          <Figure
            key={f.name}
            label={nameOf(f.name)}
            value={
              f.amount && <bdi>{formatMoney(f.amount, "ILS", language, { amount: "single" })}</bdi>
            }
            unclear={f.unclear}
          />
        ))}
      </Box>
      {words.length > 0 && (
        <details>
          <summary
            style={{ cursor: "pointer", fontSize: 14, color: token("link"), padding: "10px 0" }}
          >
            {t("data.addedMortgage.words")}
          </summary>
          <Stack gap={8}>
            {words.map((f) => (
              <Box key={f.name}>
                <Text fz={13} fw={600}>
                  {nameOf(f.name)}
                </Text>
                <FromDocument text={f.source_text ?? ""} />
              </Box>
            ))}
          </Stack>
        </details>
      )}
    </Stack>
  );
}

const CARD = {
  background: token("soft"),
  borderRadius: 12,
  padding: "10px 12px",
  display: "flex",
  flexDirection: "column",
  gap: 12,
} as const;

export function MortgagePreview({ document: d }: { document: AddedMortgage }) {
  const { t } = useTranslation();
  const groups = [
    ["payments", (name: string) => PAYMENT.test(name)],
    ["parts", (name: string) => !PAYMENT.test(name) && !OWED.test(name)],
    ["owed", (name: string) => OWED.test(name)],
  ] as const;
  return (
    <Stack gap={10}>
      {d.loans.map((loan) => (
        <Box
          key={loan.number}
          component="section"
          aria-label={t("data.addedMortgage.loan", { number: loan.number })}
          style={CARD}
        >
          <Text fw={700} fz={15}>
            {t("data.addedMortgage.loanLabel")} <bdi dir="ltr">{loan.number}</bdi>
          </Text>
          {groups.map(([group, has]) => (
            <Figures
              key={group}
              title={t(`data.addedMortgage.groups.${group}`, { year: d.year })}
              figures={loan.figures.filter((f) => has(f.name))}
              year={d.year}
            />
          ))}
        </Box>
      ))}
      {d.month !== null && (
        <Box
          component="section"
          aria-label={t("data.addedMortgage.notice", { month: formatMonth(d.month) })}
          style={CARD}
        >
          <Text fw={700} fz={15}>
            {t("data.addedMortgage.notice", { month: formatMonth(d.month) })}
          </Text>
          <Text fz={14}>
            {t("data.addedMortgage.bankAccount")} <bdi dir="ltr">{d.bank_account}</bdi>
          </Text>
          <Figures title={null} figures={d.figures} year={null} />
        </Box>
      )}
      <Text fz={13} c={token("muted")}>
        {t("data.addedMortgage.correctLine")}
      </Text>
    </Stack>
  );
}
