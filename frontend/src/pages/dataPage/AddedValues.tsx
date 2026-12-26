import { Box, Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatMonth } from "../../lib/format";
import { token } from "../../theme/theme";
import { Figure, FromDocument, Pill } from "./addedParts";
import { type AddedValue, type AddedValues, useAnswerAdded } from "./dataApi";
import { ActionButton, cardPartId, ErrorNote, jumpTarget, Note } from "./ui";

// The preview of a property's values that an assistant prepared (docs/plan/21-connector-for-ai-
// assistants.md, "A property's values"): each beside the words it was read from, and the one of
// the same kind and day that is there already, which stays. The assistant's texts are untrusted,
// as in `AddedBatch.tsx`.

function ValueView({
  importId,
  value: v,
  currency,
  canManage,
  answering,
  onAnswer,
}: {
  importId: number;
  value: AddedValue;
  /** The property's own. */
  currency: string;
  canManage: boolean;
  answering: boolean;
  onAnswer: (answer: "leave_out" | "reset") => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const unclear = new Set(v.unclear);
  const money = (amount: string, of: string) =>
    formatMoney(amount, of, language, { amount: "single" });
  const out = v.left_out;
  const target = jumpTarget(cardPartId(importId, `row-${String(v.number)}`));
  const number = { number: v.number };
  return (
    <li
      {...target}
      aria-label={t("data.addedValues.value", number)}
      style={{
        background: token("soft"),
        borderRadius: 12,
        padding: "10px 12px",
        listStyle: "none",
        display: "flex",
        flexDirection: "column",
        gap: 8,
        ...target.style,
        border: `1px solid ${token(out ? "line" : "soft")}`,
      }}
    >
      <Box style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "4px 10px" }}>
        <Text fw={700} fz={15}>
          {t("data.addedValues.value", number)}
        </Text>
        {out && <Pill tone="warn">{t("data.addedValues.leftOut")}</Pill>}
      </Box>
      <Box
        component="dl"
        m={0}
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(130px, 1fr))",
          gap: 8,
          opacity: out ? 0.6 : 1,
        }}
      >
        <Figure
          label={t("data.addedValues.kind")}
          value={v.kind && t(`realEstate.values.kinds.${v.kind}`)}
          unclear={unclear.has("kind")}
        />
        <Figure
          label={t("data.addedValues.day")}
          value={v.day && <bdi>{v.month_only ? formatMonth(v.day) : formatDate(v.day)}</bdi>}
          unclear={unclear.has("date")}
        />
        <Figure
          label={t("data.addedValues.amount")}
          value={v.amount && <bdi>{money(v.amount, v.currency ?? currency)}</bdi>}
          unclear={unclear.has("amount")}
        />
        {unclear.has("currency") && (
          <Figure
            label={t("data.addedValues.currency")}
            value={v.currency && <bdi>{v.currency}</bdi>}
            unclear
          />
        )}
      </Box>
      {v.source_text !== null && <FromDocument text={v.source_text} />}
      {v.there !== null && (
        <Note tone="warn">
          {v.there.number === null
            ? t("data.addedValues.there", { amount: money(v.there.amount, currency) })
            : t("data.addedValues.thereBefore", {
                number: v.there.number,
                amount: money(v.there.amount, currency),
              })}
        </Note>
      )}
      {canManage && (
        <Box>
          <ActionButton
            disabled={answering}
            aria-label={t(out ? "data.addedValues.keepLabel" : "data.addedValues.leaveOutLabel", {
              number: v.number,
            })}
            onClick={() => {
              onAnswer(out ? "reset" : "leave_out");
            }}
          >
            {t(out ? "data.addedValues.keep" : "data.addedValues.leaveOut")}
          </ActionButton>
        </Box>
      )}
    </li>
  );
}

export function ValuesPreview({
  importId,
  batch,
  currency,
  canManage,
}: {
  importId: number;
  batch: AddedValues;
  currency: string;
  canManage: boolean;
}) {
  const { t } = useTranslation();
  const answer = useAnswerAdded(importId);
  return (
    <Stack gap={10}>
      <Box
        component="ul"
        aria-label={t("data.addedValues.title")}
        m={0}
        p={0}
        style={{ display: "flex", flexDirection: "column", gap: 8 }}
      >
        {batch.values.map((v) => (
          <ValueView
            key={v.number}
            importId={importId}
            value={v}
            currency={currency}
            canManage={canManage}
            answering={answer.isPending}
            onAnswer={(said) => {
              answer.mutate({ answers: [{ rows: [v.number], answer: said }] });
            }}
          />
        ))}
      </Box>
      <ErrorNote error={answer.error} />
      <Text fz={13} c={token("muted")}>
        {t("data.addedValues.correctLine")}
      </Text>
    </Stack>
  );
}
