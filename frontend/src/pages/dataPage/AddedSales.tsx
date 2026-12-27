import { Box, Stack, Text } from "@mantine/core";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney } from "../../lib/format";
import { token } from "../../theme/theme";
import { sameBuilding } from "../realEstate/landParcel";
import { SalesResult } from "../realEstate/SalesDialog";
import { Figure, FromDocument, Pill, Said } from "./addedParts";
import { type AddedSale, type AddedSales, useAnswerAdded } from "./dataApi";
import { ActionButton, cardPartId, ErrorNote, jumpTarget } from "./ui";

// The preview of similar homes' sales that an assistant prepared (docs/plan/21-connector-for-ai-
// assistants.md, "Comparable sales"): each beside the words it was read from, then the estimate tik
// makes of them and what it asks, as in the property's own form. The assistant's texts are
// untrusted, as in `AddedBatch.tsx`.

function SaleView({
  importId,
  sale: s,
  currency,
  inBuilding,
  canManage,
  answering,
  onAnswer,
}: {
  importId: number;
  sale: AddedSale;
  currency: string;
  /** In the property's own building. */
  inBuilding: boolean;
  canManage: boolean;
  answering: boolean;
  onAnswer: (answer: "leave_out" | "reset") => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const unclear = new Set(s.unclear);
  const out = s.left_out;
  const target = jumpTarget(cardPartId(importId, `row-${String(s.number)}`));
  const number = { number: s.number };
  // What the estimate is made of always shows, the rest where the source said it.
  const figures: [Parameters<typeof label>[0], ReactNode, boolean][] = [
    ["day", s.day && <bdi>{formatDate(s.day)}</bdi>, true],
    ["area", s.area_sqm && t("data.addedSales.sqm", { area: s.area_sqm }), true],
    [
      "price",
      s.price && <bdi>{formatMoney(s.price, currency, language, { amount: "single" })}</bdi>,
      true,
    ],
    ["share", s.share && <bdi>{s.share}</bdi>, unclear.has("share")],
    ["rooms", s.rooms && <bdi>{s.rooms}</bdi>, false],
    ["floor", s.floor !== null && <bdi>{s.floor}</bdi>, false],
    ["built", s.built !== null && <bdi>{s.built}</bdi>, false],
    ["kind", s.kind && <Said>{s.kind}</Said>, false],
    ["land_parcel", s.land_parcel && <bdi dir="ltr">{s.land_parcel}</bdi>, false],
  ];
  function label(
    field:
      "day" | "area" | "price" | "share" | "rooms" | "floor" | "built" | "kind" | "land_parcel",
  ) {
    return t(`data.addedSales.fields.${field}`);
  }
  const isUnclear = (field: string) =>
    unclear.has({ day: "date", area: "area_sqm" }[field] ?? field);
  return (
    <li
      {...target}
      aria-label={t("data.addedSales.sale", number)}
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
          {t("data.addedSales.sale", number)}
        </Text>
        {inBuilding && <Pill tone="soft">{t("realEstate.sales.sameBuilding")}</Pill>}
        {out && <Pill tone="warn">{t("data.addedSales.leftOut")}</Pill>}
      </Box>
      <Box
        component="dl"
        m={0}
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(110px, 1fr))",
          gap: 8,
          opacity: out ? 0.6 : 1,
        }}
      >
        {figures
          .filter(([, value, always]) => always || (value !== null && value !== false))
          .map(([field, value]) => (
            <Figure key={field} label={label(field)} value={value} unclear={isUnclear(field)} />
          ))}
      </Box>
      {s.source_text !== null && <FromDocument text={s.source_text} />}
      {canManage && (
        <Box>
          <ActionButton
            disabled={answering}
            aria-label={t(
              out ? "data.addedSales.keepLabel" : "data.addedSales.leaveOutLabel",
              number,
            )}
            onClick={() => {
              onAnswer(out ? "reset" : "leave_out");
            }}
          >
            {t(out ? "data.addedSales.keep" : "data.addedSales.leaveOut")}
          </ActionButton>
        </Box>
      )}
    </li>
  );
}

export function SalesPreview({
  importId,
  batch,
  name,
  canManage,
}: {
  importId: number;
  batch: AddedSales;
  /** The property's. */
  name: string;
  canManage: boolean;
}) {
  const { t } = useTranslation();
  const answer = useAnswerAdded(importId);
  const byNumber = new Map(batch.sales.map((s) => [s.number, s]));
  return (
    <Stack gap={10}>
      <Text fz={14}>{t("data.addedSales.intro", { name })}</Text>
      <Box
        component="ul"
        aria-label={t("data.addedSales.title")}
        m={0}
        p={0}
        style={{ display: "flex", flexDirection: "column", gap: 8 }}
      >
        {batch.sales.map((s) => (
          <SaleView
            key={s.number}
            importId={importId}
            sale={s}
            currency={batch.currency}
            inBuilding={sameBuilding(s.land_parcel, batch.land_parcel)}
            canManage={canManage}
            answering={answer.isPending}
            onAnswer={(said) => {
              answer.mutate({ answers: [{ rows: [s.number], answer: said }] });
            }}
          />
        ))}
      </Box>
      {batch.comparison && (
        <SalesResult
          found={batch.comparison}
          property={{ currency: batch.currency, area_sqm: batch.area_sqm }}
          sales={batch.counted.map((n) => ({ area_sqm: byNumber.get(n)?.area_sqm ?? "" }))}
          numbers={batch.counted}
          agreed={new Set(batch.agreed)}
          prepared
          asks={jumpTarget(cardPartId(importId, "asks"))}
          disabled={answer.isPending}
          onAgree={
            canManage
              ? (key, yes) => {
                  const keys = batch.agreed.filter((k) => k !== key);
                  answer.mutate({
                    answers: [],
                    agree: { of: batch.asked_of, keys: yes ? [...keys, key] : keys },
                  });
                }
              : null
          }
        />
      )}
      <ErrorNote error={answer.error} />
      <Text fz={13} c={token("muted")}>
        {t("data.addedSales.correctLine")}
      </Text>
    </Stack>
  );
}
