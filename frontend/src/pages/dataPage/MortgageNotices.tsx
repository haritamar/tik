import { Box, Button, Group, Stack, Text, Title } from "@mantine/core";
import { useTranslation } from "react-i18next";

import type { components } from "../../api/schema";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatMoney } from "../../lib/format";
import { token } from "../../theme/theme";
import { useDismissMortgageNotices, useMortgageProperties, usePortfolioScope } from "./dataApi";
import { Note } from "./ui";

// What a property's mortgage still asks for: the bank's monthly notices that are missing (they
// give each month's interest; the yearly statement alone gives the year's), and a year whose
// notices don't agree with its statement. Neither blocks anything, so neither is in Data's open
// count.

type Property = components["schemas"]["PropertyOut"];

/** Past this many separate months or ranges, the rest are only counted. */
const MOST_SHOWN = 6;
const NONZERO = /[1-9]/;

/** Runs of consecutive months as [first, last] pairs of ISO first days, oldest first. */
export function monthRuns(months: readonly string[]): [string, string][] {
  const runs: [string, string][] = [];
  const index = (iso: string) => Number(iso.slice(0, 4)) * 12 + Number(iso.slice(5, 7));
  for (const month of [...new Set(months)].sort()) {
    const last = runs[runs.length - 1];
    if (last && index(month) === index(last[1]) + 1) last[1] = month;
    else runs.push([month, month]);
  }
  return runs;
}

/** Months in words, each run of them as one range. */
export function useMonthsText(): (months: readonly string[]) => string {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const month = (iso: string) =>
    new Intl.DateTimeFormat(language, { month: "long", year: "numeric", timeZone: "UTC" }).format(
      new Date(`${iso.slice(0, 7)}-01T00:00:00Z`),
    );
  return (months) => {
    const runs = monthRuns(months);
    const pieces = runs
      .slice(0, MOST_SHOWN)
      .map(([from, to]) =>
        from === to ? month(from) : t("data.mortgage.range", { from: month(from), to: month(to) }),
      );
    const rest = runs.length - pieces.length;
    return new Intl.ListFormat(language, { type: "conjunction" }).format(
      rest > 0 ? [...pieces, t("data.mortgage.more", { count: rest })] : pieces,
    );
  };
}

function MissingNotices({ property }: { property: Property }) {
  const { t } = useTranslation();
  const monthsText = useMonthsText();
  const { canManage } = usePortfolioScope();
  const dismiss = useDismissMortgageNotices(property.account_id);
  const missing = property.mortgage?.missing_notices ?? [];
  if (!canManage || missing.length === 0) return null;
  return (
    <Box
      component="article"
      aria-label={property.name}
      style={{
        minWidth: 0,
        background: token("card"),
        borderRadius: 20,
        padding: "18px 20px",
        border: `1px solid ${token("line")}`,
      }}
    >
      <Stack gap={10}>
        <Text fz={15} lh={1.5}>
          {t("data.mortgage.missing", { name: property.name, months: monthsText(missing) })}
        </Text>
        <Text fz={14} c={token("muted")} lh={1.5}>
          {t("data.mortgage.how")}
        </Text>
        <Group>
          <Button
            variant="default"
            loading={dismiss.isPending}
            onClick={() => {
              dismiss.mutate();
            }}
            aria-label={t("data.mortgage.dismissFor", { name: property.name })}
          >
            {t("data.mortgage.dismiss")}
          </Button>
        </Group>
      </Stack>
    </Box>
  );
}

/** A year whose monthly notices add up to more or less than the statement's interest. */
function Differences({ property }: { property: Property }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  return (
    <>
      {(property.mortgage?.years ?? [])
        .filter((y) => NONZERO.test(y.difference))
        .map((y) => (
          <Note key={y.year} tone="warn">
            {t(
              y.difference.startsWith("-")
                ? "data.mortgage.differenceLess"
                : "data.mortgage.differenceMore",
              {
                name: property.name,
                year: y.year,
                amount: formatMoney(y.difference.replace(/^-/, ""), property.currency, language),
              },
            )}
          </Note>
        ))}
    </>
  );
}

export function MortgageNoticesSection() {
  const { t } = useTranslation();
  const { canManage } = usePortfolioScope();
  const properties = useMortgageProperties();
  // A failed list says nothing: these are extras, not something to alarm.
  const list = (properties.data ?? []).filter(
    (p) =>
      (canManage && (p.mortgage?.missing_notices.length ?? 0) > 0) ||
      (p.mortgage?.years ?? []).some((y) => NONZERO.test(y.difference)),
  );
  if (list.length === 0) return null;
  return (
    <Box component="section" data-fb="mortgage-notices" aria-labelledby="mortgage-title">
      <Stack gap={12}>
        <Title id="mortgage-title" order={2} fz={19} fw={600}>
          {t("data.mortgage.sectionTitle")}
        </Title>
        {list.map((p) => (
          <Stack key={p.account_id} gap={12}>
            <MissingNotices property={p} />
            <Differences property={p} />
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}
